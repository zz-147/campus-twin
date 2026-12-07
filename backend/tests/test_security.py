# -*- coding: utf-8 -*-
"""安全事件检测单测：资产基线 / 非法接入 / 位置变化 / IP 冲突 / 仿真演练。"""
from __future__ import annotations

from app.config import Settings
from app.security import SecurityDetector, SecuritySimulator
from app.store import Store
from tests.helpers import make_host, make_result

T0 = 1793340000.0


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_detector(tmp_path, **overrides):
    values = {
        "db_path": str(tmp_path / "security.db"),
        "driver": "netcon",
        "simulate_metrics": False,
        "security_confirm_rounds": 1,
    }
    values.update(overrides)
    settings = Settings(**values)
    store = Store(settings.db_path)
    store.init_db()
    clock = Clock()
    simulator = SecuritySimulator(clock=clock)
    detector = SecurityDetector(settings, store, simulator=simulator, clock=clock)
    return detector, store, simulator, clock


def result_with(*hosts, errors=None, raw=None, at=T0):
    result = make_result(hosts=list(hosts), errors=errors, collected_at=at)
    result.raw_hosts = list(raw) if raw is not None else list(hosts)
    return result


def pc(mac, ip="10.0.20.10", hostname="PC-1", device="SW-1", interface="Fa0/1", host_id=None):
    return make_host(
        host_id=host_id or "h-" + mac,
        hostname=hostname,
        ip=ip,
        mac=mac,
        connected_device_name=device,
        connected_interface=interface,
    )


def test_first_run_seeds_asset_baseline_without_alerts(tmp_path):
    detector, store, _, _ = make_detector(tmp_path)
    result = result_with(pc("00E0.1111.0001"))

    alerts, cleared = detector.evaluate(result, [])

    assert alerts == [] and cleared == []
    assets = store.load_security_assets()
    assert len(assets) == 1
    assert assets[0]["status"] == "known"
    assert assets[0]["source"] == "seeded"


def test_new_mac_creates_rogue_alert(tmp_path):
    detector, store, _, _ = make_detector(tmp_path)
    detector.evaluate(result_with(pc("00E0.1111.0001")), [])
    rogue = pc(
        "00E0.2222.0002",
        ip="10.0.20.99",
        hostname="ROGUE-PC",
        device="SW-TS-2960",
        interface="Fa0/9",
    )

    alerts, cleared = detector.evaluate(
        result_with(pc("00E0.1111.0001"), rogue), []
    )

    assert cleared == []
    assert [alert.alert_type for alert in alerts] == ["security_rogue_host"]
    assert alerts[0].severity == "critical"
    assert alerts[0].dedup_key == "security_rogue_host:00E0.2222.0002"
    assert "ROGUE-PC" in alerts[0].title
    asset = store.get_security_asset("00E0.2222.0002")
    assert asset["status"] == "pending"


def test_confirm_asset_resolves_rogue_alert(tmp_path):
    detector, store, _, _ = make_detector(tmp_path)
    detector.evaluate(result_with(pc("00E0.1111.0001")), [])
    rogue = pc("00E0.2222.0002", ip="10.0.20.99", hostname="ROGUE-PC")
    alerts, _ = detector.evaluate(result_with(pc("00E0.1111.0001"), rogue), [])
    rogue_alert = next(alert for alert in alerts if alert.alert_type == "security_rogue_host")

    detector.confirm_asset("00E0.2222.0002")
    assert store.get_security_asset("00E0.2222.0002")["status"] == "known"

    alerts_after, cleared = detector.evaluate(
        result_with(pc("00E0.1111.0001"), rogue), [rogue_alert]
    )

    assert alerts_after == []
    assert [event.dedup_key for event in cleared] == [rogue_alert.dedup_key]
    assert "解除" in cleared[0].title


def test_known_host_move_creates_changed_alert_and_confirm_clears(tmp_path):
    detector, store, _, _ = make_detector(tmp_path)
    detector.evaluate(result_with(pc("00E0.1111.0001")), [])
    moved = pc(
        "00E0.1111.0001",
        hostname="PC-1",
        device="SW-2",
        interface="Fa0/2",
    )

    alerts, _ = detector.evaluate(result_with(moved), [])
    changed = next(alert for alert in alerts if alert.alert_type == "security_host_changed")
    assert changed.severity == "warning"
    assert "接入设备" in changed.detail and "端口" in changed.detail

    detector.confirm_asset("00E0.1111.0001")
    alerts_after, cleared = detector.evaluate(result_with(moved), [changed])

    assert alerts_after == []
    assert [event.dedup_key for event in cleared] == [changed.dedup_key]


def test_ip_change_alone_is_not_an_alert_by_default(tmp_path):
    """DHCP 环境下 IP 变化是正常的：只换 IP、不换端口不告警。"""
    detector, _, _, _ = make_detector(tmp_path)
    detector.evaluate(result_with(pc("00E0.1111.0001", ip="10.0.20.10")), [])

    moved_ip = pc("00E0.1111.0001", ip="10.0.20.11")
    alerts, _ = detector.evaluate(result_with(moved_ip), [])

    assert not any(alert.alert_type == "security_host_changed" for alert in alerts)


def test_ip_change_alerts_when_static_network_enabled(tmp_path):
    detector, _, _, _ = make_detector(tmp_path, security_alert_on_ip_change=True)
    detector.evaluate(result_with(pc("00E0.1111.0001", ip="10.0.20.10")), [])

    moved_ip = pc("00E0.1111.0001", ip="10.0.20.11")
    alerts, _ = detector.evaluate(result_with(moved_ip), [])

    changed = next(alert for alert in alerts if alert.alert_type == "security_host_changed")
    assert "IP" in changed.detail


def test_ip_conflict_detected_from_raw_hosts(tmp_path):
    detector, _, _, _ = make_detector(tmp_path)
    pc1 = pc("00E0.1111.0001", ip="10.0.20.10", hostname="PC-1")
    pc2 = pc("00E0.1111.0002", ip="10.0.20.11", hostname="PC-2")
    detector.evaluate(result_with(pc1, pc2), [])

    conflict1 = pc("00E0.1111.0001", ip="10.0.20.10", hostname="PC-1")
    conflict2 = pc("00E0.1111.0002", ip="10.0.20.10", hostname="PC-2")
    alerts, _ = detector.evaluate(result_with(conflict1, conflict2), [])

    conflict = next(alert for alert in alerts if alert.alert_type == "security_ip_conflict")
    assert conflict.severity == "critical"
    assert "10.0.20.10" in conflict.title
    assert "00E0.1111.0001" in conflict.detail
    assert "00E0.1111.0002" in conflict.detail


def test_ip_conflict_ignores_stale_records_of_same_nic(tmp_path):
    """同一 MAC 的历史 IP 记录不能被误判成 IP 冲突（NC 真实行为）。"""
    detector, _, _, _ = make_detector(tmp_path)
    pc1 = pc("00E0.1111.0001", ip="10.0.20.10", hostname="PC-1")
    pc2 = pc("00E0.1111.0002", ip="10.0.20.10", hostname="PC-2")
    detector.evaluate(result_with(pc1, pc2), [])

    # PC-1 换了 IP：旧记录仍留在 /host 里（同 MAC、旧 IP、旧 lastUpdated）
    stale_pc1 = make_host(
        host_id="h-old",
        hostname="PC-1",
        ip="10.0.20.10",
        mac="00E0.1111.0001",
        ping_status="SUCCESS",
        connected_device_name="SW-1",
        connected_interface="Fa0/1",
        last_updated="2026-11-25 12:00:00",
    )
    current_pc1 = make_host(
        host_id="h-new",
        hostname="PC-1",
        ip="10.0.20.11",
        mac="00E0.1111.0001",
        ping_status="SUCCESS",
        connected_device_name="SW-1",
        connected_interface="Fa0/1",
        last_updated="2026-11-26 12:00:00",
    )
    current_pc2 = pc("00E0.1111.0002", ip="10.0.20.10", hostname="PC-2")

    alerts, _ = detector.evaluate(
        result_with(current_pc1, current_pc2, raw=[stale_pc1, current_pc1, current_pc2]), []
    )

    assert not any(alert.alert_type == "security_ip_conflict" for alert in alerts)


def test_confirm_rounds_delays_real_security_alert(tmp_path):
    detector, _, _, _ = make_detector(tmp_path, security_confirm_rounds=2)
    detector.evaluate(result_with(pc("00E0.1111.0001")), [])
    rogue = pc("00E0.2222.0002", ip="10.0.20.99", hostname="ROGUE-PC")

    first, _ = detector.evaluate(result_with(pc("00E0.1111.0001"), rogue), [])
    second, _ = detector.evaluate(result_with(pc("00E0.1111.0001"), rogue), [])

    assert first == []
    assert [alert.alert_type for alert in second] == ["security_rogue_host"]


def test_ignored_asset_does_not_alert_again(tmp_path):
    detector, store, _, _ = make_detector(tmp_path)
    detector.evaluate(result_with(pc("00E0.1111.0001")), [])
    rogue = pc("00E0.2222.0002", ip="10.0.20.99", hostname="ROGUE-PC")
    alerts, _ = detector.evaluate(result_with(pc("00E0.1111.0001"), rogue), [])
    rogue_alert = next(alert for alert in alerts if alert.alert_type == "security_rogue_host")

    detector.ignore_asset("00E0.2222.0002")
    alerts_after, cleared = detector.evaluate(
        result_with(pc("00E0.1111.0001"), rogue), [rogue_alert]
    )
    assert alerts_after == []
    assert [event.dedup_key for event in cleared] == [rogue_alert.dedup_key]

    alerts_again, _ = detector.evaluate(result_with(pc("00E0.1111.0001"), rogue), [])
    assert alerts_again == []


def test_simulated_arp_spoof_alerts_and_clears(tmp_path):
    detector, _, simulator, _ = make_detector(tmp_path)
    host = pc("00E0.1111.0001", ip="10.0.20.10")
    detector.evaluate(result_with(host), [])

    simulator.inject_arp_spoof("10.0.20.10", "00DE.ADBE.EF01")
    alerts, _ = detector.evaluate(result_with(host), [])

    arp = next(alert for alert in alerts if alert.alert_type == "security_arp_spoof")
    assert arp.source == "simulator"
    assert "演练" in arp.title
    assert "非真实抓包" in arp.detail

    simulator.clear()
    alerts_after, cleared = detector.evaluate(result_with(host), [arp])
    assert alerts_after == []
    assert [event.dedup_key for event in cleared] == [arp.dedup_key]


def test_simulated_ddos_alerts_and_clears(tmp_path):
    detector, _, simulator, _ = make_detector(tmp_path)
    host = pc("00E0.1111.0001", ip="10.0.20.10")
    detector.evaluate(result_with(host), [])

    simulator.inject_ddos("SW-CORE-A-3650", "GigabitEthernet1/0/1")
    alerts, _ = detector.evaluate(result_with(host), [])

    ddos = next(alert for alert in alerts if alert.alert_type == "security_ddos")
    assert ddos.source == "simulator"
    assert "演练" in ddos.title

    simulator.clear()
    alerts_after, cleared = detector.evaluate(result_with(host), [ddos])
    assert alerts_after == []
    assert [event.dedup_key for event in cleared] == [ddos.dedup_key]
