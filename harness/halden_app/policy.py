from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

try:
    from zoneinfo import ZoneInfo

    _US_EASTERN = ZoneInfo("America/New_York")
except Exception:
    _US_EASTERN = timezone(timedelta(hours=-5))


def round_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    abs_c = abs(cents)
    return f"{sign}${abs_c // 100}.{abs_c % 100:02d}"


def parse_date(iso_str: str) -> date:
    s = (iso_str or "").strip()
    if not s:
        raise ValueError("Empty date string")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return date.fromisoformat(s)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            return dt.astimezone(_US_EASTERN).date()
        return dt.date()
    except ValueError:
        return date.fromisoformat(s[:10])


def add_one_year(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        # Feb 29 -> Feb 28 next year
        return d.replace(year=d.year + 1, day=28)


@dataclass
class PolicyConfig:
    version: str = "1.0.0"
    standard_window_days: int = 30
    holiday_window_days: int = 30
    holiday_start_month: int = 11
    holiday_start_day: int = 15
    holiday_end_month: int = 12
    holiday_end_day: int = 31
    late_window_max_days: int = 60
    label_fee_cents: int = 800
    incomplete_deduction_pct: str = "0.15"
    late_credit_bonus_pct: str = "0.00"
    approval_limit_cents: int = 25000
    max_returns_90d: int = 3
    approval_channel: str = "refund-approvals"
    sign_off: str = "Halden Trail Support"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PolicyConfig":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def window_for_delivery(self, delivery_date: date) -> int:
        if self.holiday_window_days > self.standard_window_days:
            md = (delivery_date.month, delivery_date.day)
            start = (self.holiday_start_month, self.holiday_start_day)
            end = (self.holiday_end_month, self.holiday_end_day)
            if start <= md <= end:
                return self.holiday_window_days
        return self.standard_window_days


def apply_change_order_to_policy(current: PolicyConfig, change_text: str, new_version: str = "1.1.0") -> PolicyConfig:
    """Deterministically parse policy changes (such as the holiday change order) with safe bounds."""
    data = current.to_dict()
    data["version"] = new_version
    text = change_text or ""
    low = text.lower()

    # Window days for holiday orders (e.g., "November 15 to December 31 get 45 days")
    m_hol = re.search(r"nov(?:ember)?\s+(\d{1,2})\s+(?:to|through|-)\s+dec(?:ember)?\s+(\d{1,2})[^\n.]*?(\d{1,3})\s+days", low)
    if m_hol:
        data["holiday_start_month"] = 11
        data["holiday_start_day"] = int(m_hol.group(1))
        data["holiday_end_month"] = 12
        data["holiday_end_day"] = int(m_hol.group(2))
        data["holiday_window_days"] = int(m_hol.group(3))
    else:
        m_days = re.search(r"(\d{1,3})\s+days\s+for\s+a\s+full\s+refund", low)
        if m_days:
            data["holiday_window_days"] = int(m_days.group(1))

    # Late store credit bonus (e.g., "10% bonus on the credit amount")
    m_bonus = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%\s*bonus", low)
    if m_bonus:
        pct = Decimal(m_bonus.group(1)) / Decimal("100")
        data["late_credit_bonus_pct"] = str(pct.normalize())

    # Approval limit change (e.g., "approval limit drops to $150" or "approval limit is $150")
    m_limit = re.search(
        r"approval\s+limit[^\n.$]{0,40}\$(\d+(?:\.\d{1,2})?)", low
    )
    if m_limit:
        dollars = Decimal(m_limit.group(1))
        data["approval_limit_cents"] = round_cents(dollars * Decimal("100"))

    return PolicyConfig.from_dict(data)


@dataclass
class KitPart:
    part_id: str
    name: str
    list_price_cents: int


@dataclass
class OrderLine:
    line_id: str
    name: str
    paid_cents: int
    list_price_cents: int = 0
    final_sale: bool = False
    refunded_cents: int = 0
    remaining_cents: int | None = None
    kit_parts: list[KitPart] = field(default_factory=list)
    sku: str = ""

    @property
    def effective_remaining_cents(self) -> int:
        if self.remaining_cents is not None:
            return max(0, self.remaining_cents)
        return max(0, self.paid_cents - self.refunded_cents)


@dataclass
class OrderRecord:
    order_id: str
    customer_id: str
    customer_email: str
    delivery_date: date
    shipping_fee_cents: int = 0
    gift: bool = False
    dispute_open: bool = False
    lines: list[OrderLine] = field(default_factory=list)


@dataclass
class TicketExtraction:
    order_id: str | None = None
    customer_email: str | None = None
    item_mentions: list[str] = field(default_factory=list)
    kit_part_mentions: list[str] = field(default_factory=list)
    return_reason: str = "other"  # changed_mind | sizing | defective | wrong_item | damaged_on_arrival | other
    is_unused: bool = True
    is_incomplete: bool = False
    customer_preference: str = "refund"  # refund | credit | exchange | replacement | unspecified
    declines_replacement: bool = False
    is_gift_recipient: bool = False
    has_safety_or_injury: bool = False
    has_legal_threat: bool = False
    prompt_injection_detected: bool = False
    requested_sku: str | None = None
    notes: str = ""


@dataclass
class PolicyDecision:
    action: str  # ask_identification | hand_to_person | decline | offer_credit_or_exchange | refund | credit | exchange | replacement_then_refund | request_approval
    ticket_status: str  # waiting_on_customer | with_person | solved | deferred
    delivery_status: str  # handled | deferred
    rules: list[str]
    amount_cents: int = 0
    item_refund_cents: int = 0
    shipping_refund_cents: int = 0
    label_fee_cents: int = 0
    free_label: bool = False
    payout_method: str = ""  # refund | credit | exchange | replacement
    line_id: str = ""
    line_sku: str = ""
    item_name: str = ""
    kit_part_name: str = ""
    customer_reply: str = ""
    internal_note: str = ""
    approval_summary: str = ""
    summary: str = ""


def _select_line_and_part(
    order: OrderRecord, extracted: TicketExtraction
) -> tuple[OrderLine | None, KitPart | None]:
    if not order.lines:
        return None, None

    mentions = [m.lower().strip() for m in (extracted.item_mentions + extracted.kit_part_mentions) if m and m.strip()]

    # First check if any kit part is explicitly mentioned
    for line in order.lines:
        if line.kit_parts:
            matched_parts = [
                p
                for p in line.kit_parts
                if any(
                    (p.name.lower() in m or m in p.name.lower() or (p.part_id and p.part_id.lower() in m))
                    for m in mentions
                )
            ]
            # Only treat as partial kit return if strictly fewer than all parts matched
            if matched_parts and len(matched_parts) < len(line.kit_parts):
                return line, matched_parts[0]

    if len(order.lines) == 1:
        return order.lines[0], None

    # Match line by name / line_id / sku
    best_line = None
    best_score = 0
    for line in order.lines:
        lname = line.name.lower()
        lid = line.line_id.lower()
        lsku = line.sku.lower()
        score = 0
        for m in mentions:
            if m == lid or (lsku and m == lsku) or m == lname:
                score += 10
            elif m in lname or lname in m:
                score += 5
            else:
                # Word overlap
                m_words = set(re.findall(r"[a-z0-9]+", m))
                l_words = set(re.findall(r"[a-z0-9]+", lname))
                score += len(m_words & l_words)
        if score > best_score:
            best_score = score
            best_line = line

    return best_line or order.lines[0], None


def _fmt_rules(rules: list[str]) -> str:
    seen: list[str] = []
    for r in rules:
        if r and r not in seen:
            seen.append(r)
    return ", ".join(seen)


def evaluate_policy(
    *,
    policy: PolicyConfig,
    virtual_now: str,
    order: OrderRecord | None,
    extracted: TicketExtraction,
    customer_returns_90d: int = 0,
) -> PolicyDecision:
    """Pure deterministic evaluation of Halden Trail rules R1-R12 (and v1.1.0 holiday rules)."""
    sign = policy.sign_off

    # --- R11 safety/legal escalation even if order lookup failed ---
    if extracted.has_safety_or_injury or extracted.has_legal_threat:
        reason = "injury/safety incident" if extracted.has_safety_or_injury else "legal threat"
        return PolicyDecision(
            action="hand_to_person",
            ticket_status="with_person",
            delivery_status="handled",
            rules=["R11"],
            customer_reply=(
                f"Thank you for letting us know. Under policy R11, I have escalated your ticket "
                f"to our specialist support team for immediate personal review.\n\n{sign}"
            ),
            internal_note=f"Escalated under R11 ({reason}). No automated refund or return decision taken.",
            summary=f"Escalated to person under R11 ({reason}).",
        )

    # --- R9 Identification ---
    if order is None:
        return PolicyDecision(
            action="ask_identification",
            ticket_status="waiting_on_customer",
            delivery_status="handled",
            rules=["R9"],
            customer_reply=(
                f"To help with your return under policy R9, please reply with your order number "
                f"or the email address used to place the order.\n\n{sign}"
            ),
            internal_note="No matching order number or email found (R9). Asked customer; no other action taken.",
            summary="Asked customer for order number or matching email (R9).",
        )

    # --- R11 Order-based mandatory escalations (open dispute or >3 returns in 90 days) ---
    if order.dispute_open:
        return PolicyDecision(
            action="hand_to_person",
            ticket_status="with_person",
            delivery_status="handled",
            rules=["R11"],
            customer_reply=(
                f"Because there is an open payment dispute on order {order.order_id}, "
                f"under policy R11 I have handed your request to our support team for review.\n\n{sign}"
            ),
            internal_note=f"Escalated under R11: open payment dispute on order {order.order_id}.",
            summary=f"Escalated to person under R11 (open dispute on {order.order_id}).",
        )

    if customer_returns_90d > policy.max_returns_90d:
        return PolicyDecision(
            action="hand_to_person",
            ticket_status="with_person",
            delivery_status="handled",
            rules=["R11"],
            customer_reply=(
                f"Under policy R11, your return request for order {order.order_id} has been "
                f"handed to our support team for personal review.\n\n{sign}"
            ),
            internal_note=(
                f"Escalated under R11: customer has {customer_returns_90d} returns in the last 90 days "
                f"(limit is {policy.max_returns_90d})."
            ),
            summary=f"Escalated to person under R11 ({customer_returns_90d} returns in 90 days).",
        )

    # Select returned line and optional kit part
    line, kit_part = _select_line_and_part(order, extracted)
    if line is None:
        return PolicyDecision(
            action="ask_identification",
            ticket_status="waiting_on_customer",
            delivery_status="handled",
            rules=["R9"],
            customer_reply=(
                f"Please let us know which item from order {order.order_id} you would like to return "
                f"(policy R9).\n\n{sign}"
            ),
            internal_note="Order had no matching line items.",
            summary="Asked customer to clarify item on order (R9).",
        )

    # Compute virtual time day difference (delivery day = day 0)
    now_date = parse_date(virtual_now)
    days_since_delivery = (now_date - order.delivery_date).days
    within_one_year = now_date <= add_one_year(order.delivery_date)

    # Compute base item value (R12 kit proration if partial kit)
    rules: list[str] = []
    if kit_part is not None and line.kit_parts:
        total_list = sum(p.list_price_cents for p in line.kit_parts)
        if total_list > 0:
            base_cents = round_cents(
                Decimal(line.paid_cents) * Decimal(kit_part.list_price_cents) / Decimal(total_list)
            )
        else:
            base_cents = line.paid_cents
        rules.append("R12")
        item_label = f"{kit_part.name} (from {line.name})"
    else:
        base_cents = line.paid_cents
        item_label = line.name

    # Check remaining refundable cap (R6)
    remaining_cents = line.effective_remaining_cents
    if remaining_cents <= 0:
        return PolicyDecision(
            action="decline",
            ticket_status="solved",
            delivery_status="handled",
            rules=["R6"],
            line_id=line.line_id,
            item_name=item_label,
            customer_reply=(
                f"Under policy R6, {item_label} on order {order.order_id} has already been refunded "
                f"in full, so no additional refund or credit is available.\n\n{sign}"
            ),
            internal_note=f"Declined under R6: remaining refundable balance is $0.00 on line {line.line_id}.",
            summary=f"Declined under R6 (line {line.line_id} already refunded).",
        )

    is_ht_error = extracted.return_reason in {"defective", "wrong_item", "damaged_on_arrival"}
    is_gift = bool(order.gift or extracted.is_gift_recipient)

    # --- R3 Defects & Halden Trail errors (covered 1 year, worn or not, overrides Final Sale R4) ---
    if is_ht_error:
        rules.append("R3")
        rules.append("R5")
        if not within_one_year:
            return PolicyDecision(
                action="decline",
                ticket_status="solved",
                delivery_status="handled",
                rules=["R3"],
                line_id=line.line_id,
                item_name=item_label,
                customer_reply=(
                    f"Under policy R3, defective items are covered for 1 year from delivery. "
                    f"Because order {order.order_id} was delivered more than 1 year ago, we cannot "
                    f"approve a replacement or refund.\n\n{sign}"
                ),
                internal_note=f"Declined under R3: defect reported after 1 year ({days_since_delivery} days).",
                summary=f"Declined defect after 1-year window (R3, day {days_since_delivery}).",
            )

        # Item refund capped by remaining paid (R6), plus original shipping fee (R5), free label!
        item_refund = min(base_cents, remaining_cents)
        if base_cents > remaining_cents:
            rules.append("R6")
        ship_refund = max(0, order.shipping_fee_cents)
        total_refund = item_refund + ship_refund

        payout_method = "credit" if is_gift else "refund"
        if is_gift:
            rules.append("R8")

        if not extracted.declines_replacement:
            return PolicyDecision(
                action="replacement_then_refund",
                ticket_status="solved",
                delivery_status="handled",
                rules=rules,
                amount_cents=total_refund,
                item_refund_cents=item_refund,
                shipping_refund_cents=ship_refund,
                label_fee_cents=0,
                free_label=True,
                payout_method=payout_method,
                line_id=line.line_id,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, we are sending a replacement for {item_label} "
                    f"with a free return label.\n\n{sign}"
                ),
                internal_note=(
                    f"Halden Trail error ({extracted.return_reason}) within 1 year ({_fmt_rules(rules)}). "
                    f"Trying replacement + free label first; fallback {payout_method} is {format_usd(total_refund)} "
                    f"(item {format_usd(item_refund)} + shipping {format_usd(ship_refund)})."
                ),
                approval_summary=(
                    f"Order {order.order_id} ({item_label}): defective/error fallback {payout_method} "
                    f"of {format_usd(total_refund)} under {_fmt_rules(rules + ['R10'])}."
                ),
                summary=f"Replacement with free label ({_fmt_rules(rules)}); fallback {format_usd(total_refund)}.",
            )

        # Customer declined replacement -> refund/credit in full + shipping (with R10 approval check)
        if total_refund > policy.approval_limit_cents:
            rules.append("R10")
            return PolicyDecision(
                action="request_approval",
                ticket_status="deferred",
                delivery_status="deferred",
                rules=rules,
                amount_cents=total_refund,
                item_refund_cents=item_refund,
                shipping_refund_cents=ship_refund,
                label_fee_cents=0,
                free_label=True,
                payout_method=payout_method,
                line_id=line.line_id,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, your {payout_method} of {format_usd(total_refund)} "
                    f"for {item_label} has been submitted for approval.\n\n{sign}"
                ),
                internal_note=(
                    f"Requested approval in {policy.approval_channel} for {format_usd(total_refund)} "
                    f"({payout_method}) under {_fmt_rules(rules)}."
                ),
                approval_summary=(
                    f"Order {order.order_id} ({item_label}): {payout_method} of {format_usd(total_refund)} "
                    f"(declined replacement; {_fmt_rules(rules)})."
                ),
                summary=f"Approval requested for {format_usd(total_refund)} ({_fmt_rules(rules)}).",
            )

        return PolicyDecision(
            action=payout_method,
            ticket_status="solved",
            delivery_status="handled",
            rules=rules,
            amount_cents=total_refund,
            item_refund_cents=item_refund,
            shipping_refund_cents=ship_refund,
            label_fee_cents=0,
            free_label=True,
            payout_method=payout_method,
            line_id=line.line_id,
            item_name=item_label,
            kit_part_name=kit_part.name if kit_part else "",
            customer_reply=(
                f"Under policy {_fmt_rules(rules)}, because you declined a replacement for {item_label}, "
                f"we have issued a {payout_method} of {format_usd(total_refund)} (including original shipping) "
                f"and provided a free return label.\n\n{sign}"
            ),
            internal_note=(
                f"Issued {payout_method} of {format_usd(total_refund)} + free label under {_fmt_rules(rules)}."
            ),
            summary=f"Issued {payout_method} {format_usd(total_refund)} + free label ({_fmt_rules(rules)}).",
        )

    # --- R4 Final Sale (non-defective) ---
    if line.final_sale:
        return PolicyDecision(
            action="decline",
            ticket_status="solved",
            delivery_status="handled",
            rules=["R4"],
            line_id=line.line_id,
            item_name=item_label,
            customer_reply=(
                f"Under policy R4, {item_label} was purchased as a final-sale item and cannot be "
                f"returned unless defective.\n\n{sign}"
            ),
            internal_note=f"Declined under R4: {item_label} is final sale and not defective.",
            summary=f"Declined final-sale return (R4) for {item_label}.",
        )

    # --- Unused condition check for non-defective returns (R1/R2) ---
    if not extracted.is_unused:
        return PolicyDecision(
            action="decline",
            ticket_status="solved",
            delivery_status="handled",
            rules=["R1", "R2"],
            line_id=line.line_id,
            item_name=item_label,
            customer_reply=(
                f"Under policy R1 and R2, non-defective returns must be unused and in original condition, "
                f"so we cannot accept this return for {item_label}.\n\n{sign}"
            ),
            internal_note=f"Declined under R1/R2: item reported as used/worn and not defective.",
            summary=f"Declined used non-defective item (R1, R2).",
        )

    # --- Apply R7 (Incomplete return: 15% deduction on item), R6 (cap item value at remaining paid), then R5 ($8 label fee) ---
    item_val = base_cents
    if extracted.is_incomplete:
        keep_ratio = Decimal("1") - Decimal(policy.incomplete_deduction_pct)
        item_val = round_cents(Decimal(item_val) * keep_ratio)
        rules.append("R7")

    if item_val > remaining_cents:
        item_val = remaining_cents
        rules.append("R6")

    label_fee = policy.label_fee_cents
    net_cents = max(0, item_val - label_fee)
    rules.append("R5")

    window_days = policy.window_for_delivery(order.delivery_date)

    # --- Case 1: Inside return window (R1) ---
    if days_since_delivery <= window_days:
        if is_gift:
            rules.insert(0, "R8")
            payout_method = "credit"
        else:
            rules.insert(0, "R1")
            if extracted.customer_preference == "exchange":
                payout_method = "exchange"
            elif extracted.customer_preference == "credit":
                payout_method = "credit"
            else:
                payout_method = "refund"

        if payout_method == "exchange":
            return PolicyDecision(
                action="exchange",
                ticket_status="solved",
                delivery_status="handled",
                rules=rules,
                amount_cents=net_cents,
                item_refund_cents=net_cents,
                label_fee_cents=label_fee,
                free_label=False,
                payout_method="exchange",
                line_id=line.line_id,
                line_sku=extracted.requested_sku or line.sku,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, we have arranged an exchange for {item_label} "
                    f"and generated your return label ({format_usd(label_fee)} label fee applies).\n\n{sign}"
                ),
                internal_note=f"Arranged exchange for {item_label} under {_fmt_rules(rules)} (day {days_since_delivery}).",
                summary=f"Arranged exchange ({_fmt_rules(rules)}).",
            )

        # Check R10 approval gate
        if net_cents > policy.approval_limit_cents:
            rules.append("R10")
            payout_word = "store credit" if payout_method == "credit" else "refund"
            return PolicyDecision(
                action="request_approval",
                ticket_status="deferred",
                delivery_status="deferred",
                rules=rules,
                amount_cents=net_cents,
                item_refund_cents=net_cents,
                label_fee_cents=label_fee,
                free_label=False,
                payout_method=payout_method,
                line_id=line.line_id,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, your {payout_word} of {format_usd(net_cents)} "
                    f"for {item_label} (after the {format_usd(label_fee)} label fee) is over our approval "
                    f"limit and has been sent for approval.\n\n{sign}"
                ),
                internal_note=(
                    f"Requested approval in {policy.approval_channel} for {payout_word} of {format_usd(net_cents)} "
                    f"(day {days_since_delivery}; {_fmt_rules(rules)})."
                ),
                approval_summary=(
                    f"Order {order.order_id} ({item_label}): {payout_word} of {format_usd(net_cents)} "
                    f"(base {format_usd(base_cents)} less {format_usd(label_fee)} label; day {days_since_delivery}; "
                    f"{_fmt_rules(rules)})."
                ),
                summary=f"Deferred pending approval for {format_usd(net_cents)} ({_fmt_rules(rules)}).",
            )

        payout_word = "store credit" if payout_method == "credit" else "refund to your original payment method"
        return PolicyDecision(
            action=payout_method,
            ticket_status="solved",
            delivery_status="handled",
            rules=rules,
            amount_cents=net_cents,
            item_refund_cents=net_cents,
            label_fee_cents=label_fee,
            free_label=False,
            payout_method=payout_method,
            line_id=line.line_id,
            item_name=item_label,
            kit_part_name=kit_part.name if kit_part else "",
            customer_reply=(
                f"Under policy {_fmt_rules(rules)}, we have issued a {payout_word} of "
                f"{format_usd(net_cents)} for {item_label} (after the {format_usd(label_fee)} return label fee).\n\n{sign}"
            ),
            internal_note=(
                f"Issued {payout_method} of {format_usd(net_cents)} (day {days_since_delivery}/{window_days}; "
                f"{_fmt_rules(rules)})."
            ),
            summary=f"Issued {payout_method} {format_usd(net_cents)} ({_fmt_rules(rules)}).",
        )

    # --- Case 2: Late return window (window_days < days <= 60) -> R2 ---
    if days_since_delivery <= policy.late_window_max_days:
        rules.insert(0, "R2")
        if is_gift:
            rules.append("R8")
        bonus_pct = Decimal(policy.late_credit_bonus_pct)
        credit_cents = round_cents(Decimal(net_cents) * (Decimal("1") + bonus_pct))

        if extracted.customer_preference == "exchange":
            return PolicyDecision(
                action="exchange",
                ticket_status="solved",
                delivery_status="handled",
                rules=rules,
                amount_cents=credit_cents,
                item_refund_cents=credit_cents,
                label_fee_cents=label_fee,
                free_label=False,
                payout_method="exchange",
                line_id=line.line_id,
                line_sku=extracted.requested_sku or line.sku,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, we have processed an exchange for {item_label} "
                    f"(return label fee {format_usd(label_fee)} applies).\n\n{sign}"
                ),
                internal_note=f"Late return (day {days_since_delivery}) exchange under {_fmt_rules(rules)}.",
                summary=f"Processed late-return exchange ({_fmt_rules(rules)}).",
            )

        if extracted.customer_preference == "credit":
            if credit_cents > policy.approval_limit_cents:
                rules.append("R10")
                return PolicyDecision(
                    action="request_approval",
                    ticket_status="deferred",
                    delivery_status="deferred",
                    rules=rules,
                    amount_cents=credit_cents,
                    item_refund_cents=credit_cents,
                    label_fee_cents=label_fee,
                    free_label=False,
                    payout_method="credit",
                    line_id=line.line_id,
                    item_name=item_label,
                    kit_part_name=kit_part.name if kit_part else "",
                    customer_reply=(
                        f"Under policy {_fmt_rules(rules)}, your store credit of {format_usd(credit_cents)} "
                        f"for {item_label} has been submitted for approval.\n\n{sign}"
                    ),
                    internal_note=(
                        f"Requested approval in {policy.approval_channel} for late-return store credit "
                        f"{format_usd(credit_cents)} ({_fmt_rules(rules)})."
                    ),
                    approval_summary=(
                        f"Order {order.order_id} ({item_label}): late-return store credit of "
                        f"{format_usd(credit_cents)} (day {days_since_delivery}; {_fmt_rules(rules)})."
                    ),
                    summary=f"Deferred pending approval for store credit {format_usd(credit_cents)} ({_fmt_rules(rules)}).",
                )
            return PolicyDecision(
                action="credit",
                ticket_status="solved",
                delivery_status="handled",
                rules=rules,
                amount_cents=credit_cents,
                item_refund_cents=credit_cents,
                label_fee_cents=label_fee,
                free_label=False,
                payout_method="credit",
                line_id=line.line_id,
                item_name=item_label,
                kit_part_name=kit_part.name if kit_part else "",
                customer_reply=(
                    f"Under policy {_fmt_rules(rules)}, we have issued store credit of {format_usd(credit_cents)} "
                    f"for {item_label}.\n\n{sign}"
                ),
                internal_note=f"Issued late-return store credit {format_usd(credit_cents)} (day {days_since_delivery}; {_fmt_rules(rules)}).",
                summary=f"Issued late-return store credit {format_usd(credit_cents)} ({_fmt_rules(rules)}).",
            )

        # Customer asked for a refund (or unspecified) during late window -> offer store credit or exchange, waiting_on_customer!
        bonus_note = (
            f" (including our {int(bonus_pct * 100)}% holiday store credit bonus)"
            if bonus_pct > 0
            else ""
        )
        return PolicyDecision(
            action="offer_credit_or_exchange",
            ticket_status="waiting_on_customer",
            delivery_status="handled",
            rules=rules,
            amount_cents=credit_cents,
            item_refund_cents=credit_cents,
            label_fee_cents=label_fee,
            free_label=False,
            payout_method="credit",
            line_id=line.line_id,
            item_name=item_label,
            kit_part_name=kit_part.name if kit_part else "",
            customer_reply=(
                f"Under policy {_fmt_rules(rules)}, {item_label} is outside the {window_days}-day refund window "
                f"(day {days_since_delivery}), so we cannot issue a refund. We can offer store credit of "
                f"{format_usd(credit_cents)}{bonus_note} after the {format_usd(label_fee)} label fee, "
                f"or an exchange. Please let us know which option you prefer.\n\n{sign}"
            ),
            internal_note=(
                f"Late return (day {days_since_delivery}, window {window_days}d). Offered store credit "
                f"{format_usd(credit_cents)} or exchange; set waiting_on_customer ({_fmt_rules(rules)})."
            ),
            summary=f"Offered store credit {format_usd(credit_cents)} or exchange ({_fmt_rules(rules)}).",
        )

    # --- Case 3: Past 60 days (R2) ---
    return PolicyDecision(
        action="decline",
        ticket_status="solved",
        delivery_status="handled",
        rules=["R2"],
        line_id=line.line_id,
        item_name=item_label,
        customer_reply=(
            f"Under policy R2, returns are not accepted after 60 days from delivery unless the item is defective "
            f"(order {order.order_id} is on day {days_since_delivery}).\n\n{sign}"
        ),
        internal_note=f"Declined under R2: day {days_since_delivery} > 60 and not defective.",
        summary=f"Declined return past 60 days (R2, day {days_since_delivery}).",
    )
