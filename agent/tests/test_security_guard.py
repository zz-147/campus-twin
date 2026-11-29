# -*- coding: utf-8 -*-
"""Agent 状态变更门禁测试：Origin 白名单 403 + 可选 API_TOKEN 401。

关键验收场景：
1. 跨站来源的 POST /api/chat（消耗 LLM token）与 action confirm/cancel（设备级
   操作）→ 403，防止恶意页面借用户浏览器伪造请求（CSRF）；
2. 白名单来源（前端 5173 / 8100）与无 Origin（同机 CLI）放行；
3. GET 只读不设门禁；
4. AGENT_API_TOKEN（回退 API_TOKEN）非空时要求 X-API-Token。
"""
from typing import Any, Dict

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import AgentSettings

BASE_ENV: Dict[str, str] = {
    "LLM_PROVIDER": "mock",
    "AGENT_DATA_SOURCE": "fixture",
    "BACKEND_BASE_URL": "http://127.0.0.1:1",
}


def _settings(tmp_path: Any, **overrides: str) -> AgentSettings:
    return AgentSettings.from_env(
        env={
            **BASE_ENV,
            "AGENT_DB_PATH": str(tmp_path / "guard.db"),
            "AGENT_GRAPH_DB_PATH": str(tmp_path / "guard-graph.db"),
            **overrides,
        }
    )


def test_foreign_origin_post_rejected(tmp_path):
    """跨站来源的聊天与 action 确认一律 403。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 403
        assert "白名单" in resp.json()["detail"]

        resp = client.post(
            "/api/actions/nonexistent/confirm",
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 403


def test_whitelisted_origin_passes_guard(tmp_path):
    """白名单来源放行（进入业务逻辑，mock provider 正常应答）。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert resp.status_code == 200

        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"Origin": "http://localhost:8100"},
        )
        assert resp.status_code == 200


def test_no_origin_passes_guard(tmp_path):
    """同机 CLI / 服务间调用（无 Origin 头）放行。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        resp = client.post("/api/chat", json={"question": "你好"})
        assert resp.status_code == 200


def test_read_requests_not_gated(tmp_path):
    """GET 只读请求不设门禁。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        resp = client.get("/api/health", headers={"Origin": "http://evil.example.com"})
        assert resp.status_code == 200


def test_api_token_required_when_configured(tmp_path):
    """AGENT_API_TOKEN 非空时：缺头/错头 401，正确 token 放行。"""
    with TestClient(create_app(_settings(tmp_path, AGENT_API_TOKEN="tok-123"))) as client:
        resp = client.post("/api/chat", json={"question": "你好"})
        assert resp.status_code == 401
        assert "X-API-Token" in resp.json()["detail"]

        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"X-API-Token": "wrong"},
        )
        assert resp.status_code == 401

        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"X-API-Token": "tok-123"},
        )
        assert resp.status_code == 200


def test_api_token_fallback_to_backend_env(tmp_path):
    """未设 AGENT_API_TOKEN 时回退读 API_TOKEN（与后端共用一个环境变量）。"""
    with TestClient(create_app(_settings(tmp_path, API_TOKEN="shared-tok"))) as client:
        resp = client.post("/api/chat", json={"question": "你好"})
        assert resp.status_code == 401

        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"X-API-Token": "shared-tok"},
        )
        assert resp.status_code == 200


def test_agent_cors_origins_env_override(tmp_path):
    """AGENT_CORS_ORIGINS 覆盖默认白名单（部署到其他来源的前端时用）。"""
    with TestClient(
        create_app(_settings(tmp_path, AGENT_CORS_ORIGINS="http://192.168.1.10:5173"))
    ) as client:
        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"Origin": "http://192.168.1.10:5173"},
        )
        assert resp.status_code == 200

        # 默认白名单来源被覆盖后不再放行
        resp = client.post(
            "/api/chat",
            json={"question": "你好"},
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert resp.status_code == 403
