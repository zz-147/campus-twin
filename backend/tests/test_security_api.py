# -*- coding: utf-8 -*-
"""安全事件 API：概览 / 资产确认 / 演练注入 / 鉴权。"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "db_path": str(tmp_path / "security-api.db"),
        "driver": "simulator",
        "poll_interval": 3600.0,
        "simulate_metrics": False,
        "log_level": "WARNING",
        "nc_timeout": 0.5,
        "auth_required": False,
    }
    values.update(overrides)
    return Settings(**values)


def test_security_overview_and_assets(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        overview = client.get("/api/security/overview").json()
        assert overview["enabled"] is True
        assert overview["assets"]["total"] > 0
        assert overview["assets"]["known"] == overview["assets"]["total"]
        assert overview["alerts"]["count"] == 0
        assert overview["notes"]

        assets = client.get("/api/security/assets").json()
        assert assets["count"] > 0
        assert assets["items"][0]["status"] == "known"


def test_confirm_asset_and_audit(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        assets = client.get("/api/security/assets").json()["items"]
        mac = assets[0]["mac"]

        response = client.post(
            "/api/security/assets/{}/confirm".format(mac),
            headers={"X-Operator": "pytest"},
        )
        assert response.status_code == 200
        assert response.json()["asset"]["status"] == "known"

        audit = client.get("/api/audit", params={"action": "security.asset_confirm"}).json()
        assert audit["count"] == 1
        assert audit["items"][0]["operator"] == "pytest"


def test_confirm_unknown_asset_returns_404(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post("/api/security/assets/00DE.ADBE.EF01/confirm")
        assert response.status_code == 404


def test_simulation_injection_and_overview(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        arp = client.post(
            "/api/debug/security/arp-spoof",
            json={"host_ip": "10.0.20.10", "fake_mac": "00DE.ADBE.EF01", "seconds": 60},
            headers={"X-Operator": "pytest"},
        )
        assert arp.status_code == 200
        assert arp.json()["event"]["kind"] == "arp_spoof"

        ddos = client.post(
            "/api/debug/security/ddos",
            json={"device": "SW-CORE-A-3650", "interface": "GigabitEthernet1/0/1"},
            headers={"X-Operator": "pytest"},
        )
        assert ddos.status_code == 200
        assert ddos.json()["event"]["kind"] == "ddos"

        overview = client.get("/api/security/overview").json()
        kinds = {event["kind"] for event in overview["simulated"]}
        assert kinds == {"arp_spoof", "ddos"}

        reset = client.post("/api/debug/security/reset")
        assert reset.status_code == 200
        assert reset.json()["cleared"] == 2
        assert client.get("/api/security/overview").json()["simulated"] == []


def test_simulation_disabled_returns_403(tmp_path):
    app = create_app(make_settings(tmp_path, security_simulation_enabled=False))
    with TestClient(app) as client:
        response = client.post(
            "/api/debug/security/arp-spoof",
            json={"host_ip": "10.0.20.10", "fake_mac": "00DE.ADBE.EF01"},
        )
        assert response.status_code == 403


def test_security_write_requires_login_when_auth_enabled(tmp_path):
    app = create_app(make_settings(tmp_path, auth_required=True))
    with TestClient(app) as client:
        response = client.post(
            "/api/debug/security/arp-spoof",
            json={"host_ip": "10.0.20.10", "fake_mac": "00DE.ADBE.EF01"},
        )
        assert response.status_code == 401
