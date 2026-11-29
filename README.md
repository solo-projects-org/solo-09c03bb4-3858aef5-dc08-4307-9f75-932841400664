# 离港日报提前关账试算服务

机场希望把离港日报的关账时间提前。统计员选取一天的历史报送记录做试算：录入**应报航班**
和各班的**状态修订**（修订号、原入仓 UTC 时刻、状态：准点 / 延误 / 取消），给定
**试算起点**与**复核时刻**，系统计算最早可以关账的时刻，并列出在关账时刻发生状态变更的航班。

## 业务口径

1. 任一时刻只认当时**已入仓**（`ingested_at <= 该时刻`）记录中的**最高修订号**；
   同一时刻入仓的记录作为一个批次一起纳入，批次内同样取最高修订号。
2. 复核时刻的有效状态即**复核结果**；复核时仍没有任何入仓记录的航班为**缺报**。
3. 从关账时刻到复核时刻（含两端），每班有效状态必须始终与复核结果一致；
   关账时刻本身也必须已有有效数据（首次入仓之前属于无数据，不能关账）。
4. 取所有满足条件时刻中的**最早者**为关账时刻；关账时刻不早于试算起点。
5. `changed_at_close` 列出恰好在关账时刻发生有效状态变更的航班。
6. 复核时仍有缺报：`close_at` 返回 `null`，并在 `missing_flights` 列出航班。
7. **一次试算只用同一已提交台账**：每次录入生成一个提交（commit，即台账快照）。
   试算可显式指定 `ledger_commit_id`；回填期间继续录入不会改变旧快照的试算结果。
8. **撤下与报送轮次**：航班改由别的机场起飞时，可按日报日期 + 航班号把它从本站
   应报名单撤下，撤下本身生成一个台账提交并返回提交号。撤下后查名单与试算都略过
   该班；用原登记接口重新纳入时**另起一轮报送**。
   - 重新纳入的本轮若复核时尚无任何入仓状态，该班计为**缺报**。
   - 修订号仍按原规则判重：同一航班同一报表日全局唯一，**跨轮次不重置**。
   - 修订按实际提交时刻的名单与所在轮次入账：提交时任一航班不在册，**整批退回**。
   - 按旧提交号重算时，还原**当时的名单**与每班**当时那一轮**已提交的修订；
     撤下期间的修订不进入任何快照。
   - 升级旧库时，既有登记与修订整体作为**第 1 轮**报送，无需人工迁移。

## 技术栈与目录

- FastAPI + SQLite（标准库 `sqlite3`，WAL 模式），无 ORM。
- 领域算法在 `app/domain.py`，是不依赖 Web/DB 的纯函数，便于单测。

```
app/
  domain.py     # 关账试算纯领域逻辑
  database.py   # SQLite 建表、旧库迁移（轮次）与访问
  schemas.py    # Pydantic 请求/响应模型（时间强制带时区）
  main.py       # FastAPI 路由
tests/          # pytest：领域单测 + API 集成测试（共 23 个用例）
scripts/
  demo.sh       # curl 全流程演示（含暂时对齐后又变动）
  demo_withdraw.sh  # curl 演示：撤下 / 重新纳入 / 旧提交号重算
  verify_demo.py    # 对运行中服务做断言复核（仅标准库）
  verify_withdraw.py# 撤下/重纳/旧版重算的断言复核（仅标准库）
Dockerfile
docker-compose.yml
```

## 启动

### Docker Compose（交付方式）

```bash
docker compose up --build -d
curl http://localhost:8000/health      # {"status":"ok"}
# 交互式文档：http://localhost:8000/docs
```

SQLite 数据持久化在 compose 卷 `airport-data`（容器内 `/data/airport.db`）。

### 本地虚拟环境（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
APP_DB_PATH=./data/airport.db .venv/bin/python -m uvicorn app.main:app --port 8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/flights` | 登记某日应报航班（幂等）；已撤下航班由此重新纳入并另起一轮，生成提交 |
| POST | `/api/flights/withdraw` | 按日报日期 + 航班号撤下，返回台账提交号 |
| GET  | `/api/flights?report_date=` | 查询当前在册应报航班（不含已撤下） |
| GET  | `/api/flights/rounds?report_date=` | 各班报送轮次历史（入册/撤下提交号） |
| POST | `/api/revisions` | 录入一批状态修订（整批校验，失败回滚），生成提交 |
| GET  | `/api/commits`、`/api/commits/{id}` | 台账提交（快照）列表/详情 |
| POST | `/api/trials` | 创建试算；可带 `ledger_commit_id` 固定台账快照 |
| GET  | `/api/trials`、`/api/trials/{id}` | 历史试算查询 |

所有时间字段必须是带时区的 ISO-8601（推荐 UTC，后缀 `Z`），状态可用中文
（准点/延误/取消）或英文枚举（`ON_TIME`/`DELAYED`/`CANCELLED`）。

### 撤下、重新纳入与旧版重算

```bash
# 撤下：航班改由别的机场起飞，返回台账提交号 commit_id
curl -X POST http://localhost:8000/api/flights/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"report_date": "2026-11-29", "flight_no": "CA2003"}'

# 撤下后 GET /api/flights 与试算均不含 CA2003；撤下期间给它报修订会整批退回（404）

# 重新纳入：走原登记接口，响应 reactivated 标注，另起一轮报送
curl -X POST http://localhost:8000/api/flights \
  -H 'Content-Type: application/json' \
  -d '{"report_date": "2026-11-29", "flight_nos": ["CA2003"]}'

# 本轮尚无入仓 -> 试算 close_at=null、missing_flights=["CA2003"]
# 轮次历史（第 1 轮 ended_commit_id 为撤下提交号，第 2 轮在册）
curl 'http://localhost:8000/api/flights/rounds?report_date=2026-11-29'

# 按旧提交号重算：用当时名单与每班当时那一轮已提交的修订
curl -X POST http://localhost:8000/api/trials \
  -H 'Content-Type: application/json' \
  -d '{"report_date": "2026-11-29",
       "trial_start": "2026-11-29T08:00:00Z",
       "review_at": "2026-11-29T12:00:00Z",
       "ledger_commit_id": 3}'
```

完整可试跑序列（自动提取各步提交号）与断言复核：

```bash
scripts/demo_withdraw.sh                          # 打印每步原始 JSON
python -I scripts/verify_withdraw.py              # 对结果做断言复核
```

### 能试出“暂时对齐后又变动”的请求

CA1001 在 08:30 已与复核结果（准点）一致，09:00 又变延误，10:00 才恢复准点——
因此它不能在 08:30 关账，最早稳定时刻被推迟到 10:00：

```bash
curl -X POST http://localhost:8000/api/flights -H 'Content-Type: application/json' -d '{
  "report_date": "2026-11-28",
  "flight_nos": ["CA1001", "CA1002", "CA1003"]
}'

curl -X POST http://localhost:8000/api/revisions -H 'Content-Type: application/json' -d '{
  "report_date": "2026-11-28",
  "revisions": [
    {"flight_no": "CA1001", "revision": 1, "ingested_at": "2026-11-28T08:30:00Z", "status": "准点"},
    {"flight_no": "CA1001", "revision": 2, "ingested_at": "2026-11-28T09:00:00Z", "status": "延误"},
    {"flight_no": "CA1001", "revision": 3, "ingested_at": "2026-11-28T10:00:00Z", "status": "准点"},
    {"flight_no": "CA1002", "revision": 1, "ingested_at": "2026-11-28T09:30:00Z", "status": "取消"},
    {"flight_no": "CA1002", "revision": 2, "ingested_at": "2026-11-28T11:00:00Z", "status": "延误"}
  ]
}'

# CA1003 尚未报送 → close_at=null，missing_flights=["CA1003"]
curl -X POST http://localhost:8000/api/trials -H 'Content-Type: application/json' -d '{
  "report_date": "2026-11-28",
  "trial_start": "2026-11-28T08:00:00Z",
  "review_at":    "2026-11-28T12:00:00Z"
}'
```

完整序列（含缺报、回填、同刻入仓取最高修订号、旧快照复算）见 `scripts/demo.sh`，
可直接对运行中的服务执行：

```bash
scripts/demo.sh                       # 打印每步原始 JSON
.venv/bin/python -I scripts/verify_demo.py   # 对结果做断言复核
```

## 自测

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

覆盖要点：

- 暂时对齐后又变动 → 关账时刻正确后推，且 `changed_at_close` 只含关账时刻变更的航班；
- 同一时刻入仓按最高修订号生效，不产生多余状态跳变；
- 高修订号先入仓、低修订号后入仓时，高修订号始终有效；
- 缺报 → `close_at=null` 且列出缺报航班；
- 试算起点前钳制、晚于复核的入仓不可见、跨零点窗口；
- 回填期间用旧 `ledger_commit_id` 复算结果不变；
- 修订号冲突 409、未登记/不在册航班 404、无时区时间/非法状态 422；
- 航班登记幂等、提交与历史试算可查询；
- 撤下后名单与试算略过该班、撤下期间修订整批退回、重复撤下 409；
- 重新纳入另起一轮、本轮无入仓计缺报、修订号跨轮仍判重；
- 旧提交号重算还原当时名单与当时轮次修订；旧库迁移后既有数据作为首轮报送。

## 已知限制 / 剩余工作

- 本开发环境未安装 Docker（且无 sudo 安装权限），Compose 文件与 Dockerfile 已做
  YAML/关键指令静态校验，实际 `docker compose up --build` 需在有 Docker 的机器上执行；
  本地以 uvicorn 等价启动并完成了含撤下/重纳/旧版重算的全流程自测。
- 当前为单实例 SQLite + WAL，写入靠 `busy_timeout` 串行化；如需多实例水平扩展，
  可将 `database.py` 替换为 Postgres 实现，领域层与 API 无需改动。
- 修订只做“同航班修订号全局唯一”校验，暂未校验修订号必须连续或入仓时刻单调；
  撤下期间入仓的修订会被接口拒绝，因此库内不会出现无轮次归属的修订。
- 撤下粒度为单个航班；如需一次撤下多班，可循环调用接口（每次各生成一个提交）。
