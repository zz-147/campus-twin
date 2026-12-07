# -*- coding: utf-8 -*-
"""运维报表（日报 / 周报 / 月报）：可用率、故障单、变更、告警、复盘、被拒请求。

纯计算，不经过大模型：``build()`` 把库里的账本和记录汇总成一份文档，页面、Markdown
导出、定时推送用的是同一份，每个数字都能在库里找到出处。

可用率的口径（重要）
====================
- 分母是**平台实际采集到数据的时间**（``observation_log``，按分钟桶记），不是日历时间。
  平台没运行、PT 关着、NC 不可达的时间既不算"观测到可用"，也不进分母；某一轮某个采集
  接口失败时，依赖它的那类对象这一轮也不记观测；
- 分子是同一口径下的不可用时间（``downtime_log``）：每轮成功采集时，仍活跃的不可用类告警
  （设备不可达 / 离线、主机离线、链路中断）对应的对象记"距上一轮的时间"；维护窗口内被
  抑制的告警不算不可用，那是计划内的事；
- 所以平台刚部署或刚升级时账本几乎是空的。报表如实写出"观测 X 小时 / 共 Y 小时"，观测
  不足 10 分钟的对象不给可用率数字，而不是给一个虚高的 100%。

统计窗口按分钟对齐（截止到最近一个整分钟），账本的分钟桶要么整个落在窗口内、要么整个在
外，边缘不会多算或少算。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .config import Settings
from .incidents import SEVERITY_LABELS, IncidentService
from .maintenance import REPEAT_PERIODS
from .nc_changes import KIND_LABELS, STATUS_LABELS
from .postmortem import POSTMORTEM_CATEGORIES, REVIEW_STATES
from .store import Store

logger = logging.getLogger(__name__)

#: (窗口键, 页面文案, 小时数)
WINDOW_CHOICES: Tuple[Tuple[str, str, float], ...] = (
    ("24h", "近 24 小时", 24.0),
    ("7d", "近 7 天", 168.0),
    ("30d", "近 30 天", 720.0),
)
DEFAULT_WINDOW = "7d"
#: 统计窗口内观测时长不足这么多秒的对象不给可用率数字（样本太少，数字没有意义）
MIN_OBSERVED_SECONDS = 600.0
#: 观测覆盖率低于这个百分数时，报表提醒"有大量时间没在采集"
LOW_COVERAGE_PERCENT = 90.0
MINUTE = 60.0
HOUR = 3600.0
# 故障单最多读最近 1000 张；变更最多读最近 500 次（store 的上限），再往前的不进统计
INCIDENT_LOAD_LIMIT = 1000
CHANGE_LOAD_LIMIT = 500
SCOPES: Tuple[str, ...] = ("device", "host", "link")
ENTITY_LABELS: Dict[str, str] = {"device": "设备", "host": "主机", "link": "链路"}
ALERT_TYPE_LABELS: Dict[str, str] = {
    "device_isolation": "设备隔离",
    "host_down": "主机离线",
    "device_unreachable": "设备不可达",
    "device_offline": "设备离线",
    "link_down": "链路中断",
    "health_issue": "健康问题",
    "security_rogue_host": "非法接入",
    "security_host_changed": "接入位置异常",
    "security_ip_conflict": "IP 冲突",
    "security_arp_spoof": "ARP 欺骗演练",
    "security_ddos": "DDoS 演练",
}
SEVERITY_ORDER = ("critical", "warning", "info")


class ReportError(Exception):
    """报表参数不合法；``status`` 是接口层应返回的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def resolve_window(window: Any) -> Tuple[str, str, float]:
    """把窗口参数归一成 ``(键, 文案, 小时数)``；不认识的值抛 :class:`ReportError`。"""
    key = str(window or DEFAULT_WINDOW).strip().lower()
    for choice in WINDOW_CHOICES:
        if choice[0] == key:
            return choice
    raise ReportError("统计窗口只支持：" + " / ".join(choice[0] for choice in WINDOW_CHOICES))


def scheduled_window(interval_hours: float) -> str:
    """定时推送用哪个窗口，按推送频率取：≥ 720 小时按月，≥ 168 小时按周，其余按日。"""
    if interval_hours >= 720.0:
        return "30d"
    if interval_hours >= 168.0:
        return "7d"
    return "24h"


def availability(down_sec: float, observed_sec: float) -> Optional[float]:
    """可用率（百分数，保留 3 位小数）；观测时长不足 ``MIN_OBSERVED_SECONDS`` 时返回 None。"""
    if observed_sec < MIN_OBSERVED_SECONDS:
        return None
    ratio = 1.0 - max(float(down_sec), 0.0) / float(observed_sec)
    return round(min(max(ratio, 0.0), 1.0) * 100.0, 3)


def window_overlap(window: Dict[str, Any], since: float, until: float) -> float:
    """维护窗口（含每天 / 每周重复）落在 ``[since, until)`` 内的秒数。"""
    start = float(window.get("starts_at") or 0.0)
    duration = float(window.get("ends_at") or 0.0) - start
    if duration <= 0 or until <= since:
        return 0.0
    period = REPEAT_PERIODS.get(str(window.get("repeat_mode") or "none"))
    if period is None:
        return max(0.0, min(start + duration, until) - max(start, since))
    # 与 maintenance.active_span 一致：重复窗口的单次时长不超过周期
    duration = min(duration, period)
    total = 0.0
    occurrence = start + int(max(since - start, 0.0) // period) * period
    while occurrence < until:
        total += max(0.0, min(occurrence + duration, until) - max(occurrence, since))
        occurrence += period
    return total


def _worst_availability(report: Dict[str, Any], scope: str) -> Optional[float]:
    values = [
        row["availability"] for row in report[scope]["worst"] if row["availability"] is not None
    ]
    return min(values) if values else None


def report_tone(report: Dict[str, Any]) -> str:
    """通知卡片用：有严重问题 danger，有小问题 warning，其余 success。

    网络设备掉 1% 的观测时间就算严重；主机不参与"严重"的判断（终端离线很常见），
    掉 0.1% 就提醒。
    """
    incidents, changes = report["incidents"], report["changes"]
    worst_device = _worst_availability(report, "devices")
    worst_host = _worst_availability(report, "hosts")
    if (
        incidents["sla_breached"]
        or incidents["unresolved_critical"]
        or changes["failed"]
        or (worst_device is not None and worst_device < 99.0)
    ):
        return "danger"
    if (
        (worst_device is not None and worst_device < 99.9)
        or (worst_host is not None and worst_host < 99.9)
        or incidents["escalated"]
        or report["access"]["denied"]
        or report["observation"]["low_coverage"]
        or (incidents["sla_compliance"] is not None and incidents["sla_compliance"] < 100.0)
    ):
        return "warning"
    return "success"


def _fmt_ts(ts: float, pattern: str = "%m-%d %H:%M") -> str:
    return time.strftime(pattern, time.localtime(ts))


def _fmt_duration(seconds: float) -> str:
    seconds = max(float(seconds), 0.0)
    if seconds < MINUTE:
        return "{:.0f} 秒".format(seconds)
    if seconds < HOUR:
        return "{:.1f} 分钟".format(seconds / MINUTE)
    return "{:.2f} 小时".format(seconds / HOUR)


def _fmt_pct(value: Optional[float]) -> str:
    return "暂无数据" if value is None else "{:.2f}%".format(value)


def _fmt_minutes(value: Optional[float]) -> str:
    return "—" if value is None else "{:.0f} 分钟".format(value)


def _day_starts(since: float, until: float) -> List[int]:
    """``[since, until)`` 覆盖的各个自然日（本地时区）的零点。"""
    starts: List[int] = []
    day = datetime.fromtimestamp(since).replace(hour=0, minute=0, second=0, microsecond=0)
    end = datetime.fromtimestamp(until)
    while day < end:
        starts.append(int(day.timestamp()))
        day += timedelta(days=1)
    return starts


def _entity_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """一类对象的汇总；``rows`` 已按不可用时长从多到少排好，所以 ``worst`` 就是前几行。"""
    measured = [row["availability"] for row in rows if row["availability"] is not None]
    with_downtime = [row for row in rows if row["downtime_minutes"] > 0]
    return {
        "total": len(rows),
        "average": round(sum(measured) / len(measured), 3) if measured else None,
        "with_downtime": len(with_downtime),
        "downtime_minutes": round(sum(row["downtime_minutes"] for row in rows), 2),
        "worst": with_downtime[:5],
    }


class OpsReportService:
    """运维报表：``build`` / ``markdown`` 是纯计算；``start`` / ``stop`` 管定时推送。"""

    name = "reports"

    def __init__(
        self,
        store: Store,
        incidents: IncidentService,
        settings: Settings,
        *,
        notify: Any = None,
        clock: Any = time.time,
    ) -> None:
        self.store = store
        self.incidents = incidents
        self.settings = settings
        self.notify = notify
        self._clock = clock
        self._task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ #
    # 生命周期（定时推送，OPS_REPORT_INTERVAL_HOURS；0 = 关闭）
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        interval = int(getattr(self.settings, "ops_report_interval_hours", 0) or 0)
        if interval <= 0:
            logger.info(
                "运维报表定时推送未启用（OPS_REPORT_INTERVAL_HOURS=0），"
                "可在「运维报表」页随时查看与导出"
            )
            return
        self._task = asyncio.create_task(
            self._loop(interval * HOUR), name="campus-twin-ops-report"
        )
        logger.info("运维报表定时推送已启动：每 %d 小时一份", interval)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    self.push()
                except Exception:  # noqa: BLE001 - 单次失败不影响下一轮
                    logger.exception("定时运维报表失败")
        except asyncio.CancelledError:
            raise

    def push(self) -> bool:
        """生成一份报表并投递通知卡片；通知未开启或投递失败返回 False。"""
        interval = int(getattr(self.settings, "ops_report_interval_hours", 0) or 0)
        report = self.build(scheduled_window(interval))
        enqueue = getattr(self.notify, "enqueue_event", None)
        if enqueue is None:
            return False
        try:
            return bool(enqueue({
                "event": "ops_report",
                "tone": report_tone(report),
                "title": "运维报表（{}）".format(report["window_label"]),
                "target": "校园网运维",
                "lines": report["summary"],
            }))
        except Exception:  # noqa: BLE001 - 通知失败不能影响报表
            logger.warning("运维报表通知失败", exc_info=True)
            return False

    # ------------------------------------------------------------------ #
    # 报表
    # ------------------------------------------------------------------ #
    def build(self, window: Any = DEFAULT_WINDOW) -> Dict[str, Any]:
        """生成一份报表（纯计算，可单测）；``window`` 是 ``24h`` / ``7d`` / ``30d``。"""
        key, label, hours = resolve_window(window)
        now = float(self._clock())
        until = int(now // MINUTE) * int(MINUTE)
        since = until - hours * HOUR
        raw_series = self._series(since, until, daily=hours > 24.0)
        observed = {scope: sum(item[scope + "_sec"] for item in raw_series) for scope in SCOPES}
        ledger = self.store.downtime_by_entity(since, until)
        down_by_scope: Dict[str, Dict[str, Dict[str, Any]]] = {scope: {} for scope in SCOPES}
        for row in ledger:
            down_by_scope[row["entity_type"]][row["entity_id"]] = row

        devices = self._entities("device", self._device_names(), down_by_scope["device"], observed["device"])
        hosts = self._entities("host", self._host_names(), down_by_scope["host"], observed["host"])
        links = self._entities("link", {}, down_by_scope["link"], observed["link"])
        report: Dict[str, Any] = {
            "window": key,
            "window_label": label,
            "window_hours": hours,
            "generated_at": now,
            "generated_at_iso": _fmt_ts(now, "%Y-%m-%d %H:%M:%S"),
            "period": {
                "since": since,
                "until": until,
                "since_iso": _fmt_ts(since, "%Y-%m-%d %H:%M"),
                "until_iso": _fmt_ts(until, "%Y-%m-%d %H:%M"),
            },
            "observation": {
                "observed_hours": {scope: round(observed[scope] / HOUR, 3) for scope in SCOPES},
                "calendar_hours": hours,
                "coverage": {
                    scope: round(min(observed[scope] / (hours * HOUR), 1.0) * 100.0, 1)
                    for scope in SCOPES
                },
                "sufficient": {scope: observed[scope] >= MIN_OBSERVED_SECONDS for scope in SCOPES},
                "min_observed_minutes": MIN_OBSERVED_SECONDS / MINUTE,
                "low_coverage": observed["device"] < (hours * HOUR) * LOW_COVERAGE_PERCENT / 100.0,
                "started_at": None,
                "series": [
                    {
                        "bucket_start": item["bucket_start"],
                        "label": item["label"],
                        "observed_minutes": {
                            scope: round(item[scope + "_sec"] / MINUTE, 1) for scope in SCOPES
                        },
                        "downtime_minutes": round(item["down_sec"] / MINUTE, 1),
                    }
                    for item in raw_series
                ],
            },
            "devices": devices,
            "hosts": hosts,
            "links": links,
            "incidents": {**self.incidents.metrics(hours=hours, now=until), **self._incident_extras(since)},
            "changes": self._changes(since),
            "alerts": self._alerts(hours, until),
            "maintenance": self._maintenance(since, until),
            "access": self._access(since, until),
        }
        # 账本起点晚于窗口起点：窗口前段没有数据（刚升级 / 刚部署），要说明而不是算成"没在采集"
        started_at = self.store.availability_started_at()
        if started_at is not None and since < started_at < until:
            report["observation"]["started_at"] = started_at
            report["observation"]["started_at_iso"] = _fmt_ts(started_at, "%Y-%m-%d %H:%M")
        report["notes"] = self._notes(report)
        report["summary"] = self._summary(report)
        report["tone"] = report_tone(report)
        return report

    def markdown(self, window: Any = DEFAULT_WINDOW) -> str:
        return report_markdown(self.build(window))

    # ------------------------------------------------------------------ #
    # 各部分
    # ------------------------------------------------------------------ #
    def _series(self, since: float, until: float, *, daily: bool) -> List[Dict[str, Any]]:
        """观测 / 不可用按时间桶排开，没有数据的桶补 0（图上能看出平台哪段没在采）。

        近 24 小时按小时（从窗口起点起算，窗口不一定整点开始），更长的窗口按自然日（本地时区）。
        """
        buckets: Dict[Any, Dict[str, Any]] = {}
        starts = _day_starts(since, until) if daily else list(range(int(since), int(until), int(HOUR)))
        for start in starts:
            buckets[self._bucket_key(start, daily=daily)] = {
                "bucket_start": start,
                "label": time.strftime("%m-%d" if daily else "%H:%M", time.localtime(start)),
                "device_sec": 0.0, "host_sec": 0.0, "link_sec": 0.0, "down_sec": 0.0,
            }
        origin = 0 if daily else int(since)
        for row in self.store.observation_series(since, until, step=int(HOUR), origin=origin):
            item = buckets[self._bucket_key(row["bucket_start"], daily=daily)]
            for scope in SCOPES:
                item[scope + "_sec"] += float(row[scope + "_sec"] or 0)
        for row in self.store.downtime_series(since, until, step=int(HOUR), origin=origin):
            item = buckets[self._bucket_key(row["bucket_start"], daily=daily)]
            item["down_sec"] += float(row["down_sec"] or 0)
        return list(buckets.values())

    @staticmethod
    def _bucket_key(bucket_start: int, *, daily: bool) -> Any:
        return time.strftime("%Y-%m-%d", time.localtime(bucket_start)) if daily else bucket_start

    def _device_names(self) -> Dict[str, str]:
        names: Dict[str, str] = {}
        for device in self.store.load_latest_devices():
            entity_id = str(device.get("id") or "")
            if entity_id:
                names[entity_id] = str(device.get("hostname") or entity_id)
        return names

    def _host_names(self) -> Dict[str, str]:
        names: Dict[str, str] = {}
        for host in self.store.load_latest_hosts():
            entity_id = str(host.get("id") or "")
            if entity_id:
                names[entity_id] = str(host.get("hostname") or host.get("ip") or entity_id)
        return names

    @staticmethod
    def _entities(
        scope: str,
        current: Dict[str, str],
        down: Dict[str, Dict[str, Any]],
        observed_sec: float,
    ) -> Dict[str, Any]:
        """一类对象的可用率明细：清单里的对象全列，账本里出现过但已不在清单的也列（``present=False``）。"""
        names = dict(current)
        for entity_id, row in down.items():
            names.setdefault(entity_id, str(row.get("entity_name") or ""))
        rows: List[Dict[str, Any]] = []
        for entity_id, name in names.items():
            row = down.get(entity_id)
            down_sec = float(row["down_sec"]) if row else 0.0
            rows.append({
                "id": entity_id,
                "name": name or entity_id,
                "present": entity_id in current if current else None,
                "downtime_minutes": round(down_sec / MINUTE, 2),
                "availability": availability(down_sec, observed_sec),
            })
        rows.sort(key=lambda row: (-row["downtime_minutes"], row["name"]))
        summary = _entity_summary(rows)
        # 链路没有"当前清单"可比，只列出现过中断的：这种情况下"平均可用率"没有意义
        summary["inventory"] = bool(current)
        if not current:
            summary["average"] = None
        summary["label"] = ENTITY_LABELS[scope]
        summary["rows"] = rows
        return summary

    def _incident_extras(self, since: float) -> Dict[str, Any]:
        """metrics 之外报表还要的：复盘类别分布、改进项完成情况、未结的严重故障单。"""
        rows = [
            row for row in self.store.load_incidents(status=None, limit=INCIDENT_LOAD_LIMIT)
            if float(row.get("opened_at") or 0) >= since
        ]
        by_category: Dict[str, int] = {}
        saved = unreviewed = items_open = items_done = unresolved_critical = 0
        for row in rows:
            if row.get("status") in ("open", "acknowledged") and row.get("severity") == "critical":
                unresolved_critical += 1
            review = row.get("postmortem")
            if not isinstance(review, dict):
                unreviewed += 1 if row.get("status") in REVIEW_STATES else 0
                continue
            saved += 1
            category = str(review.get("category") or "unknown")
            by_category[category] = by_category.get(category, 0) + 1
            for item in review.get("action_items") or []:
                if isinstance(item, dict) and item.get("done"):
                    items_done += 1
                else:
                    items_open += 1
        return {
            "by_category": by_category,
            "category_labels": POSTMORTEM_CATEGORIES,
            "severity_labels": SEVERITY_LABELS,
            "unresolved_critical": unresolved_critical,
            "postmortems_saved": saved,
            "unreviewed": unreviewed,
            "action_items_total": items_open + items_done,
            "action_items_open": items_open,
        }

    def _changes(self, since: float) -> Dict[str, Any]:
        rows = [
            row for row in self.store.load_changes(limit=CHANGE_LOAD_LIMIT)
            if float(row.get("created_at") or 0) >= since
        ]
        by_status: Dict[str, int] = {}
        by_kind: Dict[str, int] = {}
        for row in rows:
            status = str(row.get("status") or "")
            by_status[status] = by_status.get(status, 0) + 1
            kind = str(row.get("kind") or "")
            by_kind[kind] = by_kind.get(kind, 0) + 1
        return {
            "total": len(rows),
            "by_status": by_status,
            "status_labels": STATUS_LABELS,
            "by_kind": by_kind,
            "kind_labels": KIND_LABELS,
            "verified": by_status.get("verified", 0),
            "failed": by_status.get("failed", 0),
            "rollback_failed": by_status.get("rollback_failed", 0),
            "rolled_back": by_status.get("rolled_back", 0),
        }

    def _alerts(self, hours: float, until: float) -> Dict[str, Any]:
        by_type = self.store.alert_counts(hours, include_info=False, now=until)
        by_severity = self.store.alert_severity_counts(hours, now=until)
        retention_days = float(getattr(self.settings, "alert_retention_days", 0.0) or 0.0)
        return {
            "total": sum(by_type.values()),
            "by_type": by_type,
            "type_labels": ALERT_TYPE_LABELS,
            "by_severity": {key: int(by_severity[key]) for key in SEVERITY_ORDER if key in by_severity},
            "severity_labels": SEVERITY_LABELS,
            # 只出现过一次的不是"抖动"；一条都没有就返回空，页面和摘要都不出这一节
            "top_flaps": [
                item for item in self.store.alert_flaps(hours, top=5, now=until, include_info=False)
                if int(item["count"]) >= 2
            ],
            "active_now": len(self.store.load_active_alerts()),
            "retention_days": retention_days,
            # 统计窗口比告警保留期长时，只能统计到保留期内的那部分
            "complete": not retention_days or hours <= retention_days * 24.0,
        }

    def _maintenance(self, since: float, until: float) -> Dict[str, Any]:
        total = 0.0
        count = 0
        for window in self.store.load_windows():
            if not window.get("enabled", True):
                continue
            overlap = window_overlap(window, since, until)
            if overlap > 0:
                count += 1
                total += overlap
        return {"windows": count, "hours": round(total / HOUR, 2)}

    def _access(self, since: float, until: float) -> Dict[str, int]:
        """被拒绝的写请求：``rejected`` 是全部（含策略 / 校验拒绝），``denied`` 是没过门禁的那些。"""
        return {
            "rejected": self.store.query_audit(since=since, until=until, result="rejected", limit=1)["total"],
            "denied": self.store.query_audit(
                since=since, until=until, prefixes=("access",), limit=1
            )["total"],
        }

    # ------------------------------------------------------------------ #
    # 文字
    # ------------------------------------------------------------------ #
    def _notes(self, report: Dict[str, Any]) -> List[Dict[str, str]]:
        """口径说明与数据提醒：``level`` 是 info（固定口径）或 warning（这份报表的数字有局限）。"""
        obs, period = report["observation"], report["period"]
        notes: List[Dict[str, str]] = [
            {"level": "info", "text": (
                "可用率 = 1 − 不可用时长 ÷ 观测时长。观测时长只算平台实际采到数据的时间，"
                "平台停机、PT 关闭、NC 不可达的时间不计入分母。"
            )},
            {"level": "info", "text": "统计窗口 {} ~ {}（按分钟对齐）。".format(
                period["since_iso"], period["until_iso"]
            )},
        ]
        if obs.get("started_at_iso"):
            notes.append({"level": "warning", "text": (
                "可用率账本从 {} 起开始记录，之前的时间没有数据。".format(obs["started_at_iso"])
            )})
        scopes = ("device", "host")
        insufficient = [scope for scope in scopes if not obs["sufficient"][scope]]
        if insufficient:
            notes.append({"level": "warning", "text": "{}的观测时长不足 {} 分钟，暂不给出可用率数字。".format(
                "、".join(ENTITY_LABELS[scope] for scope in insufficient), int(obs["min_observed_minutes"])
            )})
        missing = [
            "{} {}%（{}没采到数据）".format(
                ENTITY_LABELS[scope], obs["coverage"][scope],
                _fmt_duration(report["window_hours"] * HOUR - obs["observed_hours"][scope] * HOUR),
            )
            for scope in scopes
            if obs["sufficient"][scope] and obs["coverage"][scope] < LOW_COVERAGE_PERCENT
        ]
        if missing:
            notes.append({"level": "warning", "text": "观测覆盖率偏低——{}；没采到数据的那段时间可用情况未知，也不在分母里。".format(
                "、".join(missing)
            )})
        if report["maintenance"]["windows"]:
            notes.append({"level": "info", "text": "维护窗口内被抑制的告警不计入不可用（计划内维护）。"})
        if not report["alerts"]["complete"]:
            days = report["alerts"]["retention_days"]
            notes.append({"level": "warning", "text": (
                "告警明细只保留 {:g} 天，比统计窗口短：本窗口的告警统计只覆盖最近 {:g} 天。".format(days, days)
            )})
        return notes

    def _summary(self, report: Dict[str, Any]) -> List[str]:
        period, obs = report["period"], report["observation"]
        incidents, changes, alerts = report["incidents"], report["changes"], report["alerts"]
        lines = [
            "统计窗口 {}（{} ~ {}）".format(
                report["window_label"], period["since_iso"], period["until_iso"]
            )
        ]
        for scope in ("device", "host"):
            block = report[scope + "s"]
            unit = "台"
            if block["average"] is None:
                lines.append("{}：观测 {}，不足 {} 分钟，暂不给可用率".format(
                    ENTITY_LABELS[scope], _fmt_duration(obs["observed_hours"][scope] * HOUR),
                    int(obs["min_observed_minutes"]),
                ))
            else:
                lines.append("{}：平均可用率 {}，共 {} {}，{} {} 出现过不可用（累计 {}）".format(
                    ENTITY_LABELS[scope], _fmt_pct(block["average"]), block["total"], unit,
                    block["with_downtime"], unit, _fmt_duration(block["downtime_minutes"] * MINUTE),
                ))
        links = report["links"]
        if links["with_downtime"]:
            lines.append("链路：{} 条出现过中断，累计 {}".format(
                links["with_downtime"], _fmt_duration(links["downtime_minutes"] * MINUTE)
            ))
        else:
            lines.append("链路：没有中断记录")
        lines.append("平台观测 {} / 共 {:.0f} 小时（设备覆盖率 {}%，主机 {}%）".format(
            _fmt_duration(obs["observed_hours"]["device"] * HOUR), obs["calendar_hours"],
            obs["coverage"]["device"], obs["coverage"]["host"],
        ))
        lines.append(
            "故障单：新建 {} 张，已解决 {}，未结 {}（其中严重 {}）；SLA 达成率 {}，MTTA {}，MTTR {}；"
            "超时升级 {} 张，SLA 违约 {} 张".format(
                incidents["total"], incidents["resolved"], incidents["unresolved"],
                incidents["unresolved_critical"], _fmt_pct(incidents["sla_compliance"]),
                _fmt_minutes(incidents["mtta_minutes"]), _fmt_minutes(incidents["mttr_minutes"]),
                incidents["escalated"], incidents["sla_breached"],
            )
        )
        review = "复盘：已保存 {} 份".format(incidents["postmortems_saved"])
        review += "，{} 张已解决的单待复盘".format(incidents["unreviewed"]) if incidents["unreviewed"] else ""
        if incidents["action_items_total"]:
            review += "；改进项 {} 条，未完成 {} 条".format(
                incidents["action_items_total"], incidents["action_items_open"]
            )
        lines.append(review)
        lines.append("变更：共 {} 次（已验证 {}，失败 {}，已回滚 {}，回滚失败 {}）".format(
            changes["total"], changes["verified"], changes["failed"], changes["rolled_back"],
            changes["rollback_failed"],
        ))
        severity = alerts["by_severity"]
        line = "告警：共 {} 条（严重 {}，警告 {}），当前仍活跃 {} 条".format(
            alerts["total"], severity.get("critical", 0), severity.get("warning", 0), alerts["active_now"],
        )
        if alerts["top_flaps"]:
            top = alerts["top_flaps"][0]
            line += "；抖动最多：{}（{} 次）".format(top["title"], top["count"])
        lines.append(line)
        maintenance = report["maintenance"]
        if maintenance["windows"]:
            lines.append("维护窗口：{} 个，合计 {:.1f} 小时（窗口内不计不可用）".format(
                maintenance["windows"], maintenance["hours"]
            ))
        else:
            lines.append("维护窗口：本窗口内没有维护")
        access = report["access"]
        lines.append("被拒绝的操作 {} 次（其中没过门禁 {} 次）".format(access["rejected"], access["denied"]))
        return lines


def report_markdown(report: Dict[str, Any]) -> str:
    """报表导出为 Markdown（与页面同一份数据）。"""
    obs, incidents, changes, alerts = (
        report["observation"], report["incidents"], report["changes"], report["alerts"]
    )
    period = report["period"]
    lines: List[str] = []
    lines.append("# 运维报表（{}）".format(report["window_label"]))
    lines.append("")
    lines.append("- 统计窗口：{} ~ {}".format(period["since_iso"], period["until_iso"]))
    lines.append("- 生成时间：{}".format(report["generated_at_iso"]))
    lines.append("")
    lines.append("## 摘要")
    lines.append("")
    lines.extend("- {}".format(line) for line in report["summary"])
    lines.append("")
    lines.append("## 观测覆盖")
    lines.append("")
    lines.append("| 类别 | 观测时长 | 共计 | 覆盖率 |")
    lines.append("|---|---|---|---|")
    for scope in SCOPES:
        lines.append("| {} | {} | {:.0f} 小时 | {}% |".format(
            ENTITY_LABELS[scope], _fmt_duration(obs["observed_hours"][scope] * HOUR),
            obs["calendar_hours"], obs["coverage"][scope],
        ))
    lines.append("")
    for scope in ("devices", "hosts", "links"):
        block = report[scope]
        lines.append("## {}可用率".format(block["label"]) if block["inventory"] else "## 链路中断记录")
        lines.append("")
        if block["inventory"]:
            lines.append("- 平均可用率：{}".format(_fmt_pct(block["average"])))
            lines.append("- 对象数：{}".format(block["total"]))
        lines.append("- 出现过不可用的：{}".format(block["with_downtime"]))
        lines.append("- 累计不可用：{}".format(_fmt_duration(block["downtime_minutes"] * MINUTE)))
        if block["rows"]:
            lines.append("")
            lines.append("| 对象 | 可用率 | 不可用（分钟） | 现状 |")
            lines.append("|---|---|---|---|")
            for row in block["rows"]:
                lines.append("| {} | {} | {:.1f} | {} |".format(
                    row["name"], _fmt_pct(row["availability"]), row["downtime_minutes"],
                    {True: "在清单中", False: "已不在清单"}.get(row["present"], "—"),
                ))
        lines.append("")
    lines.append("## 故障单")
    lines.append("")
    lines.append("- 新建 / 已解决 / 未结：{} / {} / {}".format(
        incidents["total"], incidents["resolved"], incidents["unresolved"]
    ))
    lines.append("- MTTA / MTTR：{} / {}".format(
        _fmt_minutes(incidents["mtta_minutes"]), _fmt_minutes(incidents["mttr_minutes"])
    ))
    lines.append("- SLA 达成率：{}（违约 {} 张，超时升级 {} 张）".format(
        _fmt_pct(incidents["sla_compliance"]), incidents["sla_breached"], incidents["escalated"]
    ))
    if incidents["by_category"]:
        labels = incidents["category_labels"]
        lines.append("- 复盘类别分布：{}".format("、".join(
            "{} {} 张".format(labels.get(key, key), count)
            for key, count in sorted(incidents["by_category"].items(), key=lambda pair: -pair[1])
        )))
    lines.append("- 复盘：已保存 {} 份，{} 张已解决的单待复盘；改进项 {} 条，未完成 {} 条".format(
        incidents["postmortems_saved"], incidents["unreviewed"],
        incidents["action_items_total"], incidents["action_items_open"],
    ))
    lines.append("")
    lines.append("## 变更")
    lines.append("")
    lines.append("- 共 {} 次：{}".format(changes["total"], "、".join(
        "{} {}".format(changes["status_labels"].get(key, key), count)
        for key, count in changes["by_status"].items()
    ) or "无"))
    lines.append("")
    lines.append("## 告警")
    lines.append("")
    severity = alerts["by_severity"]
    lines.append("- 共 {} 条：{}；当前仍活跃 {} 条".format(
        alerts["total"],
        "、".join("{} {}".format(alerts["severity_labels"][key], severity[key]) for key in severity) or "无",
        alerts["active_now"],
    ))
    if alerts["by_type"]:
        lines.append("- 按类型：{}".format("、".join(
            "{} {}".format(alerts["type_labels"].get(key, key), count)
            for key, count in alerts["by_type"].items()
        )))
    if alerts["top_flaps"]:
        lines.append("- 抖动最多：{}".format("、".join(
            "{}（{} 次）".format(item["title"], item["count"]) for item in alerts["top_flaps"]
        )))
    lines.append("")
    maintenance = report["maintenance"]
    lines.append("## 维护窗口")
    lines.append("")
    lines.append("- 窗口内生效的维护窗口：{} 个，合计 {:.1f} 小时".format(
        maintenance["windows"], maintenance["hours"]
    ))
    lines.append("")
    lines.append("## 访问控制")
    lines.append("")
    lines.append("- 被拒绝的操作 {} 次（其中没过门禁 {} 次）".format(
        report["access"]["rejected"], report["access"]["denied"]
    ))
    lines.append("")
    lines.append("## 口径说明")
    lines.append("")
    lines.extend("- {}".format(note["text"]) for note in report["notes"])
    lines.append("")
    return "\n".join(lines)
