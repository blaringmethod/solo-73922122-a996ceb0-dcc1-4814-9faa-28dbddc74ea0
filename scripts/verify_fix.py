#!/usr/bin/env python3
"""续洗规划修复的实测核对脚本（HTTP 部分仅用标准库）。

用法（先启动服务，例如 `docker compose up --build` 或
`.venv/bin/uvicorn app.main:app --port 8000`）：

    python scripts/verify_fix.py                 # 默认 http://127.0.0.1:8000
    VERIFY_BASE=http://127.0.0.1:8000 python scripts/verify_fix.py

核对内容：
A. 求解器层：同种异量两单（各组染料种类不变、只改数量）从头求解的搜索
   状态数必须相同；并附一个"修复前精确多重集算法"的独立对照计数，
   展示数量变化会让旧求解器多算多少槽况；
B. HTTP 层：
   - 两单经 POST /orders 创建，GET 反复查询 30 次，清单形状稳定、计时；
   - 查单响应保留预填组与槽内的实际染料数量；
   - 错量回报（数量不符/错种/空组）全部 422，且槽况、进度、事件流水照旧；
   - 正确数量回报入账后订单 done，槽内与流水记录实际数量；
   - /docs 与 /openapi.json 可访问（Swagger UI 演示入口）。

任何一项不符都会以非零退出码结束。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

# 让脚本可以直接 `python scripts/verify_fix.py` 运行并导入纯函数求解器。
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.planner import Planner, PieceSpec, normalize_tank  # noqa: E402

BASE = os.environ.get("VERIFY_BASE", "http://127.0.0.1:8000").rstrip("/")
REPEAT_GETS = 30

# 同种异量两单：对应位置的预填组染料**种类**完全一致，只有数量不同。
PAIR: Dict[str, Dict[str, Any]] = {
    "small": {
        "initial_tank": {"B": 1},
        "water_changes": 2,
        "pieces": [
            {"piece_id": "p1", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A"]]},
            {"piece_id": "p2", "compatible_dyes": ["A", "B"],
             "outcome_groups": [["B"], ["A", "B"]]},
            {"piece_id": "p3", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A"]]},
        ],
    },
    "large": {
        "initial_tank": {"B": 5},
        "water_changes": 2,
        "pieces": [
            {"piece_id": "p1", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A", "A", "A"]]},
            {"piece_id": "p2", "compatible_dyes": ["A", "B"],
             "outcome_groups": [["B", "B"], ["A", "A", "B", "B"]]},
            {"piece_id": "p3", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A", "A"]]},
        ],
    },
}

# 数量膨胀对照单：只有一种染料 A、5 块布全部可接触 A、无额度；每块布的
# 非空预填组都只含 A（种类不变），但"少量单"每组数量都是 1（累计和只有
# 0..k 共 k+1 种），"多量单"把各布数量改成互不相同的 2/3/5/7/11（子集和
# 几乎不碰撞）。旧的精确多重集求解器会因此展开出多得多的槽况；新的种类
# 抽象对两单访问的状态数完全相同。
INFLATE_PAIR: Dict[str, Dict[str, Any]] = {
    "small": {
        "initial_tank": {},
        "water_changes": 0,
        "pieces": [
            {"piece_id": f"p{i}", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A"]]}
            for i in range(1, 6)
        ],
    },
    "large": {
        "initial_tank": {},
        "water_changes": 0,
        "pieces": [
            {"piece_id": f"p{i}", "compatible_dyes": ["A"],
             "outcome_groups": [[], ["A"] * count]}
            for i, count in enumerate((2, 3, 5, 7, 11), start=1)
        ],
    },
}

# 错量回报专用单：唯一预填组要求恰好两个 A。
QUANTITY_ORDER: Dict[str, Any] = {
    "initial_tank": {},
    "water_changes": 0,
    "pieces": [
        {"piece_id": "p1", "compatible_dyes": ["A"],
         "outcome_groups": [["A", "A"]]},
    ],
}


def call(method: str, path: str, body: Any = None,
         base: str = BASE) -> Tuple[int, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        ctype = e.headers.get("Content-Type", "") if e.headers else ""
        if "application/json" in ctype:
            try:
                return e.code, json.loads(raw.decode("utf-8")) if raw else None
            except json.JSONDecodeError:
                return e.code, raw.decode("utf-8", "replace")
        return e.code, raw.decode("utf-8", "replace")


def signature(state: Dict[str, Any]) -> List[Tuple[str, str | None]]:
    return [(a["type"], a.get("piece_id")) for a in state.get("safe_actions", [])]


# ---- A. 求解器状态数核对 ----------------------------------------------------

def new_planner_counts(order: Dict[str, Any]) -> Dict[str, int]:
    specs = {
        p["piece_id"]: PieceSpec(
            p["piece_id"],
            frozenset(p["compatible_dyes"]),
            tuple(normalize_tank(g) for g in p["outcome_groups"]),
        )
        for p in order["pieces"]
    }
    pl = Planner(specs)
    tank = normalize_tank(order["initial_tank"])
    remaining = frozenset(p["piece_id"] for p in order["pieces"])
    pl.safe_actions(tank, order["water_changes"], remaining)
    return pl.stats()


def legacy_multiset_state_counts(order: Dict[str, Any]) -> Tuple[int, int]:
    """独立复刻修复前的精确多重集求解器（状态键含每种染料的数量）。

    仅用于对照测量，不参与服务运行；算法与 archived app/planner.py 一致：
    两个互相递归的记忆化函数，槽态是排序多重集元组。
    """
    pieces = {
        p["piece_id"]: PieceSpec(
            p["piece_id"],
            frozenset(p["compatible_dyes"]),
            tuple(normalize_tank(g) for g in p["outcome_groups"]),
        )
        for p in order["pieces"]
    }
    memo_safe: Dict[tuple, tuple] = {}
    memo_solv: Dict[tuple, bool] = {}

    def solvable(tank: Tuple[str, ...], quota: int, remaining: frozenset) -> bool:
        key = (tank, quota, remaining)
        if key in memo_solv:
            return memo_solv[key]
        if not remaining:
            memo_solv[key] = True
            return True
        memo_solv[key] = bool(safe_actions(tank, quota, remaining))
        return memo_solv[key]

    def safe_actions(tank: Tuple[str, ...], quota: int,
                     remaining: frozenset) -> tuple:
        key = (tank, quota, remaining)
        if key in memo_safe:
            return memo_safe[key]
        actions: list = []
        for pid in sorted(remaining):
            piece = pieces[pid]
            if any(dye not in piece.compatible for dye in tank):
                continue
            ok = True
            for group in piece.groups:
                nxt = tuple(sorted(tank + group))
                if not solvable(nxt, quota, remaining - {pid}):
                    ok = False
                    break
            if ok:
                actions.append(("wash", pid))
        if tank and quota > 0 and solvable((), quota - 1, remaining):
            actions.append(("change", None))
        memo_safe[key] = tuple(actions)
        return memo_safe[key]

    safe_actions(normalize_tank(order["initial_tank"]),
                 order["water_changes"],
                 frozenset(p["piece_id"] for p in order["pieces"]))
    return len(memo_safe), len(memo_solv)


def part_a_planner() -> bool:
    print("\n[A] 求解器：同种异量的搜索状态数")
    ok = True
    for label, pair in (("三布带换水单", PAIR), ("五布数量膨胀单", INFLATE_PAIR)):
        print(f"\n  --- 场景：{label} ---")
        new_small = new_planner_counts(pair["small"])
        new_large = new_planner_counts(pair["large"])
        old_small = legacy_multiset_state_counts(pair["small"])
        old_large = legacy_multiset_state_counts(pair["large"])

        print(f"  修复后（按染料种类规划，私有有界备忘）:")
        print(f"    少量单 small: computed_states={new_small['computed_states']} "
              f"memo_size={new_small['memo_size']} maxsize={new_small['memo_maxsize']}")
        print(f"    多量单 large: computed_states={new_large['computed_states']} "
              f"memo_size={new_large['memo_size']} maxsize={new_large['memo_maxsize']}")
        print(f"  修复前对照（精确数量多重集状态）:")
        print(f"    少量单 small: safe_states={old_small[0]} solvable_states={old_small[1]}")
        print(f"    多量单 large: safe_states={old_large[0]} solvable_states={old_large[1]}")

        if new_small["computed_states"] != new_large["computed_states"]:
            print(f"  ✗ 失败：种类不变但搜索状态数不同 "
                  f"({new_small['computed_states']} vs {new_large['computed_states']})")
            ok = False
        else:
            print(f"  ✓ 修复后两单从头求解状态数相同：{new_small['computed_states']}")
        if old_large[0] <= old_small[0]:
            print("  ! 对照模型未复现数量膨胀（场景可能不够敏感）")
        else:
            print(f"  ✓ 旧算法确实随数量膨胀：safe 状态 {old_small[0]} → {old_large[0]} "
                  f"（+{old_large[0] - old_small[0]}），新算法保持不变")
    return ok


# ---- B. HTTP 实测 -----------------------------------------------------------

def part_b_http() -> bool:
    print(f"\n[B] HTTP 实测（服务 {BASE}）")
    ok = True

    status, body = call("GET", "/healthz")
    if status != 200 or body.get("status") != "ok":
        print(f"  ✗ 服务不可用：GET /healthz -> {status} {body}")
        print("    请先启动：docker compose up --build  或  "
              ".venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000")
        return False
    print(f"  ✓ /healthz -> {body}")

    for path in ("/docs", "/openapi.json"):
        status, body = call("GET", path)
        if status != 200:
            print(f"  ✗ {path} 不可访问：{status}")
            ok = False
        else:
            if path == "/openapi.json":
                paths = sorted(body.get("paths", {}).keys())
                print(f"  ✓ {path} 可访问，接口：{paths}")
            else:
                print(f"  ✓ {path}（Swagger UI）可访问，可在浏览器打开 {BASE}/docs 演示")

    # B1. 同种异量两单 + 反复查单
    order_ids: Dict[str, str] = {}
    first_sig: Dict[str, List[Tuple[str, str | None]]] = {}
    for key in ("small", "large"):
        status, state = call("POST", "/orders", PAIR[key])
        if status != 201:
            print(f"  ✗ 创建 {key} 单失败：{status} {state}")
            return False
        oid = state["order_id"]
        order_ids[key] = oid
        first_sig[key] = signature(state)
        p1 = next(p for p in state["pieces"] if p["piece_id"] == "p1")
        print(f"\n  · {key} 单 {oid}")
        print(f"    初始槽实际数量 tank_dyes={state['tank_dyes']}")
        print(f"    p1 预填组实际数量={p1['outcome_groups']}")
        print(f"    首份清单={first_sig[key]}")

    if first_sig["small"] != first_sig["large"]:
        print(f"  ✗ 两单清单形状不一致：{first_sig['small']} vs {first_sig['large']}")
        ok = False
    else:
        print(f"  ✓ 同种异量两单清单形状一致：{first_sig['small']}")

    for key in ("small", "large"):
        oid = order_ids[key]
        timings: List[float] = []
        events_len = None
        for i in range(REPEAT_GETS):
            t0 = time.perf_counter()
            status, st = call("GET", f"/orders/{oid}")
            timings.append((time.perf_counter() - t0) * 1000)
            if status != 200:
                print(f"  ✗ 第 {i + 1} 次查单失败：{status} {st}")
                return False
            if signature(st) != first_sig[key]:
                print(f"  ✗ {key} 第 {i + 1} 次查单清单发生变化：{signature(st)}")
                ok = False
                break
            if events_len is None:
                events_len = len(st["events"])
            elif len(st["events"]) != events_len:
                print(f"  ✗ {key} 反复查单导致事件流增长")
                ok = False
        print(f"  ✓ {key} 单连续 {REPEAT_GETS} 次 GET 清单稳定、事件数={events_len}；"
              f"耗时 min={min(timings):.2f}ms avg={sum(timings)/len(timings):.2f}ms "
              f"max={max(timings):.2f}ms")

    # B2. 错量回报拒收 + 一切照旧
    print("\n  —— 错量回报核对（专用单：p1 预填组恰为 [\"A\",\"A\"]）——")
    status, state = call("POST", "/orders", QUANTITY_ORDER)
    if status != 201:
        print(f"  ✗ 创建错量核对单失败：{status} {state}")
        return False
    qid = state["order_id"]
    status, state = call("POST", f"/orders/{qid}/wash", {"piece_id": "p1"})
    if status != 200 or state["status"] != "awaiting_report":
        print(f"  ✗ 开洗失败：{status} {state}")
        return False
    print(f"  ✓ 开洗 p1 入槽，状态={state['status']}（暂停，等待回报）")

    _, before = call("GET", f"/orders/{qid}")
    events_before = json.dumps(before["events"], ensure_ascii=False, sort_keys=True)
    bad_reports = [
        (["A"], "少一个 A（数量 1 vs 预填 2）"),
        (["A", "A", "A"], "多一个 A（数量 3 vs 预填 2）"),
        (["B", "B"], "错种 B（预填只有 A）"),
        ([], "空组（预填非空）"),
        (["A", "B"], "逐种数量均不符"),
    ]
    for added, label in bad_reports:
        status, body = call("POST", f"/orders/{qid}/report",
                            {"piece_id": "p1", "added_dyes": added})
        detail = body.get("detail") if isinstance(body, dict) else body
        print(f"    回报 {added!r:>14}（{label}）-> HTTP {status}")
        if status != 422:
            print(f"      ✗ 期望 422 拒收，实际 {status}：{body}")
            ok = False
            continue
        _, after = call("GET", f"/orders/{qid}")
        events_after = json.dumps(after["events"], ensure_ascii=False, sort_keys=True)
        unchanged = (
            after["status"] == "awaiting_report"
            and after["pending_piece"] == "p1"
            and after["tank_dyes"] == []
            and after["water_changes_left"] == 0
            and events_after == events_before
        )
        print(f"      拒收理由：{detail}")
        print(f"      拒收后核对：status={after['status']} pending={after['pending_piece']} "
              f"tank={after['tank_dyes']} events={len(after['events'])} -> "
              f"{'槽况/进度/流水均照旧 ✓' if unchanged else '✗ 状态被改动！'}")
        if not unchanged:
            ok = False

    # B3. 正确数量回报入账
    status, done = call("POST", f"/orders/{qid}/report",
                        {"piece_id": "p1", "added_dyes": ["A", "A"]})
    if status != 200:
        print(f"  ✗ 正确数量回报被拒：{status} {done}")
        ok = False
    else:
        last_event = done["events"][-1]
        print(f"  ✓ 正确回报 ['A','A'] 入账 -> status={done['status']} "
              f"tank_dyes={done['tank_dyes']}")
        print(f"    末条流水 kind={last_event['kind']} detail={json.dumps(last_event['detail'], ensure_ascii=False)}")
        if done["status"] != "done" or done["tank_dyes"] != ["A", "A"]:
            ok = False

    return ok


def main() -> int:
    print("=" * 72)
    print("续洗规划修复核对：同种异量 / 反复查单 / 错量回报")
    print("=" * 72)
    a_ok = part_a_planner()
    b_ok = part_b_http()
    print("\n" + "=" * 72)
    if a_ok and b_ok:
        print("结论：全部核对通过 ✓")
        print("可在浏览器打开 %s/docs 按 README 第 56-63 行的步骤手工演示。" % BASE)
        return 0
    print("结论：存在未通过的核对项 ✗（见上）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
