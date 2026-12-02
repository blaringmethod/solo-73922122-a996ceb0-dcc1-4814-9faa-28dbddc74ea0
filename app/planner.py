"""续洗求解器（纯函数，不依赖数据库与 Web 框架）。

状态空间
--------
- 槽内残留染料：Counter 形式的多重集
- 剩余换水额度：非负整数
- 尚未洗的布：piece id 集合

动作
----
1. wash(p)  —— 洗布 p
   * 仅当槽内残留染料都是 p 可接触的染料；
   * p 出槽时会按其预填的某一组结果（多重集）向槽内新增染料，
     具体是哪一组由现场回报决定，服务端无法预知。
2. change   —— 换水
   * 仅当槽内有残留且还有额度；清空残留并扣一次额度。

"当下能做"的判定（保证无论结果如何都能在额度内洗完）
----------------------------------------------------
对每个候选动作，枚举其所有可能分支：
- wash 的分支是 p 的每一组预填结果；
- change 的分支只有一个（空槽）。
所有分支到达的新状态都必须仍然可解。这是一个 AND-OR 规划：
动作由我们选择（OR），结果由环境选择（AND，需全部分支可解）。
状态空间有限且每条路径都单调推进（待洗布减少或额度减少），
因此带记忆化的递归一定终止。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, FrozenSet, Iterable, Mapping, Tuple

# 染料多重集用排序后的元组表示，例如 ("A", "A", "B")
Tank = Tuple[str, ...]
Action = dict


def normalize_tank(dyes: Mapping[str, int] | Iterable[str]) -> Tank:
    """把 {"A": 2, "B": 1} 或 ["B", "A", "A"] 规范化为排序元组。"""
    if isinstance(dyes, Mapping):
        items: list[str] = []
        for name, count in dyes.items():
            if count < 0:
                raise ValueError(f"染料 {name} 数量不能为负")
            items.extend([name] * int(count))
    else:
        items = list(dyes)
    return tuple(sorted(items))


def add_groups(tank: Tank, group: Tank) -> Tank:
    """出槽新增染料累加到槽内（多重集相加）。"""
    return tuple(sorted(tank + group))


@dataclass(frozen=True)
class PieceSpec:
    piece_id: str
    # 该布可接触的染料集合
    compatible: FrozenSet[str]
    # 出槽可能新增的各组染料（每组是一个染料多重集，空元组表示不新增）
    groups: Tuple[Tank, ...]


class Planner:
    """给定订单的静态信息，回答某状态下哪些动作保证可洗完。"""

    def __init__(self, pieces: Dict[str, PieceSpec]):
        if not pieces:
            raise ValueError("订单至少要有一块布")
        self.pieces = dict(pieces)

    # ---- 可解性（记忆化） -------------------------------------------------

    @lru_cache(maxsize=None)
    def is_solvable(self, tank: Tank, quota: int, remaining: FrozenSet[str]) -> bool:
        if not remaining:
            return True  # 全部洗完
        if self.safe_actions(tank, quota, remaining):
            return True
        return False

    # ---- 安全动作清单 -----------------------------------------------------

    @lru_cache(maxsize=None)
    def safe_actions(self, tank: Tank, quota: int,
                     remaining: FrozenSet[str]) -> Tuple[Action, ...]:
        actions: list[Action] = []

        # 动作一：洗某块布
        for pid in sorted(remaining):
            piece = self.pieces[pid]
            # 槽里若有该布不能接触的染料，就不能洗它
            if any(dye not in piece.compatible for dye in tank):
                continue
            # 每一组预填结果都必须导向可解状态（环境任选一组回报）
            branches_ok = True
            for group in piece.groups:
                nxt_tank = add_groups(tank, group)
                if not self.is_solvable(nxt_tank, quota, remaining - {pid}):
                    branches_ok = False
                    break
            if branches_ok:
                actions.append({
                    "type": "wash",
                    "piece_id": pid,
                    "possible_outcomes": [list(g) for g in piece.groups],
                })

        # 动作二：换水（有残留才可换水，清空残留并扣一次额度）
        if tank and quota > 0:
            if self.is_solvable((), quota - 1, remaining):
                actions.append({"type": "change"})

        return tuple(actions)


__all__ = ["Planner", "PieceSpec", "Tank", "normalize_tank", "add_groups"]
