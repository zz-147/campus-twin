# -*- coding: utf-8 -*-
"""真实运维 · 巡检逐项化：检查表 + 健康得分（纯函数 + REST 报告形状）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.inspection import CHECK_WEIGHTS, build_checks, score_checks
from app.main import create_app


def healthy() -> Dict[str, Any]:
    """一份"什么都好"的巡检输入。"""
    return {
        "devices_total": 14, "devices_reachable": 14, "unreachable_names": [],
        "hosts_total": 30, "hosts_failed": 0,
        "links_total": 20, "links_down": 0,
        "active_alerts": 0, "active_critical": 0,
        "stale": False, "consecutive_failures": 0, "polls": 1000, "collect_errors": 3,
        "issues_total": 0, "stale_issues": 0, "pending_count": 0,
        "incident_metrics": {"total": 2, "unresolved": 0, "resolved": 2, "sla_breached": 0},
        "failed_changes": 0, "rollback_failed_changes": 0, "active_windows": [],
    }


def statuses(checks) -> Dict[str, str]:
    return {check["id"]: check["status"] for check in checks}


def test_weights_sum_to_one_hundred():
    assert sum(CHECK_WEIGHTS.values()) == 100
    # 两项只做提示、不计分
    assert CHECK_WEIGHTS["maintenance_windows"] == 0 and CHECK_WEIGHTS["pending_devices"] == 0


def test_healthy_network_scores_full_marks():
    checks = build_checks(healthy())
    assert set(statuses(checks)) == set(CHECK_WEIGHTS)
    assert {status for status in statuses(checks).values()} == {"pass"}
    assert score_checks(checks) == {
        "score": 100, "grade": "优", "passed": len(checks), "warned": 0, "failed": 0,
    }
    by_id = {check["id"]: check for check in checks}
    assert by_id["device_reachability"]["detail"] == "14 台设备全部可达"
    assert by_id["collection"]["status_label"] == "通过"


def test_stale_collection_and_rollback_failure_are_hard_failures():
    data = healthy()
    data.update(stale=True, consecutive_failures=7, rollback_failed_changes=1)
    checks = build_checks(data)
    result = statuses(checks)
    assert result["collection"] == "fail"
    assert result["change_failures"] == "fail"
    scoring = score_checks(checks)
    # 采集 10 分 + 变更 5 分全扣 → 85 分，还是"良"
    assert scoring == {"score": 85, "grade": "良", "passed": 8, "warned": 0, "failed": 2}


def test_partial_outages_and_open_incidents_are_warnings():
    data = healthy()
    data.update(
        devices_reachable=12, unreachable_names=["SW-3", "SW-4"],  # 2/14 不可达
        hosts_failed=3,
        active_alerts=4, active_critical=0,
        issues_total=2, stale_issues=1,
        pending_count=1,
        incident_metrics={"unresolved": 2, "sla_breached": 0, "resolved": 0},
        failed_changes=1, rollback_failed_changes=0,
        active_windows=["核心割接"],
    )
    result = statuses(build_checks(data))
    assert result == {
        "device_reachability": "warn", "host_reachability": "warn", "link_status": "pass",
        "active_alerts": "warn", "collection": "pass", "nc_issues": "warn",
        "pending_devices": "warn", "open_incidents": "warn", "change_failures": "warn",
        "maintenance_windows": "warn",
    }
    # 设备 25 + 主机 15 + 告警 20 + NC 5 + 故障单 10 + 变更 5 各得一半
    assert score_checks(build_checks(data))["score"] == 60


def test_critical_alerts_and_sla_breach_fail_hard():
    data = healthy()
    data.update(active_alerts=2, active_critical=1,
                incident_metrics={"unresolved": 3, "sla_breached": 1})
    result = statuses(build_checks(data))
    assert result["active_alerts"] == "fail" and result["open_incidents"] == "fail"
    assert score_checks(build_checks(data))["score"] == 70  # 告警 20 + 故障单 10 全扣 → 中


def test_no_data_is_a_warning_not_a_failure():
    data = healthy()
    data.update(devices_total=0, devices_reachable=0, hosts_total=0, polls=0)
    result = statuses(build_checks(data))
    assert result["device_reachability"] == "warn"
    assert result["host_reachability"] == "pass"  # 没有主机 = 跳过
    assert result["collection"] == "pass"
    data.update(links_down=4)
    assert statuses(build_checks(data))["link_status"] == "fail"


def test_failed_collect_ratio_is_a_warning():
    data = healthy()
    data.update(polls=100, collect_errors=20)
    assert statuses(build_checks(data))["collection"] == "warn"


@pytest.mark.parametrize(
    "score,grade",
    [(100, "优"), (90, "优"), (89, "良"), (75, "良"), (74, "中"), (60, "中"), (59, "差"), (0, "差")],
)
def test_grade_thresholds(score, grade):
    # 一项通过拿 score 分，其余权重全扣 → 精确落在 score
    checks = [
        {"id": "ok", "status": "pass", "weight": score},
        {"id": "bad", "status": "fail", "weight": 100 - score},
    ]
    result = score_checks(checks)
    assert result["score"] == score
    assert result["grade"] == grade
    # 没有任何计分项时给满分而不是除零
    assert score_checks([{"id": "x", "status": "warn", "weight": 0}])["score"] == 100


# --------------------------------------------------------------------------- #
# REST：报告里带检查表与得分
# --------------------------------------------------------------------------- #
def test_report_carries_checks_and_score(tmp_path: Path):
    settings = Settings(
        db_path=str(tmp_path / "ops.db"), driver="simulator", poll_interval=3600.0,
        log_level="WARNING", nc_timeout=0.5, inspection_ai_summary=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        report = client.post("/api/inspection/run").json()["report"]
        assert 0 <= report["score"] <= 100
        assert report["grade"] in {"优", "良", "中", "差"}
        assert [check["id"] for check in report["checks"]] == list(CHECK_WEIGHTS)
        for check in report["checks"]:
            assert check["status"] in {"pass", "warn", "fail"}
            assert check["detail"]
        assert report["summary"][0].startswith("健康得分 {} 分（{}）".format(report["score"], report["grade"]))
        assert report["incidents"]["window_hours"] == 24.0
        assert report["changes"] == {"failed_24h": 0, "rollback_failed": 0}
        assert report["maintenance"] == {"active": []}

        history = client.get("/api/inspection/history").json()["reports"]
        assert history[0]["score"] == report["score"]
        assert history[0]["grade"] == report["grade"]
