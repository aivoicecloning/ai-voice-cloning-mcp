"""A stateless Streamable HTTP adapter for the Voice Cloning API."""

import base64
import ipaddress
import os
import re
from typing import TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import AudioContent, CallToolResult, ToolAnnotations
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

ORIGIN = os.getenv("SITE_URL", "http://127.0.0.1:8000").rstrip("/")
API = os.getenv("API_URL", "http://127.0.0.1:5080").rstrip("/") + "/api/v1/"
MAX_AUDIO = 8 * 1024 * 1024
# 32 MiB is about half an hour of speech in a usual compressed format. Larger recordings belong in the REST upload.
MAX_TRAINING_AUDIO = 32 * 1024 * 1024
MAX_TRAINING_BASE64 = 4 * ((MAX_TRAINING_AUDIO + 2) // 3)
MAX_REQUEST_BODY = 48 * 1024 * 1024
TRUST_FORWARDED_FOR = os.getenv("TRUST_FORWARDED_FOR", "").lower() in ("1", "true", "yes")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
CREATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
CANCEL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

server = MCPServer(
    name="ai-voice-cloning",
    version="0.1.0",
    subscriptions=False,
    instructions=(
        "Use only authorized voices. Creating speech spends account tokens. Confirm the text and voice "
        "with the user before creating a recording. Poll its ID until completed, then download the audio. "
        "Voice training uses a long authorized recording and the account's training quota; confirm it explicitly."
    ),
)


class CheckKey:
    """Authenticate discovery and tool calls alike. Each request has its own client and credentials."""

    def __init__(self, app: ASGIApp, transport: httpx.AsyncBaseTransport | None = None):
        self.app = app
        self.transport = transport

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = Headers(scope=scope)
        auth = headers.getlist("authorization")
        if len(auth) != 1 or not re.fullmatch(r"(?i:Bearer) avc_[a-f0-9]{64}", auth[0]):
            return await reject(401, scope, receive, send)

        forwarded = {"Authorization": auth[0]}
        client_ip = first_valid_address(headers.get("x-forwarded-for")) if TRUST_FORWARDED_FOR else None
        if client_ip is None and (peer := scope.get("client")):
            client_ip = first_valid_address(peer[0])
        if client_ip is not None:
            forwarded["X-Forwarded-For"] = client_ip
        async with httpx.AsyncClient(
            base_url=API, headers=forwarded, timeout=20, trust_env=False, transport=self.transport
        ) as client:
            try:
                response = await client.get("access")
            except httpx.HTTPError:
                return await reject(503, scope, receive, send)
            if response.status_code != 200:
                code = response.status_code
                return await reject(code if code in (401, 403, 429) else 503, scope, receive, send)
            scope.setdefault("state", {})["voice_api"] = client
            await self.app(scope, receive, send)


async def reject(status: int, scope: Scope, receive: Receive, send: Send):
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    await Response(status_code=status, headers=headers)(scope, receive, send)



def first_valid_address(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return str(ipaddress.ip_address(value.split(",", 1)[0].strip()))
    except ValueError:
        return None


def api(ctx: Context) -> httpx.AsyncClient:
    return ctx.request_context.request.state.voice_api


def check(response: httpx.Response):
    if response.is_success:
        return
    status = response.status_code
    reason = {401: "invalid_key", 403: "read_only_key", 429: "rate_limited"}.get(status, "request_failed")
    try:
        code = response.json().get("code")
        if isinstance(code, str) and re.fullmatch("[a-z_]{1,64}", code):
            reason = code
    except (ValueError, AttributeError):
        pass
    raise ToolError(f"Voice API HTTP {status}: {reason}")


async def request(ctx: Context, path: str, *, method: str | None = None, params=None, body=None):
    try:
        response = await api(ctx).request(method or ("GET" if body is None else "POST"), path, params=params, json=body)
        check(response)
        return {} if response.status_code == 204 or not response.content else response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ToolError("Voice API unavailable. Check the studio before retrying a paid request.") from exc


class Recording(TypedDict):
    id: str
    status: str
    language: str
    cost: int
    errorCode: str | None


class TrainingInfo(TypedDict, total=False):
    id: str
    status: str
    errorCode: str | None
    createdAt: str


class TrainingState(TypedDict):
    isAllowed: bool
    latest: TrainingInfo | None


@server.tool(annotations=READ)
async def get_balance(ctx: Context) -> dict[str, int]:
    """Get the token balance and the maximum characters per speech request."""
    return await request(ctx, "balance")


@server.tool(annotations=READ)
async def list_languages(ctx: Context) -> dict[str, list[str]]:
    """Get supported voice languages and translation targets."""
    return await request(ctx, "languages")


@server.tool(annotations=READ)
async def list_voices(ctx: Context, language: str | None = None) -> list[dict]:
    """List preset and personal voices, optionally filtered by language code."""
    return await request(ctx, "voices", params={"language": language} if language else None)


@server.tool(annotations=READ)
async def list_projects(ctx: Context) -> list[dict]:
    """List the account's projects and their IDs."""
    return await request(ctx, "projects")


def valid_training_upload(recording_base64: str, filename: str, content_type: str) -> tuple[bytes, str, str]:
    compact = "".join(recording_base64.split())
    if len(compact) > MAX_TRAINING_BASE64:
        raise ToolError("Training audio exceeds 32 MiB. Use the multipart REST endpoint for a larger recording.")
    try:
        audio = base64.b64decode(compact, validate=True)
    except ValueError as exc:
        raise ToolError("recording_base64 is not valid base64.") from exc
    if not audio or len(audio) > MAX_TRAINING_AUDIO:
        raise ToolError("Training audio must be between 1 byte and 32 MiB.")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", filename):
        raise ToolError("Use a simple file name with letters, numbers, dots, underscores or hyphens.")
    if not re.fullmatch(r"audio/[a-z0-9.+-]{1,50}", content_type):
        raise ToolError("Use an audio/* content type.")
    return audio, filename, content_type


@server.tool(annotations=CREATE)
async def start_voice_training(
    ctx: Context,
    voice_id: UUID,
    recording_base64: str,
    consent_confirmed: bool,
    filename: str = "recording.mp3",
    content_type: str = "audio/mpeg",
) -> TrainingInfo:
    """
    Queue voice training with a base64 recording of 5–30 minutes, up to 32 MiB. Uses the account's training quota.
    Set consent_confirmed only when the user explicitly confirmed the right to use this voice.
    Do not retry automatically.
    """
    if consent_confirmed is not True:
        raise ToolError("Explicit consent is required before training a voice.")
    audio, safe_name, mime = valid_training_upload(recording_base64, filename, content_type.lower())
    path = f"voices/{voice_id}/training"
    try:
        response = await api(ctx).post(
            path,
            data={"consentConfirmed": "true"},
            files={"recording": (safe_name, audio, mime)},
            timeout=120,
        )
        check(response)
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ToolError("Voice API unavailable. Check the studio before retrying training.") from exc


@server.tool(annotations=READ)
async def get_voice_training(ctx: Context, voice_id: UUID) -> TrainingState:
    """Get whether training is allowed and the latest training status for one voice."""
    return await request(ctx, f"voices/{voice_id}/training")


@server.tool(annotations=CANCEL)
async def cancel_voice_training(ctx: Context, voice_id: UUID) -> dict[str, bool]:
    """Cancel the unfinished training of one voice and stop its rented GPU when it already started."""
    await request(ctx, f"voices/{voice_id}/training", method="DELETE")
    return {"cancelled": True}


@server.tool(annotations=CREATE)
async def create_speech(
    ctx: Context, voice_id: UUID, text: str, language: str | None = None, project_id: UUID | None = None
) -> Recording:
    """Spend tokens to queue speech. Defaults to the voice language and default project. Do not retry automatically."""
    return await request(
        ctx,
        "speech",
        body={
            "voiceId": str(voice_id),
            "text": text,
            "language": language,
            "projectId": str(project_id) if project_id else None,
        },
    )


@server.tool(annotations=READ)
async def get_speech(ctx: Context, recording_id: UUID) -> Recording:
    """Get the status (queued, running, completed or failed), cost and error code of one recording."""
    return await request(ctx, f"speech/{recording_id}")


@server.tool(annotations=READ)
async def download_audio(ctx: Context, recording_id: UUID) -> CallToolResult:
    """Return completed audio up to 8 MiB. Use the authenticated REST audio endpoint for larger files."""
    path = f"speech/{recording_id}/audio"
    try:
        async with api(ctx).stream("GET", path) as response:
            if not response.is_success:
                await response.aread()
                check(response)
            mime = response.headers.get("content-type", "").split(";")[0]
            if not mime.startswith("audio/"):
                raise ToolError("Invalid audio response.")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_AUDIO:
                    raise ToolError(f"Audio exceeds 8 MiB. Use GET /api/v1/{path} with your API key.")
                data.extend(chunk)
    except httpx.HTTPError as exc:
        raise ToolError("Audio download failed.") from exc
    return CallToolResult(content=[AudioContent(data=base64.b64encode(data).decode("ascii"), mimeType=mime)])


def make_app(transport: httpx.AsyncBaseTransport | None = None):
    app = server.streamable_http_app(
        streamable_http_path="/api/mcp",
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_REQUEST_BODY,
        transport_security=TransportSecuritySettings(allowed_hosts=[urlsplit(ORIGIN).netloc], allowed_origins=[ORIGIN]),
    )
    app.add_middleware(CheckKey, transport=transport)
    return app


app = make_app()
