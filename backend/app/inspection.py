# -*- coding: utf-8 -*-
"""智能巡检报告：聚合当前快照、告警统计与采集状态，定时/手动生成并推送。

- 定时：``INSPECTION_INTERVAL_SECONDS``（默认 3600，0 = 关闭定时，仍可
  ``POST /api/inspection/run`` 手动触发）；
- 产物：最新一份报告缓存在内存并落到 ``data/inspection_latest.json``；
- 推送：通知开启时按 webhook 类型发巡检卡片（飞书 / 钉钉 / 企微 / generic）；
- AI 解读：``INSPECTION_AI_SUMMARY``（默认开）且传入了摘要客户端时，向 Agent 取
  “结论 + 风险 + 建议”写进报告的 ``ai_summary``，随报告落盘并显示在卡片和巡检页上；
  拿不到就不带这个字段。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

from app.ai_summary import SummaryClient

logger = logging.getLogger("campus_twin.inspection")

# 巡检检查项的权重（满分 100）：pass 得全分，warn 得半分，fail 不得分
CHECK_WEIGHTS = {
    "device_reachability": 25,
    "host_reachability": 15,
    "link_status": 10,
    "active_alerts": 20,
    "collection": 10,
    "nc_issues": 5,
    "pending_devices": 0,
    "open_incidents": 10,
    "change_failures": 5,
    "maintenance_windows": 0,
}
GRADE_LABELS = ((90, "优"), (75, "良"), (60, "中"), (0, "差"))
CHECK_STATUS_LABELS = {"pass": "通过", "warn": "注意", "fail": "异常"}


def _check(
    checks: List[Dict[str, Any]], cid: str, title: str, category: str,
    status: str, detail: str,
) -> None:
    checks.append({
        "id": cid, "title": title, "category": category, "status": status,
        "detail": detail, "weight": CHECK_WEIGHTS.get(cid, 0),
        "status_label": CHECK_STATUS_LABELS[status],
    })


def build_checks(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把一份巡检数据逐项判定为 pass / warn / fail（纯函数，可单测）。

    ``data`` 的键见 :meth:`InspectionService.build_report`。没有数据（尚未采集）的项
    记为 warn 而不是 fail：巡检对象还不存在，不等于异常。
    """
    checks: List[Dict[str, Any]] = []
    total = int(data.get("devices_total") or 0)
    reachable = int(data.get("devices_reachable") or 0)
    down = max(total - reachable, 0)
    names = "、".join(data.get("unreachable_names") or [])
    if total == 0:
        _check(checks, "device_reachability", "设备可达性", "网络", "warn", "尚未采集到设备")
    elif down == 0:
        _check(checks, "device_reachability", "设备可达性", "网络", "pass", "{} 台设备全部可达".format(total))
    elif down / total <= 0.2:
        _check(checks, "device_reachability", "设备可达性", "网络", "warn", "{} 台不可达：{}".format(down, names))
    else:
        _check(checks, "device_reachability", "设备可达性", "网络", "fail", "{} 台不可达（过半范围）：{}".format(down, names))

    hosts_total = int(data.get("hosts_total") or 0)
    hosts_failed = int(data.get("hosts_failed") or 0)
    if hosts_total == 0:
        _check(checks, "host_reachability", "主机可达性", "网络", "pass", "拓扑中没有主机，跳过")
    elif hosts_failed == 0:
        _check(checks, "host_reachability", "主机可达性", "网络", "pass", "{} 台主机全部可达".format(hosts_total))
    elif hosts_failed / hosts_total <= 0.5:
        _check(checks, "host_reachability", "主机可达性", "网络", "warn", "{} 台主机失联".format(hosts_failed))
    else:
        _check(checks, "host_reachability", "主机可达性", "网络", "fail", "{}/{} 台主机失联".format(hosts_failed, hosts_total))

    links_total = int(data.get("links_total") or 0)
    links_down = int(data.get("links_down") or 0)
    if links_down == 0:
        _check(checks, "link_status", "链路状态", "网络", "pass", "{} 条链路全部 up".format(links_total))
    else:
        _check(checks, "link_status", "链路状态", "网络", "fail" if links_down >= 3 else "warn",
               "{} 条链路 down".format(links_down))

    active = int(data.get("active_alerts") or 0)
    active_critical = int(data.get("active_critical") or 0)
    if active == 0:
        _check(checks, "active_alerts", "活跃告警", "告警", "pass", "当前没有活跃告警")
    elif active_critical == 0:
        _check(checks, "active_alerts", "活跃告警", "告警", "warn", "活跃告警 {} 条（无严重级）".format(active))
    else:
        _check(checks, "active_alerts", "活跃告警", "告警", "fail", "活跃告警 {} 条，其中严重级 {} 条".format(active, active_critical))

    if data.get("stale"):
        _check(checks, "collection", "采集链路", "采集", "fail", "采集异常，展示的是上次快照（连续失败 {} 轮）".format(data.get("consecutive_failures")))
    else:
        polls = int(data.get("polls") or 0)
        errors = int(data.get("collect_errors") or 0)
        if polls and errors / polls > 0.1:
            _check(checks, "collection", "采集链路", "采集", "warn", "累计 {} 轮，失败 {} 次".format(polls, errors))
        else:
            _check(checks, "collection", "采集链路", "采集", "pass", "采集正常（累计 {} 轮）".format(polls))

    issues_total = int(data.get("issues_total") or 0)
    stale_issues = int(data.get("stale_issues") or 0)
    if issues_total == 0:
        _check(checks, "nc_issues", "NC 健康问题", "采集", "pass", "NC 没有记录健康问题")
    else:
        _check(checks, "nc_issues", "NC 健康问题", "采集", "warn",
               "NC 健康问题 {} 条（其中 {} 条 NC 记录滞后）".format(issues_total, stale_issues))

    pending = int(data.get("pending_count") or 0)
    _check(checks, "pending_devices", "设备归属", "配置", "warn" if pending else "pass",
           "{} 台新设备待确认归属" .format(pending) if pending else "所有设备都已归属到楼栋")

    metrics = data.get("incident_metrics")
    if not metrics:
        _check(checks, "open_incidents", "故障单", "运维", "pass", "没有未处理的故障单")
    else:
        unresolved = int(metrics.get("unresolved") or 0)
        breached = int(metrics.get("sla_breached") or 0)
        if breached:
            _check(checks, "open_incidents", "故障单", "运维", "fail",
                   "未处理 {} 单，{} 单已超过 SLA".format(unresolved, breached))
        elif unresolved:
            _check(checks, "open_incidents", "故障单", "运维", "warn", "未处理故障单 {} 张".format(unresolved))
        else:
            _check(checks, "open_incidents", "故障单", "运维", "pass", "24 小时内 {} 张故障单均已解决".format(metrics.get("resolved") or 0))

    failed = int(data.get("failed_changes") or 0)
    rollback_failed = int(data.get("rollback_failed_changes") or 0)
    if rollback_failed:
        _check(checks, "change_failures", "变更执行", "运维", "fail", "{} 次变更回滚失败，需要人工处理".format(rollback_failed))
    elif failed:
        _check(checks, "change_failures", "变更执行", "运维", "warn", "24 小时内 {} 次变更未成功".format(failed))
    else:
        _check(checks, "change_failures", "变更执行", "运维", "pass", "24 小时内没有失败的变更")

    active_windows = data.get("active_windows") or []
    if active_windows:
        _check(checks, "maintenance_windows", "维护窗口", "运维", "warn", "维护进行中：{}".format("、".join(active_windows)))
    else:
        _check(checks, "maintenance_windows", "维护窗口", "运维", "pass", "当前没有维护窗口")
    return checks


def score_checks(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按权重把检查结果折算成 0~100 的健康得分。"""
    weight = sum(int(item.get("weight") or 0) for item in checks)
    gained = sum(
        int(item.get("weight") or 0) * (1.0 if item["status"] == "pass" else 0.5 if item["status"] == "warn" else 0.0)
        for item in checks
    )
    score = round(gained / weight * 100) if weight else 100
    grade = next(label for threshold, label in GRADE_LABELS if score >= threshold)
    return {
        "score": score,
        "grade": grade,
        "passed": sum(1 for item in checks if item["status"] == "pass"),
        "warned": sum(1 for item in checks if item["status"] == "warn"),
        "failed": sum(1 for item in checks if item["status"] == "fail"),
    }


class InspectionService:
    """巡检报告服务：build_report 是纯计算，run_once 负责落盘与推送。"""

    name = "inspection"

    def __init__(
        self,
        store,
        settings,
        notify,
        pipeline,
        summary_client: Optional[SummaryClient] = None,
        incidents: Any = None,
        changes: Any = None,
        maintenance: Any = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.notify = notify
        self.pipeline = pipeline
        # 真实运维三项（故障单 / 变更 / 维护窗口）纳入检查表；不传则按"无数据"处理
        self.incidents = incidents
        self.changes = changes
        self.maintenance = maintenance
        self.latest: Optional[Dict[str, Any]] = None
        self.history: List[Dict[str, Any]] = []
        self.run_count: int = 0
        self.last_error: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._path = Path(settings.db_path).parent / "inspection_latest.json"
        self._history_path = Path(settings.db_path).parent / "inspection_history.json"
        # AI 解读：生成报告时向 Agent 取“结论 + 风险 + 建议”，拿不到就不带 ai_summary 字段。
        # 客户端由启动入口显式传入（main.py 用 SummaryClient.from_settings）；不传就不联网，
        # 所以单测和离线脚本天然不会碰到本机运行中的 Agent。
        self.ai_summary_enabled = bool(getattr(settings, "inspection_ai_summary", True))
        self._summary_client = summary_client

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        interval = int(getattr(self.settings, "inspection_interval_seconds", 0) or 0)
        self._load_latest()
        self._load_history()
        if interval <= 0:
            logger.info(
                "定时巡检未启用（INSPECTION_INTERVAL_SECONDS=0），"
                "可 POST /api/inspection/run 手动触发"
            )
            return
        self._task = asyncio.create_task(
            self._loop(max(interval, 60)), name="campus-twin-inspection"
        )
        logger.info("定时巡检已启动：每 %d 秒生成一份巡检报告", interval)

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
                    await self.run_once(trigger="schedule")
                except Exception:  # noqa: BLE001 - 单次巡检失败不影响下一轮
                    logger.exception("定时巡检失败")
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------------ #
    # 报告
    # ------------------------------------------------------------------ #
    def build_report(self, trigger: str) -> Dict[str, Any]:
        """聚合当前快照 + 告警统计 + 采集状态，生成巡检报告（纯计算，可单测）。"""
        status = self.pipeline.status() if self.pipeline is not None else {}
        counts = status.get("counts") or {}
        detection = status.get("detection") or {}
        driver = status.get("driver_status") or {}
        state = self.pipeline.state if self.pipeline is not None else None

        reachable = unhealthy = 0
        devices = list(state.devices.values()) if state is not None else []
        for device in devices:
            if (device.reachability or "").lower() == "reachable":
                reachable += 1
            else:
                unhealthy += 1
        hosts = list(state.hosts.values()) if state is not None else []
        hosts_ok = sum(1 for host in hosts if (host.ping_status or "").upper() == "SUCCESS")
        issues = list(state.issues.values()) if state is not None else []
        stale_issues = sum(1 for issue in issues if issue.stale_source)

        trend = self.store.alert_trend(hours=24.0, points=24)
        stats = detection.get("alert_states") or {}

        summary = []
        total = counts.get("devices") or 0
        if total:
            summary.append(
                "设备 {} 台全部在线".format(total)
                if unhealthy == 0
                else "设备 {}/{} 台在线，{} 台不可达".format(reachable, total, unhealthy)
            )
        hosts_total = counts.get("hosts") or 0
        if hosts_total:
            summary.append(
                "主机全部可达（{}/{}）".format(hosts_ok, hosts_total)
                if hosts_ok == hosts_total
                else "主机 {}/{} 台可达，{} 台失联".format(hosts_ok, hosts_total, hosts_total - hosts_ok)
            )
        summary.append(
            "24 小时告警 {} 条，当前活跃 {} 条".format(trend.get("total", 0), stats.get("active", 0))
        )
        # “抖动”指同一条告警 24 小时内反复出现（≥2 次）；只出现过一次的算普通告警，不列进来
        flapping = [
            item for item in self.store.alert_flaps(hours=24.0, top=3)
            if int(item.get("count") or 0) >= 2
        ]
        if flapping:
            summary.append(
                "抖动最多：{}".format(
                    "、".join(
                        "{}×{}".format(item.get("title") or item["dedup_key"], item["count"])
                        for item in flapping
                    )
                )
            )
        stale = status.get("stale")
        summary.append(
            "采集异常（保留上次快照，连续失败 {} 轮）".format(status.get("consecutive_failures"))
            if stale
            else "采集正常（累计 {} 轮，失败 {} 次）".format(
                status.get("polls"), status.get("collect_errors")
            )
        )
        issues_total = counts.get("issues") or 0
        if issues_total:
            summary.append(
                "NC 健康问题 {} 条（其中 {} 条 NC 记录滞后）".format(issues_total, stale_issues)
            )

        # 逐项检查表 + 健康得分：同一份数据按固定口径逐项判定，不靠大模型下结论
        links = list(state.topology.links) if getattr(state, "topology", None) is not None else []
        check_data: Dict[str, Any] = {
            "devices_total": total,
            "devices_reachable": reachable,
            "unreachable_names": [
                (device.hostname or device.management_ip or device.id)
                for device in devices
                if (device.reachability or "").lower() != "reachable"
            ][:5],
            "hosts_total": hosts_total,
            "hosts_failed": max(hosts_total - hosts_ok, 0),
            "links_total": len(links),
            "links_down": sum(1 for link in links if str(link.link_status or "").lower() == "down"),
            "active_alerts": stats.get("active", 0),
            "active_critical": sum(
                1 for row in self.store.load_alerts(limit=500, state="active")
                if str(row.get("severity") or "").lower() == "critical"
            ),
            "stale": stale,
            "consecutive_failures": status.get("consecutive_failures"),
            "polls": status.get("polls"),
            "collect_errors": status.get("collect_errors"),
            "issues_total": issues_total,
            "stale_issues": stale_issues,
            "pending_count": self._pending_count(),
            **self._ops_context(),
        }
        checks = build_checks(check_data)
        scoring = score_checks(checks)
        summary.insert(0, "健康得分 {} 分（{}）：{} 项通过，{} 项注意，{} 项异常".format(
            scoring["score"], scoring["grade"], scoring["passed"], scoring["warned"], scoring["failed"]
        ))

        return {
            "generated_at": time.time(),
            "trigger": trigger,
            "score": scoring["score"],
            "grade": scoring["grade"],
            "checks": checks,
            "incidents": check_data.get("incident_metrics"),
            "changes": {
                "failed_24h": check_data.get("failed_changes") or 0,
                "rollback_failed": check_data.get("rollback_failed_changes") or 0,
            },
            "maintenance": {
                "active": check_data.get("active_windows") or [],
            },
            "devices": {
                "total": total,
                "reachable": reachable,
                "unreachable": unhealthy,
                "links": counts.get("links") or 0,
            },
            "hosts": {
                "total": hosts_total,
                "ok": hosts_ok,
                "failed": max(hosts_total - hosts_ok, 0),
            },
            "alerts": {
                "active": stats.get("active", 0),
                "cleared": stats.get("cleared", 0),
                "last24h": trend.get("total", 0),
                "by_type": self.store.alert_counts(hours=24.0),
                "top_flaps": flapping,
            },
            "issues": {"active": issues_total, "stale_source": stale_issues},
            "collection": {
                "stale": stale,
                "polls": status.get("polls"),
                "collect_errors": status.get("collect_errors"),
                "driver_reachable": driver.get("reachable"),
                "endpoint_errors": driver.get("endpoint_errors") or {},
            },
            "summary": summary,
        }

    def _pending_count(self) -> int:
        """尚未确认归属的新设备数（场景服务不可用时按 0 处理）。"""
        scene = getattr(self.pipeline, "scene", None) if self.pipeline is not None else None
        try:
            return int(scene.pending_devices().get("count") or 0) if scene is not None else 0
        except Exception:  # noqa: BLE001 - 巡检不应因场景服务异常而失败
            logger.debug("读取待确认设备失败", exc_info=True)
            return 0

    def _ops_context(self) -> Dict[str, Any]:
        """故障单 / 变更 / 维护窗口的巡检输入；任一服务异常只影响它自己那一项。"""
        context: Dict[str, Any] = {
            "incident_metrics": None, "failed_changes": 0,
            "rollback_failed_changes": 0, "active_windows": [],
        }
        if self.incidents is not None:
            try:
                context["incident_metrics"] = self.incidents.metrics(hours=24.0)
            except Exception:  # noqa: BLE001
                logger.debug("读取故障单统计失败", exc_info=True)
        if self.changes is not None:
            try:
                since = time.time() - 86400.0
                rows = [
                    row for row in self.changes.list_changes(limit=200)
                    if float(row.get("created_at") or 0) >= since
                    and row.get("status") in ("failed", "rollback_failed", "rolled_back")
                ]
                context["failed_changes"] = len(rows)
                context["rollback_failed_changes"] = sum(
                    1 for row in rows if row.get("status") == "rollback_failed"
                )
            except Exception:  # noqa: BLE001
                logger.debug("读取变更历史失败", exc_info=True)
        if self.maintenance is not None:
            try:
                context["active_windows"] = [
                    str(window.get("name") or "")
                    for window in self.maintenance.list_windows() if window.get("active_now")
                ]
            except Exception:  # noqa: BLE001
                logger.debug("读取维护窗口失败", exc_info=True)
        return context

    async def run_once(self, trigger: str = "manual") -> Dict[str, Any]:
        """生成一份报告：落盘 + 推送通知 + 缓存。"""
        report = self.build_report(trigger)
        if self.ai_summary_enabled and self._summary_client is not None:
            ai_summary = await self._fetch_ai_summary(report)
            if ai_summary:
                report["ai_summary"] = ai_summary
        self.run_count += 1
        self.latest = report
        self._append_history(report)
        self.last_error = None
        try:
            self._persist(report)
        except OSError:
            self.last_error = "巡检报告落盘失败"
            logger.exception("巡检报告落盘失败")
        if self.notify is not None:
            try:
                queued = self.notify.enqueue_report(report)
                if queued:
                    logger.info("巡检报告已投递到通知队列（%s）", trigger)
            except Exception:  # noqa: BLE001 - 通知失败不影响报告本身
                self.last_error = "巡检报告通知入队失败"
                logger.exception("巡检报告通知入队失败")
        logger.info(
            "巡检报告已生成（%s）：设备 %s 台、主机 %s/%s 可达、24h 告警 %s 条",
            trigger,
            report["devices"]["total"],
            report["hosts"]["ok"],
            report["hosts"]["total"],
            report["alerts"]["last24h"],
        )
        return report

    async def _fetch_ai_summary(self, report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """向 Agent 取这份报告的 AI 解读；拿不到返回 None（巡检主链路不受影响）。"""
        assert self._summary_client is not None
        result = await self._summary_client.fetch("inspection", report)
        if not result:
            return None

        def lines(key: str) -> list:
            items = result.get(key)
            if isinstance(items, str):
                items = [items]
            if not isinstance(items, list):
                return []
            return [str(item).strip()[:120] for item in items if str(item).strip()][:5]

        logger.info(
            "巡检 AI 解读已生成（engine=%s，%.0f ms）：%s",
            result.get("engine"),
            float(result.get("elapsed_ms") or 0),
            str(result["summary"])[:60],
        )
        return {
            "summary": str(result["summary"]).strip()[:300],
            "risks": lines("risks"),
            "actions": lines("actions"),
            "engine": str(result.get("engine") or "template"),
            "generated_at": time.time(),
        }

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #
    def _persist(self, report: Dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )

    # ------------------------------------------------------------------ #
    # 历史（最近 HISTORY_LIMIT 份；供 /api/inspection/history 与前端对比）
    # ------------------------------------------------------------------ #
    def _append_history(self, report: Dict[str, Any]) -> None:
        self.history.append(report)
        self.history = self.history[-10:]
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            self._history_path.write_text(
                json.dumps(self.history, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except OSError:
            logger.exception("巡检历史落盘失败")

    def _load_history(self) -> None:
        try:
            if self._history_path.exists():
                self.history = json.loads(self._history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.history = []

    def history_meta(self) -> List[Dict[str, Any]]:
        """历史报告列表（最新在前；含数字摘要与 AI 解读，不含逐台明细）。"""
        out: List[Dict[str, Any]] = []
        for report in reversed(self.history):
            out.append({
                "generated_at": report.get("generated_at"),
                "trigger": report.get("trigger"),
                "score": report.get("score"),
                "grade": report.get("grade"),
                "summary": report.get("summary"),
                "devices": report.get("devices"),
                "hosts": report.get("hosts"),
                "alerts": report.get("alerts"),
                "collection": report.get("collection"),
                "issues": report.get("issues"),
                "ai_summary": report.get("ai_summary"),
            })
        return out

    def report_at(self, generated_at: str) -> Optional[Dict[str, Any]]:
        for report in self.history:
            if str(report.get("generated_at")) == str(generated_at):
                return report
        return None

    def _load_latest(self) -> None:
        try:
            if self._path.exists():
                self.latest = json.loads(self._path.read_text(encoding="utf-8"))
                logger.info("已加载上次巡检报告：%s", self._path.name)
        except (OSError, ValueError):
            logger.warning("上次巡检报告读取失败，忽略", exc_info=True)
