#!/usr/bin/env python3
"""Deterministic synthetic data for ClawHunt task 1805 (rider-recruiting cockpit).

All people are synthetic (``合成候选人NNNN`` / ``1380000NNNN``).  The raw
events table deliberately carries those synthetic identifiers so the test
suite can prove the metrics API / dashboard / CSV export never leak them;
only aggregate numbers leave the server.

Usage:
    python3 generate_data.py --db data/app.db [--seed 42] [--candidates 4000]
"""
from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta

CHANNELS = ["抖音", "快手", "BOSS直聘", "美团招聘", "转介绍"]
# (city, site, default quota)
SITES = [
    ("深圳", "深圳-南山站", 120),
    ("深圳", "深圳-龙岗站", 90),
    ("广州", "广州-天河站", 100),
    ("上海", "上海-浦东站", 110),
    ("北京", "北京-朝阳站", 95),
    ("杭州", "杭州-西湖站", 70),
]
BASE_DATE = date(2026, 12, 1)
DAYS = 14
# Per-channel quality multipliers so channel tables are not uniform.
CHANNEL_QUALITY = {"抖音": 0.92, "快手": 0.88, "BOSS直聘": 1.08, "美团招聘": 1.12, "转介绍": 1.18}
CHANNEL_LATENCY = {"抖音": 1.15, "快手": 1.1, "BOSS直聘": 0.95, "美团招聘": 0.9, "转介绍": 0.85}
HOURS = list(range(8, 22))
HOUR_WEIGHTS = [3, 6, 9, 11, 8, 5, 6, 8, 10, 12, 11, 8, 5, 3]
QC_GAP_TOPICS = ["薪资结算", "排班规则", "车辆要求", "保险保障", "站点地址"]
QC_VIOLATIONS = ["承诺保底收入", "未告知押金", "夸大单量", "索要验证码"]

EVENT_TYPES = [
    "lead",                 # 进线
    "ai_reception",         # AI 接待
    "registration_complete",  # 报名完成
    "first_response",       # AI 首响耗时（value_ms）
    "appointment",          # 预约
    "show",                 # 到面
    "transfer_human",       # 转人工
    "hire",                 # 入职
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    candidate_ref TEXT NOT NULL,
    contact_name TEXT NOT NULL,
    contact_phone TEXT NOT NULL,
    event_type TEXT NOT NULL,
    channel TEXT NOT NULL,
    city TEXT NOT NULL,
    site TEXT NOT NULL,
    event_date TEXT NOT NULL,
    event_hour INTEGER NOT NULL,
    value_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_dims ON events(channel, city, site, event_date);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE TABLE IF NOT EXISTS qc_samples (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    city TEXT NOT NULL,
    site TEXT NOT NULL,
    sample_date TEXT NOT NULL,
    is_violation INTEGER NOT NULL,
    violation_type TEXT,
    knowledge_gap TEXT
);
"""


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def seed(conn: sqlite3.Connection, seed_value: int = 42, candidates: int = 4000) -> Counter:
    """Insert a full synthetic funnel. Caller ensures tables are empty."""
    rng = random.Random(seed_value)
    rows: list[tuple] = []

    def add(ref, name, phone, etype, channel, city, site, day, hour, value_ms=None):
        rows.append((ref, name, phone, etype, channel, city, site,
                     day.isoformat(), hour, value_ms))

    for i in range(1, candidates + 1):
        ref = f"cand-{i:05d}"
        name = f"合成候选人{i:04d}"
        phone = f"1380000{i:04d}"
        channel = rng.choices(CHANNELS, weights=[30, 22, 20, 18, 10])[0]
        city, site, _quota = rng.choices(SITES, weights=[24, 16, 18, 20, 14, 8])[0]
        day = BASE_DATE + timedelta(days=rng.randrange(DAYS))
        hour = rng.choices(HOURS, weights=HOUR_WEIGHTS)[0]
        q = CHANNEL_QUALITY[channel]

        add(ref, name, phone, "lead", channel, city, site, day, hour)
        ai = rng.random() < 0.92
        if ai:
            add(ref, name, phone, "ai_reception", channel, city, site, day, hour)
            latency = rng.gauss(2600, 1400) * CHANNEL_LATENCY[channel]
            add(ref, name, phone, "first_response", channel, city, site, day, hour,
                int(min(15000, max(400, latency))))
            if rng.random() < 0.12:
                add(ref, name, phone, "transfer_human", channel, city, site, day, hour)
        complete_p = (0.66 * q) if ai else 0.18
        if rng.random() >= min(0.92, complete_p):
            continue
        add(ref, name, phone, "registration_complete", channel, city, site, day, hour)
        if rng.random() >= min(0.9, 0.56 * q):
            continue
        add(ref, name, phone, "appointment", channel, city, site, day, hour)
        if rng.random() >= min(0.92, 0.71 * q):
            continue
        add(ref, name, phone, "show", channel, city, site, day, hour)
        if rng.random() < min(0.85, 0.46 * q):
            add(ref, name, phone, "hire", channel, city, site, day, hour)

    conn.executemany(
        "INSERT INTO events(candidate_ref, contact_name, contact_phone, event_type,"
        " channel, city, site, event_date, event_hour, value_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)

    qc_rows = []
    for _ in range(800):
        channel = rng.choices(CHANNELS, weights=[30, 22, 20, 18, 10])[0]
        city, site, _quota = rng.choices(SITES, weights=[24, 16, 18, 20, 14, 8])[0]
        day = BASE_DATE + timedelta(days=rng.randrange(DAYS))
        violation = 1 if rng.random() < 0.06 else 0
        qc_rows.append((
            channel, city, site, day.isoformat(), violation,
            rng.choice(QC_VIOLATIONS) if violation else None,
            rng.choice(QC_GAP_TOPICS) if rng.random() < 0.28 else None,
        ))
    conn.executemany(
        "INSERT INTO qc_samples(channel, city, site, sample_date, is_violation,"
        " violation_type, knowledge_gap) VALUES (?,?,?,?,?,?,?)", qc_rows)
    conn.commit()
    return Counter(r[3] for r in rows)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic 1805 demo data")
    parser.add_argument("--db", default="data/app.db")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--candidates", type=int, default=4000)
    parser.add_argument("--force", action="store_true", help="drop existing events/qc first")
    args = parser.parse_args(argv)

    parent = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(args.db)
    try:
        create_schema(conn)
        existing = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if existing and not args.force:
            print(f"events already present ({existing}); use --force to regenerate")
            return 0
        if args.force:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM qc_samples")
            conn.commit()
        counts = seed(conn, args.seed, args.candidates)
        total = sum(counts.values())
        print(f"db={args.db} seed={args.seed} candidates={args.candidates}")
        for etype in EVENT_TYPES:
            print(f"  {etype}: {counts.get(etype, 0)}")
        print(f"  TOTAL events: {total}")
        print(f"  qc_samples: {conn.execute('SELECT COUNT(*) FROM qc_samples').fetchone()[0]}")
        return 0 if total >= 10000 else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
