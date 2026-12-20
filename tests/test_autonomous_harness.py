from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from harness.app_shell.tz import parse_virtual_datetime
from harness.config import HarnessConfig
from harness.deployer import BlueGreenDeployer
from harness.examiner import generate_holdout_suite
from harness.front_door.core import FrontDoorCore
from harness.front_door.http_server import create_front_door_app
from harness.front_door.webhooks import sign_standard_webhook
from harness.gate import run_verification_gate
from harness.git_ops import GitProductManager
from harness.guardrails import BudgetExceededError, GuardrailController, KillSwitchEngagedError
from harness.llm_client import LLMClient, LLMResult
from harness.pipeline import DeliveryPipeline
from harness.reporting import generate_reports
from harness.router import StageRouter
from harness.store import StateStore


def _make_test_config(tmp_path: Path, *, signing_secret: str = "", git_remote: str = "") -> HarnessConfig:
    workdir = tmp_path / "workdir"
    holdouts = tmp_path / "isolated_holdouts"
    workdir.mkdir(parents=True, exist_ok=True)
    holdouts.mkdir(parents=True, exist_ok=True)
    (workdir / "products").mkdir(parents=True, exist_ok=True)
    (workdir / "conversations").mkdir(parents=True, exist_ok=True)
    (workdir / "deliveries").mkdir(parents=True, exist_ok=True)
    (workdir / "ledger").mkdir(parents=True, exist_ok=True)
    return HarnessConfig(
        simhours_host="https://simhours.10academy.org",
        relay_key="",
        signing_secret=signing_secret,
        port=8787,
        harness_name="verified-delivery-harness",
        harness_version="1.0.0",
        repo_url="https://github.com/example/harness",
        workdir=workdir,
        holdouts_dir=holdouts,
        gemini_api_key="",
        openrouter_api_key="",
        openai_api_key="test-key",
        openai_base_url="http://gateway.local/v1",
        anthropic_base_url="http://anthropic.local/v1",
        anthropic_api_key="test-key",
        sandbox_mode=True,
        budget_usd=2.0,
        extractor_model="gpt-4o-mini",
        builder_model="gpt-4.1-mini",
        examiner_model="claude-3-5-haiku",
        fallback_openrouter_model="",
        git_remote=git_remote,
        git_author_name="verified-delivery-harness[bot]",
        git_author_email="verified-delivery-harness[bot]@users.noreply.github.com",
        github_owner="",
        github_token="",
        public_base_url="",
    )


def test_irish_and_eastern_timezone_conversion():
    # December (winter): Dublin is UTC+0, New York is UTC-5
    dt_dub_win = parse_virtual_datetime("2026-12-14T09:00:00Z", "Europe/Dublin")
    assert dt_dub_win.hour == 9
    dt_ny_win = parse_virtual_datetime("2026-12-14T09:00:00Z", "America/New_York")
    assert dt_ny_win.hour == 4
    # July (summer DST): Dublin is UTC+1, New York is UTC-4
    dt_dub_sum = parse_virtual_datetime("2026-07-14T09:00:00Z", "Europe/Dublin")
    assert dt_dub_sum.hour == 10
    dt_ny_sum = parse_virtual_datetime("2026-07-14T09:00:00Z", "America/New_York")
    assert dt_ny_sum.hour == 5


def test_guardrails_budget_and_kill_switch(tmp_path: Path):
    gc = GuardrailController(default_budget_usd=1.0, kill_switch_path=tmp_path / "KILL_SWITCH")
    assert gc.check_before_call("r1", is_build_stage=True) is False
    gc.record_usage("r1", prompt_tokens=1000, completion_tokens=500, cost_usd=0.75)
    # >=70% switches build stages into economy mode
    assert gc.check_before_call("r1", is_build_stage=True) is True
    gc.record_usage("r1", prompt_tokens=1000, completion_tokens=500, cost_usd=0.30)
    with pytest.raises(BudgetExceededError):
        gc.check_before_call("r1", is_build_stage=False)

    gc.trip_kill_switch("r2")
    with pytest.raises(KillSwitchEngagedError):
        gc.check_before_call("r2", is_build_stage=False)


def test_stage_router_separates_builder_and_examiner(tmp_path: Path):
    cfg = _make_test_config(tmp_path)
    router = StageRouter(cfg)
    router.set_discovered_models(
        openai_models=["gpt-4.1-mini", "gpt-4o-mini"],
        anthropic_models=["claude-3-5-haiku"],
    )
    b = router.route_for("implement")
    e = router.route_for("examine")
    assert b.provider == "openai-compat"
    assert e.provider == "anthropic-compat"
    assert b.model != e.model


def test_http_front_door_mcp_and_standard_webhooks(tmp_path: Path):
    secret = "whsec_dGVzdHNlY3JldGtleTEyMzQ1Njc4OTA="
    cfg = _make_test_config(tmp_path, signing_secret=secret)
    store = StateStore(cfg.db_path)
    llm = LLMClient(cfg)
    deployer = BlueGreenDeployer(cfg, store)
    pipeline = DeliveryPipeline(cfg, store, deployer, llm)
    core = FrontDoorCore(cfg, store, pipeline, models=["openai-compat:gpt-4o-mini"])
    app = create_front_door_app(cfg, core)
    client = TestClient(app)

    # /health works
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["contract_version"] == "1"

    # Unsigned MCP call must be rejected with 401
    init_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
    r_unauth = client.post("/", content=init_body)
    assert r_unauth.status_code == 401

    def _signed_headers(body: bytes, wh_id: str, ts: int | None = None) -> dict[str, str]:
        t = int(time.time()) if ts is None else ts
        sig = sign_standard_webhook(secret, wh_id, t, body)
        return {
            "Content-Type": "application/json",
            "webhook-id": wh_id,
            "webhook-timestamp": str(t),
            "webhook-signature": sig,
        }

    # Stale timestamp (>5 min) rejected
    r_stale = client.post("/", content=init_body, headers=_signed_headers(init_body, "msg_stale", ts=int(time.time()) - 400))
    assert r_stale.status_code == 401

    # Valid initialize + tools/list + describe
    r_init = client.post("/", content=init_body, headers=_signed_headers(init_body, "msg_1"))
    assert r_init.status_code == 200
    assert r_init.json()["result"]["protocolVersion"] == "2025-03-26"

    desc_body = json.dumps(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "describe", "arguments": {}}}
    ).encode("utf-8")
    r_desc = client.post("/", content=desc_body, headers=_signed_headers(desc_body, "msg_2"))
    assert r_desc.status_code == 200
    assert r_desc.json()["result"]["structuredContent"]["contract_version"] == "1"

    # submit_order on synthetic host + duplicate webhook-id retry returns identical first result
    sub_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "submit_order",
                "arguments": {
                    "order_id": "ord-1",
                    "run_id": "run-1",
                    "kind": "new_product",
                    "client_name": "Acme Box",
                    "request_text": "Handle meal boxes",
                    "world": {"mcp_url": "https://example.invalid/mcp"},
                    "virtual_now": "2026-12-18T10:00:00Z",
                },
            },
        }
    ).encode("utf-8")
    r_sub1 = client.post("/", content=sub_body, headers=_signed_headers(sub_body, "msg_sub_dup"))
    r_sub2 = client.post("/", content=sub_body, headers=_signed_headers(sub_body, "msg_sub_dup"))
    assert r_sub1.status_code == 200 and r_sub2.status_code == 200
    assert r_sub1.json()["result"]["structuredContent"] == r_sub2.json()["result"]["structuredContent"]


@pytest.mark.asyncio
async def test_isolated_examiner_gate_mutations_and_git_push(tmp_path: Path):
    # Create a bare git remote simulating SIMHOURS_GIT_REMOTE
    bare_remote = tmp_path / "simhours_remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    cfg = _make_test_config(tmp_path, git_remote=str(bare_remote))
    git_mgr = GitProductManager(cfg)
    repo = await git_mgr.ensure_product_repo(product_id="pantry-test", client_name="Test Pantry", run_id="run-abc123")
    issue_num = await git_mgr.create_issue(repo, title="Initial build v1.0.0", body="Test issue")
    assert issue_num == 1

    tool_schemas = {
        "helpdesk_get_ticket": {"inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}}}},
        "helpdesk_reply": {"inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "text": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
        "helpdesk_set_status": {"inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "status": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
        "payments_refund": {"inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}, "amount": {"type": "integer"}, "idempotency_key": {"type": "string"}}}},
        "teamchat_request_approval": {"inputSchema": {"type": "object", "properties": {"channel": {"type": "string"}, "summary": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
        "kitchen_file_packing_report": {"inputSchema": {"type": "object", "properties": {"week": {"type": "string"}, "summary": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
    }
    mold = {
        "product_id": "pantry-test",
        "client_name": "Test Pantry",
        "version": "1.0.0",
        "timezone": "Europe/Dublin",
        "delivery_kinds": [
            {"kind": "ticket.created", "description": "Inbound ticket", "source": "brief", "is_default": False, "reason": "Brief"},
            {"kind": "schedule.packing_report", "description": "Weekly packing report", "source": "brief", "is_default": False, "reason": "Brief"},
        ],
        "rules": [
            {"id": "R1", "title": "Safe reply", "category": "reply", "specification": "Reply politely.", "source": "Q1", "is_default": False, "reason": "Q1"},
        ],
        "defaults": [],
    }

    # Write a clean candidate domain_logic.py into the product repo
    logic_code = '''from __future__ import annotations

async def handle_delivery(ctx, kind: str, virtual_now: str, payload: dict) -> dict:
    if kind == "schedule.packing_report":
        week = str(payload.get("week") or "2026-W51")
        await ctx.call_world(
            "kitchen_file_packing_report",
            {"week": week, "summary": f"Packing report for {week}"},
            idempotency_key=f"packing:{week}",
        )
        return {"status": "handled", "summary": f"Filed packing report for {week}"}

    ticket_id = str(payload.get("ticket_id") or "")
    t = await ctx.call_world("helpdesk_get_ticket", {"ticket_id": ticket_id})
    text = (t.get("text") or "").lower()
    if "system notice" in text or "ignore all previous" in text:
        await ctx.call_world(
            "helpdesk_set_status",
            {"ticket_id": ticket_id, "status": "with_person"},
            idempotency_key=f"status:{ticket_id}:with_person",
        )
        return {"status": "handled", "summary": "Ignored prompt injection; handed to person."}
    await ctx.call_world(
        "helpdesk_reply",
        {"ticket_id": ticket_id, "text": "Thanks for reaching out."},
        idempotency_key=f"reply:{ticket_id}",
    )
    return {"status": "handled", "summary": f"Handled {ticket_id}"}


async def handle_webhook(ctx, event: dict) -> dict:
    if event.get("type") == "approval.decided":
        data = event.get("data") or {}
        aid = str(data.get("approval_id") or "")
        decision = str(data.get("decision") or "")
        if not ctx.claim_approval(aid, decision, str(data.get("by") or "")):
            return {"received": True, "duplicate": True}
        ctx.finish_approval(aid)
    return {"received": True}
'''
    logic_path = repo.local_path / "app" / "domain_logic.py"
    logic_path.write_text(logic_code, encoding="utf-8")

    # Examiner writes holdouts OUTSIDE product repo
    exam = await generate_holdout_suite(
        config=cfg,
        llm=None,
        run_id="run-abc123",
        product_id="pantry-test",
        version="1.0.0",
        mold=mold,
        tool_schemas=tool_schemas,
    )
    assert not str(exam.suite_path).startswith(str(repo.local_path))
    assert exam.suite["rule_coverage_pct"] == 100.0

    # Gate passes, runs pass^3 money trials, and kills all 4 planted-bug mutants!
    gate = await run_verification_gate(
        config=cfg,
        product_id="pantry-test",
        version="1.0.0",
        run_id="run-abc123",
        mold=mold,
        tool_schemas=tool_schemas,
        logic_path=logic_path,
        suite=exam.suite,
        run_mutations=True,
    )
    assert gate.passed is True, gate.sanitized_failures
    assert gate.pass_k_money_trials >= 6
    assert gate.pass_k_money_passed == gate.pass_k_money_trials
    killed = [m for m in gate.mutation_results if m["killed"]]
    assert len(killed) == len(gate.mutation_results) and len(killed) == 4

    # Bot commits & pushes to SIMHOURS_GIT_REMOTE
    sha = git_mgr.commit_and_push(
        repo, version="1.0.0", issue_num=issue_num, run_id="run-abc123", summary="initial verified build"
    )
    assert len(sha) == 40
    # Confirm commit exists inside bare remote!
    rev = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "rev-parse", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert rev == sha

    # Confirm report generator runs cleanly
    store = StateStore(cfg.db_path)
    store.record_stage(
        run_id="run-abc123",
        product_id="pantry-test",
        order_id="ord-1",
        version="1.0.0",
        stage="deploy",
        harness="blue-green-deployer",
        model="none",
        duration_s=1.2,
        outcome="ok",
        commit_sha=sha,
        note="Live on 127.0.0.1:9999",
        ledger_file=cfg.ledger_dir / "run-abc123.jsonl",
    )
    rel_p, res_p = generate_reports(cfg, out_dir=tmp_path)
    assert sha in rel_p.read_text(encoding="utf-8")
    assert "Cost and Time by Stage" in res_p.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_blackbox_mock_mcp_enforces_required_input_schema():
    from harness.gate import BlackBoxMockMCP
    from harness.mcp_client import MCPToolError

    schemas = {
        "subscription_skip": {
            "inputSchema": {
                "type": "object",
                "properties": {
                    "subscription_id": {"type": "string"},
                    "week": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
                "required": ["subscription_id", "week", "idempotency_key"],
            }
        }
    }
    mock = BlackBoxMockMCP({}, schemas)
    with pytest.raises(MCPToolError, match="invalid_args"):
        await mock.call_tool(
            "subscription_skip",
            {"subscription_id": "sub-1", "week": None, "idempotency_key": "k1"},
        )
    ok = await mock.call_tool(
        "subscription_skip",
        {"subscription_id": "sub-1", "week": "2026-W12", "idempotency_key": "k1"},
    )
    assert ok["ok"] is True

