FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
COPY server.py ./
USER 65532:65532
HEALTHCHECK --interval=15s --timeout=4s --start-period=10s CMD [".venv/bin/python", "-c", "from http.client import HTTPConnection; c=HTTPConnection('127.0.0.1',8000,timeout=3); c.request('GET','/api/mcp'); exit(0 if c.getresponse().status==401 else 1)"]
CMD [".venv/bin/uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--forwarded-allow-ips=*", "--no-access-log"]
