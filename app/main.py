"""FastAPI application for the offline options-expiry trial calculator."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, status

from . import __version__
from .domain import (
    CumulativeReportError,
    DomainError,
    Leg,
    ReportOnShortError,
    SettlementResult,
    UnknownLegError,
)
from .schemas import (
    BatchBalanceOut,
    BatchPlanOut,
    BatchSettlementOut,
    EvaluationOut,
    LegOut,
    LegPlanOut,
    LockSettlementInput,
    LockedLegPlanOut,
    ReceiptAckOut,
    ReceiptInput,
    ReceiptOut,
    ReportHistoryOut,
    ReportRecordOut,
    ReportsInput,
    ScenarioInput,
    ScenarioOut,
    SettlementOut,
)
from .settlement import (
    DuplicateContentError,
    ExemptPartyReceiptError,
    Receipt,
    Settlement,
    SettlementError,
    SettlementLockedError,
    SettlementStateError,
)
from .store import ReportEvent, Scenario, ScenarioNotFoundError, Store

app = FastAPI(
    title="期权到期轧差试算与离线交收确认 API",
    version=__version__,
    description=(
        "离线试算每单一只股票的期权到期交收：按柜台最新累计回报，求最少期初补款、"
        "各档追加行权手数，以及两个交收批次结束后的现金与持股余额。\n\n"
        "试算可行后，清算员可锁定当时的方案（实缴补款允许低于试算建议额），按批次"
        "先后送交银行/托管离线确认：送交即占用应付现金与应交股票，在途应收不可动用；"
        "净额为零的一方免回报，应回报各方均成功才一次过账，单边失败后另一方冲正到齐"
        "才释放占用。回执同号同内容重报幂等，改内容退回；状态落盘，重启后仍可接收"
        "原批次回执。\n\n"
        "所有金额均为整数分，每手 100 股。"
    ),
    openapi_tags=[
        {"name": "scenarios", "description": "建单、查询、重算"},
        {"name": "reports", "description": "柜台累计受理/拒绝回报"},
        {"name": "settlement", "description": "离线交收确认：锁定、送交、银行/托管回执"},
        {"name": "ops", "description": "健康检查与演示数据"},
    ],
)

_store = Store(data_dir=os.environ.get("SETTLEMENT_DATA_DIR"))


_DEMO_SCENARIO = ScenarioInput(
    opening_cash_cents=300_000,
    opening_shares=0,
    legs=[
        {
            "leg_id": "S1",
            "kind": "short_assignment",
            "option_type": "call",
            "strike_cents": 4800,
            "contracts": 2,
            "batch": 1,
        },
        {
            "leg_id": "L1",
            "kind": "long",
            "option_type": "call",
            "strike_cents": 4500,
            "contracts": 4,
            "batch": 1,
        },
        {
            "leg_id": "S2",
            "kind": "short_assignment",
            "option_type": "put",
            "strike_cents": 4700,
            "contracts": 1,
            "batch": 2,
        },
        {
            "leg_id": "L2",
            "kind": "long",
            "option_type": "put",
            "strike_cents": 4600,
            "contracts": 2,
            "batch": 2,
        },
    ],
)

# 交收演示单：两批都同时存在现金净额与股票净额（银行、托管都必须回报），
# 且批 1 是净应收现金 + 净应付股票，批 2 反过来，用来演示在途应收不可动用、
# 单边失败、冲正先于成功回执留存等规则。
_SETTLEMENT_DEMO_SCENARIO = ScenarioInput(
    opening_cash_cents=100_000,
    opening_shares=300,
    legs=[
        # 批 1：多头看涨 2 手且已被柜台累计受理 2 手（强制交收），付现 900,000、
        # 收股 200；试算建议补款 800,000。
        {
            "leg_id": "L1",
            "kind": "long",
            "option_type": "call",
            "strike_cents": 4500,
            "contracts": 2,
            "batch": 1,
            "accepted_lots": 2,
        },
        # 批 2：空头看涨指派 1 手，收现 500,000、付股 100。
        {
            "leg_id": "S1",
            "kind": "short_assignment",
            "option_type": "call",
            "strike_cents": 5000,
            "contracts": 1,
            "batch": 2,
        },
    ],
)


def get_store() -> Store:
    return _store


StoreDep = Annotated[Store, Depends(get_store)]
ScenarioId = Annotated[str, Path(min_length=1, max_length=64)]


def _domain_error(error: DomainError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=str(error),
    )


def _leg_out(leg: Leg) -> LegOut:
    return LegOut(
        leg_id=leg.leg_id,
        kind=leg.kind,
        option_type=leg.option_type,
        strike_cents=leg.strike_cents,
        contracts=leg.contracts,
        batch=leg.batch,
        accepted_lots=leg.accepted_lots,
        rejected_lots=leg.rejected_lots,
        exercisable_lots=leg.exercisable_lots,
    )


def _evaluation_out(result: SettlementResult) -> EvaluationOut:
    return EvaluationOut(
        feasible=result.feasible,
        reason=result.reason,
        message=result.message,
        minimum_top_up_cents=result.minimum_top_up_cents,
        opening_cash_cents=result.opening_cash_cents,
        opening_shares=result.opening_shares,
        funded_cash_cents=result.funded_cash_cents,
        total_additional_exercise_lots=result.total_additional_exercise_lots,
        leg_plans=[
            LegPlanOut(
                leg_id=plan.leg_id,
                settled_lots=plan.settled_lots,
                additional_exercise_lots=plan.additional_exercise_lots,
            )
            for plan in result.leg_plans
        ],
        batches=[
            BatchBalanceOut(
                batch=balance.batch,
                cash_delta_cents=balance.cash_delta_cents,
                shares_delta=balance.shares_delta,
                ending_cash_cents=balance.ending_cash_cents,
                ending_shares=balance.ending_shares,
            )
            for balance in result.batches
        ],
        final_cash_cents=result.final_cash_cents,
        final_shares=result.final_shares,
        best_case_ending_shares=(
            list(result.best_case_ending_shares)
            if result.best_case_ending_shares is not None
            else None
        ),
    )


def _scenario_out(scenario: Scenario) -> ScenarioOut:
    return ScenarioOut(
        scenario_id=scenario.scenario_id,
        created_at=scenario.created_at,
        opening_cash_cents=scenario.opening_cash_cents,
        opening_shares=scenario.opening_shares,
        legs=[_leg_out(leg) for leg in scenario.legs],
        evaluation=_evaluation_out(scenario.evaluate()),
    )


def _report_out(event: ReportEvent) -> ReportRecordOut:
    return ReportRecordOut(
        seq=event.seq,
        reported_at=event.reported_at,
        leg_id=event.leg_id,
        accepted_lots=event.accepted_lots,
        rejected_lots=event.rejected_lots,
        submitted_accepted_lots=event.submitted_accepted_lots,
        submitted_rejected_lots=event.submitted_rejected_lots,
        feasible=event.feasible,
        minimum_top_up_cents=event.minimum_top_up_cents,
    )


def _receipt_out(receipt: Receipt) -> ReceiptOut:
    return ReceiptOut(
        receipt_id=receipt.receipt_id,
        party=receipt.party,
        kind=receipt.kind,
        outcome=receipt.outcome,
        note=receipt.note,
        received_at=receipt.received_at,
    )


def _settlement_out(scenario: Scenario) -> SettlementOut:
    settlement: Settlement | None = scenario.settlement
    if settlement is None:
        return SettlementOut(
            status="open",
            locked_at=None,
            suggested_top_up_cents=None,
            actual_top_up_cents=None,
            funded_cash_cents=None,
            opening_cash_cents=scenario.opening_cash_cents,
            opening_shares=scenario.opening_shares,
            available_cash_cents=scenario.opening_cash_cents,
            available_shares=scenario.opening_shares,
            reserved_cash_cents=0,
            reserved_shares=0,
            batches=[],
        )

    batches = [
        BatchSettlementOut(
            batch=item.plan.batch,
            state=item.state,
            sent_at=item.sent_at,
            plan=BatchPlanOut(
                batch=item.plan.batch,
                cash_delta_cents=item.plan.cash_delta_cents,
                shares_delta=item.plan.shares_delta,
                payable_cash_cents=item.plan.payable_cash_cents,
                deliverable_shares=item.plan.deliverable_shares,
                required_parties=list(item.plan.required_parties),
                leg_plans=[
                    LockedLegPlanOut(leg_id=leg_id, settled_lots=lots)
                    for leg_id, lots in item.plan.leg_plans
                ],
            ),
            receipts=[_receipt_out(receipt) for receipt in item.receipts],
        )
        for item in (settlement.batch(1), settlement.batch(2))
    ]
    return SettlementOut(
        status=settlement.status,
        locked_at=settlement.locked_at,
        suggested_top_up_cents=settlement.suggested_top_up_cents,
        actual_top_up_cents=settlement.actual_top_up_cents,
        funded_cash_cents=settlement.funded_cash_cents,
        opening_cash_cents=settlement.opening_cash_cents,
        opening_shares=settlement.opening_shares,
        available_cash_cents=settlement.available_cash_cents(),
        available_shares=settlement.available_shares(),
        reserved_cash_cents=settlement.reserved_cash_cents(),
        reserved_shares=settlement.reserved_shares(),
        batches=batches,
    )


def _settlement_error(error: SettlementError) -> HTTPException:
    if isinstance(error, ExemptPartyReceiptError):
        return HTTPException(status_code=422, detail=str(error))
    if isinstance(error, DuplicateContentError):
        return HTTPException(status_code=409, detail=str(error))
    if isinstance(error, (SettlementLockedError, SettlementStateError)):
        return HTTPException(status_code=409, detail=str(error))
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)
    )


@app.get("/health", tags=["ops"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.post(
    "/scenarios",
    response_model=ScenarioOut,
    status_code=status.HTTP_201_CREATED,
    tags=["scenarios"],
    summary="建立离线试算单并返回首次试算结果",
)
def create_scenario(payload: ScenarioInput, store: StoreDep) -> ScenarioOut:
    return _create(payload, store)


def _create(payload: ScenarioInput, store: Store) -> ScenarioOut:
    legs = [
        Leg(
            leg_id=leg.leg_id,
            kind=leg.kind,
            option_type=leg.option_type,
            strike_cents=leg.strike_cents,
            contracts=leg.contracts,
            batch=leg.batch,
            accepted_lots=leg.accepted_lots,
            rejected_lots=leg.rejected_lots,
        )
        for leg in payload.legs
    ]
    try:
        scenario = store.create(
            payload.opening_cash_cents, payload.opening_shares, legs
        )
    except DomainError as error:
        raise _domain_error(error) from error
    return _scenario_out(scenario)


@app.get(
    "/scenarios",
    response_model=list[ScenarioOut],
    tags=["scenarios"],
    summary="列出已有试算单（最新在前）",
)
def list_scenarios(store: StoreDep) -> list[ScenarioOut]:
    return [_scenario_out(scenario) for scenario in store.list()]


@app.post(
    "/demo/scenarios",
    response_model=ScenarioOut,
    status_code=status.HTTP_201_CREATED,
    tags=["ops"],
    summary="一键建立演示单：/docs 里直接 Try it out 后即可演示回报重算",
)
def create_demo_scenario(store: StoreDep) -> ScenarioOut:
    return _create(_DEMO_SCENARIO, store)


@app.get(
    "/scenarios/{scenario_id}",
    response_model=ScenarioOut,
    tags=["scenarios"],
    summary="按最新柜台回报重算并返回试算单",
)
def get_scenario(scenario_id: ScenarioId, store: StoreDep) -> ScenarioOut:
    try:
        scenario = store.get(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    return _scenario_out(scenario)


@app.post(
    "/scenarios/{scenario_id}/reports",
    response_model=ScenarioOut,
    tags=["reports"],
    summary="录入累计受理/拒绝回报并立即重算",
    responses={
        403: {"description": "该档为空头指派，不接受多头回报"},
        404: {"description": "试算单不存在"},
        409: {"description": "累计计数减少或合计超过该档手数"},
    },
)
def submit_reports(
    payload: ReportsInput,
    scenario_id: ScenarioId,
    store: StoreDep,
) -> ScenarioOut:
    updates = [
        (report.leg_id, report.accepted_lots, report.rejected_lots)
        for report in payload.reports
    ]
    try:
        scenario, _ = store.apply_reports(scenario_id, updates)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except ReportOnShortError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except UnknownLegError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (CumulativeReportError, SettlementLockedError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except DomainError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)
        ) from error
    return _scenario_out(scenario)


@app.get(
    "/scenarios/{scenario_id}/reports",
    response_model=ReportHistoryOut,
    tags=["reports"],
    summary="查看柜台回报历史（含每次回报后的试算摘要）",
)
def list_reports(scenario_id: ScenarioId, store: StoreDep) -> ReportHistoryOut:
    try:
        scenario = store.get(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    return ReportHistoryOut(
        scenario_id=scenario.scenario_id,
        reports=[_report_out(event) for event in scenario.reports],
    )


@app.post(
    "/demo/settlement-scenarios",
    response_model=ScenarioOut,
    status_code=status.HTTP_201_CREATED,
    tags=["ops"],
    summary="一键建立交收演示单（两批均需银行+托管回报，适合演示单边失败与冲正）",
)
def create_settlement_demo_scenario(store: StoreDep) -> ScenarioOut:
    return _create(_SETTLEMENT_DEMO_SCENARIO, store)


@app.post(
    "/scenarios/{scenario_id}/settlement/lock",
    response_model=SettlementOut,
    tags=["settlement"],
    summary="锁定当前可行试算方案，填写实缴补款（允许低于试算建议额）",
    responses={
        404: {"description": "试算单不存在"},
        409: {"description": "已锁定过，或当前试算无解（share_shortfall）"},
    },
)
def lock_settlement(
    payload: LockSettlementInput,
    scenario_id: ScenarioId,
    store: StoreDep,
) -> SettlementOut:
    try:
        scenario = store.lock_settlement(
            scenario_id, payload.actual_top_up_cents
        )
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except SettlementError as error:
        raise _settlement_error(error) from error
    return _settlement_out(scenario)


@app.get(
    "/scenarios/{scenario_id}/settlement",
    response_model=SettlementOut,
    tags=["settlement"],
    summary="查询交收总览：两批状态、回执留存、可用与占用的钱券",
)
def get_settlement(scenario_id: ScenarioId, store: StoreDep) -> SettlementOut:
    try:
        scenario = store.get(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    return _settlement_out(scenario)


@app.post(
    "/scenarios/{scenario_id}/settlement/batches/{batch}/send",
    response_model=SettlementOut,
    tags=["settlement"],
    summary="按批次先后送交（首批在途也可送次批），占用应付现金与应交股票",
    responses={
        404: {"description": "试算单不存在"},
        409: {"description": "未锁定、批次顺序不对、重复送交或可用钱券不足退回"},
    },
)
def send_batch(
    scenario_id: ScenarioId,
    batch: Annotated[int, Path(ge=1, le=2)],
    store: StoreDep,
) -> SettlementOut:
    try:
        scenario = store.send_batch(scenario_id, batch)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except SettlementError as error:
        raise _settlement_error(error) from error
    return _settlement_out(scenario)


@app.post(
    "/scenarios/{scenario_id}/settlement/batches/{batch}/receipts",
    response_model=ReceiptAckOut,
    tags=["settlement"],
    summary="提交银行/托管成功、失败或冲正回执（同号同内容幂等，改内容退回）",
    responses={
        404: {"description": "试算单不存在"},
        409: {
            "description": (
                "同号改内容、批次未送交/已终结、重复回报、冲正前置条件不满足等"
            )
        },
        422: {"description": "净额为零的免回报方提交回执，或回执字段不合法"},
    },
)
def receive_receipt(
    payload: ReceiptInput,
    scenario_id: ScenarioId,
    batch: Annotated[int, Path(ge=1, le=2)],
    store: StoreDep,
) -> ReceiptAckOut:
    try:
        scenario, stored = store.receive_receipt(
            scenario_id=scenario_id,
            batch=batch,
            receipt_id=payload.receipt_id,
            party=payload.party,
            kind=payload.kind,
            outcome=payload.outcome,
            note=payload.note,
        )
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
    except SettlementError as error:
        raise _settlement_error(error) from error
    return ReceiptAckOut(stored=stored, settlement=_settlement_out(scenario))


@app.delete(
    "/scenarios/{scenario_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["scenarios"],
    summary="删除试算单（演示用）",
)
def delete_scenario(scenario_id: ScenarioId, store: StoreDep) -> None:
    try:
        store.delete(scenario_id)
    except ScenarioNotFoundError as error:
        raise HTTPException(status_code=404, detail="scenario not found") from error
