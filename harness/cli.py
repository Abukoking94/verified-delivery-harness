from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import uvicorn

from harness.config import get_config
from harness.deployer import BlueGreenDeployer
from harness.front_door.core import FrontDoorCore
from harness.front_door.http_server import create_front_door_app
from harness.front_door.relay import RelayRunner
from harness.llm_client import LLMClient
from harness.pipeline import DeliveryPipeline
from harness.reporting import generate_reports
from harness.store import StateStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("harness.cli")


def _build_runtime():
    config = get_config()
    store = StateStore(config.db_path)
    llm = LLMClient(config)
    deployer = BlueGreenDeployer(config, store)
    pipeline = DeliveryPipeline(config, store, deployer, llm)
    core = FrontDoorCore(config, store, pipeline, models=llm.available_models())
    return config, store, llm, deployer, pipeline, core


async def run_relay(concurrency: int, wait_s: int, resume_run_id: str = "") -> None:
    config, store, llm, deployer, pipeline, core = _build_runtime()
    # Over Relay transport, mark_build_complete MUST omit webhook_url and endpoints
    core.http_base_url = ""
    runner = RelayRunner(config, core, concurrency=concurrency, wait_s=wait_s)

    if resume_run_id:
        import json as _json
        with store._conn() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE run_id = ? AND kind = 'new_product' ORDER BY created_at DESC LIMIT 1",
                (resume_run_id,),
            ).fetchone()
        if row:
            order = dict(row)
            raw_oid = order["order_id"].split(":", 1)[-1]
            logger.info("Resuming open order %s for run %s (%s)", raw_oid, resume_run_id, order["product_id"])
            task = asyncio.create_task(
                pipeline.run_order(
                    order_id=raw_oid,
                    run_id=resume_run_id,
                    kind=order["kind"],
                    product_id=order["product_id"],
                    client_name=order["client_name"],
                    request_text=order["request_text"],
                    virtual_now=order["virtual_now"],
                    world=_json.loads(order["world_json"]),
                    http_base_url="",
                )
            )
            core._bg_tasks.add(task)
            task.add_done_callback(core._bg_tasks.discard)

    loop = asyncio.get_running_loop()

    def _handle_stop(*_: object) -> None:
        logger.info("Shutdown signal received; stopping relay and draining deployed apps...")
        runner.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_stop)
        except NotImplementedError:
            signal.signal(sig, lambda *_: _handle_stop())

    try:
        await runner.run_forever()
    finally:
        await core.close()
        await llm.close()
        deployer.shutdown_all()


def run_http_server(host: str, port: int) -> None:
    config, _, llm, deployer, _, core = _build_runtime()
    app = create_front_door_app(config, core)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        await core.close()
        await llm.close()
        deployer.shutdown_all()

    logger.info(
        "Starting Streamable HTTP MCP front door on http://%s:%d (sandbox_mode=%s)",
        host,
        port,
        config.sandbox_mode,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


def main() -> None:
    parser = argparse.ArgumentParser(description="TRP2 Week 2 Verified Delivery Harness")
    sub = parser.add_subparsers(dest="command", required=True)

    p_relay = sub.add_parser("relay", help="Connect outbound to Sim Hours via Relay transport")
    p_relay.add_argument("--concurrency", type=int, default=3, help="Concurrent relay pollers (1-4)")
    p_relay.add_argument("--wait-s", type=int, default=20, help="Long-poll wait_s (0-25)")
    p_relay.add_argument("--resume-run-id", default="", help="Resume an open Phase 1 run from SQLite on startup")

    p_serve = sub.add_parser("serve", help="Serve Streamable HTTP MCP front door on $PORT (HTTPS / Sandbox)")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=None)

    sub.add_parser("report", help="Generate RELEASES.md and RESULTS.md directly from ledger/ and deliveries/")

    args = parser.parse_args()
    if args.command == "relay":
        try:
            asyncio.run(run_relay(args.concurrency, args.wait_s, resume_run_id=args.resume_run_id))
        except KeyboardInterrupt:
            sys.exit(0)
    elif args.command == "serve":
        cfg = get_config()
        run_http_server(args.host, args.port or cfg.port)
    elif args.command == "report":
        cfg = get_config()
        generate_reports(cfg)


if __name__ == "__main__":
    main()
