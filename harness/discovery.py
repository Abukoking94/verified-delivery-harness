from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.config import HarnessConfig
from harness.llm_client import LLMClient
from harness.mcp_client import AsyncMCPClient
from harness.store import now_iso

logger = logging.getLogger("harness.discovery")

# Fallback single-topic templates by generic role keywords (used only if LLM planner is unavailable)
GENERIC_ROLE_PROBES: list[tuple[tuple[str, ...], list[str]]] = [
    (
        ("care", "support", "customer", "helpdesk"),
        [
            "How should replies to customers be formatted, signed, and what should they include?",
            "Which tickets must always be escalated or handed to a person?",
            "What ticket statuses should be used and when?",
            "How should duplicate tickets or missing customer information be handled?",
            "What are the exact rules for missing, damaged, or spoiled items?",
        ],
    ),
    (
        ("kitchen", "ops", "operation", "pack", "fulfill", "warehouse"),
        [
            "What are the exact cutoff days and times for changes, skips, pauses, cancellations, and swaps?",
            "What are the rules for meal swaps and allergens?",
            "What needs to be included in the packing report and when is it filed?",
            "What timezone are all dates and cutoffs in?",
        ],
    ),
    (
        ("account", "finance", "billing", "payment"),
        [
            "Which refunds or credits require approval, and what is the exact threshold?",
            "Which team chat channel should approval requests be sent to?",
            "When should we issue a refund versus store credit?",
            "Are there any caps, fees, or special rules for invoices or repeat claims?",
        ],
    ),
    (
        ("office", "b2b", "corporate", "manager"),
        [
            "How are office or corporate customers handled differently from individual customers?",
            "Are there special approval rules, channels, or invoicing rules for office orders?",
            "What changes can office accounts make, and what must be escalated to their account manager?",
        ],
    ),
    (
        ("it", "tech", "eng", "system"),
        [
            "Should payments run in test mode only, and how should idempotency keys be used?",
            "What service errors or outages should we expect and retry?",
            "Which chat channels exist and how do webhooks arrive?",
        ],
    ),
]


@dataclass
class DiscoveryResult:
    view_data: dict[str, Any]
    tool_schemas: dict[str, dict[str, Any]]
    policy_pages: dict[str, Any] = field(default_factory=dict)
    reference_snapshots: dict[str, Any] = field(default_factory=dict)
    qa_log: list[dict[str, Any]] = field(default_factory=list)
    conversation_path: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    model_used: str = "deterministic"


def _extract_answer_text(ans: Any) -> str:
    if isinstance(ans, dict):
        for k in ("answer", "reply", "text", "message", "content"):
            v = ans.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return json.dumps(ans, ensure_ascii=False)
    return str(ans or "").strip()


def _normalize_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _compact_tool_summary(tool_schemas: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for name in sorted(tool_schemas.keys()):
        if name in {"view", "ask_person", "mark_build_complete", "report_change_live", "practice_reset"}:
            continue
        schema = tool_schemas[name]
        props = schema.get("inputSchema", {}).get("properties", {})
        req = schema.get("inputSchema", {}).get("required", [])
        out.append(
            {
                "name": name,
                "description": (schema.get("description") or "")[:180],
                "params": list(props.keys()),
                "required": req,
            }
        )
    return out


async def _plan_questions_with_llm(
    *,
    llm: LLMClient,
    run_id: str,
    round_num: int,
    request_text: str,
    view_data: dict[str, Any],
    people: list[dict[str, Any]],
    tool_schemas: dict[str, dict[str, Any]],
    policy_pages: dict[str, Any],
    qa_log: list[dict[str, Any]],
    remaining_budget: int,
) -> tuple[list[tuple[str, str]], int, int, float, str]:
    """Ask the Discovery Planner LLM to generate crisp, single-topic questions for each persona."""
    people_brief = [
        {
            "id": str(p.get("id") or p.get("persona_id") or ""),
            "name": str(p.get("display_name") or p.get("name") or ""),
            "role": str(p.get("role") or ""),
            "bio": str(p.get("bio") or p.get("description") or p.get("responsibilities") or ""),
            "suggested_questions": p.get("suggested_questions") or [],
        }
        for p in people
        if isinstance(p, dict)
    ]

    prior_qa = [
        {
            "persona_id": q["persona_id"],
            "question": q["question"],
            "answer": _extract_answer_text(q["answer"])[:500],
        }
        for q in qa_log
    ]

    policy_summary = {
        k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))[:1500]
        for k, v in policy_pages.items()
    }

    target_count = min(remaining_budget, 24 if round_num == 1 else 16)

    # Summarize per-persona yield so follow-up rounds focus on under-explored personas
    persona_yield: dict[str, dict[str, Any]] = {}
    for p in people_brief:
        pid = p["id"]
        p_entries = [q for q in prior_qa if q["persona_id"] == pid]
        distinct_ans = list(dict.fromkeys(q["answer"] for q in p_entries if q["answer"]))
        persona_yield[pid] = {
            "asked": len(p_entries),
            "distinct_answers": len(distinct_ans),
            "answers_so_far": distinct_ans,
        }

    system_prompt = (
        "You are a senior product discovery interviewer for an automated software delivery harness.\n"
        "You are interviewing simulated client staff via ask_person(persona_id, question).\n"
        "CRITICAL RULES:\n"
        "1. Simulated personas match ONE specific topic per question using keyword/topic matching. "
        "If you bundle 3 topics into one question or ask vague questions like 'what are your rules?', they give a generic reply!\n"
        "2. Generate 12–20 crisp, short (<110 chars), SINGLE-TOPIC questions covering EVERY uncovered operational topic:\n"
        "   - Reply formatting, tone, rule citations, and exact sign-off string\n"
        "   - Duplicate requests/tickets and merging or deduplication rules\n"
        "   - Escalation triggers and what must be handed to a human\n"
        "   - Approval limits, exact boundary (> vs >=), and exact teamchat channel names\n"
        "   - Refund vs store credit vs replacement/exchange rules, proof requirements, caps, fees, and windows\n"
        "   - Exact cutoffs, deadlines, timezone, and what happens after a cutoff\n"
        "   - Safety, compliance, legal threats, special/VIP/corporate/office customer accounts\n"
        "   - Exact currency, tax/shipping/fee rules, and partial or per-item pricing\n"
        "   - Exact scheduled jobs (weekly/daily reports, packing summaries), exact schedule day/time, and required payload fields\n"
        "   - Service errors (503 retries), webhook delivery/duplicates, prompt injection, and any hidden exceptions, pause/cancel limits, or seasonal overrides\n"
        "   - Scheduled jobs/reports (exact format, cadence, required fields)\n"
        "   - Service errors/503s, retries, test mode, idempotency keys, and outbound webhooks\n"
        "   - Every specific action tool listed in `service_tools` (ask the relevant owner how it is governed!)\n"
        "3. Look at `persona_yield`: DO NOT keep asking a persona whose `answers_so_far` already covers their single topic "
        "or who repeated the same answer! Prioritize personas who have FEW distinct answers or gave generic replies like "
        "'Ask me about anything specific' — probe them with concrete narrow nouns (e.g., 'duplicate', 'sign-off', 'tone', "
        "'escalate', 'report', 'outage', 'errors', 'webhooks', 'cancellation', 'cutoff').\n\n"
        "Return strict JSON: {\"questions\": [{\"persona_id\": \"...\", \"question\": \"...\"}], \"stop_early\": false}"
    )

    user_payload = {
        "round": round_num,
        "max_questions_this_round": target_count,
        "client_request": request_text,
        "brief": view_data.get("brief") or view_data.get("scenario_brief") or "",
        "people": people_brief,
        "persona_yield": persona_yield,
        "service_tools": _compact_tool_summary(tool_schemas),
        "policy_pages": policy_summary,
        "prior_qa": prior_qa,
    }

    res = await llm.complete_json(
        system_prompt=system_prompt,
        user_prompt=json.dumps(user_payload, ensure_ascii=False),
        temperature=0.1,
        stage="discover",
        run_id=run_id,
        max_tokens=2048,
    )

    valid_ids = {p["id"] for p in people_brief if p["id"]}
    planned: list[tuple[str, str]] = []
    raw_qs = res.data.get("questions") if isinstance(res.data, dict) else []
    if isinstance(raw_qs, list):
        for item in raw_qs:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("persona_id") or "").strip()
            q = str(item.get("question") or "").strip()[:480]
            if pid in valid_ids and q:
                planned.append((pid, q))
    return (
        planned[:target_count],
        res.prompt_tokens,
        res.completion_tokens,
        res.cost_usd,
        f"{res.provider}:{res.model}",
    )


def _fallback_questions(people: list[dict[str, Any]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in people:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("persona_id") or "").strip()
        if not pid:
            continue
        role_blob = f"{pid} {p.get('display_name', '')} {p.get('role', '')} {p.get('bio', '')}".lower()
        suggested = p.get("suggested_questions") or []
        for sq in suggested:
            s = str(sq).strip()
            if s:
                out.append((pid, s[:480]))
        matched = False
        for keywords, qs in GENERIC_ROLE_PROBES:
            if any(kw in role_blob for kw in keywords):
                matched = True
                for q in qs:
                    out.append((pid, q))
                break
        if not matched:
            out.append((pid, "What are the exact business rules and thresholds your team owns?"))
            out.append((pid, "Which edge cases must be escalated to a person or posted to team chat?"))
    return out


async def run_discovery(
    *,
    config: HarnessConfig,
    mcp: AsyncMCPClient,
    llm: LLMClient | None,
    run_id: str,
    order_id: str,
    product_id: str,
    request_text: str = "",
    max_questions: int = 50,
) -> DiscoveryResult:
    """Inspect world tools, read view & policies, run adaptive multi-round ask_person, and save transcripts."""
    tools = await mcp.list_tools()
    tool_schemas = {t["name"]: t for t in tools if isinstance(t, dict) and t.get("name")}
    logger.info("Discovery tools/list (%d tools): %s", len(tool_schemas), sorted(tool_schemas.keys()))

    view_data: dict[str, Any] = {}
    if "view" in tool_schemas:
        try:
            raw_view = await mcp.call_tool("view", {})
            view_data = raw_view if isinstance(raw_view, dict) else {"raw": raw_view}
        except Exception as e:
            logger.warning("view() failed: %s", e)

    # Read ALL policy pages if exposed
    policy_pages: dict[str, Any] = {}
    if "policy_list" in tool_schemas:
        try:
            plist = await mcp.call_tool("policy_list", {})
            pages = (
                plist.get("pages")
                if isinstance(plist, dict) and isinstance(plist.get("pages"), list)
                else plist.get("policies")
                if isinstance(plist, dict) and isinstance(plist.get("policies"), list)
                else plist.get("items")
                if isinstance(plist, dict) and isinstance(plist.get("items"), list)
                else plist
                if isinstance(plist, list)
                else []
            )
            if "policy_read" in tool_schemas:
                pr_props = tool_schemas["policy_read"].get("inputSchema", {}).get("properties", {})
                key_name = (
                    "page_id"
                    if "page_id" in pr_props
                    else "slug"
                    if "slug" in pr_props
                    else "id"
                    if "id" in pr_props
                    else "name"
                    if "name" in pr_props
                    else "page"
                )
                for p in pages[:15]:
                    pid = (
                        p
                        if isinstance(p, str)
                        else (p.get("id") or p.get("page_id") or p.get("slug") or p.get("name"))
                    )
                    if pid:
                        try:
                            policy_pages[str(pid)] = await mcp.call_tool("policy_read", {key_name: str(pid)})
                        except Exception as e:
                            logger.warning("policy_read(%s) failed: %s", pid, e)
        except Exception as e:
            logger.warning("policy_list() failed: %s", e)

    # Safely probe zero-arg read-only reference tools + 1 sample record per read-only service to capture exact JSON schemas
    reference_snapshots: dict[str, Any] = {}
    for tname, tschema in tool_schemas.items():
        props = tschema.get("inputSchema", {}).get("properties", {}) if isinstance(tschema, dict) else {}
        if tname in {"kitchen_get_cutoffs"} or ("_get_" in tname and not props):
            try:
                reference_snapshots[tname] = await mcp.call_tool(tname, {})
            except Exception as e:
                logger.debug("Optional reference probe %s skipped: %s", tname, e)

    sample_responses: dict[str, Any] = {}
    try:
        sample_order_id = ""
        sample_customer_id = ""
        sample_sub_id = ""
        if "orders_search" in tool_schemas:
            for q in ("", "a", "1", "o"):
                try:
                    os_res = await mcp.call_tool("orders_search", {"query": q})
                    olist = os_res.get("orders") if isinstance(os_res, dict) else (os_res if isinstance(os_res, list) else [])
                    if olist:
                        sample_responses["orders_search_sample"] = olist[:2]
                        first = olist[0] if isinstance(olist[0], dict) else {}
                        sample_order_id = str(first.get("order_id") or first.get("id") or "")
                        sample_customer_id = str(first.get("customer_id") or first.get("customer") or "")
                        sample_sub_id = str(first.get("subscription_id") or "")
                        break
                except Exception:
                    continue
        if sample_order_id and "orders_get" in tool_schemas:
            try:
                og = await mcp.call_tool("orders_get", {"order_id": sample_order_id})
                sample_responses["orders_get_sample"] = og
                if isinstance(og, dict):
                    sample_customer_id = sample_customer_id or str(og.get("customer_id") or og.get("customer") or "")
                    sample_sub_id = sample_sub_id or str(og.get("subscription_id") or "")
            except Exception:
                pass
        if "orders_get_subscription" in tool_schemas and (sample_sub_id or sample_customer_id):
            sub_props = tool_schemas["orders_get_subscription"].get("inputSchema", {}).get("properties", {})
            sub_args: dict[str, Any] = {}
            if "subscription_id" in sub_props and sample_sub_id:
                sub_args["subscription_id"] = sample_sub_id
            elif "customer_id" in sub_props and sample_customer_id:
                sub_args["customer_id"] = sample_customer_id
            elif "customer" in sub_props and sample_customer_id:
                sub_args["customer"] = sample_customer_id
            if sub_args:
                try:
                    sample_responses["orders_get_subscription_sample"] = await mcp.call_tool("orders_get_subscription", sub_args)
                except Exception:
                    pass
        if sample_order_id and "payments_get" in tool_schemas:
            try:
                sample_responses["payments_get_sample"] = await mcp.call_tool("payments_get", {"order_id": sample_order_id})
            except Exception:
                pass
        if "helpdesk_search" in tool_schemas:
            for q in ("", "a", "1"):
                try:
                    hs_res = await mcp.call_tool("helpdesk_search", {"query": q})
                    tlist = hs_res.get("tickets") if isinstance(hs_res, dict) else (hs_res if isinstance(hs_res, list) else [])
                    if tlist:
                        sample_responses["helpdesk_search_sample"] = tlist[:2]
                        first_t = tlist[0] if isinstance(tlist[0], dict) else {}
                        tid = str(first_t.get("ticket_id") or first_t.get("id") or "")
                        if tid and "helpdesk_get_ticket" in tool_schemas:
                            sample_responses["helpdesk_get_ticket_sample"] = await mcp.call_tool("helpdesk_get_ticket", {"ticket_id": tid})
                        break
                except Exception:
                    continue
        if sample_responses:
            reference_snapshots["sample_responses"] = sample_responses
            logger.info("Captured read-only practice service response shapes: %s", sorted(sample_responses.keys()))
    except Exception as e:
        logger.debug("Optional practice response shape probe skipped: %s", e)

    # Adaptive multi-round ask_person
    qa_log: list[dict[str, Any]] = []
    total_prompt_tok = 0
    total_comp_tok = 0
    total_cost = 0.0
    model_used = "deterministic"

    people = (
        view_data.get("people")
        or view_data.get("personas")
        or view_data.get("stakeholders")
        or []
    )
    people_map: dict[str, dict[str, Any]] = {}
    for p in people:
        if isinstance(p, dict):
            pid = str(p.get("id") or p.get("persona_id") or "").strip()
            if pid:
                people_map[pid] = p

    if "ask_person" in tool_schemas and people_map:
        ask_props = tool_schemas["ask_person"].get("inputSchema", {}).get("properties", {})
        pid_param = "persona_id" if "persona_id" in ask_props else "person_id" if "person_id" in ask_props else "id"
        q_param = "question" if "question" in ask_props else "message"

        asked_questions: set[tuple[str, str]] = set()
        seen_answers_per_persona: dict[str, set[str]] = {pid: set() for pid in people_map}
        consecutive_dups_per_persona: dict[str, int] = {pid: 0 for pid in people_map}
        cap = min(max_questions, 54)  # Stay safely inside Sim Hours' 60-question limit

        async def _ask_batch(pairs: list[tuple[str, str]]) -> int:
            new_answers = 0
            for pid, q in pairs:
                if len(qa_log) >= cap:
                    break
                if pid not in people_map:
                    continue
                norm_q = _normalize_text(q)
                if not norm_q or (pid, norm_q) in asked_questions:
                    continue
                if consecutive_dups_per_persona.get(pid, 0) >= 6:
                    continue
                asked_questions.add((pid, norm_q))
                person = people_map[pid]
                try:
                    ans = await mcp.call_tool("ask_person", {pid_param: pid, q_param: q[:495]})
                    ans_text = _extract_answer_text(ans)
                    norm_a = _normalize_text(ans_text)
                    is_novel = bool(norm_a) and norm_a not in seen_answers_per_persona[pid]
                    if is_novel:
                        seen_answers_per_persona[pid].add(norm_a)
                        consecutive_dups_per_persona[pid] = 0
                        new_answers += 1
                    else:
                        consecutive_dups_per_persona[pid] = consecutive_dups_per_persona.get(pid, 0) + 1
                    qa_log.append(
                        {
                            "timestamp": now_iso(),
                            "persona_id": pid,
                            "display_name": person.get("display_name") or person.get("name") or pid,
                            "role": person.get("role") or "",
                            "question": q[:495],
                            "answer": ans,
                            "novel": is_novel,
                        }
                    )
                except Exception as e:
                    logger.warning("ask_person(%s) failed: %s", pid, e)
            return new_answers

        # Seed with suggested_questions from `view` first
        suggested_pairs: list[tuple[str, str]] = []
        for pid, p in people_map.items():
            for sq in (p.get("suggested_questions") or []):
                s = str(sq).strip()
                if s:
                    suggested_pairs.append((pid, s))
        if suggested_pairs:
            await _ask_batch(suggested_pairs)

        # Adaptive LLM-driven rounds (up to 3 rounds)
        if llm is not None:
            for round_num in (1, 2, 3):
                remaining = cap - len(qa_log)
                if remaining <= 2:
                    break
                try:
                    planned, pt, ct, cost, mname = await _plan_questions_with_llm(
                        llm=llm,
                        run_id=run_id,
                        round_num=round_num,
                        request_text=request_text,
                        view_data=view_data,
                        people=list(people_map.values()),
                        tool_schemas=tool_schemas,
                        policy_pages=policy_pages,
                        qa_log=qa_log,
                        remaining_budget=remaining,
                    )
                    total_prompt_tok += pt
                    total_comp_tok += ct
                    total_cost += cost
                    model_used = mname
                    if not planned:
                        break
                    novel_count = await _ask_batch(planned)
                    logger.info(
                        "Discovery round %d: asked batch=%d, novel=%d, total_qa=%d",
                        round_num,
                        len(planned),
                        novel_count,
                        len(qa_log),
                    )
                    if round_num >= 2 and novel_count == 0 and len(qa_log) >= 24:
                        break
                except Exception as e:
                    logger.warning("Adaptive discovery round %d fell back: %s", round_num, e)
                    if round_num == 1:
                        await _ask_batch(_fallback_questions(list(people_map.values())))
                    break
        else:
            await _ask_batch(_fallback_questions(list(people_map.values())))

        # Safety net: probe core universal ops topics across ALL personas with remaining budget (including safety/allergens!)
        universal_probes = [
            "How should allergen, safety, injury, or legal-threat complaints be handled?",
            "How should duplicate tickets from the same customer be handled?",
            "How should replies to customers be written and signed off?",
            "Which cases must be escalated to a person?",
            "What goes into the scheduled report and when is it due?",
            "What service errors, retries, or webhooks should we expect?",
        ]
        if len(qa_log) < cap:
            extra_pairs: list[tuple[str, str]] = []
            for pid in people_map:
                if len(seen_answers_per_persona.get(pid, set())) <= 6:
                    for q in universal_probes:
                        extra_pairs.append((pid, q))
            if extra_pairs:
                # Reset dup counter slightly so targeted universal probes aren't skipped
                for pid in people_map:
                    if consecutive_dups_per_persona.get(pid, 0) >= 6:
                        consecutive_dups_per_persona[pid] = 3
                await _ask_batch(extra_pairs)

    # Persist discovery transcript + tool schemas to conversations/
    safe_run = re.sub(r"[^a-zA-Z0-9_.-]+", "_", run_id or order_id or "run")
    conv_json_path: Path = config.conversations_dir / f"{safe_run}.json"
    conv_md_path: Path = config.conversations_dir / f"{safe_run}.md"
    conv_json_path.parent.mkdir(parents=True, exist_ok=True)
    conv_json_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "order_id": order_id,
                "product_id": product_id,
                "timestamp": now_iso(),
                "request_text": request_text,
                "view": view_data,
                "tool_names": sorted(tool_schemas.keys()),
                "tool_schemas": tool_schemas,
                "policy_pages": policy_pages,
                "reference_snapshots": reference_snapshots,
                "qa_log": qa_log,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    md_lines = [
        f"# Discovery Transcript — `{product_id}` (`{run_id}`)",
        "",
        f"- **Order ID:** `{order_id}`",
        f"- **Tools Discovered ({len(tool_schemas)}):** {', '.join(f'`{k}`' for k in sorted(tool_schemas.keys()))}",
        f"- **Policy Pages Read:** {', '.join(f'`{k}`' for k in sorted(policy_pages.keys())) or 'none'}",
        f"- **Questions Asked:** {len(qa_log)}",
        "",
        "## Q&A Log",
        "",
    ]
    for idx, qa in enumerate(qa_log, 1):
        ans_str = _extract_answer_text(qa["answer"])
        md_lines.extend(
            [
                f"### Q{idx} — {qa['display_name']} (`{qa['persona_id']}`, {qa['role']})",
                f"**Question:** {qa['question']}",
                "",
                f"**Answer:** {ans_str}",
                "",
            ]
        )
    conv_md_path.write_text("\n".join(md_lines), encoding="utf-8")

    return DiscoveryResult(
        view_data=view_data,
        tool_schemas=tool_schemas,
        policy_pages=policy_pages,
        reference_snapshots=reference_snapshots,
        qa_log=qa_log,
        conversation_path=str(conv_json_path),
        prompt_tokens=total_prompt_tok,
        completion_tokens=total_comp_tok,
        cost_usd=round(total_cost, 6),
        model_used=model_used,
    )
