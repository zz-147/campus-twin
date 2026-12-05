# -*- coding: utf-8 -*-
"""真实运维 · 维护窗口：校验 / 周期推算 / 告警命中 / REST 标注（不依赖 PT）。"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.maintenance import (
    MaintenanceService,
    WindowError,
    active_span,
    next_span,
    scope_matches,
    validate_window,
)
from app.models import Alert
from app.store import Store

T0 = 1793340000.0  # 2026-10-30 06:00:00 UTC
HOUR = 3600.0
DAY = 24 * HOUR


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "ops.db"), driver="simulator", poll_interval=3600.0,
        log_level="WARNING", nc_timeout=0.5, inspection_ai_summary=False,
    )


def window(**overrides: Any) -> Dict[str, Any]:
    values = {"name": "核心割接", "scope": "all", "starts_at": T0, "ends_at": T0 + 2 * HOUR,
              "repeat_mode": "none", "enabled": True, "note": ""}
    values.update(overrides)
    return values


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def test_validate_window_rejects_bad_input():
    with pytest.raises(WindowError) as excinfo:
        validate_window(window(name="  "))
    assert "名称" in excinfo.value.message
    with pytest.raises(WindowError):
        validate_window(window(ends_at=T0))
    with pytest.raises(WindowError):
        validate_window(window(starts_at="not-a-time"))
    with pytest.raises(WindowError):
        validate_window(window(scope={"device_ids": []}))
    with pytest.raises(WindowError):
        validate_window(window(scope="everywhere"))
    with pytest.raises(WindowError):
        validate_window(window(repeat_mode="hourly"))
    with pytest.raises(WindowError):
        # 每天重复但单次 25 小时
        validate_window({"name": "x", "scope": "all", "starts_at": T0, "ends_at": T0 + 25 * HOUR,
                         "repeat_mode": "daily"})
    assert WindowError("x").status == 422


def test_validate_window_normalizes():
    clean = validate_window({
        "name": " 核心割接 ", "scope": {"device_ids": [" d1 ", "d1", ""], "host_ids": ["h1"]},
        "starts_at": "2026-12-05T02:00:00+08:00", "ends_at": 1796407200.0 + HOUR,
        "repeat_mode": "DAILY", "enabled": "false", "note": " 换板卡 ",
    })
    assert clean["name"] == "核心割接"
    assert clean["scope"] == {"device_ids": ["d1"], "host_ids": ["h1"]}
    assert clean["starts_at"] == 1796407200.0  # 2026-12-04T18:00:00Z
    assert clean["repeat_mode"] == "daily"
    assert clean["enabled"] is False
    assert clean["note"] == "换板卡"


# --------------------------------------------------------------------------- #
# 周期推算
# --------------------------------------------------------------------------- #
def test_active_span_for_one_off_daily_weekly():
    once = window()
    assert active_span(once, T0 - 1) is None
    assert active_span(once, T0) == (T0, T0 + 2 * HOUR)
    assert active_span(once, T0 + 2 * HOUR - 1) == (T0, T0 + 2 * HOUR)
    assert active_span(once, T0 + 2 * HOUR) is None

    daily = window(repeat_mode="daily")
    assert active_span(daily, T0 - 1) is None
    assert active_span(daily, T0 + 3 * DAY + HOUR) == (T0 + 3 * DAY, T0 + 3 * DAY + 2 * HOUR)
    assert active_span(daily, T0 + 3 * DAY + 3 * HOUR) is None

    weekly = window(repeat_mode="weekly")
    assert active_span(weekly, T0 + 6 * DAY + HOUR) is None  # 第 6 天不算
    assert active_span(weekly, T0 + 7 * DAY + HOUR) == (T0 + 7 * DAY, T0 + 7 * DAY + 2 * HOUR)
    assert active_span(weekly, T0 + 8 * DAY + HOUR) is None


def test_next_span_points_to_current_or_upcoming():
    once = window()
    assert next_span(once, T0 - 10) == (T0, T0 + 2 * HOUR)
    assert next_span(once, T0 + HOUR) == (T0, T0 + 2 * HOUR)
    assert next_span(once, T0 + DAY) is None  # 一次性窗口过期后没有"下一次"
    daily = window(repeat_mode="daily")
    assert next_span(daily, T0 + 5 * HOUR) == (T0 + DAY, T0 + DAY + 2 * HOUR)
    assert next_span(daily, T0 + DAY + HOUR) == (T0 + DAY, T0 + DAY + 2 * HOUR)


# --------------------------------------------------------------------------- #
# 告警命中
# --------------------------------------------------------------------------- #
def test_scope_matches_by_id_dedup_key_or_title():
    alert = Alert(alert_type="host_down", severity="critical", title="主机离线：PC-LIB-01",
                  dedup_key="host_down:h-uuid-1", device_id="SW-CORE")
    assert scope_matches({"all": True}, alert.model_dump())
    assert scope_matches({"device_ids": ["SW-CORE"]}, alert.model_dump())
    assert scope_matches({"host_ids": ["h-uuid-1"]}, alert.model_dump())
    assert scope_matches({"host_ids": ["PC-LIB-01"]}, alert.model_dump())  # 标题里的对象名
    assert not scope_matches({"device_ids": ["SW-OTHER"]}, alert.model_dump())
    assert not scope_matches({"link_ids": ["l9"]}, alert.model_dump())


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
def test_service_suppresses_only_active_windows(tmp_path):
    store = Store(str(tmp_path / "ops.db"))
    store.init_db()
    now = time.time()
    service = MaintenanceService(store)
    other = MaintenanceService(store, clock=lambda: now + 5 * HOUR)  # 窗口已结束的视角

    saved = service.save_window({
        "name": "SW-CORE 割接", "scope": {"device_ids": ["SW-CORE"]},
        "starts_at": now - 60, "ends_at": now + 4 * HOUR,
    }, operator="zsj")
    assert saved["active_now"] is True
    assert saved["current_span"] == [now - 60, now + 4 * HOUR]
    assert saved["operator"] == "zsj"

    alert = Alert(alert_type="host_down", severity="critical", title="主机离线：PC-1",
                  dedup_key="host_down:h1", device_id="SW-CORE").model_dump()
    unrelated = Alert(alert_type="link_down", severity="warning", title="链路 down：l1",
                      dedup_key="link_down:l1", device_id="SW-OTHER").model_dump()

    hit = service.is_suppressed(alert)
    assert hit is not None and hit["name"] == "SW-CORE 割接"
    assert service.is_suppressed(unrelated) is None
    assert other.is_suppressed(alert) is None  # 窗口结束后不再抑制
    # 接受 Alert 模型对象
    assert service.is_suppressed(Alert(**{k: v for k, v in alert.items()})) is not None

    assert service.annotate([dict(alert), dict(unrelated), "not-a-dict"]) == 1
    rows = [dict(alert), dict(unrelated)]
    service.annotate(rows)
    assert rows[0]["maintenance"] is True and rows[0]["maintenance_window"] == "SW-CORE 割接"
    assert "maintenance" not in rows[1]

    # 停用后立即失效
    disabled = service.save_window({
        "name": "SW-CORE 割接", "scope": {"device_ids": ["SW-CORE"]},
        "starts_at": now - 60, "ends_at": now + 4 * HOUR, "enabled": False,
    }, saved["id"])
    assert disabled["enabled"] is False and disabled["active_now"] is False
    assert service.is_suppressed(alert) is None
    assert len(store.load_windows()) == 1

    assert service.delete_window(saved["id"], operator="zsj") is True
    with pytest.raises(WindowError) as excinfo:
        service.delete_window(saved["id"])
    assert excinfo.value.status == 404
    with pytest.raises(WindowError):
        service.save_window(window(), 999)
    actions = [row["action"] for row in store.load_audit()]
    assert set(actions) == {"maintenance.save", "maintenance.update", "maintenance.delete"}


def test_suppressed_keys_maps_dedup_key_to_window(tmp_path):
    """展示层 / 告警展示版本号都看这个映射：窗口到点、增删之后结果会变。"""
    store = Store(str(tmp_path / "ops.db"))
    store.init_db()
    now = time.time()
    clock = {"now": now}
    service = MaintenanceService(store, clock=lambda: clock["now"])
    saved = service.save_window({
        "name": "SW-CORE 割接", "scope": {"device_ids": ["SW-CORE"]},
        "starts_at": now - 60, "ends_at": now + 3600,
    })

    hit = Alert(alert_type="host_down", severity="critical", title="主机离线：PC-1",
                dedup_key="host_down:h1", device_id="SW-CORE")
    miss = Alert(alert_type="link_down", severity="warning", title="链路 down：l1",
                 dedup_key="link_down:l1", device_id="SW-OTHER")
    expected = {"host_down:h1": "SW-CORE 割接"}
    assert service.suppressed_keys([hit, miss]) == expected
    # dict 形态、没有 dedup_key 的条目、非告警对象都兼容
    assert service.suppressed_keys([hit.model_dump(), {"device_id": "SW-CORE"}, None, "x"]) == expected
    assert service.suppressed_keys([]) == {}

    clock["now"] = now + 2 * HOUR  # 窗口结束：告警还在，但不再命中
    assert service.suppressed_keys([hit]) == {}

    clock["now"] = now
    service.delete_window(saved["id"])
    assert service.suppressed_keys([hit]) == {}


# --------------------------------------------------------------------------- #
# REST：维护窗口 CRUD + /api/alerts 标注
# --------------------------------------------------------------------------- #
def test_maintenance_api_and_alert_annotation(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        now = time.time()
        resp = client.post("/api/maintenance-windows", json={
            "name": "核心割接", "scope": {"device_ids": ["SW-CORE"]},
            "starts_at": now - 60, "ends_at": now + 3600,
        }, headers={"X-Operator": "zsj"})
        assert resp.status_code == 200
        window_id = resp.json()["id"]
        assert resp.json()["active_now"] is True
        assert resp.json()["repeat_label"] == "不重复"

        bad = client.post("/api/maintenance-windows", json={
            "name": "x", "starts_at": now, "ends_at": now,
        })
        assert bad.status_code == 422 and "晚于" in bad.json()["detail"]
        rejected = client.get("/api/audit", params={"action": "maintenance.save"}).json()["items"][0]
        assert rejected["result"] == "rejected"

        store = app.state.store
        store.save_alert_events([
            Alert(alert_type="host_down", severity="critical", title="主机离线：PC-LIB-01",
                  dedup_key="host_down:h9", device_id="SW-CORE", observed_at=now),
            Alert(alert_type="link_down", severity="warning", title="链路 down：l7",
                  dedup_key="link_down:l7", device_id="SW-OTHER", observed_at=now),
        ])
        by_key = {
            row["dedup_key"]: row
            for row in client.get("/api/alerts", params={"state": "active"}).json()["alerts"]
        }
        assert by_key["host_down:h9"]["maintenance"] is True
        assert by_key["host_down:h9"]["maintenance_window"] == "核心割接"
        assert "maintenance" not in by_key["link_down:l7"]

        resp = client.put("/api/maintenance-windows/{}".format(window_id), json={
            "name": "全网巡检", "scope": "all", "starts_at": now - 60, "ends_at": now + 3600,
            "repeat_mode": "daily",
        })
        assert resp.json()["scope"] == {"all": True}
        assert resp.json()["repeat_label"] == "每天"
        listed = client.get("/api/maintenance-windows").json()
        assert listed["count"] == 1 and listed["active"] == 1
        assert listed["repeat_labels"]["weekly"] == "每周"

        assert client.delete("/api/maintenance-windows/{}".format(window_id)).json() == {
            "deleted": True, "id": window_id,
        }
        assert client.delete("/api/maintenance-windows/{}".format(window_id)).status_code == 404
        by_key = {
            row["dedup_key"]: row
            for row in client.get("/api/alerts", params={"state": "active"}).json()["alerts"]
        }
        assert all("maintenance" not in row for row in by_key.values())
