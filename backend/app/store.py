# -*- coding: utf-8 -*-
"""SQLite 持久化层（WAL 模式）。

存什么
======
- 设备/主机快照：每个设备/主机一行，保存最近一次采集结果，便于重启后排查
  以及运维侧直接查库。
- 拓扑快照：只在拓扑内容变化时新增一行（payload_hash 对比），避免 5 秒一次
  轮询把库写爆；未变化时仅更新 captured_at。
- 健康问题：issue_id 去重，记录 first_seen / last_seen / active，已消失的问题
  标 active=0 而不是删除（保留故障时间线）。
- 告警：检测引擎输出的告警。每条告警是一个“事件生命周期”（incident）：
  ``state=active``（进行中）/ ``cleared``（已恢复）/ ``info``（一次性信息），
  同一 dedup_key 同时最多一条 active；恢复只更新状态，不再逐条新增“已清除”行
  （W3 降噪）。带 observed_at（宿主机时间）与 source_ts（NC 原始时间）两个时间基准；
  历史告警默认保留 7 天（可配置），后台定期清理。
- 指标点：(device_id, metric, interface, ts) 时序，定期按保留时长清理。

为什么不用 ORM / 连接池
=======================
MVP 数据量小（单机、5 秒一轮），标准库 sqlite3 + 每次操作短连接最简单可靠；
WAL 模式下读写并发互不阻塞。每次操作新建连接可天然避开 FastAPI 线程池
跨线程使用同一 connection 的问题。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from app.collectors.base import CollectResult
from app.models import Alert, MetricPoint, Topology, parse_speed_mbps

logger = logging.getLogger("campus_twin.store")

SCHEMA_VERSION = 11

# meta 表里属于密钥、不能出现在任何诊断输出中的键（stats() 会经 /api/health 暴露）。
SENSITIVE_META_KEYS = frozenset({"auth_secret"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS device_snapshots (
    device_id   TEXT PRIMARY KEY,
    hostname    TEXT,
    source      TEXT NOT NULL,
    captured_at REAL NOT NULL,
    data        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS topology_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at REAL NOT NULL,
    source      TEXT NOT NULL,
    node_count  INTEGER NOT NULL DEFAULT 0,
    link_count  INTEGER NOT NULL DEFAULT 0,
    payload_hash TEXT NOT NULL,
    data        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS host_snapshots (
    host_id     TEXT PRIMARY KEY,
    source      TEXT,
    captured_at REAL,
    data        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS health_issues (
    issue_id    TEXT PRIMARY KEY,
    name        TEXT,
    severity    TEXT,
    source      TEXT,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1,
    data        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_type  TEXT NOT NULL,
    severity    TEXT NOT NULL,
    title       TEXT NOT NULL,
    detail      TEXT,
    dedup_key   TEXT,
    device_id   TEXT,
    link_id     TEXT,
    issue_id    TEXT,
    created_at  REAL NOT NULL,
    source      TEXT,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    -- W3 时间基准：宿主机采集时间 vs NC 原始时间字符串
    observed_at REAL,
    source_ts   TEXT,
    -- W3 生命周期：active / cleared / info
    state       TEXT NOT NULL DEFAULT 'active',
    resolved_at REAL,
    clear_reason TEXT,
    stale_source INTEGER NOT NULL DEFAULT 0,
    -- W9 数据管理：软删除（deleted_at 非空默认不出现在列表）+ 活跃告警静默
    deleted_at  REAL,
    status      TEXT NOT NULL DEFAULT 'open',
    silenced_at REAL,
    -- v10 告警依赖抑制：非空 = 被上游设备级故障（device_unreachable/device_offline）抑制，
    -- 值为父告警的 dedup_key。展示保留（可追溯），活跃统计里单独计数。
    suppressed_by TEXT
);

CREATE TABLE IF NOT EXISTS metric_points (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   TEXT NOT NULL,
    metric      TEXT NOT NULL,
    value       REAL NOT NULL,
    unit        TEXT,
    interface   TEXT,
    ts          REAL NOT NULL,
    source      TEXT,
    tags        TEXT,
    -- W3.1 物理约束：端口速率上限（bps）与是否被钳制（旧数据为 NULL/0）
    speed_bps   REAL,
    clamped     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT
);

-- W9 场景配置：单行 JSON 文档（version 每次变更 +1，首次 GET 时 seed 默认 4 楼栋/12 设备）
CREATE TABLE IF NOT EXISTS scene_config (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    version     INTEGER NOT NULL DEFAULT 1,
    data        TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

-- 拓扑搭建助手：单行 JSON 设计文档（与 scene_config 同模式；AI 草案经 action 确认后写入）
CREATE TABLE IF NOT EXISTS topology_design (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    version     INTEGER NOT NULL DEFAULT 0,
    data        TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

-- W9 操作审计：所有写操作（告警管理 / 场景配置）记录 operator/action/target/detail
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  REAL NOT NULL,
    operator    TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT,
    detail      TEXT,
    result      TEXT
);

-- 真实运维 · 变更记录：每一次向 NC 下发的变更（含回读验证结果与回滚所需的“变更前”值）
CREATE TABLE IF NOT EXISTS change_records (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    operator    TEXT NOT NULL,
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    status      TEXT NOT NULL,
    payload     TEXT NOT NULL,
    before      TEXT,
    result      TEXT,
    error       TEXT
);

-- 真实运维 · 故障单：由告警自动创建，认领/解决/关闭带时间线（MTTA / MTTR 由时间戳得出）
CREATE TABLE IF NOT EXISTS incidents (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key        TEXT,
    title            TEXT NOT NULL,
    severity         TEXT NOT NULL,
    status           TEXT NOT NULL,
    alert_type       TEXT,
    device_id        TEXT,
    opened_at        REAL NOT NULL,
    -- SLA / 超时升级的计时起点：建单时等于 opened_at，平台采不到数据的时段整体后移
    clock_at         REAL,
    acknowledged_at  REAL,
    resolved_at      REAL,
    closed_at        REAL,
    assignee         TEXT,
    sla_minutes      INTEGER,
    escalation_level INTEGER NOT NULL DEFAULT 0,
    escalated_at     REAL,
    sla_breached_at  REAL,
    resolution       TEXT,
    timeline         TEXT NOT NULL,
    -- 复盘里由人确认的"判断"部分（类别 / 根因 / 改进项…，JSON）；事实部分每次读取时现算，不落库
    postmortem       TEXT
);

-- 真实运维 · 维护窗口：窗口内匹配对象的告警只记录、不通知、不建故障单
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    scope       TEXT NOT NULL,
    starts_at   REAL NOT NULL,
    ends_at     REAL NOT NULL,
    repeat_mode TEXT NOT NULL DEFAULT 'none',
    enabled     INTEGER NOT NULL DEFAULT 1,
    note        TEXT,
    operator    TEXT,
    created_at  REAL NOT NULL
);

-- 可用率的分母：每分钟一行，记平台在这一分钟里真正采集到数据的时间，按对象类别分列。
-- 某一轮 /host 接口失败时主机这轮等于没看到，所以主机与设备各记各的；
-- 平台没运行、NC 不可达的时间不算"观测到可用"，也不进分母。
CREATE TABLE IF NOT EXISTS observation_log (
    bucket_start  INTEGER PRIMARY KEY,
    device_sec    REAL NOT NULL DEFAULT 0,
    host_sec      REAL NOT NULL DEFAULT 0,
    link_sec      REAL NOT NULL DEFAULT 0
);

-- 不可用时长账本：每分钟 × 每个对象（device / host / link）一行。
-- 每轮成功采集时，此刻仍活跃的不可用类告警对应的对象累加"距上一轮的时间"。
-- 单独记账而不是从告警历史反推：告警明细只保留 ALERT_RETENTION_DAYS 天，账本可以留很久。
CREATE TABLE IF NOT EXISTS downtime_log (
    bucket_start  INTEGER NOT NULL,
    entity_type   TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    entity_name   TEXT,
    down_sec      REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_start, entity_type, entity_id)
);

-- 安全资产基线：MAC 为主键，known = 白名单，pending = 待确认，ignored = 忽略。
-- 基线位置（hostname/ip/device/interface）与最近一次观测（last_*）分开存：
-- 主机换端口/换 IP 时基线不动，管理员确认后才把 last_* 固化为新基线。
CREATE TABLE IF NOT EXISTS security_assets (
    mac              TEXT PRIMARY KEY,
    status           TEXT NOT NULL DEFAULT 'pending',
    source           TEXT NOT NULL DEFAULT 'learned',
    hostname         TEXT,
    ip               TEXT,
    device_id        TEXT,
    device_name      TEXT,
    interface        TEXT,
    last_hostname    TEXT,
    last_ip          TEXT,
    last_device_id   TEXT,
    last_device_name TEXT,
    last_interface   TEXT,
    first_seen       REAL NOT NULL,
    last_seen        REAL NOT NULL,
    updated_at       REAL NOT NULL
);

-- 登录与角色：本地账号（用户名 ASCII、PBKDF2 口令、角色、令牌版本）。
-- 改密码 / 停用账号把 token_version +1，该用户签发的所有会话令牌立即失效。
CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    display_name  TEXT,
    role          TEXT NOT NULL DEFAULT 'viewer',
    password_hash TEXT NOT NULL,
    token_version INTEGER NOT NULL DEFAULT 0,
    disabled      INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL,
    updated_at    REAL
);

CREATE INDEX IF NOT EXISTS idx_topology_captured ON topology_snapshots(captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_issues_active ON health_issues(active, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_metrics_device_ts ON metric_points(device_id, ts);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON metric_points(ts);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_changes_created ON change_records(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_dedup ON incidents(dedup_key);
CREATE INDEX IF NOT EXISTS idx_security_assets_status ON security_assets(status, last_seen DESC);
"""


def _like_pattern(text: str) -> str:
    """关键字子串匹配用的 LIKE 模式；转义 LIKE 自己的通配符，用户输入的 % _ 按字面匹配。"""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%{}%".format(escaped)


def _audit_where(
    *,
    action: Optional[str] = None,
    operator: Optional[str] = None,
    result: Optional[str] = None,
    since: Optional[float] = None,
    until: Optional[float] = None,
    keyword: Optional[str] = None,
    prefixes: Sequence[str] = (),
) -> Tuple[str, List[Any]]:
    """审计查询的 WHERE 子句与参数（列表、计数、筛选项共用，保证口径一致）。"""
    clauses: List[str] = ["1=1"]
    params: List[Any] = []
    if action:
        clauses.append("action=?")
        params.append(str(action))
    if prefixes:
        clauses.append("({})".format(" OR ".join("action LIKE ?" for _ in prefixes)))
        params.extend("{}.%".format(prefix) for prefix in prefixes)
    if operator:
        clauses.append("operator=?")
        params.append(str(operator))
    if result:
        clauses.append("result=?")
        params.append(str(result))
    if since is not None:
        clauses.append("created_at>=?")
        params.append(float(since))
    if until is not None:
        clauses.append("created_at<=?")
        params.append(float(until))
    text = (keyword or "").strip()
    if text:
        pattern = _like_pattern(text)
        clauses.append("(target LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\')")
        params.extend([pattern, pattern])
    return " WHERE " + " AND ".join(clauses), params


def _unique_entities(entities: Sequence[Any], id_attr: str, fallback_attr: str) -> List[Any]:
    """按实体键去重，保留首次出现的条目。

    NC 会把同一主机返回两条，也会给未验证的设备返回空 id；快照表以 id 为主键，
    重复的键会让整轮入库连同告警一起回滚。id 为空时改用备用键，避免这些条目互相覆盖。
    """
    seen: Set[str] = set()
    unique: List[Any] = []
    for entity in entities:
        key = getattr(entity, id_attr, None) or getattr(entity, fallback_attr, None)
        if key in seen:
            continue
        seen.add(key)
        unique.append(entity)
    return unique


def _split_minutes(start: float, seconds: float) -> List[Tuple[int, float]]:
    """把 ``[start, start+seconds)`` 按分钟桶切开：``[(分钟桶起点, 落在该桶内的秒数)]``。"""
    pieces: List[Tuple[int, float]] = []
    cursor = float(start)
    end = cursor + float(seconds)
    while cursor < end:
        boundary = int(cursor // 60.0) * 60 + 60
        pieces.append((boundary - 60, min(float(boundary), end) - cursor))
        cursor = float(boundary)
    return pieces


class Store:
    """SQLite 存取封装（同步接口，调用方在事件循环里直接调用，单次写 < 1ms）。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).resolve().parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 连接 / 建表
    # ------------------------------------------------------------------ #
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """建表 + 迁移历史库 + 记录 schema 版本（幂等，可重复调用）。"""
        with self._db() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
        logger.info("SQLite 已就绪：%s（WAL，schema v%d）", self.db_path, SCHEMA_VERSION)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """历史库幂等迁移。

        - v1 -> v2：alerts 增加 W3 时间基准/生命周期字段；
        - v2 -> v3：metric_points 增加 W3.1 物理约束字段（speed_bps / clamped）。
        迁移只 ADD COLUMN / 回填，不删除任何历史行。
        """
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(alerts)").fetchall()
        }
        additions = (
            ("observed_at", "REAL"),
            ("source_ts", "TEXT"),
            ("state", "TEXT NOT NULL DEFAULT 'active'"),
            ("resolved_at", "REAL"),
            ("clear_reason", "TEXT"),
            ("stale_source", "INTEGER NOT NULL DEFAULT 0"),
        )
        for name, ddl in additions:
            if name not in columns:
                conn.execute("ALTER TABLE alerts ADD COLUMN {} {}".format(name, ddl))
        conn.execute("UPDATE alerts SET observed_at=created_at WHERE observed_at IS NULL")
        conn.execute("UPDATE alerts SET state='active' WHERE state IS NULL")
        # 依赖新列的索引放在迁移之后创建（旧库 ALTER 前不能建）
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_alerts_state ON alerts(state, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_alerts_dedup ON alerts(dedup_key, state)"
        )

        # v2 -> v3：metric_points 物理约束字段
        metric_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(metric_points)").fetchall()
        }
        metric_additions = (
            ("speed_bps", "REAL"),
            ("clamped", "INTEGER NOT NULL DEFAULT 0"),
        )
        for name, ddl in metric_additions:
            if name not in metric_columns:
                conn.execute(
                    "ALTER TABLE metric_points ADD COLUMN {} {}".format(name, ddl)
                )
        # 旧指标点没有端口速率上下文：尽量用最近一次拓扑快照回填 speed_bps，
        # 并把历史上因“速率单位解析错误”产生的超物理上限值钳制回去（W3.1）。
        self._backfill_metric_speed(conn)

        # v3 -> v4：告警数据管理字段（软删除 / 静默）；scene_config/audit_log 由
        # SCHEMA_SQL 的 CREATE TABLE IF NOT EXISTS 负责创建。迁移只加列不回删数据。
        alert_columns_v4 = {
            row["name"] for row in conn.execute("PRAGMA table_info(alerts)").fetchall()
        }
        alert_additions_v4 = (
            ("deleted_at", "REAL"),
            ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ("silenced_at", "REAL"),
        )
        for name, ddl in alert_additions_v4:
            if name not in alert_columns_v4:
                conn.execute("ALTER TABLE alerts ADD COLUMN {} {}".format(name, ddl))
        conn.execute("UPDATE alerts SET status='open' WHERE status IS NULL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_alerts_deleted ON alerts(deleted_at)"
        )

        # v4 -> v5：变更记录 / 故障单 / 维护窗口三张表由 SCHEMA_SQL 的
        # CREATE TABLE IF NOT EXISTS 建好；告警的维护窗口抑制是读取时动态计算的，不加列。

        # v5 -> v6：故障单增加计时起点 clock_at（SLA / 升级从建单时刻起算，
        # 平台采不到数据的时段顺延）。存量故障单的计时起点就是它们的建单时刻。
        incident_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(incidents)").fetchall()
        }
        if "clock_at" not in incident_columns:
            conn.execute("ALTER TABLE incidents ADD COLUMN clock_at REAL")
        conn.execute("UPDATE incidents SET clock_at=opened_at WHERE clock_at IS NULL")

        # v6 -> v7：故障单增加复盘列 postmortem（JSON，可空；老单没有复盘就是 NULL）
        if "postmortem" not in incident_columns:
            conn.execute("ALTER TABLE incidents ADD COLUMN postmortem TEXT")

        # v7 -> v8：可用率账本（observation_log / downtime_log）两张表由 SCHEMA_SQL 的
        # CREATE TABLE IF NOT EXISTS 建好，没有存量数据可回填——可用率从升级后开始累计。

        # v8 -> v9：users 表（登录与角色）由 SCHEMA_SQL 建好；初始管理员由 AuthService
        # 在启动时 seed（表为空才建，口令来自 ADMIN_INITIAL_PASSWORD）。

        # v9 -> v10：告警依赖抑制列 suppressed_by（父告警 dedup_key，可空）。
        # 存量告警保持 NULL（未抑制），下一轮检测会重新计算。
        alert_columns_v10 = {
            row["name"] for row in conn.execute("PRAGMA table_info(alerts)").fetchall()
        }
        if "suppressed_by" not in alert_columns_v10:
            conn.execute("ALTER TABLE alerts ADD COLUMN suppressed_by TEXT")

        # v10 -> v11：安全资产基线 security_assets 由 SCHEMA_SQL 的
        # CREATE TABLE IF NOT EXISTS 建好；首次运行时由 SecurityDetector 用
        # 当前 /host 主机做 baseline seed，不需要迁移存量数据。

    def _backfill_metric_speed(self, conn: sqlite3.Connection) -> None:
        """迁移回填：用最近拓扑快照为历史指标补 speed_bps，并钳制越界旧值。

        背景：W3.1 之前端口速率单位被误当成 Mbps（NC 实际是 Kbps），历史
        ``if_in_bps`` 可能高达 1.5e10 而端口只有 100Mbps。迁移时按当前拓扑的
        真实端口速率回填 ``speed_bps`` 并把 value 钳制到上限（clamped=1），
        保证 ``/api/metrics`` 历史+新数据都满足 bps <= speed_bps。
        """
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(metric_points)").fetchall()
        }
        if "speed_bps" not in columns:
            return
        row = conn.execute(
            "SELECT data FROM topology_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return
        try:
            topology = Topology.model_validate_json(row["data"])
        except Exception:  # noqa: BLE001 - 旧快照格式异常时跳过回填
            return
        # (link_id, device_id, interface) -> speed_bps
        port_speeds: Dict[Any, float] = {}
        for link in topology.links:
            start = parse_speed_mbps(link.start_port_speed)
            end = parse_speed_mbps(link.end_port_speed)
            if start and link.start_port_name:
                port_speeds[(link.id, link.source, link.start_port_name)] = start * 1_000_000.0
            if end and link.end_port_name:
                port_speeds[(link.id, link.target, link.end_port_name)] = end * 1_000_000.0
        if not port_speeds:
            return

        legacy_rows = conn.execute(
            "SELECT id, device_id, metric, value, interface, tags FROM metric_points "
            "WHERE speed_bps IS NULL AND metric IN "
            "('if_in_bps','if_out_bps','if_utilization_pct')"
        ).fetchall()
        updated = 0
        clamped_count = 0
        for item in legacy_rows:
            try:
                tags = json.loads(item["tags"] or "{}")
            except (TypeError, ValueError):
                tags = {}
            link_id = tags.get("link_id")
            speed_bps = port_speeds.get(
                (link_id, item["device_id"], item["interface"])
            )
            if speed_bps is None and link_id:
                # 端口名对不上时：用同链路同接口名 / 该链路任意端口上限兜底
                candidates = [
                    value
                    for (candidate_link, _device, port), value in port_speeds.items()
                    if candidate_link == link_id and port == item["interface"]
                ]
                if not candidates:
                    candidates = [
                        value
                        for (candidate_link, _device, _port), value in port_speeds.items()
                        if candidate_link == link_id
                    ]
                if candidates:
                    speed_bps = max(candidates)
            if not speed_bps:
                continue
            value = float(item["value"])
            if item["metric"] == "if_utilization_pct":
                new_value = min(max(value, 0.0), 100.0)
                was_clamped = value > 100.0
            else:
                new_value = min(max(value, 0.0), speed_bps)
                was_clamped = value > speed_bps
            conn.execute(
                "UPDATE metric_points SET value=?, speed_bps=?, clamped=? WHERE id=?",
                (
                    new_value,
                    speed_bps,
                    1 if was_clamped else 0,
                    item["id"],
                ),
            )
            updated += 1
            if was_clamped:
                clamped_count += 1
        if updated:
            logger.info(
                "迁移回填历史指标 speed_bps：%d 条（其中 %d 条超物理上限已钳制）",
                updated,
                clamped_count,
            )

    def journal_mode(self) -> str:
        """返回当前 journal_mode（测试用来确认 WAL 生效）。"""
        with self._db() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else ""

    # ------------------------------------------------------------------ #
    # 快照
    # ------------------------------------------------------------------ #
    def save_snapshot(self, result: CollectResult) -> None:
        """保存一轮采集快照（设备/主机覆盖式，拓扑按内容变化追加）。"""
        captured_at = result.collected_at
        with self._db() as conn:
            # 设备/主机用“快照覆盖”语义：当轮没出现的设备不再留在最新快照里。
            # 两张表都以 id 为主键：数据源一旦返回重复条目，整轮入库会连同告警一起回滚，
            # 所以写入前再按实体键去重一次（采集器已去重，这里是兜底）。
            devices = _unique_entities(result.devices, "id", "management_ip")
            hosts = _unique_entities(result.hosts, "id", "ip")
            conn.execute("DELETE FROM device_snapshots")
            conn.executemany(
                "INSERT INTO device_snapshots(device_id, hostname, source, captured_at, data) "
                "VALUES(?, ?, ?, ?, ?)",
                [
                    (
                        device.id,
                        device.hostname,
                        device.source,
                        captured_at,
                        device.model_dump_json(),
                    )
                    for device in devices
                ],
            )
            conn.execute("DELETE FROM host_snapshots")
            conn.executemany(
                "INSERT INTO host_snapshots(host_id, source, captured_at, data) VALUES(?, ?, ?, ?)",
                [
                    (host.id, host.source, captured_at, host.model_dump_json())
                    for host in hosts
                ],
            )

            topology_payload = result.topology.model_dump_json()
            # captured_at 每轮都变，哈希时必须排除，否则“内容不变不新增”永远不成立，
            # 表会以每轮一行的速度增长（2026-11-26 实测 15000+ 行，占库一半以上）。
            content = result.topology.model_dump_json(exclude={"captured_at"})
            payload_hash = hashlib.sha1(content.encode("utf-8")).hexdigest()
            last = conn.execute(
                "SELECT id, payload_hash FROM topology_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if last is None or last["payload_hash"] != payload_hash:
                conn.execute(
                    "INSERT INTO topology_snapshots"
                    "(captured_at, source, node_count, link_count, payload_hash, data) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (
                        captured_at,
                        result.topology.source,
                        len(result.topology.nodes),
                        len(result.topology.links),
                        payload_hash,
                        topology_payload,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE topology_snapshots SET captured_at=? WHERE id=?",
                    (captured_at, last["id"]),
                )

            # 健康问题：先全部置非活跃，再把本轮出现的置回活跃（保留历史时间线）。
            conn.execute("UPDATE health_issues SET active=0 WHERE active=1")
            conn.executemany(
                "INSERT INTO health_issues"
                "(issue_id, name, severity, source, first_seen, last_seen, active, data) "
                "VALUES(?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(issue_id) DO UPDATE SET "
                "name=excluded.name, severity=excluded.severity, "
                "last_seen=excluded.last_seen, active=1, data=excluded.data",
                [
                    (
                        issue.issue_id,
                        issue.issue_name,
                        issue.severity,
                        issue.source,
                        issue.first_seen,
                        issue.last_seen,
                        issue.model_dump_json(),
                    )
                    for issue in result.issues
                ],
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('last_snapshot_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(captured_at),),
            )
            if result.hosts_observed_at is not None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('last_hosts_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(result.hosts_observed_at),),
                )

    def last_snapshot_at(self) -> Optional[float]:
        """最近一次成功入库的时刻（``meta.last_snapshot_at``）；还没有记录时返回 None。

        平台重启后用它判断"上一轮采集是多久以前"，故障单的 SLA / 升级计时据此跳过
        没有采集到数据的时段。
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='last_snapshot_at'"
            ).fetchone()
        if row is None:
            return None
        try:
            return float(row["value"])
        except (TypeError, ValueError):
            return None

    def get_meta(self, key: str) -> Optional[str]:
        """读一个 meta 键值（auth_secret 等服务自管的小状态）。"""
        with self._db() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (str(key),)).fetchone()
        return str(row["value"]) if row is not None and row["value"] is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._db() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)),
            )

    # ------------------------------------------------------------------ #
    # 安全资产基线（非法接入 / 位置变化检测）
    # ------------------------------------------------------------------ #
    def load_security_assets(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """安全资产列表；status 为空或 all 时返回全部，按最近观测倒序。"""
        sql = "SELECT * FROM security_assets"
        params: List[Any] = []
        if status and status != "all":
            sql += " WHERE status=?"
            params.append(str(status))
        sql += " ORDER BY last_seen DESC, mac"
        with self._db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def get_security_asset(self, mac: str) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM security_assets WHERE mac=?", (str(mac).upper(),)
            ).fetchone()
        return dict(row) if row is not None else None

    def upsert_security_asset(self, asset: Dict[str, Any]) -> None:
        """写入或更新一条资产（mac 必须存在）。"""
        fields = (
            "mac", "status", "source", "hostname", "ip", "device_id", "device_name",
            "interface", "last_hostname", "last_ip", "last_device_id",
            "last_device_name", "last_interface", "first_seen", "last_seen", "updated_at",
        )
        values = [asset.get(field) for field in fields]
        placeholders = ", ".join("?" for _ in fields)
        updates = ", ".join(
            "{}=excluded.{}".format(field, field) for field in fields if field != "mac"
        )
        with self._db() as conn:
            conn.execute(
                "INSERT INTO security_assets ({}) VALUES({}) "
                "ON CONFLICT(mac) DO UPDATE SET {}".format(
                    ", ".join(fields), placeholders, updates
                ),
                values,
            )

    def update_security_asset(self, mac: str, fields: Dict[str, Any]) -> int:
        """按 MAC 更新指定字段，返回受影响行数（不存在时为 0）。"""
        allowed = {
            "status", "source", "hostname", "ip", "device_id", "device_name",
            "interface", "last_hostname", "last_ip", "last_device_id",
            "last_device_name", "last_interface", "first_seen", "last_seen", "updated_at",
        }
        patch = {key: value for key, value in (fields or {}).items() if key in allowed}
        if not patch:
            return 0
        assignments = ", ".join("{}=?".format(key) for key in patch)
        params = list(patch.values()) + [str(mac).upper()]
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE security_assets SET {} WHERE mac=?".format(assignments), params
            )
            return cursor.rowcount or 0

    def security_asset_counts(self) -> Dict[str, int]:
        """资产状态计数：{total, known, pending, ignored}。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM security_assets GROUP BY status"
            ).fetchall()
        counts = {"known": 0, "pending": 0, "ignored": 0}
        for row in rows:
            counts[str(row["status"])] = int(row["cnt"])
        counts["total"] = sum(counts.values())
        return counts

    def load_latest_devices(self) -> List[Dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT data FROM device_snapshots ORDER BY hostname"
            ).fetchall()
        return [json.loads(row["data"]) for row in rows]

    def load_latest_hosts(self) -> List[Dict[str, Any]]:
        """最近一轮主机快照（含 ping_status / last_seen，验证新鲜度用）。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT data, captured_at FROM host_snapshots ORDER BY host_id"
            ).fetchall()
        hosts = []
        for row in rows:
            item = json.loads(row["data"])
            item["snapshot_captured_at"] = row["captured_at"]
            hosts.append(item)
        return hosts

    # ------------------------------------------------------------------ #
    # 告警
    # ------------------------------------------------------------------ #
    # 告警表全部列（读写共用，避免字段漏写）
    _ALERT_COLUMNS = (
        "alert_type, severity, title, detail, dedup_key, device_id, link_id, "
        "issue_id, created_at, source, acknowledged, observed_at, source_ts, "
        "state, resolved_at, clear_reason, stale_source, deleted_at, status, "
        "silenced_at, suppressed_by"
    )

    def save_alerts(self, alerts: Iterable[Alert]) -> int:
        """保存告警事件（兼容旧接口；新代码建议用 save_alert_events）。"""
        return self.save_alert_events(alerts)

    def save_alert_events(self, alerts: Iterable[Alert]) -> int:
        """批量写入告警事件（state 由 Alert.state 决定：active/cleared/info）。"""
        items = list(alerts)
        if not items:
            return 0
        with self._db() as conn:
            conn.executemany(
                "INSERT INTO alerts ({}) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)".format(
                    self._ALERT_COLUMNS
                ),
                [
                    (
                        alert.alert_type,
                        alert.severity,
                        alert.title,
                        alert.detail,
                        alert.dedup_key,
                        alert.device_id,
                        alert.link_id,
                        alert.issue_id,
                        alert.observed_at or alert.created_at,
                        alert.source,
                        1 if alert.acknowledged else 0,
                        alert.observed_at or alert.created_at,
                        alert.source_ts,
                        alert.state or "active",
                        alert.resolved_at,
                        alert.clear_reason,
                        1 if alert.stale_source else 0,
                        alert.deleted_at,
                        alert.status or "open",
                        alert.silenced_at,
                        alert.suppressed_by,
                    )
                    for alert in items
                ],
            )
        return len(items)

    def load_active_alerts(self) -> List[Alert]:
        """加载当前仍在 active 的告警（检测引擎用于去重与恢复判定）。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM alerts WHERE state='active' AND deleted_at IS NULL "
                "ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [Alert.model_validate(dict(row)) for row in rows]

    def load_stale_source_keys(self) -> Set[str]:
        """已按 stale_source 判定恢复、但 NC 记录可能仍在的 dedup_key 集合。

        用于抑制“NC issue 持续存在 → 每轮重新生成 issue 告警”的抖动；只有
        NC issue 消失、或目标 host/device 再次故障时才允许重新告警。
        """
        with self._db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT dedup_key FROM alerts "
                "WHERE state='cleared' AND stale_source=1 AND dedup_key IS NOT NULL "
                "AND deleted_at IS NULL"
            ).fetchall()
        return {row["dedup_key"] for row in rows}

    def active_alert(self, dedup_key: str) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE dedup_key=? AND state='active' "
                "AND deleted_at IS NULL ORDER BY id DESC LIMIT 1",
                (dedup_key,),
            ).fetchone()
        return _row_to_alert_dict(row) if row is not None else None

    def update_alert_suppressions(self, mapping: Dict[str, Optional[str]]) -> int:
        """批量更新 active 告警的依赖抑制标记（dedup_key -> 父 dedup_key / None）。

        只更新值发生变化的行；父级恢复后传 ``None`` 清空。返回实际更新条数。
        """
        if not mapping:
            return 0
        changed = 0
        with self._db() as conn:
            for key, parent in mapping.items():
                cursor = conn.execute(
                    "UPDATE alerts SET suppressed_by=? "
                    "WHERE dedup_key=? AND state='active' AND deleted_at IS NULL "
                    "AND IFNULL(suppressed_by, '') != ?",
                    (parent, key, parent or ""),
                )
                changed += cursor.rowcount
        return changed

    def last_silenced_at(self, dedup_key: str) -> Optional[float]:
        """该 dedup_key 最近一次被静默的时间戳（不论该行后来是否恢复/删除）。

        同源告警复发时（旧行已 cleared、新行重新 active），pipeline 用它判断
        "静默后 1 小时内同源复发不再发通知"；从未静默过返回 None。
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT MAX(silenced_at) AS last_silenced FROM alerts "
                "WHERE dedup_key=? AND silenced_at IS NOT NULL",
                (dedup_key,),
            ).fetchone()
        if row is None or row["last_silenced"] is None:
            return None
        return float(row["last_silenced"])

    def resolve_alert(
        self,
        dedup_key: str,
        observed_at: float,
        reason: str = "",
        stale_source: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """把某 dedup_key 的 active 告警置为 cleared（恢复），返回更新后的行。

        同一 dedup_key 同时最多一条 active；恢复只改状态，不新增“已清除”噪声行。
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE dedup_key=? AND state='active' "
                "ORDER BY id DESC LIMIT 1",
                (dedup_key,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE alerts SET state='cleared', resolved_at=?, clear_reason=?, "
                "stale_source=? WHERE id=?",
                (
                    observed_at,
                    reason[:500],
                    1 if stale_source else 0,
                    row["id"],
                ),
            )
            updated = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (row["id"],)
            ).fetchone()
        return dict(updated) if updated is not None else None

    def get_alert(self, alert_id: int) -> Optional[Dict[str, Any]]:
        """按 id 读取单条告警（含已软删除行，调用方自行判断）。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (int(alert_id),)
            ).fetchone()
        return _row_to_alert_dict(row) if row is not None else None

    def soft_delete_alert(
        self, alert_id: int, deleted_at: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """软删除（deleted_at 置为当前时间），返回更新后的行；已删/不存在返回 None。"""
        stamp = time.time() if deleted_at is None else float(deleted_at)
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=? AND deleted_at IS NULL",
                (int(alert_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE alerts SET deleted_at=? WHERE id=?", (stamp, int(alert_id))
            )
            updated = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (int(alert_id),)
            ).fetchone()
        return _row_to_alert_dict(updated) if updated is not None else None

    def restore_alert(self, alert_id: int) -> Optional[Dict[str, Any]]:
        """撤销软删除（deleted_at 置空）；未被删除/不存在返回 None。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=? AND deleted_at IS NOT NULL",
                (int(alert_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE alerts SET deleted_at=NULL WHERE id=?", (int(alert_id),)
            )
            updated = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (int(alert_id),)
            ).fetchone()
        return _row_to_alert_dict(updated) if updated is not None else None

    def silence_alert(
        self, alert_id: int, silenced_at: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """静默活跃告警（status=silenced，不删除、不改 state）；非 active 返回 None。"""
        stamp = time.time() if silenced_at is None else float(silenced_at)
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=? AND deleted_at IS NULL AND state='active'",
                (int(alert_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE alerts SET status='silenced', silenced_at=? WHERE id=?",
                (stamp, int(alert_id)),
            )
            updated = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (int(alert_id),)
            ).fetchone()
        return _row_to_alert_dict(updated) if updated is not None else None

    def clear_alerts(self, scope: str = "cleared", before: Optional[float] = None) -> int:
        """批量软删除（只允许 cleared/info，active 永不删除）。

        scope:
        - ``cleared``      : 仅 state='cleared'（前端“清空已恢复”）
        - ``all_cleared``  : state IN ('cleared','info')（连同 info 一次性事件一起清理）
        ``before``（可选）: 只删除 observed_at < before 的记录。
        """
        states = ["cleared"] if scope == "cleared" else ["cleared", "info"]
        placeholders = ", ".join("?" for _ in states)
        sql = (
            "UPDATE alerts SET deleted_at=? WHERE state IN ({}) "
            "AND deleted_at IS NULL AND state != 'active'"
        ).format(placeholders)
        params: List[Any] = [time.time()] + states
        if before is not None:
            sql += " AND COALESCE(observed_at, created_at) < ?"
            params.append(float(before))
        with self._db() as conn:
            cursor = conn.execute(sql, params)
            return cursor.rowcount or 0

    def ack_alerts(self, alert_ids: List[int]) -> int:
        """整组确认：把给定告警 id 的 acknowledged 置 1（不改变 active/state）。"""
        ids = [int(item) for item in alert_ids if item is not None]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE alerts SET acknowledged=1 WHERE id IN ({}) "
                "AND deleted_at IS NULL".format(placeholders),
                ids,
            )
            return cursor.rowcount or 0

    # ------------------------------------------------------------------ #
    # 操作审计（W9）
    # ------------------------------------------------------------------ #
    def add_audit(
        self,
        operator: str,
        action: str,
        target: str = "",
        detail: Any = "",
        result: str = "ok",
    ) -> None:
        """记录一条写操作审计（operator/action/target/detail/result/时间）。"""
        if not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False, sort_keys=True)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO audit_log(created_at, operator, action, target, detail, result) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (time.time(), str(operator), str(action), str(target), detail, str(result)),
            )

    def load_audit(
        self,
        limit: int = 100,
        action: Optional[str] = None,
        operator: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """审计列表（时间倒序，可按 action/operator 过滤）。分页 / 更多筛选见 query_audit。"""
        return self.query_audit(limit=limit, action=action, operator=operator)["items"]

    def query_audit(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        action: Optional[str] = None,
        operator: Optional[str] = None,
        result: Optional[str] = None,
        since: Optional[float] = None,
        until: Optional[float] = None,
        keyword: Optional[str] = None,
        prefixes: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """审计查询（时间倒序 + 分页）：``{"total": 符合条件的总数, "items": 本页记录}``。"""
        where, params = _audit_where(
            action=action, operator=operator, result=result, since=since, until=until,
            keyword=keyword, prefixes=prefixes,
        )
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM audit_log" + where, params).fetchone()[0]
            rows = conn.execute(
                "SELECT id, created_at, operator, action, target, detail, result FROM audit_log"
                + where + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, max(1, min(int(limit), 1000)), max(0, int(offset))],
            ).fetchall()
        return {"total": int(total), "items": [dict(row) for row in rows]}

    def audit_facets(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        keyword: Optional[str] = None,
    ) -> Dict[str, Any]:
        """筛选项的候选与计数。

        只按时间 / 关键字收窄，不看动作、操作人、结果这几个筛选——这样下拉里显示的是
        "放宽这一项后能有多少条"，切换筛选项时数字才有参照意义。
        """
        where, params = _audit_where(since=since, until=until, keyword=keyword)
        with self._db() as conn:
            actions = conn.execute(
                "SELECT action, COUNT(*) AS n FROM audit_log" + where
                + " GROUP BY action ORDER BY n DESC, action",
                params,
            ).fetchall()
            operators = conn.execute(
                "SELECT operator, COUNT(*) AS n FROM audit_log" + where
                + " GROUP BY operator ORDER BY n DESC, operator",
                params,
            ).fetchall()
            results = conn.execute(
                "SELECT result, COUNT(*) AS n FROM audit_log" + where + " GROUP BY result",
                params,
            ).fetchall()
            latest = conn.execute("SELECT MAX(created_at) FROM audit_log" + where, params).fetchone()
        return {
            "actions": [{"action": row["action"], "count": row["n"]} for row in actions],
            "operators": [{"operator": row["operator"], "count": row["n"]} for row in operators],
            "results": {str(row["result"] or ""): row["n"] for row in results},
            "total": sum(int(row["n"]) for row in results),
            "latest_at": latest[0] if latest is not None else None,
        }

    # ------------------------------------------------------------------ #
    # 场景配置存储（W9）
    # ------------------------------------------------------------------ #
    def load_scene_document(self) -> Optional[Dict[str, Any]]:
        """读取 scene_config 单行 JSON 文档；未 seed 返回 None。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT version, data, updated_at FROM scene_config WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        try:
            document = json.loads(row["data"])
        except (TypeError, ValueError):
            return None
        document["version"] = int(row["version"])
        document["updated_at"] = row["updated_at"]
        return document

    def save_scene_document(self, document: Dict[str, Any]) -> None:
        """写入 scene_config（单行 upsert），version 由调用方维护。"""
        payload = json.dumps(document, ensure_ascii=False, sort_keys=True)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO scene_config(id, version, data, updated_at) VALUES(1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET version=excluded.version, "
                "data=excluded.data, updated_at=excluded.updated_at",
                (
                    int(document.get("version", 1)),
                    payload,
                    float(document.get("updated_at", time.time())),
                ),
            )

    def scene_version(self) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT version FROM scene_config WHERE id=1").fetchone()
        return int(row["version"]) if row is not None else 0

    # ------------------------------------------------------------------ #
    # 拓扑搭建助手：设计文档（与 scene_config 同款单行 JSON 模式）
    # ------------------------------------------------------------------ #
    def load_topology_design(self) -> Optional[Dict[str, Any]]:
        """读取 topology_design 单行 JSON 文档；未保存过返回 None。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT version, data, updated_at FROM topology_design WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        try:
            document = json.loads(row["data"])
        except (TypeError, ValueError):
            return None
        document["version"] = int(row["version"])
        document["updated_at"] = row["updated_at"]
        return document

    def save_topology_design(self, document: Dict[str, Any]) -> None:
        """写入 topology_design（单行 upsert），version 由调用方维护。"""
        payload = json.dumps(document, ensure_ascii=False, sort_keys=True)
        with self._db() as conn:
            conn.execute(
                "INSERT INTO topology_design(id, version, data, updated_at) VALUES(1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET version=excluded.version, "
                "data=excluded.data, updated_at=excluded.updated_at",
                (
                    int(document.get("version", 1)),
                    payload,
                    float(document.get("updated_at", time.time())),
                ),
            )

    def topology_design_version(self) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT version FROM topology_design WHERE id=1").fetchone()
        return int(row["version"]) if row is not None else 0

    def load_alerts(
        self,
        limit: int = 100,
        severity: Optional[str] = None,
        state: Optional[str] = None,
        include_deleted: bool = False,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """查询告警历史（时间倒序）。

        - ``state``：``active`` / ``cleared`` / ``info`` / ``all``（None 等价 all）；
        - 默认过滤已软删除记录（``deleted_at IS NULL``），``include_deleted=True``
          时包含（内部/审计用）；
        - ``status``：``open`` / ``silenced``（W9 静默）。
        """
        sql = "SELECT * FROM alerts WHERE 1=1"
        params: List[Any] = []
        if severity:
            sql += " AND severity=?"
            params.append(severity)
        if state and state != "all":
            sql += " AND state=?"
            params.append(state)
        if status and status != "all":
            sql += " AND status=?"
            params.append(status)
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY observed_at DESC, created_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_alert_dict(row) for row in rows]

    def alert_stats(self, include_deleted: bool = False) -> Dict[str, int]:
        """按状态统计告警数量（/api/health、/api/alerts 摘要用；默认不含软删除）。

        ``suppressed``：active 告警里被上游设备级故障抑制的条数（单独计数，
        不改变 active 口径——列表里仍可见，只是不算“新增噪声”）。
        """
        counts = {"active": 0, "cleared": 0, "info": 0}
        sql = "SELECT state, COUNT(*) AS cnt FROM alerts"
        if not include_deleted:
            sql += " WHERE deleted_at IS NULL"
        sql += " GROUP BY state"
        with self._db() as conn:
            rows = conn.execute(sql).fetchall()
            filter_sql = "" if include_deleted else " AND deleted_at IS NULL"
            suppressed_row = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE state='active' "
                "AND suppressed_by IS NOT NULL" + filter_sql
            ).fetchone()
        total = 0
        for row in rows:
            counts[row["state"]] = row["cnt"]
            total += row["cnt"]
        counts["total"] = total
        counts["suppressed"] = int(suppressed_row[0]) if suppressed_row else 0
        return counts

    def prune_alerts(self, retention_days: float) -> int:
        """清理超过 TTL 的历史告警（默认 7 天）。

        只删除已恢复/信息类告警；``state='active'`` 代表仍在进行的故障，不因时间
        长而删除（避免长故障被“清理”掉）。
        """
        cutoff = time.time() - max(float(retention_days), 0.0) * 86400.0
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM alerts WHERE state IN ('cleared','info') AND created_at < ?",
                (cutoff,),
            )
            return cursor.rowcount or 0

    def prune_topology_snapshots(self, keep: int = 24) -> int:
        """只保留最近 ``keep`` 行拓扑快照，返回删除的行数。

        拓扑内容不变时不新增行；留下来的行只用于启动迁移时回填端口速率，没有任何
        接口读取更早的历史，留着只会把库写大。
        """
        keep = max(int(keep), 1)
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM topology_snapshots WHERE id NOT IN "
                "(SELECT id FROM topology_snapshots ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
            return cursor.rowcount or 0

    # ------------------------------------------------------------------ #
    # 告警统计（24h 趋势 / 巡检报告用）
    # ------------------------------------------------------------------ #
    def alert_trend(self, hours: float = 24.0, points: int = 48) -> Dict[str, Any]:
        """按等宽时间桶统计最近 N 小时产生的告警数（含 active/cleared/info，不含软删除）。

        返回 ``{"hours", "points": [{"t": 桶起点 epoch, "count": n}], "total"}``。
        """
        hours = max(float(hours), 0.1)
        points = max(min(int(points), 200), 1)
        now = time.time()
        start = now - hours * 3600.0
        width = hours * 3600.0 / points
        counts = [0] * points
        with self._db() as conn:
            rows = conn.execute(
                "SELECT created_at FROM alerts WHERE created_at >= ? AND deleted_at IS NULL",
                (start,),
            ).fetchall()
        for row in rows:
            index = int((row["created_at"] - start) / width)
            if 0 <= index < points:
                counts[index] += 1
        return {
            "hours": round(hours, 2),
            "points": [
                {"t": start + index * width, "count": counts[index]}
                for index in range(points)
            ],
            "total": sum(counts),
        }

    def alert_counts(
        self, hours: float = 24.0, *, include_info: bool = True, now: Optional[float] = None
    ) -> Dict[str, int]:
        """最近 N 小时告警按 alert_type 的计数（不含软删除）。

        ``include_info=False`` 时不数"设备上线"这类提示事件（运维报表用）。
        """
        cutoff = (time.time() if now is None else float(now)) - max(float(hours), 0.1) * 3600.0
        with self._db() as conn:
            rows = conn.execute(
                "SELECT alert_type, COUNT(*) AS cnt FROM alerts "
                "WHERE created_at >= ? AND deleted_at IS NULL "
                + (" " if include_info else "AND state != 'info' ")
                + "GROUP BY alert_type ORDER BY cnt DESC",
                (cutoff,),
            ).fetchall()
        return {row["alert_type"]: row["cnt"] for row in rows}

    def alert_flaps(
        self,
        hours: float = 24.0,
        top: int = 3,
        *,
        now: Optional[float] = None,
        include_info: bool = True,
    ) -> List[Dict[str, Any]]:
        """最近 N 小时按 dedup_key 统计告警次数（抖动最多的目标排前）。

        ``title`` 取自该 dedup_key 最新一行（SQLite 的裸列取自 MAX() 所在行），
        展示时用标题代替 ``host_down:auto-123`` 这样的内部键。
        ``include_info=False`` 时不数"设备上线"这类提示事件（它们随 NC 重启出现，不是抖动）。
        """
        cutoff = (time.time() if now is None else float(now)) - max(float(hours), 0.1) * 3600.0
        with self._db() as conn:
            rows = conn.execute(
                "SELECT dedup_key, title, MAX(created_at) AS last_at, COUNT(*) AS cnt FROM alerts "
                "WHERE created_at >= ? AND dedup_key != '' AND deleted_at IS NULL "
                + (" " if include_info else "AND state != 'info' ")
                + "GROUP BY dedup_key ORDER BY cnt DESC, last_at DESC LIMIT ?",
                (cutoff, max(int(top), 1)),
            ).fetchall()
        return [
            {"dedup_key": row["dedup_key"], "title": row["title"], "count": row["cnt"]}
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # 健康问题
    # ------------------------------------------------------------------ #
    def load_issues(
        self, active_only: bool = True, limit: int = 200
    ) -> List[Dict[str, Any]]:
        sql = "SELECT issue_id, name, severity, source, first_seen, last_seen, active, data FROM health_issues"
        params: List[Any] = []
        if active_only:
            sql += " WHERE active=1"
        sql += " ORDER BY last_seen DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._db() as conn:
            rows = conn.execute(sql, params).fetchall()
        issues: List[Dict[str, Any]] = []
        for row in rows:
            item = json.loads(row["data"])
            item["active"] = bool(row["active"])
            issues.append(item)
        return issues

    # ------------------------------------------------------------------ #
    # 指标点
    # ------------------------------------------------------------------ #
    def save_metrics(self, points: Iterable[MetricPoint]) -> int:
        items = list(points)
        if not items:
            return 0
        with self._db() as conn:
            conn.executemany(
                "INSERT INTO metric_points"
                "(device_id, metric, value, unit, interface, ts, source, tags, "
                " speed_bps, clamped) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        point.device_id,
                        point.metric,
                        point.value,
                        point.unit,
                        point.interface,
                        point.ts,
                        point.source,
                        json.dumps(point.tags, ensure_ascii=False, sort_keys=True),
                        point.speed_bps,
                        1 if point.clamped else 0,
                    )
                    for point in items
                ],
            )
        return len(items)

    def load_metrics(
        self,
        device_id: str,
        limit: int = 240,
        metric: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """按时间升序返回最近 limit 个指标点（便于前端直接画折线）。"""
        sql = (
            "SELECT metric, value, unit, interface, ts, source, tags, "
            "speed_bps, clamped FROM metric_points WHERE device_id=?"
        )
        params: List[Any] = [device_id]
        if metric:
            sql += " AND metric=?"
            params.append(metric)
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 5000)))
        with self._db() as conn:
            rows = conn.execute(sql, params).fetchall()
        points = []
        for row in rows:
            item = dict(row)
            try:
                item["tags"] = json.loads(item["tags"]) if item["tags"] else {}
            except (TypeError, ValueError):
                item["tags"] = {}
            item["clamped"] = bool(item.get("clamped"))
            item["speed_bps"] = (
                float(item["speed_bps"]) if item.get("speed_bps") is not None else None
            )
            points.append(item)
        points.reverse()
        return points

    def prune_metrics(self, retention_seconds: int) -> int:
        """删除超过保留时长的指标点，返回删除行数。"""
        cutoff = time.time() - max(int(retention_seconds), 60)
        with self._db() as conn:
            cursor = conn.execute("DELETE FROM metric_points WHERE ts < ?", (cutoff,))
            return cursor.rowcount or 0

    # ------------------------------------------------------------------ #
    # 真实运维：变更记录（预检 → 下发 → 回读验证 → 必要时自动回滚）
    # ------------------------------------------------------------------ #
    def create_change(self, record: Dict[str, Any]) -> int:
        """写入一条变更记录（默认 status=applying），返回 id。"""
        now = time.time()
        with self._db() as conn:
            cursor = conn.execute(
                "INSERT INTO change_records(created_at, updated_at, operator, source, kind, "
                "title, status, payload, before, result, error) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now, now,
                    str(record.get("operator") or "web-ui"),
                    str(record.get("source") or "web-ui"),
                    str(record.get("kind") or ""),
                    str(record.get("title") or "")[:200],
                    str(record.get("status") or "applying"),
                    _json_text(record.get("payload") or {}),
                    _json_text(record.get("before")),
                    _json_text(record.get("result")),
                    record.get("error"),
                ),
            )
            return int(cursor.lastrowid or 0)

    def update_change(self, change_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        """更新变更记录的状态/验证结果/错误（其余字段忽略）。"""
        allowed = ("status", "result", "error", "before")
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            assignments = ", ".join("{}=?".format(key) for key in updates)
            values = [
                _json_text(value) if key in ("result", "before") else value
                for key, value in updates.items()
            ]
            with self._db() as conn:
                conn.execute(
                    "UPDATE change_records SET updated_at=?, {} WHERE id=?".format(assignments),
                    [time.time(), *values, int(change_id)],
                )
        return self.get_change(change_id)

    def get_change(self, change_id: int) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM change_records WHERE id=?", (int(change_id),)
            ).fetchone()
        return _row_to_change(row) if row is not None else None

    def load_changes(self, limit: int = 50) -> List[Dict[str, Any]]:
        """变更历史（时间倒序）。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM change_records ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [_row_to_change(row) for row in rows]

    def latest_change(self, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        sql = "SELECT * FROM change_records"
        params: List[Any] = []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        sql += " ORDER BY created_at DESC, id DESC LIMIT 1"
        with self._db() as conn:
            row = conn.execute(sql, params).fetchone()
        return _row_to_change(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # 真实运维：故障单（open → acknowledged → resolved → closed）
    # ------------------------------------------------------------------ #
    def create_incident(self, item: Dict[str, Any]) -> int:
        """新建故障单并返回 id；``timeline`` 为事件列表（JSON 落库）。"""
        opened_at = float(item.get("opened_at") or time.time())
        with self._db() as conn:
            cursor = conn.execute(
                "INSERT INTO incidents(dedup_key, title, severity, status, alert_type, device_id, "
                "opened_at, clock_at, sla_minutes, timeline) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item.get("dedup_key"),
                    str(item.get("title") or "")[:200],
                    str(item.get("severity") or "critical"),
                    str(item.get("status") or "open"),
                    item.get("alert_type"),
                    item.get("device_id"),
                    opened_at,
                    float(item.get("clock_at") or opened_at),
                    item.get("sla_minutes"),
                    _json_text(item.get("timeline") or []),
                ),
            )
            return int(cursor.lastrowid or 0)

    def update_incident(self, incident_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        """更新故障单（timeline 传完整列表）。"""
        allowed = (
            "status", "acknowledged_at", "resolved_at", "closed_at", "assignee", "clock_at",
            "escalation_level", "escalated_at", "sla_breached_at", "resolution", "timeline", "postmortem",
        )
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            assignments = ", ".join("{}=?".format(key) for key in updates)
            values = [
                _json_text(value) if key in ("timeline", "postmortem") else value
                for key, value in updates.items()
            ]
            with self._db() as conn:
                conn.execute(
                    "UPDATE incidents SET {} WHERE id=?".format(assignments),
                    [*values, int(incident_id)],
                )
        return self.get_incident(incident_id)

    def get_incident(self, incident_id: int) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE id=?", (int(incident_id),)
            ).fetchone()
        return _row_to_incident(row) if row is not None else None

    def load_incidents(
        self, status: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """故障单列表（时间倒序）；``status`` 可为单值、逗号分隔多值或 None（全部）。"""
        sql = "SELECT * FROM incidents"
        params: List[Any] = []
        if status:
            states = [part for part in str(status).split(",") if part]
            if states:
                sql += " WHERE status IN ({})".format(", ".join("?" for _ in states))
                params.extend(states)
        sql += " ORDER BY opened_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_incident(row) for row in rows]

    def incident_for_alert(self, dedup_key: str, observed_at: float) -> Optional[Dict[str, Any]]:
        """这条告警（本次发生）对应的故障单：未关闭的，或已关闭但就是为这次发生建的。

        人关闭了单、告警却还 active 时，对账不能下一轮又建一张新单（否则这张单
        永远关不掉）；告警恢复后再次发生（observed_at 更晚）才会建新单。
        """
        if not dedup_key:
            return None
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE dedup_key=? ORDER BY id DESC LIMIT 1",
                (dedup_key,),
            ).fetchone()
        if row is None:
            return None
        incident = _row_to_incident(row)
        if incident.get("status") != "closed":
            return incident
        return incident if float(incident.get("opened_at") or 0) >= float(observed_at) - 1.0 else None

    # ------------------------------------------------------------------ #
    # 登录与角色：本地账号（业务规则在 app/auth.py，这里只管存取）
    # ------------------------------------------------------------------ #
    def count_users(self) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0] or 0)

    def create_user(
        self, username: str, password_hash: str, role: str, display_name: Optional[str] = None
    ) -> None:
        with self._db() as conn:
            conn.execute(
                "INSERT INTO users(username, display_name, role, password_hash, token_version, "
                "disabled, created_at) VALUES(?, ?, ?, ?, 0, 0, ?)",
                (str(username), str(display_name or "") or None, str(role),
                 str(password_hash), time.time()),
            )

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        """单个账号（含口令哈希与令牌版本，登录校验用；不要往外抛）。"""
        with self._db() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (str(username),)).fetchone()
        return dict(row) if row is not None else None

    def list_users(self) -> List[Dict[str, Any]]:
        """账号清单（不含口令哈希），用户名正序。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT username, display_name, role, token_version, disabled, created_at, updated_at "
                "FROM users ORDER BY username"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_user(self, username: str, **fields: Any) -> None:
        """更新账号字段（role / display_name / disabled / token_version / password_hash）。"""
        allowed = ("role", "display_name", "disabled", "token_version", "password_hash")
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates["updated_at"] = time.time()
        assignments = ", ".join("{}=?".format(key) for key in updates)
        with self._db() as conn:
            conn.execute(
                "UPDATE users SET {} WHERE username=?".format(assignments),
                [*updates.values(), str(username)],
            )

    # ------------------------------------------------------------------ #
    # 真实运维：可用率账本（观测时长 / 不可用时长）+ 故障复盘要用的关联记录
    # ------------------------------------------------------------------ #
    #: 观测账本里各类别对应的列（类别取值与 pipeline.OUTAGE_ENTITY_TYPES 一致）
    OBSERVATION_SCOPES = ("device", "host", "link")
    _OBSERVED_COLUMNS = {"device": "device_sec", "host": "host_sec", "link": "link_sec"}
    # 不可用与观测按分钟桶对齐后求和：同一分钟里的不可用不能多于同一类别的观测
    _DOWNTIME_SUM = (
        "SUM(MIN(d.down_sec, COALESCE(CASE d.entity_type "
        "WHEN 'device' THEN o.device_sec WHEN 'host' THEN o.host_sec ELSE o.link_sec END, 0)))"
    )

    def add_observation(self, start: float, seconds: float, scopes: Sequence[str]) -> None:
        """把 ``[start, start+seconds)`` 记为给定类别（device / host / link）的观测时长。

        按分钟桶切开落库，统计时窗口也按分钟对齐，所以边缘不会多算或少算。
        """
        columns = [self._OBSERVED_COLUMNS[scope] for scope in scopes if scope in self._OBSERVED_COLUMNS]
        if not columns or float(seconds) <= 0:
            return
        sql = (
            "INSERT INTO observation_log(bucket_start, {cols}) VALUES(?, {marks}) "
            "ON CONFLICT(bucket_start) DO UPDATE SET {sets}".format(
                cols=", ".join(columns),
                marks=", ".join("?" for _ in columns),
                sets=", ".join("{0}={0}+excluded.{0}".format(name) for name in columns),
            )
        )
        with self._db() as conn:
            for bucket, part in _split_minutes(start, seconds):
                conn.execute(sql, (bucket, *[part] * len(columns)))
            # 第一次写账时记下起点：报表据此说明"这段时间之前没有账本数据"
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('availability_since', ?)",
                (str(float(start)),),
            )

    def add_downtime(
        self, start: float, seconds: float, entity_type: str, entity_id: str, entity_name: str
    ) -> None:
        """给某个对象记不可用时长（``[start, start+seconds)``，同样按分钟桶切开）。"""
        if not entity_id or float(seconds) <= 0:
            return
        sql = (
            "INSERT INTO downtime_log(bucket_start, entity_type, entity_id, entity_name, down_sec) "
            "VALUES(?, ?, ?, ?, ?) ON CONFLICT(bucket_start, entity_type, entity_id) DO UPDATE SET "
            "down_sec=down_sec+excluded.down_sec, entity_name=excluded.entity_name"
        )
        with self._db() as conn:
            for bucket, part in _split_minutes(start, seconds):
                conn.execute(
                    sql, (bucket, str(entity_type), str(entity_id), str(entity_name or "")[:200], part),
                )

    def observation_series(
        self, since: float, until: float, step: int = 3600, origin: int = 0
    ) -> List[Dict[str, Any]]:
        """观测账本按时间桶聚合（只含整分钟落在 ``[since, until)`` 内的桶，时间正序）。

        ``[{bucket_start, device_sec, host_sec, link_sec}]``；``step`` 是桶宽（秒，60 的整数倍），
        ``origin`` 是桶的对齐起点（统计窗口不一定整点开始，按窗口起点对齐才不会切出半个桶）。
        """
        width = max(60, int(step) // 60 * 60)
        base = int(origin) // 60 * 60
        with self._db() as conn:
            rows = conn.execute(
                "SELECT ((bucket_start - ?) / ?) * ? + ? AS b, SUM(device_sec) AS device_sec, "
                "SUM(host_sec) AS host_sec, SUM(link_sec) AS link_sec FROM observation_log "
                "WHERE bucket_start>=? AND bucket_start<? GROUP BY b ORDER BY b",
                (base, width, width, base, int(float(since) // 60) * 60, int(float(until) // 60) * 60),
            ).fetchall()
        return [
            {
                "bucket_start": int(row["b"]), "device_sec": float(row["device_sec"] or 0),
                "host_sec": float(row["host_sec"] or 0), "link_sec": float(row["link_sec"] or 0),
            }
            for row in rows
        ]

    def downtime_by_entity(self, since: float, until: float) -> List[Dict[str, Any]]:
        """不可用账本按对象汇总（不可用多的在前）：``[{entity_type, entity_id, entity_name, down_sec}]``。

        ``entity_name`` 取窗口内最新一条记录的。
        """
        first, last = int(float(since) // 60) * 60, int(float(until) // 60) * 60
        with self._db() as conn:
            rows = conn.execute(
                "SELECT d.entity_type AS entity_type, d.entity_id AS entity_id, "
                "(SELECT d2.entity_name FROM downtime_log d2 WHERE d2.entity_type=d.entity_type "
                "AND d2.entity_id=d.entity_id AND d2.bucket_start>=? AND d2.bucket_start<? "
                "ORDER BY d2.bucket_start DESC LIMIT 1) AS entity_name, "
                "{sum} AS total_down FROM downtime_log d "
                "LEFT JOIN observation_log o ON o.bucket_start=d.bucket_start "
                "WHERE d.bucket_start>=? AND d.bucket_start<? "
                "GROUP BY d.entity_type, d.entity_id ORDER BY total_down DESC, d.entity_type, d.entity_id"
                .format(sum=self._DOWNTIME_SUM),
                (first, last, first, last),
            ).fetchall()
        return [
            {
                "entity_type": row["entity_type"], "entity_id": row["entity_id"],
                "entity_name": row["entity_name"], "down_sec": float(row["total_down"] or 0),
            }
            for row in rows
        ]

    def downtime_series(
        self, since: float, until: float, step: int = 3600, origin: int = 0
    ) -> List[Dict[str, Any]]:
        """不可用账本按时间桶聚合：``[{bucket_start, down_sec, entities}]``（对象数 / 不可用秒数）。

        ``step`` / ``origin`` 的含义同 :meth:`observation_series`。
        """
        width = max(60, int(step) // 60 * 60)
        base = int(origin) // 60 * 60
        with self._db() as conn:
            rows = conn.execute(
                "SELECT ((d.bucket_start - ?) / ?) * ? + ? AS b, {sum} AS total_down, COUNT(*) AS entities "
                "FROM downtime_log d LEFT JOIN observation_log o ON o.bucket_start=d.bucket_start "
                "WHERE d.bucket_start>=? AND d.bucket_start<? GROUP BY b ORDER BY b"
                .format(sum=self._DOWNTIME_SUM),
                (base, width, width, base, int(float(since) // 60) * 60, int(float(until) // 60) * 60),
            ).fetchall()
        return [
            {
                "bucket_start": int(row["b"]),
                "down_sec": float(row["total_down"] or 0),
                "entities": int(row["entities"]),
            }
            for row in rows
        ]

    def prune_availability(self, before: float) -> int:
        """删掉 ``before`` 之前的可用率账本（观测 + 不可用），返回删掉的行数。"""
        cutoff = int(float(before) // 60) * 60
        with self._db() as conn:
            removed = conn.execute("DELETE FROM observation_log WHERE bucket_start<?", (cutoff,)).rowcount
            removed += conn.execute("DELETE FROM downtime_log WHERE bucket_start<?", (cutoff,)).rowcount
        return int(removed or 0)

    def availability_started_at(self) -> Optional[float]:
        """可用率账本的起点（第一次写账的时刻）；还没记过账返回 None。"""
        with self._db() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='availability_since'").fetchone()
        if row is None:
            return None
        try:
            return float(row["value"])
        except (TypeError, ValueError):
            return None

    def alert_severity_counts(
        self, hours: float = 24.0, *, now: Optional[float] = None
    ) -> Dict[str, int]:
        """最近 N 小时告警按级别的计数（不含软删除；只覆盖告警保留期内的部分）。"""
        cutoff = (time.time() if now is None else float(now)) - max(float(hours), 0.0) * 3600.0
        with self._db() as conn:
            rows = conn.execute(
                "SELECT severity, COUNT(*) AS cnt FROM alerts "
                "WHERE created_at >= ? AND deleted_at IS NULL AND state != 'info' "
                "GROUP BY severity",
                (cutoff,),
            ).fetchall()
        return {str(row["severity"] or ""): int(row["cnt"]) for row in rows}

    def alerts_for_postmortem(
        self,
        dedup_key: Optional[str],
        device_id: Optional[str],
        *,
        since: float,
        until: float,
        limit: int = 30,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """复盘用的关联告警，都按时间正序、不含已软删除的记录。

        - ``own``：同一告警（同 dedup_key）近 30 天的历次发生，用来看"是不是老毛病"；
        - ``related``：同一设备在故障窗口内出现的其它告警（伴生现象）。
        """
        cap = max(1, min(int(limit), 200))
        own: List[Dict[str, Any]] = []
        if dedup_key:
            with self._db() as conn:
                rows = conn.execute(
                    "SELECT * FROM alerts WHERE dedup_key=? AND created_at>=? AND deleted_at IS NULL "
                    "ORDER BY created_at, id LIMIT ?",
                    (dedup_key, float(until) - 30 * 86400.0, cap),
                ).fetchall()
            own = [dict(row) for row in rows]
        related: List[Dict[str, Any]] = []
        if device_id:
            with self._db() as conn:
                rows = conn.execute(
                    "SELECT * FROM alerts WHERE device_id=? AND created_at>=? AND created_at<=? "
                    "AND deleted_at IS NULL AND (dedup_key IS NULL OR dedup_key<>?) "
                    "ORDER BY created_at, id LIMIT ?",
                    (device_id, float(since), float(until), dedup_key or "", cap),
                ).fetchall()
            related = [dict(row) for row in rows]
        return {"own": own, "related": related}

    def changes_in_window(self, since: float, until: float, limit: int = 20) -> List[Dict[str, Any]]:
        """指定时间内执行过的变更（时间正序）。复盘用来看"故障发生前刚改过什么"。"""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM change_records WHERE created_at>=? AND created_at<=? "
                "ORDER BY created_at, id LIMIT ?",
                (float(since), float(until), max(1, min(int(limit), 100))),
            ).fetchall()
        return [_row_to_change(row) for row in rows]

    # ------------------------------------------------------------------ #
    # 真实运维：维护窗口
    # ------------------------------------------------------------------ #
    def save_window(self, item: Dict[str, Any], window_id: Optional[int] = None) -> int:
        """新建或整体替换一条维护窗口，返回 id。"""
        values = (
            str(item.get("name") or "")[:80],
            _json_text(item.get("scope") or {"device_ids": []}),
            float(item.get("starts_at") or 0.0),
            float(item.get("ends_at") or 0.0),
            str(item.get("repeat_mode") or "none"),
            1 if item.get("enabled", True) else 0,
            item.get("note"),
            item.get("operator"),
        )
        with self._db() as conn:
            if window_id is None:
                cursor = conn.execute(
                    "INSERT INTO maintenance_windows(name, scope, starts_at, ends_at, repeat_mode, "
                    "enabled, note, operator, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*values, time.time()),
                )
                return int(cursor.lastrowid or 0)
            conn.execute(
                "UPDATE maintenance_windows SET name=?, scope=?, starts_at=?, ends_at=?, "
                "repeat_mode=?, enabled=?, note=?, operator=? WHERE id=?",
                (*values, int(window_id)),
            )
            return int(window_id)

    def delete_window(self, window_id: int) -> bool:
        with self._db() as conn:
            cursor = conn.execute(
                "DELETE FROM maintenance_windows WHERE id=?", (int(window_id),)
            )
            return bool(cursor.rowcount)

    def get_window(self, window_id: int) -> Optional[Dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM maintenance_windows WHERE id=?", (int(window_id),)
            ).fetchone()
        return _row_to_window(row) if row is not None else None

    def load_windows(self) -> List[Dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM maintenance_windows ORDER BY starts_at DESC, id DESC"
            ).fetchall()
        return [_row_to_window(row) for row in rows]

    # ------------------------------------------------------------------ #
    # 统计（/api/health 诊断用）
    # ------------------------------------------------------------------ #
    def stats(self) -> Dict[str, Any]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM device_snapshots) AS devices, "
                "(SELECT COUNT(*) FROM metric_points) AS metrics, "
                "(SELECT COUNT(*) FROM alerts) AS alerts, "
                "(SELECT COUNT(*) FROM alerts WHERE state='active') AS active_alerts, "
                "(SELECT COUNT(*) FROM health_issues WHERE active=1) AS issues, "
                "(SELECT COUNT(*) FROM audit_log) AS audits, "
                "(SELECT version FROM scene_config WHERE id=1) AS scene_version, "
                "(SELECT COUNT(*) FROM incidents WHERE status IN ('open','acknowledged')) "
                "AS open_incidents, "
                "(SELECT COUNT(*) FROM change_records) AS changes"
            ).fetchone()
            # auth_secret 是会话签名密钥：stats() 会经由无鉴权的 /api/health 返回，
            # 一旦泄露即可伪造任意用户（含 admin）的会话，因此在这里统一过滤。
            meta = {
                item["key"]: item["value"]
                for item in conn.execute("SELECT key, value FROM meta").fetchall()
                if item["key"] not in SENSITIVE_META_KEYS
            }
        return {
            "db_path": self.db_path,
            "journal_mode": self.journal_mode(),
            "device_rows": row["devices"] if row else 0,
            "metric_rows": row["metrics"] if row else 0,
            "alert_rows": row["alerts"] if row else 0,
            "active_alert_rows": row["active_alerts"] if row else 0,
            "alert_states": (self.alert_stats() if row else {}),
            "active_issue_rows": row["issues"] if row else 0,
            "audit_rows": row["audits"] if row else 0,
            "open_incident_rows": row["open_incidents"] if row else 0,
            "change_rows": row["changes"] if row else 0,
            "scene_version": (row["scene_version"] if row and row["scene_version"] else 0),
            "meta": meta,
        }


def _row_to_alert_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """sqlite3.Row -> 告警 dict（布尔字段规范化，供 API 直接返回）。"""
    item = dict(row)
    item["acknowledged"] = bool(item.get("acknowledged"))
    item["stale_source"] = bool(item.get("stale_source"))
    return item


def _json_text(value: Any) -> Optional[str]:
    """dict/list -> JSON 文本；None 保持 NULL。"""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _json_loads(text: Any, fallback: Any) -> Any:
    if text is None:
        return fallback
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return fallback


def _row_to_change(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    item["payload"] = _json_loads(item.get("payload"), {})
    item["before"] = _json_loads(item.get("before"), None)
    item["result"] = _json_loads(item.get("result"), None)
    return item


def _row_to_incident(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    item["timeline"] = _json_loads(item.get("timeline"), [])
    item["postmortem"] = _json_loads(item.get("postmortem"), None)
    return item


def _row_to_window(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    item["scope"] = _json_loads(item.get("scope"), {})
    item["enabled"] = bool(item.get("enabled"))
    return item
