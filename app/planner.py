"""续洗求解器（纯函数，不依赖数据库与 Web 框架）。

状态抽象（修复要点一：数量不进入规划状态）
------------------------------------------
槽内染料在"规划"中只需要记录**出现了哪些染料种类**，不需要记录每种多少：

* 能不能洗某块布，只看槽内是否出现它 ``compatible`` 之外的染料种类
  （``any(dye not in piece.compatible for dye in tank)`` 对多重集和种类集等价）；
* 某组出槽结果对后续局面的影响，只是把该组的染料种类并入槽内种类集；
  组内数量再多，也不会改变任何后续动作的可做性；
* 换水一律清空整个槽。

因此规划状态取 ``Kinds = frozenset[染料名]``，状态图只取决于
"各组预填染料的种类"。只改预填组（或初始槽）里的染料数量、种类不变时，
从头求解访问的状态数与清单完全不变。

染料的**实际数量**仍然由 ``Tank``（排序多重集元组，如 ``("A", "A", "B")``）
完整携带：开单/查单的 JSON 视图保留重复项，出槽回报仍按逐种数量与某一
预填组做多重集相等匹配（见 :func:`matches_any_group` 与 ``app.main``）。

记忆化（修复要点二：留存数据有固定上限）
--------------------------------------
旧实现把 ``@lru_cache(maxsize=None)`` 直接装饰在方法上：缓存包装器定义在
类上、所有 Planner 实例共享，且缓存键把 ``self``（Planner 实例）也带进键里，
于是每来一个请求新建一个 Planner，就会在进程级无界缓存里永久留下一组条目
（缓存键持有实例，``del``/GC 也释放不了）。

现在每个 :class:`Planner` 持有**自己的**有界 LRU 备忘（上限固定为
``MEMO_MAXSIZE``，可用构造参数调整以便测试）：

* 一次请求内的递归共享备忘；
* 请求结束后 Planner 连同备忘一起被回收，进程里不存在跨订单、跨请求的
  无界规划数据；
* 即使直接在进程内复用 Planner，备忘条目数也绝不超过固定上限，超出按 LRU
  淘汰并重算（结果不变）。

动作
----
1. wash(p)  —— 洗布 p
   * 仅当槽内染料种类都是 p 可接触的；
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

from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, Mapping, Tuple

# 染料多重集用排序后的元组表示，例如 ("A", "A", "B")；数量信息完整保留。
Tank = Tuple[str, ...]
# 规划状态中的槽况：只保留染料种类集合（数量不影响规划结论）。
Kinds = FrozenSet[str]
Action = dict

# 单个 Planner 的备忘条目硬上限。合法开单域（<=8 块布、<=3 种染料、
# 额度 <=8）下种类状态至多 2^3=8、额度至多 9、待洗集合至多 2^8=256，
# 实际可达状态远小于此；上限保证任何情况下留存的规划数据都有固定边界。
MEMO_MAXSIZE = 4096


def normalize_tank(dyes: Mapping[str, int] | Iterable[str]) -> Tank:
    """把 {"A": 2, "B": 1} 或 ["B", "A", "A"] 规范化为排序元组（保留数量）。"""
    if isinstance(dyes, Mapping):
        items: list[str] = []
        for name, count in dyes.items():
            if count < 0:
                raise ValueError(f"染料 {name} 数量不能为负")
            items.extend([name] * int(count))
    else:
        items = list(dyes)
    return tuple(sorted(items))


def tank_kinds(tank: Tank | Iterable[str] | Mapping[str, int]) -> Kinds:
    """从带数量的多重集（或种类集合）提取染料种类集合。"""
    if isinstance(tank, Mapping):
        return frozenset(tank.keys())
    if isinstance(tank, (frozenset, set)):
        return frozenset(tank)
    return frozenset(tank)


def add_groups(tank: Tank, group: Tank) -> Tank:
    """出槽新增染料累加到槽内（多重集相加，数量保留）。"""
    return tuple(sorted(tank + group))


def matches_any_group(observed: Tank, groups: Iterable[Tank]) -> bool:
    """回报的实际染料多重集是否与某个预填组**逐种数量完全相同**。

    元组已排序且重复项代表数量，因此多重集相等即"每种染料数量逐一相等"；
    多一种、少一种或任一数量不符都返回 False（调用方据此拒收）。
    """
    return observed in tuple(groups)


@dataclass(frozen=True)
class PieceSpec:
    piece_id: str
    # 该布可接触的染料集合（种类）
    compatible: FrozenSet[str]
    # 出槽可能新增的各组染料（每组是一个染料多重集，空元组表示不新增；
    # 重复染料名表示数量，规划时只取种类，回报匹配时按数量逐种比对）
    groups: Tuple[Tank, ...]


class Planner:
    """给定订单的静态信息，回答某状态下哪些动作保证可洗完。

    备忘是实例私有的有界 LRU；不要在多个请求/订单间共享同一个 Planner
    （每个请求在 ``app.main`` 中新建即可，求解本身是纯函数且状态空间很小）。
    """

    def __init__(self, pieces: Dict[str, PieceSpec],
                 memo_maxsize: int = MEMO_MAXSIZE):
        if not pieces:
            raise ValueError("订单至少要有一块布")
        if memo_maxsize < 1:
            raise ValueError("memo_maxsize 必须为正整数")
        self.pieces = dict(pieces)
        self._memo_maxsize = int(memo_maxsize)
        # 键：(槽内染料种类, 剩余换水额度, 尚未洗的布 id 集合)
        # 值：(该状态的安全动作元组, 是否可解)
        self._memo: "OrderedDict[Tuple[Kinds, int, FrozenSet[str]], Tuple[Tuple[Action, ...], bool]]" = \
            OrderedDict()
        # 观测指标：实际展开（缓存未命中）的状态数与缓存命中数，
        # 供"同种异量搜索状态数相同"这类核对使用。
        self.computed_states = 0
        self.cache_hits = 0

    # ---- 观测与边界 -------------------------------------------------------

    def stats(self) -> Dict[str, int]:
        """返回本次 Planner 生命周期内的备忘规模与搜索计数。"""
        return {
            "memo_maxsize": self._memo_maxsize,
            "memo_size": len(self._memo),
            "computed_states": self.computed_states,
            "cache_hits": self.cache_hits,
        }

    def reset_stats(self) -> None:
        self.computed_states = 0
        self.cache_hits = 0

    def clear_cache(self) -> None:
        self._memo.clear()
        self.computed_states = 0
        self.cache_hits = 0

    # ---- 核心记忆化递归（规划状态只含染料种类） ----------------------------

    def _evaluate(self, kinds: Kinds, quota: int,
                  remaining: FrozenSet[str]) -> Tuple[Tuple[Action, ...], bool]:
        key = (kinds, quota, remaining)
        cached = self._memo.get(key)
        if cached is not None:
            self.cache_hits += 1
            self._memo.move_to_end(key)
            return cached

        self.computed_states += 1
        if not remaining:
            # 全部洗完：没有待办动作，天然可解（槽内残留不再影响任何人）。
            result: Tuple[Tuple[Action, ...], bool] = ((), True)
        else:
            actions = self._build_actions(kinds, quota, remaining)
            result = (actions, bool(actions))

        self._memo[key] = result
        self._memo.move_to_end(key)
        if len(self._memo) > self._memo_maxsize:
            # 固定上限：淘汰最久未用条目；被淘汰的状态下次需要时重算。
            self._memo.popitem(last=False)
        return result

    # ---- 安全动作清单 -----------------------------------------------------

    def _build_actions(self, kinds: Kinds, quota: int,
                       remaining: FrozenSet[str]) -> Tuple[Action, ...]:
        actions: list[Action] = []

        # 动作一：洗某块布
        for pid in sorted(remaining):
            piece = self.pieces[pid]
            # 槽里若有该布不能接触的染料**种类**，就不能洗它
            if any(dye not in piece.compatible for dye in kinds):
                continue
            # 每一组预填结果都必须导向可解状态（环境任选一组回报）。
            # 注意：分支状态只并入组内染料**种类**，数量不展开槽况。
            branches_ok = True
            for group in piece.groups:
                nxt_kinds = kinds | frozenset(group)
                _, solvable = self._evaluate(nxt_kinds, quota,
                                             remaining - {pid})
                if not solvable:
                    branches_ok = False
                    break
            if branches_ok:
                # 清单里仍带出每组的**实际数量**，供 /docs 与查单展示。
                actions.append({
                    "type": "wash",
                    "piece_id": pid,
                    "possible_outcomes": [list(g) for g in piece.groups],
                })

        # 动作二：换水（有残留种类才可换水，清空残留并扣一次额度）
        if kinds and quota > 0:
            _, solvable = self._evaluate(frozenset(), quota - 1, remaining)
            if solvable:
                actions.append({"type": "change"})

        return tuple(actions)

    # ---- 对外 API（接受带数量的槽内多重集，内部规范化为种类） --------------

    def safe_actions(self, tank: Tank | Iterable[str] | Mapping[str, int],
                     quota: int, remaining: FrozenSet[str]) -> Tuple[Action, ...]:
        kinds = tank_kinds(tank)
        return self._evaluate(kinds, quota, frozenset(remaining))[0]

    def is_solvable(self, tank: Tank | Iterable[str] | Mapping[str, int],
                    quota: int, remaining: FrozenSet[str]) -> bool:
        rem = frozenset(remaining)
        if not rem:
            return True  # 全部洗完
        kinds = tank_kinds(tank)
        return self._evaluate(kinds, quota, rem)[1]


__all__ = [
    "Planner",
    "PieceSpec",
    "Tank",
    "Kinds",
    "MEMO_MAXSIZE",
    "normalize_tank",
    "tank_kinds",
    "add_groups",
    "matches_any_group",
]
