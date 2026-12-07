# -*- coding: utf-8 -*-
"""SQLite 存储层单测（WAL、快照/告警/指标读写、健康问题活跃状态）。"""
from __future__ import annotations

import asyncio

from app.collectors.simulator import SimulatorDriver
from app.models import Alert, Link, MetricPoint
from app.store import Store


def run_async(coro):
    return asyncio.run(coro)


def test_wal_mode_enabled(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    assert store.journal_mode() == "wal"
    stats = store.stats()
    assert stats["journal_mode"] == "wal"
    assert stats["device_rows"] == 0


def test_stats_hides_sensitive_meta(tmp_path):
    """stats() 会经无鉴权的 /api/health 返回：敏感 meta 键必须过滤掉。"""
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    store.set_meta("auth_secret", "leak-me")
    store.set_meta("schema_version", "9")
    meta = store.stats()["meta"]
    assert "auth_secret" not in meta
    assert meta.get("schema_version") == "9"


def test_snapshot_roundtrip(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    result = run_async(SimulatorDriver().collect())
    store.save_snapshot(result)

    devices = store.load_latest_devices()
    assert len(devices) == len(result.devices)
    assert all(item["source"] == "simulator" for item in devices)
    stats = store.stats()
    assert stats["device_rows"] == len(result.devices)
    assert stats["active_issue_rows"] == 0


def test_snapshot_tolerates_duplicate_ids(tmp_path):
    """NC 会把同一主机返回两条（campus-v2 上实测 PC-TS1 重复）。

    修复前这里抛 IntegrityError: UNIQUE constraint failed，整轮入库连同告警一起回滚。
    """
    from tests.helpers import make_device, make_host, make_result

    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    result = make_result(
        devices=[make_device(device_id="d1"), make_device(device_id="d1")],
        hosts=[
            make_host(host_id="h1", hostname="PC-TS1", ip="192.168.60.10"),
            make_host(host_id="h1", hostname="PC-TS1", ip="192.168.60.10"),
            make_host(host_id="h2", hostname="PC-TS2", ip="192.168.60.11"),
        ],
    )
    store.save_snapshot(result)

    assert len(store.load_latest_devices()) == 1
    hosts = store.load_latest_hosts()
    assert sorted(host["id"] for host in hosts) == ["h1", "h2"]


def test_topology_snapshot_only_appended_on_change(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    result = run_async(SimulatorDriver().collect())
    store.save_snapshot(result)
    # 真实驱动每轮都会刷新 captured_at：拓扑内容没变就不该新增行
    # （2026-11-26 之前 captured_at 参与哈希，这个判断每轮都失效，表每 5 秒涨一行）
    result.topology.captured_at += 5.0
    store.save_snapshot(result)
    result.topology.captured_at += 5.0
    store.save_snapshot(result)
    with store._db() as conn:  # noqa: SLF001 - 测试内部表结构
        count = conn.execute("SELECT COUNT(*) FROM topology_snapshots").fetchone()[0]
        latest = conn.execute(
            "SELECT captured_at FROM topology_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
    assert count == 1
    assert latest == result.collected_at  # 内容不变：不新增行，只刷新这一行的时间戳

    # 拓扑真的变了（多一条链路）才追加
    result.topology.links.append(
        Link(
            id="new-link",
            source="sim-core",
            target="sim-new",
            link_status="up",
            data_source="simulator",
        )
    )
    store.save_snapshot(result)
    with store._db() as conn:  # noqa: SLF001
        assert conn.execute("SELECT COUNT(*) FROM topology_snapshots").fetchone()[0] == 2


def test_prune_topology_snapshots_keeps_latest_rows(tmp_path):
    from app.collectors.base import CollectResult
    from app.models import Topology, TopologyNode

    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    for index in range(5):
        store.save_snapshot(
            CollectResult(
                devices=[],
                topology=Topology(
                    nodes=[TopologyNode(id="d1", source="simulator")],
                    links=[
                        Link(
                            id="l-{}".format(index),
                            source="d1",
                            target="d2",
                            link_status="up",
                            data_source="simulator",
                        )
                    ],
                    source="simulator",
                ),
                issues=[],
                source="simulator",
                ok=True,
                errors={},
                collected_at=100.0 + index,
            )
        )
    with store._db() as conn:  # noqa: SLF001 - 测试内部表结构
        before = conn.execute("SELECT COUNT(*) FROM topology_snapshots").fetchone()[0]
    assert before == 5

    assert store.prune_topology_snapshots(keep=3) == 2
    with store._db() as conn:  # noqa: SLF001
        kept = [row["captured_at"] for row in conn.execute(
            "SELECT captured_at FROM topology_snapshots ORDER BY id"
        ).fetchall()]
    assert kept == [102.0, 103.0, 104.0]  # 留下的是最近的 3 行
    assert store.prune_topology_snapshots(keep=3) == 0  # 再清理一次无变化


def test_health_issue_goes_inactive_when_gone(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    simulator = SimulatorDriver()
    simulator.inject_link_failure("sim-l-core")
    with_issue = run_async(simulator.collect())
    store.save_snapshot(with_issue)
    assert len(store.load_issues(active_only=True)) == 1

    simulator.clear_failures()
    without_issue = run_async(simulator.collect())
    store.save_snapshot(without_issue)
    assert store.load_issues(active_only=True) == []
    assert len(store.load_issues(active_only=False)) == 1  # 历史保留


def test_alerts_roundtrip_and_severity_filter(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    alerts = [
        Alert(alert_type="device_offline", severity="critical", title="设备离线：A", dedup_key="device_offline:a"),
        Alert(alert_type="link_up", severity="info", title="链路恢复", dedup_key="link_up:l1"),
    ]
    assert store.save_alerts(alerts) == 2
    assert store.save_alerts([]) == 0
    assert len(store.load_alerts()) == 2
    critical = store.load_alerts(severity="critical")
    assert len(critical) == 1
    assert critical[0]["title"] == "设备离线：A"
    assert critical[0]["acknowledged"] == 0


def test_metrics_roundtrip_and_prune(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    result = run_async(SimulatorDriver().collect())
    assert store.save_metrics(result.metrics) == len(result.metrics)
    device_id = result.devices[0].id
    points = store.load_metrics(device_id, limit=500)
    assert points
    assert all(point["source"] == "simulator" for point in points)
    assert all(point["tags"] for point in points)
    # W3.1：端口流量指标持久化物理约束字段
    bps_points = [point for point in points if point["metric"] in ("if_in_bps", "if_out_bps")]
    assert bps_points
    for point in bps_points:
        assert point["speed_bps"] is not None and point["speed_bps"] > 0
        assert point["value"] <= point["speed_bps"] + 1e-6
        assert isinstance(point["clamped"], bool)
    # 升序返回，便于前端直接画图
    assert points == sorted(points, key=lambda item: item["ts"])
    filtered = store.load_metrics(device_id, limit=500, metric="cpu_pct")
    assert filtered and all(point["metric"] == "cpu_pct" for point in filtered)

    old = MetricPoint(device_id=device_id, metric="cpu_pct", value=1.0, ts=1.0)
    store.save_metrics([old])
    removed = store.prune_metrics(retention_seconds=60)
    assert removed >= 1
    assert not any(point["ts"] == 1.0 for point in store.load_metrics(device_id, limit=5000))
