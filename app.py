#!/usr/bin/env python3
"""ClawHunt 1805 demo: rider-recruiting management cockpit + config backend.

Python standard library only (http.server + sqlite3).  Server-rendered
dashboard/admin pages with inline SVG/CSS charts; JSON API under /api/v1
with error bodies of the form {"code": ..., "message": ...}.

Privacy invariant: the metrics API, dashboard and CSV export return only
aggregates.  Personal fields that exist in the synthetic raw table are
never selected into any response, and parameters asking for them are
rejected (see tests, which scan response bodies for PII patterns).

Run:  python3 app.py [--host 127.0.0.1] [--port 8000] [--db data/app.db]
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import math
import os
import re
import sqlite3
import threading
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import generate_data

CAPACITY_PER_HOUR = 30  # AI concurrent-session capacity line on the dashboard
FILTER_KEYS = ("channel", "city", "site", "date_from", "date_to")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Default configuration (published as v1 on first boot)
# --------------------------------------------------------------------------

def default_config() -> dict:
    return {
        "fields": [
            {"key": "name", "label": "姓名", "required": True, "level": "L3",
             "llm_visible": False, "retention_days": 180},
            {"key": "phone", "label": "手机号", "required": True, "level": "L3",
             "llm_visible": False, "retention_days": 180},
            {"key": "id_card", "label": "身份证号", "required": False, "level": "L3",
             "llm_visible": False, "retention_days": 90},
            {"key": "city", "label": "意向城市", "required": True, "level": "L1",
             "llm_visible": True, "retention_days": 365},
            {"key": "vehicle", "label": "车辆类型", "required": True, "level": "L2",
             "llm_visible": True, "retention_days": 365},
            {"key": "experience", "label": "配送经验", "required": False, "level": "L1",
             "llm_visible": True, "retention_days": 365},
        ],
        "flow_nodes": [
            {"key": "greeting", "label": "开场与意向确认", "enabled": True, "order": 1},
            {"key": "collect_fields", "label": "采集报名字段", "enabled": True, "order": 2},
            {"key": "policy_qa", "label": "政策答疑", "enabled": True, "order": 3},
            {"key": "appointment", "label": "预约到面", "enabled": True, "order": 4},
            {"key": "transfer_human", "label": "转人工兜底", "enabled": True, "order": 5},
        ],
        "kb_versions": [
            {"version": 1, "title": "骑手政策知识库 v1", "status": "published",
             "created_by": "alice",
             "content": "合成政策：单价、排班、保险与站点规则以站点公告为准；禁止承诺保底收入。"},
            {"version": 2, "title": "骑手政策知识库 v2（草稿）", "status": "draft",
             "created_by": "alice",
             "content": "合成政策 v2：新增夜间补贴说明与车辆年检要求（待发布）。"},
        ],
        "active_kb_version": 1,
        "sites": [{"city": city, "site": site, "quota": quota}
                  for city, site, quota in generate_data.SITES],
        "roles": [
            {"username": "alice", "role": "admin", "enabled": True},
            {"username": "bob", "role": "reviewer", "enabled": True},
            {"username": "carol", "role": "operator", "enabled": True},
            {"username": "dave", "role": "viewer", "enabled": True},
        ],
    }


CONFIG_SCHEMA = """
CREATE TABLE IF NOT EXISTS config_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    draft_json TEXT NOT NULL,
    status TEXT NOT NULL,               -- draft | pending_review
    submitted_by TEXT,
    last_reviewer TEXT,
    last_decision TEXT
);
CREATE TABLE IF NOT EXISTS config_versions (
    id INTEGER PRIMARY KEY,
    version_no INTEGER NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    status TEXT NOT NULL,               -- published | superseded
    submitted_by TEXT,
    reviewed_by TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS export_logs (
    id INTEGER PRIMARY KEY,
    exported_by TEXT NOT NULL,
    filters_json TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    watermark TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str, seed_value: int = 42, candidates: int = 4000) -> dict:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        generate_data.create_schema(conn)
        conn.executescript(CONFIG_SCHEMA)
        events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if events == 0:
            generate_data.seed(conn, seed_value, candidates)
            events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if conn.execute("SELECT COUNT(*) FROM config_state").fetchone()[0] == 0:
            cfg = default_config()
            conn.execute(
                "INSERT INTO config_versions(version_no, config_json, status,"
                " submitted_by, reviewed_by, note, created_at) VALUES (1, ?,"
                " 'published', 'alice', 'bob', 'initial', ?)",
                (json.dumps(cfg, ensure_ascii=False), now_iso()))
            conn.execute(
                "INSERT INTO config_state(id, draft_json, status) VALUES (1, ?, 'draft')",
                (json.dumps(cfg, ensure_ascii=False),))
            conn.commit()
        return {"events": events}
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Metrics (aggregates only)
# --------------------------------------------------------------------------

def parse_filters(query: dict, allowed_extra: tuple = ()) -> dict:
    """Validate filter params. Unknown / personal-data params are rejected
    without echoing their values back."""
    allowed = set(FILTER_KEYS) | set(allowed_extra)
    for key in query:
        if key not in allowed:
            raise ApiError(400, "UNKNOWN_PARAMETER", f"unsupported parameter: {key}")
    filters = {k: (query.get(k, [None])[0] or None) for k in FILTER_KEYS}
    for k in ("date_from", "date_to"):
        if filters[k]:
            try:
                datetime.strptime(filters[k], "%Y-%m-%d")
            except ValueError:
                raise ApiError(400, "INVALID_DATE", f"{k} must be YYYY-MM-DD")
    if filters["date_from"] and filters["date_to"] and filters["date_from"] > filters["date_to"]:
        raise ApiError(400, "INVALID_DATE_RANGE", "date_from must be <= date_to")
    for k in ("channel", "city", "site"):
        if filters[k] and len(filters[k]) > 64:
            raise ApiError(400, "INVALID_FILTER", f"{k} is too long")
    return filters


def _where(filters: dict, date_col: str = "event_date") -> tuple[str, list]:
    clauses, params = [], []
    for key, col in (("channel", "channel"), ("city", "city"), ("site", "site")):
        if filters.get(key):
            clauses.append(f"{col} = ?")
            params.append(filters[key])
    if filters.get("date_from"):
        clauses.append(f"{date_col} >= ?")
        params.append(filters["date_from"])
    if filters.get("date_to"):
        clauses.append(f"{date_col} <= ?")
        params.append(filters["date_to"])
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _rate(num: int, den: int) -> float:
    return round(num / den, 6) if den else 0.0


def compute_metrics(conn: sqlite3.Connection, filters: dict) -> dict:
    """The 7 core metrics. Definitions (also in README/OpenAPI):
    leads 进线数; ai_reception_rate = AI接待/进线;
    registration_complete_rate = 报名完成/进线;
    ai_first_response_ms mean & P95 (nearest-rank) over first_response events;
    appointment_show_rate = 到面/预约; transfer_rate = 转人工/AI接待;
    hires 入职数."""
    where, params = _where(filters)
    row = conn.execute(
        "SELECT"
        " SUM(event_type='lead') AS leads,"
        " SUM(event_type='ai_reception') AS ai,"
        " SUM(event_type='registration_complete') AS completed,"
        " SUM(event_type='appointment') AS appointments,"
        " SUM(event_type='show') AS shows,"
        " SUM(event_type='transfer_human') AS transfers,"
        " SUM(event_type='hire') AS hires"
        f" FROM events{where}", params).fetchone()
    counts = {k: int(row[k] or 0) for k in row.keys()}

    fr_where, fr_params = _where(filters)
    fr_clause = "event_type='first_response' AND value_ms IS NOT NULL"
    sql = f"SELECT value_ms FROM events{fr_where}{' AND ' if fr_where else ' WHERE '}{fr_clause} ORDER BY value_ms"
    values = [r[0] for r in conn.execute(sql, fr_params).fetchall()]
    if values:
        mean_ms = round(sum(values) / len(values), 2)
        p95_ms = values[math.ceil(0.95 * len(values)) - 1]
    else:
        mean_ms, p95_ms = 0.0, 0

    return {
        "filters": filters,
        "metrics": {
            "leads": counts["leads"],
            "ai_receptions": counts["ai"],
            "ai_reception_rate": _rate(counts["ai"], counts["leads"]),
            "registrations_completed": counts["completed"],
            "registration_complete_rate": _rate(counts["completed"], counts["leads"]),
            "ai_first_response_ms": {"mean": mean_ms, "p95": p95_ms,
                                     "sample_count": len(values)},
            "appointments": counts["appointments"],
            "shows": counts["shows"],
            "appointment_show_rate": _rate(counts["shows"], counts["appointments"]),
            "transfers": counts["transfers"],
            "transfer_rate": _rate(counts["transfers"], counts["ai"]),
            "hires": counts["hires"],
        },
        "funnel": {
            "leads": counts["leads"],
            "registrations_completed": counts["completed"],
            "appointments": counts["appointments"],
            "shows": counts["shows"],
            "hires": counts["hires"],
        },
    }


def channel_table(conn, filters):
    where, params = _where(filters)
    rows = conn.execute(
        "SELECT channel,"
        " SUM(event_type='lead') leads,"
        " SUM(event_type='registration_complete') completed,"
        " SUM(event_type='hire') hires,"
        " SUM(event_type='transfer_human') transfers,"
        " SUM(event_type='ai_reception') ai"
        f" FROM events{where} GROUP BY channel ORDER BY leads DESC", params).fetchall()
    return [{"channel": r["channel"], "leads": int(r["leads"] or 0),
             "completed": int(r["completed"] or 0), "hires": int(r["hires"] or 0),
             "complete_rate": _rate(int(r["completed"] or 0), int(r["leads"] or 0)),
             "transfer_rate": _rate(int(r["transfers"] or 0), int(r["ai"] or 0))}
            for r in rows]


def site_gaps(conn, filters, published_cfg):
    # Hires per site under filters (site filter itself still applies).
    where, params = _where(filters)
    clause = "event_type='hire'"
    sql = (f"SELECT site, COUNT(*) n FROM events{where}"
           f"{' AND ' if where else ' WHERE '}{clause} GROUP BY site")
    hires = {r["site"]: r["n"] for r in conn.execute(sql, params).fetchall()}
    out = []
    for s in published_cfg["sites"]:
        if filters.get("site") and s["site"] != filters["site"]:
            continue
        if filters.get("city") and s["city"] != filters["city"]:
            continue
        h = hires.get(s["site"], 0)
        out.append({**s, "hires": h, "gap": max(s["quota"] - h, 0),
                    "fill_rate": _rate(h, s["quota"])})
    return out


def concurrency_curve(conn, filters):
    """Average AI sessions per hour per day, vs the capacity line."""
    where, params = _where(filters)
    clause = "event_type='ai_reception'"
    base = f"FROM events{where}{' AND ' if where else ' WHERE '}{clause}"
    days = conn.execute(f"SELECT COUNT(DISTINCT event_date) {base}", params).fetchone()[0] or 1
    rows = conn.execute(
        f"SELECT event_hour, COUNT(*) n {base} GROUP BY event_hour ORDER BY event_hour",
        params).fetchall()
    by_hour = {r["event_hour"]: r["n"] / days for r in rows}
    return [{"hour": h, "avg_sessions": round(by_hour.get(h, 0.0), 2)}
            for h in range(8, 22)]


def qc_summary(conn, filters):
    where, params = _where(filters, date_col="sample_date")
    row = conn.execute(
        f"SELECT COUNT(*) total, COALESCE(SUM(is_violation),0) violations"
        f" FROM qc_samples{where}", params).fetchone()
    gap_where, gap_params = _where(filters, date_col="sample_date")
    clause = "knowledge_gap IS NOT NULL"
    gaps = conn.execute(
        f"SELECT knowledge_gap topic, COUNT(*) n FROM qc_samples{gap_where}"
        f"{' AND ' if gap_where else ' WHERE '}{clause}"
        " GROUP BY knowledge_gap ORDER BY n DESC LIMIT 5", gap_params).fetchall()
    total, violations = int(row["total"]), int(row["violations"])
    return {"sampled": total, "violations": violations,
            "violation_rate": _rate(violations, total),
            "knowledge_gap_top": [{"topic": g["topic"], "count": g["n"]} for g in gaps]}


# --------------------------------------------------------------------------
# Config store: draft CRUD + submit/review/publish/rollback
# --------------------------------------------------------------------------

def get_state(conn) -> sqlite3.Row:
    return conn.execute("SELECT * FROM config_state WHERE id=1").fetchone()


def get_draft(conn) -> dict:
    return json.loads(get_state(conn)["draft_json"])


def get_published(conn) -> tuple[int, dict]:
    row = conn.execute(
        "SELECT * FROM config_versions WHERE status='published'"
        " ORDER BY version_no DESC LIMIT 1").fetchone()
    return row["version_no"], json.loads(row["config_json"])


def save_draft(conn, cfg: dict) -> None:
    state = get_state(conn)
    if state["status"] != "draft":
        raise ApiError(409, "CONFIG_LOCKED",
                       "config is pending review; edits are locked until review finishes")
    conn.execute("UPDATE config_state SET draft_json=? WHERE id=1",
                 (json.dumps(cfg, ensure_ascii=False),))
    conn.commit()


def require_user(body: dict, field: str) -> str:
    user = str(body.get(field) or "").strip()
    if not user or len(user) > 64:
        raise ApiError(400, "MISSING_USER", f"{field} is required")
    return user


def submit_config(conn, submitted_by: str) -> dict:
    state = get_state(conn)
    if state["status"] != "draft":
        raise ApiError(409, "ALREADY_SUBMITTED", "config is already pending review")
    conn.execute("UPDATE config_state SET status='pending_review', submitted_by=? WHERE id=1",
                 (submitted_by,))
    conn.commit()
    return {"status": "pending_review", "submitted_by": submitted_by}


def _publish(conn, cfg: dict, submitted_by, reviewed_by, note: str) -> int:
    next_no = conn.execute(
        "SELECT COALESCE(MAX(version_no),0)+1 FROM config_versions").fetchone()[0]
    conn.execute("UPDATE config_versions SET status='superseded' WHERE status='published'")
    conn.execute(
        "INSERT INTO config_versions(version_no, config_json, status, submitted_by,"
        " reviewed_by, note, created_at) VALUES (?, ?, 'published', ?, ?, ?, ?)",
        (next_no, json.dumps(cfg, ensure_ascii=False), submitted_by, reviewed_by,
         note, now_iso()))
    conn.commit()
    return next_no


def review_config(conn, reviewer: str, decision: str) -> dict:
    state = get_state(conn)
    if state["status"] != "pending_review":
        raise ApiError(409, "NOT_PENDING_REVIEW", "no config is pending review")
    if reviewer == state["submitted_by"]:
        raise ApiError(403, "SAME_REVIEWER",
                       "submitter and reviewer must be different people")
    if decision not in ("approve", "reject"):
        raise ApiError(400, "INVALID_DECISION", "decision must be approve or reject")
    if decision == "reject":
        conn.execute(
            "UPDATE config_state SET status='draft', submitted_by=NULL,"
            " last_reviewer=?, last_decision='reject' WHERE id=1", (reviewer,))
        conn.commit()
        return {"status": "draft", "decision": "reject", "reviewer": reviewer}
    cfg = get_draft(conn)
    version_no = _publish(conn, cfg, state["submitted_by"], reviewer, "reviewed publish")
    conn.execute(
        "UPDATE config_state SET status='draft', submitted_by=NULL,"
        " last_reviewer=?, last_decision='approve' WHERE id=1", (reviewer,))
    conn.commit()
    return {"status": "published", "decision": "approve", "reviewer": reviewer,
            "version": version_no}


def rollback_config(conn, version_no: int, operator: str) -> dict:
    row = conn.execute("SELECT * FROM config_versions WHERE version_no=?",
                       (version_no,)).fetchone()
    if row is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "config version not found")
    cfg = json.loads(row["config_json"])
    new_no = _publish(conn, cfg, operator, operator, f"rollback from v{version_no}")
    conn.execute(
        "UPDATE config_state SET draft_json=?, status='draft', submitted_by=NULL WHERE id=1",
        (json.dumps(cfg, ensure_ascii=False),))
    conn.commit()
    return {"status": "published", "version": new_no, "rolled_back_from": version_no}


def list_versions(conn) -> list:
    rows = conn.execute(
        "SELECT version_no, status, submitted_by, reviewed_by, note, created_at"
        " FROM config_versions ORDER BY version_no").fetchall()
    return [dict(r) for r in rows]


def _flatten(obj, prefix: str, out: dict) -> None:
    if isinstance(obj, dict):
        for k in sorted(obj):
            _flatten(obj[k], f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(obj, list):
        for item in obj:
            ident = None
            if isinstance(item, dict):
                for key in ("key", "site", "username", "version"):
                    if key in item:
                        ident = str(item[key])
                        break
            label = f"{prefix}[{ident}]" if ident is not None else f"{prefix}[]"
            _flatten(item, label, out)
    else:
        out[prefix] = obj


def diff_configs(a: dict, b: dict) -> list:
    fa, fb = {}, {}
    _flatten(a, "", fa)
    _flatten(b, "", fb)
    changes = []
    for path in sorted(set(fa) | set(fb)):
        if fa.get(path) != fb.get(path):
            changes.append({"path": path, "from": fa.get(path), "to": fb.get(path)})
    return changes


def config_diff(conn, from_no: int, to_no: int) -> dict:
    cfgs = {}
    for no in (from_no, to_no):
        row = conn.execute("SELECT config_json FROM config_versions WHERE version_no=?",
                           (no,)).fetchone()
        if row is None:
            raise ApiError(404, "VERSION_NOT_FOUND", "config version not found")
        cfgs[no] = json.loads(row["config_json"])
    return {"from": from_no, "to": to_no,
            "changes": diff_configs(cfgs[from_no], cfgs[to_no])}


def task1_export(conn) -> dict:
    """Config handed to task 1 (AI reception).  Contract: any field with
    llm_visible=false is explicitly marked forbidden for the model."""
    version_no, cfg = get_published(conn)
    fields = []
    for f in cfg["fields"]:
        visible = bool(f["llm_visible"])
        fields.append({
            "key": f["key"], "label": f["label"], "required": bool(f["required"]),
            "level": f["level"], "retention_days": f["retention_days"],
            "llm_visible": visible,
            "llm_access": "allowed" if visible else "forbidden",
            "send_to_llm": visible,
            "handling": ("可送入大模型" if visible
                         else "禁止送模型：仅服务端保存，模型侧只见脱敏占位"),
        })
    active_kb = next((k for k in cfg["kb_versions"]
                      if k["version"] == cfg["active_kb_version"]), None)
    return {
        "contract_version": "1.0",
        "source_config_version": version_no,
        "fields": fields,
        "flow_nodes": sorted((n for n in cfg["flow_nodes"] if n["enabled"]),
                             key=lambda n: n["order"]),
        "active_kb": active_kb,
        "sites": cfg["sites"],
    }


# --- draft CRUD helpers ----------------------------------------------------

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
USER_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _bool(value, field):
    if isinstance(value, bool):
        return value
    if value in ("true", "1", "on", "yes"):
        return True
    if value in ("false", "0", "off", "no", "", None):
        return False
    raise ApiError(400, "INVALID_VALUE", f"{field} must be boolean")


def _int(value, field, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_VALUE", f"{field} must be an integer")
    if not lo <= n <= hi:
        raise ApiError(400, "INVALID_VALUE", f"{field} must be between {lo} and {hi}")
    return n


def upsert_field(conn, body: dict, key: str | None = None) -> dict:
    cfg = get_draft(conn)
    key = key or str(body.get("key") or "")
    if not KEY_RE.match(key):
        raise ApiError(400, "INVALID_KEY", "field key must match ^[a-z][a-z0-9_]*$")
    label = str(body.get("label") or "").strip()
    if not label or len(label) > 64:
        raise ApiError(400, "INVALID_LABEL", "label is required")
    level = str(body.get("level") or "")
    if level not in ("L1", "L2", "L3"):
        raise ApiError(400, "INVALID_LEVEL", "level must be L1, L2 or L3")
    item = {"key": key, "label": label, "required": _bool(body.get("required"), "required"),
            "level": level, "llm_visible": _bool(body.get("llm_visible"), "llm_visible"),
            "retention_days": _int(body.get("retention_days"), "retention_days", 1, 3650)}
    existing = [f for f in cfg["fields"] if f["key"] == key]
    if existing:
        cfg["fields"] = [item if f["key"] == key else f for f in cfg["fields"]]
    else:
        cfg["fields"].append(item)
    save_draft(conn, cfg)
    return item


def delete_item(conn, section: str, ident_key: str, ident: str) -> dict:
    cfg = get_draft(conn)
    before = len(cfg[section])
    cfg[section] = [x for x in cfg[section] if str(x.get(ident_key)) != ident]
    if len(cfg[section]) == before:
        raise ApiError(404, "NOT_FOUND", f"{section} item not found")
    save_draft(conn, cfg)
    return {"deleted": ident}


def upsert_flow_node(conn, body: dict, key: str | None = None) -> dict:
    cfg = get_draft(conn)
    key = key or str(body.get("key") or "")
    if not KEY_RE.match(key):
        raise ApiError(400, "INVALID_KEY", "node key must match ^[a-z][a-z0-9_]*$")
    existing = next((n for n in cfg["flow_nodes"] if n["key"] == key), None)
    label = str(body.get("label") or (existing or {}).get("label") or "").strip()
    if not label:
        raise ApiError(400, "INVALID_LABEL", "label is required")
    item = {"key": key, "label": label,
            "enabled": _bool(body.get("enabled", (existing or {}).get("enabled", True)), "enabled"),
            "order": _int(body.get("order", (existing or {}).get("order", 99)), "order", 1, 999)}
    if existing:
        cfg["flow_nodes"] = [item if n["key"] == key else n for n in cfg["flow_nodes"]]
    else:
        cfg["flow_nodes"].append(item)
    cfg["flow_nodes"].sort(key=lambda n: n["order"])
    save_draft(conn, cfg)
    return item


def kb_upload(conn, body: dict) -> dict:
    cfg = get_draft(conn)
    title = str(body.get("title") or "").strip()
    content = str(body.get("content") or "").strip()
    if not title or not content or len(content) > 20000:
        raise ApiError(400, "INVALID_KB", "title and content (<=20000 chars) are required")
    version = max((k["version"] for k in cfg["kb_versions"]), default=0) + 1
    item = {"version": version, "title": title, "content": content,
            "status": "draft", "created_by": require_user(body, "created_by")
            if body.get("created_by") else "demo-admin"}
    cfg["kb_versions"].append(item)
    save_draft(conn, cfg)
    return item


def kb_publish(conn, version: int) -> dict:
    cfg = get_draft(conn)
    target = next((k for k in cfg["kb_versions"] if k["version"] == version), None)
    if target is None:
        raise ApiError(404, "KB_NOT_FOUND", "kb version not found")
    for k in cfg["kb_versions"]:
        k["status"] = "published" if k["version"] == version else (
            "archived" if k["status"] == "published" else k["status"])
    cfg["active_kb_version"] = version
    save_draft(conn, cfg)
    return {"active_kb_version": version}


def kb_rollback(conn) -> dict:
    cfg = get_draft(conn)
    current = cfg["active_kb_version"]
    earlier = [k["version"] for k in cfg["kb_versions"] if k["version"] < current]
    if not earlier:
        raise ApiError(409, "NO_EARLIER_KB", "no earlier kb version to roll back to")
    return kb_publish(conn, max(earlier))


def upsert_site(conn, body: dict, site: str | None = None) -> dict:
    cfg = get_draft(conn)
    site = site or str(body.get("site") or "").strip()
    city = str(body.get("city") or "").strip()
    if not site or len(site) > 64:
        raise ApiError(400, "INVALID_SITE", "site is required")
    existing = next((s for s in cfg["sites"] if s["site"] == site), None)
    if not city and existing:
        city = existing["city"]
    if not city:
        raise ApiError(400, "INVALID_SITE", "city is required for a new site")
    item = {"city": city, "site": site,
            "quota": _int(body.get("quota"), "quota", 0, 100000)}
    if existing:
        cfg["sites"] = [item if s["site"] == site else s for s in cfg["sites"]]
    else:
        cfg["sites"].append(item)
    save_draft(conn, cfg)
    return item


def upsert_role(conn, body: dict, username: str | None = None) -> dict:
    cfg = get_draft(conn)
    username = username or str(body.get("username") or "").strip()
    if not USER_RE.match(username):
        raise ApiError(400, "INVALID_USERNAME", "invalid username")
    role = str(body.get("role") or "")
    if role not in ("admin", "reviewer", "operator", "viewer"):
        raise ApiError(400, "INVALID_ROLE", "role must be admin/reviewer/operator/viewer")
    item = {"username": username, "role": role,
            "enabled": _bool(body.get("enabled", True), "enabled")}
    if any(r["username"] == username for r in cfg["roles"]):
        cfg["roles"] = [item if r["username"] == username else r for r in cfg["roles"]]
    else:
        cfg["roles"].append(item)
    save_draft(conn, cfg)
    return item


def check_mutation_allowed(conn, headers) -> None:
    """Simplified demo RBAC: a known viewer (X-User header) cannot mutate.
    No header = demo admin. Production would use SSO + real RBAC."""
    user = headers.get("X-User")
    if not user:
        return
    _v, cfg = get_published(conn)
    rec = next((r for r in cfg["roles"] if r["username"] == user), None)
    if rec and (rec["role"] == "viewer" or not rec["enabled"]):
        raise ApiError(403, "FORBIDDEN_ROLE", "this role cannot modify configuration")


# --- CSV export -------------------------------------------------------------

def export_csv(conn, filters: dict, exported_by: str) -> tuple[str, dict]:
    exported_by = re.sub(r"[^A-Za-z0-9_.\-]", "", exported_by or "demo-admin")[:64] or "demo-admin"
    result = compute_metrics(conn, filters)
    m = result["metrics"]
    stamp = now_iso()
    watermark = (f"WATERMARK ClawHunt-1805 synthetic-demo exported_by={exported_by}"
                 f" exported_at={stamp} filters={json.dumps(filters, ensure_ascii=False)}")
    rows = [
        ("leads", m["leads"]), ("ai_receptions", m["ai_receptions"]),
        ("ai_reception_rate", m["ai_reception_rate"]),
        ("registrations_completed", m["registrations_completed"]),
        ("registration_complete_rate", m["registration_complete_rate"]),
        ("ai_first_response_mean_ms", m["ai_first_response_ms"]["mean"]),
        ("ai_first_response_p95_ms", m["ai_first_response_ms"]["p95"]),
        ("appointments", m["appointments"]), ("shows", m["shows"]),
        ("appointment_show_rate", m["appointment_show_rate"]),
        ("transfers", m["transfers"]), ("transfer_rate", m["transfer_rate"]),
        ("hires", m["hires"]),
    ]
    buf = io.StringIO()
    buf.write(f"# {watermark}\n")
    buf.write("# synthetic data only; aggregates only, no personal information\n")
    writer = csv.writer(buf)
    writer.writerow(["metric", "value"])
    writer.writerows(rows)
    cur = conn.execute(
        "INSERT INTO export_logs(exported_by, filters_json, row_count, watermark, created_at)"
        " VALUES (?,?,?,?,?)",
        (exported_by, json.dumps(filters, ensure_ascii=False), len(rows), watermark, stamp))
    conn.commit()
    return buf.getvalue(), {"export_id": cur.lastrowid, "row_count": len(rows),
                             "watermark": watermark}


# --------------------------------------------------------------------------
# HTML rendering (server-side, inline SVG/CSS)
# --------------------------------------------------------------------------

CSS = """
body{font-family:system-ui,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;
 margin:0;background:#f4f6f8;color:#17202a}
header{background:#12324f;color:#fff;padding:14px 24px;display:flex;gap:18px;align-items:center}
header a{color:#bcd7f0;text-decoration:none} header b{font-size:18px}
main{max-width:1180px;margin:0 auto;padding:18px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.card,.panel{background:#fff;border:1px solid #dde3e8;border-radius:10px;padding:14px}
.card .v{font-size:26px;font-weight:700}.card .k{color:#5b6b7a;font-size:13px}
.panel{margin-top:14px}.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:820px){.grid2{grid-template-columns:1fr}}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{border-bottom:1px solid #e6ebef;padding:7px 8px;text-align:left}
.bar{background:#e8eef4;border-radius:6px;height:22px;margin:5px 0;position:relative}
.bar i{display:block;height:100%;background:#1f7a5c;border-radius:6px}
.bar span{position:absolute;left:8px;top:2px;font-size:13px;color:#10222e}
form.inline{display:inline} input,select,textarea{padding:6px;margin:2px}
button{background:#12324f;color:#fff;border:0;border-radius:6px;padding:7px 14px;cursor:pointer}
.err{background:#fdecea;border:1px solid #f2b8b5;padding:10px;border-radius:8px}
.ok{background:#e7f4ec;border:1px solid #a9d6ba;padding:10px;border-radius:8px}
small{color:#5b6b7a}
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str) -> bytes:
    doc = (f"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
           f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>{esc(title)}</title><style>{CSS}</style></head><body>"
           "<header><b>骑手招聘管理驾驶舱</b><a href='/'>驾驶舱</a>"
           "<a href='/admin'>配置后台</a><a href='/api/v1/metrics'>指标 API</a>"
           "<a href='/openapi.json'>OpenAPI</a></header>"
           f"<main>{body}</main></body></html>")
    return doc.encode("utf-8")


def pct(rate: float) -> str:
    return f"{rate * 100:.1f}%"


def filter_form(conn, filters) -> str:
    def options(values, current):
        out = ["<option value=''>全部</option>"]
        for v in values:
            sel = " selected" if v == current else ""
            out.append(f"<option{sel}>{esc(v)}</option>")
        return "".join(out)
    channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM events ORDER BY channel")]
    cities = [r[0] for r in conn.execute("SELECT DISTINCT city FROM events ORDER BY city")]
    sites = [r[0] for r in conn.execute("SELECT DISTINCT site FROM events ORDER BY site")]
    return (
        "<form method='get' class='panel'>"
        f"渠道 <select name='channel'>{options(channels, filters['channel'])}</select>"
        f"城市 <select name='city'>{options(cities, filters['city'])}</select>"
        f"站点 <select name='site'>{options(sites, filters['site'])}</select>"
        f"起 <input type='date' name='date_from' value='{esc(filters['date_from'] or '')}'>"
        f"止 <input type='date' name='date_to' value='{esc(filters['date_to'] or '')}'>"
        "<button>筛选</button></form>")


def dashboard_html(conn, filters) -> bytes:
    result = compute_metrics(conn, filters)
    m, funnel = result["metrics"], result["funnel"]
    _v, published = get_published(conn)
    channels = channel_table(conn, filters)
    gaps = site_gaps(conn, filters, published)
    curve = concurrency_curve(conn, filters)
    qc = qc_summary(conn, filters)

    cards = "".join(
        f"<div class='card'><div class='k'>{k}</div><div class='v'>{v}</div></div>"
        for k, v in [
            ("进线", m["leads"]), ("AI 接待率", pct(m["ai_reception_rate"])),
            ("报名完整率", pct(m["registration_complete_rate"])),
            ("AI 首响均值", f"{m['ai_first_response_ms']['mean']:.0f} ms"),
            ("AI 首响 P95", f"{m['ai_first_response_ms']['p95']} ms"),
            ("预约到面率", pct(m["appointment_show_rate"])),
            ("转人工率", pct(m["transfer_rate"])), ("入职", m["hires"]),
        ])
    stages = [("进线", funnel["leads"]), ("完成报名", funnel["registrations_completed"]),
              ("预约", funnel["appointments"]), ("到面", funnel["shows"]),
              ("入职", funnel["hires"])]
    top = max(stages[0][1], 1)
    funnel_html = "".join(
        f"<div class='bar'><i style='width:{max(v / top * 100, 1):.1f}%'></i>"
        f"<span>{esc(k)} {v}（{pct(v / top)}）</span></div>" for k, v in stages)
    channel_rows = "".join(
        f"<tr><td>{esc(c['channel'])}</td><td>{c['leads']}</td><td>{c['completed']}</td>"
        f"<td>{pct(c['complete_rate'])}</td><td>{pct(c['transfer_rate'])}</td>"
        f"<td>{c['hires']}</td></tr>" for c in channels) or "<tr><td colspan='6'>无数据</td></tr>"
    gap_rows = "".join(
        f"<tr><td>{esc(g['city'])}</td><td>{esc(g['site'])}</td><td>{g['quota']}</td>"
        f"<td>{g['hires']}</td><td>{g['gap']}</td><td>{pct(g['fill_rate'])}</td></tr>"
        for g in gaps) or "<tr><td colspan='6'>无数据</td></tr>"

    # Concurrency SVG: avg sessions/hour vs capacity line.
    width, height, pad = 520, 180, 28
    peak = max([c["avg_sessions"] for c in curve] + [CAPACITY_PER_HOUR]) * 1.15
    def x(i): return pad + i * (width - 2 * pad) / max(len(curve) - 1, 1)
    def y(v): return height - pad - v / peak * (height - 2 * pad)
    points = " ".join(f"{x(i):.1f},{y(c['avg_sessions']):.1f}" for i, c in enumerate(curve))
    cap_y = y(CAPACITY_PER_HOUR)
    svg = (
        f"<svg viewBox='0 0 {width} {height}' width='100%' role='img' aria-label='会话并发曲线'>"
        f"<line x1='{pad}' y1='{cap_y:.1f}' x2='{width-pad}' y2='{cap_y:.1f}'"
        " stroke='#c0392b' stroke-dasharray='5 4'/>"
        f"<text x='{width-pad-120}' y='{cap_y-5:.1f}' fill='#c0392b' font-size='12'>"
        f"容量线 {CAPACITY_PER_HOUR}/小时</text>"
        f"<polyline points='{points}' fill='none' stroke='#1f7a5c' stroke-width='2'/>"
        + "".join(f"<text x='{x(i)-8:.0f}' y='{height-6}' font-size='10'>{c['hour']}时</text>"
                  for i, c in enumerate(curve) if i % 2 == 0)
        + "</svg>")
    gap_top = "".join(f"<li>{esc(g['topic'])}：{g['count']}</li>"
                      for g in qc["knowledge_gap_top"]) or "<li>无</li>"
    qs = "&".join(f"{k}={quote(v)}" for k, v in filters.items() if v)
    body = (
        filter_form(conn, filters)
        + f"<section class='cards'>{cards}</section>"
        + f"<section class='panel'><h3>招聘漏斗</h3>{funnel_html}</section>"
        + "<div class='grid2'>"
        + "<section class='panel'><h3>渠道效果</h3><table><tr><th>渠道</th><th>进线</th>"
          "<th>完成报名</th><th>完整率</th><th>转人工率</th><th>入职</th></tr>"
        + channel_rows + "</table></section>"
        + "<section class='panel'><h3>站点名额缺口</h3><table><tr><th>城市</th><th>站点</th>"
          "<th>名额</th><th>入职</th><th>缺口</th><th>完成率</th></tr>"
        + gap_rows + "</table></section></div>"
        + "<div class='grid2'>"
        + f"<section class='panel'><h3>会话并发（日均/小时）</h3>{svg}</section>"
        + "<section class='panel'><h3>AI 质检摘要</h3>"
        + f"<p>抽检数 {qc['sampled']} · 违规数 {qc['violations']} · "
          f"违规率 {pct(qc['violation_rate'])}</p><p>知识缺口 TOP</p><ul>{gap_top}</ul>"
        + "</section></div>"
        + f"<p><a href='/api/v1/export/metrics.csv?{qs}'>导出汇总 CSV（带水印）</a>"
          " · <small>合成数据；页面只展示汇总，不含个人明细。</small></p>"
    )
    return page("管理驾驶舱", body)


def admin_html(conn, message: str = "", is_error: bool = False) -> bytes:
    state = get_state(conn)
    draft = get_draft(conn)
    published_no, _published = get_published(conn)
    versions = list_versions(conn)

    def table(headers, rows):
        return ("<table><tr>" + "".join(f"<th>{esc(h)}</th>" for h in headers) + "</tr>"
                + "".join(rows) + "</table>")

    field_rows = []
    for f in draft["fields"]:
        field_rows.append(
            f"<tr><td>{esc(f['key'])}</td><td>{esc(f['label'])}</td>"
            f"<td>{'必填' if f['required'] else '选填'}</td><td>{esc(f['level'])}</td>"
            f"<td>{'是' if f['llm_visible'] else '否（禁止送模型）'}</td>"
            f"<td>{f['retention_days']} 天</td>"
            f"<td><form class='inline' method='post' action='/admin/fields/delete'>"
            f"<input type='hidden' name='key' value='{esc(f['key'])}'>"
            "<button>删除</button></form></td></tr>")
    flow_rows = []
    for n in sorted(draft["flow_nodes"], key=lambda x: x["order"]):
        flow_rows.append(
            f"<tr><td>{n['order']}</td><td>{esc(n['key'])}</td><td>{esc(n['label'])}</td>"
            f"<td>{'开' if n['enabled'] else '关'}</td>"
            "<td><form class='inline' method='post' action='/admin/flow'>"
            f"<input type='hidden' name='key' value='{esc(n['key'])}'>"
            f"<input type='hidden' name='label' value='{esc(n['label'])}'>"
            f"<label>顺序 <input name='order' size='3' value='{n['order']}'></label>"
            f"<label>启用 <input type='checkbox' name='enabled' value='true'"
            f"{' checked' if n['enabled'] else ''}></label><button>保存</button></form></td></tr>")
    kb_rows = []
    for k in draft["kb_versions"]:
        kb_rows.append(
            f"<tr><td>v{k['version']}</td><td>{esc(k['title'])}</td><td>{esc(k['status'])}</td>"
            f"<td>{'当前' if k['version'] == draft['active_kb_version'] else ''}</td>"
            "<td><form class='inline' method='post' action='/admin/kb/publish'>"
            f"<input type='hidden' name='version' value='{k['version']}'>"
            "<button>设为当前</button></form></td></tr>")
    site_rows = []
    for s in draft["sites"]:
        site_rows.append(
            f"<tr><td>{esc(s['city'])}</td><td>{esc(s['site'])}</td><td>{s['quota']}</td>"
            "<td><form class='inline' method='post' action='/admin/sites'>"
            f"<input type='hidden' name='site' value='{esc(s['site'])}'>"
            f"<input type='hidden' name='city' value='{esc(s['city'])}'>"
            f"<input name='quota' size='5' value='{s['quota']}'><button>保存名额</button>"
            "</form></td></tr>")
    role_rows = []
    for r in draft["roles"]:
        role_rows.append(
            f"<tr><td>{esc(r['username'])}</td><td>{esc(r['role'])}</td>"
            f"<td>{'启用' if r['enabled'] else '停用'}</td>"
            "<td><form class='inline' method='post' action='/admin/roles/delete'>"
            f"<input type='hidden' name='username' value='{esc(r['username'])}'>"
            "<button>删除</button></form></td></tr>")
    version_rows = []
    for v in versions:
        version_rows.append(
            f"<tr><td>v{v['version_no']}</td><td>{esc(v['status'])}</td>"
            f"<td>{esc(v['submitted_by'] or '-')}</td><td>{esc(v['reviewed_by'] or '-')}</td>"
            f"<td>{esc(v['note'] or '')}</td><td>{esc(v['created_at'])}</td>"
            "<td><form class='inline' method='post' action='/admin/rollback'>"
            f"<input type='hidden' name='version' value='{v['version_no']}'>"
            "<input name='operator' size='8' value='alice'><button>一键回滚</button>"
            "</form></td></tr>")

    banner = ""
    if message:
        banner = f"<p class='{'err' if is_error else 'ok'}'>{esc(message)}</p>"
    body = (
        banner
        + f"<section class='panel'><h3>发布流程</h3>"
          f"<p>已发布版本 v{published_no}；草稿状态：{esc(state['status'])}"
          f"{'，提交人 ' + esc(state['submitted_by']) if state['submitted_by'] else ''}。"
          "草稿修改需提交后由第二人复核（提交人与复核人不能相同）才能发布。</p>"
          "<form class='inline' method='post' action='/admin/submit'>"
          "<input name='submitted_by' value='alice'><button>提交复核</button></form> "
          "<form class='inline' method='post' action='/admin/review'>"
          "<input name='reviewer' value='bob'>"
          "<select name='decision'><option value='approve'>通过并发布</option>"
          "<option value='reject'>驳回</option></select><button>复核</button></form> "
          "<a href='/api/v1/config/export/task1'>导出给任务1的配置 JSON</a></section>"
        + "<section class='panel'><h3>采集字段配置</h3>"
        + table(["key", "名称", "必填", "分级", "大模型可见", "保留期", ""], field_rows)
        + "<form method='post' action='/admin/fields'>"
          "<input name='key' placeholder='key' required><input name='label' placeholder='名称' required>"
          "<select name='level'><option>L1</option><option>L2</option><option>L3</option></select>"
          "<label>必填<input type='checkbox' name='required' value='true'></label>"
          "<label>大模型可见<input type='checkbox' name='llm_visible' value='true'></label>"
          "<input name='retention_days' value='365' size='5'><button>新增/更新字段</button></form></section>"
        + "<section class='panel'><h3>对话流程节点（开关与顺序）</h3>"
        + table(["顺序", "key", "名称", "状态", ""], flow_rows) + "</section>"
        + "<section class='panel'><h3>政策知识库版本</h3>"
        + table(["版本", "标题", "状态", "", ""], kb_rows)
        + "<form method='post' action='/admin/kb'>"
          "<input name='title' placeholder='标题' required>"
          "<input name='created_by' value='alice'>"
          "<textarea name='content' rows='3' cols='60' placeholder='政策内容' required></textarea>"
          "<button>上传新版本</button></form>"
          "<form class='inline' method='post' action='/admin/kb/rollback'>"
          "<button>回滚到上一知识库版本</button></form>"
          "<small>知识库变更先进入草稿，随配置复核发布后生效。</small></section>"
        + "<section class='panel'><h3>站点名额</h3>"
        + table(["城市", "站点", "名额", ""], site_rows) + "</section>"
        + "<section class='panel'><h3>账号角色</h3>"
        + table(["账号", "角色", "状态", ""], role_rows)
        + "<form method='post' action='/admin/roles'>"
          "<input name='username' placeholder='账号' required>"
          "<select name='role'><option>admin</option><option>reviewer</option>"
          "<option>operator</option><option>viewer</option></select>"
          "<label>启用<input type='checkbox' name='enabled' value='true' checked></label>"
          "<button>新增/更新角色</button></form></section>"
        + "<section class='panel'><h3>版本历史</h3>"
        + table(["版本", "状态", "提交人", "复核人", "备注", "时间", ""], version_rows)
        + "<form method='get' action='/api/v1/config/diff'>差异对比 "
          "<input name='from' size='3' value='1'> → <input name='to' size='3' "
          f"value='{published_no}'><button>查看差异 JSON</button></form></section>"
    )
    return page("配置后台", body)


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "ClawHunt1805/1.0"

    def log_message(self, fmt, *args):  # keep demo logs quiet
        pass

    # -- response helpers
    def send_bytes(self, status, body: bytes, content_type="text/html; charset=utf-8",
                   extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj):
        self.send_bytes(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8")

    def send_error_json(self, err: ApiError):
        self.send_json(err.status, {"code": err.code, "message": err.message})

    def read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        ctype = self.headers.get("Content-Type", "")
        if "application/json" in ctype:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "INVALID_JSON", "request body must be valid JSON")
            if not isinstance(data, dict):
                raise ApiError(400, "INVALID_JSON", "request body must be a JSON object")
            return data
        form = parse_qs(raw.decode("utf-8"))
        return {k: v[0] for k, v in form.items()}

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        conn = connect(self.server.db_path)
        try:
            with self.server.lock:
                self.route(method, path, query, conn)
        except ApiError as err:
            if path.startswith("/admin") and method == "POST":
                self.send_bytes(err.status, admin_html(conn, err.message, True))
            else:
                self.send_error_json(err)
        except BrokenPipeError:
            pass
        except Exception:  # never leak internals / data in an error body
            self.send_error_json(ApiError(500, "INTERNAL_ERROR", "internal error"))
        finally:
            conn.close()

    def route(self, method, path, query, conn):
        # ---- pages
        if method == "GET" and path == "/":
            return self.send_bytes(200, dashboard_html(conn, parse_filters(query)))
        if method == "GET" and path == "/admin":
            return self.send_bytes(200, admin_html(conn))
        if method == "GET" and path == "/openapi.json":
            spec_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "openapi.json")
            with open(spec_path, "rb") as fh:
                return self.send_bytes(200, fh.read(), "application/json; charset=utf-8")
        if method == "GET" and path == "/healthz":
            n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            return self.send_json(200, {"status": "ok", "events": n})

        # ---- admin form posts (same service functions as the JSON API)
        if method == "POST" and path.startswith("/admin/"):
            body = self.read_body()
            check_mutation_allowed(conn, self.headers)
            action = path[len("/admin/"):]
            if action == "fields":
                upsert_field(conn, body)
            elif action == "fields/delete":
                delete_item(conn, "fields", "key", str(body.get("key") or ""))
            elif action == "flow":
                body.setdefault("enabled", "false")
                upsert_flow_node(conn, body)
            elif action == "kb":
                kb_upload(conn, body)
            elif action == "kb/publish":
                kb_publish(conn, _int(body.get("version"), "version", 1, 100000))
            elif action == "kb/rollback":
                kb_rollback(conn)
            elif action == "sites":
                upsert_site(conn, body)
            elif action == "roles":
                body.setdefault("enabled", "false")
                upsert_role(conn, body)
            elif action == "roles/delete":
                delete_item(conn, "roles", "username", str(body.get("username") or ""))
            elif action == "submit":
                submit_config(conn, require_user(body, "submitted_by"))
            elif action == "review":
                review_config(conn, require_user(body, "reviewer"),
                              str(body.get("decision") or ""))
            elif action == "rollback":
                rollback_config(conn, _int(body.get("version"), "version", 1, 100000),
                                require_user(body, "operator"))
            else:
                raise ApiError(404, "NOT_FOUND", "unknown admin action")
            return self.send_bytes(303, b"", extra={"Location": "/admin"})

        # ---- JSON API
        if not path.startswith("/api/v1"):
            raise ApiError(404, "NOT_FOUND", "not found")
        rest = path[len("/api/v1"):]
        parts = [unquote(p) for p in rest.split("/") if p]

        if method == "GET" and rest == "/metrics":
            return self.send_json(200, compute_metrics(conn, parse_filters(query)))
        if method == "GET" and rest == "/dashboard/summary":
            filters = parse_filters(query)
            _v, published = get_published(conn)
            return self.send_json(200, {
                **compute_metrics(conn, filters),
                "channels": channel_table(conn, filters),
                "site_gaps": site_gaps(conn, filters, published),
                "concurrency": {"capacity_per_hour": CAPACITY_PER_HOUR,
                                "curve": concurrency_curve(conn, filters)},
                "qc": qc_summary(conn, filters),
            })
        if method == "GET" and rest == "/export/metrics.csv":
            filters = parse_filters(query, allowed_extra=("exported_by",))
            text, _meta = export_csv(conn, filters,
                                     query.get("exported_by", ["demo-admin"])[0])
            return self.send_bytes(
                200, text.encode("utf-8"), "text/csv; charset=utf-8",
                {"Content-Disposition": "attachment; filename=metrics-summary.csv"})
        if method == "GET" and rest == "/export/logs":
            rows = conn.execute(
                "SELECT id, exported_by, filters_json, row_count, watermark, created_at"
                " FROM export_logs ORDER BY id DESC LIMIT 100").fetchall()
            return self.send_json(200, {"exports": [dict(r) for r in rows]})

        if parts[:1] == ["config"]:
            return self.config_route(method, parts[1:], query, conn)
        raise ApiError(404, "NOT_FOUND", "not found")

    def config_route(self, method, parts, query, conn):
        if method == "GET" and parts == ["draft"]:
            state = get_state(conn)
            return self.send_json(200, {"status": state["status"],
                                        "submitted_by": state["submitted_by"],
                                        "config": get_draft(conn)})
        if method == "GET" and parts == ["published"]:
            version_no, cfg = get_published(conn)
            return self.send_json(200, {"version": version_no, "config": cfg})
        if method == "GET" and parts == ["versions"]:
            return self.send_json(200, {"versions": list_versions(conn)})
        if method == "GET" and parts == ["diff"]:
            try:
                from_no = int(query.get("from", [""])[0])
                to_no = int(query.get("to", [""])[0])
            except ValueError:
                raise ApiError(400, "INVALID_VERSION", "from/to must be version numbers")
            return self.send_json(200, config_diff(conn, from_no, to_no))
        if method == "GET" and parts == ["export", "task1"]:
            return self.send_json(200, task1_export(conn))

        if method in ("POST", "PUT", "DELETE"):
            check_mutation_allowed(conn, self.headers)
            body = self.read_body() if method != "DELETE" else {}
            if method == "POST" and parts == ["submit"]:
                return self.send_json(200, submit_config(conn, require_user(body, "submitted_by")))
            if method == "POST" and parts == ["review"]:
                return self.send_json(200, review_config(
                    conn, require_user(body, "reviewer"), str(body.get("decision") or "")))
            if method == "POST" and parts == ["rollback"]:
                return self.send_json(200, rollback_config(
                    conn, _int(body.get("version"), "version", 1, 100000),
                    require_user(body, "operator")))
            if parts == ["fields"] and method == "POST":
                return self.send_json(201, upsert_field(conn, body))
            if len(parts) == 2 and parts[0] == "fields":
                if method == "PUT":
                    return self.send_json(200, upsert_field(conn, body, parts[1]))
                if method == "DELETE":
                    return self.send_json(200, delete_item(conn, "fields", "key", parts[1]))
            if parts == ["flow-nodes"] and method == "POST":
                return self.send_json(201, upsert_flow_node(conn, body))
            if len(parts) == 2 and parts[0] == "flow-nodes":
                if method == "PUT":
                    return self.send_json(200, upsert_flow_node(conn, body, parts[1]))
                if method == "DELETE":
                    return self.send_json(200, delete_item(conn, "flow_nodes", "key", parts[1]))
            if parts == ["kb"] and method == "POST":
                return self.send_json(201, kb_upload(conn, body))
            if parts == ["kb", "publish"] and method == "POST":
                return self.send_json(200, kb_publish(
                    conn, _int(body.get("version"), "version", 1, 100000)))
            if parts == ["kb", "rollback"] and method == "POST":
                return self.send_json(200, kb_rollback(conn))
            if parts == ["sites"] and method == "POST":
                return self.send_json(201, upsert_site(conn, body))
            if len(parts) == 2 and parts[0] == "sites" and method == "PUT":
                return self.send_json(200, upsert_site(conn, body, parts[1]))
            if parts == ["roles"] and method == "POST":
                return self.send_json(201, upsert_role(conn, body))
            if len(parts) == 2 and parts[0] == "roles":
                if method == "PUT":
                    return self.send_json(200, upsert_role(conn, body, parts[1]))
                if method == "DELETE":
                    return self.send_json(200, delete_item(conn, "roles", "username", parts[1]))
        raise ApiError(404, "NOT_FOUND", "not found")


def make_server(host: str, port: int, db_path: str) -> ThreadingHTTPServer:
    init_db(db_path)
    server = ThreadingHTTPServer((host, port), Handler)
    server.db_path = db_path
    server.lock = threading.Lock()
    server.daemon_threads = True
    return server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ClawHunt 1805 cockpit demo")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("DB_PATH", "data/app.db"))
    args = parser.parse_args(argv)
    server = make_server(args.host, args.port, args.db)
    print(f"1805 demo on http://{args.host}:{args.port}  db={args.db}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
