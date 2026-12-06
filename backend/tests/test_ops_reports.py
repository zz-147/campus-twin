# -*- coding: utf-8 -*-
"""真实运维 · 可用率账本与运维报表。

账本部分直接调 Store；采集流水线用假时钟 + 采集桩验证"每轮记多久、哪些对象记不可用"；
报表部分先铺好账本和各类记录，再核对数字、文字口径、导出与接口。
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import pytest
from fastapi.testclient import TestClient

from app.collectors.base import CollectResult
from app.config import Settings
from app.incidents import IncidentService
from app.main import create_app
from app.maintenance import MaintenanceService
from app.models import Alert, Device, Topology, TopologyNode
from app.ops_report import (
    DEFAULT_WINDOW,
    MIN_OBSERVED_SECONDS,
    OpsReportService,
    ReportError,
    availability,
    resolve_window,
    scheduled_window,
    window_overlap,
)
from app.pipeline import CollectorPipeline
from app.store import SCHEMA_VERSION, Store
from tests.fake_nc import RecorderNotify
from tests.helpers import make_device, make_host, make_link, make_result

# 整分钟、整小时对齐的固定时刻（流水线测试的假时钟从这里起走）
T0 = 1_793_340_000.0
DAY = 86400.0


class Clock:
    """假时钟：``clock()`` 给当前时间，``tick`` 往前拨若干秒。"""

    def __init__(self, now: float = T0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += float(seconds)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: Dict[str, Any] = {
        "db_path": str(tmp_path / "reports.db"), "driver": "simulator", "poll_interval": 5.0,
        "alert_confirm_rounds": 1, "log_level": "WARNING", "nc_timeout": 0.5,
        "inspection_interval_seconds": 0, "inspection_ai_summary": False, "simulate_metrics": False,
    }
    values.update(overrides)
    return Settings(**values)


# --------------------------------------------------------------------------- #
# 账本（Store）
# --------------------------------------------------------------------------- #
def _fresh_store(tmp_path: Path, name: str = "ledger.db") -> Store:
    store = Store(str(tmp_path / name))
    store.init_db()
    return store


def test_ledger_splits_intervals_on_minute_boundaries(tmp_path):
    store = _fresh_store(tmp_path)
    start = T0 + 58  # 这一分钟只剩 2 秒
    store.add_observation(start, 7, ["device", "host"])
    store.add_downtime(start, 7, "host", "h1", "主机离线：PC-1")

    rows = store.observation_series(T0, T0 + 120, step=60)  # 按分钟读
    assert [(r["bucket_start"], r["device_sec"], r["host_sec"], r["link_sec"]) for r in rows] == [
        (T0, 2.0, 2.0, 0.0), (T0 + 60, 5.0, 5.0, 0.0),
    ]
    assert store.downtime_by_entity(T0, T0 + 120) == [
        {"entity_type": "host", "entity_id": "h1", "entity_name": "主机离线：PC-1", "down_sec": 7.0},
    ]
    assert store.availability_started_at() == start  # 第一次写账的时刻


def test_ledger_ignores_empty_writes_and_unknown_scopes(tmp_path):
    store = _fresh_store(tmp_path)
    store.add_observation(T0, 0, ["device"])
    store.add_observation(T0, -5, ["device"])
    store.add_observation(T0, 60, ["printer"])
    store.add_downtime(T0, 60, "host", "", "没有 id 的对象")
    assert store.observation_series(T0, T0 + 60) == []
    assert store.downtime_by_entity(T0, T0 + 60) == []
    assert store.availability_started_at() is None


def test_downtime_is_capped_by_observation_of_the_same_minute(tmp_path):
    """账本万一被写脏（同一分钟的不可用多于观测），读出来的数也不能算出负的可用率。"""
    store = _fresh_store(tmp_path)
    store.add_observation(T0, 30, ["device"])
    store.add_downtime(T0, 50, "device", "d1", "设备不可达")
    assert store.downtime_by_entity(T0, T0 + 60)[0]["down_sec"] == 30.0
    assert store.downtime_series(T0, T0 + 60) == [
        {"bucket_start": T0, "down_sec": 30.0, "entities": 1},
    ]


def test_series_buckets_align_to_the_requested_origin(tmp_path):
    store = _fresh_store(tmp_path)
    origin = T0 + 600
    store.add_observation(origin, 7200, ["device"])

    # 按窗口起点对齐：正好两个 1 小时的桶
    rows = store.observation_series(origin, origin + 7200, step=3600, origin=origin)
    assert [(r["bucket_start"], r["device_sec"]) for r in rows] == [
        (origin, 3600.0), (origin + 3600, 3600.0),
    ]
    # 不给起点：按整点切，两头是半个桶
    rows = store.observation_series(origin, origin + 7200, step=3600)
    assert [(r["bucket_start"], r["device_sec"]) for r in rows] == [
        (T0, 3000.0), (T0 + 3600, 3600.0), (T0 + 7200, 600.0),
    ]
    # 按分钟聚合就是逐分钟
    assert len(store.observation_series(origin, origin + 7200, step=60, origin=origin)) == 120


def test_prune_availability_drops_only_old_buckets(tmp_path):
    store = _fresh_store(tmp_path)
    store.add_observation(T0, 60, ["device"])
    store.add_downtime(T0, 60, "host", "h1", "主机离线")
    store.add_observation(T0 + DAY, 60, ["device"])

    assert store.prune_availability(T0 + 3600) == 2
    assert [r["bucket_start"] for r in store.observation_series(T0, T0 + 2 * DAY)] == [T0 + DAY]
    assert store.downtime_by_entity(T0, T0 + 2 * DAY) == []


def test_v7_to_v8_adds_ledger_tables_and_keeps_incidents(tmp_path):
    """v7 形态的库：故障单已有复盘列，没有账本表。"""
    db_path = str(tmp_path / "v7.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO meta(key, value) VALUES('schema_version', '7');
        CREATE TABLE incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedup_key TEXT, title TEXT NOT NULL, severity TEXT NOT NULL,
            status TEXT NOT NULL, alert_type TEXT, device_id TEXT,
            opened_at REAL NOT NULL, clock_at REAL, acknowledged_at REAL,
            resolved_at REAL, closed_at REAL, assignee TEXT, sla_minutes INTEGER,
            escalation_level INTEGER NOT NULL DEFAULT 0, escalated_at REAL,
            sla_breached_at REAL, resolution TEXT, timeline TEXT NOT NULL,
            postmortem TEXT
        );
        INSERT INTO incidents(dedup_key, title, severity, status, opened_at, clock_at, timeline)
        VALUES('host_down:old', '旧故障单', 'critical', 'resolved', 1793340000.0, 1793340000.0, '[]');
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    store.init_db()
    assert store.stats()["meta"].get("schema_version") == str(SCHEMA_VERSION) == "10"
    assert store.load_incidents()[0]["title"] == "旧故障单"
    # 老库没有账本数据：可用率从升级后开始累计，升级前的单子一条不动
    assert store.observation_series(0, T0 + DAY) == []
    assert store.downtime_by_entity(0, T0 + DAY) == []
    assert store.availability_started_at() is None
    store.add_observation(T0, 60, ["device"])
    assert store.observation_series(T0, T0 + 60)[0]["device_sec"] == 60.0


# --------------------------------------------------------------------------- #
# 采集流水线：每轮记观测 / 不可用
# --------------------------------------------------------------------------- #
class LedgerDriver:
    """三台设备 / 两台主机 / 两条链路的采集桩，按开关制造不可达、离线、链路中断、接口失败。"""

    name = "netcon"

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.unreachable: Set[str] = set()  # 不可达的设备
        self.missing: Set[str] = set()      # 从设备列表消失的设备
        self.down_hosts: Set[str] = set()   # ping 失败的主机
        self.down_links: Set[str] = set()   # link_status=down 的链路
        self.errors: Dict[str, str] = {}    # 失败的采集接口
        self.fail = False                   # 整轮采集失败

    async def probe(self) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def collect(self) -> CollectResult:
        if self.fail:
            return CollectResult.unavailable("netcon", "NC 连接超时")
        at = self.clock()
        hosts_failed = "hosts" in self.errors

        def device(device_id: str, hostname: str, ip: str) -> Device:
            return make_device(
                device_id, hostname, ip=ip,
                reachability="Unreachable" if device_id in self.unreachable else "Reachable",
            )

        devices = [device("d1", "SW-1", "10.0.0.1"), device("d2", "SW-2", "10.0.0.2"), device("d3", "SW-3", "10.0.0.3")]
        devices = [device for device in devices if device.id not in self.missing]
        hosts = [
            make_host(
                "h1", "PC-1", ip="10.0.20.11",
                ping_status="FAILURE" if "h1" in self.down_hosts else "SUCCESS",
            ),
            make_host("h2", "PC-2", ip="10.0.20.12"),
        ]
        links = [
            make_link("l1", "d1", "d2", status="down" if "l1" in self.down_links else "up"),
            make_link("l2", "d2", "d3", status="up"),
        ]
        return CollectResult(
            devices=devices,
            hosts=[] if hosts_failed else hosts,
            topology=Topology(
                nodes=[TopologyNode(id=device.id, source="netcon") for device in devices],
                links=links, captured_at=at, source="netcon",
            ),
            source="netcon", ok=True, errors=dict(self.errors), collected_at=at,
            hosts_observed_at=None if hosts_failed else at,
        )


def make_pipeline(tmp_path: Path, clock: Clock, **overrides: Any):
    settings = make_settings(tmp_path, **overrides)
    store = Store(settings.db_path)
    store.init_db()
    notify = RecorderNotify()
    maintenance = MaintenanceService(store, clock=clock)
    incidents = IncidentService(
        store, settings, maintenance=maintenance, notify=notify, clock=clock
    )
    driver = LedgerDriver(clock)

    def build() -> CollectorPipeline:
        return CollectorPipeline(
            settings=settings, store=store, driver=driver, maintenance=maintenance,
            incidents=incidents, notify=notify, clock=clock,
        )

    return build, store, driver, maintenance, settings


def observed(store: Store, until: float) -> Dict[str, float]:
    """到 ``until`` 为止记下的各类观测秒数。"""
    totals = {"device": 0.0, "host": 0.0, "link": 0.0}
    for row in store.observation_series(T0 - 3600, until + 120):
        for scope in totals:
            totals[scope] += row[scope + "_sec"]
    return totals


def downtime(store: Store, until: float) -> List[Dict[str, Any]]:
    return [
        {"type": row["entity_type"], "id": row["entity_id"], "sec": row["down_sec"]}
        for row in store.downtime_by_entity(T0 - 3600, until + 120)
    ]


def test_pipeline_records_observation_and_downtime_each_round(tmp_path):
    clock = Clock()
    build, store, driver, _, _ = make_pipeline(tmp_path, clock)
    pipeline = build()

    async def scenario():
        await pipeline.poll_once()  # 第一轮没有"上一轮"，不记账
        assert observed(store, clock.now) == {"device": 0.0, "host": 0.0, "link": 0.0}

        clock.tick(5)
        await pipeline.poll_once()
        assert observed(store, clock.now) == {"device": 5.0, "host": 5.0, "link": 5.0}
        assert downtime(store, clock.now) == []

        driver.down_hosts.add("h1")
        clock.tick(5)
        await pipeline.poll_once()  # 告警本轮已生效：记 5 秒不可用
        clock.tick(5)
        await pipeline.poll_once()
        assert observed(store, clock.now) == {"device": 15.0, "host": 15.0, "link": 15.0}
        rows = store.downtime_by_entity(T0 - 60, clock.now + 60)
        assert [(r["entity_type"], r["entity_id"], r["down_sec"]) for r in rows] == [("host", "h1", 10.0)]
        assert "PC-1" in rows[0]["entity_name"]  # 标题留着：对象从清单消失后报表还叫得出名字

        driver.down_hosts.clear()
        clock.tick(5)
        await pipeline.poll_once()  # 恢复后不再累加
        assert downtime(store, clock.now) == [{"type": "host", "id": "h1", "sec": 10.0}]

    asyncio.run(scenario())


def test_pipeline_does_not_count_time_while_platform_was_not_collecting(tmp_path):
    """两轮成功采集之间隔得太久（停机 / NC 不可达）：这段时间既不算观测也不算不可用。"""
    clock = Clock()
    build, store, driver, _, _ = make_pipeline(tmp_path, clock)
    pipeline = build()

    async def scenario():
        await pipeline.poll_once()
        driver.unreachable.add("d2")
        clock.tick(5)
        await pipeline.poll_once()
        assert observed(store, clock.now)["device"] == 5.0

        clock.tick(600)  # 平台停了 10 分钟
        await pipeline.poll_once()
        assert observed(store, clock.now)["device"] == 5.0  # 这 10 分钟没记
        assert downtime(store, clock.now) == [{"type": "device", "id": "d2", "sec": 5.0}]

        clock.tick(5)
        await pipeline.poll_once()  # 恢复正常节奏后接着记
        assert observed(store, clock.now)["device"] == 10.0

        driver.fail = True
        clock.tick(5)
        await pipeline.poll_once()  # 单轮失败不记账
        assert observed(store, clock.now)["device"] == 10.0
        driver.fail = False
        clock.tick(5)
        await pipeline.poll_once()  # 随后成功的一轮把这两轮的间隔（10 秒，在容忍内）记上
        assert observed(store, clock.now)["device"] == 20.0
        assert downtime(store, clock.now) == [{"type": "device", "id": "d2", "sec": 20.0}]

    asyncio.run(scenario())


def test_pipeline_restores_previous_round_time_after_restart(tmp_path):
    clock = Clock()
    build, store, driver, _, _ = make_pipeline(tmp_path, clock)

    async def scenario():
        await build().poll_once()
        clock.tick(5)
        await build().poll_once()  # "重启"后的第一轮：上一轮时刻从库里恢复，间隔照常记账
        assert observed(store, clock.now)["device"] == 5.0

        clock.tick(300)  # 这次真停了 5 分钟
        await build().poll_once()
        assert observed(store, clock.now)["device"] == 5.0

    asyncio.run(scenario())


def test_pipeline_does_not_observe_scope_whose_endpoint_failed(tmp_path):
    """/host 接口超时：主机这一轮等于没看到，不记观测，也不断定它仍不可用。"""
    clock = Clock()
    build, store, driver, _, _ = make_pipeline(tmp_path, clock)
    pipeline = build()

    async def scenario():
        await pipeline.poll_once()
        driver.down_hosts.add("h1")
        clock.tick(5)
        await pipeline.poll_once()
        clock.tick(5)
        await pipeline.poll_once()
        assert observed(store, clock.now)["host"] == 10.0
        assert downtime(store, clock.now) == [{"type": "host", "id": "h1", "sec": 10.0}]

        driver.errors = {"hosts": "NC GET /host 超时"}
        clock.tick(5)
        await pipeline.poll_once()
        assert observed(store, clock.now) == {"device": 15.0, "host": 10.0, "link": 15.0}
        assert downtime(store, clock.now) == [{"type": "host", "id": "h1", "sec": 10.0}]

        driver.errors = {}
        clock.tick(5)
        await pipeline.poll_once()  # 接口恢复、主机确实还离线：接着记
        assert observed(store, clock.now)["host"] == 15.0
        assert downtime(store, clock.now) == [{"type": "host", "id": "h1", "sec": 15.0}]

    asyncio.run(scenario())


def test_pipeline_excludes_outages_inside_maintenance_window(tmp_path):
    clock = Clock()
    build, store, driver, maintenance, _ = make_pipeline(tmp_path, clock)
    pipeline = build()

    async def scenario():
        await pipeline.poll_once()
        maintenance.save_window({
            "name": "核心割接", "scope": {"device_ids": ["d2"]},
            "starts_at": clock.now - 60, "ends_at": clock.now + 3600,
        })
        driver.unreachable.add("d2")
        driver.unreachable.add("d3")  # 不在维护范围内的设备照常记不可用
        for _ in range(2):
            clock.tick(5)
            await pipeline.poll_once()
        assert observed(store, clock.now)["device"] == 10.0  # 维护期间数据照采，观测照记
        assert downtime(store, clock.now) == [{"type": "device", "id": "d3", "sec": 10.0}]

    asyncio.run(scenario())


def test_pipeline_counts_an_entity_down_once_even_with_two_outage_alerts(tmp_path):
    """设备先"不可达"后从列表消失（"离线"）：两条告警同时活跃，不可用只能记一份。"""
    clock = Clock()
    build, store, driver, _, settings = make_pipeline(tmp_path, clock)
    pipeline = build()

    async def scenario():
        await pipeline.poll_once()
        driver.unreachable.add("d2")
        clock.tick(5)
        await pipeline.poll_once()
        driver.missing.add("d2")
        clock.tick(5)
        await pipeline.poll_once()

        keys = sorted(a.dedup_key for a in store.load_active_alerts() if a.device_id == "d2")
        assert keys == ["device_offline:d2", "device_unreachable:d2"]
        # 读出来的账本本来就有"同一分钟不可用不多于观测"的保护，所以直接查原始表
        conn = sqlite3.connect(settings.db_path)
        try:
            raw = conn.execute("SELECT down_sec FROM downtime_log WHERE entity_id='d2'").fetchall()
        finally:
            conn.close()
        assert sum(row[0] for row in raw) == pytest.approx(10.0)  # 两轮各 5 秒，不是 15

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
def test_availability_needs_enough_observation():
    assert availability(0, 0) is None
    assert availability(0, MIN_OBSERVED_SECONDS - 1) is None
    assert availability(6, 600) == 99.0
    assert availability(600, 600) == 0.0
    assert availability(5000, 600) == 0.0   # 账本出错也不给负数
    assert availability(-5, 600) == 100.0   # 也不超过 100


def test_resolve_window_accepts_known_keys_only():
    assert resolve_window(None) == ("7d", "近 7 天", 168.0)
    assert DEFAULT_WINDOW == "7d"
    assert resolve_window(" 30D ") == ("30d", "近 30 天", 720.0)
    with pytest.raises(ReportError) as exc:
        resolve_window("7x")
    assert "统计窗口只支持：24h / 7d / 30d" == exc.value.message
    assert exc.value.status == 422


def test_scheduled_window_follows_push_frequency():
    assert scheduled_window(6) == "24h"
    assert scheduled_window(24) == "24h"
    assert scheduled_window(168) == "7d"
    assert scheduled_window(720) == "30d"


def test_window_overlap_counts_repeats_and_partial_edges():
    since, until = T0, T0 + 7 * DAY
    daily = {"starts_at": T0 + 3600, "ends_at": T0 + 3600 + 7200, "repeat_mode": "daily"}
    assert window_overlap(daily, since, until) == 7 * 7200
    # 统计窗口从一次维护中间开始：只算重叠的半小时，再加完整的一天的两次
    assert window_overlap(daily, T0 + 9000, T0 + 3 * DAY) == 1800 + 2 * 7200
    weekly = {"starts_at": T0 + 60, "ends_at": T0 + 3660, "repeat_mode": "weekly"}
    assert window_overlap(weekly, T0, T0 + 3 * DAY) == 3600
    assert window_overlap(weekly, T0, T0 + 8 * DAY) == 2 * 3600
    one_off = {"starts_at": T0 - 7200, "ends_at": T0 - 3600, "repeat_mode": "none"}
    assert window_overlap(one_off, since, until) == 0          # 整段在窗口之前
    assert window_overlap(one_off, T0 - DAY, until) == 3600
    broken = {"starts_at": T0, "ends_at": T0, "repeat_mode": "daily"}
    assert window_overlap(broken, since, until) == 0            # 时长为 0
    assert window_overlap(daily, since, since) == 0             # 空窗口


# --------------------------------------------------------------------------- #
# 报表（OpsReportService）
# --------------------------------------------------------------------------- #
def make_report(tmp_path: Path, now: Optional[float] = None, **overrides: Any):
    """报表服务 + 一套连通的依赖。默认时钟取"现在"的整分钟，方便用真实时间落库的记录。"""
    settings = make_settings(tmp_path, **overrides)
    store = Store(settings.db_path)
    store.init_db()
    clock = Clock(now if now is not None else int(time.time() // 60) * 60)
    notify = RecorderNotify()
    maintenance = MaintenanceService(store, clock=clock)
    incidents = IncidentService(
        store, settings, maintenance=maintenance, notify=notify, clock=clock
    )
    service = OpsReportService(store, incidents, settings, notify=notify, clock=clock)
    return service, store, clock, notify, settings


def seed_observation(store: Store, since: float, **hours_by_scope: float) -> None:
    for scope, hours in hours_by_scope.items():
        for index in range(int(hours)):
            store.add_observation(since + index * 3600, 3600, [scope])


def save_inventory(store: Store, at: float) -> None:
    store.save_snapshot(make_result(
        devices=[make_device("d1", "SW-1", ip="10.0.0.1"), make_device("d2", "SW-2", ip="10.0.0.2")],
        hosts=[make_host("h1", "PC-1", ip="10.0.20.11"), make_host("h2", "PC-2", ip="10.0.20.12")],
        links=[make_link("l1", "d1", "d2"), make_link("l2", "d2", "d1")],
        collected_at=at,
    ))


def test_report_computes_availability_over_observed_time(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    now = clock.now
    since = now - DAY
    seed_observation(store, since, device=24, link=24, host=1)
    store.add_downtime(since + 600, 864, "device", "d1", "设备不可达：SW-1")
    store.add_downtime(since + 600, 36, "host", "h1", "主机离线：PC-1")
    store.add_downtime(since + 600, 8640, "link", "l1", "链路中断：SW-1 ↔ SW-2")
    save_inventory(store, now)

    report = service.build("24h")
    assert report["window"] == "24h" and report["window_label"] == "近 24 小时"
    assert report["period"]["since"] == since and report["period"]["until"] == now
    obs = report["observation"]
    assert obs["observed_hours"] == {"device": 24.0, "host": 1.0, "link": 24.0}
    assert obs["coverage"] == {"device": 100.0, "host": 4.2, "link": 100.0}
    assert obs["sufficient"] == {"device": True, "host": True, "link": True}

    devices = report["devices"]
    assert devices["inventory"] is True
    assert (devices["total"], devices["with_downtime"], devices["average"]) == (2, 1, 99.5)
    assert [
        (r["name"], r["availability"], r["downtime_minutes"], r["present"]) for r in devices["rows"]
    ] == [("SW-1", 99.0, 14.4, True), ("SW-2", 100.0, 0.0, True)]
    assert report["hosts"]["average"] == 99.5
    assert [(r["name"], r["availability"]) for r in report["hosts"]["rows"]] == [
        ("PC-1", 99.0), ("PC-2", 100.0),
    ]
    links = report["links"]
    assert links["inventory"] is False and links["average"] is None
    assert [(r["id"], r["name"], r["availability"], r["downtime_minutes"]) for r in links["rows"]] == [
        ("l1", "链路中断：SW-1 ↔ SW-2", 90.0, 144.0),
    ]

    # 近 24 小时按小时排开：24 个桶，没有主机观测的那些小时是 0
    series = obs["series"]
    assert len(series) == 24
    assert series[0]["label"] == time.strftime("%H:%M", time.localtime(since))
    assert series[0]["observed_minutes"] == {"device": 60.0, "host": 60.0, "link": 60.0}
    assert series[0]["downtime_minutes"] == 65.0  # 864 + 36 + 3000 秒
    assert [item["downtime_minutes"] for item in series[1:4]] == [60.0, 34.0, 0.0]
    assert sum(item["downtime_minutes"] for item in series) == 159.0
    assert series[1]["observed_minutes"] == {"device": 60.0, "host": 0.0, "link": 60.0}
    assert series[23]["bucket_start"] == since + 23 * 3600

    assert report["summary"][1] == "设备：平均可用率 99.50%，共 2 台，1 台 出现过不可用（累计 14.4 分钟）"
    assert report["summary"][2] == "主机：平均可用率 99.50%，共 2 台，1 台 出现过不可用（累计 36 秒）"
    assert report["summary"][3] == "链路：1 条出现过中断，累计 2.40 小时"
    assert report["summary"][4] == "平台观测 24.00 小时 / 共 24 小时（设备覆盖率 100.0%，主机 4.2%）"
    assert {"level": "warning", "text": (
        "观测覆盖率偏低——主机 4.2%（23.00 小时没采到数据）；没采到数据的那段时间可用情况未知，也不在分母里。"
    )} in report["notes"]
    assert not any("可用率账本从" in note["text"] for note in report["notes"])  # 账本从窗口起点就有了，不用解释
    assert report["tone"] == "warning"  # 最差 99.0%：没到"严重"线，但要提醒


def test_report_window_is_minute_aligned_and_excludes_edges(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    clock.tick(37)  # 当前这一分钟还没过完
    until = clock.now - 37
    since = until - DAY
    store.add_observation(since - 60, 60, ["device"])  # 窗口开始前的那一分钟
    store.add_observation(since, 120, ["device"])
    store.add_observation(until, 30, ["device"])       # 当前这一分钟：不算

    report = service.build("24h")
    assert report["period"]["until"] == until
    assert report["observation"]["observed_hours"]["device"] == pytest.approx(120 / 3600, abs=1e-3)
    assert report["generated_at"] == clock.now


def test_report_lists_retired_entities_and_explains_ledger_start(tmp_path):
    now = T0 + 15 * 3600  # 固定时刻：离本地零点足够远，7 天窗口跨 8 个自然日
    service, store, clock, _, _ = make_report(tmp_path, now=now)
    since = now - 7 * DAY
    store.add_observation(now - 7200, 7200, ["device", "host"])  # 账本从两小时前才开始
    store.add_downtime(now - 3600, 300, "host", "h9", "主机离线：PC-OLD（192.168.9.9）")
    save_inventory(store, now)

    report = service.build("7d")
    obs = report["observation"]
    assert obs["started_at"] == now - 7200
    started_iso = time.strftime("%Y-%m-%d %H:%M", time.localtime(now - 7200))
    assert {"level": "warning", "text": "可用率账本从 {} 起开始记录，之前的时间没有数据。".format(
        started_iso
    )} in report["notes"]
    assert obs["coverage"]["host"] == 1.2
    assert [
        (r["id"], r["name"], r["present"], r["downtime_minutes"], r["availability"])
        for r in report["hosts"]["rows"]
    ] == [
        ("h9", "主机离线：PC-OLD（192.168.9.9）", False, 5.0, 95.833),
        ("h1", "PC-1", True, 0.0, 100.0),
        ("h2", "PC-2", True, 0.0, 100.0),
    ]
    assert len(obs["series"]) == 8
    assert obs["series"][0]["label"] == time.strftime("%m-%d", time.localtime(since))
    assert obs["series"][-1]["observed_minutes"] == {"device": 120.0, "host": 120.0, "link": 0.0}
    assert sum(item["downtime_minutes"] for item in obs["series"]) == 5.0


def test_report_with_no_ledger_does_not_invent_availability(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    save_inventory(store, clock.now)

    report = service.build("24h")
    assert report["devices"]["total"] == 2
    assert report["devices"]["average"] is None
    assert all(row["availability"] is None for row in report["devices"]["rows"])
    assert report["summary"][1] == "设备：观测 0 秒，不足 10 分钟，暂不给可用率"
    assert report["summary"][4] == "平台观测 0 秒 / 共 24 小时（设备覆盖率 0.0%，主机 0.0%）"
    insufficient = {"level": "warning", "text": "设备、主机的观测时长不足 10 分钟，暂不给出可用率数字。"}
    assert insufficient in report["notes"]
    assert not any("覆盖率偏低" in note["text"] for note in report["notes"])  # 已经说了"不足"，不再重复
    assert report["tone"] == "warning"  # 几乎没采到数据：提醒，但不是故障

    # 观测满 10 分钟才给数字
    store.add_observation(clock.now - 600, 600, ["device"])
    report = service.build("24h")
    assert report["devices"]["average"] == 100.0
    assert report["devices"]["rows"][0]["availability"] == 100.0
    # 设备够 10 分钟了但只覆盖了 4.2%；主机还是不足：各说各的
    assert {"level": "warning", "text": "主机的观测时长不足 10 分钟，暂不给出可用率数字。"} in report["notes"]
    assert {"level": "warning", "text": (
        "观测覆盖率偏低——设备 0.7%（23.83 小时没采到数据）；没采到数据的那段时间可用情况未知，也不在分母里。"
    )} in report["notes"]


def test_report_counts_incidents_changes_alerts_and_rejections(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    now = clock.now

    def incident(key: str, severity: str, status: str, opened_ago: float, **fields: Any) -> int:
        incident_id = store.create_incident({
            "dedup_key": key, "title": key, "severity": severity, "status": status,
            "alert_type": key.partition(":")[0], "device_id": "d1",
            "opened_at": now - opened_ago, "clock_at": now - opened_ago, "sla_minutes": 60,
            "timeline": [],
        })
        if fields:
            store.update_incident(incident_id, **fields)  # 建单只会落基础字段，其余单独更新
        return incident_id

    reviewed = incident(
        "host_down:h1", "critical", "resolved", 3600,
        acknowledged_at=now - 3000, resolved_at=now - 3000,
    )
    store.update_incident(reviewed, postmortem={
        "category": "network",
        "action_items": [{"text": "换网线", "done": True}, {"text": "补一次巡检", "done": False}],
    })
    incident("device_unreachable:d2", "critical", "open", 600)
    incident("link_down:l1", "warning", "resolved", 1200, resolved_at=now - 600)
    incident("host_down:old", "critical", "resolved", 30 * DAY, resolved_at=now - 29 * DAY)  # 窗口外

    for status in ("verified", "failed"):
        store.create_change({"kind": "network_settings", "title": "NTP", "status": status})
    store.create_change({"kind": "onboard_device", "title": "纳管 SW-9", "status": "rolled_back"})

    def alert(key: str, severity: str, state: str = "active") -> Alert:
        alert_type, _, target = key.partition(":")
        return Alert(
            alert_type=alert_type, severity=severity, title="{}：{}".format(alert_type, target),
            dedup_key=key, device_id="d1", observed_at=time.time(), status="open", state=state,
        )

    store.save_alert_events([
        alert("host_down:h1", "critical"),
        alert("device_unreachable:d2", "critical"),
        alert("link_down:l1", "warning", state="cleared"),
        alert("device_online:d3", "info", state="info"),  # "上线"是提示事件，不算告警条数
    ])
    store.add_audit("anonymous", "access.denied", "POST /api/scene/reset", {"origin": "https://evil"}, "rejected")
    store.add_audit("web-ui", "change.apply", "nc:network-wide-setting", {"reason": "NC 写入已关闭"}, "rejected")
    store.add_audit("web-ui", "incident.ack", "incident:1", {"note": "看到了"}, "ok")
    clock.tick(60)  # 统计窗口截止到最近一个整分钟：走到下一分钟，上面这些记录才落在窗口内

    report = service.build("7d")
    metrics = report["incidents"]
    assert (metrics["total"], metrics["resolved"], metrics["unresolved"]) == (3, 2, 1)
    assert metrics["unresolved_critical"] == 1
    assert metrics["sla_compliance"] == 100.0
    assert metrics["mtta_minutes"] == pytest.approx(10.0)
    assert metrics["mttr_minutes"] == pytest.approx(10.0)
    assert metrics["by_category"] == {"network": 1}
    assert metrics["category_labels"]["network"] == "链路 / 网络"
    assert (metrics["postmortems_saved"], metrics["unreviewed"]) == (1, 1)
    assert (metrics["action_items_total"], metrics["action_items_open"]) == (2, 1)

    changes = report["changes"]
    assert (changes["total"], changes["verified"], changes["failed"]) == (3, 1, 1)
    assert (changes["rolled_back"], changes["rollback_failed"]) == (1, 0)
    assert changes["by_kind"] == {"network_settings": 2, "onboard_device": 1}
    assert changes["kind_labels"]["onboard_device"] == "设备纳管"

    alerts = report["alerts"]
    assert alerts["total"] == 3
    assert alerts["by_type"] == {"host_down": 1, "device_unreachable": 1, "link_down": 1}
    assert alerts["by_severity"] == {"critical": 2, "warning": 1}
    assert alerts["active_now"] == 2  # link_down 那条已恢复
    assert alerts["top_flaps"] == []  # 每条告警只出现过一次，算不上抖动
    assert alerts["complete"] is True  # 7 天窗口没有超过保留期
    assert report["access"] == {"rejected": 2, "denied": 1}
    assert report["tone"] == "danger"  # 有一张未结的严重故障单

    text = "\n".join(report["summary"])
    assert "故障单：新建 3 张，已解决 2，未结 1（其中严重 1）；SLA 达成率 100.00%，MTTA 10 分钟，MTTR 10 分钟" in text
    assert "复盘：已保存 1 份，1 张已解决的单待复盘；改进项 2 条，未完成 1 条" in text
    assert "变更：共 3 次（已验证 1，失败 1，已回滚 1，回滚失败 0）" in text
    assert "告警：共 3 条（严重 2，警告 1），当前仍活跃 2 条" in text
    assert "被拒绝的操作 2 次（其中没过门禁 1 次）" in text


def test_report_warns_when_window_is_longer_than_alert_retention(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    store.save_alert_events([Alert(
        alert_type="host_down", severity="critical", title="主机离线：PC-1",
        dedup_key="host_down:h1", observed_at=time.time(),
    )])

    report = service.build("30d")
    assert report["alerts"]["retention_days"] == 7.0
    assert report["alerts"]["complete"] is False
    assert {"level": "warning", "text": "告警明细只保留 7 天，比统计窗口短：本窗口的告警统计只覆盖最近 7 天。"} in report["notes"]
    assert service.build("7d")["alerts"]["complete"] is True
    assert "变更：共 0 次（已验证 0，失败 0，已回滚 0，回滚失败 0）" in service.build("24h")["summary"]


def test_report_sums_maintenance_hours_including_repeats(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    now = clock.now
    assert "维护窗口：本窗口内没有维护" in service.build("24h")["summary"]
    store.save_window({
        "name": "夜间割接", "scope": {"device_ids": ["d1"]}, "repeat_mode": "daily",
        "starts_at": now - 3 * DAY + 3600, "ends_at": now - 3 * DAY + 3600 + 7200,
    })
    store.save_window({
        "name": "临时维护", "scope": {"device_ids": []}, "repeat_mode": "none",
        "starts_at": now - 1800, "ends_at": now + 1800,
    })
    store.save_window({  # 已停用的不算
        "name": "已停用", "scope": {"device_ids": []}, "repeat_mode": "none", "enabled": False,
        "starts_at": now - 7200, "ends_at": now - 3600,
    })
    store.save_window({  # 整段在窗口之前
        "name": "很久以前", "scope": {"device_ids": []}, "repeat_mode": "none",
        "starts_at": now - 40 * DAY, "ends_at": now - 40 * DAY + 3600,
    })

    report = service.build("7d")
    assert report["maintenance"] == {"windows": 2, "hours": 6.5}
    assert "维护窗口：2 个，合计 6.5 小时（窗口内不计不可用）" in report["summary"]
    assert {"level": "info", "text": "维护窗口内被抑制的告警不计入不可用（计划内维护）。"} in report["notes"]
    daily = service.build("24h")["maintenance"]  # 昨天那次 2 小时 + 进行中的半小时
    assert daily == {"windows": 2, "hours": 2.5}


def test_report_tone_escalates_with_severity(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    since = clock.now - DAY
    save_inventory(store, clock.now)
    seed_observation(store, since, device=24, host=24)

    assert service.build("24h")["tone"] == "success"  # 全程观测、全程可用

    store.add_downtime(since, 90, "device", "d1", "设备不可达：SW-1")  # 99.896%
    assert service.build("24h")["tone"] == "warning"
    store.add_downtime(since, 1800, "device", "d2", "设备不可达：SW-2")  # 97.9%
    assert service.build("24h")["tone"] == "danger"


def test_report_tone_treats_offline_hosts_as_a_reminder_not_an_outage(tmp_path):
    """单台主机离线是提醒，不是"严重"：终端关机很常见，严重与否看的是网络设备。"""
    service, store, clock, _, _ = make_report(tmp_path)
    since = clock.now - DAY
    save_inventory(store, clock.now)
    seed_observation(store, since, device=24, host=24)

    store.add_downtime(since + 600, 12 * 60, "host", "h1", "主机离线：PC-1")  # 99.17%
    assert service.build("24h")["tone"] == "warning"
    store.add_downtime(since + 600, 30 * 60, "host", "h2", "主机离线：PC-2")  # 97.9%，仍是提醒不是严重
    assert service.build("24h")["tone"] == "warning"


def test_flaps_in_the_report_ignore_info_events(tmp_path):
    """"设备上线"随 NC 重启出现，不是抖动：报表的"抖动最多"只数真正的告警。"""
    service, store, clock, _, _ = make_report(tmp_path)

    def alert(key: str, severity: str, state: str) -> Alert:
        alert_type, _, target = key.partition(":")
        return Alert(
            alert_type=alert_type, severity=severity, title="{}：{}".format(alert_type, target),
            dedup_key=key, device_id="d1", observed_at=time.time(), status="open", state=state,
        )

    store.save_alert_events([
        alert("device_online:d3", "info", "info"), alert("device_online:d3", "info", "info"),
        alert("device_online:d3", "info", "info"),
        alert("host_down:h1", "critical", "cleared"), alert("host_down:h1", "critical", "cleared"),
        alert("host_down:h1", "critical", "active"),
    ])
    assert [item["dedup_key"] for item in service.build("24h")["alerts"]["top_flaps"]] == ["host_down:h1"]
    assert service.build("24h")["alerts"]["top_flaps"][0]["count"] == 3
    # 这个用例里的标题是按 alert_type 拼的（host_down：h1），不是页面上的中文标题
    assert any("抖动最多：host_down：h1（3 次）" in line for line in service.build("24h")["summary"])
    # 只出现过一次的不会进"抖动最多"
    store.save_alert_events([alert("link_down:l9", "warning", "cleared")])
    assert [item["dedup_key"] for item in service.build("24h")["alerts"]["top_flaps"]] == ["host_down:h1"]
    # 巡检那边沿用原来的口径（不传 include_info）
    assert {item["dedup_key"] for item in store.alert_flaps(24)} == {
        "device_online:d3", "host_down:h1", "link_down:l9",
    }


def test_report_markdown_exports_the_same_numbers(tmp_path):
    service, store, clock, _, _ = make_report(tmp_path)
    now = clock.now
    since = now - DAY
    seed_observation(store, since, device=24, host=24, link=24)
    store.add_downtime(since + 600, 864, "device", "d1", "设备不可达：SW-1")
    store.add_downtime(since + 600, 4320, "host", "h9", "主机离线：PC-OLD")
    save_inventory(store, now)

    text = service.markdown("24h")
    assert text.startswith("# 运维报表（近 24 小时）\n")
    for heading in ("## 摘要", "## 观测覆盖", "## 设备可用率", "## 主机可用率", "## 链路中断记录",
                    "## 故障单", "## 变更", "## 告警", "## 维护窗口", "## 访问控制", "## 口径说明"):
        assert heading in text
    assert "| 设备 | 24.00 小时 | 24 小时 | 100.0% |" in text
    assert "| SW-1 | 99.00% | 14.4 | 在清单中 |" in text
    assert "| SW-2 | 100.00% | 0.0 | 在清单中 |" in text
    assert "| 主机离线：PC-OLD | 95.00% | 72.0 | 已不在清单 |" in text
    assert "- 平均可用率：暂无数据" not in text  # 链路那段不写"平均"
    assert "- 出现过不可用的：0" in text
    assert "- 可用率 = 1 − 不可用时长 ÷ 观测时长。" in text
    with pytest.raises(ReportError):
        service.markdown("7x")


# --------------------------------------------------------------------------- #
# 定时推送与接口
# --------------------------------------------------------------------------- #
def test_scheduled_push_is_off_by_default_and_sends_a_card_when_enabled(tmp_path):
    service, store, clock, notify, _ = make_report(tmp_path)
    assert service.push() is True
    assert len(notify.events) == 1
    event = notify.events[0]
    assert event["event"] == "ops_report"
    assert event["title"] == "运维报表（近 24 小时）"  # 未配置频率 → 按日
    assert event["tone"] == "warning"
    assert event["lines"] == service.build("24h")["summary"]

    async def scenario():
        await service.start()
        assert service._task is None  # OPS_REPORT_INTERVAL_HOURS=0：不起定时任务
        await service.stop()

        weekly, *_ = make_report(tmp_path, ops_report_interval_hours=168)
        assert weekly.push() is True
        assert weekly.notify.events[-1]["title"] == "运维报表（近 7 天）"
        await weekly.start()
        assert weekly._task is not None
        await weekly.stop()
        assert weekly._task is None

        no_notify, *_ = make_report(tmp_path, ops_report_interval_hours=24)
        no_notify.notify = None
        assert no_notify.push() is False

    asyncio.run(scenario())


def test_report_service_survives_a_broken_notifier(tmp_path):
    class BrokenNotify:
        def enqueue_event(self, event: Dict[str, Any]) -> bool:
            raise RuntimeError("队列已关闭")

    service, *_ = make_report(tmp_path)
    service.notify = BrokenNotify()
    assert service.push() is False


def test_ops_report_api_and_markdown_export(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        store = app.state.store
        now = int(time.time() // 60) * 60
        store.add_observation(now - 600, 600, ["device", "host"])
        app.state.reports._clock = lambda: float(now)

        resp = client.get("/api/reports/ops", params={"window": "24h"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["window"] == "24h"
        assert set(body) >= {
            "window", "period", "observation", "devices", "hosts", "links", "incidents",
            "changes", "alerts", "maintenance", "access", "summary", "notes", "tone",
        }
        assert body["observation"]["observed_hours"]["device"] == pytest.approx(1 / 6, abs=1e-3)
        assert body["maintenance"] == {"windows": 0, "hours": 0.0}

        assert client.get("/api/reports/ops").json()["window"] == "7d"  # 默认近 7 天
        bad = client.get("/api/reports/ops", params={"window": "7x"})
        assert bad.status_code == 422
        assert bad.json()["detail"] == "统计窗口只支持：24h / 7d / 30d"

        exported = client.get("/api/reports/ops/export.md", params={"window": "30d"})
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("text/markdown")
        assert "ops-report-30d.md" in exported.headers["content-disposition"]
        assert exported.text.startswith("# 运维报表（近 30 天）")
        assert client.get("/api/reports/ops/export.md", params={"window": "x"}).status_code == 422
