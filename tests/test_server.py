import asyncio
import base64
from uuid import uuid4

import httpx
import pytest

import server
from server import ORIGIN, make_app

KEY = "Bearer avc_" + "a" * 64
OTHER = "Bearer avc_" + "b" * 64
HEADERS = {"Accept": "application/json, text/event-stream", "Authorization": KEY}
REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def app_client():
    calls = []

    async def upstream(request: httpx.Request):
        await asyncio.sleep(0)
        calls.append(request)
        path = request.url.path
        if path.endswith("access"):
            if request.headers["authorization"] not in (KEY, OTHER):
                return httpx.Response(401)
            return httpx.Response(200, json={"canCreate": True})
        if path.endswith("/training"):
            if request.method == "POST":
                return httpx.Response(202, json={"id": "01a2ad04-14b9-7140-a54e-3bff240dafeb", "status": "queued"})
            if request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(
                200,
                json={
                    "isAllowed": True,
                    "latest": {"id": "01a2ad04-14b9-7140-a54e-3bff240dafeb", "status": "queued", "errorCode": None},
                },
            )
        if path.endswith("voices"):
            owner = "mine" if request.headers["authorization"] == KEY else "theirs"
            return httpx.Response(200, json=[{"name": owner}])
        if path.endswith("audio"):
            return httpx.Response(200, content=b"audio bytes", headers={"Content-Type": "audio/mpeg"})
        if path.endswith("speech"):
            return httpx.Response(402, json={"code": "insufficient_tokens", "detail": "private"})
        return httpx.Response(
            200, json={"status": "completed", "id": path.split("/")[-1], "language": "en", "cost": 5, "errorCode": None}
        )

    app = make_app(httpx.MockTransport(upstream))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        yield client, calls


async def test_auth_is_required_for_discovery_and_invalid_origin_is_rejected(app_client):
    client, calls = app_client
    for auth in ("", "Bearer invalid", "Bearer avc_" + "c" * 64):
        result = await client.post("/api/mcp", headers={**HEADERS, "Authorization": auth}, json=REQUEST)
        assert result.status_code == 401
        assert result.headers["www-authenticate"] == "Bearer"
    assert len(calls) == 1
    result = await client.post("/api/mcp", headers={**HEADERS, "Origin": "https://example.org"}, json=REQUEST)
    assert result.status_code == 403
    result = await client.post("/api/mcp", headers={**HEADERS, "Host": "example.org"}, json=REQUEST)
    assert result.status_code == 421


async def test_handshake_and_tool_schemas(app_client):
    client, _ = app_client
    response = await client.post(
        "/api/mcp",
        headers=HEADERS,
        json={
            **REQUEST,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert response.json()["result"]["serverInfo"]["name"] == "ai-voice-cloning"
    response = await client.post("/api/mcp", headers=HEADERS, json=REQUEST)
    tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
    assert set(tools) == {
        "get_balance",
        "list_voices",
        "list_languages",
        "list_projects",
        "create_speech",
        "get_speech",
        "download_audio",
        "start_voice_training",
        "get_voice_training",
        "cancel_voice_training",
    }
    assert tools["create_speech"]["annotations"]["readOnlyHint"] is False
    for tool in tools.values():
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert "key" not in tool["inputSchema"]["properties"]


async def call(client, name, arguments, key=KEY, extra_headers=None):
    response = await client.post(
        "/api/mcp",
        headers={**HEADERS, "Authorization": key, "Cookie": "session=private", **(extra_headers or {})},
        json={**REQUEST, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )
    assert response.status_code == 200
    assert key not in response.text
    return response.json()["result"]


async def test_keys_are_isolated_for_concurrent_calls_and_cookies_never_forwarded(app_client):
    client, calls = app_client
    mine, theirs = await asyncio.gather(
        call(client, "list_voices", {"language": "en"}), call(client, "list_voices", {}, OTHER)
    )
    assert "mine" in str(mine) and "theirs" in str(theirs)
    assert all("cookie" not in req.headers for req in calls)
    assert any(req.url.params.get("language") == "en" for req in calls)


async def test_trusted_client_ip_is_forwarded_to_backend_rate_limits(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setattr(server, "TRUST_FORWARDED_FOR", True)
    await call(client, "list_voices", {}, extra_headers={"X-Forwarded-For": "198.51.100.8, 203.0.113.9"})
    assert any(req.headers.get("x-forwarded-for") == "198.51.100.8" for req in calls)

async def test_errors_and_audio(app_client):
    client, calls = app_client
    voice_id = str(uuid4())
    failed = await call(client, "create_speech", {"voice_id": voice_id, "text": "Hello"})
    assert failed["isError"] and "insufficient_tokens" in str(failed) and "private" not in str(failed)
    assert calls[-1].method == "POST" and voice_id.encode() in calls[-1].content
    assert sum(req.method == "POST" for req in calls) == 1
    args = {"recording_id": str(uuid4())}
    result = await call(client, "get_speech", args)
    assert result["structuredContent"]["status"] == "completed"
    assert result["structuredContent"]["id"] == args["recording_id"]
    audio = (await call(client, "download_audio", args))["content"][0]
    assert audio["type"] == "audio" and audio["mimeType"] == "audio/mpeg"
    assert base64.b64decode(audio["data"]) == b"audio bytes"
    assert (await call(client, "download_audio", {"recording_id": "../keys"}))["isError"]


async def test_voice_training_tools_send_multipart_audio_and_cancel(app_client):
    client, calls = app_client
    voice_id = str(uuid4())
    audio = b"training audio"
    started = await call(
        client,
        "start_voice_training",
        {
            "voice_id": voice_id,
            "recording_base64": base64.b64encode(audio).decode(),
            "consent_confirmed": True,
            "filename": "long-sample.mp3",
        },
    )
    assert not started.get("isError")
    assert started["structuredContent"]["status"] == "queued"
    upload = next(req for req in calls if req.method == "POST" and req.url.path.endswith("/training"))
    assert audio in upload.content
    assert b'name="consentConfirmed"' in upload.content and b"true" in upload.content
    assert b"long-sample.mp3" in upload.content

    state = await call(client, "get_voice_training", {"voice_id": voice_id})
    assert state["structuredContent"]["latest"]["status"] == "queued"
    cancelled = await call(client, "cancel_voice_training", {"voice_id": voice_id})
    assert cancelled["structuredContent"]["cancelled"] is True
    assert any(req.method == "DELETE" and req.url.path.endswith("/training") for req in calls)


async def test_training_requires_consent_valid_base64_and_the_size_limit(app_client, monkeypatch):
    client, calls = app_client
    voice_id = str(uuid4())
    before = sum(req.method == "POST" and req.url.path.endswith("/training") for req in calls)
    for arguments in (
        {"voice_id": voice_id, "recording_base64": base64.b64encode(b"audio").decode(), "consent_confirmed": False},
        {"voice_id": voice_id, "recording_base64": "not base64!", "consent_confirmed": True},
    ):
        result = await call(client, "start_voice_training", arguments)
        assert result["isError"]
    monkeypatch.setattr("server.MAX_TRAINING_BASE64", 4)
    result = await call(
        client,
        "start_voice_training",
        {"voice_id": voice_id, "recording_base64": base64.b64encode(b"audio").decode(), "consent_confirmed": True},
    )
    assert result["isError"] and "32 MiB" in str(result)
    assert sum(req.method == "POST" and req.url.path.endswith("/training") for req in calls) == before


async def test_large_audio_is_left_for_rest_instead_of_returning_a_partial_file(app_client, monkeypatch):
    client, _ = app_client
    monkeypatch.setattr("server.MAX_AUDIO", 4)
    recording_id = str(uuid4())
    result = await call(client, "download_audio", {"recording_id": recording_id})
    assert result["isError"]
    assert f"/api/v1/speech/{recording_id}/audio" in result["content"][0]["text"]
