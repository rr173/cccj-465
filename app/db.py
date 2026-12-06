# -*- coding: utf-8 -*-
"""SQLite 持久化层。

设计要点：
- 全部时间以“整数秒”存储；设备偏差也是整数。
- 漂移率为有理数（drift_num / drift_den，单位：偏差变化秒 / 本地秒），
  这样漂移约束 |Δb| <= rate · |Δt| 可用整数边权精确表达，无浮点误差。
- 回执的接收时刻 received_at 仅用于审计展示，明确不参与任何赛道判定。
- 同来源记录的“替换”用 source_key 唯一键 + replaced_by 指针表达：
  旧记录只有在被设备责任人明确替换时才退出当前计算（is_current=0）。
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS participant (
    pid         INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS device (
    id          INTEGER PRIMARY KEY,
    device_key  TEXT NOT NULL UNIQUE,          -- 设备责任人标识
    name        TEXT NOT NULL,
    drift_num   INTEGER NOT NULL DEFAULT 0,    -- 漂移率分子
    drift_den   INTEGER NOT NULL DEFAULT 1,    -- 漂移率分母（正整数）
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (drift_den > 0),
    CHECK (drift_num >= 0)
);

CREATE TABLE IF NOT EXISTS calibration (
    id          INTEGER PRIMARY KEY,
    device_id   INTEGER NOT NULL REFERENCES device(id),
    local_time  INTEGER NOT NULL,              -- 该设备本地整数时间
    low         INTEGER NOT NULL,              -- 偏差整数下界 b >= low
    high        INTEGER NOT NULL,             -- 偏差整数上界 b <= high
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (low <= high)
);

CREATE TABLE IF NOT EXISTS control (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('checkpoint','alternate'))
);

CREATE TABLE IF NOT EXISTS route (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,                 -- old / new
    position    INTEGER NOT NULL,              -- 控制点在线路上的顺序
    control_id  INTEGER NOT NULL REFERENCES control(id),
    UNIQUE (name, version, position)
);

CREATE TABLE IF NOT EXISTS diversion (
    route_name  TEXT PRIMARY KEY,
    effect_time INTEGER NOT NULL,              -- 改道确切生效真实时刻 T
    grace       INTEGER NOT NULL DEFAULT 0,    -- 宽限秒数 G
    CHECK (grace >= 0)
);

CREATE TABLE IF NOT EXISTS receipt (
    id            INTEGER PRIMARY KEY,
    participant_id INTEGER NOT NULL REFERENCES participant(pid),
    device_id     INTEGER NOT NULL REFERENCES device(id),
    local_time    INTEGER NOT NULL,
    control_id    INTEGER NOT NULL REFERENCES control(id),
    visit_no      INTEGER NOT NULL,            -- 选手一路记录器给出的到访编号
    source_key    TEXT NOT NULL,               -- 来源记录标识（责任人可替换同一来源）
    is_current    INTEGER NOT NULL DEFAULT 1,
    replaced_by   INTEGER REFERENCES receipt(id),
    received_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (participant_id, source_key)
);
CREATE INDEX IF NOT EXISTS idx_receipt_pv ON receipt(participant_id, visit_no);

CREATE TABLE IF NOT EXISTS certification (
    participant_id  INTEGER NOT NULL REFERENCES participant(pid),
    route_name      TEXT NOT NULL,
    seg_index       INTEGER NOT NULL,          -- 赛段序号（从 1 起）
    status          TEXT NOT NULL CHECK (status IN ('confirmed','suspended')),
    -- 已确认时的成绩与路线版本；中止时保留旧版结论
    duration        INTEGER,
    route_version   TEXT,
    -- 中止三原因：changed（结果改变）/ indeterminate（失去确定性）/ contradiction（证据整体矛盾）
    reason          TEXT CHECK (reason IN ('changed','indeterminate','contradiction')),
    evidence_fp     TEXT NOT NULL,             -- 签认时所用现行证据指纹
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (participant_id, route_name, seg_index)
);

CREATE TABLE IF NOT EXISTS certification_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id  INTEGER NOT NULL,
    route_name      TEXT NOT NULL,
    seg_index       INTEGER NOT NULL,
    status          TEXT NOT NULL,
    duration        INTEGER,
    route_version   TEXT,
    reason          TEXT,
    evidence_fp     TEXT NOT NULL,
    recorded_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TRIGGER IF NOT EXISTS trg_cert_updated AFTER UPDATE ON certification
BEGIN
    UPDATE certification SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
    WHERE participant_id = NEW.participant_id
      AND route_name = NEW.route_name
      AND seg_index = NEW.seg_index;
END;
"""


class Database:
    """线程安全的 SQLite 封装。WAL 允许并发读；写与裁定在应用层全局串行。"""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False：HTTP 线程池配合应用层锁使用
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.commit_lock = threading.RLock()

    def commit(self) -> None:
        with self.commit_lock:
            self.conn.commit()

    def close(self) -> None:
        with self.commit_lock:
            self.conn.close()
