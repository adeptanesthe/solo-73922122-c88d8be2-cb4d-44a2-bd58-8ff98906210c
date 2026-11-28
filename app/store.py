"""In-memory scenario and counter-report store with JSON snapshot persistence.

The trial calculator is offline and single-process.  All state lives behind one
lock; whenever it changes, the whole scenario is atomically rewritten to
``<data_dir>/<scenario_id>.json`` so receipts for already-sent batches keep
working across a process restart.  Missing or explicitly ephemeral data
directories keep the store purely in memory (used by the test suite).
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .domain import Leg, SettlementResult, calculate
from .settlement import (
    BATCHES_REQUIRED,
    IN_FLIGHT,
    NOT_SENT,
    BatchPlan,
    BatchSettlement,
    Receipt,
    Settlement,
    SettlementLockedError,
    SettlementStateError,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ReportEvent:
    seq: int
    reported_at: datetime
    leg_id: str
    submitted_accepted_lots: int | None
    submitted_rejected_lots: int | None
    accepted_lots: int
    rejected_lots: int
    feasible: bool
    minimum_top_up_cents: int | None


@dataclass
class Scenario:
    scenario_id: str
    created_at: datetime
    opening_cash_cents: int
    opening_shares: int
    legs: tuple[Leg, ...]
    reports: list[ReportEvent] = field(default_factory=list)
    next_seq: int = 1
    settlement: Settlement | None = None

    def evaluate(self) -> SettlementResult:
        return calculate(self.opening_cash_cents, self.opening_shares, self.legs)


class ScenarioNotFoundError(KeyError):
    pass


class Store:
    """Thread-safe scenario store, optionally backed by JSON snapshots."""

    def __init__(self, data_dir: str | os.PathLike[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._scenarios: dict[str, Scenario] = {}
        if data_dir is None:
            data_dir = os.environ.get("SETTLEMENT_DATA_DIR")
        self._data_dir = Path(data_dir) if data_dir else None
        if self._data_dir is not None:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            self._load_snapshots()

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _snapshot_path(self, scenario_id: str) -> Path:
        assert self._data_dir is not None
        return self._data_dir / f"{scenario_id}.json"

    def _load_snapshots(self) -> None:
        assert self._data_dir is not None
        for path in sorted(self._data_dir.glob("*.json")):
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._scenarios[data["scenario_id"]] = self._scenario_from_dict(data)

    def _persist(self, scenario: Scenario) -> None:
        if self._data_dir is None:
            return
        path = self._snapshot_path(scenario.scenario_id)
        tmp_path = path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(self._scenario_to_dict(scenario), handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)

    def _scenario_to_dict(self, scenario: Scenario) -> dict:
        return {
            "version": 2,
            "scenario_id": scenario.scenario_id,
            "created_at": scenario.created_at.isoformat(),
            "opening_cash_cents": scenario.opening_cash_cents,
            "opening_shares": scenario.opening_shares,
            "legs": [
                {
                    "leg_id": leg.leg_id,
                    "kind": leg.kind,
                    "option_type": leg.option_type,
                    "strike_cents": leg.strike_cents,
                    "contracts": leg.contracts,
                    "batch": leg.batch,
                    "accepted_lots": leg.accepted_lots,
                    "rejected_lots": leg.rejected_lots,
                }
                for leg in scenario.legs
            ],
            "reports": [
                {
                    "seq": event.seq,
                    "reported_at": event.reported_at.isoformat(),
                    "leg_id": event.leg_id,
                    "submitted_accepted_lots": event.submitted_accepted_lots,
                    "submitted_rejected_lots": event.submitted_rejected_lots,
                    "accepted_lots": event.accepted_lots,
                    "rejected_lots": event.rejected_lots,
                    "feasible": event.feasible,
                    "minimum_top_up_cents": event.minimum_top_up_cents,
                }
                for event in scenario.reports
            ],
            "next_seq": scenario.next_seq,
            "settlement": (
                scenario.settlement.to_dict() if scenario.settlement else None
            ),
        }

    def _scenario_from_dict(self, data: dict) -> Scenario:
        legs = tuple(
            Leg(
                leg_id=item["leg_id"],
                kind=item["kind"],
                option_type=item["option_type"],
                strike_cents=item["strike_cents"],
                contracts=item["contracts"],
                batch=item["batch"],
                accepted_lots=item.get("accepted_lots", 0),
                rejected_lots=item.get("rejected_lots", 0),
            )
            for item in data["legs"]
        )
        reports = [
            ReportEvent(
                seq=item["seq"],
                reported_at=datetime.fromisoformat(item["reported_at"]),
                leg_id=item["leg_id"],
                submitted_accepted_lots=item["submitted_accepted_lots"],
                submitted_rejected_lots=item["submitted_rejected_lots"],
                accepted_lots=item["accepted_lots"],
                rejected_lots=item["rejected_lots"],
                feasible=item["feasible"],
                minimum_top_up_cents=item["minimum_top_up_cents"],
            )
            for item in data.get("reports", [])
        ]
        settlement_data = data.get("settlement")
        return Scenario(
            scenario_id=data["scenario_id"],
            created_at=datetime.fromisoformat(data["created_at"]),
            opening_cash_cents=data["opening_cash_cents"],
            opening_shares=data["opening_shares"],
            legs=legs,
            reports=reports,
            next_seq=data.get("next_seq", 1),
            settlement=(
                Settlement.from_dict(settlement_data)
                if settlement_data is not None
                else None
            ),
        )

    # ------------------------------------------------------------------
    # trial scenarios
    # ------------------------------------------------------------------

    def create(
        self,
        opening_cash_cents: int,
        opening_shares: int,
        legs: Iterable[Leg],
    ) -> Scenario:
        with self._lock:
            scenario = Scenario(
                scenario_id=uuid.uuid4().hex,
                created_at=utcnow(),
                opening_cash_cents=opening_cash_cents,
                opening_shares=opening_shares,
                legs=tuple(legs),
            )
            # Fail fast on invalid combinations (share shortfall is a valid
            # business outcome, but rule violations are not).
            scenario.evaluate()
            self._scenarios[scenario.scenario_id] = scenario
            self._persist(scenario)
            return scenario

    def get(self, scenario_id: str) -> Scenario:
        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            return scenario

    def list(self) -> list[Scenario]:
        with self._lock:
            return sorted(
                self._scenarios.values(),
                key=lambda scenario: scenario.created_at,
                reverse=True,
            )

    def apply_reports(
        self,
        scenario_id: str,
        updates: Iterable[tuple[str, int | None, int | None]],
    ) -> tuple[Scenario, list[ReportEvent]]:
        """Validate and commit cumulative reports, then re-evaluate.

        If any update is invalid, no leg counter and no report event changes.
        Counter reports freeze once the plan has been locked.
        """

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            if scenario.settlement is not None:
                raise SettlementLockedError(
                    "试算方案已锁定交收，柜台累计回报不再接受变更"
                )

            updates = list(updates)

            # Imported lazily to keep the store free of domain-validation
            # details in its public signature.
            from .domain import apply_cumulative_reports

            new_legs = apply_cumulative_reports(scenario.legs, updates)
            candidate = replace(scenario, legs=new_legs)
            result = candidate.evaluate()

            events: list[ReportEvent] = []
            seq = scenario.next_seq
            for leg_id, accepted, rejected in updates:
                leg = next(leg for leg in new_legs if leg.leg_id == leg_id)
                events.append(
                    ReportEvent(
                        seq=seq,
                        reported_at=utcnow(),
                        leg_id=leg_id,
                        submitted_accepted_lots=accepted,
                        submitted_rejected_lots=rejected,
                        accepted_lots=leg.accepted_lots,
                        rejected_lots=leg.rejected_lots,
                        feasible=result.feasible,
                        minimum_top_up_cents=result.minimum_top_up_cents,
                    )
                )
                seq += 1

            candidate.reports = scenario.reports + events
            candidate.next_seq = seq
            self._scenarios[scenario_id] = candidate
            self._persist(candidate)
            return candidate, events

    # ------------------------------------------------------------------
    # offline delivery confirmation
    # ------------------------------------------------------------------

    def lock_settlement(
        self, scenario_id: str, actual_top_up_cents: int
    ) -> Scenario:
        """Lock the currently feasible plan into two delivery batches.

        The clerk's actual top-up may be any non-negative amount, including one
        below the trial's suggested minimum.  It is added to the funded cash
        immediately; availability is only checked when a batch is sent.
        """

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            if actual_top_up_cents < 0:
                raise SettlementStateError("actual_top_up_cents must be >= 0")
            if scenario.settlement is not None:
                raise SettlementStateError("settlement plan is already locked")

            result = scenario.evaluate()
            if not result.feasible:
                raise SettlementStateError(
                    "当前试算无解（share_shortfall），无法锁定交收方案"
                )

            selection = {
                plan.leg_id: plan.settled_lots for plan in result.leg_plans
            }
            batches = {
                batch: BatchSettlement(
                    plan=BatchPlan.from_legs(
                        batch, scenario.legs, selection
                    )
                )
                for batch in BATCHES_REQUIRED
            }
            settlement = Settlement(
                locked_at=utcnow(),
                suggested_top_up_cents=result.minimum_top_up_cents or 0,
                actual_top_up_cents=actual_top_up_cents,
                funded_cash_cents=scenario.opening_cash_cents + actual_top_up_cents,
                opening_cash_cents=scenario.opening_cash_cents,
                opening_shares=scenario.opening_shares,
                batches=batches,
            )
            candidate = replace(scenario, settlement=settlement)
            self._scenarios[scenario_id] = candidate
            self._persist(candidate)
            return candidate

    def send_batch(self, scenario_id: str, batch: int) -> Scenario:
        """Send one batch, reserving its payable cash and deliverable shares."""

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            settlement = self._require_settlement(scenario)
            if batch not in BATCHES_REQUIRED:
                raise SettlementStateError("batch must be 1 or 2")

            # Batches go in order; an earlier batch only needs to have been
            # sent once, it may still be in flight when the next one goes.
            if batch > BATCHES_REQUIRED[0]:
                previous = settlement.batch(batch - 1)
                if previous.state == NOT_SENT:
                    raise SettlementStateError(
                        f"批次 {batch - 1} 尚未送交，不能先送批次 {batch}"
                    )

            target = settlement.batch(batch)
            if target.state != NOT_SENT:
                raise SettlementStateError(
                    f"batch {batch} 已送交，当前状态为 {target.state}"
                )

            available_cash = settlement.available_cash_cents()
            available_shares = settlement.available_shares()
            if (
                target.plan.payable_cash_cents > available_cash
                or target.plan.deliverable_shares > available_shares
            ):
                raise SettlementStateError(
                    "可用钱券不足，批次退回："
                    f"应付现金 {target.plan.payable_cash_cents}（可用 {available_cash}），"
                    f"应交股票 {target.plan.deliverable_shares}（可用 {available_shares}）；"
                    "在途应收不可动用"
                )

            target.state = IN_FLIGHT
            target.sent_at = utcnow()
            # A batch with neither cash nor share net amount has nothing to
            # confirm and posts immediately.
            target._reconcile()  # noqa: SLF001 - same aggregate boundary
            settlement.refresh_status()
            self._persist(scenario)
            return scenario

    def receive_receipt(
        self,
        scenario_id: str,
        batch: int,
        receipt_id: str,
        party: str,
        kind: str,
        outcome: str | None,
        note: str | None,
    ) -> tuple[Scenario, bool]:
        """Store one bank/custodian receipt and reconcile the batch state.

        Returns the scenario plus ``stored`` (``False`` for an idempotent
        redelivery of an identical receipt).
        """

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)
            settlement = self._require_settlement(scenario)
            target = settlement.batch(batch)
            receipt = Receipt(
                receipt_id=receipt_id,
                party=party,
                kind=kind,
                outcome=outcome,
                note=note,
                received_at=utcnow(),
            )
            stored = target.accept_receipt(receipt)
            settlement.refresh_status()
            self._persist(scenario)
            return scenario, stored

    def _require_settlement(self, scenario: Scenario) -> Settlement:
        if scenario.settlement is None:
            raise SettlementStateError("试算方案尚未锁定，请先调用锁定接口")
        return scenario.settlement

    def clear(self) -> None:
        with self._lock:
            if self._data_dir is not None:
                for path in self._data_dir.glob("*.json"):
                    path.unlink()
            self._scenarios.clear()

    def delete(self, scenario_id: str) -> None:
        with self._lock:
            if scenario_id not in self._scenarios:
                raise ScenarioNotFoundError(scenario_id)
            del self._scenarios[scenario_id]
            if self._data_dir is not None:
                path = self._snapshot_path(scenario_id)
                if path.exists():
                    path.unlink()
