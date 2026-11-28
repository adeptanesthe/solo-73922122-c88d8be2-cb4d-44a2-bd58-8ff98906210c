from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_store


@pytest.fixture()
def client():
    app.dependency_overrides[get_store] = get_store
    get_store().clear()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_store().clear()


def scenario_payload(**overrides):
    payload = {
        "opening_cash_cents": 300_000,
        "opening_shares": 0,
        "legs": [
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
        ],
    }
    payload.update(overrides)
    return payload


def test_docs_and_openapi_are_served(client):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/scenarios/{scenario_id}/reports" in schema["paths"]


def test_create_and_read_scenario(client):
    created = client.post("/scenarios", json=scenario_payload())
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["evaluation"]["feasible"] is True
    assert body["evaluation"]["minimum_top_up_cents"] == 0

    fetched = client.get(f"/scenarios/{body['scenario_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["evaluation"] == body["evaluation"]


def test_partial_accept_reject_recalculates(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]

    updated = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={
            "reports": [
                {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    leg = next(item for item in body["legs"] if item["leg_id"] == "L1")
    assert leg["accepted_lots"] == 1
    assert leg["rejected_lots"] == 1
    assert leg["exercisable_lots"] == 2
    # One additional lot is still needed to cover the two assigned shorts.
    assert body["evaluation"]["leg_plans"] == [
        {"leg_id": "S1", "settled_lots": 2, "additional_exercise_lots": 0},
        {"leg_id": "L1", "settled_lots": 2, "additional_exercise_lots": 1},
    ]

    history = client.get(f"/scenarios/{scenario_id}/reports").json()
    assert len(history["reports"]) == 1
    assert history["reports"][0]["accepted_lots"] == 1
    assert history["reports"][0]["rejected_lots"] == 1


def test_counter_regressions_are_rejected_and_state_is_unchanged(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]
    client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 2}]},
    )

    decreased = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 1}]},
    )
    assert decreased.status_code == 409

    too_many = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 3, "rejected_lots": 2}]},
    )
    assert too_many.status_code == 409

    state = client.get(f"/scenarios/{scenario_id}").json()
    leg = next(item for item in state["legs"] if item["leg_id"] == "L1")
    assert leg["accepted_lots"] == 2
    assert len(client.get(f"/scenarios/{scenario_id}/reports").json()["reports"]) == 1


def test_short_report_and_unknown_leg_are_rejected(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]

    on_short = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "S1", "rejected_lots": 1}]},
    )
    assert on_short.status_code == 403

    unknown = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "missing", "rejected_lots": 1}]},
    )
    assert unknown.status_code == 404


def test_infeasible_scenario_still_exposes_report_history(client):
    payload = {
        "opening_cash_cents": 0,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
        ],
    }
    created = client.post("/scenarios", json=payload)
    assert created.status_code == 201
    body = created.json()
    assert body["evaluation"]["feasible"] is True

    reported = client.post(
        f"/scenarios/{body['scenario_id']}/reports",
        json={"reports": [{"leg_id": "L1", "rejected_lots": 2}]},
    )
    assert reported.status_code == 200
    evaluation = reported.json()["evaluation"]
    assert evaluation["feasible"] is False
    assert evaluation["minimum_top_up_cents"] is None

    history = client.get(f"/scenarios/{body['scenario_id']}/reports").json()
    assert history["reports"][0]["feasible"] is False


def test_demo_endpoint_creates_a_working_scenario(client):
    created = client.post("/demo/scenarios")
    assert created.status_code == 201
    body = created.json()
    assert body["evaluation"]["feasible"] is True

    scenario_id = body["scenario_id"]
    updated = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={
            "reports": [
                {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
                {"leg_id": "L2", "rejected_lots": 1},
            ]
        },
    )
    assert updated.status_code == 200
    assert updated.json()["evaluation"]["feasible"] is True


def test_infeasible_result_explains_which_batch_is_short(client):
    payload = {
        "opening_cash_cents": 0,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
        ],
    }
    created = client.post("/scenarios", json=payload).json()
    reported = client.post(
        f"/scenarios/{created['scenario_id']}/reports",
        json={"reports": [{"leg_id": "L1", "rejected_lots": 1}]},
    ).json()
    evaluation = reported["evaluation"]
    assert evaluation["feasible"] is False
    assert evaluation["reason"] == "share_shortfall"
    assert evaluation["minimum_top_up_cents"] is None
    assert evaluation["best_case_ending_shares"] == [-100, -100]


def test_input_validation(client):
    too_many_long = scenario_payload(
        legs=[
            {
                "leg_id": f"L{i}",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 100,
                "contracts": 11,
                "batch": 1,
            }
            for i in range(2)
        ]
    )
    assert client.post("/scenarios", json=too_many_long).status_code == 422

    bad_batch = scenario_payload()
    bad_batch["legs"][0]["batch"] = 3
    assert client.post("/scenarios", json=bad_batch).status_code == 422

    bad_report = client.post(
        "/scenarios/does-not-exist/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 1}]},
    )
    assert bad_report.status_code == 404
