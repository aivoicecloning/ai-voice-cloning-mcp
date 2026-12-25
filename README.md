# AI Voice Cloning MCP server

Private Streamable HTTP adapter for the AI Voice Cloning REST API. One site exposes both transports under
`/api`. The API owns key issuance, access checks, token balances, job ownership, storage and the queue.
The adapter has no database credentials, signing secret, engine key or privileged service account.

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

In production only Caddy should reach this container. Its Docker command trusts the proxy to replace
X-Forwarded-For. Keep the port private. TLS terminates at the edge. Use the same SITE_URL as the frontend.

## Behavior

- Stateless JSON responses. Each HTTP request has an isolated upstream client. Browser cookies are discarded.
- Key validation runs before discovery and every tool call. Only the configured first-party API receives a key.
  Redirects are disabled. Tools accept UUIDs and plain text. There is no URL fetcher or arbitrary API proxy.
- Six read tools cover balance, projects, languages, voices, job status and audio. The seventh, create_speech,
  spends tokens and requires a key with creation enabled. A failed HTTP request is never retried automatically.
- Input is limited to 128 KiB. Audio up to 8 MiB is returned as MCP audio content. Use authenticated REST for larger files.
- To check a release, use a read-only key for discovery and get_balance. With a creation key, submit a short text,
  poll get_speech and compare download_audio with the REST download. Revoke the test key and expect HTTP 401.
