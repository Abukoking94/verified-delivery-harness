from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from harness.config import HarnessConfig
from harness.front_door.core import FrontDoorCore
from harness.front_door.webhooks import verify_standard_webhook

logger = logging.getLogger("harness.front_door.http")

FACTORY_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "describe",
        "description": "Return Factory contract v1 metadata and health status.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "submit_order",
        "description": "Accept a new_product or change order and process it asynchronously.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "run_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["new_product", "change"]},
                "product_id": {"type": "string"},
                "client_name": {"type": "string"},
                "request_text": {"type": "string"},
                "world": {"type": "object"},
                "virtual_now": {"type": "string"},
                "model_gateway": {"type": "object"},
            },
            "required": ["order_id", "run_id", "kind", "client_name", "request_text", "world", "virtual_now"],
        },
    },
    {
        "name": "order_status",
        "description": "Return the current lifecycle state of an order.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "deliver",
        "description": "Deliver a live request (ticket or scheduled job) to the product's active version.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string"},
                "request_id": {"type": "string"},
                "kind": {"type": "string"},
                "virtual_now": {"type": "string"},
                "payload": {"type": "object"},
            },
            "required": ["product_id", "request_id", "kind", "virtual_now", "payload"],
        },
    },
]


def _jsonrpc_ok(req_id: Any, result: dict[str, Any], headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "result": result},
        status_code=200,
        headers=headers or {},
    )


def _jsonrpc_err(
    req_id: Any, code: int, message: str, *, status_code: int = 200
) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


def create_front_door_app(config: HarnessConfig, core: FrontDoorCore) -> FastAPI:
    """Create the FastAPI Streamable HTTP MCP + Webhook front door for HTTPS and Sandbox mode."""
    app = FastAPI(title=config.harness_name, version=config.harness_version)
    sessions: set[str] = set()

    def _infer_base_url(request: Request) -> str:
        if config.public_base_url:
            return config.public_base_url.rstrip("/")
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or f"127.0.0.1:{config.port}"
        return f"{proto}://{host}".rstrip("/")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        meta = core.describe()
        meta["ok"] = True
        return meta

    async def _handle_mcp_request(request: Request) -> Response:
        raw_body = await request.body()

        # Verify Standard Webhooks signature whenever signing secret is configured
        webhook_id = request.headers.get("webhook-id", "").strip()
        webhook_ts = request.headers.get("webhook-timestamp", "").strip()
        webhook_sig = request.headers.get("webhook-signature", "").strip()

        if config.signing_secret:
            ok, reason = verify_standard_webhook(
                secret=config.signing_secret,
                webhook_id=webhook_id,
                timestamp_str=webhook_ts,
                signature_header=webhook_sig,
                raw_body=raw_body,
            )
            if not ok:
                logger.warning("Rejected unsigned/invalid MCP request: %s", reason)
                return JSONResponse(
                    status_code=401,
                    content={"error": "invalid_webhook_signature", "reason": reason},
                )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            return _jsonrpc_err(None, -32700, f"Parse error: {e}", status_code=400)

        if not isinstance(payload, dict):
            return _jsonrpc_err(None, -32600, "Invalid JSON-RPC request", status_code=400)

        method = str(payload.get("method") or "")
        req_id = payload.get("id")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        # Capture public/sandbox base URL for HTTP-mode webhook registration
        core.set_http_base_url(_infer_base_url(request))

        if method == "initialize":
            sid = request.headers.get("mcp-session-id") or f"sess_{uuid.uuid4().hex}"
            sessions.add(sid)
            return _jsonrpc_ok(
                req_id,
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": config.harness_name,
                        "version": config.harness_version,
                    },
                },
                headers={"Mcp-Session-Id": sid},
            )

        if method in {"notifications/initialized", "initialized"}:
            return Response(status_code=202)

        if method == "ping":
            return _jsonrpc_ok(req_id, {})

        if method == "tools/list":
            return _jsonrpc_ok(req_id, {"tools": FACTORY_TOOL_DEFINITIONS})

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            wh_id = webhook_id or None

            try:
                if tool_name == "describe":
                    result = core.describe()
                elif tool_name == "submit_order":
                    result = await core.submit_order(tool_args, webhook_id=wh_id)
                elif tool_name == "order_status":
                    result = core.order_status(tool_args)
                elif tool_name == "deliver":
                    result = await core.deliver(tool_args, webhook_id=wh_id)
                else:
                    return _jsonrpc_err(req_id, -32601, f"Unknown tool: {tool_name}")
            except Exception as e:
                logger.exception("Error executing tool %s: %s", tool_name, e)
                return _jsonrpc_err(req_id, -32603, f"Tool execution error: {e}")

            return _jsonrpc_ok(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                    "isError": False,
                },
            )

        return _jsonrpc_err(req_id, -32601, f"Method not found: {method}")

    @app.post("/")
    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        return await _handle_mcp_request(request)

    @app.get("/")
    @app.get("/mcp")
    async def mcp_get_info() -> dict[str, Any]:
        return core.describe()

    async def _handle_world_webhook(request: Request, product_id: str = "") -> Response:
        raw_body = await request.body()
        webhook_id = request.headers.get("webhook-id", "").strip()
        webhook_ts = request.headers.get("webhook-timestamp", "").strip()
        webhook_sig = request.headers.get("webhook-signature", "").strip()

        # Verify against product's world.webhook_secret if known
        prod = core.store.get_product(product_id) if product_id else core.store.get_latest_product()
        secret = ""
        if prod:
            try:
                world = json.loads(prod["world_json"] or "{}")
                secret = str(world.get("webhook_secret") or "")
            except Exception:
                secret = ""

        if secret and (webhook_sig or webhook_id):
            ok, reason = verify_standard_webhook(
                secret=secret,
                webhook_id=webhook_id,
                timestamp_str=webhook_ts,
                signature_header=webhook_sig,
                raw_body=raw_body,
            )
            if not ok:
                logger.warning("Rejected invalid world webhook for product=%s: %s", product_id, reason)
                return JSONResponse(
                    status_code=401,
                    content={"error": "invalid_webhook_signature", "reason": reason},
                )

        try:
            event = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            return JSONResponse(status_code=400, content={"error": f"invalid_json: {e}"})

        res = await core.handle_webhook(
            event if isinstance(event, dict) else {},
            webhook_id=webhook_id or None,
            product_id=product_id or None,
        )
        return JSONResponse(status_code=200, content=res)

    @app.post("/webhook")
    async def webhook_default(request: Request) -> Response:
        return await _handle_world_webhook(request, product_id="")

    @app.post("/webhooks/{product_id}")
    async def webhook_for_product(request: Request, product_id: str) -> Response:
        return await _handle_world_webhook(request, product_id=product_id)

    return app
