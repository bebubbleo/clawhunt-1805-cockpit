#!/usr/bin/env python3
"""Unittest suite for the 1805 demo. Run: python3 -m unittest -v"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

import app as app_module
import generate_data
import validate_sql

PHONE_RE = re.compile(r"1[3-9]\d{9}")
PII_MARKERS = ["合成候选人", "contact_name", "contact_phone", "candidate_ref"]


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "app.db")
        self.server = app_module.make_server("127.0.0.1", 0, self.db)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        data = None
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def get_json(self, path):
        status, text = self.request("GET", path)
        return status, json.loads(text)

    def assert_no_pii(self, text: str):
        self.assertIsNone(PHONE_RE.search(text), "phone-like string leaked")
        for marker in PII_MARKERS:
            self.assertNotIn(marker, text)


class TestDataAndMetrics(ServerCase):
    def test_seed_at_least_10000_events_all_types(self):
        conn = sqlite3.connect(self.db)
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        types = {r[0] for r in conn.execute("SELECT DISTINCT event_type FROM events")}
        dims = conn.execute(
            "SELECT COUNT(DISTINCT channel), COUNT(DISTINCT city),"
            " COUNT(DISTINCT site), COUNT(DISTINCT event_date) FROM events").fetchone()
        conn.close()
        self.assertGreaterEqual(total, 10000)
        self.assertEqual(types, set(generate_data.EVENT_TYPES))
        self.assertTrue(all(d >= 4 for d in dims), dims)

    def test_seed_is_deterministic(self):
        counts = []
        for _ in range(2):
            conn = sqlite3.connect(":memory:")
            generate_data.create_schema(conn)
            counts.append(dict(generate_data.seed(conn, 42, 4000)))
            conn.close()
        self.assertEqual(counts[0], counts[1])
        self.assertGreaterEqual(sum(counts[0].values()), 10000)

    def test_metrics_shape_rates_and_funnel(self):
        status, data = self.get_json("/api/v1/metrics")
        self.assertEqual(status, 200)
        m = data["metrics"]
        for key in ("leads", "ai_reception_rate", "registration_complete_rate",
                    "ai_first_response_ms", "appointment_show_rate",
                    "transfer_rate", "hires"):
            self.assertIn(key, m)
        for rate in ("ai_reception_rate", "registration_complete_rate",
                     "appointment_show_rate", "transfer_rate"):
            self.assertTrue(0 <= m[rate] <= 1, rate)
        self.assertGreater(m["ai_first_response_ms"]["p95"],
                           m["ai_first_response_ms"]["mean"])
        f = data["funnel"]
        stages = [f["leads"], f["registrations_completed"], f["appointments"],
                  f["shows"], f["hires"]]
        self.assertEqual(stages, sorted(stages, reverse=True))

    def test_filters_narrow_results(self):
        _, total = self.get_json("/api/v1/metrics")
        q = urllib.parse.quote
        _, by_channel = self.get_json(f"/api/v1/metrics?channel={q('抖音')}")
        _, by_city_date = self.get_json(
            f"/api/v1/metrics?city={q('深圳')}&date_from=2026-12-03&date_to=2026-12-05")
        _, by_site = self.get_json(f"/api/v1/metrics?site={q('上海-浦东站')}")
        for filtered in (by_channel, by_city_date, by_site):
            self.assertGreater(filtered["metrics"]["leads"], 0)
            self.assertLess(filtered["metrics"]["leads"], total["metrics"]["leads"])

    def test_no_pii_in_any_aggregate_response(self):
        q = urllib.parse.quote
        paths = [
            "/api/v1/metrics",
            f"/api/v1/metrics?channel={q('抖音')}&city={q('深圳')}",
            "/api/v1/dashboard/summary",
            "/",
            f"/?channel={q('快手')}",
            "/api/v1/export/metrics.csv?exported_by=alice",
            # attempts to pull personal detail must not return any
            "/api/v1/metrics?include=name,phone",
            "/api/v1/metrics?fields=contact_phone",
            "/api/v1/metrics?detail=1",
            "/api/v1/metrics?phone=13800000001",
        ]
        for path in paths:
            _status, text = self.request("GET", path)
            self.assert_no_pii(text)
            self.assertNotIn("13800000001", text)

    def test_error_body_shape(self):
        status, data = self.get_json("/api/v1/metrics?date_from=2026-13-40")
        self.assertEqual(status, 400)
        self.assertEqual(set(data), {"code", "message"})
        status, data = self.get_json("/api/v1/metrics?date_from=2026-12-10&date_to=2026-12-01")
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "INVALID_DATE_RANGE")
        status, data = self.get_json("/api/v1/nope")
        self.assertEqual(status, 404)
        self.assertEqual(set(data), {"code", "message"})

    def test_sql_validation_matches_api(self):
        for _label, filters in validate_sql.CASES:
            rows = validate_sql.compare(self.db, self.base, filters)
            for key, sql_v, api_v, ok in rows:
                self.assertTrue(ok, f"{key}: sql={sql_v} api={api_v} filters={filters}")

    def test_dashboard_page_sections(self):
        status, text = self.request("GET", "/")
        self.assertEqual(status, 200)
        for marker in ("进线", "AI 接待率", "报名完整率", "AI 首响 P95", "预约到面率",
                       "转人工率", "入职", "招聘漏斗", "完成报名", "渠道效果",
                       "站点名额缺口", "会话并发", "容量线", "AI 质检摘要",
                       "抽检数", "违规数", "知识缺口", "<svg", "<polyline"):
            self.assertIn(marker, text)

    def test_csv_watermark_and_export_log(self):
        status, text = self.request(
            "GET", "/api/v1/export/metrics.csv?exported_by=alice")
        self.assertEqual(status, 200)
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("# WATERMARK"), lines[0])
        self.assertIn("exported_by=alice", lines[0])
        self.assertIn("metric,value", lines)
        self.assert_no_pii(text)
        status, logs = self.get_json("/api/v1/export/logs")
        self.assertEqual(status, 200)
        self.assertEqual(len(logs["exports"]), 1)
        self.assertEqual(logs["exports"][0]["exported_by"], "alice")
        self.assertIn("WATERMARK", logs["exports"][0]["watermark"])


class TestConfigBackend(ServerCase):
    def publish(self, submitter="alice", reviewer="bob"):
        status, _ = self.request("POST", "/api/v1/config/submit",
                                 {"submitted_by": submitter})
        self.assertEqual(status, 200)
        return self.request("POST", "/api/v1/config/review",
                            {"reviewer": reviewer, "decision": "approve"})

    def test_admin_page_sections(self):
        status, text = self.request("GET", "/admin")
        self.assertEqual(status, 200)
        for marker in ("采集字段配置", "必填", "大模型可见", "保留期", "对话流程节点",
                       "政策知识库版本", "站点名额", "账号角色", "发布流程",
                       "版本历史", "一键回滚"):
            self.assertIn(marker, text)

    def test_field_crud_and_validation(self):
        status, _ = self.request("POST", "/api/v1/config/fields", {
            "key": "emergency_contact", "label": "紧急联系人", "required": False,
            "level": "L3", "llm_visible": False, "retention_days": 90})
        self.assertEqual(status, 201)
        status, _ = self.request("PUT", "/api/v1/config/fields/emergency_contact", {
            "label": "紧急联系人电话", "required": True, "level": "L3",
            "llm_visible": False, "retention_days": 60})
        self.assertEqual(status, 200)
        _, draft = self.get_json("/api/v1/config/draft")
        field = next(f for f in draft["config"]["fields"]
                     if f["key"] == "emergency_contact")
        self.assertEqual((field["label"], field["required"], field["retention_days"]),
                         ("紧急联系人电话", True, 60))
        status, err = self.request("POST", "/api/v1/config/fields", {
            "key": "Bad Key", "label": "x", "level": "L9", "retention_days": 1})
        self.assertEqual(status, 400)
        self.assertIn("code", json.loads(err))
        status, _ = self.request("DELETE", "/api/v1/config/fields/emergency_contact")
        self.assertEqual(status, 200)
        status, _ = self.request("DELETE", "/api/v1/config/fields/emergency_contact")
        self.assertEqual(status, 404)

    def test_flow_kb_site_role_crud(self):
        # flow node toggle + reorder
        status, _ = self.request("PUT", "/api/v1/config/flow-nodes/policy_qa",
                                 {"enabled": False, "order": 9})
        self.assertEqual(status, 200)
        # kb upload -> publish -> rollback
        status, text = self.request("POST", "/api/v1/config/kb", {
            "title": "政策 v3", "content": "合成政策 v3 内容", "created_by": "alice"})
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(text)["version"], 3)
        status, _ = self.request("POST", "/api/v1/config/kb/publish", {"version": 3})
        self.assertEqual(status, 200)
        _, draft = self.get_json("/api/v1/config/draft")
        self.assertEqual(draft["config"]["active_kb_version"], 3)
        status, _ = self.request("POST", "/api/v1/config/kb/rollback", {})
        self.assertEqual(status, 200)
        _, draft = self.get_json("/api/v1/config/draft")
        self.assertEqual(draft["config"]["active_kb_version"], 2)
        # site quota
        site = urllib.parse.quote("深圳-南山站")
        status, _ = self.request("PUT", f"/api/v1/config/sites/{site}",
                                 {"quota": 200})
        self.assertEqual(status, 200)
        # role crud
        status, _ = self.request("POST", "/api/v1/config/roles",
                                 {"username": "erin", "role": "operator", "enabled": True})
        self.assertEqual(status, 201)
        status, _ = self.request("DELETE", "/api/v1/config/roles/erin")
        self.assertEqual(status, 200)
        _, draft = self.get_json("/api/v1/config/draft")
        node = next(n for n in draft["config"]["flow_nodes"] if n["key"] == "policy_qa")
        self.assertEqual((node["enabled"], node["order"]), (False, 9))
        quota = next(s["quota"] for s in draft["config"]["sites"]
                     if s["site"] == "深圳-南山站")
        self.assertEqual(quota, 200)

    def test_publish_requires_second_reviewer(self):
        self.request("PUT", "/api/v1/config/sites/" + urllib.parse.quote("杭州-西湖站"),
                     {"quota": 88})
        status, _ = self.request("POST", "/api/v1/config/submit",
                                 {"submitted_by": "alice"})
        self.assertEqual(status, 200)
        # edits locked while pending review
        status, err = self.request("POST", "/api/v1/config/roles",
                                   {"username": "erin", "role": "viewer"})
        self.assertEqual(status, 409)
        # same person cannot review own submission
        status, err = self.request("POST", "/api/v1/config/review",
                                   {"reviewer": "alice", "decision": "approve"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(err)["code"], "SAME_REVIEWER")
        # second person approves -> v2 published with the change
        status, text = self.request("POST", "/api/v1/config/review",
                                    {"reviewer": "bob", "decision": "approve"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["version"], 2)
        _, published = self.get_json("/api/v1/config/published")
        quota = next(s["quota"] for s in published["config"]["sites"]
                     if s["site"] == "杭州-西湖站")
        self.assertEqual(quota, 88)

    def test_reject_returns_to_draft(self):
        self.request("POST", "/api/v1/config/submit", {"submitted_by": "alice"})
        status, text = self.request("POST", "/api/v1/config/review",
                                    {"reviewer": "bob", "decision": "reject"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["status"], "draft")
        _, versions = self.get_json("/api/v1/config/versions")
        self.assertEqual(len(versions["versions"]), 1)

    def test_version_history_diff_and_rollback(self):
        self.request("PUT", "/api/v1/config/fields/city", {
            "label": "意向城市", "required": True, "level": "L1",
            "llm_visible": True, "retention_days": 180})
        status, _ = self.publish()
        self.assertEqual(status, 200)
        _, versions = self.get_json("/api/v1/config/versions")
        self.assertEqual([v["version_no"] for v in versions["versions"]], [1, 2])
        _, diff = self.get_json("/api/v1/config/diff?from=1&to=2")
        paths = {c["path"]: c for c in diff["changes"]}
        self.assertIn("fields[city].retention_days", paths)
        change = paths["fields[city].retention_days"]
        self.assertEqual((change["from"], change["to"]), (365, 180))
        # one-click rollback to v1 creates v3 with the old value
        status, text = self.request("POST", "/api/v1/config/rollback",
                                    {"version": 1, "operator": "alice"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["version"], 3)
        _, published = self.get_json("/api/v1/config/published")
        self.assertEqual(published["version"], 3)
        retention = next(f["retention_days"] for f in published["config"]["fields"]
                         if f["key"] == "city")
        self.assertEqual(retention, 365)
        status, _ = self.request("POST", "/api/v1/config/rollback",
                                 {"version": 99, "operator": "alice"})
        self.assertEqual(status, 404)

    def test_task1_export_contract_llm_forbidden(self):
        # add a hidden field and publish it, then check the contract
        self.request("POST", "/api/v1/config/fields", {
            "key": "bank_card", "label": "银行卡号", "required": False,
            "level": "L3", "llm_visible": False, "retention_days": 90})
        status, _ = self.publish()
        self.assertEqual(status, 200)
        status, export = self.get_json("/api/v1/config/export/task1")
        self.assertEqual(status, 200)
        for field in export["fields"]:
            if field["llm_visible"] is False:
                self.assertEqual(field["llm_access"], "forbidden", field)
                self.assertIs(field["send_to_llm"], False, field)
                self.assertIn("禁止送模型", field["handling"])
            else:
                self.assertEqual(field["llm_access"], "allowed", field)
                self.assertIs(field["send_to_llm"], True, field)
        hidden = {f["key"] for f in export["fields"] if not f["llm_visible"]}
        self.assertTrue({"name", "phone", "id_card", "bank_card"} <= hidden)
        # flow nodes exported enabled-only, in order
        orders = [n["order"] for n in export["flow_nodes"]]
        self.assertEqual(orders, sorted(orders))

    def test_viewer_cannot_mutate(self):
        status, err = self.request(
            "POST", "/api/v1/config/roles",
            {"username": "erin", "role": "viewer"}, headers={"X-User": "dave"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(err)["code"], "FORBIDDEN_ROLE")

    def test_openapi_document(self):
        status, spec = self.get_json("/openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        for path in ("/api/v1/metrics", "/api/v1/config/submit",
                     "/api/v1/config/review", "/api/v1/config/rollback",
                     "/api/v1/config/export/task1", "/api/v1/export/metrics.csv"):
            self.assertIn(path, spec["paths"])


if __name__ == "__main__":
    unittest.main()
