"""In-memory scenario and counter-report store."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Iterable

from .domain import Leg, SettlementResult, calculate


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

    def evaluate(self) -> SettlementResult:
        return calculate(self.opening_cash_cents, self.opening_shares, self.legs)


class ScenarioNotFoundError(KeyError):
    pass


class Store:
    """Thread-safe in-memory store.

    The trial calculator is offline and single-process, so no external
    database is required.  Reports are append-only: once accepted, a report
    event is never rewritten, and the current leg counters are a projection of
    the latest accepted reports.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scenarios: dict[str, Scenario] = {}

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
        """

        with self._lock:
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                raise ScenarioNotFoundError(scenario_id)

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
            return candidate, events

    def clear(self) -> None:
        with self._lock:
            self._scenarios.clear()

    def delete(self, scenario_id: str) -> None:
        with self._lock:
            if scenario_id not in self._scenarios:
                raise ScenarioNotFoundError(scenario_id)
            del self._scenarios[scenario_id]
