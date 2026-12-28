# ClawHunt 1805：骑手招聘平台 4/5 — 管理驾驶舱与配置后台（竞标 demo）

Python 标准库实现（`http.server` + `sqlite3`），无第三方依赖。全部为合成数据，
指标接口只出汇总、不含任何个人明细。

## 启动

本地（Python 3.10+）：

```bash
cd ~/workspace/clawhunt-rider/1805
python3 generate_data.py --db data/app.db   # 生成合成数据（固定种子 42，可选，服务首启也会自动生成）
python3 app.py --port 8000                  # 打开 http://127.0.0.1:8000
```

Docker：

```bash
docker compose up --build    # 打开 http://127.0.0.1:8000，数据存于 volume
```

入口：`/` 驾驶舱 · `/admin` 配置后台 · `/api/v1/metrics` 指标 API ·
`/openapi.json` OpenAPI 文档 · `/healthz` 健康检查。

## 测试与校验（一条命令）

```bash
python3 -m unittest -v        # 全部用例
python3 validate_sql.py --db data/app.db   # 独立 SQL 与 API 指标逐项对比
```

真实运行结果见 `VERIFICATION.md`。

## 功能对照

1. **合成数据**（`generate_data.py`，种子 42，4000 名合成候选人）：事件含进线、
   AI 接待、报名完成、首响耗时、预约、到面、转人工、入职 8 类，总量 ≥10000，
   带渠道/城市/站点/日期/小时维度；另有 800 条 AI 质检抽检样本。
   原始表含合成姓名/手机号，正是为了让用例扫描证明响应不泄漏。
2. **指标聚合 API** `GET /api/v1/metrics`（`/api/v1` 前缀，错误体 `{code,message}`）：
   7 核心指标——进线、AI 接待率（AI接待/进线）、报名完整率（报名完成/进线）、
   AI 首响均值与 P95（最近秩）、预约到面率（到面/预约）、转人工率（转人工/AI接待）、
   入职；支持 `channel/city/site/date_from/date_to` 筛选。未知参数（含索要个人
   明细的参数）一律 400 且不回显参数值；用例扫描响应体断言无手机号/姓名。
3. **SQL 校验**（`validate_sql.py`）：独立 SQL（逐类型 `COUNT(*)`、`AVG`、
   `ORDER BY … LIMIT 1 OFFSET` 取 P95）与真实 HTTP API 在 4 组筛选下逐项对比。
4. **驾驶舱** `/`：服务端渲染 + 内联 SVG/CSS。KPI 卡、招聘漏斗
   （进线→完成报名→预约→到面→入职）、渠道效果表、站点名额缺口、
   会话并发曲线（日均/小时，对照 30/小时容量线）、AI 质检摘要
   （抽检数/违规数/知识缺口 TOP），可按渠道/城市/站点/日期筛选。
5. **配置后台** `/admin` + `/api/v1/config/*`：采集字段（必填/选填、分级 L1–L3、
   大模型是否可见、保留期）、对话流程节点开关与顺序、政策知识库版本
   （上传/设为当前/回滚上一版）、站点名额、账号角色，均为简化 CRUD（改草稿）。
6. **发布流程**：草稿 → 提交复核 → 第二人复核（提交人与复核人相同返回
   `403 SAME_REVIEWER`，待复核期间草稿锁定）→ 发布；版本历史、任意两版差异
   对比（`GET /api/v1/config/diff?from=&to=`）、一键回滚（生成新发布版本）。
   导出给任务 1 的配置 `GET /api/v1/config/export/task1` 中，
   「大模型可见=否」字段标记 `llm_access=forbidden`、`send_to_llm=false`
   及「禁止送模型」处理说明（契约测试覆盖）。
7. **导出 CSV** `GET /api/v1/export/metrics.csv`：首行为水印行
   （导出人/时间/筛选条件），每次导出写入 `export_logs` 表，
   `GET /api/v1/export/logs` 可查。
8. **OpenAPI**：`openapi.json`（服务在 `/openapi.json` 提供）。

演示账号（角色配置内）：`alice` admin、`bob` reviewer、`carol` operator、
`dave` viewer。发布演示：alice 提交、bob 复核。带 `X-User: dave` 的写请求会被
简化 RBAC 拒绝（生产环境应接 SSO + 真实权限，本 demo 不含登录）。

## 文件

| 文件 | 说明 |
|---|---|
| `app.py` | 服务：驾驶舱/后台页面、指标与配置 API、发布流程、CSV 导出 |
| `generate_data.py` | 合成数据生成（固定种子） |
| `validate_sql.py` | 独立 SQL vs API 指标校验 |
| `test_app.py` | unittest 用例 |
| `openapi.json` | OpenAPI 3.0 文档 |
| `Dockerfile` / `docker-compose.yml` | 容器启动 |
| `VERIFICATION.md` | 真实运行验证记录 |

## 边界说明

demo 为单机 SQLite、简化角色校验、无登录与多租户；并发曲线为
「AI 接待事件按小时日均」的近似口径，容量线为常量 30/小时。
正式版需补：SSO/RBAC、审计日志、真实会话并发埋点、导出审批与脱敏策略。
