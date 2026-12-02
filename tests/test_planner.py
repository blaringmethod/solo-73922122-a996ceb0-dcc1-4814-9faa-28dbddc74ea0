"""求解器单元测试：验证"无论结果如何都能在额度内洗完"的清单逻辑。"""

from app.planner import Planner, PieceSpec, add_groups, normalize_tank


def spec(pid, compatible, groups):
    return PieceSpec(pid, frozenset(compatible),
                     tuple(normalize_tank(g) for g in groups))


def test_all_done_is_solvable():
    pl = Planner({"p1": spec("p1", ["A"], [[]])})
    assert pl.is_solvable((), 0, frozenset())


def test_incompatible_dye_blocks_wash():
    # 槽内有 B，p1 只能接触 A → 不能洗；无额度 → 无路可走
    pl = Planner({"p1": spec("p1", ["A"], [[]])})
    assert pl.safe_actions(normalize_tank(["B"]), 0, frozenset({"p1"})) == ()
    assert not pl.is_solvable(normalize_tank(["B"]), 0, frozenset({"p1"}))


def test_water_change_rescues_and_costs_quota():
    pl = Planner({"p1": spec("p1", ["A"], [[]])})
    # 有额度：换水后空槽可洗 → 清单含 change，状态可解
    actions = pl.safe_actions(normalize_tank(["B"]), 1, frozenset({"p1"}))
    assert [a["type"] for a in actions] == ["change"]
    assert pl.is_solvable(normalize_tank(["B"]), 1, frozenset({"p1"}))
    # 额度 0：无解
    assert not pl.is_solvable(normalize_tank(["B"]), 0, frozenset({"p1"}))


def test_uncertain_outcome_requires_every_branch_solvable():
    # p1 出槽可能 [] 或 ["A"]；p2 只能接触 A。
    # 无额度时：若 p1 出 [] 则 p2 在空槽可洗；若出 A 也可洗 → 洗 p1 安全。
    pl = Planner({
        "p1": spec("p1", [], [[], ["A"]]),
        "p2": spec("p2", ["A"], [[]]),
    })
    actions = pl.safe_actions((), 0, frozenset({"p1", "p2"}))
    wash_ids = {a["piece_id"] for a in actions if a["type"] == "wash"}
    # p2 先洗也安全（p1 什么都能接触），但关键是 p1 必须在清单里
    assert "p1" in wash_ids

    # 反例：p2 完全不能接触 A，且无额度 → p1 出 A 的分支无解，洗 p1 不安全
    pl2 = Planner({
        "p1": spec("p1", [], [[], ["A"]]),
        "p2": spec("p2", [], [[]]),
    })
    actions2 = pl2.safe_actions((), 0, frozenset({"p1", "p2"}))
    assert not any(a["type"] == "wash" and a["piece_id"] == "p1" for a in actions2)
    # 但先洗 p2 是安全的：p2 出 [] 后只剩 p1，p1 自己出 A 时已无后续布要洗，
    # 残留染料留在槽里不影响完工 → 整体仍可解，清单里保留 p2 这一条路
    assert any(a["type"] == "wash" and a["piece_id"] == "p2" for a in actions2)
    assert pl2.is_solvable((), 0, frozenset({"p1", "p2"}))
    # 真正无解的局面：p1 入槽前槽内已有它不能接触的 A，且无额度可换水
    assert not pl2.is_solvable(normalize_tank(["A"]), 0, frozenset({"p1"}))
    # 而空槽时 p1 是最后一块布，出槽即完工，残留 A 不再影响任何人 → 可解
    assert pl2.is_solvable((), 0, frozenset({"p1"}))


def test_quota_consumption_across_branches():
    # p1 兼容 A/B 且必出 A；p2 什么染料都不能接触。初始槽有 B。
    pl = Planner({
        "p1": spec("p1", ["A", "B"], [["A"]]),
        "p2": spec("p2", [], [[]]),
    })
    # 1 次额度即可：直接洗 p1（B 对它兼容）出 A → 换水清空 → 洗 p2
    assert pl.is_solvable(normalize_tank(["B"]), 1, frozenset({"p1", "p2"}))
    actions = pl.safe_actions(normalize_tank(["B"]), 1, frozenset({"p1", "p2"}))
    assert {a["type"] for a in actions} == {"wash", "change"}
    assert next(a for a in actions if a["type"] == "wash")["piece_id"] == "p1"
    # 0 额度无解：p1 出 A 后无法清槽，p2 永远不能入槽
    assert not pl.is_solvable(normalize_tank(["B"]), 0, frozenset({"p1", "p2"}))
    # p1 不兼容 B 时，必须先用掉唯一一次换水；洗 p1 出的 A 可留给最后洗的 p2
    # （p2 出槽即完工，残留不再影响任何人）→ 1 次额度恰好够，但换水是唯一先手
    pl2 = Planner({
        "p1": spec("p1", ["A"], [["A"]]),
        "p2": spec("p2", [], [[]]),
    })
    assert pl2.is_solvable(normalize_tank(["B"]), 1, frozenset({"p1", "p2"}))
    assert [a["type"] for a in pl2.safe_actions(
        normalize_tank(["B"]), 1, frozenset({"p1", "p2"}))] == ["change"]
    # 0 额度则连第一步都迈不出去
    assert not pl2.is_solvable(normalize_tank(["B"]), 0, frozenset({"p1", "p2"}))


def test_add_groups_is_multiset_sum():
    assert add_groups(normalize_tank(["A", "B"]), normalize_tank(["A", "C"])) == \
        ("A", "A", "B", "C")
