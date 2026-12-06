# -*- coding: utf-8 -*-
"""指标阈值检测（W3 检测引擎的状态型规则之外，补一层数值型规则）。

设计
====
- 规则声明为 ``metric:threshold:severity``（如 ``if_utilization_pct:85:warning``），
  由 ``METRIC_ALERT_RULES`` 覆盖；空串 = 关闭。
- 同一 ``device_id + metric + interface`` 连续 ``confirm_rounds`` 轮超阈值才生成
  active 告警（与状态规则的 alert_confirm_rounds 独立），避免瞬时毛刺刷屏。
- 指标回落到阈值以下即恢复（cleared），恢复事件走 pipeline 的统一聚合。
- dedup_key = ``metric_high:<device_id>:<metric>:<interface or ->``，
  与状态规则共用告警生命周期（去重 / 静默 / 软删除 / 导出）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from app.detection.rules import ClearedEvent
from app.models import Alert, MetricPoint

logger = logging.getLogger("campus_twin.detection.metrics")


@dataclass(frozen=True)
class MetricRule:
    """一条指标阈值规则。"""

    metric: str
    threshold: float
    severity: str = "warning"


def parse_metric_rules(entries: Iterable[str]) -> List[MetricRule]:
    """解析 ``metric:threshold[:severity]`` 列表；非法项跳过并记日志。"""
    rules: List[MetricRule] = []
    for raw in entries:
        text = str(raw or "").strip()
        if not text:
            continue
        parts = text.split(":")
        if len(parts) < 2:
            logger.warning("指标告警规则格式错误（应为 metric:threshold[:severity]）：%s", text)
            continue
        metric = parts[0].strip()
        try:
            threshold = float(parts[1])
        except ValueError:
            logger.warning("指标告警规则阈值不是数字：%s", text)
            continue
        severity = (parts[2].strip().lower() if len(parts) > 2 else "warning")
        if severity not in ("critical", "warning", "info"):
            severity = "warning"
        rules.append(MetricRule(metric=metric, threshold=threshold, severity=severity))
    return rules


def metric_dedup_key(point: MetricPoint) -> str:
    """指标告警的去重键（设备 + 指标 + 端口）。"""
    return "metric_high:{}:{}:{}".format(
        point.device_id, point.metric, point.interface or "-"
    )


class MetricThresholdDetector:
    """有状态（跨轮防抖计数）的指标阈值检测器，由 pipeline 单例持有。"""

    def __init__(
        self,
        rules: Optional[Sequence[MetricRule]] = None,
        confirm_rounds: int = 3,
    ) -> None:
        self.rules = list(rules or [])
        self.confirm_rounds = max(1, int(confirm_rounds))
        # dedup_key -> 连续超阈值轮数（本轮不超阈值时移除）
        self._streaks: Dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.rules)

    def evaluate(
        self,
        points: Sequence[MetricPoint],
        active_alerts: Iterable[Alert] = (),
    ) -> Tuple[List[Alert], List[ClearedEvent]]:
        """对一轮指标点执行阈值规则，返回 ``(新告警, 恢复事件)``。"""
        if not self.rules or not points:
            return [], []

        rules_by_metric = {rule.metric: rule for rule in self.rules}
        active_keys = {
            alert.dedup_key
            for alert in active_alerts
            if alert.state == "active" and alert.alert_type == "metric_high"
        }
        # 本轮每个 (key, metric) 的最新值：同一 key 多接口时按接口分开算，key 已含接口
        breached: Dict[str, Tuple[MetricRule, MetricPoint]] = {}
        for point in points:
            rule = rules_by_metric.get(point.metric)
            if rule is None:
                continue
            if float(point.value) < rule.threshold:
                continue
            key = metric_dedup_key(point)
            # 同一 key 取本轮最大值（指标点每轮一个，这里只是防御重复上报）
            previous = breached.get(key)
            if previous is None or point.value > previous[1].value:
                breached[key] = (rule, point)

        alerts: List[Alert] = []
        cleared: List[ClearedEvent] = []
        observed_at = float(max(point.ts for point in points) or 0.0)

        # 1) 超阈值的：累计连续轮次，达到门槛且尚未 active 才生成告警
        for key, (rule, point) in breached.items():
            streak = self._streaks.get(key, 0) + 1
            self._streaks[key] = streak
            if streak < self.confirm_rounds or key in active_keys:
                continue
            label = point.interface or point.device_id
            alerts.append(
                Alert(
                    alert_type="metric_high",
                    severity=rule.severity,
                    title="指标超阈值：{} {} {}%".format(
                        label, point.metric, _fmt(point.value)
                    ),
                    detail="{} 的 {} 已连续 {} 轮高于阈值 {}%（当前 {}%，来源：{}）".format(
                        point.device_id,
                        point.metric,
                        streak,
                        _fmt(rule.threshold),
                        _fmt(point.value),
                        point.source,
                    ),
                    dedup_key=key,
                    device_id=point.device_id,
                    observed_at=observed_at or point.ts,
                    state="active",
                    source=point.source,
                )
            )

        # 2) 回落/消失的：清计数；已 active 的发恢复事件
        for key, streak in list(self._streaks.items()):
            if key in breached:
                continue
            self._streaks.pop(key, None)
            if key not in active_keys:
                continue
            metric = key.split(":")[2] if key.count(":") >= 3 else ""
            device_id = key.split(":")[1] if key.count(":") >= 2 else ""
            cleared.append(
                ClearedEvent(
                    dedup_key=key,
                    alert_type="metric_high",
                    title="指标恢复正常：{} {}".format(device_id, metric),
                    detail="指标已回落到阈值以下（第 {} 轮检测）".format(streak),
                    observed_at=observed_at,
                    device_id=device_id,
                )
            )
        return alerts, cleared


def _fmt(value: float) -> str:
    """数值展示：整数省略小数，其余保留一位。"""
    number = float(value)
    return str(int(number)) if number.is_integer() else "{:.1f}".format(number)
