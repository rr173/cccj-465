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

-- ===========================================================================
-- 赛后奖金结算（所有金额单位均为“分”，非负整数；付款/退回金额必须为正）
-- ===========================================================================

-- 写操作请求编号幂等台账：(作用域, 请求编号) 唯一；同号同内容重放取原结果，
-- 同号不同内容报冲突。
CREATE TABLE IF NOT EXISTS write_request (
    scope         TEXT NOT NULL,
    request_id    TEXT NOT NULL,
    body_hash     TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (scope, request_id)
);

-- 发号器（批次号 / 行号 / 退回号），在全局锁与事务内递增
CREATE TABLE IF NOT EXISTS app_sequence (
    name     TEXT PRIMARY KEY,
    next_val INTEGER NOT NULL
);

-- 一场结算：开立时固定名单、路线、计奖赛段、名次奖金额与奖金池
CREATE TABLE IF NOT EXISTS settlement (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,          -- STL0001
    name             TEXT NOT NULL,
    route_name       TEXT NOT NULL,                 -- 沿用已有路线名
    seg_indices      TEXT NOT NULL,                 -- JSON 数组，纳入计奖的赛段序号（固定）
    rank_prizes      TEXT NOT NULL,                 -- JSON 对象 {"名次": 金额(分)}，未设名次按 0
    pool_total       INTEGER NOT NULL,              -- 奖金池初始额 = 各名次奖金额之和
    status           TEXT NOT NULL DEFAULT 'open',
    current_board_id INTEGER,                       -- 当前有效榜版（最新发布）
    request_id       TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (pool_total >= 0)
);

-- 结算固定参赛名单（开立后不再增减）
CREATE TABLE IF NOT EXISTS settlement_participant (
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    pid           INTEGER NOT NULL REFERENCES participant(pid),
    position      INTEGER NOT NULL,                 -- 名单顺序
    PRIMARY KEY (settlement_id, pid)
);
CREATE INDEX IF NOT EXISTS idx_stl_participant_pid
    ON settlement_participant(pid);

-- 每次明确发布一版奖金榜；同一结算至多一个 active（最新版），旧版 superseded
CREATE TABLE IF NOT EXISTS board_version (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    version_no    INTEGER NOT NULL,                -- 结算内从 1 递增
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active','superseded')),
    request_id    TEXT,
    published_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (settlement_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_board_settlement
    ON board_version(settlement_id, status);

-- 榜内每名入榜选手的名次、总秒数、分得金额与签认依据快照（原样留档）
CREATE TABLE IF NOT EXISTS board_entry (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id        INTEGER NOT NULL REFERENCES board_version(id),
    settlement_id   INTEGER NOT NULL REFERENCES settlement(id),
    pid             INTEGER NOT NULL REFERENCES participant(pid),
    rank            INTEGER NOT NULL,              -- 并列共用名次（并列组起始名次）
    rank_end        INTEGER NOT NULL,             -- 并列组占用的连续末位名次
    group_size      INTEGER NOT NULL,              -- 并列人数
    total_seconds   INTEGER NOT NULL,              -- 纳入赛段已确认时长之和
    rank_prize_total INTEGER NOT NULL,             -- 本组占用名次的奖金额之和
    base_amount     INTEGER NOT NULL,             -- 平分基数（分）
    remainder       INTEGER NOT NULL,             -- 除不尽余分（< group_size）
    remainder_bonus INTEGER NOT NULL DEFAULT 0,    -- 余分 +1 标记
    amount          INTEGER NOT NULL,              -- 最终应得（分）
    alloc_detail    TEXT NOT NULL,                 -- JSON：名次奖金/平分/余分分配明细
    basis           TEXT NOT NULL,                 -- JSON：所用现行赛段签认依据快照
    UNIQUE (board_id, pid)
);
CREATE INDEX IF NOT EXISTS idx_board_entry_pid ON board_entry(pid);

-- 发布时未入榜的名单内选手及原因（同样留档，便于追查）
CREATE TABLE IF NOT EXISTS board_exclusion (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id      INTEGER NOT NULL REFERENCES board_version(id),
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    pid           INTEGER NOT NULL REFERENCES participant(pid),
    reason        TEXT NOT NULL,                  -- missing_certification / segment_not_confirmed
    detail        TEXT NOT NULL,                   -- JSON：各赛段签认状态快照
    UNIQUE (board_id, pid)
);

-- 财务付款批次：按某一榜版提交；出单后榜版/收款人/金额固定
CREATE TABLE IF NOT EXISTS payment_batch (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    batch_no      TEXT NOT NULL UNIQUE,            -- B0001
    board_id      INTEGER NOT NULL REFERENCES board_version(id),
    request_id    TEXT,
    line_count    INTEGER NOT NULL,
    total_amount  INTEGER NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (line_count > 0),
    CHECK (total_amount > 0)
);
CREATE INDEX IF NOT EXISTS idx_batch_settlement ON payment_batch(settlement_id);

-- 批次行：每行独立编号，供本地模拟银行回执引用
CREATE TABLE IF NOT EXISTS payment_line (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES payment_batch(id),
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    line_no       TEXT NOT NULL UNIQUE,            -- PL000001
    seq           INTEGER NOT NULL,                -- 批次内序号
    pid           INTEGER NOT NULL REFERENCES participant(pid),
    amount        INTEGER NOT NULL CHECK (amount > 0),
    board_id      INTEGER NOT NULL REFERENCES board_version(id),  -- 固定榜版
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','paid','rejected')),
    result_at     TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (batch_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_line_settlement_status
    ON payment_line(settlement_id, status);
CREATE INDEX IF NOT EXISTS idx_line_pid ON payment_line(pid);

-- 银行回执原记录（可分次、乱序、重复重报；重复同结果以 duplicate=1 留痕）
CREATE TABLE IF NOT EXISTS bank_receipt (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id    INTEGER NOT NULL REFERENCES payment_line(id),
    request_id TEXT,
    result     TEXT NOT NULL CHECK (result IN ('paid','rejected')),
    bank_ref   TEXT,
    duplicate  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_receipt_line ON bank_receipt(line_id);

-- 财务登记的实收退回（必须引用原到账行；金额为正，可分次）
CREATE TABLE IF NOT EXISTS refund (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_no     TEXT NOT NULL UNIQUE,            -- RF000001
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    line_id       INTEGER NOT NULL REFERENCES payment_line(id),  -- 原到账行
    pid           INTEGER NOT NULL REFERENCES participant(pid),
    amount        INTEGER NOT NULL CHECK (amount > 0),
    reason        TEXT,
    request_id    TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_refund_settlement ON refund(settlement_id);
CREATE INDEX IF NOT EXISTS idx_refund_line ON refund(line_id);
CREATE INDEX IF NOT EXISTS idx_refund_pid ON refund(pid);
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

    def rollback(self) -> None:
        with self.commit_lock:
            self.conn.rollback()

    def close(self) -> None:
        with self.commit_lock:
            self.conn.close()
