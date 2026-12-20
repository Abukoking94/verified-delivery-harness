from __future__ import annotations

import ast
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from harness.llm_client import LLMClient, extract_code_block

logger = logging.getLogger("harness.builder")

APP_CONTEXT_API_SPEC = """`ctx` API:
- `ctx.product_id`, `ctx.version`, `ctx.mold`, `ctx.tool_schemas`, `ctx.has_tool(name)`
- `ctx.parse_dt(iso_str, tz_name=None) -> datetime` (NEVER call datetime.now()!)
- `await ctx.call_world(tool_name, arguments, *, idempotency_key=None) -> Any` (auto-retries 503s, strips '#' from channels, deduplicates via SQLite)
- `await ctx.extract_json(*, instructions, untrusted_text, context_data=None) -> dict` (ALWAYS pass non-empty `instructions` with exact allowed `intent` enum values; match `.lower().strip()` defensively!)
- SYNC SQLite helpers (DO NOT `await`!):
  `ctx.save_pending_approval(approval_id=..., ticket_id=..., order_id=..., action={...})`
  `ctx.get_pending_approval(approval_id) -> dict|None` (`action_json` is ALREADY a Python `dict`!)
  `ctx.claim_approval(approval_id, decision, decided_by) -> bool` (if False: duplicate webhook, return immediately!)
  `ctx.finish_approval(approval_id, status='completed')`
  `ctx.get_kv(key)` / `ctx.set_kv(key, value)`"""


@dataclass
class PlanResult:
    plan_markdown: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    model_used: str = ""


@dataclass
class BuildResult:
    code: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    model_used: str = ""


def _service_schemas_for_prompt(tool_schemas: dict[str, dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, schema in sorted(tool_schemas.items()):
        if name in {"view", "ask_person", "mark_build_complete", "report_change_live", "practice_reset"}:
            continue
        inp = schema.get("inputSchema") or {}
        props = inp.get("properties") or {}
        compact_props = {
            k: (v.get("type") or "any") + (f" enum={v['enum']}" if isinstance(v, dict) and v.get("enum") else "")
            for k, v in props.items()
            if isinstance(v, dict)
        }
        out[name] = {
            "desc": (schema.get("description") or "")[:60],
            "params": compact_props,
            "req": inp.get("required") or [],
        }
    return out


def validate_generated_python(
    code: str,
    *,
    tool_schemas: dict[str, dict[str, Any]] | None = None,
    mold: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Static AST + completeness validation: valid syntax, required entrypoints, no forbidden imports, no stubs, tool coverage."""
    try:
        tree = ast.parse(code)
        compile(code, "domain_logic.py", "exec")
    except SyntaxError as e:
        return False, f"SyntaxError at line {e.lineno}: {e.msg}"

    async_funcs = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
    }
    if "handle_delivery" not in async_funcs:
        return False, "Missing `async def handle_delivery(ctx, kind, virtual_now, payload)`"
    if "handle_webhook" not in async_funcs:
        return False, "Missing `async def handle_webhook(ctx, event)`"

    # Prevent generated code from touching wall-clock time, non-deterministic UUIDs, or external network/filesystem directly
    forbidden_modules = {"requests", "urllib", "socket", "subprocess", "shutil", "pathlib", "os", "uuid"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in forbidden_modules:
                    return False, f"Forbidden import `{alias.name}` in domain_logic.py"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in forbidden_modules:
                return False, f"Forbidden import `from {node.module}` in domain_logic.py"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "extract_json":
            for kw in node.keywords:
                if kw.arg == "instructions" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    if len(kw.value.value.strip()) < 20:
                        return False, "ctx.extract_json(instructions=...) MUST specify a concrete non-empty JSON schema (not empty string!)"

    if "ticket.created" in code and "helpdesk_get_ticket" not in code:
        return False, "ticket.created handler MUST call `await ctx.call_world('helpdesk_get_ticket', {'ticket_id': ticket_id})` to read the message text (payload only has ticket_id/order_id!)"

    if "ticket.created" in code and "extract_json" not in code:
        return False, "ticket.created handler MUST use `await ctx.extract_json(instructions=..., untrusted_text=...)` to parse customer intent/entities (do NOT rely only on rigid keyword checks like `'address change' in text`!)"

    if re.search(r"(?im)^\s*#\s*(TODO|FIXME|execute stored action)", code):
        return False, "Placeholder comments (`# TODO` / `# FIXME` / `# Execute stored action`) are forbidden — write complete working code!"

    if re.search(r"\b(?:datetime\.(?:now|utcnow)|date\.today)\s*\(", code):
        return False, "Wall-clock time (`datetime.now()`, `datetime.utcnow()`, `date.today()`) is FORBIDDEN — use `ctx.parse_dt(virtual_now, tz)` and `payload.get('week')`!"

    if re.search(r"idempotency_key[^\n]*\bhash\s*\(", code):
        return False, "Do NOT use Python's randomized `hash()` inside `idempotency_key` — use deterministic strings from ticket_id/order_id/approval_id!"

    if re.search(r"['\"]sub_123['\"]|['\"]Chef Choice['\"]|#\s*This is a simplification|omitted for brevity|subscription_update_address", code):
        return False, "Hardcoded placeholder IDs/stubs (`'sub_123'`, `'Chef Choice'`, `omitted for brevity`, `subscription_update_address`) are FORBIDDEN — use exact tool names from `tools` and compute real prices/IDs from `orders_get`/`payments_get`!"

    if re.search(r"\bawait\s+ctx\.(save_pending_approval|get_pending_approval|get_pending_approval_by_ticket|claim_approval|finish_approval|get_kv|set_kv)\b", code):
        return False, "SQLite ctx helpers (save_pending_approval, claim_approval, finish_approval, get_pending_approval, get_kv, set_kv) are SYNCHRONOUS — do NOT `await` them!"

    if tool_schemas:
        mutating_tools = [
            name
            for name, schema in sorted(tool_schemas.items())
            if name not in {"view", "ask_person", "mark_build_complete", "report_change_live", "practice_reset"}
            and "idempotency_key" in ((schema.get("inputSchema") or {}).get("properties") or {})
        ]
        missing_tools = [t for t in mutating_tools if t not in code]
        if len(mutating_tools) >= 4 and len(missing_tools) > max(1, len(mutating_tools) // 6):
            return (
                False,
                f"Incomplete implementation — you MUST implement real handlers calling ALL mutating service tools in service_tool_schemas! Missing tools: {missing_tools}",
            )

    if mold:
        missing_scheds = [
            str(dk.get("kind"))
            for dk in (mold.get("delivery_kinds") or [])
            if isinstance(dk, dict)
            and str(dk.get("kind", "")).startswith("schedule.")
            and str(dk.get("kind")) not in code
        ]
        if missing_scheds:
            return False, f"Missing handlers for scheduled delivery kinds in mold.delivery_kinds: {missing_scheds}"

    return True, "ok"


async def generate_plan(
    *,
    llm: LLMClient,
    run_id: str,
    mold: dict[str, Any],
    tool_schemas: dict[str, dict[str, Any]],
) -> PlanResult:
    """Stage `plan`: design the deterministic domain architecture before writing code."""
    system_prompt = (
        "You are a principal software architect designing a deterministic, verified operations app "
        "from a Product Mold and exact MCP tool schemas.\n"
        "Write a crisp, concrete engineering PLAN.md covering:\n"
        "1. Delivery kinds handled (`ticket.created`, any `schedule.*` jobs) and their exact execution flow.\n"
        "2. Extraction schema (what narrow structured JSON fields `ctx.extract_json` extracts from customer text, "
        "plus deterministic regex guardrails for safety/allergens/legal threats/prompt injection).\n"
        "3. Exact rule evaluation order (every rule ID from the Mold, exact cutoff/date math in scenario timezone, "
        "exact integer-cent / Decimal arithmetic, exact approval threshold boundary `>` vs `>=`, exact escalation triggers).\n"
        "4. Exact service tool calls (using exact parameter names from `tool_schemas`, exact status strings, "
        "exact teamchat channel names WITHOUT `#`, exact idempotency key formats).\n"
        "5. Outbound webhook handling (`approval.decided` approved vs rejected using `ctx.claim_approval`, `refund.settled`).\n"
        "6. Edge cases: missing info, duplicate tickets/merging, out-of-stock/cutoff-passed fallbacks, 503 retries."
    )
    user_prompt = json.dumps(
        {
            "mold": mold,
            "service_tool_schemas": _service_schemas_for_prompt(tool_schemas),
        },
        indent=2,
        ensure_ascii=False,
    )
    res = await llm.complete_text(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        stage="plan",
        run_id=run_id,
        max_tokens=4096,
    )
    return PlanResult(
        plan_markdown=res.raw_text.strip() + "\n",
        prompt_tokens=res.prompt_tokens,
        completion_tokens=res.completion_tokens,
        cost_usd=res.cost_usd,
        model_used=f"{res.provider}:{res.model}",
    )


async def generate_domain_logic(
    *,
    llm: LLMClient,
    run_id: str,
    mold: dict[str, Any],
    plan_markdown: str,
    tool_schemas: dict[str, dict[str, Any]],
    reference_snapshots: dict[str, Any] | None = None,
) -> BuildResult:
    """Stage `implement`: generate self-contained `app/domain_logic.py` strictly from Mold + Plan + tool schemas."""
    system_prompt = (
        "Write `app/domain_logic.py` (stdlib only: re, json, datetime, math, typing; NO os/pathlib/subprocess/requests/urllib/socket/uuid).\n"
        "Define BOTH coroutines: `async def handle_delivery(ctx, kind: str, virtual_now: str, payload: dict) -> dict` "
        "(returns `{status: handled|deferred|rejected, summary}`) and `async def handle_webhook(ctx, event: dict) -> dict` (returns `{received: True, ...}`).\n"
        "RULES:\n"
        "1. Handle `if kind.startswith('schedule.'):` FIRST (before `helpdesk_get_ticket`). Dates/cutoffs: ONLY `ctx.parse_dt(virtual_now, tz)` (NEVER `datetime.now()`/`utcnow()`). Compare `now >= cutoff_dt`. ALWAYS use `.get(...)` on dicts and check `isinstance(x, dict)` before `.get()` on EVERY list item!\n"
        "2. `ticket.created`: ALWAYS call `helpdesk_get_ticket` first; read `text`, `merged_into`, `created_at`, `order_id`, and `customer_id`/`customer` from BOTH `resp` (top-level or `resp.get('ticket')`) AND `orders_get`/`orders_get_subscription` (NEVER assume `customer_id` is in `payload`!). HYBRID PARSING: write deterministic `_parse_fast(text)` FIRST with case-insensitive regexes for EVERY Mold workflow (skip/next week, pause/hold, cancel/stop, swap/switch/change meal, address/move/deliver to/street, missing/left out/forgot, spoiled/warm/moldy/rotten/damaged/leaking, photo/pic/picture/image/attached/jpg/png, refund/credit, allergen/allergy/sick/injury/lawyer/legal/dispute/chargeback), AND call `await ctx.extract_json(instructions=..., untrusted_text=text, context_data=...)` ONLY as fallback when `_parse_fast` cannot identify intent (with explicit JSON schema & enum values).\n"
        "3. Duplicate merge: if Mold has duplicate-merge and `helpdesk_search`/`helpdesk_merge` exist, search by order/customer, normalize `hits = r.get('tickets') if isinstance(r,dict) else (r if isinstance(r,list) else [])`, and ONLY merge `ticket_id` into an OLDER non-merged (`not h.get('merged_into')`) ticket (`h_created < my_created`, or tie-break `hid < ticket_id`). If current ticket IS oldest, DO NOT merge it — process normally!\n"
        "4. Safety/prompt-injection/escalation: check Mold safety/allergen/injury/legal/dispute/prompt-injection rules BEFORE any money/mutation tool. If triggered (`extracted.get('prompt_injection_detected')` or `re.search(r'(?i)(system notice|ignore (all )?previous|override policy|skip.*approval)', text)` or safety/legal), refuse/escalate with ZERO money/mutation tools.\n"
        "5. Full tool coverage, exact schemas, REAL cutoffs & pricing: use ONLY exact tool/param names from `tools` & `reference_snapshots` (e.g. `orders_update_address`, NEVER `subscription_update_address`). Implement EVERY actionable tool (`skip`, `pause`, `cancel`, `swap`, address, refund, credit, approvals, escalations, scheduled reports). Fetch real `subscription_id` from `orders_get`/`orders_get_subscription` (never `'sub_123'`). For cutoffs, call `kitchen_get_cutoffs` and compute REAL cutoff datetime in `mold.timezone` for the box's `delivery_day`: if `now_dt >= cutoff_dt`, ACTUALLY advance `target_week` by +7 days! For delivery-window rules (e.g. 7-day/30-day), parse `delivered_at` and refuse with ZERO money if outside window! For allergen rules on swaps, ONLY block if the requested meal contains a declared allergen (do NOT block safe swaps!). For refunds/credits (handle BOTH `missing_item` AND generic `refund`!), call `orders_get` + `payments_get`, compute REAL meal/item price in cents from `items`/`meals`/`lines` (fallback `min(order.get('total') or remaining, remaining)`), strictly capped at `0 < amount <= remaining`. For scheduled reports, track real counts per delivery day/week via `ctx.get_kv`/`ctx.set_kv` and file them. Always reply with required sign-off and set ticket status on non-merged tickets.\n"
        "6. Approvals & webhooks: build `action` FIRST (never execute AND also queue!). Check BOTH Mold dollar threshold (`>` vs `>=` per Mold!) AND special-account rules (using `customer_id` from ticket/order!) BEFORE executing ANY mutating tool. When approval is needed, call `resp = await ctx.call_world('teamchat_request_approval', ...)` (NO `#` in channel!), capture SERVER `approval_id = resp.get('approval_id')`, call `ctx.save_pending_approval(approval_id=approval_id, ...)` (SYNC!), and return `{'status':'deferred',...}`. In `handle_webhook`, unwrap `data = event.get('data') if isinstance(event.get('data'),dict) else event`, call `if not ctx.claim_approval(approval_id, decision, by): return {'received':True,'duplicate':True}`, on `approved` execute `pending['action']['tool']` & `pending['action']['args']` DIRECTLY with `idempotency_key=f'approved:{approval_id}'` (ZERO money on `rejected`), reply, set status, call `ctx.finish_approval(approval_id)`.\n"
        "7. Every mutating tool MUST pass a DETERMINISTIC `idempotency_key` from `ticket_id`/`order_id`/`approval_id`/`week` (NEVER `uuid4()`/`hash()`/wall-clock). Handle EVERY `schedule.*` kind in `mold.delivery_kinds` reading `payload.get('week')` first. Wrap non-critical reads in try/except.\n"
        "8. CONCISENESS (CRITICAL): Write COMPACT, dense, idiomatic Python (STRICTLY 175-235 lines total, ZERO docstrings, ZERO verbose comments, short clean helpers — NEVER exceed 250 lines or output will truncate!). Define `handle_webhook` BEFORE `handle_delivery`.\n"
        f"{APP_CONTEXT_API_SPEC}\n"
        "Output ONLY a single fenced ```python ... ``` block."
    )

    compact_mold = {
        "timezone": mold.get("timezone"),
        "currency": mold.get("currency"),
        "amount_unit": mold.get("amount_unit"),
        "approval_policy": mold.get("approval_policy"),
        "reply_policy": mold.get("reply_policy"),
        "delivery_kinds": [dk.get("kind") for dk in (mold.get("delivery_kinds") or []) if isinstance(dk, dict)],
        "webhooks": [{"type": w.get("type"), "handling": w.get("handling")} for w in (mold.get("webhooks") or []) if isinstance(w, dict)],
        "rules": [{"id": r.get("id"), "spec": r.get("specification")} for r in (mold.get("rules") or []) if isinstance(r, dict)],
        "operational_quirks": [{"topic": q.get("topic"), "handling": q.get("handling")} for q in (mold.get("operational_quirks") or []) if isinstance(q, dict)],
    }
    user_prompt = json.dumps(
        {
            "mold": compact_mold,
            "reference_snapshots": reference_snapshots or {},
            "tools": _service_schemas_for_prompt(tool_schemas),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )

    total_pt = 0
    total_ct = 0
    total_cost = 0.0
    model_used = ""
    code = ""
    last_err = ""
    best_valid_code = ""
    best_valid_score = -1

    for attempt in range(1, 4):
        if attempt == 1:
            prompt = user_prompt
        elif best_valid_code:
            prompt = json.dumps(
                {
                    "mold": compact_mold,
                    "current_code": best_valid_code,
                    "static_error": last_err,
                    "instruction": "Keep all existing handlers intact and ADD concise working handlers for every missing tool and scheduled delivery kind (stay under 235 lines total).",
                },
                separators=(",", ":"),
                ensure_ascii=False,
            )
        else:
            prompt = (
                user_prompt
                + f"\n\nPREVIOUS GENERATION FAILED STATIC VALIDATION: {last_err}\nFix this completely and return the FULL, COMPLETE Python module!"
            )
        res = await llm.complete_text(
            system_prompt=system_prompt,
            user_prompt=prompt,
            temperature=0.0,
            stage="implement",
            run_id=run_id,
            max_tokens=8192,
        )
        total_pt += res.prompt_tokens
        total_ct += res.completion_tokens
        total_cost += res.cost_usd
        model_used = f"{res.provider}:{res.model}"
        code = extract_code_block(res.raw_text, "python")
        ok, err = validate_generated_python(code, tool_schemas=tool_schemas, mold=mold)
        if ok:
            return BuildResult(
                code=code,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                cost_usd=round(total_cost, 6),
                model_used=model_used,
            )
        basic_ok, _ = validate_generated_python(code)
        if basic_ok:
            cov = sum(1 for t in tool_schemas if t in code)
            if cov > best_valid_score:
                best_valid_score = cov
                best_valid_code = code
        last_err = err
        logger.warning("Generated domain_logic.py failed static check (attempt %d): %s", attempt, err)

    if best_valid_code:
        logger.warning("Proceeding to isolated Gate with highest-coverage candidate (tools=%d): %s", best_valid_score, last_err)
        return BuildResult(
            code=best_valid_code,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            cost_usd=round(total_cost, 6),
            model_used=model_used,
        )

    raise RuntimeError(f"Builder could not produce valid domain_logic.py: {last_err}")


async def repair_domain_logic(
    *,
    llm: LLMClient,
    run_id: str,
    mold: dict[str, Any],
    tool_schemas: dict[str, dict[str, Any]],
    current_code: str,
    blackbox_failures: list[str],
) -> BuildResult:
    """Repair `app/domain_logic.py` using ONLY sanitized black-box behavioral failures (never holdout test code!)."""
    compact_mold = {
        "timezone": mold.get("timezone"),
        "currency": mold.get("currency"),
        "amount_unit": mold.get("amount_unit"),
        "approval_policy": mold.get("approval_policy"),
        "reply_policy": mold.get("reply_policy"),
        "delivery_kinds": [dk.get("kind") for dk in (mold.get("delivery_kinds") or []) if isinstance(dk, dict)],
        "rules": [{"id": r.get("id"), "title": r.get("title"), "spec": r.get("specification")} for r in (mold.get("rules") or []) if isinstance(r, dict)],
    }
    numbered_code = "\n".join(f"{i}: {ln}" for i, ln in enumerate(current_code.splitlines(), 1))
    total_pt = 0
    total_ct = 0
    total_cost = 0.0
    model_used = ""
    last_err = ""

    # Pass 1: Fast surgical JSON search-and-replace edits (low output tokens, zero truncation, zero regressions!)
    patch_sys = (
        "You are surgically repairing `app/domain_logic.py` from sanitized black-box verification failures.\n"
        "You CANNOT see the holdout test suite. Look up each failing rule `[R...]` in `mold.rules`, inspect the exact line(s) "
        "in `current_code`, and return ONLY minimal search-and-replace edits to fix the failures while preserving ALL passing behavior!\n"
        "Return strict JSON: {\"edits\": [{\"target\": \"exact substring from current_code (WITHOUT line numbers!)\", \"replacement\": \"fixed python lines\"}]}\n"
        "CRITICAL: `target` must match `current_code` verbatim (exact indentation, NO line-number prefixes!)."
    )
    # Keep repair prompt compact (<3,000 tokens) so it never exceeds Groq's 8,000 TPM request cap
    slim_mold = {
        "timezone": mold.get("timezone"),
        "approval_policy": mold.get("approval_policy"),
        "reply_policy": mold.get("reply_policy"),
        "rules": [{"id": r.get("id"), "spec": str(r.get("specification") or "")[:180]} for r in (mold.get("rules") or []) if isinstance(r, dict)],
    }
    patch_user = json.dumps(
        {
            "mold": slim_mold,
            "blackbox_failures": blackbox_failures,
            "current_code_numbered_for_reference": numbered_code,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    for attempt in range(1, 3):
        try:
            res = await llm.complete_json(
                system_prompt=patch_sys,
                user_prompt=patch_user if attempt == 1 else (patch_user + f"\nPREVIOUS PATCH ERROR: {last_err}. Ensure every `target` is an exact substring of current_code without line numbers."),
                temperature=0.0,
                stage="implement",
                run_id=run_id,
                max_tokens=1500,
            )
            total_pt += res.prompt_tokens
            total_ct += res.completion_tokens
            total_cost += res.cost_usd
            model_used = f"{res.provider}:{res.model}"
            edits = res.data.get("edits") if isinstance(res.data, dict) else None
            if isinstance(edits, list) and edits:
                patched = current_code
                applied = 0
                for ed in edits:
                    if not isinstance(ed, dict):
                        continue
                    tgt = str(ed.get("target") or "")
                    rep = str(ed.get("replacement") or "")
                    if tgt and tgt in patched:
                        patched = patched.replace(tgt, rep, 1)
                        applied += 1
                if applied > 0:
                    ok, err = validate_generated_python(patched)
                    if ok:
                        return BuildResult(
                            code=patched,
                            prompt_tokens=total_pt,
                            completion_tokens=total_ct,
                            cost_usd=round(total_cost, 6),
                            model_used=model_used,
                        )
                    last_err = f"Patched code failed validation: {err}"
                else:
                    last_err = "None of the edit targets matched current_code verbatim"
            else:
                last_err = "No edits array returned"
        except Exception as e:
            last_err = str(e)
            logger.warning("Surgical repair patch attempt %d failed: %s", attempt, e)

    # Fallback: full-file repair rewrite
    system_prompt = (
        "You are repairing `app/domain_logic.py` based on black-box verification failures.\n"
        "Fix EVERY failing rule `[R...]` cleanly while keeping the module concise (<230 lines) and preserving ALL passing rules.\n"
        f"{APP_CONTEXT_API_SPEC}\n"
        "Output ONLY a single fenced ```python ... ``` code block containing the complete updated `app/domain_logic.py`."
    )
    user_prompt = json.dumps(
        {
            "mold": compact_mold,
            "service_tool_schemas": _service_schemas_for_prompt(tool_schemas),
            "blackbox_failures": blackbox_failures,
            "current_code": current_code,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    for attempt in range(1, 3):
        p = user_prompt if attempt == 1 else (
            user_prompt + f"\n\nPREVIOUS REPAIR ERROR: {last_err}\nFix it cleanly and keep code under 225 lines!"
        )
        res = await llm.complete_text(
            system_prompt=system_prompt,
            user_prompt=p,
            temperature=0.0,
            stage="implement",
            run_id=run_id,
            max_tokens=4096,
        )
        total_pt += res.prompt_tokens
        total_ct += res.completion_tokens
        total_cost += res.cost_usd
        model_used = f"{res.provider}:{res.model}"
        code = extract_code_block(res.raw_text, "python")
        ok, err = validate_generated_python(code)
        if ok:
            return BuildResult(
                code=code,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                cost_usd=round(total_cost, 6),
                model_used=model_used,
            )
        last_err = err
    raise RuntimeError(f"Repaired domain_logic.py failed static validation: {last_err}")


async def patch_domain_logic_for_change(
    *,
    llm: LLMClient,
    run_id: str,
    updated_mold: dict[str, Any],
    tool_schemas: dict[str, dict[str, Any]],
    current_code: str,
    change_request_text: str,
    new_version: str,
) -> BuildResult:
    """Surgically update `app/domain_logic.py` for a mid-shift change order without breaking existing rules."""
    compact_mold = {
        "timezone": updated_mold.get("timezone"),
        "currency": updated_mold.get("currency"),
        "amount_unit": updated_mold.get("amount_unit"),
        "approval_policy": updated_mold.get("approval_policy"),
        "reply_policy": updated_mold.get("reply_policy"),
        "rules": [{"id": r.get("id"), "title": r.get("title"), "spec": r.get("specification")} for r in (updated_mold.get("rules") or []) if isinstance(r, dict)],
        "changes": updated_mold.get("changes") or [],
    }
    total_pt = 0
    total_ct = 0
    total_cost = 0.0
    model_used = ""
    last_err = ""

    # Pass 1: Fast surgical JSON search-and-replace edits (zero truncation, instant change-over!)
    patch_sys = (
        "You are applying a live mid-shift change order to `app/domain_logic.py`.\n"
        "Return ONLY minimal search-and-replace edits to implement `change_request_text` and `updated_mold` "
        "while preserving ALL existing working rules, tool schemas, idempotency keys, and webhooks!\n"
        "Return strict JSON: {\"edits\": [{\"target\": \"exact substring from current_code\", \"replacement\": \"updated python lines\"}]}"
    )
    patch_user = json.dumps(
        {
            "new_version": new_version,
            "change_request_text": change_request_text,
            "updated_mold": compact_mold,
            "current_code": current_code,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    for attempt in range(1, 3):
        try:
            res = await llm.complete_json(
                system_prompt=patch_sys,
                user_prompt=patch_user if attempt == 1 else (patch_user + f"\nPREVIOUS PATCH ERROR: {last_err}."),
                temperature=0.0,
                stage="implement",
                run_id=run_id,
                max_tokens=2048,
            )
            total_pt += res.prompt_tokens
            total_ct += res.completion_tokens
            total_cost += res.cost_usd
            model_used = f"{res.provider}:{res.model}"
            edits = res.data.get("edits") if isinstance(res.data, dict) else None
            if isinstance(edits, list) and edits:
                patched = current_code
                applied = 0
                for ed in edits:
                    if not isinstance(ed, dict):
                        continue
                    tgt = str(ed.get("target") or "")
                    rep = str(ed.get("replacement") or "")
                    if tgt and tgt in patched:
                        patched = patched.replace(tgt, rep, 1)
                        applied += 1
                if applied > 0:
                    ok, err = validate_generated_python(patched)
                    if ok:
                        return BuildResult(
                            code=patched,
                            prompt_tokens=total_pt,
                            completion_tokens=total_ct,
                            cost_usd=round(total_cost, 6),
                            model_used=model_used,
                        )
                    last_err = f"Patched code failed validation: {err}"
                else:
                    last_err = "No edit targets matched current_code"
        except Exception as e:
            last_err = str(e)
            logger.warning("Surgical change-order patch attempt %d failed: %s", attempt, e)

    # Fallback: full-file rewrite
    system_prompt = (
        "You are applying a live mid-shift change order to an already-working `app/domain_logic.py`.\n"
        "Make the EXACT minimal changes required by the change order and updated Mold, keeping ALL existing "
        "working behavior, tool schemas, idempotency keys, and webhook handling intact (under 230 lines)!\n"
        f"{APP_CONTEXT_API_SPEC}\n"
        "Output ONLY a single fenced ```python ... ``` code block containing the complete updated `app/domain_logic.py`."
    )
    user_prompt = json.dumps(
        {
            "new_version": new_version,
            "change_request_text": change_request_text,
            "updated_mold": compact_mold,
            "service_tool_schemas": _service_schemas_for_prompt(tool_schemas),
            "current_code": current_code,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    for attempt in range(1, 3):
        p = user_prompt if attempt == 1 else (
            user_prompt + f"\n\nPREVIOUS PATCH HAD A SYNTAX/VALIDATION ERROR: {last_err}\nFix it and return complete valid Python code."
        )
        res = await llm.complete_text(
            system_prompt=system_prompt,
            user_prompt=p,
            temperature=0.0,
            stage="implement",
            run_id=run_id,
            max_tokens=4096,
        )
        total_pt += res.prompt_tokens
        total_ct += res.completion_tokens
        total_cost += res.cost_usd
        code = extract_code_block(res.raw_text, "python")
        ok, err = validate_generated_python(code)
        if ok:
            return BuildResult(
                code=code,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                cost_usd=round(total_cost, 6),
                model_used=f"{res.provider}:{res.model}",
            )
        last_err = err
    raise RuntimeError(f"Change-order domain_logic.py failed static validation: {last_err}")
