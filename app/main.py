"""FastAPI application for the offline options-expiry trial calculator."""

from __future__ import annotations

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
    EvaluationOut,
    LegOut,
    LegPlanOut,
    ReportHistoryOut,
    ReportRecordOut,
    ReportsInput,
    ScenarioInput,
    ScenarioOut,
)
from .store import ReportEvent, Scenario, ScenarioNotFoundError, Store

app = FastAPI(
    title="期权到期轧差试算 API",
    version=__version__,
    description=(
        "离线试算每单一只股票的期权到期交收：按柜台最新累计回报，求最少期初补款、"
        "各档追加行权手数，以及两个交收批次结束后的现金与持股余额。\n\n"
        "所有金额均为整数分，每手 100 股。\n\n"
        "**演示流程**：在 `ops` 分组执行 `POST /demo/scenarios` 一键建演示单 → "
        "把返回的 `scenario_id` 填进 `POST /scenarios/{scenario_id}/reports` 的"
        "累计受理/拒绝回报 → 响应里的 `evaluation` 即重算结果；柜台回报历史见 "
        "`GET /scenarios/{scenario_id}/reports`。"
    ),
    openapi_tags=[
        {"name": "scenarios", "description": "建单、查询、重算"},
        {"name": "reports", "description": "柜台累计受理/拒绝回报"},
        {"name": "ops", "description": "健康检查与元信息"},
    ],
)

_store = Store()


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
    except CumulativeReportError as error:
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
