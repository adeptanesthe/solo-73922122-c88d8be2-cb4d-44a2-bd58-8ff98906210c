from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.domain import Leg
from app.settlement import (
    CUSTODIAN,
    BANK,
    IN_FLIGHT,
    NOT_SENT,
    POSTED,
    FAILED,
    BatchPlan,
    BatchSettlement,
    DuplicateContentError,
    ExemptPartyReceiptError,
    Receipt,
    Settlement,
    SettlementStateError,
)


def leg(leg_id, kind, option_type, strike, contracts, batch):
    return Leg(
        leg_id=leg_id,
        kind=kind,
        option_type=option_type,
        strike_cents=strike,
        contracts=contracts,
        batch=batch,
    )


def receipt(
    receipt_id,
    party,
    kind="outcome",
    outcome="success",
):
    return Receipt(
        receipt_id=receipt_id,
        party=party,
        kind=kind,
        outcome=outcome if kind == "outcome" else None,
        received_at=datetime.now(timezone.utc),
    )


@pytest.fixture()
def two_party_batch():
    # 多头看涨 1 手：应付 500,000 分、应收 100 股 → 银行与托管都必须回报。
    plan = BatchPlan.from_legs(
        1,
        (leg("L1", "long", "call", 5000, 1, 1),),
        {"L1": 1},
    )
    assert plan.required_parties == (BANK, CUSTODIAN)
    return BatchSettlement(plan=plan)


@pytest.fixture()
def settlement():
    # 批 1：多头看涨 1 手（付现 500,000 / 收股 100）
    # 批 2：空头看涨指派 1 手（收现 500,000 / 付股 100）
    legs = (
        leg("L1", "long", "call", 5000, 1, 1),
        leg("S1", "short_assignment", "call", 5000, 1, 2),
    )
    selection = {"L1": 1}
    batches = {
        1: BatchSettlement(plan=BatchPlan.from_legs(1, legs, selection)),
        2: BatchSettlement(plan=BatchPlan.from_legs(2, legs, selection)),
    }
    return Settlement(
        locked_at=datetime.now(timezone.utc),
        suggested_top_up_cents=500_000,
        actual_top_up_cents=500_000,
        funded_cash_cents=500_000,
        opening_cash_cents=0,
        opening_shares=100,
        batches=batches,
    )


def test_batch_plan_marks_zero_net_party_exempt():
    # 现金净额为零（同价对冲），只有托管需要回报。
    legs = (
        leg("S1", "short_assignment", "call", 5000, 1, 1),
        leg("L1", "long", "call", 5000, 1, 1),
    )
    plan = BatchPlan.from_legs(1, legs, {"L1": 1})
    assert plan.cash_delta_cents == 0
    assert plan.shares_delta == 0
    assert plan.required_parties == ()


def test_exempt_party_receipt_is_rejected():
    legs = (
        leg("S1", "short_assignment", "call", 5000, 1, 1),
        leg("L1", "long", "call", 5000, 1, 1),
    )
    batch = BatchSettlement(plan=BatchPlan.from_legs(1, legs, {"L1": 1}))
    batch.state = IN_FLIGHT
    with pytest.raises(ExemptPartyReceiptError):
        batch.accept_receipt(receipt("R1", BANK))


def test_all_success_posts_once(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    assert two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success")) is True
    assert two_party_batch.state == IN_FLIGHT
    two_party_batch.accept_receipt(receipt("R2", CUSTODIAN, outcome="success"))
    assert two_party_batch.state == POSTED


def test_identical_redelivery_is_idempotent_changed_content_rejected(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success"))

    duplicate = receipt("R1", BANK, outcome="success")
    assert two_party_batch.accept_receipt(duplicate) is False
    assert len(two_party_batch.receipts) == 1

    changed = receipt("R1", BANK, outcome="failure")
    with pytest.raises(DuplicateContentError):
        two_party_batch.accept_receipt(changed)
    assert len(two_party_batch.receipts) == 1


def test_reversal_requires_other_party_failure_and_early_reversal_is_kept(
    two_party_batch,
):
    two_party_batch.state = IN_FLIGHT

    # 托管尚未失败，银行冲正不受理。
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("V1", BANK, kind="reversal"))

    # 托管先报失败，随后银行的成功回执与冲正可以任意顺序到齐。
    two_party_batch.accept_receipt(receipt("C-FAIL", CUSTODIAN, outcome="failure"))
    assert two_party_batch.state == IN_FLIGHT

    # 冲正先于本行成功回执到达，也要留存。
    assert two_party_batch.accept_receipt(receipt("V1", BANK, kind="reversal")) is True
    assert two_party_batch.state == IN_FLIGHT

    two_party_batch.accept_receipt(receipt("B-OK", BANK, outcome="success"))
    assert two_party_batch.state == FAILED


def test_single_required_party_success_posts_immediately():
    # 股票净额为零（一股进一股出）但行权价不同 → 现金净额非零，只有银行需回报。
    legs = (
        leg("S1", "short_assignment", "put", 5000, 1, 1),
        leg("L1", "long", "put", 4900, 1, 1),
    )
    plan = BatchPlan.from_legs(1, legs, {"L1": 1})
    assert plan.shares_delta == 0
    assert plan.cash_delta_cents == -10_000
    assert plan.required_parties == (BANK,)
    batch = BatchSettlement(plan=plan)
    batch.state = IN_FLIGHT
    batch.accept_receipt(receipt("B-OK", BANK, outcome="success"))
    assert batch.state == POSTED


def test_failure_alone_releases_when_other_party_is_exempt():
    # 同上：只有银行一方需要回报，其失败即终结，无需冲正。
    legs = (
        leg("S1", "short_assignment", "put", 5000, 1, 1),
        leg("L1", "long", "put", 4900, 1, 1),
    )
    plan = BatchPlan.from_legs(1, legs, {"L1": 1})
    assert plan.shares_delta == 0
    assert plan.cash_delta_cents == -10_000
    assert plan.required_parties == (BANK,)
    batch = BatchSettlement(plan=plan)
    batch.state = IN_FLIGHT
    batch.accept_receipt(receipt("B-FAIL", BANK, outcome="failure"))
    assert batch.state == FAILED


def test_success_then_failure_then_reversal_flow(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("B-OK", BANK, outcome="success"))
    two_party_batch.accept_receipt(receipt("C-FAIL", CUSTODIAN, outcome="failure"))
    # 银行已成功，必须等冲正回执到齐才释放占用。
    assert two_party_batch.state == IN_FLIGHT
    two_party_batch.accept_receipt(receipt("V1", BANK, kind="reversal"))
    assert two_party_batch.state == FAILED


def test_reversal_before_failure_is_rejected_even_if_own_success_exists(
    two_party_batch,
):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("B-OK", BANK, outcome="success"))
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("V1", BANK, kind="reversal"))


def test_outcome_after_terminal_state_is_rejected(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success"))
    two_party_batch.accept_receipt(receipt("R2", CUSTODIAN, outcome="success"))
    assert two_party_batch.state == POSTED
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("R3", BANK, outcome="failure"))
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("V2", BANK, kind="reversal"))


def test_duplicate_outcome_from_same_party_is_rejected(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success"))
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("R9", BANK, outcome="failure"))


def test_receipt_before_send_is_rejected(two_party_batch):
    assert two_party_batch.state == NOT_SENT
    with pytest.raises(SettlementStateError):
        two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success"))


def test_availability_excludes_inflight_receivables_and_counts_posted(settlement):
    # 期初现金 0 + 补款 500,000；期初股 100。
    assert settlement.available_cash_cents() == 500_000
    assert settlement.available_shares() == 100

    # 送批 1：占用应付现金 500,000；应收的 100 股在途不可用。
    b1 = settlement.batch(1)
    b1.state = IN_FLIGHT
    assert settlement.available_cash_cents() == 0
    assert settlement.reserved_cash_cents() == 500_000
    assert settlement.available_shares() == 100

    # 批 1 过账：现金 -500,000、股票 +100 真正入账。
    b1.state = POSTED
    assert settlement.available_cash_cents() == 0
    assert settlement.available_shares() == 200

    # 批 2 在途：占用应交股票 100；应收现金在途不可用。
    b2 = settlement.batch(2)
    b2.state = IN_FLIGHT
    assert settlement.available_shares() == 100
    assert settlement.reserved_shares() == 100
    assert settlement.available_cash_cents() == 0

    b2.state = POSTED
    assert settlement.available_cash_cents() == 500_000
    assert settlement.available_shares() == 100
    settlement.refresh_status()
    assert settlement.status == "completed"


def test_snapshot_roundtrip(two_party_batch):
    two_party_batch.state = IN_FLIGHT
    two_party_batch.accept_receipt(receipt("R1", BANK, outcome="success"))
    restored = BatchSettlement.from_dict(two_party_batch.to_dict())
    assert restored.state == IN_FLIGHT
    assert restored.plan == two_party_batch.plan
    assert len(restored.receipts) == 1
    assert restored.receipts[0].receipt_id == "R1"
