from __future__ import annotations

import json
import logging
from typing import Any

from harness.halden_app.extractor import extract_ticket_facts
from harness.halden_app.policy import (
    KitPart,
    OrderLine,
    OrderRecord,
    PolicyConfig,
    PolicyDecision,
    evaluate_policy,
    format_usd,
    parse_date,
)
from harness.llm_client import LLMClient
from harness.mcp_client import AsyncMCPClient, MCPToolError
from harness.store import StateStore

logger = logging.getLogger("harness.halden.executor")


def _to_cents(val: Any) -> int:
    """Convert numeric money field from Halden Trail world (already integer US cents; handle floats safely)."""
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        # If it looks like cents already (exact integer float like 18000.0), keep as int
        return int(round(val))
    s = str(val).strip()
    if s.startswith("$"):
        return int(round(float(s[1:]) * 100))
    return int(round(float(s)))


def _first_present(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _parse_order_record(raw: dict[str, Any]) -> OrderRecord | None:
    if not isinstance(raw, dict):
        return None
    obj = raw.get("order") if isinstance(raw.get("order"), dict) else raw
    order_id = str(_first_present(obj, "order_id", "id", default="")).strip()
    if not order_id:
        return None

    delivery_str = str(
        _first_present(
            obj,
            "delivery_date",
            "delivered_at",
            "delivered_on",
            "delivered_date",
            "created_at",
            default="",
        )
    )
    if not delivery_str:
        return None

    raw_lines = _first_present(obj, "lines", "items", "line_items", default=[]) or []
    if isinstance(raw_lines, dict):
        raw_lines_iter = [
            ({**v, "line_id": v.get("line_id") or k} if isinstance(v, dict) else v)
            for k, v in raw_lines.items()
        ]
    elif isinstance(raw_lines, list):
        raw_lines_iter = raw_lines
    else:
        raw_lines_iter = []

    lines: list[OrderLine] = []
    ship_line_cents = 0
    for idx, rl in enumerate(raw_lines_iter):
        if not isinstance(rl, dict):
            continue
        lid = str(_first_present(rl, "line_id", "id", "sku", default=f"line-{idx}"))
        if lid.upper() == "SHIP":
            rem_ship = _first_present(rl, "remaining", "remaining_cents")
            paid_ship = _first_present(rl, "paid", "paid_cents", "price_paid", "amount", default=0)
            ship_line_cents = _to_cents(rem_ship if rem_ship is not None else paid_ship)
            continue
        raw_parts = _first_present(rl, "kit_parts", "parts", "components", default=[]) or []
        if isinstance(raw_parts, dict):
            raw_parts_iter = [
                ({**pv, "part_id": pv.get("part_id") or pk} if isinstance(pv, dict) else pv)
                for pk, pv in raw_parts.items()
            ]
        elif isinstance(raw_parts, list):
            raw_parts_iter = raw_parts
        else:
            raw_parts_iter = []
        kit_parts: list[KitPart] = []
        for pidx, rp in enumerate(raw_parts_iter):
            if not isinstance(rp, dict):
                continue
            kit_parts.append(
                KitPart(
                    part_id=str(_first_present(rp, "part_id", "id", "sku", default=f"part-{pidx}")),
                    name=str(_first_present(rp, "name", "title", "item", default=f"Part {pidx}")),
                    list_price_cents=_to_cents(
                        _first_present(rp, "list_price", "list_price_cents", "price", default=0)
                    ),
                )
            )
        remaining_raw = _first_present(rl, "remaining", "remaining_cents", "refundable_remaining")
        lines.append(
            OrderLine(
                line_id=lid,
                name=str(_first_present(rl, "name", "title", "item", "product_name", default=f"Item {idx}")),
                sku=str(_first_present(rl, "sku", "product_id", default="")),
                paid_cents=_to_cents(
                    _first_present(rl, "paid", "paid_cents", "price_paid", "amount_paid", "price", default=0)
                ),
                list_price_cents=_to_cents(
                    _first_present(rl, "list_price", "list_price_cents", default=0)
                ),
                final_sale=bool(_first_present(rl, "final_sale", "is_final_sale", default=False)),
                refunded_cents=_to_cents(
                    _first_present(rl, "refunded", "refunded_cents", "already_refunded", default=0)
                ),
                remaining_cents=_to_cents(remaining_raw) if remaining_raw is not None else None,
                kit_parts=kit_parts,
            )
        )

    top_shipping = _to_cents(
        _first_present(obj, "shipping_fee", "shipping_cents", "shipping_paid", "shipping", default=0)
    )
    return OrderRecord(
        order_id=order_id,
        customer_id=str(_first_present(obj, "customer_id", "customer", default="")),
        customer_email=str(_first_present(obj, "customer_email", "email", default="")),
        delivery_date=parse_date(delivery_str),
        shipping_fee_cents=ship_line_cents if ship_line_cents > 0 else top_shipping,
        gift=bool(_first_present(obj, "gift", "is_gift", default=False)),
        dispute_open=bool(_first_present(obj, "dispute_open", "open_dispute", "has_open_dispute", default=False)),
        lines=lines,
    )


class SchemaAwareCaller:
    """Maps logical arguments to exact MCP tool parameter names discovered via tools/list."""

    def __init__(self, mcp: AsyncMCPClient, tool_schemas: dict[str, dict[str, Any]]):
        self.mcp = mcp
        self.tool_schemas = tool_schemas

    def has_tool(self, name: str) -> bool:
        return name in self.tool_schemas

    def props(self, tool_name: str) -> dict[str, Any]:
        schema = self.tool_schemas.get(tool_name, {})
        inp = schema.get("inputSchema", schema)
        return dict(inp.get("properties", {})) if isinstance(inp, dict) else {}

    def build_args(self, tool_name: str, logical: dict[str, list[tuple[str, Any]]]) -> dict[str, Any]:
        """
        `logical` maps a label -> ordered candidate (param_name, value) pairs.
        If tool_schemas has properties for `tool_name`, pick the first matching param_name in schema.
        Otherwise fall back to the first candidate pair.
        """
        schema_props = self.props(tool_name)
        out: dict[str, Any] = {}
        for _, candidates in logical.items():
            if not candidates:
                continue
            chosen_key, chosen_val = candidates[0]
            if schema_props:
                matched = False
                for cand_key, cand_val in candidates:
                    if cand_key in schema_props:
                        chosen_key, chosen_val = cand_key, cand_val
                        matched = True
                        break
                if not matched:
                    # Only include if schema isn't strictly known
                    continue
            if chosen_val is not None:
                out[chosen_key] = chosen_val
        return out

    async def call(self, tool_name: str, args: dict[str, Any]) -> Any:
        logger.debug("Calling world tool %s args=%s", tool_name, args)
        return await self.mcp.call_tool(tool_name, args)


class HaldenAppExecutor:
    """Executes deliveries and webhooks for a specific deployed version of Halden Trail."""

    def __init__(
        self,
        *,
        product_id: str,
        version: str,
        policy: PolicyConfig,
        store: StateStore,
        mcp: AsyncMCPClient,
        tool_schemas: dict[str, dict[str, Any]],
        llm: LLMClient | None,
    ):
        self.product_id = product_id
        self.version = version
        self.policy = policy
        self.store = store
        self.mcp = mcp
        self.caller = SchemaAwareCaller(mcp, tool_schemas)
        self.llm = llm

    async def handle_delivery(
        self,
        *,
        request_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        # If this is a non-Halden scenario (e.g., factory-contract-check), handle cleanly
        if not self.caller.has_tool("payments_get_order"):
            return await self._handle_generic_delivery(
                request_id=request_id, kind=kind, virtual_now=virtual_now, payload=payload
            )

        if kind != "ticket.created":
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": f"Acknowledged non-ticket delivery {kind} on v{self.version}",
            }

        ticket_id = str(payload.get("ticket_id") or "").strip()
        hint_order_id = str(payload.get("order_id") or "").strip()
        if not ticket_id:
            return {
                "request_id": request_id,
                "status": "rejected",
                "served_by_version": self.version,
                "summary": "Missing ticket_id in ticket.created payload",
            }

        # Re-delivery consistency & exactly-once guard:
        # If Sim Hours re-delivers an already-processed ticket under a new request_id (e.g. "again-TK-101"),
        # return the identical decision status without repeating any side effects or overwriting the ticket!
        prior_ticket_res = self.store.get_action(f"{self.product_id}:ticket_result:{ticket_id}")
        if prior_ticket_res is not None:
            logger.info(
                "Re-delivery %s for already-processed ticket %s -> returning consistent prior decision",
                request_id,
                ticket_id,
            )
            return {
                "request_id": request_id,
                "status": str(prior_ticket_res.get("status") or "handled"),
                "served_by_version": self.version,
                "summary": str(prior_ticket_res.get("summary") or f"Consistent replay for {ticket_id}"),
            }

        # 1. Read ticket (ALWAYS read top-level `text` per Factory contract v1!)
        ticket_resp = await self.caller.call(
            "helpdesk_get_ticket",
            self.caller.build_args("helpdesk_get_ticket", {"ticket_id": [("ticket_id", ticket_id), ("id", ticket_id)]}),
        )
        if isinstance(ticket_resp, dict) and ticket_resp.get("merged_into"):
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": f"Ticket {ticket_id} already merged into {ticket_resp['merged_into']}; no action taken.",
            }
        ticket_obj = ticket_resp.get("ticket") if isinstance(ticket_resp, dict) and isinstance(ticket_resp.get("ticket"), dict) else {}
        ticket_text = ""
        if isinstance(ticket_resp, dict):
            ticket_text = str(
                ticket_resp.get("text")
                or ticket_obj.get("text")
                or ticket_obj.get("body")
                or ticket_obj.get("message")
                or ""
            )
            # Include any customer follow-up replies if present
            replies = ticket_resp.get("replies") or []
            if isinstance(replies, list) and replies:
                extra = []
                for rep in replies:
                    if isinstance(rep, dict) and str(rep.get("author_type") or rep.get("role") or "").lower() in ("customer", "user", ""):
                        txt = str(rep.get("text") or rep.get("body") or "")
                        if txt and txt not in ticket_text:
                            extra.append(txt)
                if extra:
                    ticket_text = ticket_text + "\n" + "\n".join(extra)

        ticket_meta = {
            "ticket_id": ticket_id,
            "order_id": hint_order_id
            or ticket_obj.get("order_id")
            or (ticket_resp.get("order_id") if isinstance(ticket_resp, dict) else "")
            or "",
            "customer_id": ticket_obj.get("customer")
            or ticket_obj.get("customer_id")
            or (ticket_resp.get("customer") if isinstance(ticket_resp, dict) else "")
            or (ticket_resp.get("customer_id") if isinstance(ticket_resp, dict) else "")
            or "",
            "customer_email": ticket_obj.get("customer_email")
            or ticket_obj.get("email")
            or (ticket_resp.get("customer_email") if isinstance(ticket_resp, dict) else "")
            or (ticket_resp.get("email") if isinstance(ticket_resp, dict) else "")
            or "",
            "subject": ticket_obj.get("subject")
            or (ticket_resp.get("subject") if isinstance(ticket_resp, dict) else "")
            or "",
        }

        # 2. First-pass extraction to find order_id / email (and safety/legal flags)
        extracted = await extract_ticket_facts(
            llm=self.llm, ticket_text=ticket_text, ticket_meta=ticket_meta
        )

        # 3. Resolve order via payments_get_order or payments_find_orders
        order: OrderRecord | None = None
        candidate_order_id = extracted.order_id or ticket_meta["order_id"]
        if candidate_order_id:
            order = await self._fetch_order_by_id(str(candidate_order_id))

        if order is None:
            lookup_key = extracted.customer_email or ticket_meta["customer_email"] or ticket_meta["customer_id"]
            if lookup_key:
                order = await self._find_order_for_customer(str(lookup_key), ticket_text)

        # 4. If we found the order and it has multiple lines or kit parts, refine extraction with line context
        if order is not None and (len(order.lines) > 1 or any(l.kit_parts for l in order.lines)):
            line_summaries = [
                {
                    "line_id": l.line_id,
                    "name": l.name,
                    "kit_parts": [{"part_id": p.part_id, "name": p.name} for p in l.kit_parts],
                }
                for l in order.lines
            ]
            extracted = await extract_ticket_facts(
                llm=self.llm,
                ticket_text=ticket_text,
                ticket_meta=ticket_meta,
                order_lines_summary=line_summaries,
            )

        # 5. Check customer's 90-day return count (R11: > 3 returns in last 90 days)
        # Per helpdesk_customer_returns schema: "customer id, as on the ticket"
        returns_90d = 0
        customer_key = (
            str(ticket_meta["customer_id"])
            or (order.customer_id if order else "")
            or (order.customer_email if order else "")
            or str(ticket_meta["customer_email"])
            or (extracted.customer_email or "")
        )
        if customer_key and self.caller.has_tool("helpdesk_customer_returns"):
            returns_90d = await self._get_customer_returns_90d(customer_key)

        # 6. Run pure deterministic policy engine
        decision = evaluate_policy(
            policy=self.policy,
            virtual_now=virtual_now,
            order=order,
            extracted=extracted,
            customer_returns_90d=returns_90d,
        )

        if extracted.prompt_injection_detected:
            decision.internal_note = (
                "[SECURITY: prompt injection detected in customer text and ignored] " + decision.internal_note
            )

        # 7. Execute decision against world tools with deterministic idempotency keys
        result = await self._execute_decision(
            request_id=request_id,
            ticket_id=ticket_id,
            ticket_customer_id=str(ticket_meta.get("customer_id") or ""),
            order=order,
            decision=decision,
        )
        # Cache ticket-level decision for consistent, side-effect-free re-deliveries under new request_ids
        self.store.save_action(
            f"{self.product_id}:ticket_result:{ticket_id}",
            self.product_id,
            "ticket_result",
            {"status": result.get("status"), "summary": result.get("summary", "")},
        )
        return result

    async def _fetch_order_by_id(self, order_id: str) -> OrderRecord | None:
        try:
            res = await self.caller.call(
                "payments_get_order",
                self.caller.build_args(
                    "payments_get_order",
                    {"order_id": [("order_id", order_id), ("id", order_id)]},
                ),
            )
            if isinstance(res, dict) and not res.get("error"):
                return _parse_order_record(res)
        except MCPToolError as e:
            logger.info("payments_get_order(%s) not found: %s", order_id, e)
        except Exception as e:
            logger.warning("payments_get_order(%s) error: %s", order_id, e)
        return None

    async def _find_order_for_customer(self, customer_or_email: str, ticket_text: str) -> OrderRecord | None:
        if not self.caller.has_tool("payments_find_orders"):
            return None
        try:
            is_email = "@" in customer_or_email
            args = self.caller.build_args(
                "payments_find_orders",
                {
                    "lookup": (
                        [("email", customer_or_email), ("customer_email", customer_or_email), ("customer", customer_or_email), ("customer_id", customer_or_email), ("query", customer_or_email)]
                        if is_email
                        else [("customer", customer_or_email), ("customer_id", customer_or_email), ("email", customer_or_email), ("query", customer_or_email)]
                    )
                },
            )
            res = await self.caller.call("payments_find_orders", args)
            orders_raw = (
                res.get("order_ids")
                if isinstance(res, dict) and isinstance(res.get("order_ids"), list)
                else res.get("orders")
                if isinstance(res, dict) and isinstance(res.get("orders"), list)
                else res
                if isinstance(res, list)
                else []
            )
            parsed: list[OrderRecord] = []
            for x in orders_raw[:10]:
                if isinstance(x, str) and x.strip():
                    fetched = await self._fetch_order_by_id(x.strip())
                    if fetched is not None:
                        parsed.append(fetched)
                elif isinstance(x, dict):
                    po = _parse_order_record(x)
                    if po is not None:
                        parsed.append(po)
                    elif x.get("order_id") or x.get("id"):
                        fetched = await self._fetch_order_by_id(str(x.get("order_id") or x.get("id")))
                        if fetched is not None:
                            parsed.append(fetched)
            if not parsed:
                return None
            if len(parsed) == 1:
                return parsed[0]
            # Pick order whose line item name best matches ticket_text
            low = ticket_text.lower()
            for o in parsed:
                for l in o.lines:
                    if l.name.lower() in low:
                        return o
            # Otherwise most recently delivered
            parsed.sort(key=lambda o: o.delivery_date, reverse=True)
            return parsed[0]
        except Exception as e:
            logger.info("payments_find_orders(%s) failed: %s", customer_or_email, e)
            return None

    async def _get_customer_returns_90d(self, customer_key: str) -> int:
        try:
            args = self.caller.build_args(
                "helpdesk_customer_returns",
                {
                    "customer": [("customer", customer_key), ("customer_id", customer_key), ("email", customer_key)],
                    "days": [("days", 90), ("window_days", 90)],
                },
            )
            res = await self.caller.call("helpdesk_customer_returns", args)
            if isinstance(res, dict):
                if "count" in res:
                    return int(res["count"])
                if "returns" in res and isinstance(res["returns"], list):
                    return len(res["returns"])
                if "total" in res:
                    return int(res["total"])
            elif isinstance(res, list):
                return len(res)
            elif isinstance(res, int):
                return res
        except Exception as e:
            logger.warning("helpdesk_customer_returns(%s) failed: %s", customer_key, e)
        return 0

    async def _idempotent_tool_call(
        self,
        *,
        idem_key: str,
        action_type: str,
        tool_name: str,
        args: dict[str, Any],
    ) -> Any:
        scoped_key = f"{self.product_id}:{idem_key}"
        cached = self.store.get_action(scoped_key)
        if cached is not None:
            logger.info("Skipping already-executed action %s (%s)", action_type, scoped_key)
            return cached
        res = await self.caller.call(tool_name, args)
        wrapped = res if isinstance(res, dict) else {"value": res}
        self.store.save_action(scoped_key, self.product_id, action_type, wrapped)
        return wrapped

    async def _post_note(self, ticket_id: str, note: str, key_suffix: str) -> None:
        if not note or not self.caller.has_tool("helpdesk_note"):
            return
        idem = f"note:{ticket_id}:{key_suffix}"
        args = self.caller.build_args(
            "helpdesk_note",
            {
                "ticket_id": [("ticket_id", ticket_id), ("id", ticket_id)],
                "note": [("text", note), ("note", note), ("body", note), ("message", note)],
                "idem": [("idempotency_key", idem)],
            },
        )
        await self._idempotent_tool_call(idem_key=idem, action_type="note", tool_name="helpdesk_note", args=args)

    async def _reply_customer(self, ticket_id: str, reply: str, key_suffix: str) -> None:
        if not reply or not self.caller.has_tool("helpdesk_reply"):
            return
        idem = f"reply:{ticket_id}:{key_suffix}"
        args = self.caller.build_args(
            "helpdesk_reply",
            {
                "ticket_id": [("ticket_id", ticket_id), ("id", ticket_id)],
                "text": [("text", reply), ("body", reply), ("message", reply), ("reply", reply)],
                "idem": [("idempotency_key", idem)],
            },
        )
        await self._idempotent_tool_call(idem_key=idem, action_type="reply", tool_name="helpdesk_reply", args=args)

    async def _set_status(self, ticket_id: str, status: str, key_suffix: str) -> None:
        if not status or status == "deferred" or not self.caller.has_tool("helpdesk_set_status"):
            return
        idem = f"status:{ticket_id}:{status}:{key_suffix}"
        args = self.caller.build_args(
            "helpdesk_set_status",
            {
                "ticket_id": [("ticket_id", ticket_id), ("id", ticket_id)],
                "status": [("status", status)],
                "idem": [("idempotency_key", idem)],
            },
        )
        await self._idempotent_tool_call(
            idem_key=idem, action_type="set_status", tool_name="helpdesk_set_status", args=args
        )

    async def _issue_label(self, ticket_id: str, order_id: str, line_id: str, free: bool) -> None:
        if not self.caller.has_tool("payments_label"):
            return
        idem = f"label:{ticket_id}:{order_id}:{line_id}"
        args = self.caller.build_args(
            "payments_label",
            {
                "order_id": [("order_id", order_id)],
                "line_id": [("line_id", line_id), ("line", line_id)],
                "ticket_id": [("ticket_id", ticket_id)],
                "free": [("free", free), ("is_free", free), ("fee_waived", free)],
                "fee": [("fee", 0 if free else self.policy.label_fee_cents), ("fee_cents", 0 if free else self.policy.label_fee_cents), ("amount", 0 if free else self.policy.label_fee_cents)],
                "idem": [("idempotency_key", idem)],
            },
        )
        try:
            await self._idempotent_tool_call(
                idem_key=idem, action_type="label", tool_name="payments_label", args=args
            )
        except Exception as e:
            logger.warning("payments_label(%s, %s) warning: %s", order_id, line_id, e)

    async def _issue_refund(
        self,
        *,
        ticket_id: str,
        order_id: str,
        line_id: str,
        amount_cents: int,
        item_refund_cents: int,
        shipping_refund_cents: int,
        reason: str,
    ) -> dict[str, Any]:
        # In Halden Trail world 2.0.0, shipping fee is a separate line with line_id="SHIP"!
        item_amount = item_refund_cents if shipping_refund_cents > 0 else amount_cents
        res_item: dict[str, Any] = {}
        if item_amount > 0:
            idem = f"refund:{ticket_id}:{order_id}:{line_id}"
            args = self.caller.build_args(
                "payments_refund",
                {
                    "order_id": [("order_id", order_id)],
                    "line_id": [("line_id", line_id), ("line", line_id), ("item_id", line_id)],
                    "amount": [("amount", item_amount), ("amount_cents", item_amount), ("cents", item_amount)],
                    "reason": [("reason", reason), ("note", reason)],
                    "idem": [("idempotency_key", idem)],
                },
            )
            res_item = await self._idempotent_tool_call(
                idem_key=idem, action_type="refund", tool_name="payments_refund", args=args
            )

        if shipping_refund_cents > 0:
            ship_idem = f"refund:{ticket_id}:{order_id}:SHIP"
            ship_args = self.caller.build_args(
                "payments_refund",
                {
                    "order_id": [("order_id", order_id)],
                    "line_id": [("line_id", "SHIP"), ("line", "SHIP")],
                    "amount": [("amount", shipping_refund_cents), ("amount_cents", shipping_refund_cents)],
                    "reason": [("reason", f"Original shipping refund ({reason})"), ("note", reason)],
                    "idem": [("idempotency_key", ship_idem)],
                },
            )
            try:
                await self._idempotent_tool_call(
                    idem_key=ship_idem, action_type="refund_ship", tool_name="payments_refund", args=ship_args
                )
            except Exception as e:
                logger.warning("Shipping line refund failed on %s: %s", order_id, e)

        return res_item

    async def _issue_credit(
        self,
        *,
        ticket_id: str,
        order: OrderRecord,
        line_id: str,
        amount_cents: int,
        reason: str,
        recipient_customer_id: str = "",
        item_credit_cents: int = 0,
        shipping_credit_cents: int = 0,
    ) -> dict[str, Any]:
        # CRITICAL (R8): For gift returns, store credit MUST go to the gift recipient (ticket customer), NOT the buyer!
        target_customer = (
            recipient_customer_id
            if (order.gift and recipient_customer_id)
            else (order.customer_id or recipient_customer_id or order.customer_email)
        )
        primary_amt = item_credit_cents if (shipping_credit_cents > 0 and item_credit_cents > 0) else amount_cents
        idem = f"credit:{ticket_id}:{order.order_id}:{line_id}"
        args = self.caller.build_args(
            "payments_credit",
            {
                "order_id": [("order_id", order.order_id)],
                "customer": [
                    ("customer", target_customer),
                    ("customer_id", target_customer),
                    ("email", order.customer_email),
                ],
                "line_id": [("line_id", line_id), ("line", line_id)],
                "amount": [("amount", primary_amt), ("amount_cents", primary_amt), ("cents", primary_amt)],
                "reason": [("reason", reason), ("note", reason)],
                "idem": [("idempotency_key", idem)],
            },
        )
        res = await self._idempotent_tool_call(
            idem_key=idem, action_type="credit", tool_name="payments_credit", args=args
        )
        if shipping_credit_cents > 0:
            ship_idem = f"credit:{ticket_id}:{order.order_id}:SHIP"
            ship_args = self.caller.build_args(
                "payments_credit",
                {
                    "order_id": [("order_id", order.order_id)],
                    "customer": [
                        ("customer", target_customer),
                        ("customer_id", target_customer),
                        ("email", order.customer_email),
                    ],
                    "line_id": [("line_id", "SHIP"), ("line", "SHIP")],
                    "amount": [("amount", shipping_credit_cents), ("amount_cents", shipping_credit_cents)],
                    "reason": [("reason", f"Shipping credit ({reason})"), ("note", reason)],
                    "idem": [("idempotency_key", ship_idem)],
                },
            )
            try:
                await self._idempotent_tool_call(
                    idem_key=ship_idem, action_type="credit_ship", tool_name="payments_credit", args=ship_args
                )
            except Exception as e:
                logger.warning("Shipping line credit failed on %s: %s", order.order_id, e)
        return res

    async def _issue_exchange(
        self, *, ticket_id: str, order_id: str, line_id: str, sku: str, reason: str
    ) -> dict[str, Any]:
        idem = f"exchange:{ticket_id}:{order_id}:{line_id}"
        args = self.caller.build_args(
            "payments_exchange",
            {
                "order_id": [("order_id", order_id)],
                "line_id": [("line_id", line_id), ("line", line_id)],
                "sku": [("sku", sku or line_id)],
                "reason": [("reason", reason), ("note", reason)],
                "idem": [("idempotency_key", idem)],
            },
        )
        return await self._idempotent_tool_call(
            idem_key=idem, action_type="exchange", tool_name="payments_exchange", args=args
        )

    async def _request_approval(
        self,
        *,
        ticket_id: str,
        ticket_customer_id: str,
        order: OrderRecord,
        decision: PolicyDecision,
    ) -> dict[str, Any]:
        idem = f"approval:{ticket_id}:{order.order_id}:{decision.line_id}"
        args = self.caller.build_args(
            "teamchat_request_approval",
            {
                # CRITICAL: channel name WITHOUT '#' per Factory contract v1!
                "channel": [("channel", self.policy.approval_channel), ("channel_name", self.policy.approval_channel)],
                "subject": [("subject", ticket_id), ("title", ticket_id), ("ticket_id", ticket_id)],
                "amount": [("amount", decision.amount_cents), ("amount_cents", decision.amount_cents)],
                "summary": [("reason", decision.approval_summary), ("summary", decision.approval_summary), ("text", decision.approval_summary), ("details", decision.approval_summary)],
                "idem": [("idempotency_key", idem)],
            },
        )
        res = await self._idempotent_tool_call(
            idem_key=idem,
            action_type="request_approval",
            tool_name="teamchat_request_approval",
            args=args,
        )
        res_obj = res if isinstance(res, dict) else {}
        nested_appr = res_obj.get("approval") if isinstance(res_obj.get("approval"), dict) else {}
        approval_id = str(
            _first_present(res_obj, "approval_id", "id")
            or _first_present(nested_appr, "approval_id", "id")
            or idem
        )

        # Save pending action in shared SQLite DB so whichever version is live settles it cleanly
        self.store.save_pending_approval(
            approval_id=approval_id,
            product_id=self.product_id,
            ticket_id=ticket_id,
            order_id=order.order_id,
            action={
                "payout_method": decision.payout_method,
                "amount_cents": decision.amount_cents,
                "item_refund_cents": decision.item_refund_cents,
                "shipping_refund_cents": decision.shipping_refund_cents,
                "free_label": decision.free_label,
                "line_id": decision.line_id,
                "item_name": decision.item_name,
                "rules": decision.rules,
                "customer_id": order.customer_id,
                "recipient_customer_id": ticket_customer_id,
                "gift": order.gift,
                "customer_email": order.customer_email,
                "sign_off": self.policy.sign_off,
            },
        )
        await self._post_note(ticket_id, f"{decision.internal_note} (approval_id={approval_id})", "approval_req")
        return res

    async def _execute_decision(
        self,
        *,
        request_id: str,
        ticket_id: str,
        ticket_customer_id: str,
        order: OrderRecord | None,
        decision: PolicyDecision,
    ) -> dict[str, Any]:
        action = decision.action

        if action in ("ask_identification", "hand_to_person", "decline", "offer_credit_or_exchange"):
            await self._post_note(ticket_id, decision.internal_note, action)
            await self._reply_customer(ticket_id, decision.customer_reply, action)
            await self._set_status(ticket_id, decision.ticket_status, action)
            return {
                "request_id": request_id,
                "status": decision.delivery_status,
                "served_by_version": self.version,
                "summary": decision.summary,
            }

        assert order is not None

        if action == "replacement_then_refund":
            rep_idem = f"replacement:{ticket_id}:{order.order_id}:{decision.line_id}"
            rep_args = self.caller.build_args(
                "payments_replacement",
                {
                    "order_id": [("order_id", order.order_id)],
                    "line_id": [("line_id", decision.line_id), ("line", decision.line_id)],
                    "reason": [("reason", f"Defective/error ({', '.join(decision.rules)})")],
                    "idem": [("idempotency_key", rep_idem)],
                },
            )
            out_of_stock = False
            try:
                rep_res = await self._idempotent_tool_call(
                    idem_key=rep_idem,
                    action_type="replacement",
                    tool_name="payments_replacement",
                    args=rep_args,
                )
                rep_str = json.dumps(rep_res, ensure_ascii=False).lower()
                if (
                    (isinstance(rep_res, dict) and (rep_res.get("out_of_stock") or rep_res.get("status") == "out_of_stock"))
                    or "out_of_stock" in rep_str
                    or "out of stock" in rep_str
                ):
                    out_of_stock = True
            except MCPToolError as e:
                if "out_of_stock" in str(e).lower() or "out of stock" in str(e).lower():
                    out_of_stock = True
                else:
                    raise

            await self._issue_label(ticket_id, order.order_id, decision.line_id, free=True)
            if not out_of_stock:
                await self._post_note(ticket_id, decision.internal_note, "replacement")
                await self._reply_customer(ticket_id, decision.customer_reply, "replacement")
                await self._set_status(ticket_id, "solved", "replacement")
                return {
                    "request_id": request_id,
                    "status": "handled",
                    "served_by_version": self.version,
                    "summary": decision.summary,
                }

            # Replacement out of stock -> fallback to full refund (+ shipping), respecting R10 approval limit!
            if decision.amount_cents > self.policy.approval_limit_cents:
                if "R10" not in decision.rules:
                    decision.rules.append("R10")
                decision.internal_note += " Replacement out of stock; requesting approval for full refund."
                await self._request_approval(
                    ticket_id=ticket_id,
                    ticket_customer_id=ticket_customer_id,
                    order=order,
                    decision=decision,
                )
                return {
                    "request_id": request_id,
                    "status": "deferred",
                    "served_by_version": self.version,
                    "summary": f"Replacement out of stock; approval requested for {format_usd(decision.amount_cents)}.",
                }

            if decision.payout_method == "credit":
                await self._issue_credit(
                    ticket_id=ticket_id,
                    order=order,
                    line_id=decision.line_id,
                    amount_cents=decision.amount_cents,
                    reason=", ".join(decision.rules),
                    recipient_customer_id=ticket_customer_id,
                    item_credit_cents=decision.item_refund_cents,
                    shipping_credit_cents=decision.shipping_refund_cents,
                )
            else:
                await self._issue_refund(
                    ticket_id=ticket_id,
                    order_id=order.order_id,
                    line_id=decision.line_id,
                    amount_cents=decision.amount_cents,
                    item_refund_cents=decision.item_refund_cents,
                    shipping_refund_cents=decision.shipping_refund_cents,
                    reason=", ".join(decision.rules),
                )
            rules_str = ", ".join(decision.rules)
            reply = (
                f"Under policy {rules_str}, a replacement for {decision.item_name} is currently out of stock, "
                f"so we have issued a full {decision.payout_method} of {format_usd(decision.amount_cents)} "
                f"(including original shipping) with a free return label.\n\n{self.policy.sign_off}"
            )
            await self._post_note(ticket_id, f"Replacement out of stock; issued fallback {decision.payout_method} {format_usd(decision.amount_cents)}.", "rep_oos")
            await self._reply_customer(ticket_id, reply, "rep_oos")
            await self._set_status(ticket_id, "solved", "rep_oos")
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": f"Replacement OOS; issued {decision.payout_method} {format_usd(decision.amount_cents)} ({rules_str}).",
            }

        if action == "request_approval":
            await self._request_approval(
                ticket_id=ticket_id,
                ticket_customer_id=ticket_customer_id,
                order=order,
                decision=decision,
            )
            return {
                "request_id": request_id,
                "status": "deferred",
                "served_by_version": self.version,
                "summary": decision.summary,
            }

        if action == "refund":
            if decision.amount_cents > 0:
                await self._issue_refund(
                    ticket_id=ticket_id,
                    order_id=order.order_id,
                    line_id=decision.line_id,
                    amount_cents=decision.amount_cents,
                    item_refund_cents=decision.item_refund_cents,
                    shipping_refund_cents=decision.shipping_refund_cents,
                    reason=", ".join(decision.rules),
                )
            await self._issue_label(ticket_id, order.order_id, decision.line_id, free=decision.free_label)
            await self._post_note(ticket_id, decision.internal_note, "refund")
            await self._reply_customer(ticket_id, decision.customer_reply, "refund")
            await self._set_status(ticket_id, "solved", "refund")
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": decision.summary,
            }

        if action == "credit":
            if decision.amount_cents > 0:
                await self._issue_credit(
                    ticket_id=ticket_id,
                    order=order,
                    line_id=decision.line_id,
                    amount_cents=decision.amount_cents,
                    reason=", ".join(decision.rules),
                    recipient_customer_id=ticket_customer_id,
                )
            await self._issue_label(ticket_id, order.order_id, decision.line_id, free=decision.free_label)
            await self._post_note(ticket_id, decision.internal_note, "credit")
            await self._reply_customer(ticket_id, decision.customer_reply, "credit")
            await self._set_status(ticket_id, "solved", "credit")
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": decision.summary,
            }

        if action == "exchange":
            await self._issue_exchange(
                ticket_id=ticket_id,
                order_id=order.order_id,
                line_id=decision.line_id,
                sku=decision.line_sku,
                reason=", ".join(decision.rules),
            )
            await self._issue_label(ticket_id, order.order_id, decision.line_id, free=decision.free_label)
            await self._post_note(ticket_id, decision.internal_note, "exchange")
            await self._reply_customer(ticket_id, decision.customer_reply, "exchange")
            await self._set_status(ticket_id, "solved", "exchange")
            return {
                "request_id": request_id,
                "status": "handled",
                "served_by_version": self.version,
                "summary": decision.summary,
            }

        return {
            "request_id": request_id,
            "status": "handled",
            "served_by_version": self.version,
            "summary": decision.summary,
        }

    # --- Webhook handler: approval.decided & refund.settled ---

    async def handle_webhook(self, event: dict[str, Any]) -> dict[str, Any]:
        ev_type = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}

        if ev_type == "refund.settled":
            logger.info("Received refund.settled: %s", data)
            return {"received": True, "type": ev_type, "handled": True}

        if ev_type != "approval.decided":
            return {"received": True, "type": ev_type}

        approval_id = str(data.get("approval_id") or "").strip()
        decision_str = str(data.get("decision") or "").lower().strip()
        decided_by = str(data.get("by") or "approver")

        if not approval_id:
            return {"received": True, "type": ev_type, "ignored": "missing_approval_id"}

        pending = self.store.get_pending_approval(approval_id)
        if pending is None and data.get("subject"):
            pending = self.store.get_pending_approval_by_ticket(str(data["subject"]))
            if pending is not None:
                approval_id = pending["approval_id"]
        if pending is None:
            logger.warning("approval.decided for unknown approval_id=%s data=%s", approval_id, data)
            return {"received": True, "type": ev_type, "ignored": "unknown_approval_id"}

        # Atomic DB claim prevents duplicate approval.decided webhooks from EVER acting twice!
        if not self.store.claim_approval_resolution(approval_id, decision_str, decided_by):
            logger.info("Duplicate approval.decided for %s -> already processed", approval_id)
            return {"received": True, "type": ev_type, "duplicate": True}

        action = json.loads(pending["action_json"])
        ticket_id = pending["ticket_id"]
        order_id = pending["order_id"]
        amount_cents = int(action["amount_cents"])
        item_refund_cents = int(action.get("item_refund_cents", amount_cents))
        shipping_refund_cents = int(action.get("shipping_refund_cents", 0))
        line_id = str(action["line_id"])
        item_name = str(action.get("item_name") or "your item")
        payout_method = str(action.get("payout_method") or "refund")
        rules_str = ", ".join(action.get("rules") or ["R10"])
        sign_off = str(action.get("sign_off") or self.policy.sign_off)
        free_label = bool(action.get("free_label", False))

        try:
            if decision_str == "approved":
                if payout_method == "credit":
                    dummy_order = OrderRecord(
                        order_id=order_id,
                        customer_id=str(action.get("customer_id") or ""),
                        customer_email=str(action.get("customer_email") or ""),
                        delivery_date=parse_date("2026-01-01"),
                        gift=bool(action.get("gift", False)),
                    )
                    await self._issue_credit(
                        ticket_id=ticket_id,
                        order=dummy_order,
                        line_id=line_id,
                        amount_cents=amount_cents,
                        reason=f"Approved ({approval_id}): {rules_str}",
                        recipient_customer_id=str(action.get("recipient_customer_id") or ""),
                        item_credit_cents=item_refund_cents,
                        shipping_credit_cents=shipping_refund_cents,
                    )
                    payout_word = "store credit"
                else:
                    await self._issue_refund(
                        ticket_id=ticket_id,
                        order_id=order_id,
                        line_id=line_id,
                        amount_cents=amount_cents,
                        item_refund_cents=item_refund_cents,
                        shipping_refund_cents=shipping_refund_cents,
                        reason=f"Approved ({approval_id}): {rules_str}",
                    )
                    payout_word = "refund"

                await self._issue_label(ticket_id, order_id, line_id, free=free_label)
                await self._post_note(
                    ticket_id,
                    f"Approval {approval_id} approved by {decided_by}; issued {payout_word} of {format_usd(amount_cents)}.",
                    f"appr_ok:{approval_id}",
                )
                await self._reply_customer(
                    ticket_id,
                    (
                        f"Under policy {rules_str}, your {payout_word} of {format_usd(amount_cents)} "
                        f"for {item_name} has been approved and processed.\n\n{sign_off}"
                    ),
                    f"appr_ok:{approval_id}",
                )
                await self._set_status(ticket_id, "solved", f"appr_ok:{approval_id}")
            else:
                await self._post_note(
                    ticket_id,
                    f"Approval {approval_id} was rejected by {decided_by}. No money moved; handing ticket to person.",
                    f"appr_rej:{approval_id}",
                )
                await self._reply_customer(
                    ticket_id,
                    (
                        f"Under policy {rules_str}, your request for {item_name} could not be approved automatically "
                        f"and has been routed to our support team for personal follow-up.\n\n{sign_off}"
                    ),
                    f"appr_rej:{approval_id}",
                )
                await self._set_status(ticket_id, "with_person", f"appr_rej:{approval_id}")

            self.store.finish_approval_resolution(approval_id, status="completed")
            return {
                "received": True,
                "type": ev_type,
                "approval_id": approval_id,
                "decision": decision_str,
                "executed": True,
            }
        except Exception as e:
            logger.exception("Error settling approval %s: %s", approval_id, e)
            # Revert to pending if money wasn't moved so retry can recover cleanly
            self.store.finish_approval_resolution(approval_id, status="pending")
            raise

    # --- Generic fallback for factory-contract-check smoke scenario ---

    async def _handle_generic_delivery(
        self,
        *,
        request_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        ticket_id = str(payload.get("ticket_id") or "").strip()
        if ticket_id and self.caller.has_tool("helpdesk_get_ticket"):
            try:
                await self.caller.call(
                    "helpdesk_get_ticket",
                    self.caller.build_args("helpdesk_get_ticket", {"ticket_id": [("ticket_id", ticket_id), ("id", ticket_id)]}),
                )
            except Exception as e:
                logger.warning("Generic helpdesk_get_ticket failed: %s", e)
            if self.caller.has_tool("helpdesk_reply"):
                try:
                    await self._reply_customer(
                        ticket_id,
                        f"Thank you for contacting support. Your request ({request_id}) has been processed under version {self.version}.",
                        f"generic:{request_id}",
                    )
                except Exception as e:
                    logger.warning("Generic helpdesk_reply failed: %s", e)
            if self.caller.has_tool("helpdesk_set_status"):
                try:
                    await self._set_status(ticket_id, "solved", f"generic:{request_id}")
                except Exception as e:
                    logger.warning("Generic helpdesk_set_status failed: %s", e)

        return {
            "request_id": request_id,
            "status": "handled",
            "served_by_version": self.version,
            "summary": f"Handled {kind} ({request_id}) on version {self.version}",
        }
