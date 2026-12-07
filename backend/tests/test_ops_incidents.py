# -*- coding: utf-8 -*-
"""真实运维 · 故障单：自动建单 / 自动恢复 / 认领-解决-关闭 / 超时升级 / SLA / MTTA、MTTR。

时间全部走可拨动的假时钟（Clock），不依赖真实等待。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.collectors.base import CollectResult
from app.config import Settings
from app.incidents import IncidentError, IncidentService
from app.main import create_app
from app.maintenance import MaintenanceService
from app.models import Alert, Device, Topology, TopologyNode
from app.pipeline import CollectorPipeline
from app.store import Store
from tests.fake_nc import RecorderNotify

T0 = 1793340000.0


class Clock:
    """假时钟：``clock()`` 给当前时间，``advance`` 往前拨。"""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += minutes * 60


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: Dict[str, Any] = {
        "db_path": str(tmp_path / "ops.db"),
        "driver": "simulator",
        "poll_interval": 3600.0,
        "log_level": "WARNING",
        "nc_timeout": 0.5,
        "inspection_ai_summary": False,
    }
    values.update(overrides)
    return Settings(**values)


def make(tmp_path: Path, **overrides: Any):
    settings = make_settings(tmp_path, **overrides)
    store = Store(settings.db_path)
    store.init_db()
    clock = Clock()
    notify = RecorderNotify()
    maintenance = MaintenanceService(store, clock=clock)
    service = IncidentService(
        store, settings, maintenance=maintenance, notify=notify, clock=clock
    )
    return store, service, maintenance, notify, clock


def add_alert(
    store: Store,
    key: str,
    *,
    severity: str = "critical",
    device_id: str = None,
    observed_at: float = T0 - 600,
    status: str = "open",
) -> Alert:
    alert_type, _, target = key.partition(":")
    alert = Alert(
        alert_type=alert_type,
        severity=severity,
        title="{}：{}".format(alert_type, target),
        dedup_key=key,
        device_id=device_id,
        observed_at=observed_at,
        status=status,
    )
    store.save_alert_events([alert])
    return alert


def events(notify: RecorderNotify) -> List[str]:
    return [event["event"] for event in notify.events]


# --------------------------------------------------------------------------- #
# 自动建单 / 自动恢复
# --------------------------------------------------------------------------- #
def test_reconcile_creates_incident_only_for_eligible_alerts(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1", device_id="d1")
    add_alert(store, "link_down:l1", severity="warning")  # 级别不够
    add_alert(store, "device_unreachable:d2", device_id="d2", status="silenced")  # 已静默

    assert service.reconcile(store.load_active_alerts()) == {
        "created": 1, "resolved": 0, "suppressed": 0,
    }
    incident = store.load_incidents()[0]
    assert incident["dedup_key"] == "host_down:h1"
    assert incident["status"] == "open"
    assert incident["severity"] == "critical"
    # 建单时刻就是计时起点：SLA / 升级从建单起算。这条告警 10 分钟前就发生了，
    # 如果按"首次发生"算，平台停机期间积压的告警一建单就已经超时
    assert incident["opened_at"] == T0
    assert incident["clock_at"] == T0
    assert "已持续约 10 分钟" in incident["timeline"][0]["detail"]  # 持续多久如实记下
    assert incident["sla_minutes"] == 60
    assert incident["timeline"][0]["event"] == "opened"
    assert incident["assignee"] is None
    assert "incident.open" in [row["action"] for row in store.load_audit()]
    # 幂等：同一告警不会重复建单
    assert service.reconcile(store.load_active_alerts())["created"] == 0
    assert len(store.load_incidents()) == 1


def test_suppressed_derived_alerts_do_not_open_incidents(tmp_path):
    """设备隔离根因建一张单；被它抑制的不可达/主机告警不再各自建单。"""
    store, service, maintenance, notify, clock = make(tmp_path)
    store.save_alert_events([
        Alert(
            alert_type="device_isolation",
            severity="critical",
            title="设备隔离：SW-DIST-A（3 条链路同时中断）",
            dedup_key="device_isolation:d1",
            device_id="d1",
            observed_at=T0,
            state="active",
        )
    ])
    add_alert(store, "device_unreachable:d1", device_id="d1")
    add_alert(store, "host_down:h1", device_id="d1")
    store.update_alert_suppressions({
        "device_unreachable:d1": "device_isolation:d1",
        "host_down:h1": "device_isolation:d1",
    })

    stats = service.reconcile(store.load_active_alerts())

    assert stats["created"] == 1
    assert [item["dedup_key"] for item in store.load_incidents()] == [
        "device_isolation:d1"
    ]


def test_disabled_severity_list_disables_auto_incidents(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path, incident_severities=())
    add_alert(store, "host_down:h1")
    assert service.reconcile(store.load_active_alerts())["created"] == 0


def test_alert_recovery_auto_resolves_incident(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1")
    service.reconcile(store.load_active_alerts())
    incident_id = store.load_incidents()[0]["id"]

    clock.advance(3)
    row = store.resolve_alert("host_down:h1", observed_at=clock.now, reason="ping 恢复")
    row["recovery_detail"] = "ping 恢复 SUCCESS"
    stats = service.reconcile(store.load_active_alerts(), [row])

    assert stats == {"created": 0, "resolved": 1, "suppressed": 0}
    incident = store.get_incident(incident_id)
    assert incident["status"] == "resolved"
    assert incident["resolved_at"] == clock.now
    assert incident["resolution"] == "ping 恢复 SUCCESS"
    assert incident["timeline"][-1]["event"] == "auto_resolved"
    assert service.auto_resolved_count == 1
    # 已解决的单不会被再次"自动解决"
    assert service.reconcile(store.load_active_alerts())["resolved"] == 0


def test_closed_incident_is_not_recreated_for_same_alert_occurrence(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1")
    service.reconcile(store.load_active_alerts())
    incident_id = store.load_incidents()[0]["id"]
    service.acknowledge(incident_id, operator="zsj")
    service.resolve(incident_id, operator="zsj", note="误报")
    service.close(incident_id, operator="zsj")

    # 告警还 active，但人已经关了单：不能下一轮又建一张（否则这张单永远关不掉）
    assert service.reconcile(store.load_active_alerts())["created"] == 0
    assert len(store.load_incidents()) == 1

    # 告警恢复后再次发生（新的一行、更晚的 observed_at）→ 才建新单
    store.resolve_alert("host_down:h1", observed_at=clock.now, reason="恢复")
    clock.advance(5)
    add_alert(store, "host_down:h1", observed_at=clock.now)
    assert service.reconcile(store.load_active_alerts())["created"] == 1
    assert len(store.load_incidents()) == 2


# --------------------------------------------------------------------------- #
# 生命周期 + 度量
# --------------------------------------------------------------------------- #
def test_lifecycle_transitions_and_metrics(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1")
    service.reconcile(store.load_active_alerts())  # 建单 = T0 = 计时起点
    incident_id = store.load_incidents()[0]["id"]

    with pytest.raises(IncidentError) as excinfo:
        service.resolve(9999, operator="zsj")
    assert excinfo.value.status == 404
    with pytest.raises(IncidentError) as excinfo:  # 没解决不能关
        service.close(incident_id, operator="zsj")
    assert "请先标记为已解决" in excinfo.value.message

    clock.advance(10)
    acked = service.acknowledge(incident_id, operator="zsj", note="收到，去看机房")
    assert acked["status"] == "acknowledged"
    assert acked["status_label"] == "处理中"
    assert acked["assignee"] == "zsj"  # 没指定责任人 = 认领人自己
    assert acked["mtta_minutes"] == 10.0  # 建单(T0) → 认领(T0+10 分钟)
    assert acked["sla_remaining_minutes"] == 50.0
    assert acked["clock_paused_minutes"] == 0.0
    assert acked["breached"] is False
    with pytest.raises(IncidentError):  # 已认领
        service.acknowledge(incident_id, operator="zsj")

    assigned = service.assign(incident_id, operator="zsj", assignee="同学A")
    assert assigned["assignee"] == "同学A"
    noted = service.add_note(incident_id, operator="同学A", note="已到现场，端口灯不亮")
    assert noted["timeline"][-1]["event"] == "note"
    assert noted["timeline"][-1]["label"] == "备注"
    with pytest.raises(IncidentError):
        service.add_note(incident_id, operator="同学A", note="   ")

    clock.advance(65)
    resolved = service.resolve(incident_id, operator="同学A", note="换了网线")
    assert resolved["status"] == "resolved"
    assert resolved["resolution"] == "换了网线"
    assert resolved["mttr_minutes"] == 75.0
    assert resolved["breached"] is False  # 没跑 check_escalations，不会回头补记

    closed = service.close(incident_id, operator="同学A", note="结单")
    assert closed["status"] == "closed"
    assert closed["closed_at"] == clock.now
    assert closed["resolution"] == "换了网线；结单"
    assert [item["event"] for item in closed["timeline"]] == [
        "opened", "acknowledged", "assigned", "assigned", "note", "resolved", "closed",
    ]
    with pytest.raises(IncidentError):  # 已关闭不能再分派
        service.assign(incident_id, operator="zsj", assignee="同学B")

    metrics = service.metrics(hours=24)
    assert metrics["total"] == 1
    assert metrics["unresolved"] == 0
    assert metrics["resolved"] == 1
    assert metrics["mtta_minutes"] == 10.0
    assert metrics["mttr_minutes"] == 75.0
    assert metrics["sla_compliance"] == 0.0  # 75 分钟 > SLA 60 分钟
    assert metrics["by_severity"] == {"critical": 1}


def test_manual_incident_and_close_resolved(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    created = service.create_manual(
        title="图书馆报告断网", severity="warning", device_id="SW-LIB",
        detail="电话报障", operator="zsj", assignee="同学A",
    )
    assert created["status"] == "open"
    assert created["assignee"] == "同学A"
    assert created["timeline"][0]["event"] == "manual_open"
    # 人工单没有关联告警：对账不会把它自动解决
    assert service.reconcile(store.load_active_alerts())["resolved"] == 0
    with pytest.raises(IncidentError):
        service.create_manual(title="  ")
    with pytest.raises(IncidentError) as excinfo:
        service.create_manual(title="x", severity="huge")
    service.resolve(created["id"], operator="同学A", note="恢复")
    assert service.close_resolved(operator="zsj") == 1
    assert service.close_resolved(operator="zsj") == 0


# --------------------------------------------------------------------------- #
# 超时升级 / SLA
# --------------------------------------------------------------------------- #
def test_escalation_and_sla_breach_fire_once_each(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1")
    service.reconcile(store.load_active_alerts())  # 建单 = T0 = 计时起点
    incident_id = store.load_incidents()[0]["id"]

    clock.advance(30)  # 建单 30 分钟：第 1 级升级
    assert service.check_escalations() == {"escalated": 1, "sla_breached": 0}
    assert events(notify) == ["incident_escalated"]
    assert notify.events[0]["tone"] == "warning"
    assert "故障单 #" in notify.events[0]["target"]
    # 同一级不重复推
    assert service.check_escalations() == {"escalated": 0, "sla_breached": 0}
    assert len(notify.events) == 1

    clock.advance(30)  # 60 分钟：第 2 级升级 + SLA 违约
    assert service.check_escalations() == {"escalated": 1, "sla_breached": 1}
    assert events(notify) == [
        "incident_escalated", "incident_sla_breached", "incident_escalated",
    ]
    incident = store.get_incident(incident_id)
    assert incident["escalation_level"] == 2
    assert incident["sla_breached_at"] == T0 + 60 * 60  # 记的是真正越线的时刻
    assert [item["event"] for item in incident["timeline"]] == [
        "opened", "escalated", "sla_breached", "escalated",
    ]
    decorated = service.get(incident_id)
    assert decorated["breached"] is True
    assert decorated["escalation_label"] == "第 2 级"

    service.acknowledge(incident_id, operator="zsj")  # 认领后不再升级
    clock.advance(65)  # 125 分钟：越过第 3 级，但已认领
    assert service.check_escalations() == {"escalated": 0, "sla_breached": 0}
    assert len(notify.events) == 3


def test_escalation_can_be_disabled(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path, escalation_minutes=())
    add_alert(store, "host_down:h1")
    service.reconcile(store.load_active_alerts())
    clock.advance(200)
    assert service.check_escalations() == {"escalated": 0, "sla_breached": 1}
    assert events(notify) == ["incident_sla_breached"]


# --------------------------------------------------------------------------- #
# 计时起点：积压的告警不追溯判超时；平台采不到数据的时段不计时
# --------------------------------------------------------------------------- #
def test_stale_alert_does_not_open_an_already_overdue_incident(tmp_path):
    """平台停了三天，库里积压的 critical 告警重启后补建单：不能一建出来就"已超时 3 天"。"""
    store, service, maintenance, notify, clock = make(tmp_path)
    add_alert(store, "host_down:h1", observed_at=T0 - 3 * 86400)

    service.reconcile(store.load_active_alerts())
    incident = store.load_incidents()[0]
    assert incident["opened_at"] == T0
    assert incident["clock_at"] == T0
    assert "已持续约 4320 分钟" in incident["timeline"][0]["detail"]  # 持续多久如实记下

    assert service.check_escalations() == {"escalated": 0, "sla_breached": 0}
    assert events(notify) == []
    decorated = service.get(incident["id"])
    assert decorated["sla_remaining_minutes"] == 60.0
    assert decorated["breached"] is False

    clock.advance(30)  # 建单 30 分钟后仍无人认领：这时才该升级
    assert service.check_escalations() == {"escalated": 1, "sla_breached": 0}


def test_collection_gap_pauses_clock_of_open_incidents(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path, poll_interval=5.0)
    add_alert(store, "host_down:h1")
    add_alert(store, "link_down:l2", severity="critical")
    service.reconcile(store.load_active_alerts())
    by_key = {row["dedup_key"]: row for row in store.load_incidents()}
    auto_id, resolved_id = by_key["host_down:h1"]["id"], by_key["link_down:l2"]["id"]

    clock.advance(10)
    service.resolve(resolved_id, operator="zsj", note="已处理")  # 已解决的单不再计时
    last_ok_at = clock.now  # 最后一轮成功采集；之后平台停了 3 小时

    clock.advance(60)
    manual = service.create_manual(title="停机期间电话报障", operator="zsj")  # 中断 1 小时后建的单
    clock.advance(120)

    # 采集恢复：距上一轮成功采集 180 分钟，扣掉 60 秒容忍 → 顺延 179 分钟
    assert service.on_collection_ok(last_ok_at) == 2
    auto = store.get_incident(auto_id)
    assert auto["clock_at"] == pytest.approx(T0 + 179 * 60)
    assert [item["event"] for item in auto["timeline"]] == ["opened", "clock_paused"]
    decorated = service.get(auto_id)
    assert decorated["timeline"][-1]["label"] == "计时顺延"
    assert decorated["clock_paused_minutes"] == 179.0
    assert decorated["sla_remaining_minutes"] == pytest.approx(49.0)  # 计时只走了 11 分钟
    # 中断期间才建的单：只顺延它自己经历的那 2 小时，建单后计时从零开始
    manual_row = store.get_incident(manual["id"])
    assert manual_row["clock_at"] == pytest.approx(clock.now)
    assert manual_row["timeline"][1]["event"] == "clock_paused"
    # 已解决的单不动
    resolved_row = store.get_incident(resolved_id)
    assert resolved_row["clock_at"] == T0
    assert [item["event"] for item in resolved_row["timeline"]] == ["opened", "resolved"]

    assert service.check_escalations() == {"escalated": 0, "sla_breached": 0}
    assert events(notify) == []

    # 正常抖动（半分钟）不算中断；重启后没有上一轮记录也不顺延
    previous = clock.now
    clock.advance(0.5)
    assert service.on_collection_ok(previous) == 0
    assert service.on_collection_ok(None) == 0
    assert store.get_incident(auto_id)["clock_at"] == auto["clock_at"]

    # 采集周期很长时（每小时一轮），半小时的间隔是正常的，不能当成中断
    slow_store, slow_service, _, _, slow_clock = make(tmp_path, poll_interval=3600.0)
    add_alert(slow_store, "host_down:h9")
    slow_service.reconcile(slow_store.load_active_alerts())
    previous = slow_clock.now
    slow_clock.advance(30)
    assert slow_service.gap_tolerance_seconds == 7200.0
    assert slow_service.on_collection_ok(previous) == 0
    slow_clock.advance(91)
    assert slow_service.on_collection_ok(previous) == 1  # 超过 120 分钟才算中断


# --------------------------------------------------------------------------- #
# 维护窗口
# --------------------------------------------------------------------------- #
def test_maintenance_window_suppresses_incident_creation(tmp_path):
    store, service, maintenance, notify, clock = make(tmp_path)
    maintenance.save_window({
        "name": "核心割接", "scope": {"device_ids": ["d2"]},
        "starts_at": clock.now - 60, "ends_at": clock.now + 3600,
    })
    add_alert(store, "device_unreachable:d2", device_id="d2")
    add_alert(store, "host_down:h9", device_id="d9")

    assert service.reconcile(store.load_active_alerts()) == {
        "created": 1, "resolved": 0, "suppressed": 1,
    }
    assert [row["dedup_key"] for row in store.load_incidents()] == ["host_down:h9"]

    # 窗口结束后告警还在：下一轮对账自然建单，不需要"补发"逻辑
    clock.advance(120)
    assert service.reconcile(store.load_active_alerts())["created"] == 1
    assert sorted(row["dedup_key"] for row in store.load_incidents()) == [
        "device_unreachable:d2", "host_down:h9",
    ]


# --------------------------------------------------------------------------- #
# 采集流水线集成：告警落库 → 自动建单 → 升级 → 恢复自动解决
# --------------------------------------------------------------------------- #
class StubDriver:
    """两台设备的采集桩：``unreachable=True`` 时 SW-2 不可达。"""

    name = "netcon"

    def __init__(self) -> None:
        self.unreachable = False

    async def probe(self) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def collect(self) -> CollectResult:
        devices = [
            Device(id="d1", hostname="SW-1", reachability="Reachable", source="netcon"),
            Device(
                id="d2", hostname="SW-2",
                reachability="Unreachable" if self.unreachable else "Reachable",
                source="netcon",
            ),
        ]
        topology = Topology(
            nodes=[TopologyNode(id="d1", source="netcon"), TopologyNode(id="d2", source="netcon")],
            source="netcon",
        )
        return CollectResult(devices=devices, topology=topology, source="netcon", ok=True, errors={})


def make_pipeline(tmp_path: Path, **overrides: Any):
    settings = make_settings(tmp_path, alert_confirm_rounds=1, **overrides)
    store = Store(settings.db_path)
    store.init_db()
    # 采集结果里的 observed_at 用的是真实时间，所以假时钟从"现在"起走
    clock = Clock(now=time.time())
    notify = RecorderNotify()
    maintenance = MaintenanceService(store, clock=clock)
    incidents = IncidentService(
        store, settings, maintenance=maintenance, notify=notify, clock=clock
    )
    driver = StubDriver()
    messages: List[Dict[str, Any]] = []

    async def broadcast(message: Dict[str, Any]) -> None:
        messages.append(message)

    pipeline = CollectorPipeline(
        settings=settings, store=store, driver=driver, broadcast=broadcast,
        notify=notify, maintenance=maintenance, incidents=incidents, clock=clock,
    )
    return pipeline, store, driver, notify, clock, maintenance, messages


def test_pipeline_creates_escalates_and_resolves_incidents(tmp_path):
    pipeline, store, driver, notify, clock, maintenance, messages = make_pipeline(tmp_path)

    async def scenario():
        await pipeline.poll_once()  # 基线
        assert store.load_incidents() == []

        driver.unreachable = True
        await pipeline.poll_once()
        rows = store.load_incidents()
        assert len(rows) == 1
        assert rows[0]["dedup_key"] == "device_unreachable:d2"
        assert rows[0]["status"] == "open"
        assert len(notify.alerts) == 1  # 告警卡片照发（故障单只发升级 / SLA 事件）
        assert events(notify) == []

        clock.advance(31)
        await pipeline.poll_once()
        assert events(notify) == ["incident_escalated"]

        driver.unreachable = False
        await pipeline.poll_once()
        rows = store.load_incidents()
        assert rows[0]["status"] == "resolved"
        assert "Reachable" in rows[0]["resolution"]

    asyncio.run(scenario())


def test_pipeline_pauses_incident_clock_while_collection_is_down(tmp_path):
    """平台停了 3 小时再启动：没人认领的故障单不会因为停机立刻"超时 3 小时"。"""
    pipeline, store, driver, notify, clock, maintenance, messages = make_pipeline(
        tmp_path, poll_interval=5.0,
    )

    async def scenario():
        await pipeline.poll_once()  # 基线
        driver.unreachable = True
        await pipeline.poll_once()
        incident_id = store.load_incidents()[0]["id"]
        opened_clock = store.get_incident(incident_id)["clock_at"]

        clock.advance(180)  # 平台停机 3 小时：期间一轮采集都没有
        await pipeline.poll_once()  # 恢复后的第一轮
        incident = store.get_incident(incident_id)
        assert [item["event"] for item in incident["timeline"]] == ["opened", "clock_paused"]
        # 扣掉 60 秒容忍后整体顺延：计时只往前走了约 1 分钟，离 30 分钟的升级线还远
        assert incident["clock_at"] - opened_clock == pytest.approx(179 * 60)
        assert events(notify) == []
        remaining = pipeline.incidents.get(incident_id)["sla_remaining_minutes"]
        assert 58.0 < remaining <= 60.0

        # 平台恢复正常采集（每半分钟一轮）后计时照走：再过 31 分钟到第 1 级升级
        for _ in range(62):
            clock.advance(0.5)
            await pipeline.poll_once()
        assert events(notify) == ["incident_escalated"]

    asyncio.run(scenario())


def test_pipeline_suppresses_notifications_during_maintenance(tmp_path):
    pipeline, store, driver, notify, clock, maintenance, messages = make_pipeline(tmp_path)
    maintenance.save_window({
        "name": "SW-2 割接", "scope": {"device_ids": ["d2"]},
        "starts_at": clock.now - 60, "ends_at": clock.now + 3600,
    })

    async def scenario():
        await pipeline.poll_once()  # 基线
        driver.unreachable = True
        await pipeline.poll_once()

        assert notify.alerts == []  # 维护中：不发告警卡片
        assert store.load_incidents() == []  # 维护中：不建故障单
        # 告警照常入库与广播，只是带上维护标注
        assert len(store.load_active_alerts()) == 1
        alert_messages = [m for m in messages if m["type"] == "alert"]
        assert alert_messages[0]["data"]["maintenance"] is True
        assert alert_messages[0]["data"]["maintenance_window"] == "SW-2 割接"

        clock.advance(120)  # 窗口结束，告警还在 → 下一轮建单
        await pipeline.poll_once()
        assert len(store.load_incidents()) == 1

    asyncio.run(scenario())


def test_pipeline_bumps_alerts_version_when_maintenance_marking_changes(tmp_path):
    """维护标注没有对应的告警事件：窗口到点 / 增删时靠告警展示版本号让前端重拉列表。"""
    pipeline, store, driver, notify, clock, maintenance, messages = make_pipeline(tmp_path)

    async def scenario():
        await pipeline.poll_once()  # 基线
        driver.unreachable = True
        await pipeline.poll_once()
        baseline = pipeline.alerts_version
        assert baseline > 0 and pipeline.snapshot_data()["alerts_version"] == baseline

        await pipeline.poll_once()  # 什么都没变：版本号不动
        assert pipeline.alerts_version == baseline

        # 新建一个覆盖这条告警的窗口 → 命中情况从无到有
        maintenance.save_window({
            "name": "SW-2 割接", "scope": {"device_ids": ["d2"]},
            "starts_at": clock.now - 60, "ends_at": clock.now + 3600,
        })
        await pipeline.poll_once()
        assert pipeline.alerts_version == baseline + 1
        await pipeline.poll_once()
        assert pipeline.alerts_version == baseline + 1  # 稳定后不再自增

        clock.advance(120)  # 窗口到点结束：告警还在，标注消失
        await pipeline.poll_once()
        assert pipeline.alerts_version == baseline + 2

        for row in store.load_windows():  # 已经没有命中，删除窗口不再影响版本号
            maintenance.delete_window(row["id"])
        await pipeline.poll_once()
        assert pipeline.alerts_version == baseline + 2

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# REST
# --------------------------------------------------------------------------- #
def test_incident_api_flow(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        resp = client.post(
            "/api/incidents",
            json={"title": "图书馆断网", "severity": "warning", "detail": "电话报障",
                  "device_id": "SW-LIB"},
            headers={"X-Operator": "zsj"},
        )
        assert resp.status_code == 200
        incident_id = resp.json()["id"]
        assert resp.json()["status_label"] == "待处理"
        assert resp.json()["severity_label"] == "警告"

        # 没解决不能关：422 + rejected 审计
        resp = client.post("/api/incidents/{}/close".format(incident_id), json={"note": "x"})
        assert resp.status_code == 422
        rejected = client.get("/api/audit", params={"action": "incident.close"}).json()["items"][0]
        assert rejected["result"] == "rejected"

        resp = client.post(
            "/api/incidents/{}/ack".format(incident_id),
            json={"assignee": "同学A", "note": "正在看"}, headers={"X-Operator": "zsj"},
        )
        assert resp.json()["status"] == "acknowledged"
        assert resp.json()["assignee"] == "同学A"
        assert resp.json()["mtta_minutes"] is not None

        resp = client.post(
            "/api/incidents/{}/notes".format(incident_id), json={"note": "光模块松动"}
        )
        assert resp.json()["timeline"][-1]["label"] == "备注"
        assert client.post(
            "/api/incidents/{}/notes".format(incident_id), json={"note": ""}
        ).status_code == 422

        resp = client.post(
            "/api/incidents/{}/resolve".format(incident_id), json={"note": "重新插拔"}
        )
        assert resp.json()["status"] == "resolved"
        listed = client.get("/api/incidents", params={"status": "resolved"}).json()
        assert listed["count"] == 1
        assert listed["metrics"]["resolved"] == 1
        assert listed["metrics"]["mttr_minutes"] is not None
        assert listed["status_labels"]["open"] == "待处理"
        assert client.get("/api/incidents/metrics").json()["total"] == 1

        assert client.post("/api/incidents/close-resolved").json()["closed"] == 1
        assert client.get("/api/incidents", params={"status": "closed"}).json()["count"] == 1
        assert client.get("/api/incidents/9999").status_code == 404
