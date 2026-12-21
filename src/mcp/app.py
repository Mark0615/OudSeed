"""HTTP layer of the read-only MCP server: authentication, limits, routing."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from src.mcp.config import McpSettings, load_mcp_settings
from src.mcp.protocol import handle_message
from src.mcp.reader import BigQueryReader, Reader
from src.mcp.tools import AdsTools

MAX_BODY_BYTES = 64 * 1024


def create_app(settings: McpSettings | None = None, reader: Reader | None = None) -> FastAPI:
    """Build the app. Run with ``uvicorn src.mcp.app:create_app --factory``."""
    settings = settings or load_mcp_settings()
    tools = AdsTools(
        reader or BigQueryReader(settings.project_id, settings.dataset_id),
        settings.workspace_id,
        dict(settings.account_currencies),
    )
    # No interactive docs: this is an API for one client, not a public site.
    app = FastAPI(title="OudSeed MCP", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/mcp")
    async def mcp(request: Request) -> Response:
        if not _authorized(request, settings.api_key):
            return PlainTextResponse("Unauthorized", status_code=401)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return PlainTextResponse("Request too large", status_code=413)
        try:
            message = json.loads(bytes(body))
        except ValueError:
            error = {"code": -32700, "message": "Parse error"}
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": error}, status_code=400)
        # BigQuery calls block, so keep them off the event loop.
        status, payload = await run_in_threadpool(handle_message, message, tools, _dumps)
        return JSONResponse(payload, status_code=status) if payload else Response(status_code=status)

    return app


def _authorized(request: Request, api_key: str) -> bool:
    given = request.headers.get("x-api-key")
    if given is None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        given = token if scheme.lower() == "bearer" else ""
    # Hash first so the comparison is constant-time for any input length.
    digest = [hashlib.sha256(v.strip().encode()).digest() for v in (given, api_key)]
    return hmac.compare_digest(digest[0], digest[1])


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
