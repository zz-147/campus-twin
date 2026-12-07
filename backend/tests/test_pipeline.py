# -*- coding: utf-8 -*-
"""采集流水线单测：变更检测 + poll_once 端到端（不依赖 PT / 网络）。"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.collectors.base import CollectResult
from app.collectors.simulator import SimulatorDriver
from app.config import Settings
from app.detection.rules import DetectionOutcome
from app.models import Alert, Device, HealthIssue, Host, Link, Topology, TopologyNode
from app.pipeline import CollectorPipeline, PipelineState
from app.security import SecurityDetector, SecuritySimulator
from app.store import Store
from tests.helpers import ScriptedDriver


def run_async(coro):
    return asyncio.run(coro)


def make_result(
    device_specs: Sequence[Tuple[str, Optional[str]]] = (("d1", "Reachable"), ("d2", "Reachable")),
    link_specs: Sequence[Tuple[str, str, str, Optional[str]]] = (
        ("l1", "d1", "d2", "up"),
    ),
    issues: Sequence[HealthIssue] = (),
    errors: Optional[Dict[str, str]] = None,
) -> CollectResult:
    devices = [
        Device(id=device_id, hostname=device_id.upper(), reachability=reachability, source="netcon")
        for device_id, reachability in device_specs
    ]
    links = [
        Link(
            id=link_id,
            source=source,
            target=target,
            start_port_name="Gi0/1",
            end_port_name="Gi0/2",
            link_status=status,
            data_source="netcon",
        )
        for link_id, source, target, status in link_specs
    ]
    topology = Topology(
        nodes=[TopologyNode(id=device_id, source="netcon") for device_id, _ in device_specs],
        links=links,
        source="netcon",
    )
    return CollectResult(
        devices=devices,
        topology=topology,
        issues=list(issues),
        source="netcon",
        ok=True,
        errors=errors or {},
    )


class TestPipelinePollOnce:
    def test_poll_once_broadcasts_snapshot_and_persists(self, tmp_path):
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            metrics_retention_seconds=3600,
        )
        store = Store(settings.db_path)
        store.init_db()
        simulator = SimulatorDriver(settings)
        messages: List[Dict[str, Any]] = []

        async def broadcast(message: Dict[str, Any]) -> None:
            messages.append(message)

        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=simulator,
            metrics_driver=simulator,
            broadcast=broadcast,
        )

        async def scenario():
            await pipeline.poll_once()
            first_stats = store.stats()
            await pipeline.poll_once()
            return first_stats

        stats = run_async(scenario())
        assert stats["device_rows"] > 0
        assert stats["metric_rows"] > 0
        snapshots = [message for message in messages if message["type"] == "snapshot"]
        assert len(snapshots) == 2
        assert snapshots[0]["data"]["counts"]["devices"] > 0
        assert snapshots[0]["data"]["source"] == "simulator"
        # 没有故障注入 → 不应该有告警
        assert [message for message in messages if message["type"] == "alert"] == []
        status = pipeline.status()
        assert status["status"] == "ok"
        assert status["polls"] == 2
        assert status["stale"] is False

    def test_failure_transition_marks_stale_and_keeps_last_snapshot(self, tmp_path):
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
        )
        store = Store(settings.db_path)
        store.init_db()
        simulator = SimulatorDriver(settings)
        messages: List[Dict[str, Any]] = []

        async def broadcast(message: Dict[str, Any]) -> None:
            messages.append(message)

        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=simulator,
            metrics_driver=simulator,
            broadcast=broadcast,
        )

        async def scenario():
            await pipeline.poll_once()
            # 模拟数据源不可用：直接替换为返回空结果的驱动行为
            original_collect = simulator.collect

            async def failing_collect():
                return CollectResult.unavailable("simulator", "模拟连接失败")

            simulator.collect = failing_collect  # type: ignore[assignment]
            try:
                await pipeline.poll_once()
            finally:
                simulator.collect = original_collect  # type: ignore[assignment]
            return pipeline.status()

        status = run_async(scenario())
        assert status["status"] == "ok"
        assert status["stale"] is True
        assert status["collect_errors"] == 1
        assert status["counts"]["devices"] > 0  # 保留最近一次成功快照
        assert any(message["type"] == "status" for message in messages)

    def test_baseline_alerts_persisted_silently_without_broadcast(self, tmp_path):
        """首轮基线：静默记录现存 active 告警（可查可恢复），但不通过 WS 广播。"""
        from tests.helpers import ScriptedDriver, make_host, make_result

        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
        )
        store = Store(settings.db_path)
        store.init_db()
        fault = make_result(hosts=[make_host("h1", hostname="PC-1", ping_status="FAILURE")])
        driver = ScriptedDriver([fault, fault])
        messages: List[Dict[str, Any]] = []

        async def broadcast(message: Dict[str, Any]) -> None:
            messages.append(message)

        pipeline = CollectorPipeline(
            settings=settings, store=store, driver=driver, broadcast=broadcast
        )

        async def scenario():
            await pipeline.poll_once()  # 基线：静默持久化
            baseline_active = store.load_active_alerts()
            await pipeline.poll_once()  # 仍故障：去重
            return baseline_active

        baseline_active = run_async(scenario())
        assert len(baseline_active) == 1
        assert baseline_active[0].alert_type == "host_down"
        # 基线轮不广播 alert 帧；第二轮因去重也不再广播
        assert [msg for msg in messages if msg["type"] == "alert"] == []
        assert len(store.load_active_alerts()) == 1

    def test_resolve_metrics_with_devices_but_no_links(self, tmp_path):
        """真实 NC 刚加载网络时拓扑可能只有节点没有链路：仍应生成设备级仿真指标。"""
        settings = Settings(driver="netcon", simulate_metrics=True)
        pipeline = CollectorPipeline(
            settings=settings,
            store=Store(str(tmp_path / "campus.db")),
            driver=SimulatorDriver(settings),
            metrics_driver=SimulatorDriver(settings),
        )
        result = CollectResult(
            devices=[Device(id="d1", hostname="R1", source="netcon")],
            topology=Topology(nodes=[TopologyNode(id="d1", source="netcon")], source="netcon"),
            source="netcon",
        )
        points = pipeline._resolve_metrics(result)  # noqa: SLF001 - 单测内部方法
        assert {point.metric for point in points} == {
            "device_utilization_pct",
            "cpu_pct",
            "mem_pct",
        }
        assert all(point.source == "simulator" for point in points)


class TestAlertDependencySuppression:
    """拓扑级告警依赖抑制：根因设备抑制其下游设备与主机的衍生告警。

    拓扑：CORE-1(sw1) — AGG-1(sw2) — ACC-1(sw3)
    """

    def _make_pipeline(self, tmp_path, core_name: str = "CORE-1"):
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
        )
        store = Store(settings.db_path)
        store.init_db()
        simulator = SimulatorDriver(settings)
        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=simulator,
            metrics_driver=simulator,
        )
        result = make_result(
            device_specs=[("sw1", "Reachable"), ("sw2", "Reachable"), ("sw3", "Reachable")],
            link_specs=[("l1", "sw1", "sw2", "up"), ("l2", "sw2", "sw3", "up")],
        )
        result.devices[0].hostname = core_name
        pipeline._state = PipelineState.from_result(result)  # noqa: SLF001
        return pipeline, store

    @staticmethod
    def _alerts(*specs) -> List[Alert]:
        """specs: (alert_type, dedup_key, device_id, link_id)"""
        items = []
        for alert_type, key, device_id, link_id in specs:
            items.append(Alert(
                alert_type=alert_type, severity="critical", title=key,
                dedup_key=key, device_id=device_id, link_id=link_id, state="active",
            ))
        return items

    def test_aggregation_outage_suppresses_downstream(self, tmp_path):
        pipeline, store = self._make_pipeline(tmp_path)
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw2", "sw2", None),
            ("device_unreachable", "device_unreachable:sw3", "sw3", None),
            ("host_down", "host_down:pc1", "sw3", None),
            ("host_down", "host_down:pc2", "sw2", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {
            "device_unreachable:sw3": "device_unreachable:sw2",
            "host_down:pc1": "device_unreachable:sw2",
            "host_down:pc2": "device_unreachable:sw2",
        }
        assert store.alert_stats()["suppressed"] == 3

    def test_core_outage_suppresses_whole_tree(self, tmp_path):
        pipeline, store = self._make_pipeline(tmp_path)
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw1", "sw1", None),
            ("device_unreachable", "device_unreachable:sw2", "sw2", None),
            ("host_down", "host_down:pc3", "sw3", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {
            "device_unreachable:sw2": "device_unreachable:sw1",
            "host_down:pc3": "device_unreachable:sw1",
        }

    def test_upstream_host_is_not_suppressed_by_downstream_outage(self, tmp_path):
        """下游接入交换机故障不能反过来抑制上游设备下挂的主机（方向必须正确）。"""
        pipeline, store = self._make_pipeline(tmp_path)
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw3", "sw3", None),
            ("host_down", "host_down:pc9", "sw2", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {}
        assert store.active_alert("host_down:pc9")["suppressed_by"] is None

    def test_health_issue_suppressed_by_upstream_outage(self, tmp_path):
        """NC 健康问题的 device_id 是设备/主机名，需映射到设备 id 后判断抑制。"""
        pipeline, store = self._make_pipeline(tmp_path)
        assert pipeline._state is not None
        pipeline._state.hosts = {
            # PT 的 /host 常不返回 connectedDeviceId，这里刻意只给设备名，验证反查
            "h1": Host(id="h1", hostname="PC-JX1", connected_device_name="SW3"),
        }
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw2", "sw2", None),
            ("health_issue", "health_issue:i1", "sw3", None),
            ("health_issue", "health_issue:i2", "PC-JX1", None),
            ("health_issue", "health_issue:i3", "sw1", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        # sw3 与它下挂主机 PC-JX1 的健康问题跟随根因；上游核心 sw1 的不抑制
        assert suppressed == {
            "health_issue:i1": "device_unreachable:sw2",
            "health_issue:i2": "device_unreachable:sw2",
        }

    def test_link_down_suppresses_downstream_side(self, tmp_path):
        """核心—汇聚链路中断：抑制汇聚侧及以下，核心侧不受影响。"""
        pipeline, store = self._make_pipeline(tmp_path)
        store.save_alert_events(self._alerts(
            ("link_down", "link_down:l1", None, "l1"),
            ("device_unreachable", "device_unreachable:sw3", "sw3", None),
            ("host_down", "host_down:pc4", "sw3", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {
            "device_unreachable:sw3": "link_down:l1",
            "host_down:pc4": "link_down:l1",
        }

    def test_marker_cleared_after_parent_recovers(self, tmp_path):
        pipeline, store = self._make_pipeline(tmp_path)
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw2", "sw2", None),
            ("host_down", "host_down:pc5", "sw3", None),
        ))
        pipeline._apply_dependency_suppression()  # noqa: SLF001
        assert store.active_alert("host_down:pc5")["suppressed_by"] == "device_unreachable:sw2"

        store.resolve_alert("device_unreachable:sw2", observed_at=100.0, reason="设备恢复")
        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {}
        assert store.active_alert("host_down:pc5")["suppressed_by"] is None
        assert store.alert_stats()["suppressed"] == 0

    def test_falls_back_to_highest_degree_device_without_core_name(self, tmp_path):
        """拓扑里没有 CORE 命名时，用度数最高的设备当根，仍然能判断方向。"""
        pipeline, store = self._make_pipeline(tmp_path, core_name="SW1")
        # 换成星形：sw1 直连 sw2/sw3，度数最高 → fallback 当核心
        star = make_result(
            device_specs=[("sw1", "Reachable"), ("sw2", "Reachable"), ("sw3", "Reachable")],
            link_specs=[("l1", "sw1", "sw2", "up"), ("l2", "sw1", "sw3", "up")],
        )
        star.devices[0].hostname = "SW1"
        pipeline._state = PipelineState.from_result(star)  # noqa: SLF001
        store.save_alert_events(self._alerts(
            ("device_unreachable", "device_unreachable:sw1", "sw1", None),
            ("device_unreachable", "device_unreachable:sw3", "sw3", None),
        ))

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        assert suppressed == {"device_unreachable:sw3": "device_unreachable:sw1"}


class TestDeviceIsolation:
    """设备隔离：同一设备多条链路（含全部上联）同时中断 → 一条 critical 根因事件。

    拓扑：CORE-1(c1) / CORE-2(c2) — SW-DIST-A(d1) — SW-A1(a1)
    """

    NAMES = {"c1": "CORE-1", "c2": "CORE-2", "d1": "SW-DIST-A", "a1": "SW-A1"}

    def _make_pipeline(self, tmp_path, statuses=("down", "down", "down")):
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
            alert_confirm_rounds=1,
            device_isolation_min_links=2,
        )
        store = Store(settings.db_path)
        store.init_db()
        pipeline = CollectorPipeline(
            settings=settings, store=store, driver=SimulatorDriver(settings)
        )
        result = make_result(
            device_specs=[
                ("c1", "Reachable"),
                ("c2", "Reachable"),
                ("d1", "Reachable"),
                ("a1", "Reachable"),
            ],
            link_specs=[
                ("l1", "c1", "d1", statuses[0]),
                ("l2", "c2", "d1", statuses[1]),
                ("l3", "d1", "a1", statuses[2]),
            ],
        )
        for device in result.devices:
            device.hostname = self.NAMES[device.id]
        pipeline._state = PipelineState.from_result(result)  # noqa: SLF001
        return pipeline, store, result

    @staticmethod
    def _link_alerts(*link_ids):
        return [
            Alert(
                alert_type="link_down",
                severity="warning",
                title="链路故障：{}".format(link_id),
                dedup_key="link_down:{}".format(link_id),
                link_id=link_id,
                state="active",
            )
            for link_id in link_ids
        ]

    def test_multiple_link_failures_create_single_isolation_root(self, tmp_path):
        pipeline, store, _ = self._make_pipeline(tmp_path)
        store.save_alert_events(self._link_alerts("l1", "l2", "l3"))

        outcome = DetectionOutcome()
        pipeline._evaluate_device_isolation(outcome)  # noqa: SLF001

        assert len(outcome.alerts) == 1
        isolation = outcome.alerts[0]
        assert isolation.alert_type == "device_isolation"
        assert isolation.severity == "critical"
        assert isolation.dedup_key == "device_isolation:d1"
        assert "SW-DIST-A" in isolation.title
        assert "3 条链路同时中断" in isolation.title

        store.save_alert_events(outcome.alerts)
        store.save_alert_events([
            Alert(
                alert_type="device_unreachable",
                severity="critical",
                title="设备不可达：SW-DIST-A",
                dedup_key="device_unreachable:d1",
                device_id="d1",
                state="active",
            ),
            Alert(
                alert_type="host_down",
                severity="critical",
                title="主机离线：PC-1",
                dedup_key="host_down:pc1",
                device_id="d1",
                state="active",
            ),
            Alert(
                alert_type="health_issue",
                severity="critical",
                title="网络健康问题：接口异常",
                dedup_key="health_issue:i1",
                device_id="SW-A1",
                state="active",
            ),
        ])

        suppressed = pipeline._apply_dependency_suppression()  # noqa: SLF001

        expected = {
            "link_down:l1",
            "link_down:l2",
            "link_down:l3",
            "device_unreachable:d1",
            "host_down:pc1",
            "health_issue:i1",
        }
        assert set(suppressed) == expected
        assert set(suppressed.values()) == {"device_isolation:d1"}
        assert store.active_alert("device_isolation:d1")["suppressed_by"] is None

    def test_single_link_failure_does_not_escalate(self, tmp_path):
        pipeline, store, _ = self._make_pipeline(
            tmp_path, statuses=("down", "up", "up")
        )
        store.save_alert_events(self._link_alerts("l1"))

        outcome = DetectionOutcome()
        pipeline._evaluate_device_isolation(outcome)  # noqa: SLF001

        assert outcome.alerts == []

    def test_all_uplinks_down_escalates_even_if_downlink_up(self, tmp_path):
        """双上联同时中断即视为设备隔离，即使还有下联在线。"""
        pipeline, store, _ = self._make_pipeline(
            tmp_path, statuses=("down", "down", "up")
        )
        store.save_alert_events(self._link_alerts("l1", "l2"))

        outcome = DetectionOutcome()
        pipeline._evaluate_device_isolation(outcome)  # noqa: SLF001

        assert [alert.dedup_key for alert in outcome.alerts] == ["device_isolation:d1"]

    def test_isolation_cleared_when_links_recover(self, tmp_path):
        pipeline, store, _ = self._make_pipeline(
            tmp_path, statuses=("up", "up", "up")
        )
        store.save_alert_events([
            Alert(
                alert_type="device_isolation",
                severity="critical",
                title="设备隔离：SW-DIST-A（3 条链路同时中断）",
                dedup_key="device_isolation:d1",
                device_id="d1",
                state="active",
            )
        ])

        outcome = DetectionOutcome()
        pipeline._evaluate_device_isolation(outcome)  # noqa: SLF001

        assert outcome.alerts == []
        assert [event.dedup_key for event in outcome.cleared] == ["device_isolation:d1"]
        assert "解除" in outcome.cleared[0].title

    def test_isolation_notified_while_link_alerts_are_suppressed(self, tmp_path):
        """端到端：critical 隔离事件会进通知，warning 链路告警被抑制不打扰。"""
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
            alert_confirm_rounds=1,
            device_isolation_min_links=2,
        )
        store = Store(settings.db_path)
        store.init_db()

        def result_with(status):
            result = make_result(
                device_specs=[
                    ("c1", "Reachable"),
                    ("c2", "Reachable"),
                    ("d1", "Reachable"),
                    ("a1", "Reachable"),
                ],
                link_specs=[
                    ("l1", "c1", "d1", status),
                    ("l2", "c2", "d1", status),
                    ("l3", "d1", "a1", status),
                ],
            )
            for device in result.devices:
                device.hostname = self.NAMES[device.id]
            return result

        notified: List[Alert] = []

        class Notify:
            def enqueue(self, alert: Alert) -> bool:
                notified.append(alert)
                return True

            def notify_recoveries(self, rows) -> int:
                return 0

        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=ScriptedDriver([result_with("up"), result_with("down")]),
            notify=Notify(),
        )

        async def scenario():
            await pipeline.poll_once()  # 基线：链路正常
            await pipeline.poll_once()  # 三条链路同时中断

        run_async(scenario())

        assert [alert.dedup_key for alert in notified] == ["device_isolation:d1"]
        assert notified[0].severity == "critical"
        stats = store.alert_stats()
        assert stats["active"] == 4  # 3 条链路 + 1 条隔离根因
        assert stats["suppressed"] == 3


class TestSecurityPipeline:
    """安全事件接入流水线：新 MAC → 非法接入告警 → 通知。"""

    def test_rogue_host_creates_alert_and_notification(self, tmp_path):
        from tests.helpers import make_host, make_result as helper_result

        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
            alert_confirm_rounds=1,
            security_confirm_rounds=1,
        )
        store = Store(settings.db_path)
        store.init_db()
        clock = lambda: 1793340000.0  # noqa: E731
        security = SecurityDetector(
            settings,
            store,
            simulator=SecuritySimulator(clock=clock),
            clock=clock,
        )

        def result_with(hosts):
            result = helper_result(hosts=hosts, collected_at=1793340000.0)
            result.raw_hosts = list(hosts)
            return result

        known = make_host(
            host_id="h1", hostname="PC-1", ip="10.0.20.10", mac="00E0.1111.0001"
        )
        rogue = make_host(
            host_id="h2", hostname="ROGUE-PC", ip="10.0.20.99", mac="00E0.2222.0002"
        )
        notified: List[Alert] = []

        class Notify:
            def enqueue(self, alert: Alert) -> bool:
                notified.append(alert)
                return True

            def notify_recoveries(self, rows) -> int:
                return 0

        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=ScriptedDriver([result_with([known]), result_with([known, rogue])]),
            security=security,
            notify=Notify(),
        )

        async def scenario():
            await pipeline.poll_once()  # 首轮：建立资产基线
            await pipeline.poll_once()  # 新 MAC 接入

        run_async(scenario())

        active = store.load_active_alerts()
        assert [alert.alert_type for alert in active] == ["security_rogue_host"]
        assert active[0].dedup_key == "security_rogue_host:00E0.2222.0002"
        assert [alert.alert_type for alert in notified] == ["security_rogue_host"]


class TestFlapSuppression:
    """抖动抑制：窗口内反复恢复的目标，复发告警不再发通知。"""

    def _make_pipeline(self, tmp_path, clock, **overrides):
        settings = Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            **overrides,
        )
        store = Store(settings.db_path)
        store.init_db()
        simulator = SimulatorDriver(settings)
        return CollectorPipeline(
            settings=settings,
            store=store,
            driver=simulator,
            metrics_driver=simulator,
            clock=clock,
        )

    def test_repeated_recoveries_mark_flapping(self, tmp_path):
        now = [1000.0]
        pipeline = self._make_pipeline(
            tmp_path, lambda: now[0], flap_suppress_count=3, flap_suppress_window_seconds=1800.0
        )
        for _ in range(3):
            pipeline._note_recoveries([{"dedup_key": "host_down:h1"}])  # noqa: SLF001
        assert pipeline._is_flapping("host_down:h1") is True  # noqa: SLF001
        assert pipeline._is_flapping("host_down:other") is False  # noqa: SLF001

    def test_flapping_expires_after_window(self, tmp_path):
        now = [1000.0]
        pipeline = self._make_pipeline(
            tmp_path, lambda: now[0], flap_suppress_count=2, flap_suppress_window_seconds=60.0
        )
        pipeline._note_recoveries([{"dedup_key": "k"}])  # noqa: SLF001
        pipeline._note_recoveries([{"dedup_key": "k"}])  # noqa: SLF001
        assert pipeline._is_flapping("k") is True  # noqa: SLF001

        now[0] += 61.0
        pipeline._note_recoveries([])  # noqa: SLF001 - 触发窗口清理
        assert pipeline._is_flapping("k") is False  # noqa: SLF001

    def test_disabled_when_count_zero(self, tmp_path):
        now = [1000.0]
        pipeline = self._make_pipeline(
            tmp_path, lambda: now[0], flap_suppress_count=0, flap_suppress_window_seconds=60.0
        )
        for _ in range(10):
            pipeline._note_recoveries([{"dedup_key": "k"}])  # noqa: SLF001
        assert pipeline._is_flapping("k") is False  # noqa: SLF001

