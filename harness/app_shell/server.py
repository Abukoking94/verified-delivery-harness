from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel

from harness.app_shell.context import AppContext
from harness.config import get_config
from harness.llm_client import LLMClient
from harness.mcp_client import AsyncMCPClient
from harness.store import StateStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("harness.app_shell.server")


class DeliverRequest(BaseModel):
    request_id: str
    product_id: str
    kind: str
    virtual_now: str
    payload: dict[str, Any]


class WebhookRequest(BaseModel):
    webhook_id: str = ""
    event: dict[str, Any]


def load_domain_module(logic_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("generated_domain_logic", str(logic_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load domain logic from {logic_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["generated_domain_logic"] = module
    spec.loader.exec_module(module)
    if not hasattr(module, "handle_delivery"):
        raise RuntimeError(f"{logic_path} is missing async def handle_delivery(ctx, kind, virtual_now, payload)")
    return module


def create_app(
    *,
    product_id: str,
    version: str,
    run_id: str,
    db_path: Path,
    mold_path: Path,
    schemas_path: Path,
    logic_path: Path,
    mcp_url: str,
    app_token: str,
) -> FastAPI:
    config = get_config()
    store = StateStore(db_path)
    mold = json.loads(mold_path.read_text(encoding="utf-8"))
    tool_schemas = json.loads(schemas_path.read_text(encoding="utf-8"))
    domain_module = load_domain_module(logic_path)

    llm = LLMClient(config)
    mcp = AsyncMCPClient(
        mcp_url,
        app_token,
        client_name=f"{product_id}-app",
        client_version=version,
        timeout_s=15.0,
        max_retries=5,
    )
    ctx = AppContext(
        product_id=product_id,
        version=version,
        run_id=run_id,
        mold=mold,
        tool_schemas=tool_schemas,
        store=store,
        mcp=mcp,
        llm=llm,
    )

    app = FastAPI(title=f"{product_id} v{version}", version=version)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        await mcp.close()
        await llm.close()

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "product_id": product_id,
            "version": version,
            "mode": "generated_app_shell",
        }

    @app.post("/deliver")
    async def deliver(req: DeliverRequest) -> dict[str, Any]:
        ctx.reset_delivery_metrics()
        # Check ticket-level replay cache automatically for consistency on again-* re-deliveries
        ticket_id = str(req.payload.get("ticket_id") or "").strip() if req.kind == "ticket.created" else ""
        if ticket_id:
            cached_ticket = ctx.get_cached_ticket(ticket_id)
            if cached_ticket is not None:
                return {
                    "request_id": req.request_id,
                    "status": cached_ticket.get("status", "handled"),
                    "served_by_version": version,
                    "summary": cached_ticket.get("summary", f"Already handled {ticket_id}"),
                    "_meta": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0, "replayed": True},
                }

        try:
            out = await domain_module.handle_delivery(
                ctx,
                req.kind,
                req.virtual_now,
                req.payload,
            )
            if not isinstance(out, dict):
                out = {"status": "handled", "summary": str(out)[:500]}
            status = str(out.get("status") or "handled")
            if status not in {"handled", "deferred", "rejected"}:
                status = "handled"
            summary = str(out.get("summary") or f"Handled {req.kind} {req.request_id}")[:2000]
            result = {
                "request_id": req.request_id,
                "status": status,
                "served_by_version": version,
                "summary": summary,
                "_meta": {
                    "prompt_tokens": ctx.delivery_prompt_tokens,
                    "completion_tokens": ctx.delivery_completion_tokens,
                    "cost_usd": ctx.delivery_cost_usd,
                },
            }
            if ticket_id and status in {"handled", "deferred"}:
                ctx.save_cached_ticket(ticket_id, {"status": status, "summary": summary})
            return result
        except Exception as e:
            logger.exception("Unhandled error in domain_logic.handle_delivery(%s): %s: %s", req.request_id, type(e).__name__, e)
            return {
                "request_id": req.request_id,
                "status": "rejected",
                "served_by_version": version,
                "summary": f"Delivery execution error ({type(e).__name__}): {str(e)[:380]}",
                "_meta": {
                    "prompt_tokens": ctx.delivery_prompt_tokens,
                    "completion_tokens": ctx.delivery_completion_tokens,
                    "cost_usd": ctx.delivery_cost_usd,
                },
            }

    @app.post("/webhook")
    async def webhook(req: WebhookRequest) -> dict[str, Any]:
        if hasattr(domain_module, "handle_webhook"):
            try:
                res = await domain_module.handle_webhook(ctx, req.event)
                if isinstance(res, dict):
                    res.setdefault("received", True)
                    return res
            except Exception as e:
                logger.exception("Unhandled error in domain_logic.handle_webhook: %s", e)
                return {"received": True, "error": str(e)[:300]}
        return {"received": True, "type": req.event.get("type", "")}

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--product-id", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--mold-path", required=True)
    parser.add_argument("--schemas-path", required=True)
    parser.add_argument("--logic-path", required=True)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--app-token", required=True)
    args = parser.parse_args()

    app = create_app(
        product_id=args.product_id,
        version=args.version,
        run_id=args.run_id,
        db_path=Path(args.db_path),
        mold_path=Path(args.mold_path),
        schemas_path=Path(args.schemas_path),
        logic_path=Path(args.logic_path),
        mcp_url=args.mcp_url,
        app_token=args.app_token,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
