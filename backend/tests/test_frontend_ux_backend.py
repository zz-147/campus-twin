# -*- coding: utf-8 -*-
"""前端 UX 的后端支撑测试：告警 CSV 导出、巡检历史、快照告警版本号。

对应 ui-ux-pro-max 优化轮的三项后端能力：
1. GET /api/alerts/export.csv —— 告警中心"导出 CSV"按钮的数据源（带 BOM）；
2. 快照 alerts_version —— 前端据此跳过无谓的告警面板重绘（P3 性能）；
3. 巡检历史 —— 最近 10 份报告落盘 + 列表/取回端点（前端历史对比）。
"""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.config import Settings
from app.inspection import InspectionService
from app.main import create_app
from app.models import Alert
from app.store import Store
from app.notify import NotifyService
from tests.helpers import run_async


# --------------------------------------------------------------------------- #
# B：告警 CSV 导出
# --------------------------------------------------------------------------- #
class TestAlertsCsvExport:
    def test_csv_endpoint(self, tmp_path):
        app = create_app(Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            simulate_metrics=True,
            log_level="WARNING",
            nc_timeout=0.5,
        ))
        with TestClient(app) as client:
            # 种两条告警进 store（走 TestClient 启动后的真实 store）
            store = app.state.store
            now = time.time()
            store.save_alert_events([
                Alert(alert_type="host_down", severity="critical", title="主机离线：PC-1",
                      dedup_key="host_down:h1", created_at=now, observed_at=now,
                      detail="PC-1 ping 失败"),
                Alert(alert_type="link_up", severity="info", title="链路恢复",
                      dedup_key="link_up:l1", created_at=now, observed_at=now),
            ])
            resp = client.get("/api/alerts/export.csv")
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/csv")
            assert "attachment" in resp.headers.get("content-disposition", "")
            body = resp.content.decode("utf-8-sig")  # 去 BOM
            lines = body.strip().splitlines()
            assert lines[0].startswith("id,告警类型,级别")
            assert any("主机离线：PC-1" in line for line in lines[1:])

    def test_csv_state_filter(self, tmp_path):
        app = create_app(Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            simulate_metrics=True,
            log_level="WARNING",
            nc_timeout=0.5,
        ))
        with TestClient(app) as client:
            store = app.state.store
            now = time.time()
            store.save_alert_events([
                Alert(alert_type="host_down", severity="critical", title="离线",
                      dedup_key="host_down:h1", created_at=now, observed_at=now),
            ])
            resp = client.get("/api/alerts/export.csv?state=cleared")
            rows = resp.content.decode("utf-8-sig").strip().splitlines()
            assert len(rows) == 1  # 只有表头

    def test_csv_detail_newlines_flattened(self, tmp_path):
        app = create_app(Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            simulate_metrics=True,
            log_level="WARNING",
            nc_timeout=0.5,
        ))
        with TestClient(app) as client:
            store = app.state.store
            now = time.time()
            store.save_alert_events([
                Alert(alert_type="host_down", severity="critical", title="t",
                      dedup_key="host_down:h1", created_at=now, observed_at=now,
                      detail="第一行\n第二行"),
            ])
            body = client.get("/api/alerts/export.csv").content.decode("utf-8-sig")
            detail_line = next(line for line in body.splitlines() if "第一行" in line)
            assert "第二行" in detail_line, "换行应压平在同一行内（CSV 行完整性）"


# --------------------------------------------------------------------------- #
# A：巡检历史
# --------------------------------------------------------------------------- #
class _StubPipeline:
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
            "detection": {"alert_states": {"active": 0, "cleared": 0, "info": 0}},
            "driver_status": {"reachable": True, "endpoint_errors": {}},
            "stale": False,
            "polls": 1,
            "collect_errors": 0,
            "consecutive_failures": 0,
        }


class TestInspectionHistory:
    def _service(self, tmp_path):
        store = Store(str(tmp_path / "campus.db"))
        store.init_db()
        settings = Settings(db_path=str(tmp_path / "campus.db"))
        return InspectionService(store, settings, None, _StubPipeline())

    def test_history_keeps_last_ten(self, tmp_path):
        service = self._service(tmp_path)
        for index in range(12):
            run_async(service.run_once(trigger="manual"))
        assert len(service.history) == 10
        meta = service.history_meta()
        assert len(meta) == 10
        # 最新在前
        assert meta[0]["generated_at"] >= meta[-1]["generated_at"]
        assert meta[0]["trigger"] == "manual"
        assert meta[0]["devices"]["total"] == 1

    def test_history_persists_across_restart(self, tmp_path):
        service = self._service(tmp_path)
        run_async(service.run_once(trigger="manual"))
        # 模拟重启：新实例重新从磁盘加载
        service2 = self._service(tmp_path)
        service2._load_history()  # 与 _load_latest 同款：构造后显式恢复
        assert len(service2.history) == 1
        assert service2.history_meta()[0]["trigger"] == "manual"

    def test_history_endpoint(self, tmp_path):
        app = create_app(Settings(
            db_path=str(tmp_path / "campus.db"),
            driver="simulator",
            poll_interval=3600.0,
            simulate_metrics=True,
            log_level="WARNING",
            nc_timeout=0.5,
        ))
        with TestClient(app) as client:
            from app.inspection import InspectionService

            store = Store(str(tmp_path / "hx.db"))
            store.init_db()
            service = InspectionService(store, Settings(db_path=str(tmp_path / "hx.db")),
                                        None, _StubPipeline())
            run_async(service.run_once(trigger="manual"))
            app.state.inspection = service

            resp = client.get("/api/inspection/history")
            assert resp.status_code == 200
            body = resp.json()
            assert body["count"] == 1
            generated_at = body["reports"][0]["generated_at"]

            resp = client.get("/api/inspection/report", params={"generated_at": generated_at})
            assert resp.status_code == 200
            assert resp.json()["report"]["trigger"] == "manual"

            resp = client.get("/api/inspection/report", params={"generated_at": "1.5"})
            assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# C：快照告警版本号
# --------------------------------------------------------------------------- #
class TestAlertsVersion:
    def test_version_increments_on_fault_and_recovers(self, tmp_path):
        from app.pipeline import CollectorPipeline
        from app.notify import NotifyService
        from tests.helpers import ScriptedDriver, make_host, make_result

        settings = Settings(
            db_path=str(tmp_path / "v.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
            log_level="WARNING",
            nc_timeout=0.5,
            alert_confirm_rounds=1,
            notify_enabled=False,
        )
        store = Store(settings.db_path)
        store.init_db()
        healthy = make_result(hosts=[make_host("h1", hostname="PC-1", ping_status="SUCCESS")])
        fault = make_result(hosts=[make_host("h1", hostname="PC-1", ping_status="FAILURE")])
        driver = ScriptedDriver([healthy, fault, healthy])
        pipeline = CollectorPipeline(settings=settings, store=store, driver=driver,
                                     metrics_driver=None, notify=NotifyService(settings))
        run_async(pipeline.poll_once())  # healthy
        version_before = pipeline.alerts_version
        run_async(pipeline.poll_once())  # fault → 新告警
        assert pipeline.alerts_version == version_before + 1
        run_async(pipeline.poll_once())  # healthy → 恢复
        assert pipeline.alerts_version == version_before + 2

    def test_version_in_snapshot(self, tmp_path):
        from app.pipeline import CollectorPipeline
        from tests.helpers import ScriptedDriver, make_host, make_result

        settings = Settings(
            db_path=str(tmp_path / "v2.db"),
            driver="netcon",
            poll_interval=3600.0,
            simulate_metrics=False,
            log_level="WARNING",
            nc_timeout=0.5,
            alert_confirm_rounds=1,
            notify_enabled=False,
        )
        store = Store(settings.db_path)
        store.init_db()
        healthy = make_result(hosts=[make_host("h1", hostname="PC-1", ping_status="SUCCESS")])
        pipeline = CollectorPipeline(settings=settings, store=store,
                                     driver=ScriptedDriver([healthy]), metrics_driver=None,
                                     notify=NotifyService(settings))
        run_async(pipeline.poll_once())
        assert pipeline.snapshot_data()["alerts_version"] == 0  # 无变化不递增
