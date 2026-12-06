# -*- coding: utf-8 -*-
"""故障单：把"值得处理的告警"升级为有人负责的工单，并度量 MTTA / MTTR。

为什么需要故障单
================
告警回答"哪里出了问题"，故障单回答"谁在处理、处理到哪一步、花了多久"。
平台之前只有告警（会自动恢复、会被静默），没有"认领 → 处理 → 解决 → 关闭"的记录，
也就答不出答辩时最常被问的三个数：平均多久有人响应（MTTA）、平均多久恢复（MTTR）、
有多少单超时没人管。

生命周期
========
::

    open ──认领/分派──> acknowledged ──标记解决──> resolved ──关闭──> closed
     │                        │
     └──────── 关联告警恢复时自动 resolved ────────┘

- **自动建单**：``INCIDENT_SEVERITIES``（默认 critical）里的 active 告警在每轮采集后
  由 :meth:`IncidentService.reconcile` 自动建单；静默的告警、维护窗口内的告警不建单；
- **自动恢复**：关联告警恢复后，未关闭的单自动置为 resolved（故障没了就是没了，
  但"关闭"要人来点，方便补处理结论）；
- **SLA**：从建单时刻（``clock_at``）起算 ``INCIDENT_SLA_MINUTES``（默认 60），
  超时未解决记一次违约事件并推送；
- **超时升级**：未认领的单每到 ``ESCALATION_MINUTES`` 的一级（默认 30/60/120 分钟）
  推送一次升级通知；认领后不再升级；
- **不计时时段**：平台采不到数据期间（服务停机、PT 关着、NC 长时间不可用）没有人
  看得见故障，这段时间不计入 SLA / 升级（:meth:`IncidentService.on_collection_ok`
  把计时起点整体后移，时间线上记一条"计时顺延"）。

为什么从建单时刻起算，而不是从告警首次发生起算：平台停机期间积压的告警、熬过维护
窗口才建单的告警，首次发生时间可能早在几小时甚至几天之前；按那个时间算，单子一建
出来就已经"超时 3 天"，升级和违约卡片照发，却没有任何人有机会在超时前处理它。
正常运行时建单与告警确认在同一轮，两种算法只差几秒。告警本身持续了多久会写进
建单事件的时间线，不丢信息。

通知只发"升级"和"SLA 违约"两类事件：告警本身的卡片已经由通知服务发过，
这里再发一遍就是刷屏。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from .config import Settings
from .store import Store

logger = logging.getLogger(__name__)

STATUS_LABELS = {"open": "待处理", "acknowledged": "处理中", "resolved": "已解决", "closed": "已关闭"}
SEVERITY_LABELS = {"critical": "严重", "warning": "警告", "info": "提示"}
EVENT_LABELS = {
    "opened": "自动建单",
    "manual_open": "人工建单",
    "acknowledged": "认领",
    "assigned": "分派",
    "note": "备注",
    "resolved": "标记解决",
    "auto_resolved": "关联告警恢复，自动置为已解决",
    "closed": "关闭",
    "escalated": "超时升级",
    "sla_breached": "SLA 违约",
    "clock_paused": "计时顺延",
    "postmortem_saved": "保存复盘",
}
OPEN_STATES = ("open", "acknowledged")
# 两轮成功采集之间超出这个间隔才算"平台没在采"（实际阈值还与采集周期挂钩，见 gap_tolerance_seconds）
GAP_TOLERANCE_SECONDS = 60.0


class IncidentError(Exception):
    """故障单操作不合法；``status`` 是接口层应返回的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _as_dict(alert: Any) -> Dict[str, Any]:
    if isinstance(alert, dict):
        return alert
    dump = getattr(alert, "model_dump", None)
    return dict(dump()) if callable(dump) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mean(values: List[float]) -> Optional[float]:
    return round(sum(values) / len(values), 1) if values else None


class IncidentService:
    """故障单生命周期 + 超时升级 + MTTA / MTTR 统计。"""

    name = "incidents"

    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        maintenance: Any = None,
        notify: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.settings = settings
        self.maintenance = maintenance
        self.notify = notify
        self._clock = clock
        # 供 /api/health 观测
        self.created_count = 0
        self.auto_resolved_count = 0
        self.escalated_count = 0
        self.sla_breached_count = 0
        self.clock_paused_count = 0

    @property
    def gap_tolerance_seconds(self) -> float:
        """两轮成功采集之间允许的最大间隔；超过它才算平台没在采。

        固定下限兜住"采集周期很短、偶发超时"的抖动；采集周期本身很长时（例如每小时
        一轮）正常间隔就大于下限，必须按周期放宽，否则每一轮都会被当成采集中断。
        """
        return max(GAP_TOLERANCE_SECONDS, 2.0 * float(self.settings.poll_interval))

    def on_collection_ok(self, previous_at: Optional[float], now: Optional[float] = None) -> int:
        """一轮采集成功后调用；返回计时被顺延的故障单数。

        距上一轮成功采集超过 :attr:`gap_tolerance_seconds`，说明中间平台没有在采
        （服务停机、PT 关着、NC 长时间不可用）。这段时间没有人看得见故障，不该
        计入未结故障单的 SLA / 升级计时：把它们的 ``clock_at`` 整体后移。
        后移量不超过该故障单自己经历的中断时长（中断期间才建的单只顺延建单之后的部分）。
        """
        now = self._clock() if now is None else float(now)
        if previous_at is None:
            return 0
        gap = (now - float(previous_at)) - self.gap_tolerance_seconds
        if gap <= 0:
            return 0
        shifted = 0
        for incident in self.store.load_incidents(status=",".join(OPEN_STATES)):
            clock_at = self._clock_at_of(incident, now)
            pause = min(gap, now - clock_at)
            if pause <= 0:
                continue
            updated = self.store.update_incident(
                incident["id"],
                clock_at=clock_at + pause,
                timeline=self._event(
                    incident, "clock_paused", "system",
                    "平台约 {} 分钟未采集到数据，SLA / 升级计时顺延".format(int(pause // 60)),
                ),
            )
            if updated is not None:
                shifted += 1
                self.clock_paused_count += 1
        if shifted:
            logger.info(
                "采集中断约 %d 分钟：%d 张未结故障单的 SLA / 升级计时顺延", int(gap // 60), shifted
            )
        return shifted

    # ------------------------------------------------------------------ #
    # 每轮对账（pipeline 在告警落库后调用）
    # ------------------------------------------------------------------ #
    def reconcile(
        self, active_alerts: Sequence[Any], recovered: Sequence[Any] = ()
    ) -> Dict[str, int]:
        """该建单的建单、该恢复的恢复。返回 ``{created, resolved, suppressed}``。"""
        created = resolved = suppressed = 0
        active_keys = set()
        for alert in active_alerts:
            data = _as_dict(alert)
            if not data:
                continue
            key = _text(data.get("dedup_key"))
            observed_at = float(data.get("observed_at") or data.get("created_at") or 0.0)
            if key:
                active_keys.add(key)
            if not self._should_open(data):
                continue
            if self.maintenance is not None and self.maintenance.is_suppressed(data) is not None:
                suppressed += 1
                continue
            # 关闭过的单不会被同一次告警重新建出来（incident_for_alert 的口径）
            if key and self.store.incident_for_alert(key, observed_at) is None:
                self._open_from_alert(data, key)
                created += 1
        recoveries = {
            _text(_as_dict(row).get("dedup_key")): _as_dict(row) for row in recovered
        } if recovered else {}
        for incident in self.store.load_incidents(status=",".join(OPEN_STATES)):
            key = _text(incident.get("dedup_key"))
            if key and key not in active_keys:
                self._auto_resolve(incident, recoveries.get(key))
                resolved += 1
        return {"created": created, "resolved": resolved, "suppressed": suppressed}

    def _should_open(self, alert: Dict[str, Any]) -> bool:
        if not _text(alert.get("dedup_key")):
            return False
        if str(alert.get("state") or "active") != "active":
            return False
        if alert.get("status") == "silenced" or alert.get("deleted_at"):
            return False
        # 被上游根因（含设备隔离聚合）抑制的衍生告警不单独建单，只让根因建一张
        if _text(alert.get("suppressed_by")):
            return False
        severity = str(alert.get("severity") or "").lower()
        allowed = tuple(s.lower() for s in self.settings.incident_severities)
        return severity in allowed

    def _open_from_alert(self, alert: Dict[str, Any], key: str) -> int:
        now = self._clock()
        detail = _text(alert.get("detail"))[:300]
        first_seen = float(alert.get("observed_at") or alert.get("created_at") or now)
        lag_minutes = (now - first_seen) / 60.0
        if lag_minutes >= 1.0:
            # 告警早就存在（平台停机期间积压，或熬过了维护窗口）：持续了多久如实记下，
            # 但 SLA / 升级从建单时刻起算
            detail = "{}（告警自 {} 起已持续约 {} 分钟）".format(
                detail or "关联告警",
                time.strftime("%m-%d %H:%M", time.localtime(first_seen)),
                int(lag_minutes),
            )
        incident_id = self.store.create_incident({
            "dedup_key": key,
            "title": _text(alert.get("title")) or "未命名故障",
            "severity": str(alert.get("severity") or "critical"),
            "status": "open",
            "alert_type": alert.get("alert_type"),
            "device_id": alert.get("device_id"),
            "opened_at": now,
            "clock_at": now,
            "sla_minutes": self.settings.incident_sla_minutes,
            "timeline": [{
                "at": now, "event": "opened", "operator": "system", "detail": detail,
            }],
        })
        self.created_count += 1
        self.store.add_audit("system", "incident.open", "incident:{}".format(incident_id), {
            "dedup_key": key, "severity": alert.get("severity"), "title": alert.get("title"),
        })
        logger.info("自动创建故障单 #%d：%s", incident_id, alert.get("title"))
        return incident_id

    def _auto_resolve(self, incident: Dict[str, Any], recovery: Optional[Dict[str, Any]]) -> None:
        now = self._clock()
        reason = _text((recovery or {}).get("recovery_detail") or (recovery or {}).get("clear_reason"))
        self.store.update_incident(
            incident["id"],
            status="resolved",
            resolved_at=now,
            resolution=reason or "关联告警已恢复",
            timeline=self._event(incident, "auto_resolved", "system", reason or "关联告警已恢复"),
        )
        self.auto_resolved_count += 1
        self.store.add_audit("system", "incident.resolve", "incident:{}".format(incident["id"]), {
            "automatic": True, "reason": reason or "关联告警已恢复",
        })

    # ------------------------------------------------------------------ #
    # 超时升级 / SLA
    # ------------------------------------------------------------------ #
    def check_escalations(self) -> Dict[str, int]:
        """未认领超时升级 + SLA 违约标记（每轮采集后调用；无变化时不做任何写操作）。"""
        now = self._clock()
        escalated = breached = 0
        thresholds = tuple(self.settings.escalation_minutes)
        for incident in self.store.load_incidents(status=",".join(OPEN_STATES)):
            clock_at = self._clock_at_of(incident, now)
            elapsed = (now - clock_at) / 60.0
            incident = dict(incident)
            # SLA：从建单时刻起算，超时未解决只记一次
            sla_minutes = int(incident.get("sla_minutes") or self.settings.incident_sla_minutes)
            if (
                sla_minutes > 0
                and incident.get("sla_breached_at") is None
                and now >= clock_at + sla_minutes * 60
            ):
                breach_at = clock_at + sla_minutes * 60
                incident = self.store.update_incident(
                    incident["id"],
                    sla_breached_at=breach_at,
                    timeline=self._event(
                        incident, "sla_breached", "system",
                        "超过 SLA {} 分钟仍未解决".format(sla_minutes), at=breach_at,
                    ),
                ) or incident
                self.sla_breached_count += 1
                breached += 1
                self._emit(
                    "incident_sla_breached", "danger", "故障单超过 SLA 仍未解决", incident,
                    ["已超过 {} 分钟".format(sla_minutes), "责任人：{}".format(incident.get("assignee") or "未分派")],
                )
            # 升级：只针对尚未认领的单，每到一级推一次
            if incident.get("acknowledged_at") is None and thresholds:
                level = sum(1 for minutes in thresholds if elapsed >= minutes)
                if level > int(incident.get("escalation_level") or 0):
                    incident = self.store.update_incident(
                        incident["id"],
                        escalation_level=level,
                        escalated_at=now,
                        timeline=self._event(
                            incident, "escalated", "system",
                            "已 {} 分钟无人认领（第 {} 级）".format(int(elapsed), level),
                        ),
                    ) or incident
                    self.escalated_count += 1
                    escalated += 1
                    self._emit(
                        "incident_escalated", "warning" if level == 1 else "danger",
                        "故障单超时无人认领（第 {} 级升级）".format(level), incident,
                        ["已过去 {} 分钟，尚无人认领".format(int(elapsed))],
                    )
        return {"escalated": escalated, "sla_breached": breached}

    # ------------------------------------------------------------------ #
    # 人工操作
    # ------------------------------------------------------------------ #
    def create_manual(
        self, *, title: str, severity: str = "warning", device_id: Optional[str] = None,
        detail: str = "", operator: str = "web-ui", assignee: Optional[str] = None,
    ) -> Dict[str, Any]:
        """人工建单（电话/口头报障，没有对应告警）。"""
        title = _text(title)
        if not title:
            raise IncidentError("故障标题不能为空")
        severity = _text(severity).lower() or "warning"
        if severity not in SEVERITY_LABELS:
            raise IncidentError("severity 只能是 critical / warning / info")
        now = self._clock()
        incident_id = self.store.create_incident({
            "dedup_key": None,
            "title": title[:200],
            "severity": severity,
            "status": "open",
            "alert_type": "manual",
            "device_id": _text(device_id) or None,
            "opened_at": now,
            "sla_minutes": self.settings.incident_sla_minutes,
            "timeline": [{
                "at": now, "event": "manual_open", "operator": operator, "detail": _text(detail)[:300],
            }],
        })
        if _text(assignee):
            self.store.update_incident(incident_id, assignee=_text(assignee))
        self.store.add_audit(operator, "incident.create", "incident:{}".format(incident_id), {
            "title": title, "severity": severity,
        })
        return self.get(incident_id)

    def acknowledge(
        self, incident_id: int, *, operator: str, assignee: Optional[str] = None, note: str = ""
    ) -> Dict[str, Any]:
        incident = self._get(incident_id)
        if incident.get("status") != "open":
            raise IncidentError("故障单 #{} 当前是「{}」，只有待处理的单才能认领".format(
                incident_id, STATUS_LABELS.get(incident.get("status"), incident.get("status"))))
        now = self._clock()
        timeline = self._event(incident, "acknowledged", operator, note)
        fields: Dict[str, Any] = {
            "status": "acknowledged", "acknowledged_at": now, "timeline": timeline,
        }
        owner = _text(assignee) or operator
        if owner and owner != incident.get("assignee"):
            fields["assignee"] = owner
            timeline.append({"at": now, "event": "assigned", "operator": operator, "detail": owner})
        self.store.update_incident(incident_id, **fields)
        self.store.add_audit(operator, "incident.ack", "incident:{}".format(incident_id), {
            "assignee": fields.get("assignee", incident.get("assignee")), "note": note,
        })
        return self.get(incident_id)

    def assign(self, incident_id: int, *, operator: str, assignee: str) -> Dict[str, Any]:
        incident = self._get(incident_id)
        if incident.get("status") not in OPEN_STATES:
            raise IncidentError("故障单 #{} 已解决或已关闭，不能再分派".format(incident_id))
        assignee = _text(assignee)
        if not assignee:
            raise IncidentError("责任人不能为空")
        now = self._clock()
        self.store.update_incident(
            incident_id, assignee=assignee,
            timeline=self._event(incident, "assigned", operator, assignee),
        )
        self.store.add_audit(operator, "incident.assign", "incident:{}".format(incident_id), {"assignee": assignee})
        return self.get(incident_id)

    def resolve(self, incident_id: int, *, operator: str, note: str = "") -> Dict[str, Any]:
        incident = self._get(incident_id)
        if incident.get("status") not in OPEN_STATES:
            raise IncidentError("故障单 #{} 当前是「{}」，只有待处理 / 处理中的单才能标记解决".format(
                incident_id, STATUS_LABELS.get(incident.get("status"), incident.get("status"))))
        now = self._clock()
        self.store.update_incident(
            incident_id, status="resolved", resolved_at=now,
            resolution=_text(note) or "人工标记解决",
            timeline=self._event(incident, "resolved", operator, note or "人工标记解决"),
        )
        self.store.add_audit(operator, "incident.resolve", "incident:{}".format(incident_id), {"note": note})
        return self.get(incident_id)

    def close(self, incident_id: int, *, operator: str, note: str = "") -> Dict[str, Any]:
        incident = self._get(incident_id)
        if incident.get("status") != "resolved":
            raise IncidentError("故障单 #{} 当前是「{}」，请先标记为已解决再关闭".format(
                incident_id, STATUS_LABELS.get(incident.get("status"), incident.get("status"))))
        now = self._clock()
        resolution = _text(incident.get("resolution")) or ""
        if _text(note):
            resolution = "{}；{}".format(resolution, _text(note)) if resolution else _text(note)
        self.store.update_incident(
            incident_id, status="closed", closed_at=now, resolution=resolution or None,
            timeline=self._event(incident, "closed", operator, note),
        )
        self.store.add_audit(operator, "incident.close", "incident:{}".format(incident_id), {"note": note})
        return self.get(incident_id)

    def close_resolved(self, *, operator: str) -> int:
        """批量关闭全部已解决的单；返回关闭数量。"""
        count = 0
        for incident in self.store.load_incidents(status="resolved"):
            self.close(incident["id"], operator=operator)
            count += 1
        return count

    def add_note(self, incident_id: int, *, operator: str, note: str) -> Dict[str, Any]:
        incident = self._get(incident_id)
        note = _text(note)
        if not note:
            raise IncidentError("备注内容不能为空")
        self.store.update_incident(
            incident_id, timeline=self._event(incident, "note", operator, note[:1000])
        )
        self.store.add_audit(operator, "incident.note", "incident:{}".format(incident_id), {"note": note[:200]})
        return self.get(incident_id)

    def record_event(self, incident_id: int, *, event: str, operator: str, detail: str) -> Dict[str, Any]:
        """往时间线追加一条事件（复盘保存这类"发生在故障单之外"的动作用它留痕）。"""
        incident = self._get(incident_id)
        self.store.update_incident(
            incident_id, timeline=self._event(incident, event, operator, _text(detail)[:300])
        )
        return self.get(incident_id)

    # ------------------------------------------------------------------ #
    # 查询 / 统计
    # ------------------------------------------------------------------ #
    def _get(self, incident_id: int) -> Dict[str, Any]:
        incident = self.store.get_incident(incident_id)
        if incident is None:
            raise IncidentError("故障单不存在：#{}".format(incident_id), status=404)
        return incident

    def get(self, incident_id: int) -> Dict[str, Any]:
        return self._decorate(self._get(incident_id))

    def list(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        return [self._decorate(row) for row in self.store.load_incidents(status=status, limit=limit)]

    def metrics(self, hours: float = 24.0, *, now: Optional[float] = None) -> Dict[str, Any]:
        """MTTA / MTTR / SLA 达成率等（统计窗口内建的单）。``now`` 不传取当前时间。"""
        now = self._clock() if now is None else float(now)
        since = now - max(float(hours), 0.0) * 3600.0
        rows = [
            row for row in self.store.load_incidents(status=None, limit=1000)
            if float(row.get("opened_at") or 0) >= since
        ]
        open_rows = [r for r in rows if r.get("status") == "open"]
        ack_rows = [r for r in rows if r.get("status") == "acknowledged"]
        resolved_rows = [r for r in rows if r.get("resolved_at") is not None]
        mtta = [
            (float(r["acknowledged_at"]) - float(r["opened_at"])) / 60.0
            for r in rows if r.get("acknowledged_at") is not None
        ]
        mttr = [
            (float(r["resolved_at"]) - float(r["opened_at"])) / 60.0
            for r in resolved_rows
        ]
        within = 0
        for row in resolved_rows:
            sla = int(row.get("sla_minutes") or 0)
            deadline = self._clock_at_of(row, now) + sla * 60
            if sla <= 0 or float(row["resolved_at"]) <= deadline:
                within += 1
        by_severity: Dict[str, int] = {}
        for row in rows:
            key = str(row.get("severity") or "warning")
            by_severity[key] = by_severity.get(key, 0) + 1
        return {
            "window_hours": hours,
            "total": len(rows),
            "open": len(open_rows),
            "acknowledged": len(ack_rows),
            "unresolved": len(open_rows) + len(ack_rows),
            "resolved": len(resolved_rows),
            "sla_breached": sum(1 for r in rows if r.get("sla_breached_at") is not None),
            "escalated": sum(1 for r in rows if int(r.get("escalation_level") or 0) > 0),
            "mtta_minutes": _mean(mtta),
            "mttr_minutes": _mean(mttr),
            "acknowledged_count": len(mtta),
            "resolved_count": len(mttr),
            "sla_compliance": round(within / len(resolved_rows) * 100.0, 1) if resolved_rows else None,
            "by_severity": by_severity,
        }

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    @staticmethod
    def _clock_at_of(incident: Dict[str, Any], now: float) -> float:
        """SLA / 升级的计时起点；没有该字段的历史行退回建单时刻。"""
        return float(incident.get("clock_at") or incident.get("opened_at") or now)

    def _event(
        self, incident: Dict[str, Any], event: str, operator: str, detail: str, *, at: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        timeline = [dict(item) for item in (incident.get("timeline") or []) if isinstance(item, dict)]
        timeline.append({
            "at": self._clock() if at is None else at,
            "event": event,
            "operator": operator,
            "detail": detail,
        })
        return timeline

    def _decorate(self, incident: Dict[str, Any]) -> Dict[str, Any]:
        now = self._clock()
        row = dict(incident)
        opened_at = float(row.get("opened_at") or now)
        clock_at = self._clock_at_of(row, now)
        sla_minutes = int(row.get("sla_minutes") or self.settings.incident_sla_minutes)
        deadline = clock_at + sla_minutes * 60 if sla_minutes > 0 else None
        row["status_label"] = STATUS_LABELS.get(row.get("status"), row.get("status"))
        row["severity_label"] = SEVERITY_LABELS.get(row.get("severity"), row.get("severity"))
        row["age_minutes"] = round(
            ((row.get("resolved_at") or now) - opened_at) / 60.0, 1
        ) if opened_at else None
        # 因采集中断而顺延掉的时长（分钟），0 表示没有顺延过
        row["clock_paused_minutes"] = round(max(clock_at - opened_at, 0.0) / 60.0, 1)
        row["sla_deadline"] = deadline
        if deadline is not None and row.get("status") in OPEN_STATES:
            row["sla_remaining_minutes"] = round((deadline - now) / 60.0, 1)
        row["breached"] = row.get("sla_breached_at") is not None
        if row.get("acknowledged_at") is not None:
            row["mtta_minutes"] = round((float(row["acknowledged_at"]) - opened_at) / 60.0, 1)
        if row.get("resolved_at") is not None:
            row["mttr_minutes"] = round((float(row["resolved_at"]) - opened_at) / 60.0, 1)
        row["timeline"] = [
            {**item, "label": EVENT_LABELS.get(item.get("event"), item.get("event"))}
            for item in (row.get("timeline") or []) if isinstance(item, dict)
        ]
        row["escalation_label"] = (
            "第 {} 级".format(row["escalation_level"]) if int(row.get("escalation_level") or 0) > 0 else None
        )
        return row

    def _emit(
        self, event: str, tone: str, title: str, incident: Dict[str, Any], lines: List[str]
    ) -> None:
        enqueue = getattr(self.notify, "enqueue_event", None)
        if enqueue is None:
            return
        try:
            enqueue({
                "event": event,
                "tone": tone,
                "title": title,
                "target": "故障单 #{} {}".format(incident.get("id"), incident.get("title") or ""),
                "lines": lines,
            })
        except Exception:  # noqa: BLE001 - 通知失败不能影响故障单状态
            logger.warning("故障单事件通知失败", exc_info=True)
