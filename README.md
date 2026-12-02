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
| 槽里有某布不能接触的染料就不能洗它 | `app/planner.py` 候选动作先查槽内染料是否都在 `compatible_dyes` 内 |
| 只有有残留才可换水，清空残留并扣一次额度 | `POST /orders/{id}/change`，空槽/零额度拒收 |
| 清单只列保证在额度内洗完的动作 | AND-OR 规划：动作由我方选（OR），出槽结果由环境选（AND，所有预填组分支出的状态都必须可解），记忆化递归 |
| 开洗和换水都按当前清单办 | 接口内实时重算 `safe_actions`，不在清单内一律 422 且回滚 |
| 布入槽后暂停，收到回报才继续 | 订单状态 `active → awaiting_report → active/done`，暂停期 wash/change 返回 409 |
| 回报须与预填的某一组完全相同（多重集相等） | 排序元组比较；不匹配拒收，新增染料累加到槽内 |
| 未洗完且无路可走提示停洗 | `blocked_reason` 返回"停洗"提示，`safe_actions` 为空 |
| 拒收请求保留原进度 | 每个写接口一个 SQLite 事务，异常即 rollback；另有 `events` 表留痕 |

## 目录结构

```
app/
  planner.py   # 纯函数求解器：可解性 + 安全动作清单（带记忆化）
  db.py        # SQLite 连接、建表、事务与事件日志
  schemas.py   # 请求模型与开单校验
  main.py      # FastAPI 路由与状态组装
tests/         # pytest：求解器单测 + 接口端到端测试
scripts/demo.py  # 仅用标准库的演示脚本（同一块布的两种出槽结果各跑一单）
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
