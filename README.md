# 旧染布续洗服务（FastAPI + SQLite）

逐块漂洗旧染布的续洗调度服务。开单时记录槽内已有染料和可换水次数（全单最多
8 块布、3 种染料）；每块布预填**可接触的染料**与**出槽可能新增的各组染料**。
服务只列出"当下能做、且无论出槽结果如何都能按实测调整并在额度内洗完"的动作；
布入槽后暂停一切操作，收到与某预填组一致的回报后才继续。未洗完且无路可走时
提示停洗；所有被拒收的请求都在事务内回滚，原进度不变。

## 规则与实现对应

| 业务规则 | 实现 |
| --- | --- |
| 全单 ≤ 8 块布、≤ 3 种染料 | `app/schemas.py` Pydantic 校验（422） |
| 槽里有某布不能接触的染料就不能洗它 | `app/planner.py` 候选动作先查槽内染料**种类**是否都在 `compatible_dyes` 内 |
| 只有有残留才可换水，清空残留并扣一次额度 | `POST /orders/{id}/change`，空槽/零额度拒收 |
| 清单只列保证在额度内洗完的动作 | AND-OR 规划：动作由我方选（OR），出槽结果由环境选（AND，所有预填组分支出的状态都必须可解），实例私有有界 LRU 记忆化递归 |
| 规划状态不受染料数量影响 | 规划状态只取槽内染料**种类集合**（数量不参与可做性判定）；只改预填组数量、种类不变时，从头求解的搜索状态数与清单完全不变 |
| 规划数据不跨请求积攒 | 备忘是每个 `Planner` 实例私有的固定上限 LRU（`MEMO_MAXSIZE=4096`），请求结束随 Planner 回收；旧版类级无界 `lru_cache` 把 `self` 计入键、逐请求泄漏的问题已修复 |
| 开洗和换水都按当前清单办 | 接口内实时重算 `safe_actions`，不在清单内一律 422 且回滚 |
| 布入槽后暂停，收到回报才继续 | 订单状态 `active → awaiting_report → active/done`，暂停期 wash/change 返回 409 |
| 回报须逐种数量匹配预填的某一组 | 排序多重集（重复染料名即数量）比较 `matches_any_group`；多一个/少一个/错种均 422，拒收时槽况、进度、events 流水全部不变 |
| 查单保留实际染料数量 | `tank_dyes` 与 `pieces[].outcome_groups` 都是带重复项的排序数组，数量原样存取（SQLite JSON 多重集） |
| 未洗完且无路可走提示停洗 | `blocked_reason` 返回"停洗"提示，`safe_actions` 为空 |
| 拒收请求保留原进度 | 每个写接口一个 SQLite 事务，异常即 rollback；另有 `events` 表留痕 |

## 目录结构

```
app/
  planner.py   # 纯函数求解器：种类抽象状态 + 可解性 + 安全动作清单（实例私有有界记忆化）
  db.py        # SQLite 连接、建表、事务与事件日志
  schemas.py   # 请求模型与开单校验
  main.py      # FastAPI 路由与状态组装
tests/         # pytest：求解器单测 + 接口端到端测试（含修复回归 tests/test_continuation_fix.py）
scripts/demo.py        # 仅用标准库的演示脚本（同一块布的两种出槽结果各跑一单）
scripts/verify_fix.py  # 修复核对：同种异量状态数对比、反复查单计时、错量回报拒收实测
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务：http://localhost:8000
# 交互文档（Swagger UI）：http://localhost:8000/docs
```

SQLite 数据文件位于容器内 `/data/dye.db`，通过命名卷 `dye-data` 持久化。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv --without-pip && .venv/bin/python get-pip.py   # 若本机缺 pip
.venv/bin/pip install -r requirements.txt
DYE_DB_PATH=./dye.db .venv/bin/uvicorn app.main:app --reload
.venv/bin/pytest -q
.venv/bin/python scripts/demo.py     # 需先启动服务
```

## 在 /docs 试同一块布的不同出槽结果

1. `POST /orders` 开单，给某块布填多个 `outcome_groups`，例如 `[[], ["A"]]`；
2. 复制返回的 `order_id`，`POST /orders/{id}/wash` 让该布入槽；
3. `POST /orders/{id}/report` 分别用 `{"added_dyes": []}` 和
   `{"added_dyes": ["A"]}` 试验——同一入槽动作的两种实测结果；
4. 想反复对比就用同一份开单 body 调多次 `POST /orders`（每单独立进度），
   或直接运行 `scripts/demo.py`，它会自动建两单分别回报两种结果。

## 续洗规划修复与核对（同种异量 / 反复查单 / 错量回报）

旧实现有两个互相叠加的规划缺陷：

1. **规划状态按染料精确数量（多重集）展开**：只把预填组里的染料数量改大
   （种类不变），槽内累计数量向量变多，求解器会多算许多槽况；
2. **记忆化缓存挂在类上且无界**：`@lru_cache(maxsize=None)` 装饰方法时缓存
   由所有 `Planner` 实例共享，且缓存键含 `self`——每次查询都新建 Planner，
   每条查询都会在进程内永久留下一组条目（实例被缓存键钉住，GC 也不回收），
   同一张单反复查单会持续积攒规划数据。

修复方式：

- 规划状态改为槽内**染料种类集合** `frozenset[str]`（所有规划判定只依赖种类，
  数量只用于查单展示与回报逐种匹配）；
- 备忘改为每个 `Planner` 实例私有的 `OrderedDict` LRU，条目上限固定
  `MEMO_MAXSIZE = 4096`，请求结束 Planner 即回收；
- 回报仍按排序多重集逐种数量匹配某个预填组（`matches_any_group`），
  错量/错种 422 且事务回滚、不写流水。

一键实测（先启动服务，Docker 或本地 uvicorn 均可）：

```bash
docker compose up --build          # 或：.venv/bin/uvicorn app.main:app --port 8000
.venv/bin/python scripts/verify_fix.py
pytest -q                          # 23 个测试全部通过（含 9 个修复回归用例）
```

`scripts/verify_fix.py` 会自动完成并断言（以下数字为本次实测）：

- 两组"同种异量"开单，每组对应预填组的染料种类完全相同、只改数量：
  - 三布带换水单（线上演示同构）：修复后两单从头求解的 `computed_states`
    都是 **40**，清单均为 `[wash p2, change]`；脚本内独立复刻的修复前
    精确多重集算法对照为 safe 状态 **35 → 38**、solvable 状态 **47 → 56**；
  - 五布单染料数量膨胀单（各布非空组数量 1 vs 2/3/5/7/11）：修复后两单
    都是 **63**；旧算法对照为 safe 状态 **106 → 201**、solvable **111 → 223**
    （与从 git 归档取出的旧 `app/planner.py` 在独立进程中实测一致）；
- 两单各连续 `GET /orders/{id}` 30 次，清单与事件数稳定，单次查询约 3 ms；
  另对运行中的服务连续 5000+ 次查单采样进程 RSS 基本持平（约 53 MB），
  修复前则是每个新 Planner 向类级无界缓存追加约 35 条且 GC 不回收；
- 对预填组恰为 `["A","A"]` 的单分别回报 `["A"]`、`["A","A","A"]`、
  `["B","B"]`、`[]`、`["A","B"]`，全部 422；每次拒收后槽况、
  `status/pending_piece`、`events` 与拒收前逐字节一致；
- 正确回报 `["A","A"]` 入账后订单 `done`、`tank_dyes == ["A","A"]`，
  末条 `report` 流水记录实际数量；
- `/docs`（Swagger UI 标题"旧染布续洗服务 - Swagger UI"）与
  `/openapi.json` 可访问；脚本输出 `结论：全部核对通过 ✓`，退出码 0。

回归测试见 `tests/test_continuation_fix.py`，其中包括：状态数不变性、
备忘固定上限与淘汰后结果一致、缓存不跨实例/类共享、查单数量保留、
错量拒收三不变、HTTP 同种异量清单同形、以及 20 次查单后 `WeakSet`
中无存活 Planner 实例。

## API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `POST /orders` | 开单，返回完整状态与首份安全动作清单 |
| `GET /orders/{id}` | 查看进度、槽内染料、剩余额度、清单、停洗原因、事件流 |
| `POST /orders/{id}/wash` | 按清单开洗某布，入槽后进入 `awaiting_report` 暂停 |
| `POST /orders/{id}/report` | 回报出槽结果，须匹配预填组；新增染料累加进槽 |
| `POST /orders/{id}/change` | 按清单换水：清残留、扣额度 |
| `GET /healthz` | 健康检查 |

### 开单示例

```json
{
  "initial_tank": {"B": 1},
  "water_changes": 1,
  "pieces": [
    {"piece_id": "p1", "compatible_dyes": ["A"], "outcome_groups": [[], ["A"]]},
    {"piece_id": "p2", "compatible_dyes": ["A"], "outcome_groups": [[]]}
  ]
}
```

状态说明：`status` 为 `active` / `awaiting_report` / `done`；
`safe_actions` 中 `wash` 动作附带 `possible_outcomes`（该布全部预填组），
`blocked_reason` 非空时表示暂停原因或停洗提示。
