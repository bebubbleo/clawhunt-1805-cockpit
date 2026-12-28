# VERIFICATION — ClawHunt 1805 demo 真实运行记录

运行环境：2026-12-28，Python 3.12.3，本地 VM（无 Docker，见末尾说明）。
以下数字均为实际命令输出，未做估算。

## 1. 合成数据生成

命令：`python3 generate_data.py --db data/app.db`（固定种子 42，4000 名合成候选人）

```
db=data/app.db seed=42 candidates=4000
  lead: 4000
  ai_reception: 3679
  registration_complete: 2463
  first_response: 3679
  appointment: 1401
  show: 1032
  transfer_human: 459
  hire: 488
  TOTAL events: 17201
  qc_samples: 800
```

事件总量 17201 ≥ 10000；确定性由用例 `test_seed_is_deterministic`
（同种子两次生成计数完全相同）覆盖。

## 2. 单元测试

命令：`python3 -m unittest -v`，结果 **18 个用例全部通过**（`Ran 18 tests … OK`，
约 3.3 秒）。覆盖：事件量/类型/维度、种子确定性、指标形状与漏斗单调性、
渠道/城市/站点/日期筛选、响应体个人信息扫描（含 `?include=name,phone` 等
索要明细的参数）、错误体 `{code,message}`、SQL 与 API 一致性、驾驶舱与
配置后台页面区块、CSV 水印与导出记录、字段/流程/知识库/站点/角色 CRUD、
第二人复核（同人 403）、驳回、版本历史/差异/回滚、任务 1 导出契约
（`llm_visible=false` ⇒ `llm_access=forbidden`、`send_to_llm=false`）、
viewer 只读、OpenAPI 文档。

## 3. SQL 独立校验 vs API

命令：`python3 validate_sql.py --db data/app.db`，结果 `RESULT: ALL MATCH`。
4 组筛选（全量、渠道=抖音、城市=深圳+2026-12-03~10、站点=上海-浦东站）
下 7 指标（首响拆均值/P95 共 8 个数值）逐项一致。全量一组实际输出：

```
[all data] filters={}
  OK  leads: sql=4000 api=4000
  OK  ai_reception_rate: sql=0.91975 api=0.91975
  OK  registration_complete_rate: sql=0.61575 api=0.61575
  OK  ai_first_response_mean_ms: sql=2684.65 api=2684.65
  OK  ai_first_response_p95_ms: sql=5138 api=5138
  OK  appointment_show_rate: sql=0.736617 api=0.736617
  OK  transfer_rate: sql=0.124762 api=0.124762
  OK  hires: sql=488 api=488
```

其余三组同样全部 `OK`（抖音：进线 1165、入职 92；深圳+日期：进线 912、
入职 114；上海-浦东站：进线 826、入职 102）。

## 4. 真实服务冒烟

以全新临时库启动 `python3 app.py --port 18085`（首启自动生成数据），实际响应：

- `GET /healthz` → 200 `{"status": "ok", "events": 17201}`
- `GET /` → 200（驾驶舱，5921 字节）；`GET /admin` → 200（10903 字节）
- `GET /api/v1/metrics` → 200，进线 4000、AI 接待率 0.91975、
  首响均值 2684.65ms、P95 5138ms
- `GET /api/v1/dashboard/summary`、`/api/v1/config/export/task1`、
  `/openapi.json` → 均为 200
- 发布流程：alice 提交 → 200；alice 自行复核 →
  `403 {"code": "SAME_REVIEWER", …}`；bob 复核通过 →
  `200 {"status": "published", "version": 2}`
- `GET /api/v1/export/metrics.csv?exported_by=alice` → 200，首行为
  `# WATERMARK ClawHunt-1805 synthetic-demo exported_by=alice exported_at=…`，
  且 `GET /api/v1/export/logs` 能查到该条导出记录（row_count=13）

## 5. 未验证项

本机无 Docker，`Dockerfile` / `docker-compose.yml` 已提供但未在本机实际
构建运行；本地启动路径（`python3 app.py`）已按上文真实验证。
