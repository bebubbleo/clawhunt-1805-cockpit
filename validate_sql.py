#!/usr/bin/env python3
"""Independent SQL check: recompute the 7 core metrics with standalone SQL
(different formulation from app.compute_metrics) and compare against the
live HTTP API response.  Exits non-zero on any mismatch.

Usage: python3 validate_sql.py [--db data/app.db]
       (seeds the db first if it does not exist yet)
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import threading
import urllib.request

import app as app_module


def sql_metrics(db_path: str, filters: dict) -> dict:
    """Standalone SQL: one COUNT(*) per event type, AVG() for the mean and
    an ORDER BY ... LIMIT 1 OFFSET n query for the nearest-rank P95."""
    clauses, params = [], []
    for key in ("channel", "city", "site"):
        if filters.get(key):
            clauses.append(f"{key} = ?")
            params.append(filters[key])
    if filters.get("date_from"):
        clauses.append("event_date >= ?")
        params.append(filters["date_from"])
    if filters.get("date_to"):
        clauses.append("event_date <= ?")
        params.append(filters["date_to"])
    where = (" AND " + " AND ".join(clauses)) if clauses else ""

    conn = sqlite3.connect(db_path)
    try:
        def count(etype):
            return conn.execute(
                f"SELECT COUNT(*) FROM events WHERE event_type=?{where}",
                [etype, *params]).fetchone()[0]

        leads, ai = count("lead"), count("ai_reception")
        completed, appointments = count("registration_complete"), count("appointment")
        shows, transfers, hires = count("show"), count("transfer_human"), count("hire")
        n, mean = conn.execute(
            "SELECT COUNT(*), AVG(value_ms) FROM events"
            f" WHERE event_type='first_response' AND value_ms IS NOT NULL{where}",
            params).fetchone()
        if n:
            offset = math.ceil(0.95 * n) - 1
            p95 = conn.execute(
                "SELECT value_ms FROM events"
                f" WHERE event_type='first_response' AND value_ms IS NOT NULL{where}"
                " ORDER BY value_ms LIMIT 1 OFFSET ?",
                [*params, offset]).fetchone()[0]
        else:
            mean, p95 = 0.0, 0
    finally:
        conn.close()

    def rate(a, b):
        return round(a / b, 6) if b else 0.0

    return {
        "leads": leads,
        "ai_reception_rate": rate(ai, leads),
        "registration_complete_rate": rate(completed, leads),
        "ai_first_response_mean_ms": round(mean or 0.0, 2),
        "ai_first_response_p95_ms": p95,
        "appointment_show_rate": rate(shows, appointments),
        "transfer_rate": rate(transfers, ai),
        "hires": hires,
    }


def api_metrics(base_url: str, filters: dict) -> dict:
    qs = "&".join(f"{k}={urllib.request.quote(v)}" for k, v in filters.items() if v)
    with urllib.request.urlopen(f"{base_url}/api/v1/metrics?{qs}", timeout=10) as resp:
        m = json.loads(resp.read().decode("utf-8"))["metrics"]
    return {
        "leads": m["leads"],
        "ai_reception_rate": m["ai_reception_rate"],
        "registration_complete_rate": m["registration_complete_rate"],
        "ai_first_response_mean_ms": m["ai_first_response_ms"]["mean"],
        "ai_first_response_p95_ms": m["ai_first_response_ms"]["p95"],
        "appointment_show_rate": m["appointment_show_rate"],
        "transfer_rate": m["transfer_rate"],
        "hires": m["hires"],
    }


def compare(db_path: str, base_url: str, filters: dict) -> list[tuple]:
    """Return [(metric, sql_value, api_value, ok), ...]."""
    sql = sql_metrics(db_path, filters)
    api = api_metrics(base_url, filters)
    rows = []
    for key in sql:
        ok = abs(sql[key] - api[key]) < 1e-9 if isinstance(sql[key], float) \
            else sql[key] == api[key]
        rows.append((key, sql[key], api[key], ok))
    return rows


CASES = [
    ("all data", {}),
    ("channel=抖音", {"channel": "抖音"}),
    ("city=深圳 + date range",
     {"city": "深圳", "date_from": "2026-12-03", "date_to": "2026-12-10"}),
    ("site=上海-浦东站", {"site": "上海-浦东站"}),
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SQL vs API metric validation")
    parser.add_argument("--db", default="data/app.db")
    args = parser.parse_args(argv)

    info = app_module.init_db(args.db)
    server = app_module.make_server("127.0.0.1", 0, args.db)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"db={args.db} events={info['events']} api={base}")
    all_ok = True
    try:
        for label, filters in CASES:
            print(f"\n[{label}] filters={filters}")
            for key, sql_v, api_v, ok in compare(args.db, base, filters):
                all_ok = all_ok and ok
                print(f"  {'OK ' if ok else 'FAIL'} {key}: sql={sql_v} api={api_v}")
    finally:
        server.shutdown()
    print("\nRESULT:", "ALL MATCH" if all_ok else "MISMATCH FOUND")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
