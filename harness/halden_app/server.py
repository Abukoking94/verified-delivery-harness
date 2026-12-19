from __future__ import annotations

import argparse
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from harness.config import get_config
from harness.halden_app.executor import HaldenAppExecutor
from harness.halden_app.policy import PolicyConfig
from harness.llm_client import LLMClient
from harness.mcp_client import AsyncMCPClient
from harness.store import StateStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("harness.halden.server")


class DeliverRequest(BaseModel):
    request_id: str
    product_id: str
    kind: str
    virtual_now: str
    payload: dict[str, Any] = {}


class WebhookRequest(BaseModel):
    webhook_id: str = ""
    event: dict[str, Any]


def create_app(
    *,
    product_id: str,
    version: str,
    db_path: Path,
    policy_path: Path,
    mcp_url: str,
    app_token: str,
    schemas_path: Path,
) -> FastAPI:
    policy = PolicyConfig.from_dict(json.loads(policy_path.read_text(encoding="utf-8")))
    schemas = json.loads(schemas_path.read_text(encoding="utf-8")) if schemas_path.exists() else {}
    config = get_config()
    store = StateStore(db_path)
    mcp = AsyncMCPClient(
        mcp_url,
        app_token,
        client_name=f"{product_id}-app",
        client_version=version,
        timeout_s=45.0,
        max_retries=5,
    )
    llm = LLMClient(config)
    executor = HaldenAppExecutor(
        product_id=product_id,
        version=version,
        policy=policy,
        store=store,
        mcp=mcp,
        tool_schemas=schemas,
        llm=llm,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("Starting deployed app product=%s version=%s", product_id, version)
        yield
        await llm.close()
        await mcp.close()

    app = FastAPI(title=f"HaldenApp-{product_id}-{version}", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "product_id": product_id,
            "version": version,
            "approval_limit_cents": policy.approval_limit_cents,
            "holiday_window_days": policy.holiday_window_days,
        }

    @app.post("/deliver")
    async def deliver(req: DeliverRequest) -> dict[str, Any]:
        try:
            return await executor.handle_delivery(
                request_id=req.request_id,
                kind=req.kind,
                virtual_now=req.virtual_now,
                payload=req.payload,
            )
        except Exception as e:
            logger.exception("Error processing delivery %s: %s", req.request_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/webhook")
    async def webhook(req: WebhookRequest) -> dict[str, Any]:
        try:
            return await executor.handle_webhook(req.event)
        except Exception as e:
            logger.exception("Error processing webhook %s: %s", req.webhook_id, e)
            raise HTTPException(status_code=500, detail=str(e))

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--product-id", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--policy-path", required=True)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--app-token", required=True)
    parser.add_argument("--schemas-path", required=True)
    args = parser.parse_args()

    app = create_app(
        product_id=args.product_id,
        version=args.version,
        db_path=Path(args.db_path),
        policy_path=Path(args.policy_path),
        mcp_url=args.mcp_url,
        app_token=args.app_token,
        schemas_path=Path(args.schemas_path),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
