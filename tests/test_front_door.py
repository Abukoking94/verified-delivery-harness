from __future__ import annotations

import base64
import time
from pathlib import Path

import pytest

from harness.config import HarnessConfig
from harness.deployer import BlueGreenDeployer
from harness.front_door.core import FrontDoorCore
from harness.front_door.webhooks import sign_standard_webhook, verify_standard_webhook
from harness.llm_client import LLMClient
from harness.pipeline import DeliveryPipeline
from harness.store import StateStore


def _make_config(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        simhours_host="https://simhours.10academy.org",
        relay_key="swrelay.v1.test",
        signing_secret="whsec_" + base64.b64encode(b"supersecretkey123456").decode("ascii"),
        port=8787,
        harness_name="test-harness",
        harness_version="0.1.0",
        repo_url="",
        workdir=tmp_path,
        gemini_api_key="",
        openrouter_api_key="",
        openai_api_key="",
        openai_base_url="",
        extractor_model="gemini-2.5-flash",
        fallback_openrouter_model="google/gemini-2.0-flash-exp:free",
    )


def test_standard_webhooks_signature_verification():
    secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
    body = b'{"jsonrpc":"2.0","method":"tools/call"}'
    now = int(time.time())
    sig = sign_standard_webhook(secret, "msg_123", now, body)

    ok, reason = verify_standard_webhook(
        secret=secret, webhook_id="msg_123", timestamp_str=str(now), signature_header=sig, raw_body=body, now_ts=now
    )
    assert ok and reason == "ok"

    # Reject timestamp > 5 minutes off
    ok_old, reason_old = verify_standard_webhook(
        secret=secret,
        webhook_id="msg_123",
        timestamp_str=str(now - 301),
        signature_header=sign_standard_webhook(secret, "msg_123", now - 301, body),
        raw_body=body,
        now_ts=now,
    )
    assert not ok_old and reason_old == "timestamp_out_of_tolerance"

    # Reject tampered body
    ok_bad, reason_bad = verify_standard_webhook(
        secret=secret,
        webhook_id="msg_123",
        timestamp_str=str(now),
        signature_header=sig,
        raw_body=body + b" ",
        now_ts=now,
    )
    assert not ok_bad and reason_bad == "invalid_signature"


@pytest.mark.asyncio
async def test_contract_check_synthetic_world_and_idempotency(tmp_path: Path):
    cfg = _make_config(tmp_path)
    store = StateStore(cfg.db_path)
    llm = LLMClient(cfg)
    deployer = BlueGreenDeployer(cfg, store)
    pipeline = DeliveryPipeline(cfg, store, deployer, llm)
    core = FrontDoorCore(cfg, store, pipeline)

    try:
        # 1. describe
        desc = core.describe()
        assert desc["contract_version"] == "1"
        assert desc["name"] == "test-harness"

        # 2. submit_order with synthetic world URL (Check contract)
        order_args = {
            "order_id": "ord-chk-1",
            "run_id": "run-chk-1",
            "kind": "new_product",
            "client_name": "Contract Check",
            "request_text": "Smoke test order",
            "virtual_now": "2026-12-15T08:00:00Z",
            "world": {
                "mcp_url": "http://contract-check.invalid/mcp",
                "factory_token": "tok_f",
                "app_token": "tok_a",
            },
        }
        r1 = await core.submit_order(order_args, webhook_id="wh-sub-1")
        assert r1["accepted"] is True
        pid = r1["product_id"]

        # Retry with SAME webhook_id (and/or same order_id) returns first result without error
        r2 = await core.submit_order(order_args, webhook_id="wh-sub-1")
        assert r2 == r1
        r3 = await core.submit_order(order_args, webhook_id="wh-sub-2")
        assert r3 == r1

        # 3. order_status -> release MUST be a string
        st = core.order_status({"order_id": "ord-chk-1"})
        assert st["state"] == "live"
        assert isinstance(st["release"], str) and st["release"] == "1.0.0"

        # 4. deliver + duplicate request_id + duplicate webhook_id
        d_args = {
            "product_id": pid,
            "request_id": "req-1",
            "kind": "ticket.created",
            "virtual_now": "2026-12-15T09:00:00Z",
            "payload": {"ticket_id": "T1"},
        }
        d1 = await core.deliver(d_args, webhook_id="wh-del-1")
        assert d1["request_id"] == "req-1"
        assert d1["status"] == "handled"
        assert d1["served_by_version"] == "1.0.0"

        d2 = await core.deliver(d_args, webhook_id="wh-del-1")
        assert d2 == d1
        d3 = await core.deliver(d_args, webhook_id="wh-del-2")
        assert d3 == d1

        # 5. change order
        ch_args = {
            "order_id": "ord-chk-2",
            "run_id": "run-chk-1",
            "kind": "change",
            "product_id": pid,
            "client_name": "Contract Check",
            "request_text": "Approval limit drops to $150.",
            "virtual_now": "2026-12-15T10:00:00Z",
            "world": {"mcp_url": "http://contract-check.invalid/mcp"},
        }
        c1 = await core.submit_order(ch_args, webhook_id="wh-chg-1")
        assert c1["accepted"] is True
        st2 = core.order_status({"order_id": "ord-chk-2"})
        assert st2["state"] == "live"
        assert st2["release"] == "1.1.0"
    finally:
        await core.close()
        await llm.close()
        deployer.shutdown_all()
