# -*- coding: utf-8 -*-
"""W3 检测引擎：自建规则 + 恢复判定 + 告警降噪基础。

为什么自建规则而不是只信 NC issue？
=================================
2026-10-29 故障注入实测：PT NC 的 ``/assurance/health-issues`` 清除有 **>3 分钟延迟**
（host ping 早已 SUCCESS、健康度回 100%，issue 仍在），只依赖 NC issue 生命周期会
导致告警永远不消失。本引擎直接基于 NC 的**原始数据源状态**做判定：

规则清单（结构化，可单测）：:

    host_down             host.ping_status == FAILURE                  critical
    device_unreachable    device.reachabilityStatus == Unreachable      critical
    device_credential     collectionStatus in (Wrong credential, ...)   warning
    link_down             link.link_status == down / 链路从拓扑消失     warning
    device_isolation      同一设备多条链路（含全部上联）同时中断        critical
                          （Pipeline 基于 link_down 告警聚合升级）
    device_offline        设备从采集结果消失（端点未失败时）            critical
    health_issue          NC 原生 issue 新增（保留 NC 视角）            critical/warning
    device_online/link_up 一次性信息事件                                info
    security_*            安全事件（非法接入/位置变化/IP 冲突真实，        见 SecurityDetector
                          ARP/DDoS 为仿真演练，明确标注 source=simulator）

恢复判定（不依赖 NC issue 清除）：
- host_down：host pingStatus 恢复 SUCCESS → cleared；
- device_unreachable / device_credential：设备恢复可达 → cleared；
- link_down：链路状态恢复 up / 链路重新出现 → cleared；
- device_offline：设备重新出现 → cleared；
- health_issue：
  1) NC issue 从列表消失 → cleared；
  2) **NC issue 仍存在，但 issue 指向的 host/device 实际状态已恢复** →
     cleared 且 ``stale_source=True``，detail 注明“NC 问题记录滞后，数据源已恢复”。

降噪语义：
- 引擎只输出“新的 active 告警”与“本轮恢复事件”；同一 ``dedup_key`` 的 active 告警
  由 pipeline/store 保证只保留一条（重复出现不再入库/推送）；
- 恢复事件不逐条生成 info 告警行，而由 pipeline 聚合成一条 ``alerts_cleared`` 摘要；
- 防抖：``confirm_rounds > 1`` 且 pipeline 传入 ``pending`` 时，候选告警要连续 N 轮异常
  才放行（NC 偶发的单轮抖动不产生告警）；计数由 pipeline 持有，引擎自身无状态；
- 目标消失的 active 告警（在 NC 里删了设备、在 PT 里换了拓扑）在 ``orphan_rounds`` 轮后
  按“目标已不存在”清除（``ClearedEvent.target_gone=True``），不再永久挂着。

时间基准：
- 所有输出告警的 ``observed_at`` 使用宿主机采集时间 ``current.collected_at``；
- NC 原始时间（issueTimestamp / lastUpdated）写入 ``source_ts`` 供审计；
  PT 仿真时钟与宿主机实测差约 10 分钟，两者不混用。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Set

from app.collectors.base import CollectResult
from app.models import (
    Alert,
    Device,
    HealthIssue,
    Host,
    Link,
    is_ping_failure,
    is_unreachable,
)

logger = logging.getLogger("campus_twin.detection")

# 规则目录（/api/detection/rules 与 README 共用，保证“规则结构化、可核对”）
RULE_CATALOG: List[Dict[str, Any]] = [
    {
        "rule_id": "host_down",
        "source": "NC GET /host -> pingStatus",
        "trigger": "ping_status == FAILURE",
        "severity": "critical",
        "recovery": "pingStatus 恢复 SUCCESS（不依赖 NC issue 清除）",
        "dedup_key": "host_down:<host_id>",
    },
    {
        "rule_id": "device_unreachable",
        "source": "NC GET /network-device -> reachabilityStatus",
        "trigger": "reachabilityStatus == Unreachable",
        "severity": "critical",
        "recovery": "reachabilityStatus 恢复可达",
        "dedup_key": "device_unreachable:<device_id>",
    },
    {
        "rule_id": "device_credential",
        "source": "NC GET /network-device -> collectionStatus",
        "trigger": "collectionStatus == Wrong credential / Unreachable",
        "severity": "warning",
        "recovery": "collectionStatus 恢复正常",
        "dedup_key": "device_unreachable:<device_id>",
    },
    {
        "rule_id": "link_down",
        "source": "NC GET /topology/physical-topology -> linkStatus",
        "trigger": "linkStatus == down 或链路从拓扑消失",
        "severity": "warning",
        "recovery": "linkStatus 恢复 up / 链路重新出现",
        "dedup_key": "link_down:<link_id>",
    },
    {
        "rule_id": "device_isolation",
        "source": "Pipeline 拓扑推导（link_down 告警 + 核心最短跳数）",
        "trigger": "同一设备 >= N 条链路同时中断，且全部链路或全部上联均中断",
        "severity": "critical",
        "recovery": "链路恢复至不再满足隔离条件（全部链路/全部上联均不再全断）",
        "dedup_key": "device_isolation:<device_id>",
    },
    {
        "rule_id": "device_offline",
        "source": "NC GET /network-device（设备列表变化）",
        "trigger": "上一轮存在的设备本轮消失（设备端点未报错）",
        "severity": "critical",
        "recovery": "设备重新出现在采集结果",
        "dedup_key": "device_offline:<device_id>",
    },
    {
        "rule_id": "health_issue",
        "source": "NC GET /assurance/health-issues",
        "trigger": "出现新的 NC 原生健康问题",
        "severity": "critical/warning",
        "recovery": "issue 消失；或 issue 仍在但 host/device 实际状态已恢复（stale_source=True）",
        "dedup_key": "health_issue:<issue_id>",
    },
    {
        "rule_id": "device_online / link_up",
        "source": "NC GET /network-device、/topology",
        "trigger": "新增设备 / 新增链路",
        "severity": "info",
        "recovery": "一次性事件（state=info，无 active 生命周期）",
        "dedup_key": "device_online:<id> / link_up:<id>",
    },
    {
        "rule_id": "metric_high",
        "source": "行为仿真指标（cpu_pct / mem_pct / if_utilization_pct）",
        "trigger": "同一设备/端口连续 N 轮高于配置阈值（METRIC_ALERT_RULES）",
        "severity": "warning",
        "recovery": "指标回落到阈值以下（下一轮检测即恢复）",
        "dedup_key": "metric_high:<device_id>:<metric>:<interface or ->",
    },
    {
        "rule_id": "security_rogue_host",
        "source": "NC GET /host + 安全资产基线（SecurityDetector）",
        "trigger": "出现不在白名单里的新 MAC（连续 N 轮确认）",
        "severity": "critical",
        "recovery": "管理员确认/忽略该资产，或主机离线",
        "dedup_key": "security_rogue_host:<mac>",
    },
    {
        "rule_id": "security_host_changed",
        "source": "NC GET /host 与资产基线对比（SecurityDetector）",
        "trigger": "已知 MAC 的接入设备/端口变化（IP 变化默认忽略，静态 IP 可开 SECURITY_ALERT_ON_IP_CHANGE）",
        "severity": "warning",
        "recovery": "恢复原接入位置，或管理员确认新位置",
        "dedup_key": "security_host_changed:<mac>",
    },
    {
        "rule_id": "security_ip_conflict",
        "source": "NC GET /host 合并前原始记录（SecurityDetector）",
        "trigger": "同一 IP 对应多个 MAC（疑似 ARP 欺骗信号）",
        "severity": "critical",
        "recovery": "IP/MAC 冲突消失",
        "dedup_key": "security_ip_conflict:<ip>",
    },
    {
        "rule_id": "security_arp_spoof",
        "source": "安全演练注入（PT 无 ARP/DAI 日志，非真实抓包）",
        "trigger": "/api/debug/security/arp-spoof 注入",
        "severity": "critical",
        "recovery": "演练事件过期或 /api/debug/security/reset",
        "dedup_key": "security_arp_spoof:<ip>",
    },
    {
        "rule_id": "security_ddos",
        "source": "安全演练注入（PT 无接口计数器，非真实流量检测）",
        "trigger": "/api/debug/security/ddos 注入",
        "severity": "critical",
        "recovery": "演练事件过期或 /api/debug/security/reset",
        "dedup_key": "security_ddos:<device>:<interface or ->",
    },
]

# 判断 collectionStatus 是否代表采集/凭证异常
_CREDENTIAL_STATUS = ("wrong credential", "unreachable", "wrong credentials")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{1,}")


class PreviousState(Protocol):
    """检测引擎需要的“上一轮状态”结构（避免与 pipeline 循环 import）。"""

    devices: Dict[str, Device]
    hosts: Dict[str, Host]
    links: Dict[str, Link]
    issues: Dict[str, HealthIssue]


@dataclass
class DetectionConfig:
    """规则阈值/级别配置（默认值即生产配置，测试可覆盖）。"""

    host_down_severity: str = "critical"
    device_unreachable_severity: str = "critical"
    device_credential_severity: str = "warning"
    link_down_severity: str = "warning"
    max_alerts_per_poll: int = 200
    # 单条 issue detail 最大长度（防止 NC 描述过长写爆告警列表）
    max_detail_length: int = 500
    # 防抖：同一 dedup_key 连续 N 轮异常才生成告警（1 = 关闭）。计数由 pipeline
    # 持有并经 ``evaluate(pending=...)`` 传入，引擎自身不保存跨轮状态。
    confirm_rounds: int = 1
    # 目标实体从采集结果中连续 N 轮消失后，它的 active 告警判定失效并清除（0 = 关闭）。
    orphan_rounds: int = 0


@dataclass
class PendingCandidate:
    """防抖中的告警候选：已连续异常的轮次 + 最近一次由规则产生的告警对象。

    ``required`` 是这条候选的确认门槛，按它**出现时**的轮数定：采集中断后恢复的宽限期里
    出现的候选，不会因为宽限期结束而提前放行。
    """

    rounds: int
    alert: Alert
    required: int = 1


@dataclass
class ClearedEvent:
    """一条告警的恢复事件（pipeline 会把它聚合为一条摘要，不逐条入库）。"""

    dedup_key: str
    alert_type: str
    title: str
    detail: str
    observed_at: float
    severity: str = "info"
    device_id: Optional[str] = None
    link_id: Optional[str] = None
    issue_id: Optional[str] = None
    source_ts: Optional[str] = None
    # True = NC 记录滞后，实际数据源已恢复
    stale_source: bool = False
    # True = 目标实体已从采集结果中消失，告警按“失效”清除（不是恢复）
    target_gone: bool = False

    def summary_item(self) -> Dict[str, Any]:
        return {
            "dedup_key": self.dedup_key,
            "alert_type": self.alert_type,
            "title": self.title,
            "device_id": self.device_id,
            "link_id": self.link_id,
            "issue_id": self.issue_id,
            "observed_at": self.observed_at,
            "source_ts": self.source_ts,
            "stale_source": self.stale_source,
            "target_gone": self.target_gone,
        }


@dataclass
class DetectionOutcome:
    """一轮检测结果：新告警 + 恢复事件 + 被标记 stale_source 的 issue id。"""

    alerts: List[Alert] = field(default_factory=list)
    cleared: List[ClearedEvent] = field(default_factory=list)
    stale_issue_ids: Set[str] = field(default_factory=set)
    baseline: bool = False

    @property
    def active_alerts(self) -> List[Alert]:
        return [alert for alert in self.alerts if alert.state == "active"]

    @property
    def info_events(self) -> List[Alert]:
        return [alert for alert in self.alerts if alert.state == "info"]

    def cleared_summary(self) -> Optional[Dict[str, Any]]:
        """把本轮多条恢复事件聚合成一条摘要（解决 11 条集中清除的噪声）。"""
        if not self.cleared:
            return None
        count = len(self.cleared)
        stale_count = sum(1 for event in self.cleared if event.stale_source)
        if stale_count:
            summary = (
                "本轮清除 {} 条告警（其中 {} 条因 NC 问题记录滞后，"
                "已按 host/device 实际状态判定恢复）"
            ).format(count, stale_count)
        else:
            summary = "本轮清除 {} 条告警".format(count)
        latest = max(event.observed_at for event in self.cleared)
        return {
            "count": count,
            "stale_source_count": stale_count,
            "summary": summary,
            "observed_at": latest,
            "items": [event.summary_item() for event in self.cleared[:20]],
        }


class DetectionEngine:
    """基于 NC 原始状态的自建规则检测引擎（无状态；状态由 pipeline/store 提供）。"""

    name = "self-rules-v1"

    def __init__(self, config: Optional[DetectionConfig] = None) -> None:
        self.config = config or DetectionConfig()

    # ------------------------------------------------------------------ #
    # 对外主入口
    # ------------------------------------------------------------------ #
    def evaluate(
        self,
        previous: Optional[PreviousState],
        current: CollectResult,
        active_alerts: Iterable[Alert] = (),
        baseline: bool = False,
        suppressed_keys: Iterable[str] = (),
        pending: Optional[Dict[str, PendingCandidate]] = None,
        absent: Optional[Dict[str, int]] = None,
        confirm_rounds: Optional[int] = None,
    ) -> DetectionOutcome:
        """对一轮采集结果执行全部规则。

        - ``previous``：上一轮成功采集的状态（首轮为 None）；
        - ``current``：本轮采集结果；
        - ``active_alerts``：当前仍在 active 的告警（来自 store，用于去重与恢复判定）；
        - ``baseline``：是否首轮基线（仅作为标记，是否广播由 pipeline 决定）；
        - ``suppressed_keys``：已按 stale_source 恢复、但 NC 记录仍在的 dedup_key，
          用于抑制 NC issue 持续存在导致的反复告警；
        - ``pending``：防抖计数（dedup_key -> 候选），由 pipeline 持有、引擎就地更新；
          传入且确认轮数 > 1 时才防抖；
        - ``absent``：目标消失轮次计数（dedup_key -> 轮数），同样由 pipeline 持有；
          传入且 ``orphan_rounds > 0`` 时才清除失效告警；
        - ``confirm_rounds``：本轮的确认轮数（pipeline 在采集中断后恢复的宽限期内会调大），
          不传则用 ``config.confirm_rounds``。
        """
        observed_at = float(current.collected_at or time.time())
        active = self._index_active(active_alerts)
        emitted: Set[str] = set()
        outcome = DetectionOutcome(baseline=baseline)

        self._rule_hosts(outcome, previous, current, active, emitted, observed_at)
        self._rule_devices(outcome, current, active, emitted, observed_at)
        self._rule_links(outcome, previous, current, active, emitted, observed_at)
        self._rule_device_presence(outcome, previous, current, active, emitted, observed_at)
        suppressed = set(suppressed_keys)
        self._rule_health_issues(
            outcome, current, active, emitted, observed_at, suppressed
        )
        limit = confirm_rounds if confirm_rounds else self.config.confirm_rounds
        if pending is not None and limit > 1:
            self._apply_confirm_rounds(outcome, current, pending, observed_at, baseline, limit)
        if absent is not None and self.config.orphan_rounds > 0:
            self._rule_orphans(outcome, current, active, observed_at, absent)

        if len(outcome.alerts) > self.config.max_alerts_per_poll:
            logger.warning(
                "单轮检测到 %d 条新告警，截断为 %d 条",
                len(outcome.alerts),
                self.config.max_alerts_per_poll,
            )
            outcome.alerts = outcome.alerts[: self.config.max_alerts_per_poll]
        if outcome.cleared:
            logger.info(
                "检测到 %d 条告警恢复（其中 %d 条 stale_source、%d 条目标已不存在按失效清除）",
                len(outcome.cleared),
                sum(1 for event in outcome.cleared if event.stale_source),
                sum(1 for event in outcome.cleared if event.target_gone),
            )
        return outcome

    def rule_catalog(self) -> List[Dict[str, Any]]:
        """规则目录（供 /api/detection/rules 与文档展示）。"""
        return [dict(item) for item in RULE_CATALOG]

    # ------------------------------------------------------------------ #
    # 规则实现
    # ------------------------------------------------------------------ #
    def _rule_hosts(
        self,
        outcome: DetectionOutcome,
        previous: Optional[PreviousState],
        current: CollectResult,
        active: Dict[str, Alert],
        emitted: Set[str],
        observed_at: float,
    ) -> None:
        """host_down：NC /host 的 pingStatus 直接判定，恢复即清除。"""
        # /host 端点失败且无数据：本轮不能判断主机状态，跳过（避免误报全部恢复）
        if "hosts" in (current.errors or {}) and not current.hosts:
            logger.debug("本轮 /host 采集失败，跳过 host_down 规则")
            return

        current_hosts = {host.id: host for host in current.hosts}
        previous_hosts: Dict[str, Host] = getattr(previous, "hosts", {}) if previous else {}
        for host in current.hosts:
            if not is_ping_failure(host.ping_status):
                continue
            key = self._key("host_down", host.id)
            if key in active or key in emitted:
                continue
            name = host.hostname or host.ip or host.id
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="host_down",
                    severity=self.config.host_down_severity,
                    title="主机离线：{}".format(name),
                    detail="NC /host pingStatus={}；主机 {}({}) 与网络失联{}".format(
                        host.ping_status,
                        name,
                        host.ip or "无 IP",
                        "（接入交换机 {} {}）".format(
                            host.connected_device_name, host.connected_interface
                        )
                        if host.connected_device_name
                        else "",
                    ),
                    dedup_key=key,
                    observed_at=observed_at,
                    source_ts=_str_or_none(host.last_updated),
                    # 告警尽量关联到接入设备 id：优先 connectedDeviceId，
                    # 否则用 connectedNetworkDeviceName 在当前设备列表里反查。
                    device_id=host.connected_device_id
                    or self._device_id_by_name(host.connected_device_name, current.devices),
                ),
            )

        # 恢复：active 的 host_down 告警，对应主机本轮 pingStatus 已非 FAILURE
        for key, incident in active.items():
            if not key.startswith("host_down:"):
                continue
            host_id = key.split(":", 1)[1]
            host = current_hosts.get(host_id)
            if host is None or is_ping_failure(host.ping_status):
                continue
            if not host.ping_status:  # 无明确状态时不做恢复判定
                continue
            previous_status = (
                previous_hosts[host_id].ping_status
                if host_id in previous_hosts
                else incident.title
            )
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="host_down",
                    title="主机恢复：{}".format(host.hostname or host.ip or host_id),
                    detail="pingStatus {} -> {}（按数据源实际状态判定恢复，不等 NC issue 清除）".format(
                        previous_status or "FAILURE", host.ping_status
                    ),
                    observed_at=observed_at,
                    device_id=incident.device_id or host.connected_device_id,
                )
            )

    def _rule_devices(
        self,
        outcome: DetectionOutcome,
        current: CollectResult,
        active: Dict[str, Alert],
        emitted: Set[str],
        observed_at: float,
    ) -> None:
        """device_unreachable / device_credential：基于 reachabilityStatus + collectionStatus。"""
        if "devices" in (current.errors or {}) and not current.devices:
            logger.debug("本轮 /network-device 采集失败，跳过设备可达性规则")
            return

        current_devices = {device.id: device for device in current.devices}
        for device in current.devices:
            unreachable = is_unreachable(device.reachability)
            credential_issue = self._has_credential_issue(device)
            if not unreachable and not credential_issue:
                continue
            key = self._key("device_unreachable", device.id)
            if key in active or key in emitted:
                continue
            name = device.hostname or device.management_ip or device.id
            severity = (
                self.config.device_unreachable_severity
                if unreachable
                else self.config.device_credential_severity
            )
            title = (
                "设备不可达：{}".format(name)
                if unreachable
                else "设备采集异常：{}".format(name)
            )
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="device_unreachable",
                    severity=severity,
                    title=title,
                    detail="reachabilityStatus={}，collectionStatus={}（{}）".format(
                        device.reachability or "unknown",
                        device.collection_status or "unknown",
                        device.management_ip or "无管理 IP",
                    ),
                    dedup_key=key,
                    observed_at=observed_at,
                    source_ts=_str_or_none(device.last_updated),
                    device_id=device.id,
                ),
            )

        # 恢复：设备重新可达/采集正常
        for key, incident in active.items():
            if not key.startswith("device_unreachable:"):
                continue
            device_id = key.split(":", 1)[1]
            device = current_devices.get(device_id)
            if device is None:
                continue
            if is_unreachable(device.reachability) or self._has_credential_issue(device):
                continue
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="device_unreachable",
                    title="设备恢复可达：{}".format(
                        device.hostname or device.management_ip or device_id
                    ),
                    detail="reachabilityStatus={}，collectionStatus={}（数据源实际状态已恢复）".format(
                        device.reachability or "unknown",
                        device.collection_status or "unknown",
                    ),
                    observed_at=observed_at,
                    device_id=device_id,
                )
            )

    def _rule_links(
        self,
        outcome: DetectionOutcome,
        previous: Optional[PreviousState],
        current: CollectResult,
        active: Dict[str, Alert],
        emitted: Set[str],
        observed_at: float,
    ) -> None:
        """link_down：linkStatus down / 链路从拓扑消失；恢复 up / 重新出现。"""
        if "topology" in (current.errors or {}) and not current.topology.links:
            logger.debug("本轮 topology 采集失败，跳过 link_down 规则")
            return

        current_links = {link.id: link for link in current.topology.links}
        # 告警标题用设备名（UUID 对值班员不可读）；拓扑消失的链路用上一轮的名字兜底
        device_names = {device.id: (device.hostname or device.id) for device in current.devices}
        for device_id, device in (getattr(previous, "devices", {}) or {}).items():
            device_names.setdefault(device_id, device.hostname or device_id)
        for link in current.topology.links:
            if not _is_link_down(link.link_status):
                continue
            key = self._key("link_down", link.id)
            if key in active or key in emitted:
                continue
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="link_down",
                    severity=self.config.link_down_severity,
                    title="链路故障：{} <-> {}".format(
                        device_names.get(link.source, link.source),
                        device_names.get(link.target, link.target),
                    ),
                    detail="linkStatus={}（{}:{} <-> {}:{}）".format(
                        link.link_status,
                        device_names.get(link.source, link.source),
                        link.start_port_name or "?",
                        device_names.get(link.target, link.target),
                        link.end_port_name or "?",
                    ),
                    dedup_key=key,
                    observed_at=observed_at,
                    link_id=link.id,
                ),
            )

        # 恢复：链路重新 up
        for key, incident in active.items():
            if not key.startswith("link_down:"):
                continue
            link_id = key.split(":", 1)[1]
            link = current_links.get(link_id)
            if link is None or _is_link_down(link.link_status):
                continue
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="link_down",
                    title="链路恢复：{} <-> {}".format(
                        device_names.get(link.source, link.source),
                        device_names.get(link.target, link.target),
                    ),
                    detail="linkStatus 恢复 {}".format(link.link_status or "up"),
                    observed_at=observed_at,
                    link_id=link_id,
                    device_id=incident.device_id,
                )
            )

        if previous is None:
            return
        previous_links = getattr(previous, "links", {}) or {}
        # 链路从拓扑中消失：按中断处理（若已有 active 则不重复）
        for link_id in sorted(set(previous_links) - set(current_links)):
            key = self._key("link_down", link_id)
            if key in active or key in emitted:
                continue
            old_link = previous_links[link_id]
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="link_down",
                    severity=self.config.link_down_severity,
                    title="链路中断：{} <-> {}".format(
                        device_names.get(old_link.source, old_link.source),
                        device_names.get(old_link.target, old_link.target),
                    ),
                    detail="链路 {} 从拓扑中消失（{}:{} <-> {}:{}）".format(
                        link_id,
                        device_names.get(old_link.source, old_link.source),
                        old_link.start_port_name or "?",
                        old_link.target,
                        old_link.end_port_name or "?",
                    ),
                    dedup_key=key,
                    observed_at=observed_at,
                    link_id=link_id,
                ),
            )
        # 新增链路：一次性 info 事件
        for link_id in sorted(set(current_links) - set(previous_links)):
            key = self._key("link_up", link_id)
            if key in emitted:
                continue
            link = current_links[link_id]
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="link_up",
                    severity="info",
                    title="新增链路：{} <-> {}".format(link.source, link.target),
                    detail="拓扑新增链路 {}（{}:{} <-> {}:{}）".format(
                        link_id,
                        link.source,
                        link.start_port_name or "?",
                        link.target,
                        link.end_port_name or "?",
                    ),
                    dedup_key=key,
                    observed_at=observed_at,
                    link_id=link_id,
                    state="info",
                ),
            )

    def _rule_device_presence(
        self,
        outcome: DetectionOutcome,
        previous: Optional[PreviousState],
        current: CollectResult,
        active: Dict[str, Alert],
        emitted: Set[str],
        observed_at: float,
    ) -> None:
        """device_offline：设备从采集结果消失；device_online 为一次性 info 事件。"""
        if "devices" in (current.errors or {}) and not current.devices:
            logger.debug("本轮 /network-device 采集失败，跳过设备存在性规则")
            return

        current_devices = {device.id: device for device in current.devices}
        if previous is not None:
            previous_devices = getattr(previous, "devices", {}) or {}
            for device_id in sorted(set(previous_devices) - set(current_devices)):
                key = self._key("device_offline", device_id)
                if key in active or key in emitted:
                    continue
                device = previous_devices[device_id]
                self._emit(
                    outcome,
                    emitted,
                    self._alert(
                        rule_id="device_offline",
                        severity="critical",
                        title="设备离线：{}".format(device.hostname or device_id),
                        detail="设备 {}（{}）从采集结果中消失".format(
                            device.hostname or device_id,
                            device.management_ip or "无管理 IP",
                        ),
                        dedup_key=key,
                        observed_at=observed_at,
                        device_id=device_id,
                    ),
                )
            for device_id in sorted(set(current_devices) - set(previous_devices)):
                key = self._key("device_online", device_id)
                if key in emitted:
                    continue
                device = current_devices[device_id]
                self._emit(
                    outcome,
                    emitted,
                    self._alert(
                        rule_id="device_online",
                        severity="info",
                        title="设备上线：{}".format(device.hostname or device_id),
                        detail="新采集到设备 {}（{}）".format(
                            device.hostname or device_id,
                            device.management_ip or "无管理 IP",
                        ),
                        dedup_key=key,
                        observed_at=observed_at,
                        device_id=device_id,
                        state="info",
                    ),
                )

        # 恢复：active 的 device_offline 告警，设备重新出现
        for key, incident in active.items():
            if not key.startswith("device_offline:"):
                continue
            device_id = key.split(":", 1)[1]
            device = current_devices.get(device_id)
            if device is None:
                continue
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="device_offline",
                    title="设备恢复在线：{}".format(
                        device.hostname or device.management_ip or device_id
                    ),
                    detail="设备重新出现在采集结果中",
                    observed_at=observed_at,
                    device_id=device_id,
                )
            )

    def _rule_health_issues(
        self,
        outcome: DetectionOutcome,
        current: CollectResult,
        active: Dict[str, Alert],
        emitted: Set[str],
        observed_at: float,
        suppressed_keys: Set[str],
    ) -> None:
        """health_issue：保留 NC 原生 issue；恢复判定以 host/device 实际状态为准。"""
        current_issues = {issue.issue_id: issue for issue in current.issues}

        for issue in current.issues:
            key = self._key("health_issue", issue.issue_id)
            if key in active or key in emitted:
                continue
            # 该 issue 之前已按 stale_source 判定恢复，但 NC 记录仍在：
            # 只要目标 host/device 没有再次故障（False），就不再重复告警。
            if key in suppressed_keys:
                if self._issue_target_recovered(issue, current) is not False:
                    # 已按 stale_source 恢复且 NC 记录仍滞后：抑制重复告警，但继续在
                    # 快照里标记 stale_source（前端/接口仍能看到“NC 记录滞后”）。
                    outcome.stale_issue_ids.add(issue.issue_id)
                    logger.debug(
                        "issue %s 已按 stale_source 恢复且 NC 记录仍滞后，本轮抑制重复告警",
                        issue.issue_id,
                    )
                    continue
            name = issue.issue_name or issue.issue_id
            self._emit(
                outcome,
                emitted,
                self._alert(
                    rule_id="health_issue",
                    severity=issue.severity,
                    title="网络健康问题：{}".format(name),
                    detail=(issue.issue_description or "")[: self.config.max_detail_length],
                    dedup_key=key,
                    observed_at=observed_at,
                    source_ts=issue.source_ts,
                    issue_id=issue.issue_id,
                    device_id=issue.issue_source,
                ),
            )

        # /assurance/health-issues 端点失败且无数据：本轮不能判断 issue 消失/恢复
        if "issues" in (current.errors or {}) and not current.issues:
            logger.debug("本轮 health-issues 采集失败，跳过 issue 恢复判定")
            return

        for key, incident in active.items():
            if not key.startswith("health_issue:"):
                continue
            issue_id = key.split(":", 1)[1]
            issue = current_issues.get(issue_id)
            if issue is None:
                outcome.cleared.append(
                    ClearedEvent(
                        dedup_key=key,
                        alert_type="health_issue",
                        title="健康问题已清除：{}".format(
                            incident.title.replace("网络健康问题：", "") or issue_id
                        ),
                        detail="NC 健康问题 {} 已从列表中消失".format(issue_id),
                        observed_at=observed_at,
                        issue_id=issue_id,
                        device_id=incident.device_id,
                    )
                )
                continue

            # NC issue 仍在：交叉校验 host/device 实际状态，支持 stale_source 恢复
            recovered = self._issue_target_recovered(issue, current)
            if recovered is not True:
                continue
            outcome.stale_issue_ids.add(issue_id)
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="health_issue",
                    title="健康问题已恢复（NC 记录滞后）：{}".format(
                        issue.issue_name or issue_id
                    ),
                    detail=(
                        "NC issue {} 仍存在，但数据源实际状态已恢复"
                        "（host pingStatus=SUCCESS / device reachable），"
                        "按数据源状态判定 cleared；source_ts={}。"
                        "NC 问题记录滞后，数据源已恢复。"
                    ).format(issue_id, issue.source_ts or "unknown"),
                    observed_at=observed_at,
                    issue_id=issue_id,
                    source_ts=issue.source_ts,
                    device_id=issue.issue_source,
                    stale_source=True,
                )
            )

    # ------------------------------------------------------------------ #
    # 告警防抖 / 失效告警清除
    # ------------------------------------------------------------------ #
    def _apply_confirm_rounds(
        self,
        outcome: DetectionOutcome,
        current: CollectResult,
        pending: Dict[str, PendingCandidate],
        observed_at: float,
        baseline: bool,
        limit: int,
    ) -> None:
        """候选告警连续 ``limit`` 轮异常才放行（NC 偶发的单轮抖动不产生告警）。

        - 基线轮不防抖，沿用“首轮静默记录”的约定；
        - info 事件与恢复事件不防抖；
        - 门槛按候选**出现时**的 ``limit`` 定并记在候选上，之后 ``limit`` 变小也不提前放行
          （采集中断后恢复的宽限期结束时，宽限期里出现的候选不会立刻变成告警）；
        - 候选在本轮已不再异常 → 计数清零；对应端点失败、无法判断 → 计数保留；
        - “设备/链路从拓扑消失”是差分规则，只在变化的那一轮产生候选，之后各轮按
          “目标仍不存在”继续累计，凑满轮数时把最近产生的那个告警对象放行。
        """
        if baseline:
            pending.clear()
            return

        kept: List[Alert] = []
        produced: Set[str] = set()
        for alert in outcome.alerts:
            key = alert.dedup_key
            if alert.state != "active" or not key:
                kept.append(alert)
                continue
            candidate = pending.get(key)
            if candidate is None:
                candidate = PendingCandidate(rounds=0, alert=alert, required=limit)
            candidate.rounds += 1
            candidate.alert = alert
            produced.add(key)
            if candidate.rounds >= candidate.required:
                pending.pop(key, None)
                kept.append(alert)
            else:
                pending[key] = candidate

        for key, candidate in list(pending.items()):
            if key in produced:
                continue
            persists = self._candidate_persists(key, current)
            if persists is None:
                continue
            if not persists:
                del pending[key]
                continue
            if candidate.rounds + 1 >= candidate.required:
                del pending[key]
                # 放行时间取确认轮的观测时间，而不是候选首次出现的时间
                candidate.alert.created_at = observed_at
                candidate.alert.observed_at = observed_at
                kept.append(candidate.alert)
            else:
                candidate.rounds += 1
        outcome.alerts = kept

    def _candidate_persists(self, key: str, current: CollectResult) -> Optional[bool]:
        """本轮没有重新产生的候选，其异常是否仍然成立；None = 本轮无法判断。

        状态类规则（host_down / device_unreachable / health_issue）只要异常还在就会
        每轮重新产生候选，所以走到这里的一律算消失；只有差分规则（设备/链路从拓扑
        消失）按目标是否仍不存在判断。对应端点失败的轮次两种都不判，计数保留。
        """
        rule, _, _target = key.partition(":")
        if self._endpoint_failed(rule, current):
            return None
        if rule in ("device_offline", "link_down"):
            return self._target_absent(key, current)
        return False

    def _rule_orphans(
        self,
        outcome: DetectionOutcome,
        current: CollectResult,
        active: Dict[str, Alert],
        observed_at: float,
        absent: Dict[str, int],
    ) -> None:
        """目标实体已从采集结果消失的 active 告警：连续 ``orphan_rounds`` 轮后判定失效。

        在 NC 里删设备、在 PT 里换拓扑之后，旧告警等不到“目标恢复”，会永远挂在
        active 里（接口又不允许删 active）。这里按“对应端点正常 + 目标连续 N 轮不在
        采集结果里”清除；端点失败的轮次不计，目标重新出现则清零。
        """
        limit = self.config.orphan_rounds
        for key, incident in active.items():
            missing = self._target_absent(key, current)
            if missing is None:
                continue
            if not missing:
                absent.pop(key, None)
                continue
            rounds = absent.get(key, 0) + 1
            if rounds < limit:
                absent[key] = rounds
                continue
            absent.pop(key, None)
            title = incident.title or key
            label = title.split("：", 1)[1] if "：" in title else title
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type=incident.alert_type,
                    title="告警已失效（目标已不存在）：{}".format(label),
                    detail=(
                        "目标实体连续 {} 轮未出现在采集结果中（对应端点正常），"
                        "判定为已从拓扑移除".format(limit)
                    ),
                    observed_at=observed_at,
                    device_id=incident.device_id,
                    link_id=incident.link_id,
                    target_gone=True,
                )
            )

    @staticmethod
    def _endpoint_failed(rule: str, current: CollectResult) -> bool:
        """规则依赖的端点本轮是否失败（与各规则的跳过条件一致）。"""
        errors = current.errors or {}
        if rule in ("device_unreachable", "device_offline"):
            return "devices" in errors and not current.devices
        if rule == "host_down":
            return "hosts" in errors and not current.hosts
        if rule == "link_down":
            return "topology" in errors and not current.topology.links
        if rule == "health_issue":
            return "issues" in errors and not current.issues
        return False

    def _target_absent(self, key: str, current: CollectResult) -> Optional[bool]:
        """dedup_key 指向的 host/device/link 是否不在本轮采集结果里。

        返回 None 表示对应端点本轮失败、无法判断，或者不是这三类告警
        （health_issue 有自己的恢复判定，不在这里处理）。
        """
        rule, _, target = key.partition(":")
        if self._endpoint_failed(rule, current):
            return None
        if rule in ("device_unreachable", "device_offline"):
            return all(device.id != target for device in current.devices)
        if rule == "host_down":
            return all(host.id != target for host in current.hosts)
        if rule == "link_down":
            return all(link.id != target for link in current.topology.links)
        return None

    # ------------------------------------------------------------------ #
    # 辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _index_active(active_alerts: Iterable[Alert]) -> Dict[str, Alert]:
        index: Dict[str, Alert] = {}
        for alert in active_alerts:
            if alert.dedup_key and alert.dedup_key not in index:
                index[alert.dedup_key] = alert
        return index

    @staticmethod
    def _key(rule_id: str, target_id: Any) -> str:
        return "{}:{}".format(rule_id, target_id)

    @staticmethod
    def _has_credential_issue(device: Device) -> bool:
        status = (device.collection_status or "").strip().lower()
        return status in _CREDENTIAL_STATUS

    def _alert(
        self,
        *,
        rule_id: str,
        severity: str,
        title: str,
        detail: str,
        dedup_key: str,
        observed_at: float,
        device_id: Optional[str] = None,
        link_id: Optional[str] = None,
        issue_id: Optional[str] = None,
        source_ts: Optional[str] = None,
        state: str = "active",
    ) -> Alert:
        """构造统一 Alert（时间基准：observed_at=宿主机时间，source_ts=NC 原始时间）。"""
        return Alert(
            alert_type=rule_id,
            severity=severity,
            title=title,
            detail=detail[: self.config.max_detail_length],
            dedup_key=dedup_key,
            device_id=device_id,
            link_id=link_id,
            issue_id=issue_id,
            created_at=observed_at,
            observed_at=observed_at,
            source_ts=source_ts,
            state=state,
            source="netcon",
        )

    @staticmethod
    def _emit(
        outcome: DetectionOutcome, emitted: Set[str], alert: Alert
    ) -> None:
        if alert.dedup_key in emitted:
            return
        emitted.add(alert.dedup_key)
        outcome.alerts.append(alert)

    # ---- NC issue -> 目标实体状态交叉校验（stale_source 恢复判定核心）---- #
    def _issue_target_recovered(
        self, issue: HealthIssue, current: CollectResult
    ) -> Optional[bool]:
        """判断 NC issue 指向的 host/device 是否已恢复。

        返回 True=已恢复 / False=仍故障 / None=无法映射到已知实体。
        """
        host_lookup = self._host_lookup(current.hosts)
        device_lookup = self._device_lookup(current.devices)

        # 候选匹配顺序：issueSource 优先，其次 issueName/description 中的 token
        candidates: List[str] = []
        source = _normalize_token(issue.issue_source)
        if source:
            candidates.append(source)
        for text in (issue.issue_name, issue.issue_description):
            for token in _tokens(text):
                key = _normalize_token(token)
                if key:
                    candidates.append(key)
        for candidate in candidates:
            host = host_lookup.get(candidate)
            if host is not None:
                if not host.ping_status:
                    return None
                return not is_ping_failure(host.ping_status)
            device = device_lookup.get(candidate)
            if device is not None:
                return not (
                    is_unreachable(device.reachability) or self._has_credential_issue(device)
                )
        return None

    @staticmethod
    def _device_id_by_name(
        name: Optional[str], devices: Sequence[Device]
    ) -> Optional[str]:
        """按设备 hostname/id 反查设备 id（host 记录只有接入设备名时用）。"""
        key = _normalize_token(name)
        if not key:
            return None
        for device in devices:
            if _normalize_token(device.hostname) == key or _normalize_token(device.id) == key:
                return device.id
        return None

    @staticmethod
    def _host_lookup(hosts: Sequence[Host]) -> Dict[str, Host]:
        lookup: Dict[str, Host] = {}
        for host in hosts:
            for value in (host.id, host.hostname, host.ip, host.mac):
                key = _normalize_token(value)
                if key and key not in lookup:
                    lookup[key] = host
        return lookup

    @staticmethod
    def _device_lookup(devices: Sequence[Device]) -> Dict[str, Device]:
        lookup: Dict[str, Device] = {}
        for device in devices:
            for value in (device.id, device.hostname, device.management_ip):
                key = _normalize_token(value)
                if key and key not in lookup:
                    lookup[key] = device
        return lookup


# --------------------------------------------------------------------------- #
# 模块级小工具
# --------------------------------------------------------------------------- #
def _is_link_down(status: Optional[str]) -> bool:
    """linkStatus 是否代表 down。

    Packet Tracer 的 physical-topology 用 ``1``/``0`` 表示 up/down
    （2026-12-06 实测：shutdown 接口后 linkStatus 从 "1" 变 "0"）；
    Cisco DNA Center 等控制器可能返回 up/down 字符串，两种都兼容。
    """
    if status is None:
        return False
    text = str(status).strip().lower()
    if not text:
        return False  # 未知状态不能当成 down（避免误报）
    if text in ("0", "down", "false", "disabled"):
        return True
    return "down" in text


def _normalize_token(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _tokens(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return _TOKEN_RE.findall(str(text))


def _str_or_none(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)
