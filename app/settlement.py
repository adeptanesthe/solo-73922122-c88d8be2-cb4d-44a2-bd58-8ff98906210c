"""Offline delivery-confirmation domain for a locked trial settlement.

The trial calculator (``domain.py``) only *suggests* a feasible plan.  Once the
clearing clerk is happy, the plan is *locked* into two delivery batches and
confirmed offline against the bank (cash side) and the custodian (share side).

The rules implemented here are deliberately side-effect free: every transition
returns new immutable-ish dataclasses so the store can persist a full snapshot
and tests can exercise the state machine without FastAPI.

Key rules
---------
* Each batch has a net cash delta (bank side) and a net share delta
  (custodian side).  A side whose net amount is zero needs no receipt at all
  (``required_parties`` drops it).
* Sending a batch reserves its payable cash / deliverable shares out of the
  *available* balances.  In-flight receivables are not spendable, so they are
  excluded from availability.  Insufficient availability rejects the send.
* All required parties must report success before a batch posts once.
* A reversal is only accepted after the *other* required party has reported
  failure (or was exempt).  A reversal that arrives before the original success
  receipt is still retained and later reconciled.
* A receipt with the same client id and identical content is an idempotent
  redelivery and changes nothing; the same id with different content is rejected.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .domain import Leg, SHARES_PER_CONTRACT

Party = Literal["bank", "custodian"]
ReceiptKind = Literal["outcome", "reversal"]
OutcomeResult = Literal["success", "failure"]
BatchState = Literal["not_sent", "in_flight", "posted", "failed"]
SettlementStatus = Literal["open", "locked", "completed"]

BANK: Party = "bank"
CUSTODIAN: Party = "custodian"
PARTIES: tuple[Party, Party] = (BANK, CUSTODIAN)
BATCHES_REQUIRED: tuple[int, int] = (1, 2)

NOT_SENT: BatchState = "not_sent"
IN_FLIGHT: BatchState = "in_flight"
POSTED: BatchState = "posted"
FAILED: BatchState = "failed"


class SettlementError(ValueError):
    """Base class for settlement-state rule violations."""


class SettlementLockedError(SettlementError):
    """Counter reports are frozen once a plan has been locked."""


class SettlementStateError(SettlementError):
    """An action is invalid for the current settlement/batch state."""


class ExemptPartyReceiptError(SettlementError):
    """A receipt arrived from a party whose net amount is zero."""


class DuplicateContentError(SettlementError):
    """A receipt id was reused with different content."""


def _cash_delta(leg: Leg, settled_lots: int) -> int:
    """Signed cash flow for one leg at the given settled lot count."""

    if settled_lots == 0:
        return 0
    notional = leg.strike_cents * SHARES_PER_CONTRACT * settled_lots
    if leg.is_short:
        return notional if leg.option_type == "call" else -notional
    return -notional if leg.option_type == "call" else notional


def _shares_delta(leg: Leg, settled_lots: int) -> int:
    """Signed share flow for one leg at the given settled lot count."""

    if settled_lots == 0:
        return 0
    shares = SHARES_PER_CONTRACT * settled_lots
    if leg.is_short:
        return -shares if leg.option_type == "call" else shares
    return shares if leg.option_type == "call" else -shares


@dataclass(frozen=True)
class BatchPlan:
    """The locked, immutable net amounts and per-leg lots of one batch."""

    batch: int
    cash_delta_cents: int
    shares_delta: int
    leg_plans: tuple[tuple[str, int], ...]

    @property
    def payable_cash_cents(self) -> int:
        """Cash that must be handed over when this batch is sent (>= 0)."""

        return max(0, -self.cash_delta_cents)

    @property
    def deliverable_shares(self) -> int:
        """Shares that must be handed over when this batch is sent (>= 0)."""

        return max(0, -self.shares_delta)

    @property
    def required_parties(self) -> tuple[Party, ...]:
        """Parties that must return a receipt; a zero-net side is exempt."""

        parties: list[Party] = []
        if self.cash_delta_cents != 0:
            parties.append(BANK)
        if self.shares_delta != 0:
            parties.append(CUSTODIAN)
        return tuple(parties)

    def to_dict(self) -> dict:
        return {
            "batch": self.batch,
            "cash_delta_cents": self.cash_delta_cents,
            "shares_delta": self.shares_delta,
            "leg_plans": [list(item) for item in self.leg_plans],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BatchPlan":
        return cls(
            batch=data["batch"],
            cash_delta_cents=data["cash_delta_cents"],
            shares_delta=data["shares_delta"],
            leg_plans=tuple((item[0], item[1]) for item in data["leg_plans"]),
        )

    @classmethod
    def from_legs(cls, batch: int, legs: tuple[Leg, ...], selection: dict[str, int]) -> "BatchPlan":
        batch_legs = [leg for leg in legs if leg.batch == batch]
        cash = 0
        shares = 0
        plans: list[tuple[str, int]] = []
        for leg in batch_legs:
            lots = selection.get(leg.leg_id, leg.contracts) if leg.is_long else leg.contracts
            cash += _cash_delta(leg, lots)
            shares += _shares_delta(leg, lots)
            plans.append((leg.leg_id, lots))
        return cls(batch=batch, cash_delta_cents=cash, shares_delta=shares, leg_plans=tuple(plans))


@dataclass(frozen=True)
class Receipt:
    """One bank/custodian receipt (outcome) or reversal, keyed by client id."""

    receipt_id: str
    party: Party
    kind: ReceiptKind
    received_at: datetime
    outcome: OutcomeResult | None = None
    note: str | None = None

    def content(self) -> dict:
        """The semantic content used for idempotent redelivery checks."""

        return {
            "party": self.party,
            "kind": self.kind,
            "outcome": self.outcome,
            "note": self.note,
        }

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "party": self.party,
            "kind": self.kind,
            "outcome": self.outcome,
            "note": self.note,
            "received_at": self.received_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Receipt":
        return cls(
            receipt_id=data["receipt_id"],
            party=data["party"],
            kind=data["kind"],
            outcome=data.get("outcome"),
            note=data.get("note"),
            received_at=datetime.fromisoformat(data["received_at"]),
        )


def _content_key(content: dict) -> str:
    return json.dumps(content, sort_keys=True, ensure_ascii=False)


@dataclass
class BatchSettlement:
    """Mutable per-batch delivery state machine, persisted as one snapshot."""

    plan: BatchPlan
    state: BatchState = NOT_SENT
    sent_at: datetime | None = None
    receipts: list[Receipt] = field(default_factory=list)

    # ---- lookups -------------------------------------------------------

    def _find_receipt(self, receipt_id: str) -> Receipt | None:
        for receipt in self.receipts:
            if receipt.receipt_id == receipt_id:
                return receipt
        return None

    def outcome_of(self, party: Party) -> Receipt | None:
        return next(
            (
                receipt
                for receipt in self.receipts
                if receipt.party == party and receipt.kind == "outcome"
            ),
            None,
        )

    def reversal_of(self, party: Party) -> Receipt | None:
        return next(
            (
                receipt
                for receipt in self.receipts
                if receipt.party == party and receipt.kind == "reversal"
            ),
            None,
        )

    # ---- receipt acceptance --------------------------------------------

    def accept_receipt(self, receipt: Receipt) -> bool:
        """Validate and append a receipt.

        Returns ``True`` when a new receipt was stored, ``False`` when the call
        was an idempotent redelivery (same id and same content) that changed
        nothing.  Raises a :class:`SettlementError` subclass on any rule breach.
        """

        if receipt.party not in self.plan.required_parties:
            raise ExemptPartyReceiptError(
                f"batch {self.plan.batch}: party {receipt.party} has a zero net "
                "amount and is exempt from receipts"
            )

        existing = self._find_receipt(receipt.receipt_id)
        if existing is not None:
            if _content_key(existing.content()) != _content_key(receipt.content()):
                raise DuplicateContentError(
                    f"receipt {receipt.receipt_id}: same id reused with different content"
                )
            return False

        if receipt.kind == "reversal":
            self._validate_reversal(receipt)
        else:
            self._validate_outcome(receipt)

        self.receipts.append(receipt)
        self._reconcile()
        return True

    def _validate_outcome(self, receipt: Receipt) -> None:
        if receipt.outcome not in ("success", "failure"):
            raise SettlementStateError("outcome receipt must report success or failure")
        if self.state == NOT_SENT:
            raise SettlementStateError(
                f"batch {self.plan.batch}: batch has not been sent yet"
            )
        if self.outcome_of(receipt.party) is not None:
            raise SettlementStateError(
                f"batch {self.plan.batch}: party {receipt.party} already reported an outcome"
            )
        if self.state in (POSTED, FAILED):
            raise SettlementStateError(
                f"batch {self.plan.batch}: batch already {self.state}, no further outcomes"
            )

    def _validate_reversal(self, receipt: Receipt) -> None:
        if self.state == NOT_SENT:
            raise SettlementStateError(
                f"batch {self.plan.batch}: batch has not been sent yet"
            )
        if self.state in (POSTED, FAILED):
            raise SettlementStateError(
                f"batch {self.plan.batch}: batch already {self.state}, "
                "no further reversals"
            )
        if self.reversal_of(receipt.party) is not None:
            raise SettlementStateError(
                f"batch {self.plan.batch}: reversal for {receipt.party} already stored"
            )
        # A reversal is only admissible once the *other* required party has
        # reported failure (or has no obligation at all).  The reversing party's
        # own success receipt may still be missing: an early reversal is kept
        # and reconciled as soon as that success arrives.
        others = [party for party in self.plan.required_parties if party != receipt.party]
        for other in others:
            other_outcome = self.outcome_of(other)
            if other_outcome is None or other_outcome.outcome != "failure":
                raise SettlementStateError(
                    f"batch {self.plan.batch}: reversal from {receipt.party} is only "
                    f"accepted after {other} has reported failure"
                )

    # ---- state derivation ----------------------------------------------

    def _reconcile(self) -> None:
        """Derive the terminal state from the receipts currently on file."""

        if self.state == NOT_SENT:
            return
        required = self.plan.required_parties
        if not required:
            self.state = POSTED
            return

        outcomes = {party: self.outcome_of(party) for party in required}
        failures = [
            party
            for party, receipt in outcomes.items()
            if receipt is not None and receipt.outcome == "failure"
        ]
        successes = [
            party
            for party, receipt in outcomes.items()
            if receipt is not None and receipt.outcome == "success"
        ]

        if not failures:
            if len(successes) == len(required):
                self.state = POSTED
            else:
                self.state = IN_FLIGHT
            return

        # At least one required party failed.  Every remaining required party
        # must release its reservation: either by its own failure / exemption,
        # or by matching success + reversal receipts both being on file.
        released = True
        for party in required:
            if party in failures:
                continue
            receipt = outcomes[party]
            if receipt is None or receipt.outcome != "success":
                released = False
                break
            if self.reversal_of(party) is None:
                released = False
                break
        self.state = FAILED if released else IN_FLIGHT

    def to_dict(self) -> dict:
        return {
            "plan": self.plan.to_dict(),
            "state": self.state,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BatchSettlement":
        return cls(
            plan=BatchPlan.from_dict(data["plan"]),
            state=data["state"],
            sent_at=(
                datetime.fromisoformat(data["sent_at"]) if data.get("sent_at") else None
            ),
            receipts=[Receipt.from_dict(item) for item in data.get("receipts", [])],
        )


@dataclass
class Settlement:
    """The locked settlement of one trial scenario: two batch state machines."""

    locked_at: datetime
    suggested_top_up_cents: int
    actual_top_up_cents: int
    funded_cash_cents: int
    opening_cash_cents: int
    opening_shares: int
    batches: dict[int, BatchSettlement]
    status: SettlementStatus = "locked"

    def batch(self, batch: int) -> BatchSettlement:
        try:
            return self.batches[batch]
        except KeyError:
            raise SettlementStateError(f"unknown batch {batch}; only batches 1 and 2 exist")

    # ---- availability accounting ---------------------------------------

    def posted_cash_delta_cents(self) -> int:
        return sum(
            item.plan.cash_delta_cents
            for item in self.batches.values()
            if item.state == POSTED
        )

    def posted_shares_delta(self) -> int:
        return sum(
            item.plan.shares_delta
            for item in self.batches.values()
            if item.state == POSTED
        )

    def reserved_cash_cents(self) -> int:
        return sum(
            item.plan.payable_cash_cents
            for item in self.batches.values()
            if item.state == IN_FLIGHT
        )

    def reserved_shares(self) -> int:
        return sum(
            item.plan.deliverable_shares
            for item in self.batches.values()
            if item.state == IN_FLIGHT
        )

    def available_cash_cents(self) -> int:
        """Cash still spendable: funded + posted flows - in-flight reservations.

        In-flight *receivables* (positive deltas not yet posted) are deliberately
        excluded and therefore cannot fund another batch.
        """

        return (
            self.funded_cash_cents
            + self.posted_cash_delta_cents()
            - self.reserved_cash_cents()
        )

    def available_shares(self) -> int:
        return (
            self.opening_shares
            + self.posted_shares_delta()
            - self.reserved_shares()
        )

    def refresh_status(self) -> None:
        if all(item.state in (POSTED, FAILED) for item in self.batches.values()):
            self.status = "completed"
        else:
            self.status = "locked"

    def to_dict(self) -> dict:
        return {
            "locked_at": self.locked_at.isoformat(),
            "suggested_top_up_cents": self.suggested_top_up_cents,
            "actual_top_up_cents": self.actual_top_up_cents,
            "funded_cash_cents": self.funded_cash_cents,
            "opening_cash_cents": self.opening_cash_cents,
            "opening_shares": self.opening_shares,
            "status": self.status,
            "batches": {
                str(batch): item.to_dict() for batch, item in self.batches.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Settlement":
        return cls(
            locked_at=datetime.fromisoformat(data["locked_at"]),
            suggested_top_up_cents=data["suggested_top_up_cents"],
            actual_top_up_cents=data["actual_top_up_cents"],
            funded_cash_cents=data["funded_cash_cents"],
            opening_cash_cents=data["opening_cash_cents"],
            opening_shares=data["opening_shares"],
            status=data.get("status", "locked"),
            batches={
                int(batch): BatchSettlement.from_dict(item)
                for batch, item in data["batches"].items()
            },
        )
