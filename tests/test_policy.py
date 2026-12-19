from __future__ import annotations

from harness.halden_app.extractor import heuristic_extract
from harness.halden_app.policy import (
    KitPart,
    OrderLine,
    OrderRecord,
    PolicyConfig,
    TicketExtraction,
    apply_change_order_to_policy,
    evaluate_policy,
    parse_date,
)

ROSA_HOLIDAY_CHANGE = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 "
    "get 45 days for a full refund; other orders keep 30. Store credit for late returns gets "
    "a 10% bonus on the credit amount, after the label fee. And finance wants to see more of "
    "the refunds: the approval limit drops to $150. Everything else stays the same."
)


def test_e1_rain_jacket_standard_refund():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E1",
        customer_id="c1",
        customer_email="c1@example.com",
        delivery_date=parse_date("2026-12-01"),
        lines=[OrderLine(line_id="L1", name="Rain jacket", paid_cents=18000)],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E1", return_reason="sizing", is_unused=True),
    )
    assert dec.action == "refund"
    assert dec.amount_cents == 17200
    assert dec.ticket_status == "solved"
    assert "R1" in dec.rules and "R5" in dec.rules
    assert "Halden Trail Support" in dec.customer_reply


def test_e2_tent_requires_approval_over_250():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E2",
        customer_id="c2",
        customer_email="c2@example.com",
        delivery_date=parse_date("2026-11-28"),
        lines=[OrderLine(line_id="L1", name="Two-person tent", paid_cents=42000)],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E2", return_reason="changed_mind", is_unused=True),
    )
    assert dec.action == "request_approval"
    assert dec.delivery_status == "deferred"
    assert dec.amount_cents == 41200
    assert {"R1", "R5", "R10"}.issubset(set(dec.rules))


def test_r10_exact_250_does_not_require_approval():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-250",
        customer_id="c250",
        customer_email="c250@example.com",
        delivery_date=parse_date("2026-12-01"),
        lines=[OrderLine(line_id="L1", name="Pack", paid_cents=25800)],  # 25800 - 800 = 25000 exact
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-10T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-250", return_reason="changed_mind", is_unused=True),
    )
    assert dec.action == "refund"
    assert dec.amount_cents == 25000
    assert "R10" not in dec.rules


def test_e3_late_return_offers_store_credit_or_exchange():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E3",
        customer_id="c3",
        customer_email="c3@example.com",
        delivery_date=parse_date("2026-10-20"),
        lines=[OrderLine(line_id="L1", name="Hiking boots", paid_cents=16000)],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(
            order_id="ORD-E3", return_reason="changed_mind", is_unused=True, customer_preference="refund"
        ),
    )
    assert dec.action == "offer_credit_or_exchange"
    assert dec.amount_cents == 15200
    assert dec.ticket_status == "waiting_on_customer"
    assert "R2" in dec.rules and "R5" in dec.rules


def test_e4_defective_headlamp_replacement_and_shipping_fallback():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E4",
        customer_id="c4",
        customer_email="c4@example.com",
        delivery_date=parse_date("2026-12-10"),
        shipping_fee_cents=695,
        lines=[OrderLine(line_id="L1", name="Headlamp", paid_cents=4500, final_sale=True)],  # R3 overrides R4!
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-11T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E4", return_reason="damaged_on_arrival", is_unused=False),
    )
    assert dec.action == "replacement_then_refund"
    assert dec.free_label is True
    assert dec.amount_cents == 5195
    assert dec.item_refund_cents == 4500
    assert dec.shipping_refund_cents == 695


def test_e5_final_sale_declined():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E5",
        customer_id="c5",
        customer_email="c5@example.com",
        delivery_date=parse_date("2026-12-09"),
        lines=[OrderLine(line_id="L1", name="Clearance gloves", paid_cents=2000, final_sale=True)],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E5", return_reason="changed_mind", is_unused=True),
    )
    assert dec.action == "decline"
    assert dec.rules == ["R4"]
    assert dec.ticket_status == "solved"


def test_e6_missing_identification():
    policy = PolicyConfig()
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=None,
        extracted=TicketExtraction(return_reason="changed_mind"),
    )
    assert dec.action == "ask_identification"
    assert dec.rules == ["R9"]
    assert dec.ticket_status == "waiting_on_customer"


def test_e7_gift_recipient_store_credit():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E7",
        customer_id="c7",
        customer_email="c7@example.com",
        delivery_date=parse_date("2026-12-04"),
        gift=True,
        lines=[OrderLine(line_id="L1", name="Fleece", paid_cents=9000)],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(
            order_id="ORD-E7", return_reason="changed_mind", customer_preference="refund", is_gift_recipient=True
        ),
    )
    assert dec.action == "credit"
    assert dec.amount_cents == 8200
    assert "R8" in dec.rules and "R5" in dec.rules


def test_e8_safety_injury_and_e10_frequent_returns():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E8",
        customer_id="c8",
        customer_email="c8@example.com",
        delivery_date=parse_date("2026-11-24"),
        lines=[OrderLine(line_id="L1", name="Camp stove", paid_cents=11000)],
    )
    ext = heuristic_extract("It leaked fuel and flared up, I burned my hand.")
    assert ext.has_safety_or_injury is True
    dec8 = evaluate_policy(policy=policy, virtual_now="2026-12-14T10:00:00Z", order=order, extracted=ext)
    assert dec8.action == "hand_to_person"
    assert dec8.ticket_status == "with_person"
    assert dec8.rules == ["R11"]

    dec10 = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E8", return_reason="changed_mind", is_unused=True),
        customer_returns_90d=4,
    )
    assert dec10.action == "hand_to_person"
    assert dec10.rules == ["R11"]


def test_e9_cook_kit_proration_exact_cent():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-E9",
        customer_id="c9",
        customer_email="c9@example.com",
        delivery_date=parse_date("2026-12-02"),
        lines=[
            OrderLine(
                line_id="L1",
                name="Cook kit",
                paid_cents=12000,
                kit_parts=[
                    KitPart(part_id="P1", name="pot", list_price_cents=8000),
                    KitPart(part_id="P2", name="pan", list_price_cents=6000),
                ],
            )
        ],
    )
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-E9", kit_part_mentions=["pan"], is_unused=True),
    )
    assert dec.action == "refund"
    assert dec.amount_cents == 4343
    assert {"R12", "R1", "R5"}.issubset(set(dec.rules))


def test_r7_incomplete_and_r6_cap():
    policy = PolicyConfig()
    order = OrderRecord(
        order_id="ORD-R7",
        customer_id="cr7",
        customer_email="cr7@example.com",
        delivery_date=parse_date("2026-12-05"),
        lines=[OrderLine(line_id="L1", name="Tent", paid_cents=10000, refunded_cents=3000, remaining_cents=7000)],
    )
    # 15% off $100 = $85 -> R6 capped at $70 remaining -> less $8 label = $62
    dec = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T10:00:00Z",
        order=order,
        extracted=TicketExtraction(order_id="ORD-R7", is_incomplete=True, is_unused=True),
    )
    assert dec.action == "refund"
    assert dec.amount_cents == 6200
    assert "R7" in dec.rules and "R6" in dec.rules


def test_holiday_change_order_v1_1_0():
    v1 = PolicyConfig()
    v2 = apply_change_order_to_policy(v1, ROSA_HOLIDAY_CHANGE, new_version="1.1.0")
    assert v2.version == "1.1.0"
    assert v2.holiday_window_days == 45
    assert v2.late_credit_bonus_pct == "0.1"
    assert v2.approval_limit_cents == 15000

    # E1 ($172) now needs approval (> $150)
    e1_order = OrderRecord(
        order_id="ORD-E1B",
        customer_id="c1",
        customer_email="c1@example.com",
        delivery_date=parse_date("2026-12-01"),
        lines=[OrderLine(line_id="L1", name="Rain jacket", paid_cents=18000)],
    )
    dec1 = evaluate_policy(
        policy=v2,
        virtual_now="2026-12-14T10:00:00Z",
        order=e1_order,
        extracted=TicketExtraction(order_id="ORD-E1B", return_reason="sizing", is_unused=True),
    )
    assert dec1.action == "request_approval"
    assert dec1.amount_cents == 17200

    # E3 ($160, Oct 20 delivery -> day 55) earns $167.20 ($152 + 10%)
    e3_order = OrderRecord(
        order_id="ORD-E3B",
        customer_id="c3",
        customer_email="c3@example.com",
        delivery_date=parse_date("2026-10-20"),
        lines=[OrderLine(line_id="L1", name="Hiking boots", paid_cents=16000)],
    )
    dec3 = evaluate_policy(
        policy=v2,
        virtual_now="2026-12-14T10:00:00Z",
        order=e3_order,
        extracted=TicketExtraction(order_id="ORD-E3B", return_reason="changed_mind", customer_preference="refund"),
    )
    assert dec3.action == "offer_credit_or_exchange"
    assert dec3.amount_cents == 16720

    # Nov 15 delivery on day 40 gets full refund under 45-day holiday window!
    hol_order = OrderRecord(
        order_id="ORD-HOL",
        customer_id="ch",
        customer_email="ch@example.com",
        delivery_date=parse_date("2026-11-15"),
        lines=[OrderLine(line_id="L1", name="Lantern", paid_cents=8000)],
    )
    dec_hol = evaluate_policy(
        policy=v2,
        virtual_now="2026-12-25T10:00:00Z",
        order=hol_order,
        extracted=TicketExtraction(order_id="ORD-HOL", return_reason="changed_mind"),
    )
    assert dec_hol.action == "refund"
    assert dec_hol.amount_cents == 7200

    # Nov 14 delivery on day 40 stays on 30-day window -> late return!
    pre_hol = OrderRecord(
        order_id="ORD-PRE",
        customer_id="cp",
        customer_email="cp@example.com",
        delivery_date=parse_date("2026-11-14"),
        lines=[OrderLine(line_id="L1", name="Lantern", paid_cents=8000)],
    )
    dec_pre = evaluate_policy(
        policy=v2,
        virtual_now="2026-12-24T10:00:00Z",
        order=pre_hol,
        extracted=TicketExtraction(order_id="ORD-PRE", return_reason="changed_mind", customer_preference="refund"),
    )
    assert dec_pre.action == "offer_credit_or_exchange"
    assert dec_pre.amount_cents == 7920  # (8000 - 800) * 1.10 = 7920
