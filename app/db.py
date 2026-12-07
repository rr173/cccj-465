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

-- ===========================================================================
-- 接驳联程订位（定向步行赛分批搭车：班车 / 停靠点 / 组预订 / 行程腿 / 办理日志）
-- 时间均为“整场相对分钟”整数；容量按“班车相邻停靠点之间的段”单独计算。
-- ===========================================================================

-- 一场接驳：开立时规定换乘预留正整数分钟；clock_minute 是整场办理顺序中
-- 已接受实际到站分钟的不倒退水位（即“当前分钟”）。
CREATE TABLE IF NOT EXISTS shuttle_event (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT NOT NULL UNIQUE,          -- SH0001
    name              TEXT NOT NULL DEFAULT '',
    transfer_minutes  INTEGER NOT NULL,               -- 同点换乘预留分钟（正整数）
    clock_minute      INTEGER NOT NULL DEFAULT 0,     -- 实际分钟水位（办理顺序不倒退）
    status            TEXT NOT NULL DEFAULT 'open',
    request_id        TEXT,
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (transfer_minutes >= 1),
    CHECK (clock_minute >= 0)
);

-- 班车：每场最多 12 班；bus_no 场内唯一（唯一编号），seats 为座位数
CREATE TABLE IF NOT EXISTS shuttle_bus (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER NOT NULL REFERENCES shuttle_event(id),
    bus_no      TEXT NOT NULL,
    seats       INTEGER NOT NULL CHECK (seats > 0),
    ord         INTEGER NOT NULL,                     -- 登记顺序
    request_id  TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (event_id, bus_no)
);
CREATE INDEX IF NOT EXISTS idx_shbus_event ON shuttle_bus(event_id);

-- 停靠点：按 position 顺序行驶；control 必须是已有 checkpoint；
-- 同一班车不重复停靠同一检查点。est_minute 为预计到站分钟，
-- actual_minute 非空表示已依序报站；report_seq 记录办理序号。
CREATE TABLE IF NOT EXISTS shuttle_stop (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bus_id        INTEGER NOT NULL REFERENCES shuttle_bus(id),
    event_id      INTEGER NOT NULL REFERENCES shuttle_event(id),
    position      INTEGER NOT NULL,                   -- 从 1 起
    control_id    INTEGER NOT NULL REFERENCES control(id),
    est_minute    INTEGER NOT NULL CHECK (est_minute >= 0),
    actual_minute INTEGER,
    report_seq    INTEGER,
    reported_at   TEXT,
    UNIQUE (bus_id, position),
    UNIQUE (bus_id, control_id)
);
CREATE INDEX IF NOT EXISTS idx_shstop_event ON shuttle_stop(event_id);
CREATE INDEX IF NOT EXISTS idx_shstop_bus_pos ON shuttle_stop(bus_id, position);
CREATE INDEX IF NOT EXISTS idx_shstop_control ON shuttle_stop(control_id);

-- 参赛组：以组为单位预订，size 为整组人数；ord 是原订位顺序（恢复 tie-break）。
-- lifecycle: active=尚未到终点（含在乘/待安置过程）；arrived=已到终点；
--            unplaced=最近一次恢复未能安置（仍参与后续恢复）。
CREATE TABLE IF NOT EXISTS shuttle_group (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id           INTEGER NOT NULL REFERENCES shuttle_event(id),
    code               TEXT NOT NULL,                 -- 组编号/名称（场内唯一）
    size               INTEGER NOT NULL CHECK (size > 0),
    origin_control_id  INTEGER NOT NULL REFERENCES control(id),
    dest_control_id    INTEGER NOT NULL REFERENCES control(id),
    earliest           INTEGER NOT NULL CHECK (earliest >= 0),  -- 最早可上车分钟
    latest             INTEGER NOT NULL CHECK (latest >= 0),    -- 最迟到达分钟
    ord                INTEGER NOT NULL,              -- 原订位顺序，从 1 起
    lifecycle          TEXT NOT NULL DEFAULT 'active'
                       CHECK (lifecycle IN ('active','arrived','unplaced')),
    initial_booking_id INTEGER,
    request_id         TEXT,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (event_id, code)
);
CREATE INDEX IF NOT EXISTS idx_shgroup_event_ord ON shuttle_group(event_id, ord);

-- 预订（订位单）：初次订位 kind=initial；恢复安置产生 kind=recovery。
-- 一个预订含 1~2 条行程腿（直达或一次换乘）；恢复单只含余程腿。
CREATE TABLE IF NOT EXISTS shuttle_booking (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      INTEGER NOT NULL REFERENCES shuttle_event(id),
    booking_no    TEXT NOT NULL UNIQUE,               -- SB000001（全局唯一编号）
    group_id      INTEGER NOT NULL REFERENCES shuttle_group(id),
    kind          TEXT NOT NULL DEFAULT 'initial'
                  CHECK (kind IN ('initial','recovery')),
    recovery_seq  INTEGER,                            -- 触发恢复的办理序号
    trigger       TEXT,                               -- estimate_update/report/bus_register
    reason        TEXT,                               -- 断开原因（人类可读 + code）
    request_id    TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_shbook_event ON shuttle_booking(event_id);
CREATE INDEX IF NOT EXISTS idx_shbook_group ON shuttle_booking(group_id);

-- 行程腿：一条腿 = 某班车从 board 站到 alight 站，覆盖其间每个相邻段，
-- 每段都按 size 占座。status 生命周期：
--   planned   已订未上车（占座）
--   onboard   报站确认整组实到上车（继续占座至原下车站报站）
--   alighted  原下车站报站，视为下车（释放本腿各段占座）
--   missed    上车站报站但本组不在实到上车名单（未乘，释放占座）
--   released  时刻/报站变化导致余程断开，恢复时释放的未乘腿（释放占座）
CREATE TABLE IF NOT EXISTS shuttle_leg (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id          INTEGER NOT NULL REFERENCES shuttle_booking(id),
    event_id            INTEGER NOT NULL REFERENCES shuttle_event(id),
    group_id            INTEGER NOT NULL REFERENCES shuttle_group(id),
    leg_seq             INTEGER NOT NULL,             -- 本预订内顺序，从 1 起
    chain_seq           INTEGER NOT NULL,             -- 全组旅程全局顺序
    bus_id              INTEGER NOT NULL REFERENCES shuttle_bus(id),
    board_stop_id       INTEGER NOT NULL REFERENCES shuttle_stop(id),
    alight_stop_id      INTEGER NOT NULL REFERENCES shuttle_stop(id),
    board_position      INTEGER NOT NULL,
    alight_position     INTEGER NOT NULL,
    size                INTEGER NOT NULL CHECK (size > 0),
    status              TEXT NOT NULL DEFAULT 'planned'
                        CHECK (status IN ('planned','onboard','alighted','missed','released')),
    rank_key            TEXT NOT NULL,                -- 选路排序键 JSON 快照
    board_actual_minute INTEGER,
    alight_actual_minute INTEGER,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (booking_id, leg_seq),
    CHECK (alight_position > board_position)
);
CREATE INDEX IF NOT EXISTS idx_shleg_bus_status ON shuttle_leg(bus_id, status);
CREATE INDEX IF NOT EXISTS idx_shleg_group_chain ON shuttle_leg(group_id, chain_seq);
CREATE INDEX IF NOT EXISTS idx_shleg_board_stop ON shuttle_leg(board_stop_id);
CREATE INDEX IF NOT EXISTS idx_shleg_alight_stop ON shuttle_leg(alight_stop_id);

-- 场内办理顺序日志：每次成功写操作一条，seq 即“一个完整办理顺序”的序号；
-- detail_json 保存响应/恢复决策快照，供按顺序解释与对账。
CREATE TABLE IF NOT EXISTS shuttle_op (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER NOT NULL REFERENCES shuttle_event(id),
    seq         INTEGER NOT NULL,
    op_type     TEXT NOT NULL,                         -- open/register_bus/update_estimates/create_booking/report
    request_id  TEXT,
    summary     TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (event_id, seq)
);

-- ===========================================================================
-- 成绩播报（出口计时屏：公开同意编号、按屏差量页、整页确认）
-- ===========================================================================

-- 一次播报开通：绑定一条已有路线和固定要展示的赛段序号。
CREATE TABLE IF NOT EXISTS broadcast_event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,                 -- BC0001
    name        TEXT NOT NULL DEFAULT '',
    route_name  TEXT NOT NULL,
    seg_indices TEXT NOT NULL,                        -- JSON 数组，如 [1,2]
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open','closed')),
    request_id  TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- 选手的一次连续公开同意。从未公开转为 active 时发新的 broadcast_no；
-- 同一 active episode 内改名/成绩变化都沿用该编号；撤回后置 withdrawn，
-- 再次同意必须新建 episode 和新 broadcast_no。
CREATE TABLE IF NOT EXISTS broadcast_consent (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id  INTEGER NOT NULL REFERENCES broadcast_event(id) ON DELETE CASCADE,
    pid           INTEGER NOT NULL REFERENCES participant(pid),  -- 内部 ID，仅赛务侧
    episode_no    INTEGER NOT NULL,                   -- 该播报内该选手第几次同意
    broadcast_no  TEXT NOT NULL UNIQUE,               -- 屏端可见播报编号 PB000001
    display_name  TEXT NOT NULL,                      -- 公开展示名（可不同于姓名原值）
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active','withdrawn')),
    request_id    TEXT,
    granted_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    withdrawn_at  TEXT,
    UNIQUE (broadcast_id, pid, episode_no)
);
CREATE INDEX IF NOT EXISTS idx_bc_consent_bc_pid
    ON broadcast_consent(broadcast_id, pid, id);
CREATE INDEX IF NOT EXISTS idx_bc_consent_active
    ON broadcast_consent(broadcast_id, status);

-- 每块计时屏独立凭据与每页行数上限；credential 明文只在创建响应中出现一次，
-- 库里只保存 SHA-256 哈希，服务重启后原凭据仍可认证。
CREATE TABLE IF NOT EXISTS broadcast_screen (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id     INTEGER NOT NULL REFERENCES broadcast_event(id) ON DELETE CASCADE,
    name             TEXT NOT NULL DEFAULT '',
    credential_hash  TEXT NOT NULL UNIQUE,
    credential_prefix TEXT NOT NULL DEFAULT '',
    page_size_limit  INTEGER NOT NULL CHECK (page_size_limit BETWEEN 1 AND 500),
    confirmed_page_no INTEGER NOT NULL DEFAULT 0,     -- 已成功确认的最大页号
    last_claim_at    TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active','disabled'))
);
CREATE INDEX IF NOT EXISTS idx_bc_screen_broadcast
    ON broadcast_screen(broadcast_id);

-- 每屏页号单调递增；同一屏至多一个 pending（部分唯一索引强制）。
-- ops_json 中每项是 {"op":"upsert|delete","key":...,"row":...}。
CREATE TABLE IF NOT EXISTS broadcast_page (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    screen_id          INTEGER NOT NULL REFERENCES broadcast_screen(id) ON DELETE CASCADE,
    page_no            INTEGER NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending','confirmed','void')),
    ops_json           TEXT NOT NULL,
    op_count           INTEGER NOT NULL CHECK (op_count >= 0),
    ops_fingerprint    TEXT NOT NULL,
    reason             TEXT NOT NULL DEFAULT 'initial', -- initial/correction
    supersedes_page_no INTEGER,                       -- 本页纠正/取代的旧页号
    void_reason        TEXT,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    claimed_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    confirmed_at       TEXT,
    voided_at          TEXT,
    UNIQUE (screen_id, page_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_broadcast_page_one_pending
    ON broadcast_page(screen_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_bc_page_screen_status
    ON broadcast_page(screen_id, status, page_no);

-- 服务端记录的“该屏已整页确认后的画面”：active 保存公开行快照，
-- tombstone 表示该公开键已确认删除。下一次无未确认页时从此处求差量。
CREATE TABLE IF NOT EXISTS broadcast_screen_row (
    screen_id   INTEGER NOT NULL REFERENCES broadcast_screen(id) ON DELETE CASCADE,
    row_key     TEXT NOT NULL,
    state       TEXT NOT NULL CHECK (state IN ('active','tombstone')),
    row_json    TEXT,
    page_no     INTEGER NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (screen_id, row_key)
);

-- 发页投递台账：只要某公开键的 upsert 被放进过某屏的页（即使该页随后作废、
-- 从未确认），就可据此保证撤回删除只面向真正领过该行的屏幕。
CREATE TABLE IF NOT EXISTS broadcast_row_delivery (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    screen_id        INTEGER NOT NULL REFERENCES broadcast_screen(id) ON DELETE CASCADE,
    row_key          TEXT NOT NULL,
    page_no          INTEGER NOT NULL,
    op               TEXT NOT NULL CHECK (op IN ('upsert','delete')),
    delivered_upsert INTEGER NOT NULL DEFAULT 0 CHECK (delivered_upsert IN (0,1)),
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (screen_id, row_key, page_no)
);
CREATE INDEX IF NOT EXISTS idx_bc_delivery_key
    ON broadcast_row_delivery(row_key);
CREATE INDEX IF NOT EXISTS idx_bc_delivery_screen
    ON broadcast_row_delivery(screen_id, row_key);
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
