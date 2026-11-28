from __future__ import annotations

import pytest

from app.domain import (
    CumulativeReportError,
    DomainError,
    Leg,
    ReportOnShortError,
    UnknownLegError,
    apply_cumulative_reports,
    calculate,
)


def leg(
    leg_id: str,
    kind: str,
    option_type: str,
    strike_cents: int,
    contracts: int,
    batch: int,
    accepted: int = 0,
    rejected: int = 0,
) -> Leg:
    return Leg(
        leg_id=leg_id,
        kind=kind,
        option_type=option_type,
        strike_cents=strike_cents,
        contracts=contracts,
        batch=batch,
        accepted_lots=accepted,
        rejected_lots=rejected,
    )


def plan_by_id(result):
    return {plan.leg_id: plan for plan in result.leg_plans}


def test_short_call_covered_by_long_call_without_top_up():
    legs = [
        leg("S1", "short_assignment", "call", 4800, 2, 1),
        leg("L1", "long", "call", 4500, 4, 1),
    ]
    result = calculate(300_000, 0, legs)

    assert result.feasible
    assert result.minimum_top_up_cents == 0
    plan = plan_by_id(result)
    assert plan["S1"].settled_lots == 2
    assert plan["L1"].settled_lots == 2
    assert plan["L1"].additional_exercise_lots == 2
    # Batch 1: +960000 from assigned short, -900000 for the two long calls.
    assert result.batches[0].ending_cash_cents == 300_000 + 60_000
    assert result.batches[0].ending_shares == 0
    assert result.final_cash_cents == 360_000


def test_minimum_top_up_is_the_batch_end_cash_gap():
    # Only end-of-batch balances must be non-negative.  The assigned short call
    # brings in 500000 and the matching long call costs 520000, so one batch's
    # net gap is 20000 cents, not the full exercise notional.
    legs = [
        leg("S1", "short_assignment", "call", 5000, 1, 1),  # +500000, -100
        leg("L1", "long", "call", 5200, 1, 1),  # -520000, +100
    ]
    result = calculate(0, 0, legs)

    assert result.feasible
    assert result.minimum_top_up_cents == 20_000
    assert result.funded_cash_cents == 20_000
    assert plan_by_id(result)["L1"].additional_exercise_lots == 1
    assert [b.ending_cash_cents for b in result.batches] == [0, 0]
    assert [b.ending_shares for b in result.batches] == [0, 0]


def test_minimum_top_up_prefers_the_cheaper_long_call():
    # Either long call covers the assigned short; the cheaper strike leaves a
    # smaller end-of-batch cash gap (500000 - 510000 = -10000).
    legs = [
        leg("S1", "short_assignment", "call", 5000, 1, 1),
        leg("L_expensive", "long", "call", 9000, 1, 1),
        leg("L_cheap", "long", "call", 5100, 1, 1),
    ]
    result = calculate(0, 0, legs)

    assert result.feasible
    assert result.minimum_top_up_cents == 10_000
    assert plan_by_id(result)["L_cheap"].settled_lots == 1
    assert plan_by_id(result)["L_expensive"].settled_lots == 0


def test_infeasible_when_shares_cannot_be_covered_even_with_unlimited_cash():
    legs = [leg("S1", "short_assignment", "call", 4800, 1, 1)]
    result = calculate(10_000_000, 0, legs)

    assert not result.feasible
    assert result.reason == "share_shortfall"
    assert result.minimum_top_up_cents is None
    assert result.leg_plans == ()
    assert result.batches == ()


def test_batch_order_matters_shares_must_exist_at_each_batch_end():
    # Batch 2 long call could supply shares, but batch 1 already goes negative.
    legs = [
        leg("S1", "short_assignment", "call", 5000, 2, 1),
        leg("L1", "long", "call", 5000, 2, 2),
    ]
    result = calculate(0, 0, legs)

    assert not result.feasible
    assert result.reason == "share_shortfall"


def test_exercise_in_batch_one_can_cover_batch_two_assignment():
    legs = [
        leg("S1", "short_assignment", "call", 5000, 2, 2),
        leg("L1", "long", "call", 5000, 2, 1),
    ]
    # Batch 1 long call delivers 200 shares and costs 1,000,000 cents; batch 2
    # assignment consumes exactly those shares.
    result = calculate(1_000_000, 0, legs)

    assert result.feasible
    assert result.minimum_top_up_cents == 0
    assert [b.ending_shares for b in result.batches] == [200, 0]
    assert [b.ending_cash_cents for b in result.batches] == [0, 1_000_000]


def test_accepted_lots_settle_and_rejected_lots_cannot_be_selected():
    legs = [
        leg("S1", "short_assignment", "call", 5000, 3, 1),
        leg("L1", "long", "call", 4000, 5, 1, accepted=2, rejected=1),
    ]
    result = calculate(0, 0, legs)

    assert result.feasible
    # Settles 3 shares lots: 2 mandatory accepted + 1 additional.
    plan = plan_by_id(result)
    assert plan["L1"].settled_lots == 3
    assert plan["L1"].additional_exercise_lots == 1
    assert result.batches[0].ending_shares == 0


def test_rejected_lots_alone_can_force_infeasibility():
    legs = [
        leg("S1", "short_assignment", "call", 5000, 2, 1),
        leg("L1", "long", "call", 5000, 2, 1, rejected=2),
    ]
    result = calculate(100_000_000, 0, legs)

    assert not result.feasible
    assert result.minimum_top_up_cents is None


def test_tie_break_prefers_fewest_additional_lots():
    # Both long calls can each cover the assigned short; choose exactly one.
    legs = [
        leg("S1", "short_assignment", "call", 5000, 1, 1),
        leg("L1", "long", "call", 4000, 1, 1),
        leg("L2", "long", "call", 4500, 1, 1),
    ]
    result = calculate(0, 0, legs)

    assert result.feasible
    assert result.total_additional_exercise_lots == 1
    assert result.leg_plans[1].settled_lots == 1
    assert result.leg_plans[2].settled_lots == 0


def test_integer_cents_are_not_floats():
    legs = [
        leg("S1", "short_assignment", "call", 1234, 1, 1),
        leg("L1", "long", "call", 1233, 1, 1),
    ]
    result = calculate(0, 0, legs)
    assert result.batches[0].ending_cash_cents == 100
    assert isinstance(result.batches[0].ending_cash_cents, int)


def test_validation_limits():
    with pytest.raises(DomainError):
        calculate(0, 0, [leg(f"L{i}", "long", "call", 100, 2, 1) for i in range(11)])
    with pytest.raises(DomainError):
        calculate(0, 0, [leg("L1", "long", "call", 100, 0, 1)])
    with pytest.raises(DomainError):
        calculate(0, 0, [leg("L1", "long", "call", 100, 1, 3)])
    with pytest.raises(DomainError):
        calculate(0, 0, [leg("L1", "long", "call", 100, 1, 1)] * 2)


def test_at_most_twelve_legs_and_twenty_long_contracts_are_solvable_quickly():
    legs = []
    total_long = 0
    for index in range(12):
        if index % 2 == 0 and total_long < 20:
            contracts = 2
            total_long += contracts
            legs.append(leg(f"L{index}", "long", "call", 5000, contracts, 1))
        else:
            legs.append(leg(f"S{index}", "short_assignment", "call", 5000, 1, 1))
    assert sum(item.contracts for item in legs if item.is_long) <= 20
    result = calculate(0, 0, legs)
    assert result.feasible or result.reason == "share_shortfall"


def test_reports_must_not_decrease_or_exceed_contracts():
    legs = [leg("L1", "long", "call", 5000, 3, 1, accepted=1, rejected=1)]
    updated = apply_cumulative_reports(legs, [("L1", 2, 1)])
    assert updated[0].accepted_lots == 2
    assert updated[0].exercisable_lots == 0

    with pytest.raises(CumulativeReportError):
        apply_cumulative_reports(legs, [("L1", 0, 1)])
    with pytest.raises(CumulativeReportError):
        apply_cumulative_reports(legs, [("L1", 1, 0)])
    with pytest.raises(CumulativeReportError):
        apply_cumulative_reports(legs, [("L1", 2, 2)])


def test_reports_on_short_and_unknown_legs_are_rejected():
    legs = [leg("S1", "short_assignment", "call", 5000, 1, 1)]
    with pytest.raises(ReportOnShortError):
        apply_cumulative_reports(legs, [("S1", 1, 0)])
    with pytest.raises(UnknownLegError):
        apply_cumulative_reports(legs, [("nope", 1, 0)])


def test_report_batch_is_atomic():
    legs = [leg("L1", "long", "call", 5000, 2, 1), leg("L2", "long", "call", 5000, 2, 1)]
    with pytest.raises(CumulativeReportError):
        apply_cumulative_reports(legs, [("L1", 1, 0), ("L2", 3, 0)])
