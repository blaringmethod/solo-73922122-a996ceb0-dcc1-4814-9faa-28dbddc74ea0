"""续洗规划修复的回归测试。

覆盖任务要求的四条硬性质：
1. 只改预填组/初始槽里的染料**数量**、染料种类不变时，从头求解的搜索状态数
   与清单都必须与改数量前相同（规划状态只按染料种类抽象）；
2. 规划备忘是每个 Planner 实例私有的有界 LRU，请求结束后不积攒跨请求数据；
3. 查单完整保留各预填组与槽内的实际染料数量；
4. 出槽回报必须逐种匹配某个预填组的数量；错量/错种一律 422，且槽况、
   进度、流水（events）全部照旧。
"""

import gc
import weakref

import pytest
from fastapi.testclient import TestClient

from app.planner import (
    MEMO_MAXSIZE,
    Planner,
    PieceSpec,
    normalize_tank,
)


# ---- 同种异量两单的构造（染料种类逐一相同，仅数量不同） --------------------

# 多染料分支场景：4 块布、3 种染料、无换水额度，所有布都能接触全部染料，
# 用来验证种类抽象下多染料分支的状态数在异量两单间同样一致。
RICH_PAIR = {
    "small": {
        "initial_tank": {"A": 1},
        "quota": 0,
        "pieces": [
            ("p1", ["A", "B", "C"], [[], ["A"]]),
            ("p2", ["A", "B", "C"], [[], ["B"]]),
            ("p3", ["A", "B", "C"], [[], ["C"]]),
            ("p4", ["A", "B", "C"], [["A", "B"], ["B", "C"]]),
        ],
    },
    "large": {
        "initial_tank": {"A": 4},
        "quota": 0,
        "pieces": [
            ("p1", ["A", "B", "C"], [[], ["A", "A", "A"]]),
            ("p2", ["A", "B", "C"], [[], ["B", "B", "B"]]),
            ("p3", ["A", "B", "C"], [[], ["C", "C", "C"]]),
            ("p4", ["A", "B", "C"],
             [["A", "A", "A", "B", "B", "B"], ["B", "B", "B", "C", "C", "C"]]),
        ],
    },
}

# 带换水的三布场景（对应线上演示单的结构）。
CHANGE_PAIR = {
    "small": {
        "initial_tank": {"B": 1},
        "quota": 2,
        "pieces": [
            ("p1", ["A"], [[], ["A"]]),
            ("p2", ["A", "B"], [["B"], ["A", "B"]]),
            ("p3", ["A"], [[], ["A"]]),
        ],
    },
    "large": {
        "initial_tank": {"B": 5},
        "quota": 2,
        "pieces": [
            ("p1", ["A"], [[], ["A", "A", "A"]]),
            ("p2", ["A", "B"], [["B", "B"], ["A", "A", "B", "B"]]),
            ("p3", ["A"], [[], ["A", "A"]]),
        ],
    },
}


# 数量膨胀对照：单染料 A、5 布全可接触、无额度；少量单每组数量为 1，
# 多量单各布非空组数量互不相同（2/3/5/7/11），旧多重集求解器状态数
# 106 -> 201，而种类抽象后两单均为 63。
INFLATE_PAIR = {
    "small": {
        "initial_tank": {},
        "quota": 0,
        "pieces": [
            ("p1", ["A"], [[], ["A"]]),
            ("p2", ["A"], [[], ["A"]]),
            ("p3", ["A"], [[], ["A"]]),
            ("p4", ["A"], [[], ["A"]]),
            ("p5", ["A"], [[], ["A"]]),
        ],
    },
    "large": {
        "initial_tank": {},
        "quota": 0,
        "pieces": [
            ("p1", ["A"], [[], ["A", "A"]]),
            ("p2", ["A"], [[], ["A", "A", "A"]]),
            ("p3", ["A"], [[], ["A"] * 5]),
            ("p4", ["A"], [[], ["A"] * 7]),
            ("p5", ["A"], [[], ["A"] * 11]),
        ],
    },
}


def _build_planner(order: dict, maxsize: int = MEMO_MAXSIZE) -> Planner:
    specs = {
        pid: PieceSpec(
            pid,
            frozenset(compatible),
            tuple(normalize_tank(group) for group in groups),
        )
        for pid, compatible, groups in order["pieces"]
    }
    return Planner(specs, memo_maxsize=maxsize)


def _run(order: dict, maxsize: int = MEMO_MAXSIZE):
    pl = _build_planner(order, maxsize)
    tank = normalize_tank(order["initial_tank"])
    remaining = frozenset(pid for pid, _, _ in order["pieces"])
    actions = pl.safe_actions(tank, order["quota"], remaining)
    signature = [(a["type"], a.get("piece_id")) for a in actions]
    return pl, actions, signature


# ---- 求解器层：状态数不变 + 有界备忘 ---------------------------------------

@pytest.mark.parametrize(
    "pair",
    [RICH_PAIR, CHANGE_PAIR, INFLATE_PAIR],
    ids=["rich", "with-change", "quantity-inflation"],
)
def test_quantity_only_change_same_search_state_count(pair):
    pl_s, acts_s, sig_s = _run(pair["small"])
    pl_l, acts_l, sig_l = _run(pair["large"])

    # 核心验收：从头求解实际展开的状态数完全相同。
    assert pl_s.stats()["computed_states"] == pl_l.stats()["computed_states"]
    assert pl_s.stats()["memo_size"] == pl_l.stats()["memo_size"]
    # 清单（动作类型 + 布 id）也完全相同——数量本就不影响可解性结论。
    assert sig_s == sig_l

    # 清单/规格里带出的预填组仍保留各自的实际数量（异量两单的组数量不同）。
    if pair is INFLATE_PAIR:
        exp_p1_small, exp_p1_large = [[], ["A"]], [[], ["A", "A"]]
    else:  # RICH_PAIR 与 CHANGE_PAIR 的 p1 对照一致
        exp_p1_small, exp_p1_large = [[], ["A"]], [[], ["A", "A", "A"]]
    assert [list(g) for g in pl_s.pieces["p1"].groups] == exp_p1_small
    assert [list(g) for g in pl_l.pieces["p1"].groups] == exp_p1_large
    if pair is RICH_PAIR:
        wash_s = next(a for a in acts_s if a["type"] == "wash" and a["piece_id"] == "p1")
        wash_l = next(a for a in acts_l if a["type"] == "wash" and a["piece_id"] == "p1")
        assert wash_s["possible_outcomes"] == [[], ["A"]]
        assert wash_l["possible_outcomes"] == [[], ["A", "A", "A"]]
        assert [list(g) for g in pl_s.pieces["p4"].groups] == [["A", "B"], ["B", "C"]]
        assert [list(g) for g in pl_l.pieces["p4"].groups] == [
            ["A", "A", "A", "B", "B", "B"], ["B", "B", "B", "C", "C", "C"]]


def test_memo_has_fixed_cap_and_results_still_correct():
    # 极小上限强制 LRU 淘汰：条目数永不越界，且结论与无压力的大上限一致。
    pl_small = _build_planner(RICH_PAIR["large"], maxsize=12)
    actions_small_cap = pl_small.safe_actions(
        normalize_tank(RICH_PAIR["large"]["initial_tank"]), 0,
        frozenset(pid for pid, _, _ in RICH_PAIR["large"]["pieces"]))
    assert len(pl_small._memo) <= 12
    assert pl_small.stats()["memo_maxsize"] == 12

    pl_big = _build_planner(RICH_PAIR["large"], maxsize=MEMO_MAXSIZE)
    actions_big = pl_big.safe_actions(
        normalize_tank(RICH_PAIR["large"]["initial_tank"]), 0,
        frozenset(pid for pid, _, _ in RICH_PAIR["large"]["pieces"]))
    assert [(a["type"], a.get("piece_id")) for a in actions_small_cap] == \
        [(a["type"], a.get("piece_id")) for a in actions_big]


def test_memo_is_instance_private_not_class_level():
    # 回归旧实现：@lru_cache 装饰在方法上导致类级共享、键含 self、
    # 每请求新建 Planner 都会在进程内无限积攒条目。
    assert not hasattr(Planner.safe_actions, "cache_info")
    pl1 = _build_planner(CHANGE_PAIR["small"])
    pl2 = _build_planner(CHANGE_PAIR["small"])
    pl1.safe_actions(normalize_tank({"B": 1}), 2, frozenset({"p1", "p2", "p3"}))
    assert pl1._memo is not pl2._memo
    assert len(pl2._memo) == 0  # 另一个实例的求解不会污染它


# ---- API 层：数量保留、错量拒收、反复查询不残留 -----------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_fix.db"
    monkeypatch.setenv("DYE_DB_PATH", str(db_file))
    from app.main import app
    with TestClient(app) as c:
        yield c


def _order(tank, quota, pieces):
    return {"initial_tank": tank, "water_changes": quota, "pieces": pieces}


def test_get_order_preserves_actual_quantities(client):
    payload = _order(
        {"A": 2, "B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A", "B"],
          "outcome_groups": [["A", "A"], ["B", "B"]]}])
    r = client.post("/orders", json=payload)
    assert r.status_code == 201, r.text
    oid = r.json()["order_id"]

    state = client.get(f"/orders/{oid}").json()
    # 槽内实际数量：排序多重集，A 两个、B 一个。
    assert state["tank_dyes"] == ["A", "A", "B"]
    piece = state["pieces"][0]
    # 预填各组的实际数量完整保留（重复项即数量）。
    assert piece["outcome_groups"] == [["A", "A"], ["B", "B"]]
    assert piece["compatible_dyes"] == ["A", "B"]


def test_wrong_quantity_report_rejected_with_everything_unchanged(client):
    # 唯一预填组要求恰好 2 个 A；任何数量不符的回报都必须拒收。
    r = client.post("/orders", json=_order(
        {}, 0,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [["A", "A"]]}]))
    assert r.status_code == 201, r.text
    oid = r.json()["order_id"]

    before_wash = client.get(f"/orders/{oid}").json()
    assert len(before_wash["events"]) == 1  # 只有 create

    r = client.post(f"/orders/{oid}/wash", json={"piece_id": "p1"})
    assert r.status_code == 200, r.text
    wash_state = r.json()
    assert wash_state["status"] == "awaiting_report"

    state_before_bad = client.get(f"/orders/{oid}").json()
    events_before = [dict(e) for e in state_before_bad["events"]]
    assert [e["kind"] for e in events_before] == ["create", "wash"]

    bad_reports = [
        {"piece_id": "p1", "added_dyes": ["A"]},        # 少一个
        {"piece_id": "p1", "added_dyes": ["A", "A", "A"]},  # 多一个
        {"piece_id": "p1", "added_dyes": ["B", "B"]},   # 错种
        {"piece_id": "p1", "added_dyes": []},           # 空组
        {"piece_id": "p1", "added_dyes": ["A", "B"]},   # 逐种数量都不对
    ]
    for bad in bad_reports:
        r = client.post(f"/orders/{oid}/report", json=bad)
        assert r.status_code == 422, (bad, r.status_code, r.text)
        assert "数量" in r.json()["detail"] or "不相同" in r.json()["detail"]

        after = client.get(f"/orders/{oid}").json()
        # 槽况照旧（空槽）、进度照旧（仍在等 p1 回报）、流水照旧（无 report 事件）。
        assert after["status"] == "awaiting_report"
        assert after["pending_piece"] == "p1"
        assert after["tank_dyes"] == []
        assert after["water_changes_left"] == 0
        assert [dict(e) for e in after["events"]] == events_before

    # 正确的逐种数量回报（两个 A）入账 → 完成，槽内保留实际数量与流水。
    r = client.post(f"/orders/{oid}/report",
                    json={"piece_id": "p1", "added_dyes": ["A", "A"]})
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["status"] == "done"
    assert done["tank_dyes"] == ["A", "A"]
    kinds = [e["kind"] for e in done["events"]]
    assert kinds == ["create", "wash", "report"]
    report_detail = done["events"][-1]["detail"]
    assert report_detail["added_dyes"] == ["A", "A"]
    assert report_detail["tank_after"] == ["A", "A"]


def test_same_kinds_different_quantities_orders_share_list_shape(client):
    """HTTP 端到端：同种异量两单的首份清单动作形状一致；反复查单稳定。"""
    def body(order):
        return _order(order["initial_tank"], order["quota"],
                      [{"piece_id": pid, "compatible_dyes": comp,
                        "outcome_groups": groups}
                       for pid, comp, groups in order["pieces"]])

    ids = []
    for key in ("small", "large"):
        r = client.post("/orders", json=body(CHANGE_PAIR[key]))
        assert r.status_code == 201, r.text
        ids.append((key, r.json()["order_id"]))

    signatures = {}
    for key, oid in ids:
        first = client.get(f"/orders/{oid}").json()
        signatures[key] = [(a["type"], a.get("piece_id"))
                            for a in first["safe_actions"]]
        # 数量确实不同地保留在响应里。
        p1 = next(p for p in first["pieces"] if p["piece_id"] == "p1")
        expected = [[], ["A"]] if key == "small" else [[], ["A", "A", "A"]]
        assert p1["outcome_groups"] == expected

    assert signatures["small"] == signatures["large"] == [
        ("wash", "p2"), ("change", None)]

    # 同一张单反复查询 30 次：清单稳定、事件流不增长、状态一致。
    key, oid = ids[0]
    base_events = len(client.get(f"/orders/{oid}").json()["events"])
    for _ in range(30):
        st = client.get(f"/orders/{oid}").json()
        assert [(a["type"], a.get("piece_id")) for a in st["safe_actions"]] == \
            signatures["small"]
        assert len(st["events"]) == base_events
        assert st["tank_dyes"] == ["B"]


def test_repeated_queries_release_planner_instances(client, monkeypatch):
    """每次查询新建的 Planner 必须在请求结束后被回收，不积攒规划数据。"""
    import app.main as main

    live = weakref.WeakSet()

    class CountingPlanner(Planner):
        def __init__(self, pieces, memo_maxsize=MEMO_MAXSIZE):
            super().__init__(pieces, memo_maxsize=memo_maxsize)
            live.add(self)

    monkeypatch.setattr(main, "Planner", CountingPlanner)

    r = client.post("/orders", json=_order(
        {"B": 1}, 1,
        [{"piece_id": "p1", "compatible_dyes": ["A"],
          "outcome_groups": [[], ["A"]]}]))
    assert r.status_code == 201, r.text
    oid = r.json()["order_id"]

    for _ in range(20):
        assert client.get(f"/orders/{oid}").status_code == 200

    gc.collect()
    # 响应返回后路由局部的 Planner 均应释放（WeakSet 中无存活实例）。
    assert list(live) == []
