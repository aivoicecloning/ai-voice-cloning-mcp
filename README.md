# AI Voice Cloning MCP server

**[Live service: aivoicecloning.dev](https://aivoicecloning.dev)** · [Backend API guide](https://github.com/aivoicecloning/ai-voice-cloning-backend/blob/main/docs/api.md)

First-party Streamable HTTP adapter for the AI Voice Cloning REST API. One site exposes both transports under
`/api`. The API owns key issuance, access checks, token balances, training quotas, job ownership, storage and the
queue. The adapter has no database credentials, signing secret, engine key or privileged service account.

## Run locally

Start the matching backend and worker first. Then run the following commands with Python 3.13 and uv.

```sh
uv sync --locked
uv run uvicorn server:app --host 127.0.0.1 --port 8000 --no-access-log
uv run ruff check .
uv run pytest -q
```

The local endpoint is `http://127.0.0.1:8000/api/mcp`. Send a user API key as a bearer header on every HTTP
request, including discovery. A key can be created or revoked through the studio's account menu.
The integration guide lives in `docs/api.md` of the backend repository.

| Setting | Default | Purpose |
|---|---|---|
| SITE_URL | http://127.0.0.1:8000 | Exact public scheme, host and optional port accepted by the SDK |
| API_URL | http://127.0.0.1:5080 | Trusted backend origin, without the /api/v1 path |
| TRUST_FORWARDED_FOR | empty | Set to true only behind the first-party proxy that replaces X-Forwarded-For |

In production only Caddy should reach this container. The compose configuration trusts this proxy to replace
X-Forwarded-For. Keep the port private. TLS terminates at the edge. Use the same SITE_URL as the frontend.

## Tools

| Tool | Purpose |
|---|---|
| `get_balance` | Token balance and maximum text length |
| `list_languages` | Voice languages and translation targets |
| `list_projects` | Projects that can receive speech jobs |
| `list_voices` | Personal and preset voices, including trained state |
| `create_speech` | Spend tokens to queue a speech job |
| `get_speech` | Poll status of a speech job |
| `download_audio` | Download completed audio up to 8 MiB as MCP audio content |
| `start_voice_training` | Upload base64 training audio and queue voice training |
| `get_voice_training` | Read quota availability and latest training state |
| `cancel_voice_training` | Cancel unfinished training |

Write tools require the corresponding API key scope. `create_speech` and `start_voice_training` need creation;
`cancel_voice_training` can cancel a training ordered by the same creation key, while training ordered in the studio
or by another key needs the manage scope. Reads of objects ordered by the same key work without whole-library access.

## Behavior

- Stateless JSON responses. Each HTTP request has an isolated upstream client. Browser cookies are discarded.
- Key validation runs before discovery and every tool call. Only the configured first-party API receives a key.
  Redirects are disabled. Tools accept UUIDs, plain text and explicitly supplied audio bytes. There is no URL fetcher
  or arbitrary API proxy.
- A failed HTTP request is never retried automatically. Speech generation spends tokens, and training uses the
  account's rolling training quota, so confirm both with the user before calling a write tool.
- Speech audio up to 8 MiB is returned as MCP audio content. Use authenticated REST for larger files.
- Training recordings are sent as base64. The decoded recording is limited to 32 MiB; total MCP request bodies are
  limited to 48 MiB for base64 overhead. Use the multipart REST training endpoint for recordings up to 95 MiB.
- To check a release, use a read-only key for discovery and `get_balance`. With a creation key, submit a short text,
  poll `get_speech` and compare `download_audio` with the REST download. Exercise training status with a key that is
  allowed to train. Revoke the test key and expect HTTP 401.

## License

MIT. The API may have its own terms and quotas.
