# -*- coding: utf-8 -*-
"""异步采集流水线：调度 → 归一化快照 → W3 检测引擎 → 告警持久化/去重 → WebSocket 广播。

设计要点
========
1. **单轮采集有硬超时**：``asyncio.wait_for(driver.collect(), collect_timeout)``，
   驱动即使内部卡住也不会拖死整个服务；失败即降级并继续下一轮。
2. **检测引擎独立成模块**：真正的规则在 ``app/detection/rules.py``（host ping /
   设备可达性 / 链路状态 / NC issue + 数据源交叉校验）；pipeline 只负责执行、
   持久化与广播，便于单测与替换。
3. **告警生命周期去重（W3-C）**：同一 ``dedup_key`` 同时最多一条 active 告警；
   故障持续期间不重复入库/推送；恢复时更新为 cleared（不新增 info 噪声行），
   同一轮多条恢复聚合成一条 ``alerts_cleared`` 摘要推送。
4. **首轮基线不入广播**：服务启动后的第一轮成功采集会静默记录现存 active 告警
   （便于重启后恢复判定/API 查询），但不通过 WebSocket 广播，避免启动瞬间刷屏。
5. **历史告警 TTL**：默认保留 7 天（``ALERT_RETENTION_DAYS``），定期清理已恢复
   与 info 类告警；active 告警不因时间长被删除。
6. **部分端点失败防误报**：若本轮设备/主机/拓扑端点采集失败（而不是实体真的消失），
   检测引擎跳过对应规则，避免网络抖动导致“全部离线/全部恢复”的误报。
7. **指标总是标注来源**：netcon 模式下的指标由 simulator 行为模型生成并带
   ``source="simulator"``；PT 真数据永远标 ``source="netcon"``。
8. **告警防抖**（``ALERT_CONFIRM_ROUNDS``，默认 3）：同一故障连续 N 轮采集异常才生成
   告警，NC 偶发的单轮超时 / Unreachable 不再变成一条告警加一封通知。
9. **目标消失的告警自动失效**（``ORPHAN_CONFIRM_ROUNDS``，默认 12）：设备/主机/链路
   连续 N 轮不在采集结果里，它的 active 告警按“目标已不存在”清除，不再永久挂着。
10. **采集中断后恢复的宽限期**（``RECOVERY_GRACE_ROUNDS``，默认 12）：连续
    ``RECOVERY_OUTAGE_ROUNDS`` 轮采集失败后恢复时，NC 常把还在引导的设备报成 Unreachable；
    恢复后的宽限期内新出现的告警要连续更多轮才生成，避免每次重启 PT 都冒出一批假告警。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from app.collectors.base import CollectResult, Driver, MetricGenerator
from app.collectors.netcon import NetconDriver
from app.collectors.simulator import SimulatorDriver
from app.config import Settings
from app.detection.rules import (
    ClearedEvent,
    DetectionConfig,
    DetectionEngine,
    DetectionOutcome,
    PendingCandidate,
)
from app.detection.metrics_rules import MetricThresholdDetector, parse_metric_rules
from app.incidents import IncidentService
from app.maintenance import MaintenanceService
from app.models import (
    Alert,
    Device,
    HealthIssue,
    Host,
    Link,
    MetricPoint,
    NetworkHealth,
    SourceType,
    Topology,
)
from app.notify import NotifyService
from app.scene import SceneService
from app.security import SecurityDetector
from app.store import Store

logger = logging.getLogger("campus_twin.pipeline")

BroadcastFn = Callable[[Dict[str, Any]], Awaitable[None]]

# W9 静默生效窗口（秒）：同源（dedup_key）告警在静默后该窗口内复发不再发 Webhook
# 通知——用户静默的是"这类故障的通知"，不是某一行告警。
SILENCE_ECHO_WINDOW_S = 3600

# 每 N 轮做一次指标/告警 TTL 清理
PRUNE_EVERY_N_POLLS = 60
# 拓扑快照只保留最近 N 行：内容不变时不新增，变化才追加，历史没有读取方
TOPOLOGY_SNAPSHOT_KEEP = 24
# 可用率账本保留时长：月报要回看 30 天，留一年多足够；再早的按分钟桶删掉，表不会无限长
AVAILABILITY_RETENTION_SECONDS = 400 * 86400.0


def iso_time(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@dataclass
class PipelineState:
    """某次成功采集的基线（用于下一轮变更比较）。"""

    devices: Dict[str, Device] = field(default_factory=dict)
    links: Dict[str, Link] = field(default_factory=dict)
    issues: Dict[str, HealthIssue] = field(default_factory=dict)
    hosts: Dict[str, Host] = field(default_factory=dict)
    topology: Topology = field(default_factory=Topology)
    network_health: Optional[NetworkHealth] = None
    captured_at: float = 0.0
    # /host 本轮的采集时间（宿主机 epoch），用于 /api/hosts 新鲜度证明
    hosts_observed_at: Optional[float] = None
    source: SourceType = "netcon"

    @classmethod
    def from_result(cls, result: CollectResult) -> "PipelineState":
        return cls(
            devices={device.id: device for device in result.devices},
            links={link.id: link for link in result.topology.links},
            issues={issue.issue_id: issue for issue in result.issues},
            hosts={host.id: host for host in result.hosts},
            topology=result.topology,
            network_health=result.network_health,
            captured_at=result.collected_at,
            hosts_observed_at=result.hosts_observed_at,
            source=result.source,
        )


class CollectorPipeline:
    """采集调度器（FastAPI 启动时 start，关闭时 stop）。"""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        driver: Driver,
        metrics_driver: Optional[MetricGenerator] = None,
        broadcast: Optional[BroadcastFn] = None,
        scene: Optional[SceneService] = None,
        notify: Optional[NotifyService] = None,
        maintenance: Optional["MaintenanceService"] = None,
        incidents: Optional["IncidentService"] = None,
        security: Optional[SecurityDetector] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.store = store
        self.driver = driver
        self._clock = clock
        # W9：场景配置服务（与 app lifespan 共享同一实例；单测可独立构造）
        self.scene = scene if scene is not None else SceneService(store)
        # W10：Webhook 通知服务（非阻塞队列；由 lifespan 启动/停止）
        self.notify = notify
        # 真实运维：维护窗口（抑制通知）与故障单（自动建单 / 恢复 / 超时升级）
        self.maintenance = maintenance
        self.incidents = incidents
        # 安全事件：非法接入/位置变化/IP 冲突（真实）+ ARP/DDoS 演练（仿真）
        self.security = security
        self.metrics_driver = metrics_driver
        self._broadcast_fn = broadcast
        # W3 检测引擎（规则实现见 app/detection/rules.py；可替换为其它引擎）
        self.detector = DetectionEngine(
            DetectionConfig(
                confirm_rounds=settings.alert_confirm_rounds,
                orphan_rounds=settings.orphan_confirm_rounds,
            )
        )
        self.detection_engine_name = getattr(self.detector, "name", "unknown")
        # 指标阈值检测（数值型规则；与状态规则共用告警生命周期与通知链路）
        self.metric_detector = MetricThresholdDetector(
            parse_metric_rules(settings.metric_alert_rules),
            confirm_rounds=settings.metric_alert_confirm_rounds,
        )
        # 防抖候选 / 目标消失轮次：引擎自身无状态，这两份计数由 pipeline 持有、引擎每轮就地更新
        self._pending_confirm: Dict[str, PendingCandidate] = {}
        self._orphan_rounds: Dict[str, int] = {}
        # 抖动抑制：dedup_key -> 最近窗口内的恢复时刻（滚动清理；重启后重新累积）
        self._recent_clears: Dict[str, List[float]] = {}
        # 采集中断后恢复的宽限轮数：>0 时本轮新出现的告警候选要连续更多轮才放行
        self._grace_rounds_left = 0

        self._state: Optional[PipelineState] = None
        self._task: Optional[asyncio.Task] = None
        self._polls: int = 0
        self._collect_errors: int = 0
        self._last_poll_at: Optional[float] = None
        self._last_success_at: Optional[float] = None
        self._last_error: Optional[str] = None
        self._stale: bool = False
        self._prune_counter: int = 0
        self._last_metrics: List[MetricPoint] = []
        self._last_cleared_summary: Optional[Dict[str, Any]] = None
        # 告警集版本号：有新告警或恢复时 +1，随快照下发；前端据此跳过无谓重绘
        self.alerts_version: int = 0
        # 维护窗口对“当前活跃告警”的命中情况（dedup_key: 窗口名），变了就说明告警列表的展示要更新
        self._maintenance_signature: List[str] = []
        self._baseline_logged: bool = False
        # 连续失败轮数 / 失败日志节流（避免 NC 长时间离线时每 5 秒刷一条 warning）
        self._consecutive_failures: int = 0
        self._last_failure_log_at: float = 0.0
        # 上一轮成功采集的时刻：给故障单的 SLA / 升级计时判断"平台没在采"的时段，
        # 也给可用率账本当"这一轮观测了多久"。进程重启后从库里的 last_snapshot_at 恢复，
        # 所以停机那段时间不会被当成观测时长。
        self._prev_ok_at: Optional[float] = None
        self._prev_ok_restored: bool = False
        # 本轮开始时的"上一轮时刻"（一轮末尾的对账还要用它，而 _prev_ok_at 已被更新）
        self._round_prev_ok_at: Optional[float] = None

    # 设备隔离聚合事件的规则标识（与 DetectionEngine 的状态规则共用告警目录）
    ISOLATION_RULE_ID = "device_isolation"

    # 哪些告警算"对象不可用"，以及它对应哪一类对象（可用率账本用）
    OUTAGE_ENTITY_TYPES = {
        "device_unreachable": "device",
        "device_offline": "device",
        "host_down": "host",
        "link_down": "link",
    }
    # 每类对象"看到了"取决于哪个采集接口（CollectResult.errors 的键）
    OBSERVATION_SOURCES = {"device": "devices", "host": "hosts", "link": "topology"}

    @property
    def _observation_gap_limit(self) -> float:
        """两轮成功采集之间超过这个间隔，就说明中间平台没在采（停机 / NC 不可达）。"""
        return max(30.0, 3.0 * float(self.settings.poll_interval))

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        """建库、探测数据源、先做一轮采集（应用就绪即有数据），再启动周期任务。"""
        self.store.init_db()
        self._prune_topology_snapshots()
        logger.info(
            "采集流水线启动：driver=%s  metrics=%s  poll_interval=%.1fs  db=%s",
            self.driver.name,
            self.metrics_driver.name if self.metrics_driver else "disabled",
            self.settings.poll_interval,
            self.settings.db_path,
        )
        await self._warmup_probe()
        try:
            await self.poll_once()
        except Exception:  # noqa: BLE001 - 首轮异常也不能阻止服务启动
            logger.exception("首轮采集异常，服务继续启动并进入周期采集")
        self._task = asyncio.create_task(self._run_loop(), name="campus-twin-collector")
        logger.info("采集循环已启动（每 %.1fs 一轮）", self.settings.poll_interval)

    async def _warmup_probe(self) -> None:
        """启动探测：只用于日志/自动选驱动，失败不影响启动。"""
        try:
            ok = await asyncio.wait_for(
                self.driver.probe(), timeout=max(self.settings.nc_timeout * 2, 5.0)
            )
        except asyncio.TimeoutError:
            ok = False
            logger.warning("数据源启动探测超时：%s", self.driver.name)
        except Exception:  # noqa: BLE001 - 探测失败绝不能阻止服务启动
            ok = False
            logger.exception("数据源启动探测异常：%s", self.driver.name)
        if ok:
            logger.info("数据源探测成功：%s", self.driver.name)
        else:
            logger.warning(
                "数据源探测失败：%s。服务将以空数据集启动并持续按退避策略重试（不阻塞启动）。",
                self.driver.name,
            )

    async def _run_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.settings.poll_interval)
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 单轮异常不能让循环退出
                    logger.exception("采集轮次异常，继续下一轮")
        except asyncio.CancelledError:
            logger.info("采集循环收到取消信号，准备退出")
            raise

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.driver.close()
        if self.metrics_driver is not None and self.metrics_driver is not self.driver:
            close = getattr(self.metrics_driver, "close", None)
            if close is not None:
                await close()
        logger.info("采集流水线已停止（累计采集 %d 轮）", self._polls)

    # ------------------------------------------------------------------ #
    # 单轮采集
    # ------------------------------------------------------------------ #
    async def poll_once(self) -> None:
        """执行一轮采集 + 变更检测 + 持久化 + 广播。任何异常都在内部消化。"""
        self._polls += 1
        self._last_poll_at = time.time()
        try:
            result = await asyncio.wait_for(
                self.driver.collect(), timeout=self.settings.collect_timeout
            )
        except asyncio.TimeoutError:
            result = CollectResult.unavailable(
                self.driver.name, "采集超时（>%.0fs）" % self.settings.collect_timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单轮失败不允许影响服务
            logger.exception("驱动采集异常：%s", exc)
            result = CollectResult.unavailable(self.driver.name, "驱动采集异常：{}".format(exc))

        if not result.ok:
            self._collect_errors += 1
            self._consecutive_failures += 1
            self._last_error = result.error or "采集失败"
            became_stale = not self._stale
            self._stale = True
            now = time.time()
            # 首次失败立即 warning，之后每 60s 提醒一次（其余降为 debug）：既不丢
            # 可观测性，也避免 NC 长时间离线时日志被 5 秒一轮的 warning 刷爆。
            if became_stale or now - self._last_failure_log_at >= 60.0:
                self._last_failure_log_at = now
                logger.warning(
                    "本轮采集失败（连续 %d 轮）：%s；%s继续服务",
                    self._consecutive_failures,
                    self._last_error,
                    "保留最近一次成功快照并标记 stale " if self._state else "以空数据集",
                )
            else:
                logger.debug(
                    "本轮采集失败（连续 %d 轮）：%s", self._consecutive_failures, self._last_error
                )
            if became_stale and self._broadcast_fn is not None:
                await self._safe_broadcast({"type": "status", "data": self.status()})
            return

        outage_rounds = self._consecutive_failures
        if outage_rounds:
            logger.info("采集已恢复（此前连续失败 %d 轮）", outage_rounds)
            grace = self.settings.recovery_grace_rounds
            if grace > 0 and outage_rounds >= self.settings.recovery_outage_rounds:
                # NC 重启后要逐台重新发现设备，头一两分钟会把还在引导的设备报成 Unreachable
                # （2026-11-26 PT 重启后实测：3 条“设备不可达”+1 条“主机离线”，一分钟后自愈）。
                # 宽限期内新出现的告警要连续 grace 轮异常才生成，真实故障照常告警，只是晚一点。
                self._grace_rounds_left = grace
                logger.info(
                    "采集中断后恢复：随后 %d 轮内新出现的告警需连续 %d 轮确认", grace, grace
                )
        self._consecutive_failures = 0
        self._last_failure_log_at = 0.0
        if not self._prev_ok_restored:
            # 重启后的第一轮成功采集：先记下库里最近一次入库的时刻（本轮入库会覆盖它）
            self._prev_ok_restored = True
            try:
                self._prev_ok_at = self.store.last_snapshot_at()
            except Exception:  # noqa: BLE001 - 读不到就当没有中断，不影响采集
                logger.debug("读取最近采集时刻失败", exc_info=True)

        now = result.collected_at or time.time()
        # 账本与故障单计时都用注入的时钟（生产环境就是 time.time()），和 collected_at 同源；
        # 取"处理这一轮的时刻"而不是 collected_at，是为了让换了假时钟的测试也能算准间隔
        self._round_prev_ok_at = self._prev_ok_at
        self._prev_ok_at = self._clock()
        baseline = self._state is None
        # 指标先生成：阈值规则与状态规则在同一轮检测里一起评估（落库仍在下面统一做）
        metrics = self._resolve_metrics(result)
        outcome = self._detect(result, baseline=baseline)
        if self.metric_detector.enabled:
            try:
                metric_alerts, metric_cleared = self.metric_detector.evaluate(
                    metrics, self.store.load_active_alerts()
                )
                outcome.alerts.extend(metric_alerts)
                outcome.cleared.extend(metric_cleared)
            except Exception:  # noqa: BLE001 - 指标规则失败不影响状态规则结果
                logger.exception("指标阈值检测失败")
        if self._grace_rounds_left > 0:
            self._grace_rounds_left -= 1

        # W3 时间基准：把“NC issue 仍在但数据源已恢复”的 issue 标记出来，
        # snapshot/API 可见 stale_source=true（前端可置灰并提示 NC 记录滞后）。
        for issue in result.issues:
            if issue.issue_id in outcome.stale_issue_ids:
                issue.stale_source = True

        self._state = PipelineState.from_result(result)
        self._last_success_at = now
        self._last_error = None
        self._stale = False

        # W9：每轮采集后比对 inventory 与 scene_config，刷新 pending 新设备（含归属推断）
        try:
            self.scene.refresh_pending(result.devices, result.topology)
        except Exception:  # noqa: BLE001 - 场景检测失败不影响采集主链路
            logger.exception("新设备检测失败（scene_config 比对）")

        self._last_metrics = metrics

        # 安全事件：真实规则（非法接入/位置变化/IP 冲突）+ 仿真演练（ARP/DDoS）。
        # 与状态规则共用告警生命周期、通知与故障单；仿真事件会带 source=simulator。
        if self.security is not None:
            try:
                security_alerts, security_cleared = self.security.evaluate(
                    result, self.store.load_active_alerts(), baseline=baseline
                )
                outcome.alerts.extend(security_alerts)
                outcome.cleared.extend(security_cleared)
            except Exception:  # noqa: BLE001 - 安全模块失败不影响采集与其它告警
                logger.exception("安全事件检测失败")

        # 设备隔离聚合：一台设备多条链路（含全部上联）同时中断时，升级为一条
        # critical「设备隔离」事件，避免链路告警各自为战、通知门槛又过滤掉 warning。
        try:
            self._evaluate_device_isolation(outcome)
        except Exception:  # noqa: BLE001 - 聚合失败不影响采集与其它告警
            logger.exception("设备隔离聚合失败")

        # 本轮 cleared 事件落库后的行（含 id/clear_reason/resolved_at），供恢复通知使用
        resolved_cleared: List[Dict[str, Any]] = []
        try:
            self.store.save_snapshot(result)
            self.store.save_metrics(metrics)
            resolved_cleared = self._persist_detection(outcome)
            self._note_recoveries(resolved_cleared)
            self._prune_counter += 1
            if self._prune_counter >= PRUNE_EVERY_N_POLLS:
                self._prune_counter = 0
                removed = self.store.prune_metrics(self.settings.metrics_retention_seconds)
                if removed:
                    logger.info("清理过期指标点 %d 条", removed)
                removed_alerts = self.store.prune_alerts(self.settings.alert_retention_days)
                if removed_alerts:
                    logger.info(
                        "清理过期历史告警 %d 条（TTL %.1f 天）",
                        removed_alerts,
                        self.settings.alert_retention_days,
                    )
                removed_ledger = self.store.prune_availability(now - AVAILABILITY_RETENTION_SECONDS)
                if removed_ledger:
                    logger.info("清理过期可用率账本 %d 行", removed_ledger)
                self._prune_topology_snapshots()
        except Exception:  # noqa: BLE001 - 持久化失败不应打断实时链路
            logger.exception("持久化失败（实时数据仍可用）")

        # 可用率账本：失败只记日志，不能影响实时链路
        try:
            self._record_availability(result)
        except Exception:  # noqa: BLE001
            logger.exception("可用率账本写入失败")

        # 告警依赖抑制：设备级故障在时，抑制其下挂主机 host_down 的衍生噪声。
        # 必须先于故障单对账：被抑制的衍生告警不应各自建单，只让根因事件建一张单。
        suppressed_deps: Dict[str, str] = {}
        try:
            suppressed_deps = self._apply_dependency_suppression()
        except Exception:  # noqa: BLE001 - 抑制计算失败不影响采集与广播
            logger.exception("依赖抑制计算失败")

        # 真实运维：维护窗口判定 + 故障单对账。失败只记日志，不能影响实时链路。
        suppressed_windows: Dict[str, str] = {}
        try:
            suppressed_windows = self._ops_reconcile(outcome, resolved_cleared)
        except Exception:  # noqa: BLE001 - 运维对账失败不影响采集与广播
            logger.exception("运维对账失败（维护窗口 / 故障单）")

        if baseline and not self._baseline_logged:
            self._baseline_logged = True
            logger.info(
                "首轮基线：静默记录 %d 条现存 active 告警（不广播，避免启动刷屏）",
                len(outcome.active_alerts),
            )

        if self._broadcast_fn is not None:
            await self._safe_broadcast(
                {"type": "snapshot", "data": self.snapshot_data()}
            )
            if not baseline:
                for alert in outcome.alerts:
                    data = alert.model_dump(mode="json")
                    if alert.dedup_key in suppressed_windows:
                        # 维护中：告警照常入库与展示，只打上标注，前端据此置灰
                        data["maintenance"] = True
                        data["maintenance_window"] = suppressed_windows[alert.dedup_key]
                    if alert.dedup_key in suppressed_deps:
                        # 上游设备故障中：子告警打上抑制标注（列表可见、不算新噪声）
                        data["suppressed_by"] = suppressed_deps[alert.dedup_key]
                    await self._safe_broadcast({"type": "alert", "data": data})
            # 恢复事件统一聚合成一条摘要（W3-C：11 条集中清除不再刷屏）
            cleared_summary = outcome.cleared_summary()
            self._last_cleared_summary = cleared_summary
            if cleared_summary:
                await self._safe_broadcast(
                    {"type": "alerts_cleared", "data": cleared_summary}
                )
        # W10：新产生的 active 告警投递到 Webhook 后台队列（不阻塞采集；基线轮不发）
        # 注意：入库后才能拿到 DB id，这里按 dedup_key 回填，保证 Webhook 消息带 alert_id。
        # W9 静默生效：同源（dedup_key）告警在静默后 1 小时内复发的不发通知——
        # 用户静默的是"这类故障的通知"，而不是某一行告警；旧行恢复后新行不再刷屏。
        if not baseline and self.notify is not None:
            for alert in outcome.active_alerts:
                try:
                    if getattr(alert, "id", None) is None and alert.dedup_key:
                        try:
                            row = self.store.active_alert(alert.dedup_key)
                            if row is not None:
                                alert.id = row.get("id")
                        except Exception:  # noqa: BLE001 - id 回填失败不影响通知
                            logger.debug("回填告警 id 失败", exc_info=True)
                    if alert.dedup_key and self._recently_silenced(alert.dedup_key):
                        logger.info(
                            "告警 %s 在静默后 %d 秒内同源复发，跳过通知",
                            alert.dedup_key,
                            SILENCE_ECHO_WINDOW_S,
                        )
                        continue
                    if alert.dedup_key in suppressed_windows:
                        logger.info(
                            "告警 %s 处于维护窗口「%s」内，跳过通知",
                            alert.dedup_key,
                            suppressed_windows[alert.dedup_key],
                        )
                        continue
                    if alert.dedup_key in suppressed_deps:
                        logger.info(
                            "告警 %s 被上游故障 %s 抑制，跳过通知",
                            alert.dedup_key,
                            suppressed_deps[alert.dedup_key],
                        )
                        continue
                    if self._is_flapping(alert.dedup_key):
                        logger.info(
                            "告警 %s 近 %.0f 秒内已恢复 %d 次（抖动），跳过通知",
                            alert.dedup_key,
                            self.settings.flap_suppress_window_seconds,
                            len(self._recent_clears.get(alert.dedup_key, [])),
                        )
                        continue
                    self.notify.enqueue(alert)
                except Exception:  # noqa: BLE001 - 通知失败不能影响采集
                    logger.exception("Webhook 通知入队失败")
        # W15：告警 cleared → 恢复通知（NOTIFY_ON_RECOVERY，默认开启；去重/重试同告警）
        # 恢复行由 _persist_detection 落库后返回，带 id / clear_reason / resolved_at；
        # 单轮恢复过多时由 NotifyService 合并成一张“批量恢复”卡片，避免集中恢复刷屏。
        if resolved_cleared and self.notify is not None:
            try:
                queued = self.notify.notify_recoveries(resolved_cleared)
                if queued:
                    logger.info(
                        "本轮 %d 条告警恢复 → 已投递 %d 张恢复通知卡片",
                        len(resolved_cleared),
                        queued,
                    )
            except Exception:  # noqa: BLE001 - 恢复通知失败不能影响采集
                logger.exception("恢复通知入队失败")
        if outcome.alerts or resolved_cleared:
            self.alerts_version += 1
        if outcome.alerts:
            logger.info("本轮产生 %d 条新告警", len(outcome.alerts))

    def _note_recoveries(self, resolved_cleared: List[Dict[str, Any]]) -> None:
        """记录本轮恢复的 dedup_key（抖动判定用），并清理窗口外的旧记录。"""
        now = self._clock()
        for row in resolved_cleared:
            key = str(row.get("dedup_key") or "")
            if key:
                self._recent_clears.setdefault(key, []).append(now)
        window = max(float(self.settings.flap_suppress_window_seconds), 0.0)
        if window <= 0:
            self._recent_clears.clear()
            return
        cutoff = now - window
        for key in list(self._recent_clears):
            times = [stamp for stamp in self._recent_clears[key] if stamp >= cutoff]
            if times:
                self._recent_clears[key] = times
            else:
                self._recent_clears.pop(key, None)

    def _is_flapping(self, dedup_key: str) -> bool:
        """该 dedup_key 是否在窗口内反复恢复（达到阈值即视为抖动，不再发通知）。"""
        threshold = int(self.settings.flap_suppress_count)
        if threshold <= 0 or not dedup_key:
            return False
        return len(self._recent_clears.get(dedup_key, [])) >= threshold

    def _topology_graph(self) -> Tuple[Dict[str, List[str]], Dict[str, int]]:
        """当前拓扑的邻接表 + 每台设备到核心的最短跳数。

        园区网是树状拓扑：核心取名称含 core/核心 的设备，识别不到时取度数最高的设备。
        链路 up/down 不影响物理连接，全部参与构图。
        """
        state = self._state
        if state is None:
            return {}, {}
        adj: Dict[str, List[str]] = {device_id: [] for device_id in state.devices}
        for link in state.links.values():
            if link.source in adj and link.target in adj:
                adj[link.source].append(link.target)
                adj[link.target].append(link.source)
        if not adj:
            return {}, {}
        cores = [
            device_id
            for device_id, device in state.devices.items()
            if "core" in str(device.hostname or device_id).lower()
            or "核心" in str(device.hostname or "")
        ]
        if not cores:
            cores = [max(adj, key=lambda device_id: len(adj[device_id]))]
        depths: Dict[str, int] = {}
        queue: List[str] = []
        for core in cores:
            depths[core] = 0
            queue.append(core)
        while queue:
            current = queue.pop(0)
            for peer in adj.get(current, []):
                if peer not in depths:
                    depths[peer] = depths[current] + 1
                    queue.append(peer)
        return adj, depths

    def _downstream_devices(
        self, root_id: str, adj: Dict[str, List[str]], depths: Dict[str, int]
    ) -> Set[str]:
        """根因设备的下游设备（离核心更远且与根因连通），不含根因自身。"""
        root_depth = depths.get(root_id)
        if root_depth is None:
            return set()
        affected: Set[str] = set()
        queue = [root_id]
        visited = {root_id}
        while queue:
            current = queue.pop(0)
            for peer in adj.get(current, []):
                if peer in visited:
                    continue
                visited.add(peer)
                if depths.get(peer, -1) > root_depth:
                    affected.add(peer)
                    queue.append(peer)
        return affected

    def _evaluate_device_isolation(self, outcome: DetectionOutcome) -> None:
        """把「一台设备多条链路（含全部上联）同时中断」聚合升级为一条 critical 事件。

        触发条件（设备链路数 >= ``DEVICE_ISOLATION_MIN_LINKS``，满足其一）：
        1) 设备在拓扑里的全部链路都中断；
        2) 设备到核心的全部上行链路都中断（多归路上联同时失联）。

        只统计已有 ``link_down`` 告警（active 或本轮刚确认）的链路，沿用链路告警的
        连续 N 轮防抖；事件按 ``device_isolation:<device_id>`` 去重，条件恢复时生成
        cleared 事件，走统一的告警生命周期（恢复通知 / 故障单自动解决）。
        """
        min_links = int(self.settings.device_isolation_min_links)
        state = self._state
        if state is None or not state.devices:
            return

        active = self.store.load_active_alerts()
        clearing = {event.dedup_key for event in outcome.cleared}
        down_link_ids: Set[str] = set()
        for alert in active:
            if (
                alert.alert_type == "link_down"
                and alert.link_id
                and alert.dedup_key not in clearing
            ):
                down_link_ids.add(alert.link_id)
        for alert in outcome.alerts:
            if (
                alert.alert_type == "link_down"
                and alert.state == "active"
                and alert.link_id
            ):
                down_link_ids.add(alert.link_id)

        isolated: Dict[str, List[Link]] = {}
        if min_links > 1:
            device_links: Dict[str, List[Link]] = {
                device_id: [] for device_id in state.devices
            }
            for link in state.links.values():
                if link.source in device_links:
                    device_links[link.source].append(link)
                if link.target in device_links:
                    device_links[link.target].append(link)

            _, depths = self._topology_graph()
            for device_id, links in device_links.items():
                if len(links) < min_links:
                    continue
                down = [link for link in links if link.id in down_link_ids]
                if len(down) < min_links:
                    continue
                all_down = len(down) == len(links)
                depth = depths.get(device_id)
                uplinks: List[Link] = []
                if depth is not None:
                    for link in links:
                        peer = link.target if link.source == device_id else link.source
                        peer_depth = depths.get(peer)
                        if peer_depth is not None and peer_depth < depth:
                            uplinks.append(link)
                uplinks_down = len(uplinks) >= min_links and all(
                    link.id in down_link_ids for link in uplinks
                )
                if all_down or uplinks_down:
                    isolated[device_id] = down

        now = float(state.captured_at or time.time())
        active_isolation = {
            str(alert.device_id): alert
            for alert in active
            if alert.alert_type == self.ISOLATION_RULE_ID
            and alert.device_id
            and alert.dedup_key
        }
        for device_id, down in isolated.items():
            if device_id in active_isolation:
                continue
            device = state.devices.get(device_id)
            name = (
                device.hostname or device.management_ip or device_id
                if device is not None
                else device_id
            )
            outcome.alerts.append(
                Alert(
                    alert_type=self.ISOLATION_RULE_ID,
                    severity="critical",
                    title="设备隔离：{}（{} 条链路同时中断）".format(name, len(down)),
                    detail=self._isolation_detail(name, down, state),
                    dedup_key="{}:{}".format(self.ISOLATION_RULE_ID, device_id),
                    device_id=device_id,
                    created_at=now,
                    observed_at=now,
                    state="active",
                    source=state.source,
                )
            )
            logger.info(
                "设备隔离聚合：%s 的 %d 条链路同时中断 → critical 根因事件",
                name,
                len(down),
            )

        for device_id, alert in active_isolation.items():
            if device_id in isolated:
                continue
            device = state.devices.get(device_id)
            name = (
                device.hostname or device.management_ip or device_id
                if device is not None
                else device_id
            )
            outcome.cleared.append(
                ClearedEvent(
                    dedup_key=alert.dedup_key,
                    alert_type=self.ISOLATION_RULE_ID,
                    title="设备隔离解除：{}".format(name),
                    detail=(
                        "链路已恢复，设备重新接入网络"
                        if device is not None
                        else "设备已从采集拓扑中移除，隔离事件关闭"
                    ),
                    observed_at=now,
                    device_id=device_id,
                )
            )

    @staticmethod
    def _isolation_detail(name: str, links: List[Link], state: PipelineState) -> str:
        """隔离事件详情：列出同时中断的链路两端设备/端口，便于值班员定位。"""
        segments = []
        for link in links:
            source = state.devices.get(link.source)
            target = state.devices.get(link.target)
            segments.append(
                "{}:{} <-> {}:{}".format(
                    source.hostname if source is not None else link.source,
                    link.start_port_name or "?",
                    target.hostname if target is not None else link.target,
                    link.end_port_name or "?",
                )
            )
        return "设备 {} 的 {} 条链路同时中断：{}；已聚合为设备隔离根因，衍生告警统一抑制。".format(
            name, len(links), "；".join(segments)
        )[:500]

    def _apply_dependency_suppression(self) -> Dict[str, str]:
        """拓扑级告警依赖抑制。

        - 设备隔离（device_isolation）：最高优先级根因，抑制该设备自身及其全部
          下游的链路/设备/主机/健康问题告警；
        - 设备根因（device_unreachable / device_offline）：抑制其拓扑下游设备的
          设备告警、下游设备下挂主机的 host_down，以及两端都在下游的 link_down；
        - 链路根因（link_down）：抑制链路下游侧设备及其下挂主机的衍生告警；
        - 根因告警自身永不被抑制；父级恢复后清空标记（映射里给 None）。

        返回本轮被抑制的 ``{子 dedup_key: 根因 dedup_key}``，供通知过滤与广播标注。
        """
        active = self.store.load_active_alerts()
        if not active:
            return {}
        state = self._state
        adj, depths = self._topology_graph()

        unreachable_devices: Dict[str, str] = {}
        root_link_alerts: Dict[str, str] = {}
        isolation_devices: Dict[str, str] = {}
        for alert in active:
            if not alert.dedup_key:
                continue
            if alert.alert_type == self.ISOLATION_RULE_ID and alert.device_id:
                isolation_devices.setdefault(alert.device_id, alert.dedup_key)
            elif alert.alert_type in ("device_unreachable", "device_offline") and alert.device_id:
                unreachable_devices.setdefault(alert.device_id, alert.dedup_key)
            elif alert.alert_type == "link_down" and alert.link_id:
                root_link_alerts.setdefault(alert.link_id, alert.dedup_key)

        # 链路根因的下游范围：链路下游侧设备及其全部下游
        link_downstream: Dict[str, Set[str]] = {}
        for link_id, root_key in root_link_alerts.items():
            link = state.links.get(link_id) if state is not None else None
            if link is None:
                continue
            source_depth = depths.get(link.source)
            target_depth = depths.get(link.target)
            if source_depth is None or target_depth is None or source_depth == target_depth:
                continue
            downstream = link.target if target_depth > source_depth else link.source
            link_downstream[root_key] = {downstream} | self._downstream_devices(
                downstream, adj, depths
            )

        # 真根因：不可达设备里排除「因上游链路或其它设备故障而连带不可达」的
        root_device_alerts: Dict[str, str] = {}
        for device_id, key in unreachable_devices.items():
            derived = any(
                device_id in devices for devices in link_downstream.values()
            ) or any(
                other != device_id
                and device_id in self._downstream_devices(other, adj, depths)
                for other in unreachable_devices
            )
            if not derived:
                root_device_alerts[device_id] = key

        # 下游设备 -> 根因 dedup_key（同一设备被多个根因覆盖时保留第一个）
        suppressed_devices: Dict[str, str] = {}
        # 设备隔离优先级最高：先占位，避免同一设备的链路段告警/不可达告警被当成第二根因。
        # 按离核心的跳数从近到远处理，下游的隔离事件会跟随更上游的那个。
        for device_id in sorted(
            isolation_devices, key=lambda item: depths.get(item, 1 << 30)
        ):
            if device_id in suppressed_devices:
                continue
            isolation_key = isolation_devices[device_id]
            suppressed_devices[device_id] = isolation_key
            for downstream in self._downstream_devices(device_id, adj, depths):
                suppressed_devices.setdefault(downstream, isolation_key)
        for root_device, root_key in root_device_alerts.items():
            # 根因设备本身也纳入：直接挂它下面的主机同样属于衍生告警
            suppressed_devices.setdefault(root_device, root_key)
            for device_id in self._downstream_devices(root_device, adj, depths):
                suppressed_devices.setdefault(device_id, root_key)
        for root_key, devices in link_downstream.items():
            for device_id in devices:
                suppressed_devices.setdefault(device_id, root_key)

        # 告警里的设备标识可能是名称（NC issue 的 source 是设备/主机名），
        # 统一映射回设备 id 再查抑制范围。
        name_to_device: Dict[str, str] = {}
        if state is not None:
            for device_id, device in state.devices.items():
                name_to_device[device_id] = device_id
                if device.hostname:
                    name_to_device[str(device.hostname)] = device_id
            for host_id, host in state.hosts.items():
                # PT 的 /host 不一定返回 connectedDeviceId，用接入设备名反查
                device_id = host.connected_device_id
                if not device_id and host.connected_device_name:
                    device_id = name_to_device.get(str(host.connected_device_name))
                if device_id:
                    name_to_device[host_id] = device_id
                    if host.hostname:
                        name_to_device[str(host.hostname)] = device_id

        isolation_keys = set(isolation_devices.values())
        link_root_keys = set(root_link_alerts.values())
        mapping: Dict[str, Optional[str]] = {}
        suppressed: Dict[str, str] = {}
        for alert in active:
            key = alert.dedup_key
            if not key:
                continue
            parent: Optional[str] = None
            if alert.alert_type in ("host_down", "device_unreachable", "device_offline"):
                # 真根因设备会映射到自己（parent == key），下面自然不会误抑制；
                # 被设备隔离覆盖的设备则映射到隔离事件，成为衍生告警。
                parent = suppressed_devices.get(alert.device_id or "")
            elif alert.alert_type == self.ISOLATION_RULE_ID:
                # 设备隔离本身是根因；若它位于更上游的隔离设备下游，则跟随上游
                if alert.device_id:
                    parent = suppressed_devices.get(alert.device_id)
                    if parent == key:
                        parent = None
            elif alert.alert_type == "health_issue":
                # NC 原生健康问题的 device_id 是设备/主机名，换成设备 id 再判断
                mapped = name_to_device.get(alert.device_id or "")
                if mapped:
                    parent = suppressed_devices.get(mapped)
            elif alert.alert_type == "link_down" and alert.link_id and state is not None:
                link = state.links.get(alert.link_id)
                if link is not None:
                    parent = suppressed_devices.get(link.source) or suppressed_devices.get(
                        link.target
                    )
                # 链路告警本身是根因；只有设备隔离事件可以把它吸收为衍生告警
                if key in link_root_keys and parent not in isolation_keys:
                    continue
            if parent and parent != key:
                mapping[key] = parent
                suppressed[key] = parent
            elif alert.suppressed_by:
                mapping[key] = None
        changed = self.store.update_alert_suppressions(mapping)
        if changed:
            logger.info("依赖抑制：%d 条告警的抑制标记已更新", changed)
            self.alerts_version += 1
        return suppressed

    def _detect(self, result: CollectResult, baseline: bool) -> DetectionOutcome:
        """执行 W3 检测引擎；异常时降级为空结果（快照照常更新）。"""
        try:
            active_alerts = self.store.load_active_alerts()
            suppressed_keys = self.store.load_stale_source_keys()
            confirm_rounds = self.settings.alert_confirm_rounds
            if self._grace_rounds_left > 0:
                confirm_rounds = max(confirm_rounds, self.settings.recovery_grace_rounds)
            return self.detector.evaluate(
                self._state,
                result,
                active_alerts=active_alerts,
                baseline=baseline,
                suppressed_keys=suppressed_keys,
                pending=self._pending_confirm,
                absent=self._orphan_rounds,
                confirm_rounds=confirm_rounds,
            )
        except Exception:  # noqa: BLE001 - 检测失败不能影响采集主链路
            logger.exception("检测引擎异常，本轮跳过告警（采集快照仍更新）")
            return DetectionOutcome(baseline=baseline)

    def _ops_reconcile(
        self, outcome: DetectionOutcome, resolved_cleared: List[Dict[str, Any]]
    ) -> Dict[str, str]:
        """维护窗口判定 + 故障单对账。

        返回本轮新告警里被维护窗口抑制的 ``{dedup_key: 窗口名}``：这些告警不发通知，
        广播时带维护标注。故障单对账用库里的全部 active 告警（不只是本轮新增），
        这样服务重启后存量故障也会被补建成单。
        """
        suppressed: Dict[str, str] = {}
        active_alerts = self.store.load_active_alerts()
        if self.maintenance is not None:
            for alert in outcome.active_alerts:
                window = self.maintenance.is_suppressed(alert)
                if window is not None and alert.dedup_key:
                    suppressed[alert.dedup_key] = str(window.get("name") or "")
            # 展示层的“维护中”标注取决于窗口的当前时刻：窗口到点开始 / 结束、被新建或删除
            # 都没有告警事件，这里对比命中情况，变了就给告警展示版本号 +1（前端据此重拉列表）
            marked = self.maintenance.suppressed_keys(active_alerts)
            signature = sorted(f"{key}:{name}" for key, name in marked.items())
            if signature != self._maintenance_signature:
                self._maintenance_signature = signature
                self.alerts_version += 1
        if self.incidents is not None:
            # 先把平台没在采的时段从未结故障单的 SLA / 升级计时里扣掉，再对账
            self.incidents.on_collection_ok(self._round_prev_ok_at, self._clock())
            stats = self.incidents.reconcile(active_alerts, resolved_cleared)
            escalated = self.incidents.check_escalations()
            if stats.get("created") or stats.get("resolved") or any(escalated.values()):
                logger.info(
                    "故障单对账：新建 %d，自动解决 %d，升级 %d，SLA 违约 %d",
                    stats.get("created", 0), stats.get("resolved", 0),
                    escalated.get("escalated", 0), escalated.get("sla_breached", 0),
                )
        return suppressed

    def _record_availability(self, result: CollectResult) -> None:
        """可用率账本：把"距上一轮成功采集的时间"记为观测时长。

        此刻仍活跃的不可用类告警（见 OUTAGE_ENTITY_TYPES），其对象记同样长的不可用时长。
        - 某个采集接口本轮失败（``result.errors``）时，依赖它的那类对象这一轮等于没看到，
          不记观测——否则接口超时的时间会被算成"观测到且可用"；
        - 维护窗口内被抑制的告警不算不可用，那是计划内的事；
        - 两轮之间隔得太久说明中间平台没在采，这段时间既不算观测也不算不可用。
        """
        previous = self._round_prev_ok_at
        if previous is None:
            return
        gap = self._clock() - float(previous)
        if gap <= 0 or gap > self._observation_gap_limit:
            return
        failed = set(result.errors or {})
        scopes = [scope for scope, source in self.OBSERVATION_SOURCES.items() if source not in failed]
        if not scopes:
            return
        self.store.add_observation(previous, gap, scopes)
        outages = [
            alert for alert in self.store.load_active_alerts()
            if alert.alert_type in self.OUTAGE_ENTITY_TYPES
        ]
        if not outages:
            return
        counted: Dict[Tuple[str, str], str] = {}
        for alert in outages:
            entity_type = self.OUTAGE_ENTITY_TYPES[alert.alert_type]
            if entity_type not in scopes:
                continue  # 这一类这一轮没看到，不能断定它仍不可用
            if self.maintenance is not None and self.maintenance.is_suppressed(alert) is not None:
                continue
            _, _, target = (alert.dedup_key or "").partition(":")
            entity_id = target or alert.device_id or alert.link_id or ""
            # 同一对象同时挂两条不可用告警（"不可达"之后又"离线"）只记一次，否则会算出负的不可用
            counted[(entity_type, entity_id)] = alert.title or ""
        for (entity_type, entity_id), title in counted.items():
            self.store.add_downtime(previous, gap, entity_type, entity_id, title)

    def _recently_silenced(self, dedup_key: str) -> bool:
        """同源告警是否在静默生效窗口内被静默过（查询失败按未静默处理，不阻塞通知）。"""
        try:
            silenced_at = self.store.last_silenced_at(dedup_key)
        except Exception:  # noqa: BLE001 - 静默查询失败不能影响采集主链路
            logger.debug("静默窗口查询失败", exc_info=True)
            return False
        if silenced_at is None:
            return False
        return (time.time() - silenced_at) < SILENCE_ECHO_WINDOW_S

    def _prune_topology_snapshots(self) -> None:
        """拓扑快照只保留最近 ``TOPOLOGY_SNAPSHOT_KEEP`` 行（启动时和定期清理各做一次）。"""
        try:
            removed = self.store.prune_topology_snapshots(TOPOLOGY_SNAPSHOT_KEEP)
        except Exception:  # noqa: BLE001 - 清理失败不影响采集主链路
            logger.exception("清理拓扑快照失败")
            return
        if removed:
            logger.info(
                "清理冗余拓扑快照 %d 条（保留最近 %d 行）", removed, TOPOLOGY_SNAPSHOT_KEEP
            )

    def _persist_detection(self, outcome: DetectionOutcome) -> List[Dict[str, Any]]:
        """持久化新告警与恢复事件（active 去重由引擎+store 保证）。

        返回本轮成功落库的恢复行（``store.resolve_alert`` 的返回 dict，含
        ``id`` / ``clear_reason`` / ``resolved_at``），供 W15 恢复通知使用。
        """
        if outcome.alerts:
            self.store.save_alert_events(outcome.alerts)
        resolved: List[Dict[str, Any]] = []
        for event in outcome.cleared:
            updated = self.store.resolve_alert(
                dedup_key=event.dedup_key,
                observed_at=event.observed_at,
                reason=event.detail,
                stale_source=event.stale_source,
            )
            if updated is None:
                # 例如历史库里没有这条 active（服务重启前已清理），只记录不报错
                logger.debug("恢复事件找不到 active 告警：%s", event.dedup_key)
            elif event.target_gone:
                # 目标已从拓扑移除：只是把挂着的告警收掉，不算“恢复”，不发恢复卡片
                logger.debug("告警已失效（目标不存在），已清除：%s", event.dedup_key)
            else:
                # DB row 的 title 是故障标题（如“主机离线：PC-JX1”）；恢复通知要用
                # 恢复事件标题（如“主机恢复：PC-JX1”），这里附加供 NotifyService 使用。
                row = dict(updated)
                row["recovery_title"] = event.title
                row["recovery_detail"] = event.detail
                label = self._recovery_device_label(event, row)
                if label:
                    row["recovery_device"] = label
                resolved.append(row)
        return resolved

    def _recovery_device_label(
        self, event: Any, row: Dict[str, Any]
    ) -> Optional[str]:
        """恢复卡片上的“设备”名称：优先 hostname，避免展示 NC 内部 UUID。

        DB row 的 device_id 可能是 NC 设备 UUID、也可能是 issue_source 里的人工名，
        因此按「host_down 的 host → 设备 UUID → 已采集 host 名/IP」顺序反查。
        """
        state = self._state
        hosts = state.hosts if state is not None else {}
        devices = state.devices if state is not None else {}
        dedup_key = str(getattr(event, "dedup_key", "") or row.get("dedup_key") or "")
        if dedup_key.startswith("host_down:"):
            host = hosts.get(dedup_key.split(":", 1)[1])
            if host is not None:
                return host.hostname or host.ip or None
        for candidate in (
            getattr(event, "device_id", None),
            row.get("device_id"),
        ):
            if not candidate:
                continue
            text = str(candidate)
            device = devices.get(text)
            if device is not None:
                return device.hostname or device.management_ip or text
            for host in hosts.values():
                if text in (host.id, host.hostname, host.ip):
                    return host.hostname or host.ip or text
        title = str(getattr(event, "title", "") or "")
        for separator in ("：", ":"):
            if separator in title:
                tail = title.rsplit(separator, 1)[1].strip()
                if tail:
                    return tail
        return None

    def _resolve_metrics(self, result: CollectResult) -> List[MetricPoint]:
        """确定本轮指标：真实拓扑 + 仿真指标（始终标注 source=simulator）。"""
        if self.metrics_driver is None:
            return []
        if result.metrics:
            return result.metrics
        if not result.devices:
            return []
        try:
            # 拓扑可能暂时没有链路（PT 刚加载网络时 links 为空），此时行为模型
            # 仍会为每台设备生成 CPU/内存/设备负载指标；端口指标等链路出现后自动补上。
            return self.metrics_driver.generate_metrics(
                result.devices, result.topology, at=result.collected_at
            )
        except Exception:  # noqa: BLE001 - 指标生成失败不影响采集主链路
            logger.exception("指标生成失败，本轮无指标")
            return []

    async def _safe_broadcast(self, message: Dict[str, Any]) -> None:
        assert self._broadcast_fn is not None
        try:
            await self._broadcast_fn(message)
        except Exception:  # noqa: BLE001 - 广播失败不影响采集
            logger.exception("WebSocket 广播失败")

    # ------------------------------------------------------------------ #
    # 数据视图（REST / WebSocket 共用）
    # ------------------------------------------------------------------ #
    @property
    def has_data(self) -> bool:
        return self._state is not None

    @property
    def state(self) -> Optional[PipelineState]:
        return self._state

    @staticmethod
    def _snapshot_network_health(state: PipelineState) -> Optional[Dict[str, Any]]:
        """W3.1：对外网络健康口径始终由当前设备列表自算（与 /api/devices 自洽）。

        即使驱动透传的 NC 汇总字段缺失/矛盾，API 也保证
        ``device_healthy + device_unhealthy == device_total`` 且
        ``health_percentage`` 为数值；NC 原始值保留在 ``nc_*`` 字段中。
        """
        if state.network_health is None and not state.devices:
            return None
        health = NetworkHealth.compute_from_devices(
            list(state.devices.values()),
            source=state.source,
            nc_health=state.network_health,
        )
        return health.model_dump(mode="json")

    def snapshot_data(self) -> Dict[str, Any]:
        """当前快照的 JSON 友好结构（WebSocket 推送与 REST 共用，避免两套字段）。"""
        state = self._state
        if state is None:
            return {
                "captured_at": None,
                "captured_at_iso": None,
                "driver": getattr(self.driver, "name", "unknown"),
                "source": None,
                "stale": self._stale,
                "counts": {
                    "devices": 0,
                    "links": 0,
                    "hosts": 0,
                    "issues": 0,
                    "metrics": 0,
                },
                "observed_at": None,
                "observed_at_iso": None,
                "hosts_observed_at": None,
                "hosts_observed_at_iso": None,
                "devices": [],
                "topology": {"nodes": [], "links": [], "source": None, "captured_at": None},
                "hosts": [],
                "issues": [],
                "alerts_version": self.alerts_version,
                "network_health": None,
            }
        return {
            "captured_at": state.captured_at,
            "captured_at_iso": iso_time(state.captured_at),
            # W3 时间基准：observed_at 即本轮宿主机采集时间（与 captured_at 一致，显式命名）
            "observed_at": state.captured_at,
            "observed_at_iso": iso_time(state.captured_at),
            "hosts_observed_at": state.hosts_observed_at,
            "hosts_observed_at_iso": iso_time(state.hosts_observed_at),
            "driver": getattr(self.driver, "name", "unknown"),
            "source": state.source,
            "stale": self._stale,
            "counts": {
                "devices": len(state.devices),
                "links": len(state.links),
                "hosts": len(state.hosts),
                "issues": len(state.issues),
                "metrics": len(self._last_metrics),
            },
            "devices": [device.model_dump(mode="json") for device in state.devices.values()],
            "topology": {
                "source": state.topology.source,
                "captured_at": state.topology.captured_at,
                "nodes": [
                    node.model_dump(mode="json") for node in state.topology.nodes
                ],
                "links": [
                    link.model_dump(mode="json") for link in state.topology.links
                ],
            },
            "hosts": [host.model_dump(mode="json") for host in state.hosts.values()],
            "issues": [issue.model_dump(mode="json") for issue in state.issues.values()],
            "network_health": self._snapshot_network_health(state),
            "alerts_version": self.alerts_version,
        }

    def status(self) -> Dict[str, Any]:
        """服务/采集状态（GET /api/health 用）。"""
        state = self._state
        status: Dict[str, Any] = {
            "status": "ok",  # 本服务自身健康状态
            "driver": getattr(self.driver, "name", "unknown"),
            "metrics_source": self.metrics_driver.name if self.metrics_driver else None,
            "dataset_source": state.source if state else None,
            "stale": self._stale,
            "polls": self._polls,
            "collect_errors": self._collect_errors,
            "consecutive_failures": self._consecutive_failures,
            "poll_interval": self.settings.poll_interval,
            "last_poll_at": iso_time(self._last_poll_at),
            "last_success_at": iso_time(self._last_success_at),
            "last_error": self._last_error,
            "hosts_observed_at": iso_time(
                state.hosts_observed_at if state else None
            ),
            "detection": self._detection_status(),
            "counts": {
                "devices": len(state.devices) if state else 0,
                "links": len(state.links) if state else 0,
                "hosts": len(state.hosts) if state else 0,
                "issues": len(state.issues) if state else 0,
                "metrics_last_poll": len(self._last_metrics),
            },
            "captured_at": iso_time(state.captured_at) if state else None,
            "last_cleared_summary": (
                self._last_cleared_summary["summary"]
                if self._last_cleared_summary
                else None
            ),
            "scene_version": (
                self.scene.current_version() if getattr(self, "scene", None) else None
            ),
        }
        driver_status = getattr(self.driver, "status", None)
        if callable(driver_status):
            try:
                status["driver_status"] = driver_status()
            except Exception:  # noqa: BLE001
                logger.debug("driver.status() 失败", exc_info=True)
        return status

    def _detection_status(self) -> Dict[str, Any]:
        """检测引擎与告警生命周期统计（/api/health 观测用）。"""
        catalog: List[Dict[str, Any]] = []
        try:
            catalog = self.detector.rule_catalog()
        except Exception:  # noqa: BLE001
            logger.debug("rule_catalog() 失败", exc_info=True)
        alert_states: Dict[str, int] = {}
        try:
            alert_states = self.store.alert_stats()
        except Exception:  # noqa: BLE001
            logger.debug("alert_stats() 失败", exc_info=True)
        return {
            "engine": self.detection_engine_name,
            "rules": [item.get("rule_id") for item in catalog],
            "alert_states": alert_states,
            # 防抖：连续 confirm_rounds 轮异常才告警；pending_confirm 是还在累计的候选数
            "confirm_rounds": self.detector.config.confirm_rounds,
            "pending_confirm": len(self._pending_confirm),
            # 采集中断后恢复的宽限剩余轮数：>0 表示本轮新告警要连续 recovery_grace_rounds 轮才生成
            "recovery_grace_rounds_left": self._grace_rounds_left,
            "last_cleared_summary": (
                self._last_cleared_summary["summary"]
                if self._last_cleared_summary
                else None
            ),
        }


# --------------------------------------------------------------------------- #
# 驱动工厂
# --------------------------------------------------------------------------- #
async def build_drivers(settings: Settings) -> Tuple[Driver, Optional[MetricGenerator]]:
    """按配置构造 (数据源驱动, 指标生成器)。

    - ``netcon``（默认）：真 REST 数据；指标由 simulator 行为模型补齐。
    - ``simulator``：全仿真数据（无 PT 环境开发/演示）。
    - ``auto``：启动探测 NC，可用用 netcon，否则回退 simulator（数据仍标 source）。
    """
    driver_name = (settings.driver or "netcon").lower()
    if driver_name not in ("netcon", "simulator", "auto", "snmp"):
        logger.warning("未知 DRIVER=%r，回退为 netcon", settings.driver)
        driver_name = "netcon"

    if driver_name == "snmp":
        # W10：SNMP 真实设备驱动（指标即真实采集，不需要 simulator 补指标）
        from app.collectors.snmp import SnmpDriver

        return SnmpDriver(settings), None

    if driver_name == "simulator":
        sim = SimulatorDriver(settings)
        return sim, (sim if settings.simulate_metrics else None)

    netcon = NetconDriver(settings)
    if driver_name == "auto":
        reachable = await netcon.probe()
        if not reachable:
            logger.warning("DRIVER=auto 且 NC 不可用，回退到 simulator 驱动（数据 source=simulator）")
            await netcon.close()
            sim = SimulatorDriver(settings)
            return sim, (sim if settings.simulate_metrics else None)

    metrics_driver: Optional[MetricGenerator] = SimulatorDriver(settings) if settings.simulate_metrics else None
    return netcon, metrics_driver
