# -*- coding: utf-8 -*-
"""告警趋势查询 + 智能巡检报告：store 统计、报告聚合、REST 端点、通知卡片。"""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.config import Settings
from app.inspection import InspectionService
from app.main import create_app
from app.models import Alert
from app.store import Store
from tests.helpers import run_async


# --------------------------------------------------------------------------- #
# store 统计
# --------------------------------------------------------------------------- #
def test_alert_trend_buckets(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    now = time.time()
    from app.models import Alert

    # 最近 1 小时 2 条，2 小时前 1 条，10 小时前 1 条
    for offset, dedup in ((now - 60, "a"), (now - 120, "b"), (now - 7200, "c"), (now - 36000, "d")):
        store.save_alert_events(
            [Alert(alert_type="device_offline", severity="critical", title="t",
                   dedup_key=dedup, created_at=offset, observed_at=offset)]
        )
    trend = store.alert_trend(hours=24.0, points=24)
    assert len(trend["points"]) == 24
    assert trend["total"] == 4
    # 每桶宽 1 小时：最近 1 小时那一桶有 2 条
    assert max(item["count"] for item in trend["points"]) == 2
    assert sum(item["count"] for item in trend["points"]) == 4

    trend6 = store.alert_trend(hours=6.0, points=12)
    assert trend6["total"] == 3  # 10 小时前那条不在窗口内


def test_alert_counts_and_flaps(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    from app.models import Alert

    now = time.time()
    alerts = []
    for index in range(3):
        alerts.append(Alert(alert_type="device_unreachable", severity="warning", title="t",
                            dedup_key="device_unreachable:dev1", created_at=now - index * 10))
    alerts.append(Alert(alert_type="host_down", severity="critical", title="t",
                        dedup_key="host_down:h1", created_at=now - 30))
    store.save_alert_events(alerts)
    counts = store.alert_counts(hours=1.0)
    assert counts == {"device_unreachable": 3, "host_down": 1}
    flaps = store.alert_flaps(hours=1.0, top=3)
    assert flaps[0] == {"dedup_key": "device_unreachable:dev1", "title": "t", "count": 3}


def test_alert_flaps_title_comes_from_latest_row(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    now = time.time()
    # 同一条告警出现三次，主机名中途被纠正：标题要取最新一行
    store.save_alert_events([
        Alert(alert_type="device_unreachable", severity="critical", title="设备不可达：SW-OLD",
              dedup_key="device_unreachable:sw-a", created_at=now - 300, observed_at=now - 300),
        Alert(alert_type="device_unreachable", severity="critical", title="设备不可达：SW-A",
              dedup_key="device_unreachable:sw-a", created_at=now - 200, observed_at=now - 200),
        Alert(alert_type="device_unreachable", severity="critical", title="设备不可达：SW-A",
              dedup_key="device_unreachable:sw-a", created_at=now - 100, observed_at=now - 100),
    ])
    flaps = store.alert_flaps(hours=1.0, top=3)
    assert flaps == [{"dedup_key": "device_unreachable:sw-a", "title": "设备不可达：SW-A", "count": 3}]


def test_inspection_lists_only_repeated_alerts_as_flapping(tmp_path):
    """“抖动”= 同一条告警 24 小时内反复出现；只出现过一次的是普通告警，不该被说成抖动。"""
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    now = time.time()
    store.save_alert_events([
        Alert(alert_type="host_down", severity="critical", title="主机离线：PC-1",
              dedup_key="host_down:h1", created_at=now - 50, observed_at=now - 50),
    ])
    service = InspectionService(store, Settings(db_path=str(tmp_path / "campus.db")), None, StubPipeline())
    report = run_async(service.run_once(trigger="schedule"))
    assert report["alerts"]["top_flaps"] == []
    assert not any("抖动最多" in line for line in report["summary"])

    # 另一条告警反复出现 2 次：列出来，用标题而不是内部键
    for offset in (40, 30):
        store.save_alert_events([
            Alert(alert_type="device_unreachable", severity="warning", title="设备不可达：SW-A",
                  dedup_key="device_unreachable:sw-a", created_at=now - offset, observed_at=now - offset),
        ])
    report = run_async(service.run_once(trigger="schedule"))
    assert [item["dedup_key"] for item in report["alerts"]["top_flaps"]] == ["device_unreachable:sw-a"]
    line = next(item for item in report["summary"] if item.startswith("抖动最多"))
    assert "设备不可达：SW-A×2" in line
    assert "device_unreachable:" not in line and "host_down" not in line


# --------------------------------------------------------------------------- #
# 巡检报告
# --------------------------------------------------------------------------- #
class StubPipeline:
    """pipeline 的最小替身：status()/state 只给巡检需要的字段。"""

    name = "stub"

    def __init__(self):
        from app.models import Device, Host

        self.state = type(
            "State",
            (),
            {
                "devices": {"d1": Device(id="d1", hostname="SW-1", reachability="Reachable",
                                         management_ip="10.0.0.1", source="netcon")},
                "hosts": {"h1": Host(id="h1", hostname="PC-1", ping_status="SUCCESS",
                                     ip="10.0.20.10", source="netcon")},
                "issues": {},
            },
        )()

    def status(self):
        return {
            "counts": {"devices": 1, "links": 2, "hosts": 1, "issues": 0},
            "detection": {"alert_states": {"active": 0, "cleared": 2, "info": 1}},
            "driver_status": {"reachable": True, "endpoint_errors": {}},
            "stale": False,
            "polls": 100,
            "collect_errors": 2,
            "consecutive_failures": 0,
        }


class NotifyRecorder:
    def __init__(self):
        self.reports = []

    def enqueue_report(self, report):
        self.reports.append(report)
        return True


def test_inspection_report_shape_and_persistence(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    recorder = NotifyRecorder()
    settings = Settings(db_path=str(tmp_path / "campus.db"))
    service = InspectionService(store, settings, recorder, StubPipeline())

    async def scenario():
        return await service.run_once(trigger="manual")

    report = run_async(scenario())
    assert report["trigger"] == "manual"
    assert report["devices"] == {"total": 1, "reachable": 1, "unreachable": 0, "links": 2}
    assert report["hosts"] == {"total": 1, "ok": 1, "failed": 0}
    assert report["collection"]["stale"] is False
    assert len(recorder.reports) == 1
    assert any("设备 1 台全部在线" in line for line in report["summary"])
    assert any("主机全部可达" in line for line in report["summary"])
    # 最新报告已落盘，新实例启动时恢复
    assert service.latest is report
    restored = InspectionService(store, settings, recorder, StubPipeline())
    restored._load_latest()
    assert restored.latest is not None and restored.latest["generated_at"] == report["generated_at"]


def test_inspection_report_counts_seeded_alerts(tmp_path):
    store = Store(str(tmp_path / "campus.db"))
    store.init_db()
    store.save_alert_events([Alert(alert_type="host_down", severity="critical",
                                   title="t", dedup_key="host_down:h1")])
    service = InspectionService(store, Settings(db_path=str(tmp_path / "campus.db")), None, StubPipeline())
    report = run_async(service.run_once(trigger="schedule"))
    assert report["trigger"] == "schedule"
    assert report["alerts"]["last24h"] >= 1
    # notify=None 时不推送也不报错
    assert service.last_error is None


def test_notify_report_card_feishu():
    from app.notify import NotifyService

    settings = Settings(notify_enabled=True, notify_webhook_url="http://127.0.0.1:9/webhook",
                        notify_webhook_type="feishu")
    service = NotifyService(settings)
    report = {
        "generated_at": time.time(),
        "trigger": "schedule",
        "devices": {"total": 14, "reachable": 14, "unreachable": 0, "links": 18},
        "hosts": {"total": 15, "ok": 15, "failed": 0},
        "alerts": {"active": 0, "cleared": 620, "last24h": 4, "by_type": {}, "top_flaps": []},
        "issues": {"active": 0, "stale_source": 0},
        "collection": {"stale": False, "polls": 900, "collect_errors": 3, "endpoint_errors": {}},
        "summary": ["设备 14 台全部在线", "24 小时告警 4 条，当前活跃 0 条"],
    }
    payload = service._payload_for_report(report)
    assert payload["msg_type"] == "interactive"
    assert payload["card"]["header"]["template"] == "green"
    assert payload["card"]["header"]["title"]["content"].startswith("【巡检】")
    text = str(payload["card"])
    assert "14/14 台在线" in text and "定时巡检" in text


# --------------------------------------------------------------------------- #
# REST 端点
# --------------------------------------------------------------------------- #
def _make_app(tmp_path, **overrides):
    defaults = dict(db_path=str(tmp_path / "t.db"), driver="simulator",
                    poll_interval=3600.0, simulate_metrics=True,
                    log_level="WARNING", nc_timeout=0.5,
                    inspection_interval_seconds=0)  # 关闭定时，测试只走手动
    defaults.update(overrides)
    return create_app(Settings(**defaults))


def test_inspection_and_trend_endpoints(tmp_path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        # 启动时还没有报告（也没有历史文件）
        body = client.get("/api/inspection").json()
        assert body["available"] is False and body["report"] is None

        # 手动巡检
        result = client.post("/api/inspection/run").json()
        assert result["ok"] is True
        report = result["report"]
        assert report["trigger"] == "manual"
        assert report["devices"]["total"] > 0

        # 之后再查就有报告了
        body = client.get("/api/inspection").json()
        assert body["available"] is True
        assert body["report"]["generated_at"] == report["generated_at"]

        # 趋势端点：simulator 静默运行时 total == 0，但结构完整
        trend = client.get("/api/alerts/trend", params={"hours": 24, "points": 48}).json()
        assert len(trend["points"]) == 48
        assert trend["total"] >= 0
        assert {"t", "count"} <= set(trend["points"][0].keys())

        # 参数越界 → FastAPI 422 校验错误（hours 上限 168，points 下限 6）
        assert client.get("/api/alerts/trend", params={"hours": 9999}).status_code == 422
        assert client.get("/api/alerts/trend", params={"points": 1}).status_code == 422
        ok = client.get("/api/alerts/trend", params={"hours": 168, "points": 6}).json()
        assert len(ok["points"]) == 6


def test_inspection_report_survives_restart(tmp_path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        first = client.post("/api/inspection/run").json()["report"]
    db_dir = tmp_path / "inspection_latest.json"
    assert db_dir.exists()

    # 第二次启动：从文件恢复最新报告
    app2 = _make_app(tmp_path)
    with TestClient(app2) as client:
        body = client.get("/api/inspection").json()
        assert body["available"] is True
        assert body["report"]["generated_at"] == first["generated_at"]


def test_inspection_interval_env(monkeypatch):
    monkeypatch.delenv("INSPECTION_INTERVAL_SECONDS", raising=False)
    assert Settings.from_env().inspection_interval_seconds == 3600
    monkeypatch.setenv("INSPECTION_INTERVAL_SECONDS", "600")
    assert Settings.from_env().inspection_interval_seconds == 600
    monkeypatch.setenv("INSPECTION_INTERVAL_SECONDS", "0")
    assert Settings.from_env().inspection_interval_seconds == 0
