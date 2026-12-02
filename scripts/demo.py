#!/usr/bin/env python3
"""续洗服务演示（仅用标准库，可直接 `python scripts/demo.py`）。

流程：
1. 开单：槽内已有染料 B，换水额度 1 次；两块布。
2. 按 safe_actions 清单执行换水/开洗。
3. 用同一份开单数据创建两单，分别回报同一块布的两种不同出槽结果，
   对应在 /docs 页面上手工试不同结果的玩法。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, status, state):
    print(f"\n== {title} [{status}] ==")
    if isinstance(state, dict) and "safe_actions" in state:
        print(json.dumps({
            "order_id": state["order_id"],
            "status": state["status"],
            "tank_dyes": state["tank_dyes"],
            "water_changes_left": state["water_changes_left"],
            "pending_piece": state["pending_piece"],
            "safe_actions": state["safe_actions"],
            "blocked_reason": state["blocked_reason"],
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(state, ensure_ascii=False, indent=2))


ORDER = {
    "initial_tank": {"B": 1},
    "water_changes": 1,
    "pieces": [
        {"piece_id": "p1", "compatible_dyes": ["A"],
         "outcome_groups": [[], ["A"]]},
        {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [[]]},
    ],
}


def run(outcome):
    status, state = call("POST", "/orders", ORDER)
    assert status == 201, state
    oid = state["order_id"]
    show(f"开单（计划回报 {outcome}）", status, state)

    # 清单驱动：有什么安全动作就做什么，直到 done 或无路可走
    while state["status"] != "done":
        if state["blocked_reason"]:
            print(">>", state["blocked_reason"])
            break
        actions = state["safe_actions"]
        if not actions:
            print(">> 无路可走，停洗")
            break
        first = actions[0]
        if first["type"] == "change":
            status, state = call("POST", f"/orders/{oid}/change")
            show("换水", status, state)
        elif first["type"] == "wash":
            pid = first["piece_id"]
            status, state = call("POST", f"/orders/{oid}/wash",
                                 {"piece_id": pid})
            show(f"开洗 {pid}（入槽暂停）", status, state)
            if state["status"] == "awaiting_report":
                # p1 用本次演示指定的出槽结果；其余布按其预填的第一组回报
                piece = next(p for p in state["pieces"]
                             if p["piece_id"] == pid)
                added = outcome if pid == "p1" else piece["outcome_groups"][0]
                status, state = call("POST", f"/orders/{oid}/report",
                                     {"piece_id": pid, "added_dyes": added})
                show(f"回报 {pid} 出槽结果 {added}", status, state)
                if status >= 400:
                    print(">> 回报被拒收，结束演示")
                    return state
    return state


def main():
    # 健康检查
    status, body = call("GET", "/healthz")
    if status != 200:
        print(f"服务不可达：{status} {body}", file=sys.stderr)
        sys.exit(1)
    print("healthz:", body)

    state_a = run([])       # p1 出槽不新增染料
    state_b = run(["A"])    # 同一块布 p1 的另一种出槽结果

    assert state_a["status"] == "done" and state_b["status"] == "done"
    print("\n两种出槽结果均在额度内洗完，演示完成。")


if __name__ == "__main__":
    main()
