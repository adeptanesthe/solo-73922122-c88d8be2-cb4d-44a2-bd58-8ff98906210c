from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main
from app.main import app, get_store
from app.store import Store


@pytest.fixture()
def client(tmp_path):
    store = Store(data_dir=tmp_path)
    app.dependency_overrides[get_store] = lambda: store
    with TestClient(app) as test_client:
        yield test_client, store, tmp_path
    app.dependency_overrides.clear()


def post_json(test_client, path, payload):
    response = test_client.post(path, json=payload)
    assert response.status_code in (200, 201), response.text
    return response.json()


def settlement_demo_payload(**overrides):
    payload = {
        "opening_cash_cents": 100_000,
        "opening_shares": 300,
        "legs": [
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 2,
                "batch": 1,
                "accepted_lots": 2,
            },
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 1,
                "batch": 2,
            },
        ],
    }
    payload.update(overrides)
    return payload


def create_locked(client_fixture, top_up=None):
    test_client, _, _ = client_fixture
    created = test_client.post(
        "/scenarios", json=settlement_demo_payload()
    ).json()
    sid = created["scenario_id"]
    suggested = created["evaluation"]["minimum_top_up_cents"]
    if top_up is None:
        top_up = suggested
    locked = test_client.post(
        f"/scenarios/{sid}/settlement/lock",
        json={"actual_top_up_cents": top_up},
    )
    assert locked.status_code == 200, locked.text
    return sid, locked.json(), suggested


def test_lock_allows_top_up_below_suggestion_and_freezes_reports(client):
    test_client, _, _ = client
    sid, body, suggested = create_locked(client, top_up=1)
    assert suggested == 800_000  # 批 1 应付 900,000 - 期初 100,000
    assert body["status"] == "locked"
    assert body["actual_top_up_cents"] == 1
    assert body["funded_cash_cents"] == 100_001
    assert body["suggested_top_up_cents"] == 800_000

    # 锁定后柜台回报被冻结。
    blocked = test_client.post(
        f"/scenarios/{sid}/reports",
        json={"reports": [{"leg_id": "L1", "rejected_lots": 1}]},
    )
    assert blocked.status_code == 409

    # 重复锁定退回。
    again = test_client.post(
        f"/scenarios/{sid}/settlement/lock", json={"actual_top_up_cents": 1}
    )
    assert again.status_code == 409


def test_send_reserves_and_insufficient_available_is_rejected(client):
    test_client, _, _ = client
    sid, body, _ = create_locked(client, top_up=1)  # 实缴远低于建议额

    b1 = next(item for item in body["batches"] if item["batch"] == 1)
    assert b1["plan"]["payable_cash_cents"] == 900_000
    assert b1["plan"]["deliverable_shares"] == 0
    assert b1["plan"]["required_parties"] == ["bank", "custodian"]

    rejected = test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")
    assert rejected.status_code == 409
    assert "不足" in rejected.json()["detail"]

    # 退回不改变状态；重新建单锁定并补足现金后可正常送交。
    sid, _, _ = create_locked(client, top_up=800_000)
    sent = test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")
    assert sent.status_code == 200, sent.text
    overview = sent.json()
    b1 = next(item for item in overview["batches"] if item["batch"] == 1)
    assert b1["state"] == "in_flight"
    assert overview["available_cash_cents"] == 0
    assert overview["reserved_cash_cents"] == 900_000
    # 在途应收的 200 股不可动用，可用股仍是期初的 300。
    assert overview["available_shares"] == 300

    # 重复送交退回。
    duplicate = test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")
    assert duplicate.status_code == 409


def test_batch_order_and_inflight_receivables_not_spendable(client):
    test_client, _, _ = client
    sid, _, _ = create_locked(client, top_up=800_000)

    # 未送批 1 不能先送批 2。
    out_of_order = test_client.post(
        f"/scenarios/{sid}/settlement/batches/2/send"
    )
    assert out_of_order.status_code == 409

    sent1 = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/send"
    ).json()
    assert sent1["available_cash_cents"] == 0

    # 首批仍在途即可送次批；批 2 应交 100 股，在途应收股不可用但期初 300 够。
    sent2 = test_client.post(f"/scenarios/{sid}/settlement/batches/2/send")
    assert sent2.status_code == 200, sent2.text
    overview = sent2.json()
    states = {item["batch"]: item["state"] for item in overview["batches"]}
    assert states == {1: "in_flight", 2: "in_flight"}
    # 批 2 的应收 500,000 现金在途，不可动用；可用现金仍为 0。
    assert overview["available_cash_cents"] == 0
    assert overview["reserved_shares"] == 100
    assert overview["available_shares"] == 200


def test_happy_path_posts_once_when_all_required_parties_succeed(client):
    test_client, _, _ = client
    sid, _, _ = create_locked(client, top_up=800_000)
    test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")

    bank_ok = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-OK",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    assert bank_ok.status_code == 200
    assert bank_ok.json()["stored"] is True
    b1 = next(
        item
        for item in bank_ok.json()["settlement"]["batches"]
        if item["batch"] == 1
    )
    assert b1["state"] == "in_flight"  # 托管未回报，不能过账

    custodian_ok = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-CUST-OK",
            "party": "custodian",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    b1 = next(
        item
        for item in custodian_ok.json()["settlement"]["batches"]
        if item["batch"] == 1
    )
    assert b1["state"] == "posted"
    # 过账后在途应收 200 股入账，现金占用转为已过账净额。
    settlement = custodian_ok.json()["settlement"]
    assert settlement["available_shares"] == 500
    assert settlement["reserved_cash_cents"] == 0


def test_single_sided_failure_with_early_reversal_demo_flow(client):
    """复现 /docs 演示：托管失败，银行冲正回执先于银行成功回执到达。"""

    test_client, _, _ = client
    sid, _, _ = create_locked(client, top_up=800_000)
    test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")

    # 1) 托管先报失败。
    fail = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-CUST-FAIL",
            "party": "custodian",
            "kind": "outcome",
            "outcome": "failure",
            "note": "托管过户失败",
        },
    )
    assert fail.status_code == 200
    b1 = next(
        item for item in fail.json()["settlement"]["batches"] if item["batch"] == 1
    )
    assert b1["state"] == "in_flight"  # 银行侧占用尚未释放

    # 2) 银行冲正在本行成功回执之前到达：先留存，不释放。
    early_reversal = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-REV",
            "party": "bank",
            "kind": "reversal",
            "note": "冲正先到，等原成功回执",
        },
    )
    assert early_reversal.status_code == 200
    assert early_reversal.json()["stored"] is True
    b1 = next(
        item
        for item in early_reversal.json()["settlement"]["batches"]
        if item["batch"] == 1
    )
    assert b1["state"] == "in_flight"

    # 3) 银行原成功回执后到，两证齐全 → 批次 failed，占用释放。
    bank_ok = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-OK",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    settlement = bank_ok.json()["settlement"]
    b1 = next(item for item in settlement["batches"] if item["batch"] == 1)
    assert b1["state"] == "failed"
    assert settlement["reserved_cash_cents"] == 0
    assert settlement["available_cash_cents"] == 900_000  # 占用释放回可用

    # 4) 冲正同号同内容重报：幂等不重复处理。
    redeliver = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-REV",
            "party": "bank",
            "kind": "reversal",
            "note": "冲正先到，等原成功回执",
        },
    )
    assert redeliver.status_code == 200
    assert redeliver.json()["stored"] is False
    b1 = next(
        item for item in redeliver.json()["settlement"]["batches"] if item["batch"] == 1
    )
    assert len(b1["receipts"]) == 3

    # 5) 同号改内容：退回。
    tampered = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-REV",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    assert tampered.status_code == 409


def test_reversal_before_other_party_failure_is_rejected(client):
    test_client, _, _ = client
    sid, _, _ = create_locked(client, top_up=800_000)
    test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")

    premature = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={"receipt_id": "V1", "party": "bank", "kind": "reversal"},
    )
    assert premature.status_code == 409


def test_exempt_party_receipt_is_rejected(client):
    # 行权价为 0 的多头看涨：现金净额为零（银行免回报），只收股票（托管回报）。
    test_client, _, _ = client
    payload = {
        "opening_cash_cents": 0,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 0,
                "contracts": 1,
                "batch": 1,
                "accepted_lots": 1,
            }
        ],
    }
    created = post_json(test_client, "/scenarios", payload)
    sid = created["scenario_id"]
    locked = post_json(
        test_client, f"/scenarios/{sid}/settlement/lock", {"actual_top_up_cents": 0}
    )
    b1 = next(item for item in locked["batches"] if item["batch"] == 1)
    assert b1["plan"]["required_parties"] == ["custodian"]

    exempt = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "R1",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    assert exempt.status_code == 422


def test_receipts_survive_restart_and_terminal_batch_keeps_accepting_redelivery(
    client,
):
    test_client, store, tmp_path = client
    sid, _, _ = create_locked(client, top_up=800_000)
    test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")
    test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-OK",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )

    # 用同一数据目录新建 Store，模拟进程重启；在途批次仍可接收原批次回执。
    restarted = Store(data_dir=tmp_path)
    app.dependency_overrides[get_store] = lambda: restarted
    scenario = restarted.get(sid)
    assert scenario.settlement is not None
    b1 = scenario.settlement.batch(1)
    assert b1.state == "in_flight"
    assert b1.receipts[0].receipt_id == "B1-BANK-OK"

    resumed = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-CUST-OK",
            "party": "custodian",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    assert resumed.status_code == 200
    b1 = next(
        item for item in resumed.json()["settlement"]["batches"] if item["batch"] == 1
    )
    assert b1["state"] == "posted"

    # 重启后同号同内容重报仍然幂等。
    redeliver = test_client.post(
        f"/scenarios/{sid}/settlement/batches/1/receipts",
        json={
            "receipt_id": "B1-BANK-OK",
            "party": "bank",
            "kind": "outcome",
            "outcome": "success",
        },
    )
    assert redeliver.status_code == 200
    assert redeliver.json()["stored"] is False


def test_lock_rejected_when_trial_infeasible(client):
    test_client, _, _ = client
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
            }
        ],
    }
    created = post_json(test_client, "/scenarios", payload)
    sid = created["scenario_id"]
    locked = client[0].post(
        f"/scenarios/{sid}/settlement/lock",
        json={"actual_top_up_cents": 0},
    )
    assert locked.status_code == 409


def test_demo_settlement_endpoint_and_open_overview(client):
    test_client, _, _ = client
    created = test_client.post("/demo/settlement-scenarios")
    assert created.status_code == 201
    sid = created.json()["scenario_id"]

    overview = test_client.get(f"/scenarios/{sid}/settlement")
    assert overview.status_code == 200
    assert overview.json()["status"] == "open"
    assert overview.json()["batches"] == []
    assert overview.json()["available_cash_cents"] == 100_000


def test_overview_tracks_both_batches_and_available_balances(client):
    test_client, store, tmp_path = client
    sid, _, _ = create_locked(client, top_up=800_000)

    overview = test_client.get(f"/scenarios/{sid}/settlement").json()
    assert [b["batch"] for b in overview["batches"]] == [1, 2]
    assert {b["state"] for b in overview["batches"]} == {"not_sent"}

    test_client.post(f"/scenarios/{sid}/settlement/batches/1/send")
    overview = test_client.get(f"/scenarios/{sid}/settlement").json()
    states = {b["batch"]: b["state"] for b in overview["batches"]}
    assert states == {1: "in_flight", 2: "not_sent"}
    assert overview["available_cash_cents"] == 0
    assert overview["reserved_cash_cents"] == 900_000
    assert overview["available_shares"] == 300  # 在途应收 200 股不可动用

    # 删除试算单时快照文件一并删除。
    assert (tmp_path / f"{sid}.json").exists()
    deleted = test_client.delete(f"/scenarios/{sid}")
    assert deleted.status_code == 204
    assert not (tmp_path / f"{sid}.json").exists()
    assert test_client.get(f"/scenarios/{sid}/settlement").status_code == 404

