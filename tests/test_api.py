"""FastAPI 端到端测试：开单、清单、开洗/暂停/回报、换水、拒收保进度、停洗提示。"""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DYE_DB_PATH", str(db_file))
    # 延迟导入，确保模块读取的是本测试设置的环境变量
    from app.main import app
    with TestClient(app) as c:
        yield c


def _order(tank, quota, pieces):
    return {"initial_tank": tank, "water_changes": quota, "pieces": pieces}


def test_health(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_create_validation_limits(client):
    # 超过 8 块布
    r = client.post("/orders", json=_order(
        {}, 0,
        [{"compatible_dyes": [], "outcome_groups": [[]]} for _ in range(9)]))
    assert r.status_code == 422

    # 超过 3 种染料
    r = client.post("/orders", json=_order(
        {"A": 1}, 0,
        [{"compatible_dyes": ["B", "C", "D"], "outcome_groups": [[]]}]))
    assert r.status_code == 422
    assert "3 种染料" in r.json()["detail"][0]["msg"] or \
           "3 种染料" in str(r.json()["detail"])

    # 换水额度越界
    r = client.post("/orders", json=_order(
        {}, 99, [{"compatible_dyes": [], "outcome_groups": [[]]}]))
    assert r.status_code == 422


def test_full_flow_with_water_change(client):
    # 槽内已有 B，p1 不能接触 B，给 1 次换水额度；p1 出槽可能 [] 或 [A]
    payload = _order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}])
    r = client.post("/orders", json=payload)
    assert r.status_code == 201
    state = r.json()
    oid = state["order_id"]
    assert state["tank_dyes"] == ["B"]
    # 直接洗被禁，唯一安全动作是换水
    assert [a["type"] for a in state["safe_actions"]] == ["change"]

    # 直接开洗应被拒收且进度不变
    r = client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["tank_dyes"] == ["B"]

    # 换水
    r = client.post(f"/orders/{oid}/change")
    assert r.status_code == 200
    state = r.json()
    assert state["tank_dyes"] == []
    assert state["water_changes_left"] == 0
    assert state["safe_actions"][0]["type"] == "wash"

    # 空槽不能再换水
    r = client.post(f"/orders/{oid}/change")
    assert r.status_code == 422

    # 开洗 → 暂停
    r = client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    assert r.status_code == 200
    state = r.json()
    assert state["status"] == "awaiting_report"
    assert state["pending_piece"] == "p1"
    assert state["safe_actions"] == []
    assert "暂停" in state["blocked_reason"]

    # 暂停期间开洗/换水都被拒
    assert client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"}).status_code == 409
    assert client.post(f"/orders/{oid}/change").status_code == 409

    # 回报非预填组 → 拒收，仍是 awaiting_report
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["B"]})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["status"] == "awaiting_report"

    # 回报预填组之一 [A] → 染料累加，订单完成
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A"]})
    assert r.status_code == 200
    state = r.json()
    assert state["status"] == "done"
    assert state["tank_dyes"] == ["A"]
    assert state["pieces"][0]["washed"] is True
    assert state["blocked_reason"] is None


def test_same_piece_different_outcomes_via_two_orders(client):
    # 同一开单数据建两单，分别回报不同出槽结果，对应 /docs 手工试验
    payload = _order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}])
    ids = []
    for _ in range(2):
        r = client.post("/orders", json=payload)
        assert r.status_code == 201
        ids.append(r.json()["order_id"])

    for oid, outcome in zip(ids, [[], ["A"]]):
        client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
        r = client.post(f"/orders/{oid}/report",
                        json={"piece_id": "p1", "added_dyes": outcome})
        assert r.status_code == 200
        assert r.json()["tank_dyes"] == outcome
        assert r.json()["status"] == "done"


def test_dead_end_order_signals_stop(client):
    # 槽内 B、无额度、布不能接触 B → 无路可走，提示停洗
    r = client.post("/orders", json=_order(
        {"B": 1}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[]]}]))
    state = r.json()
    assert state["safe_actions"] == []
    assert "停洗" in state["blocked_reason"]


def test_uncertain_outcome_listing_and_wrong_piece_report(client):
    # p1 两种出槽结果，p2 只能接触 A；两种结果都可洗完 → p1 在清单内
    r = client.post("/orders", json=_order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": [],
          "outcome_groups": [[], ["A"]]},
         {"piece_id": "p2", "compatible_dyes": ["A"],
          "outcome_groups": [[]]}]))
    state = r.json()
    oid = state["order_id"]
    washable = {a["piece_id"] for a in state["safe_actions"] if a["type"] == "wash"}
    assert "p1" in washable and "p2" in washable

    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    # 回报别的布 → 拒收且保持暂停
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p2", "added_dyes": []})
    assert r.status_code == 422
    assert client.get(f"/orders/{oid}").json()["pending_piece"] == "p1"

    # 正确回报后 p2 可洗（槽内 A 对 p2 兼容）
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A"]})
    assert r.status_code == 200
    state = r.json()
    assert state["tank_dyes"] == ["A"]
    assert any(a["piece_id"] == "p2" for a in state["safe_actions"])


def test_unknown_order_404(client):
    assert client.get("/orders/nope").status_code == 404
    assert client.post("/orders/nope/change").status_code == 404


def test_rejected_request_keeps_quota_and_tank(client):
    r = client.post("/orders", json=_order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[]]}]))
    oid = r.json()["order_id"]
    # 非法换水场景之外，再验证 wash 拒收不扣额度
    client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})  # 422
    state = client.get(f"/orders/{oid}").json()
    assert state["water_changes_left"] == 1
    assert state["tank_dyes"] == ["B"]
    assert state["status"] == "active"
