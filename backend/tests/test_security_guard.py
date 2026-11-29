# -*- coding: utf-8 -*-
"""状态变更门禁测试：Origin 白名单 403 + 可选 API_TOKEN 401。

关键验收场景：
1. 跨站浏览器请求（恶意页面伪造 POST/DELETE）→ 403，无论是否带 token；
2. 白名单来源 / 无 Origin（同机 CLI、服务间调用）→ 放行（进入业务校验，如 400/404）；
3. GET 只读请求不设门禁（任意来源均可读）；
4. 配置 API_TOKEN 后，所有状态变更请求必须携带正确的 X-API-Token。
"""
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        db_path=str(tmp_path / "test.db"),
        driver="simulator",
        poll_interval=3600.0,
        simulate_metrics=True,
        log_level="WARNING",
        nc_timeout=0.5,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_foreign_origin_write_rejected(tmp_path):
    """恶意跨站来源的状态变更请求一律 403，且在业务校验之前。"""
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        resp = client.post(
            "/api/notify/config",
            json={},
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 403
        assert "白名单" in resp.json()["detail"]

        resp = client.delete(
            "/api/alerts/1",
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 403


def test_whitelisted_origin_write_passes_guard(tmp_path):
    """白名单来源（前端 5173 / Agent 8100）放行，进入业务校验（空配置 400）。"""
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        for origin in (
            "http://127.0.0.1:5173",
            "http://localhost:8100",
        ):
            resp = client.post(
                "/api/notify/config",
                json={},
                headers={"Origin": origin},
            )
            assert resp.status_code == 400, (origin, resp.text)
            assert "至少" in resp.json()["detail"]


def test_no_origin_write_passes_guard(tmp_path):
    """同机 CLI / 服务间调用（无 Origin 头）放行。"""
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        resp = client.post("/api/notify/config", json={})
        assert resp.status_code == 400
        assert "至少" in resp.json()["detail"]


def test_read_requests_not_gated(tmp_path):
    """GET 只读请求不设门禁（任意来源可读；跨站读由 CORS 白名单限制响应可达）。"""
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        resp = client.get("/api/health", headers={"Origin": "http://evil.example.com"})
        assert resp.status_code == 200


def test_api_token_required_when_configured(tmp_path):
    """API_TOKEN 非空时：缺头/错头 401，正确 token 放行。"""
    app = create_app(make_settings(tmp_path, api_token="secret-token-123"))
    with TestClient(app) as client:
        # 缺 token
        resp = client.post("/api/notify/config", json={})
        assert resp.status_code == 401
        assert "X-API-Token" in resp.json()["detail"]

        # 错 token
        resp = client.post(
            "/api/notify/config",
            json={},
            headers={"X-API-Token": "wrong"},
        )
        assert resp.status_code == 401

        # 正确 token（无 Origin，模拟服务间调用）
        resp = client.post(
            "/api/notify/config",
            json={},
            headers={"X-API-Token": "secret-token-123"},
        )
        assert resp.status_code == 400  # 过了门禁，进入业务校验

        # 白名单来源 + 正确 token
        resp = client.post(
            "/api/notify/config",
            json={},
            headers={"Origin": "http://127.0.0.1:5173", "X-API-Token": "secret-token-123"},
        )
        assert resp.status_code == 400

        # 跨站来源即使带正确 token 也 403（Origin 门禁优先）
        resp = client.post(
            "/api/notify/config",
            json={},
            headers={"Origin": "http://evil.example.com", "X-API-Token": "secret-token-123"},
        )
        assert resp.status_code == 403


def test_api_token_not_required_by_default(tmp_path):
    """默认（API_TOKEN 为空）不要求 token——开发/演示模式不变。"""
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        resp = client.post("/api/notify/config", json={})
        assert resp.status_code == 400  # 业务校验错误，而非 401
