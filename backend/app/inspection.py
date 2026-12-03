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
    ) -> None:
        self.store = store
        self.settings = settings
        self.notify = notify
        self.pipeline = pipeline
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
        flaps = self.store.alert_flaps(hours=24.0, top=3)
        if flaps:
            summary.append(
                "抖动最多：{}".format(
                    "、".join("{}×{}".format(item["dedup_key"], item["count"]) for item in flaps)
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

        return {
            "generated_at": time.time(),
            "trigger": trigger,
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
                "top_flaps": flaps,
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
