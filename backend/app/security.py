# -*- coding: utf-8 -*-
"""安全事件检测（真实信号 + 仿真演练）。

数据源边界
==========
- **真实（source=netcon）**：
  * 非法接入：``/host`` 出现不在安全资产基线里的 MAC；
  * 接入位置变化：已知 MAC 的接入设备/端口/IP 与基线不一致；
  * IP 冲突：合并前的 ``/host`` 原始记录里同一 IP 对应多个 MAC
    （疑似 ARP 欺骗信号，需结合交换机 ARP 表进一步确认）。
- **仿真（source=simulator）**：
  * ARP 欺骗演练、DDoS 流量异常演练。PT 的 NC 不提供 ARP/DAI 日志与接口
    计数器，因此这两类只能由 ``/api/debug/security/*`` 注入，事件标题和详情
    显式标注“演练”，绝不冒充真实抓包检测。

生命周期
========
输出 ``Alert`` / ``ClearedEvent``，由 pipeline 统一落库、通知、建单与恢复。
真实规则连续 ``SECURITY_CONFIRM_ROUNDS`` 轮成立才告警（防 NC 单轮脏记录），
仿真演练事件立即触发；主机离线 / 位置恢复 / 冲突解除 / 演练结束后自动 cleared。
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.collectors.base import CollectResult
from app.config import Settings
from app.detection.rules import ClearedEvent
from app.models import Alert, Device, Host, SourceType, is_ping_failure
from app.store import Store

logger = logging.getLogger("campus_twin.security")

SECURITY_RULE_IDS: Tuple[str, ...] = (
    "security_rogue_host",
    "security_host_changed",
    "security_ip_conflict",
    "security_arp_spoof",
    "security_ddos",
)


def normalize_mac(value: Any) -> str:
    """MAC 统一成去空格大写（PT 返回 00E0.B0A6.6CB6 这种点分格式）。"""
    return str(value or "").strip().upper()


def _text(value: Any) -> str:
    return str(value or "").strip()


def _host_name(host: Host) -> str:
    return host.hostname or host.ip or host.id


@dataclass
class SimulatedSecurityEvent:
    """一条安全演练事件（内存态，带 TTL）。"""

    kind: str
    target: str
    detail: str
    expires_at: float
    interface: Optional[str] = None
    fake_mac: Optional[str] = None
    source: str = "simulator"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "detail": self.detail,
            "interface": self.interface,
            "fake_mac": self.fake_mac,
            "expires_at": self.expires_at,
            "source": self.source,
        }


class SecuritySimulator:
    """安全演练注入器（ARP 欺骗 / DDoS），仅内存态，重启即清空。"""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._events: Dict[Tuple[str, str], SimulatedSecurityEvent] = {}

    def inject_arp_spoof(
        self, host_ip: str, fake_mac: str, seconds: float = 300.0
    ) -> SimulatedSecurityEvent:
        ip = _text(host_ip)
        mac = normalize_mac(fake_mac)
        if not ip or not mac:
            raise ValueError("host_ip 与 fake_mac 均不能为空")
        ttl = max(float(seconds), 1.0)
        event = SimulatedSecurityEvent(
            kind="arp_spoof",
            target=ip,
            detail="IP {} 同时出现伪造 MAC {}（安全演练注入，非真实抓包）".format(
                ip, mac
            ),
            expires_at=self._clock() + ttl,
            fake_mac=mac,
        )
        self._events[("arp_spoof", ip)] = event
        logger.info("安全演练注入：ARP 欺骗 %s -> %s（%.0fs）", ip, mac, ttl)
        return event

    def inject_ddos(
        self, device: str, interface: Optional[str] = None, seconds: float = 300.0
    ) -> SimulatedSecurityEvent:
        name = _text(device)
        if not name:
            raise ValueError("device 不能为空")
        port = _text(interface) or None
        ttl = max(float(seconds), 1.0)
        target = "{}:{}".format(name, port or "-")
        event = SimulatedSecurityEvent(
            kind="ddos",
            target=target,
            detail=(
                "{} {} 出现持续高流量（安全演练注入；PT 无接口计数器，"
                "真实 DDoS 检测需 SNMP/NetFlow）"
            ).format(name, port or "上联"),
            expires_at=self._clock() + ttl,
            interface=port,
        )
        self._events[("ddos", target)] = event
        logger.info("安全演练注入：DDoS %s（%.0fs）", target, ttl)
        return event

    def active(self) -> List[SimulatedSecurityEvent]:
        """当前未过期的演练事件（顺带清理过期项）。"""
        now = self._clock()
        for key, event in list(self._events.items()):
            if event.expires_at <= now:
                self._events.pop(key, None)
        return list(self._events.values())

    def clear(self) -> int:
        count = len(self._events)
        self._events.clear()
        return count

    def status(self) -> List[Dict[str, Any]]:
        return [event.to_dict() for event in self.active()]


class SecurityDetector:
    """安全事件规则引擎（无状态；资产基线在 SQLite，演练事件在内存）。"""

    name = "security-rules-v1"

    def __init__(
        self,
        settings: Settings,
        store: Store,
        simulator: Optional[SecuritySimulator] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.store = store
        self.simulator = simulator
        self._clock = clock
        # 真实安全事件的连续成立轮数（dedup_key -> rounds）
        self._streaks: Dict[str, int] = {}

    # ------------------------------------------------------------------ #
    # 主入口
    # ------------------------------------------------------------------ #
    def evaluate(
        self,
        result: CollectResult,
        active_alerts: Sequence[Alert],
        baseline: bool = False,
    ) -> Tuple[List[Alert], List[ClearedEvent]]:
        """评估一轮安全事件，返回（新告警, 恢复事件）。

        ``baseline`` 仅用于语义对齐（首轮静默由 pipeline 负责广播/通知），
        资产基线 seed 由这里按“表为空 + autoseed”自行判断。
        """
        observed_at = float(result.collected_at or self._clock())
        all_active = list(active_alerts)
        if not self.settings.security_enabled:
            # 关闭安全模块时，把遗留的安全告警按“事件结束”清掉，避免永久挂着
            return [], [
                self._clear_event(alert, observed_at)
                for alert in all_active
                if alert.dedup_key and alert.alert_type in SECURITY_RULE_IDS
            ]
        active = {
            alert.dedup_key: alert
            for alert in all_active
            if alert.dedup_key and alert.alert_type in SECURITY_RULE_IDS
        }
        candidates: Dict[str, Alert] = {}
        hosts = list(result.hosts or [])
        hosts_failed = "hosts" in (result.errors or {}) and not hosts

        if not hosts_failed:
            self._evaluate_hosts(result, hosts, candidates, observed_at)
            self._evaluate_ip_conflicts(
                list(result.raw_hosts or hosts), result, candidates, observed_at
            )
        self._evaluate_simulated(candidates, observed_at)

        alerts: List[Alert] = []
        for key, alert in candidates.items():
            if key in active:
                self._streaks.pop(key, None)
                continue
            required = 1 if alert.source == "simulator" else max(
                int(self.settings.security_confirm_rounds), 1
            )
            rounds = self._streaks.get(key, 0) + 1
            if rounds < required:
                self._streaks[key] = rounds
                continue
            self._streaks.pop(key, None)
            alerts.append(alert)
        for key in list(self._streaks):
            if key not in candidates:
                self._streaks.pop(key, None)

        cleared: List[ClearedEvent] = []
        for key, alert in active.items():
            if key in candidates:
                continue
            cleared.append(self._clear_event(alert, observed_at))
        return alerts, cleared

    # ------------------------------------------------------------------ #
    # 真实规则：非法接入 / 位置变化
    # ------------------------------------------------------------------ #
    def _evaluate_hosts(
        self,
        result: CollectResult,
        hosts: Sequence[Host],
        candidates: Dict[str, Alert],
        observed_at: float,
    ) -> None:
        assets = {row["mac"]: row for row in self.store.load_security_assets()}
        if not assets and self.settings.security_asset_autoseed:
            self._seed_assets(hosts, observed_at)
            assets = {row["mac"]: row for row in self.store.load_security_assets()}
            logger.info("安全资产基线已建立：%d 台主机", len(assets))

        device_ids = self._device_id_lookup(result.devices)
        for host in hosts:
            mac = normalize_mac(host.mac)
            if not mac:
                continue
            asset = assets.get(mac)
            if asset is None:
                asset = self._create_pending_asset(host, mac, observed_at)
                assets[mac] = asset
                candidates[self._rogue_key(mac)] = self._rogue_alert(
                    host, mac, result.source, observed_at, device_ids
                )
                continue

            self._touch_asset(mac, host, observed_at)
            status = str(asset.get("status") or "pending")
            if status == "ignored":
                continue
            if status == "pending":
                candidates[self._rogue_key(mac)] = self._rogue_alert(
                    host, mac, result.source, observed_at, device_ids
                )
                continue
            diffs = self._location_diffs(asset, host)

            if diffs:
                candidates[self._changed_key(mac)] = self._changed_alert(
                    host, mac, asset, diffs, result.source, observed_at, device_ids
                )

    # ------------------------------------------------------------------ #
    # 真实规则：IP 冲突（疑似 ARP 欺骗信号）
    # ------------------------------------------------------------------ #
    def _evaluate_ip_conflicts(
        self,
        raw_hosts: Sequence[Host],
        result: CollectResult,
        candidates: Dict[str, Alert],
        observed_at: float,
    ) -> None:
        # NC 的 /host 会保留同 NIC 换 IP 的旧记录（旧记录可能仍 ping 成功），
        # 直接按 IP 分组会把“同一块网卡的历史 IP”误判成 IP 冲突。
        # 先按 MAC 只保留最新一条（ping 成功优先，其次 lastUpdated），再按 IP 分组。
        grouped: Dict[str, List[Host]] = {}
        for host in self._latest_hosts_by_mac(raw_hosts):
            ip = _text(host.ip)
            mac = normalize_mac(host.mac)
            if not ip or not mac:
                continue
            grouped.setdefault(ip, []).append(host)
        device_ids = self._device_id_lookup(result.devices)
        for ip, group in grouped.items():
            macs = {normalize_mac(host.mac) for host in group}
            if len(macs) < 2:
                continue
            key = "security_ip_conflict:{}".format(ip)
            candidates[key] = Alert(
                alert_type="security_ip_conflict",
                severity="critical",
                title="IP 冲突：{}（疑似 ARP 欺骗）".format(ip),
                detail=self._ip_conflict_detail(ip, group),
                dedup_key=key,
                device_id=self._host_device_id(group[0], device_ids),
                created_at=observed_at,
                observed_at=observed_at,
                state="active",
                source=result.source,
            )

    @classmethod
    def _latest_hosts_by_mac(cls, hosts: Sequence[Host]) -> List[Host]:
        """同一 MAC 只保留最新一条记录（用于 IP 冲突判定，规避 NC 历史记录）。"""
        best: Dict[str, Host] = {}
        for host in hosts:
            mac = normalize_mac(host.mac)
            if not mac:
                continue
            current = best.get(mac)
            if current is None or cls._host_rank(host) > cls._host_rank(current):
                best[mac] = host
        return list(best.values())

    @staticmethod
    def _host_rank(host: Host) -> Tuple[int, str, str]:
        """记录新旧排序：ping 成功优先，其次 NC lastUpdated，最后 id 兜底。"""
        return (
            0 if is_ping_failure(host.ping_status) else 1,
            str(host.last_updated or ""),
            str(host.id or ""),
        )

    @staticmethod
    def _ip_conflict_detail(ip: str, hosts: Sequence[Host]) -> str:
        items = []
        for host in hosts:
            items.append(
                "{}（MAC {}，接入 {} {}）".format(
                    host.hostname or "未知主机",
                    normalize_mac(host.mac) or "?",
                    host.connected_device_name or "?",
                    host.connected_interface or "?",
                )
            )
        return (
            "同一 IP {} 对应 {} 个 MAC：{}。"
            "属 NC /host 原始记录里的疑似 ARP 欺骗信号，需结合交换机 ARP 表确认。"
        ).format(ip, len(hosts), "；".join(items))

    # ------------------------------------------------------------------ #
    # 仿真演练：ARP 欺骗 / DDoS
    # ------------------------------------------------------------------ #
    def _evaluate_simulated(
        self,
        candidates: Dict[str, Alert],
        observed_at: float,
    ) -> None:
        if self.simulator is None:
            return
        for event in self.simulator.active():
            if event.kind == "arp_spoof":
                key = "security_arp_spoof:{}".format(event.target)
                candidates[key] = Alert(
                    alert_type="security_arp_spoof",
                    severity="critical",
                    title="ARP 欺骗演练：{}".format(event.target),
                    detail=event.detail,
                    dedup_key=key,
                    created_at=observed_at,
                    observed_at=observed_at,
                    state="active",
                    source="simulator",
                )
            elif event.kind == "ddos":
                key = "security_ddos:{}".format(event.target)
                candidates[key] = Alert(
                    alert_type="security_ddos",
                    severity="critical",
                    title="DDoS 流量异常演练：{}".format(event.target),
                    detail=event.detail,
                    dedup_key=key,
                    created_at=observed_at,
                    observed_at=observed_at,
                    state="active",
                    source="simulator",
                )

    # ------------------------------------------------------------------ #
    # 资产确认 / 忽略（供 API 调用；告警在下一轮检测自动 cleared）
    # ------------------------------------------------------------------ #
    def confirm_asset(self, mac: str) -> Dict[str, Any]:
        """确认资产：把最近一次观测固化为新基线（用于“新主机入白名单/接受换位置”）。"""
        target = normalize_mac(mac)
        row = self.store.get_security_asset(target)
        if row is None:
            raise KeyError(target)
        now = self._clock()
        self.store.update_security_asset(
            target,
            {
                "status": "known",
                "source": "manual",
                "hostname": row.get("last_hostname"),
                "ip": row.get("last_ip"),
                "device_id": row.get("last_device_id"),
                "device_name": row.get("last_device_name"),
                "interface": row.get("last_interface"),
                "updated_at": now,
            },
        )
        logger.info("安全资产已确认：%s", target)
        return self.store.get_security_asset(target) or {}

    def ignore_asset(self, mac: str) -> Dict[str, Any]:
        """忽略资产：不再对它的接入/位置变化告警（仍保留在库里可追溯）。"""
        target = normalize_mac(mac)
        row = self.store.get_security_asset(target)
        if row is None:
            raise KeyError(target)
        self.store.update_security_asset(
            target, {"status": "ignored", "updated_at": self._clock()}
        )
        logger.info("安全资产已忽略：%s", target)
        return self.store.get_security_asset(target) or {}

    # ------------------------------------------------------------------ #
    # 概览（/api/security/overview）
    # ------------------------------------------------------------------ #
    def overview(self, active_alerts: Sequence[Alert]) -> Dict[str, Any]:
        security_alerts = [
            alert for alert in active_alerts if alert.alert_type in SECURITY_RULE_IDS
        ]
        by_type = Counter(alert.alert_type for alert in security_alerts)
        return {
            "enabled": bool(self.settings.security_enabled),
            "simulation_enabled": bool(self.settings.security_simulation_enabled),
            "confirm_rounds": int(self.settings.security_confirm_rounds),
            "assets": self.store.security_asset_counts(),
            "alerts": {
                "count": len(security_alerts),
                "by_type": dict(by_type),
                "items": [alert.model_dump(mode="json") for alert in security_alerts[:50]],
            },
            "simulated": self.simulator.status() if self.simulator else [],
            "notes": [
                "非法接入 / 位置变化 / IP 冲突来自 NC /host 真实数据",
                "ARP 欺骗 / DDoS 为仿真演练（PT 无 ARP/DAI 日志与接口计数器）",
            ],
        }

    # ------------------------------------------------------------------ #
    # 资产辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _rogue_key(mac: str) -> str:
        return "security_rogue_host:{}".format(mac)

    @staticmethod
    def _changed_key(mac: str) -> str:
        return "security_host_changed:{}".format(mac)

    @staticmethod
    def _device_id_lookup(devices: Sequence[Device]) -> Dict[str, str]:
        lookup: Dict[str, str] = {}
        for device in devices:
            for value in (device.id, device.hostname, device.management_ip):
                key = _text(value).lower()
                if key:
                    lookup.setdefault(key, device.id)
        return lookup

    @staticmethod
    def _host_device_id(host: Host, device_ids: Dict[str, str]) -> Optional[str]:
        return host.connected_device_id or device_ids.get(
            _text(host.connected_device_name).lower()
        )

    def _rogue_alert(
        self,
        host: Host,
        mac: str,
        source: SourceType,
        observed_at: float,
        device_ids: Dict[str, str],
    ) -> Alert:
        return Alert(
            alert_type="security_rogue_host",
            severity="critical",
            title="非法接入：{}（MAC {}）".format(_host_name(host), mac),
            detail=(
                "MAC {} 首次出现在 {} {}（IP {}），不在安全资产白名单中；"
                "确认后加入白名单，或标记忽略。"
            ).format(
                mac,
                host.connected_device_name or "未知接入设备",
                host.connected_interface or "未知端口",
                host.ip or "无 IP",
            ),
            dedup_key=self._rogue_key(mac),
            device_id=self._host_device_id(host, device_ids),
            created_at=observed_at,
            observed_at=observed_at,
            state="active",
            source=source,
        )

    def _changed_alert(
        self,
        host: Host,
        mac: str,
        asset: Dict[str, Any],
        diffs: Sequence[str],
        source: SourceType,
        observed_at: float,
        device_ids: Dict[str, str],
    ) -> Alert:
        baseline = "{} {} / {}".format(
            asset.get("device_name") or "-",
            asset.get("interface") or "-",
            asset.get("ip") or "-",
        )
        current = "{} {} / {}".format(
            host.connected_device_name or "-",
            host.connected_interface or "-",
            host.ip or "-",
        )
        return Alert(
            alert_type="security_host_changed",
            severity="warning",
            title="主机接入位置异常：{}".format(_host_name(host)),
            detail=(
                "已知主机 {}（MAC {}）接入信息变化：{}；"
                "基线：{}；当前：{}。确认后把当前接入位置固化为新基线。"
            ).format(_host_name(host), mac, "、".join(diffs), baseline, current),
            dedup_key=self._changed_key(mac),
            device_id=self._host_device_id(host, device_ids),
            created_at=observed_at,
            observed_at=observed_at,
            state="active",
            source=source,
        )

    def _seed_assets(self, hosts: Sequence[Host], now: float) -> None:
        for host in hosts:
            mac = normalize_mac(host.mac)
            if not mac:
                continue
            payload = self._asset_payload(host, mac, now)
            payload.update({"status": "known", "source": "seeded"})
            self.store.upsert_security_asset(payload)

    def _create_pending_asset(
        self, host: Host, mac: str, now: float
    ) -> Dict[str, Any]:
        payload = self._asset_payload(host, mac, now)
        payload.update({"status": "pending", "source": "learned"})
        self.store.upsert_security_asset(payload)
        return payload

    @staticmethod
    def _asset_payload(host: Host, mac: str, now: float) -> Dict[str, Any]:
        return {
            "mac": mac,
            "hostname": _text(host.hostname) or None,
            "ip": _text(host.ip) or None,
            "device_id": _text(host.connected_device_id) or None,
            "device_name": _text(host.connected_device_name) or None,
            "interface": _text(host.connected_interface) or None,
            "last_hostname": _text(host.hostname) or None,
            "last_ip": _text(host.ip) or None,
            "last_device_id": _text(host.connected_device_id) or None,
            "last_device_name": _text(host.connected_device_name) or None,
            "last_interface": _text(host.connected_interface) or None,
            "first_seen": now,
            "last_seen": now,
            "updated_at": now,
        }

    def _touch_asset(self, mac: str, host: Host, now: float) -> None:
        self.store.update_security_asset(
            mac,
            {
                "last_hostname": _text(host.hostname) or None,
                "last_ip": _text(host.ip) or None,
                "last_device_id": _text(host.connected_device_id) or None,
                "last_device_name": _text(host.connected_device_name) or None,
                "last_interface": _text(host.connected_interface) or None,
                "last_seen": now,
                "updated_at": now,
            },
        )

    def _location_diffs(self, asset: Dict[str, Any], host: Host) -> List[str]:
        pairs = [
            (
                "接入设备",
                asset.get("device_name") or asset.get("device_id"),
                host.connected_device_name or host.connected_device_id,
            ),
            ("端口", asset.get("interface"), host.connected_interface),
        ]
        # DHCP 环境默认不把 IP 变化当作接入位置异常（IP 仍会记入 last_ip 供追溯）；
        # 静态 IP 网络可用 SECURITY_ALERT_ON_IP_CHANGE=true 打开强校验。
        if self.settings.security_alert_on_ip_change:
            pairs.append(("IP", asset.get("ip"), host.ip))
        diffs: List[str] = []
        for label, baseline, current in pairs:
            base_text = _text(baseline)
            current_text = _text(current)
            if base_text and current_text and base_text != current_text:
                diffs.append(label)
        return diffs

    @staticmethod
    def _clear_event(alert: Alert, observed_at: float) -> ClearedEvent:
        title = alert.title or alert.dedup_key
        label = title.split("：", 1)[1] if "：" in title else label_from_key(alert.dedup_key)
        clear_titles = {
            "security_rogue_host": "非法接入已解除：{}",
            "security_host_changed": "接入位置异常已恢复：{}",
            "security_ip_conflict": "IP 冲突已解除：{}",
            "security_arp_spoof": "ARP 欺骗演练结束：{}",
            "security_ddos": "DDoS 演练结束：{}",
        }
        return ClearedEvent(
            dedup_key=alert.dedup_key,
            alert_type=alert.alert_type,
            title=clear_titles.get(alert.alert_type, "安全事件已解除：{}").format(label),
            detail="安全信号已消失（主机离线 / 位置恢复 / 冲突解除 / 演练结束）",
            observed_at=observed_at,
            device_id=alert.device_id,
        )


def label_from_key(dedup_key: str) -> str:
    """从 dedup_key 里取可读目标（security_x:target -> target）。"""
    _, _, target = str(dedup_key or "").partition(":")
    return target or "未知目标"
