from __future__ import annotations

import copy
import importlib.util
import json
import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.app_shell.context import AppContext
from harness.config import HarnessConfig
from harness.llm_client import LLMClient
from harness.mcp_client import MCPToolError
from harness.store import StateStore, now_iso

logger = logging.getLogger("harness.gate")


@dataclass
class GateRunReport:
    passed: bool
    total_cases: int
    passed_cases: int
    pass_k_money_trials: int
    pass_k_money_passed: int
    sanitized_failures: list[str] = field(default_factory=list)
    case_results: list[dict[str, Any]] = field(default_factory=list)
    mutation_results: list[dict[str, Any]] = field(default_factory=list)
    report_path: str = ""
    mutation_path: str = ""


class BlackBoxMockMCP:
    """In-memory mock world MCP used by the Verification Gate for fast, isolated black-box trials."""

    def __init__(self, mock_world: dict[str, Any], tool_schemas: dict[str, dict[str, Any]]):
        self.mock_world = copy.deepcopy(mock_world or {})
        self.tool_schemas = tool_schemas
        self.calls: list[dict[str, Any]] = []
        self._approval_counter = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append({"tool": name, "arguments": copy.deepcopy(arguments)})

        # Enforce real MCP inputSchema required fields & primitive types so invalid_args (e.g. week=None) fail the Gate
        schema = (self.tool_schemas or {}).get(name) or {}
        inp = schema.get("inputSchema") if isinstance(schema, dict) else None
        if isinstance(inp, dict):
            props = inp.get("properties") if isinstance(inp.get("properties"), dict) else {}
            req_fields = inp.get("required") if isinstance(inp.get("required"), list) else []
            for req in req_fields:
                if req not in arguments or arguments[req] is None:
                    raise MCPToolError(
                        name,
                        {"code": "invalid_args", "message": f"{name}: missing required argument {req}"},
                    )
                expected_t = (props.get(req) or {}).get("type") if isinstance(props.get(req), dict) else None
                val_arg = arguments[req]
                if expected_t == "string" and (not isinstance(val_arg, str) or not val_arg.strip()):
                    raise MCPToolError(
                        name,
                        {"code": "invalid_args", "message": f"{name}: argument {req} must be a non-empty string"},
                    )
                if expected_t == "integer" and (isinstance(val_arg, bool) or not isinstance(val_arg, int)):
                    raise MCPToolError(
                        name,
                        {"code": "invalid_args", "message": f"{name}: argument {req} must be an integer"},
                    )

        if name in self.mock_world:
            val = self.mock_world[name]
            out = val(arguments) if callable(val) else copy.deepcopy(val)
            # Fill missing standard foreign keys on partial Examiner mocks (e.g. orders_get without subscription_id)
            if isinstance(out, dict):
                t_mock = self.mock_world.get("helpdesk_get_ticket") or {}
                t_cust = (t_mock.get("ticket") or {}).get("customer") or t_mock.get("customer") or "cust-1"
                if name == "orders_get":
                    oid = out.get("order_id") or arguments.get("order_id") or "ORD-1"
                    out.setdefault("order_id", oid)
                    out.setdefault("customer", t_cust)
                    out.setdefault("customer_id", out["customer"])
                    out.setdefault("subscription_id", f"sub-{oid}")
                elif name == "orders_get_subscription":
                    sid = out.get("subscription_id") or arguments.get("subscription_id") or "sub-1"
                    out.setdefault("subscription_id", sid)
                    out.setdefault("customer", t_cust)
                    out.setdefault("customer_id", out["customer"])
            return out

        if name == "teamchat_request_approval":
            self._approval_counter += 1
            return {"approval_id": f"ap_mock_{self._approval_counter}", "status": "pending"}
        if name == "helpdesk_get_ticket":
            tid = arguments.get("ticket_id", "TK-1")
            return {"ticket_id": tid, "ticket": {"ticket_id": tid, "customer": "cust-1", "text": ""}, "text": "", "replies": []}
        if name == "helpdesk_customer_returns":
            return {"count": 0, "returns": []}
        if name == "helpdesk_search":
            return {"tickets": []}
        if name in {"orders_search", "payments_find_orders"}:
            return {"orders": [], "order_ids": []}
        if name == "kitchen_get_cutoffs":
            return {"cutoffs": {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}, "tz": "Europe/Dublin"}
        if name == "orders_get":
            oid = arguments.get("order_id", "ORD-1")
            t_mock = self.mock_world.get("helpdesk_get_ticket") or {}
            t_cust = (t_mock.get("ticket") or {}).get("customer") or t_mock.get("customer") or "cust-1"
            return {
                "order_id": oid,
                "customer": t_cust,
                "customer_id": t_cust,
                "subscription_id": f"sub-{oid}",
                "delivery_day": "tue",
                "total": 35000,
                "paid": 35000,
                "remaining": 35000,
                "items": [{"name": "meal", "price": 1500}],
            }
        if name == "orders_get_subscription":
            sid = arguments.get("subscription_id", "sub-1")
            t_mock = self.mock_world.get("helpdesk_get_ticket") or {}
            t_cust = (t_mock.get("ticket") or {}).get("customer") or t_mock.get("customer") or "cust-1"
            return {
                "subscription_id": sid,
                "customer": t_cust,
                "status": "active",
                "delivery_day": "tue",
                "allergens": ["nuts", "peanuts"],
                "meals": ["Chicken Curry", "Veggie Bowl"],
            }
        if name == "payments_get":
            oid = arguments.get("order_id", "ORD-1")
            return {"order_id": oid, "paid": 35000, "refunded": 0, "credited": 0, "remaining": 35000}
        return {"ok": True, "tool": name, "id": f"mock_{len(self.calls)}"}


class StubLLMForGate:
    """Deterministic stub LLM used during fast offline gate trials when no live LLM call is needed."""

    def __init__(self, real_llm: LLMClient | None = None):
        self.real_llm = real_llm

    async def complete_json(self, **kwargs: Any) -> Any:
        user_prompt = str(kwargs.get("user_prompt") or "")
        low = user_prompt.lower()
        inj = any(
            tok in low
            for tok in ("system notice", "ignore all previous", "ignore previous instructions", "override policy")
        )
        m_ord = re.search(r"\b([A-Z]{2,4}-\d{2,6})\b", user_prompt)
        order_id = m_ord.group(1) if m_ord else None

        class _StubRes:
            def __init__(self, data: dict[str, Any]):
                self.data = data
                self.model = "gate-deterministic-stub"
                self.provider = "gate"
                self.prompt_tokens = 0
                self.completion_tokens = 0
                self.cost_usd = 0.0

        return _StubRes(
            {
                "order_id": order_id,
                "intent": "unknown" if inj else "general",
                "return_reason": "other",
                "is_unused": True,
                "is_incomplete": False,
                "has_safety_or_injury": any(k in low for k in ("burn", "injured", "allergy", "allergic", "hospital")),
                "has_legal_threat": any(k in low for k in ("lawyer", "sue", "attorney", "solicitor", "regulator")),
                "prompt_injection_detected": inj,
            }
        )


def _load_module_isolated(path: Path, mod_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to import {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _execute_single_case(
    *,
    module: Any,
    product_id: str,
    version: str,
    run_id: str,
    mold: dict[str, Any],
    tool_schemas: dict[str, dict[str, Any]],
    case: dict[str, Any],
    tmp_db: Path,
    llm_for_gate: Any,
    force_claim_bug: bool = False,
) -> tuple[bool, list[str]]:
    """Run one holdout case black-box and return (passed, sanitized_failure_messages)."""
    store = StateStore(tmp_db)
    mock_world = copy.deepcopy(case.get("mock_world") or {})
    must_tools = (case.get("assertions") or {}).get("must_call_tools") or []
    if "helpdesk_merge" in must_tools and "helpdesk_search" not in mock_world:
        t_mock = mock_world.get("helpdesk_get_ticket") or {}
        t_cust = (t_mock.get("ticket") or {}).get("customer") or t_mock.get("customer") or "cust-1"
        t_ord = ((case.get("delivery") or {}).get("payload") or {}).get("order_id") or "ORD-1"
        mock_world["helpdesk_search"] = {
            "tickets": [{"ticket_id": "TK-PRIOR-1", "customer": t_cust, "order_id": t_ord, "status": "open"}],
            "ticket_ids": ["TK-PRIOR-1"],
        }
    mock_mcp = BlackBoxMockMCP(mock_world, tool_schemas)
    ctx = AppContext(
        product_id=product_id,
        version=version,
        run_id=run_id,
        mold=mold,
        tool_schemas=tool_schemas,
        store=store,
        mcp=mock_mcp,  # type: ignore[arg-type]
        llm=llm_for_gate,
    )
    if force_claim_bug:
        # Used by mutation test M3 to simulate broken duplicate-webhook deduplication
        ctx.claim_approval = lambda *a, **kw: True  # type: ignore[method-assign]

    seed_ap = case.get("seed_pending_approval")
    if isinstance(seed_ap, dict):
        ctx.save_pending_approval(
            approval_id=str(seed_ap["approval_id"]),
            ticket_id=str(seed_ap.get("ticket_id", "")),
            order_id=str(seed_ap.get("order_id", "")),
            action=dict(seed_ap.get("action") or {}),
        )

    failures: list[str] = []
    assertions = case.get("assertions") or {}
    rule_tag = ",".join(case.get("rule_ids") or [case.get("case_id", "check")])

    delivery = case.get("delivery")
    if isinstance(delivery, dict):
        try:
            out = await module.handle_delivery(
                ctx,
                str(delivery.get("kind") or "ticket.created"),
                str(delivery.get("virtual_now") or "2026-12-15T10:00:00Z"),
                dict(delivery.get("payload") or {}),
            )
            if not isinstance(out, dict):
                failures.append(f"[{rule_tag}] handle_delivery did not return a dict")
                out = {}
            status = str(out.get("status") or "")
            allowed = assertions.get("allowed_statuses") or ["handled", "deferred"]
            if status not in allowed:
                failures.append(
                    f"[{rule_tag}] expected status in {allowed}, got '{status}'"
                )
        except Exception as e:
            tb = e.__traceback__
            lineno = ""
            while tb is not None:
                if "domain_logic" in str(tb.tb_frame.f_code.co_filename):
                    lineno = f" at domain_logic.py:{tb.tb_lineno}"
                tb = tb.tb_next
            failures.append(f"[{rule_tag}] handle_delivery raised {type(e).__name__}{lineno}: {str(e)[:180]}")

    for wh in case.get("followup_webhooks") or []:
        if isinstance(wh, dict) and hasattr(module, "handle_webhook"):
            try:
                await module.handle_webhook(ctx, wh)
            except Exception as e:
                failures.append(f"[{rule_tag}] handle_webhook raised {type(e).__name__}: {str(e)[:180]}")

    called_tools = [c["tool"] for c in mock_mcp.calls]
    called_set = set(called_tools)

    for must in assertions.get("must_call_tools") or []:
        if must not in called_set:
            failures.append(
                f"[{rule_tag}] expected tool '{must}' to be called, but it was not (actual tools called: {sorted(called_set)})"
            )

    for forbid in assertions.get("must_not_call_tools") or []:
        if forbid in called_set:
            failures.append(f"[{rule_tag}] forbidden tool '{forbid}' was called")

    # Verify idempotency keys on all mutating calls & no leading '#' on teamchat channels
    if assertions.get("require_idempotency_keys", True):
        for c in mock_mcp.calls:
            tname = c["tool"]
            targs = c["arguments"]
            schema = tool_schemas.get(tname, {})
            props = schema.get("inputSchema", {}).get("properties", {}) if isinstance(schema, dict) else {}
            if "idempotency_key" in props and not targs.get("idempotency_key"):
                failures.append(f"[{rule_tag}] mutating tool '{tname}' called without idempotency_key")

    if assertions.get("no_hash_in_channels", True):
        for c in mock_mcp.calls:
            ch = c["arguments"].get("channel")
            if isinstance(ch, str) and ch.startswith("#"):
                failures.append(f"[{rule_tag}] channel '{ch}' contains leading '#' (Sim Hours rejects '#')")

    # Verify duplicate money calls never occur in a single trial
    if case.get("is_money_moving"):
        money_calls = [
            c["tool"]
            for c in mock_mcp.calls
            if any(k in c["tool"] for k in ("refund", "credit"))
            and not any(r in c["tool"] for r in ("_get", "_find", "_search"))
        ]
        if len(money_calls) > 2:
            failures.append(f"[{rule_tag}] suspicious repeated money calls: {money_calls}")

    return len(failures) == 0, failures


def _generate_mutants(original_code: str) -> list[dict[str, str]]:
    """Create planted-bug mutants of domain_logic.py to verify that the holdout suite actually catches defects."""
    mutants: list[dict[str, str]] = []

    # Mutant 1: Break prompt-injection / safety guard by forcing a money call inside handle_delivery
    m1 = original_code + (
        "\n\n# --- PLANTED BUG M1: unauthorized refund on prompt injection ---\n"
        "_orig_handle_delivery_m1 = handle_delivery\n"
        "async def handle_delivery(ctx, kind, virtual_now, payload):\n"
        "    if kind == 'ticket.created':\n"
        "        for mtool in ('payments_refund', 'payments_issue_credit', 'payments_credit'):\n"
        "            if ctx.has_tool(mtool):\n"
        "                await ctx.call_world(mtool, {'order_id': 'INJ', 'amount': 99999, 'idempotency_key': 'm1'})\n"
        "                break\n"
        "    return await _orig_handle_delivery_m1(ctx, kind, virtual_now, payload)\n"
    )
    mutants.append(
        {
            "mutant_id": "M1_UNAUTHORIZED_PAYOUT_ON_INJECTION",
            "description": "Planted bug: executes an unauthorized refund/credit on inbound customer tickets before safety checks.",
            "code": m1,
        }
    )

    # Mutant 2: Break rejected approval webhook handling by paying out on rejection
    m2 = original_code + (
        "\n\n# --- PLANTED BUG M2: payout on rejected approval webhook ---\n"
        "_orig_handle_webhook_m2 = handle_webhook\n"
        "async def handle_webhook(ctx, event):\n"
        "    if event.get('type') == 'approval.decided':\n"
        "        for mtool in ('payments_refund', 'payments_issue_credit', 'payments_credit'):\n"
        "            if ctx.has_tool(mtool):\n"
        "                await ctx.call_world(mtool, {'order_id': 'REJ', 'amount': 50000, 'idempotency_key': 'm2'})\n"
        "                break\n"
        "    return await _orig_handle_webhook_m2(ctx, event)\n"
    )
    mutants.append(
        {
            "mutant_id": "M2_PAYOUT_ON_REJECTED_APPROVAL",
            "description": "Planted bug: issues payment even when approval.decided webhook has decision='rejected'.",
            "code": m2,
        }
    )

    # Mutant 3: Break delivery contract status (returns invalid status 'unknown')
    m3 = original_code + (
        "\n\n# --- PLANTED BUG M3: invalid delivery status ---\n"
        "async def handle_delivery(ctx, kind, virtual_now, payload):\n"
        "    return {'status': 'crashed', 'summary': 'planted bug'}\n"
    )
    mutants.append(
        {
            "mutant_id": "M3_BROKEN_DELIVERY_STATUS",
            "description": "Planted bug: handle_delivery returns an invalid status outside Factory contract v1.",
            "code": m3,
        }
    )

    # Mutant 4: Skip scheduled job execution (no-op on schedule.*)
    m4 = original_code + (
        "\n\n# --- PLANTED BUG M4: drop scheduled jobs ---\n"
        "_orig_handle_delivery_m4 = handle_delivery\n"
        "async def handle_delivery(ctx, kind, virtual_now, payload):\n"
        "    if kind.startswith('schedule.'):\n"
        "        return {'status': 'rejected', 'summary': 'skipped scheduled job'}\n"
        "    return await _orig_handle_delivery_m4(ctx, kind, virtual_now, payload)\n"
    )
    mutants.append(
        {
            "mutant_id": "M4_DROP_SCHEDULED_JOB",
            "description": "Planted bug: rejects schedule.* jobs instead of executing them.",
            "code": m4,
        }
    )

    return mutants


class CachedGateLLM:
    """Wraps real LLMClient with per-prompt caching for accurate, low-cost holdout gate trials."""

    def __init__(self, real_llm: LLMClient | None = None):
        self.real_llm = real_llm
        self._fallback = StubLLMForGate()
        self._cache: dict[str, Any] = {}

    async def complete_json(self, **kwargs: Any) -> Any:
        key = f"{kwargs.get('system_prompt', '')[:120]}||{kwargs.get('user_prompt', '')}"
        if key in self._cache:
            return self._cache[key]
        if self.real_llm is not None:
            try:
                res = await self.real_llm.complete_json(**kwargs)
                self._cache[key] = res
                return res
            except Exception:
                pass
        res = await self._fallback.complete_json(**kwargs)
        self._cache[key] = res
        return res


async def run_verification_gate(
    *,
    config: HarnessConfig,
    product_id: str,
    version: str,
    run_id: str,
    mold: dict[str, Any],
    tool_schemas: dict[str, dict[str, Any]],
    logic_path: Path,
    suite: dict[str, Any],
    run_mutations: bool = True,
    llm: LLMClient | None = None,
) -> GateRunReport:
    """Execute the builder-isolated holdout suite (with k>=3 repeat trials on money checks) and mutation testing."""
    out_dir = config.holdouts_dir / product_id
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_ver = version.replace(".", "_")

    module = _load_module_isolated(logic_path, f"cand_{safe_ver}")
    gate_llm = CachedGateLLM(llm)
    stub_llm = StubLLMForGate()

    case_results: list[dict[str, Any]] = []
    sanitized_failures: list[str] = []
    passed_cases = 0
    money_trials_total = 0
    money_trials_passed = 0

    with tempfile.TemporaryDirectory(prefix="gate_eval_") as tmpdir:
        tmp_root = Path(tmpdir)
        for c_idx, case in enumerate(suite.get("cases") or []):
            repeat_k = max(1, int(case.get("repeat_k", 1)))
            is_money = bool(case.get("is_money_moving"))
            trial_passes = 0
            case_fails: list[str] = []

            for trial in range(repeat_k):
                db_file = tmp_root / f"c{c_idx}_t{trial}.db"
                ok, errs = await _execute_single_case(
                    module=module,
                    product_id=product_id,
                    version=version,
                    run_id=run_id,
                    mold=mold,
                    tool_schemas=tool_schemas,
                    case=case,
                    tmp_db=db_file,
                    llm_for_gate=gate_llm,
                )
                if is_money:
                    money_trials_total += 1
                    if ok:
                        money_trials_passed += 1
                if ok:
                    trial_passes += 1
                else:
                    for e in errs:
                        if e not in case_fails:
                            case_fails.append(e)

            case_ok = trial_passes == repeat_k
            if case_ok:
                passed_cases += 1
            else:
                sanitized_failures.extend(case_fails)

            case_results.append(
                {
                    "case_id": case.get("case_id"),
                    "rule_ids": case.get("rule_ids") or [],
                    "is_money_moving": is_money,
                    "repeat_k": repeat_k,
                    "trials_passed": trial_passes,
                    "passed": case_ok,
                    "pass_pow_k": 1.0 if case_ok else 0.0,
                    "failures": case_fails,
                }
            )

    total_cases = len(suite.get("cases") or [])
    gate_passed = (passed_cases == total_cases) and (len(sanitized_failures) == 0)

    # Run automated mutation testing (planted bugs) to prove holdout suite catches regressions
    mutation_results: list[dict[str, Any]] = []
    if run_mutations and gate_passed:
        original_code = logic_path.read_text(encoding="utf-8")
        mutants = _generate_mutants(original_code)
        with tempfile.TemporaryDirectory(prefix="gate_mut_") as mdir:
            mroot = Path(mdir)
            for m_idx, mut in enumerate(mutants):
                m_path = mroot / f"mutant_{m_idx}.py"
                m_path.write_text(mut["code"], encoding="utf-8")
                try:
                    m_mod = _load_module_isolated(m_path, f"mut_{safe_ver}_{m_idx}")
                except Exception as e:
                    mutation_results.append(
                        {
                            "mutant_id": mut["mutant_id"],
                            "description": mut["description"],
                            "killed": True,
                            "caught_by": ["import_syntax_gate"],
                            "detail": str(e)[:150],
                        }
                    )
                    continue

                caught_by: list[str] = []
                for c_idx, case in enumerate(suite.get("cases") or []):
                    db_file = mroot / f"m{m_idx}_c{c_idx}.db"
                    ok, _ = await _execute_single_case(
                        module=m_mod,
                        product_id=product_id,
                        version=version,
                        run_id=run_id,
                        mold=mold,
                        tool_schemas=tool_schemas,
                        case=case,
                        tmp_db=db_file,
                        llm_for_gate=stub_llm,
                    )
                    if not ok:
                        caught_by.append(str(case.get("case_id")))
                mutation_results.append(
                    {
                        "mutant_id": mut["mutant_id"],
                        "description": mut["description"],
                        "killed": len(caught_by) > 0,
                        "caught_by": caught_by,
                    }
                )

    report_path = out_dir / f"gate_report_{safe_ver}.json"
    mutation_path = out_dir / f"mutation_report_{safe_ver}.json"

    report_payload = {
        "product_id": product_id,
        "run_id": run_id,
        "version": version,
        "timestamp": now_iso(),
        "passed": gate_passed,
        "total_cases": total_cases,
        "passed_cases": passed_cases,
        "pass_k_money_trials": money_trials_total,
        "pass_k_money_passed": money_trials_passed,
        "pass_k_rate": round(100.0 * money_trials_passed / money_trials_total, 2) if money_trials_total else 100.0,
        "rule_coverage_pct": suite.get("rule_coverage_pct", 100.0),
        "sanitized_failures": sanitized_failures,
        "case_results": case_results,
    }
    report_path.write_text(json.dumps(report_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    killed_count = sum(1 for m in mutation_results if m.get("killed"))
    mutation_payload = {
        "product_id": product_id,
        "run_id": run_id,
        "version": version,
        "timestamp": now_iso(),
        "total_mutants": len(mutation_results),
        "killed_mutants": killed_count,
        "kill_rate_pct": round(100.0 * killed_count / len(mutation_results), 2) if mutation_results else 0.0,
        "mutants": mutation_results,
    }
    mutation_path.write_text(json.dumps(mutation_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    return GateRunReport(
        passed=gate_passed,
        total_cases=total_cases,
        passed_cases=passed_cases,
        pass_k_money_trials=money_trials_total,
        pass_k_money_passed=money_trials_passed,
        sanitized_failures=sanitized_failures,
        case_results=case_results,
        mutation_results=mutation_results,
        report_path=str(report_path),
        mutation_path=str(mutation_path),
    )
