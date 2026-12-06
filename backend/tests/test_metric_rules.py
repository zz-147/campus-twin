# -*- coding: utf-8 -*-
"""指标阈值检测单测：规则解析 / 连续轮次防抖 / 恢复 / 去重。"""
from __future__ import annotations

from app.detection.metrics_rules import (
    MetricRule,
    MetricThresholdDetector,
    metric_dedup_key,
    parse_metric_rules,
)
from app.models import Alert, MetricPoint


def _point(metric: str = "cpu_pct", value: float = 95.0, device_id: str = "d1",
           interface: str | None = None, ts: float = 100.0) -> MetricPoint:
    return MetricPoint(device_id=device_id, metric=metric, value=value,
                       interface=interface, ts=ts, source="simulator")


def test_parse_metric_rules():
    rules = parse_metric_rules([
        "cpu_pct:70:warning",
        "if_utilization_pct:85",
        "mem_pct:60:critical",
        "bad-format",
        "cpu_pct:not-a-number",
        "",
    ])
    assert rules == [
        MetricRule("cpu_pct", 70.0, "warning"),
        MetricRule("if_utilization_pct", 85.0, "warning"),
        MetricRule("mem_pct", 60.0, "critical"),
    ]


def test_requires_confirm_rounds_before_alerting():
    detector = MetricThresholdDetector([MetricRule("cpu_pct", 70.0)], confirm_rounds=3)
    for round_index in range(1, 3):
        alerts, cleared = detector.evaluate([_point(value=95.0)], [])
        assert alerts == [] and cleared == [], round_index
    alerts, cleared = detector.evaluate([_point(value=95.0)], [])
    assert len(alerts) == 1 and cleared == []
    alert = alerts[0]
    assert alert.alert_type == "metric_high"
    assert alert.dedup_key == "metric_high:d1:cpu_pct:-"
    assert alert.severity == "warning"
    assert "95" in alert.title


def test_recovery_emits_cleared_event():
    detector = MetricThresholdDetector([MetricRule("cpu_pct", 70.0)], confirm_rounds=1)
    alerts, _ = detector.evaluate([_point(value=95.0)], [])
    assert len(alerts) == 1
    active = [Alert(alert_type="metric_high", severity="warning", title="x",
                    dedup_key=alerts[0].dedup_key, state="active")]

    alerts, cleared = detector.evaluate([_point(value=20.0)], active)
    assert alerts == []
    assert len(cleared) == 1
    assert cleared[0].dedup_key == "metric_high:d1:cpu_pct:-"


def test_existing_active_alert_is_not_duplicated():
    detector = MetricThresholdDetector([MetricRule("cpu_pct", 70.0)], confirm_rounds=1)
    key = metric_dedup_key(_point())
    active = [Alert(alert_type="metric_high", severity="warning", title="x",
                    dedup_key=key, state="active")]
    alerts, cleared = detector.evaluate([_point(value=95.0)], active)
    assert alerts == [] and cleared == []


def test_below_threshold_does_not_alert():
    detector = MetricThresholdDetector([MetricRule("cpu_pct", 70.0)], confirm_rounds=1)
    alerts, cleared = detector.evaluate([_point(value=50.0)], [])
    assert alerts == [] and cleared == []


def test_interface_metrics_are_separated_by_key():
    detector = MetricThresholdDetector(
        [MetricRule("if_utilization_pct", 85.0)], confirm_rounds=1
    )
    alerts, _ = detector.evaluate(
        [_point(metric="if_utilization_pct", value=90.0, interface="Gi0/1"),
         _point(metric="if_utilization_pct", value=95.0, interface="Gi0/2")],
        [],
    )
    assert {alert.dedup_key for alert in alerts} == {
        "metric_high:d1:if_utilization_pct:Gi0/1",
        "metric_high:d1:if_utilization_pct:Gi0/2",
    }


def test_disabled_when_no_rules():
    detector = MetricThresholdDetector([], confirm_rounds=1)
    assert detector.enabled is False
    assert detector.evaluate([_point(value=100.0)], []) == ([], [])
