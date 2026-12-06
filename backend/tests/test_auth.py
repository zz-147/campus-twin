# -*- coding: utf-8 -*-
"""登录与角色：seed 管理员 / 登录限速 / 会话与改密 / 用户管理 / 角色门禁 / 服务令牌。

本文件的用例显式传 ``auth_required=True``（conftest 默认给测试关掉门禁），
专门验证门禁本身；其余测试文件保持旧行为（匿名写放行）。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from app.auth import (
    AuthError,
    AuthService,
    hash_password,
    issue_token,
    read_token,
    verify_password,
)
from app.config import Settings
from app.main import create_app
from app.store import Store


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: Dict[str, Any] = {
        "db_path": str(tmp_path / "auth.db"), "driver": "simulator", "poll_interval": 3600.0,
        "log_level": "WARNING", "nc_timeout": 0.5, "inspection_ai_summary": False,
        "simulate_metrics": False,
        # 本文件的用例就是验证门禁：显式打开（conftest 默认给测试关掉）
        "auth_required": True,
        "admin_initial_username": "admin", "admin_initial_password": "admin-pass-123",
        "session_ttl_hours": 12.0,
    }
    values.update(overrides)
    return Settings(**values)


def make_app(tmp_path: Path, **overrides: Any):
    app = create_app(make_settings(tmp_path, **overrides))
    with TestClient(app) as client:
        yield client


def login(client: TestClient, username: str = "admin", password: str = "admin-pass-123") -> Dict[str, Any]:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def bearer(token: str) -> Dict[str, str]:
    return {"Authorization": "Bearer {}".format(token)}


def audit_rows(client: TestClient, action: str = None, headers: Dict[str, str] = None) -> list:
    """读审计日志（接口要求登录会话或服务令牌，调用方按身份传 headers）。"""
    params = {"limit": 50}
    if action:
        params["action"] = action
    response = client.get("/api/audit", params=params, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_health_does_not_leak_session_secret(tmp_path: Path):
    """回归：/api/health 无鉴权，不能把 meta 里的会话签名密钥带出去。

    拿到 auth_secret 即可伪造任意用户（含 admin）的 HMAC 会话。
    """
    for client in make_app(tmp_path):
        response = client.get("/api/health")
        assert response.status_code == 200
        assert "auth_secret" not in response.text
        assert "auth_secret" not in response.json()["db"]["meta"]


def test_audit_requires_login(tmp_path: Path):
    """审计日志含操作人与操作详情：匿名 401，登录后（含只读角色）可看。"""
    for client in make_app(tmp_path):
        assert client.get("/api/audit").status_code == 401
        assert client.get("/api/audit/export.csv").status_code == 401

        admin = login(client)
        admin_headers = bearer(admin["token"])
        assert client.get("/api/audit", headers=admin_headers).status_code == 200

        created = client.post(
            "/api/users",
            headers=admin_headers,
            json={"username": "viewer1", "password": "viewer-pass-1", "role": "viewer"},
        )
        assert created.status_code == 200, created.text
        viewer = login(client, "viewer1", "viewer-pass-1")
        viewer_headers = bearer(viewer["token"])
        assert client.get("/api/audit", headers=viewer_headers).status_code == 200
        assert client.get("/api/audit/export.csv", headers=viewer_headers).status_code == 200


def test_audit_allows_service_token(tmp_path: Path):
    """服务令牌（MCP / CLI）仍可读审计：审计是排障依据，不该只限浏览器。"""
    for client in make_app(tmp_path, api_token="svc-token-123"):
        assert client.get("/api/audit").status_code == 401
        response = client.get("/api/audit", headers={"X-API-Token": "svc-token-123"})
        assert response.status_code == 200, response.text


# --------------------------------------------------------------------------- #
# 纯函数：口令哈希 / 令牌
# --------------------------------------------------------------------------- #
def test_password_hash_roundtrip():
    stored = hash_password("s3cret-pass")
    assert stored.startswith("pbkdf2_sha256$") and "s3cret" not in stored
    assert verify_password("s3cret-pass", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("s3cret-pass", "garbage")


def test_token_signature_and_expiry():
    secret = "unit-secret"
    payload = {"username": "admin", "role": "admin", "version": 0, "exp": time.time() + 600}
    token = issue_token(payload, secret)
    assert read_token(token, secret)["username"] == "admin"
    assert read_token(token, "other-secret") is None          # 签名不对
    assert read_token(token + "x", secret) is None             # 篡改
    expired = issue_token({"username": "admin", "exp": time.time() - 1}, secret)
    assert read_token(expired, secret) is None                 # 过期


def test_auth_error_carries_status():
    assert AuthError("bad", status=401).status == 401


# --------------------------------------------------------------------------- #
# seed 与登录
# --------------------------------------------------------------------------- #
def test_admin_seeded_on_first_start(tmp_path: Path):
    store = Store(str(tmp_path / "seed.db"))
    store.init_db()
    auth = AuthService(store, make_settings(tmp_path))
    assert auth.ensure_admin() is True            # 第一次：建号
    assert auth.ensure_admin() is False           # 已有账号：不重复建
    users = auth.list_users()
    assert len(users) == 1 and users[0]["username"] == "admin"
    assert users[0]["role"] == "admin" and users[0]["role_label"] == "管理员"


def test_login_success_failure_and_audit(tmp_path: Path):
    for client in make_app(tmp_path):
        session = login(client)
        assert session["role"] == "admin" and session["role_label"] == "管理员"
        assert session["token"] and session["expires_at"] > time.time()

        me = client.get("/api/auth/me", headers=bearer(session["token"])).json()
        assert me["authenticated"] is True and me["username"] == "admin"
        assert client.get("/api/auth/me").json()["authenticated"] is False  # 匿名

        bad = client.post("/api/auth/login", json={"username": "admin", "password": "nope"})
        assert bad.status_code == 401
        assert bad.json()["detail"] == "用户名或密码不正确"  # 不区分用户名 / 密码错误

        actions = [row["action"] for row in audit_rows(client, headers=bearer(session["token"]))]
        assert "auth.login" in actions and "auth.login_failed" in actions
        failed = next(
            row for row in audit_rows(client, headers=bearer(session["token"]))
            if row["action"] == "auth.login_failed"
        )
        assert failed["result"] == "rejected" and failed["operator"] == "anonymous"


def test_login_throttled_after_repeated_failures(tmp_path: Path):
    for client in make_app(tmp_path):
        for _ in range(4):
            assert client.post(
                "/api/auth/login", json={"username": "admin", "password": "wrong"}
            ).status_code == 401
        ok = login(client)  # 成功会清零计数
        for _ in range(4):
            assert client.post(
                "/api/auth/login", json={"username": "admin", "password": "wrong"}
            ).status_code == 401
        assert login(client)["token"]
        for _ in range(5):
            client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        limited = client.post("/api/auth/login", json={"username": "admin", "password": "admin-pass-123"})
        assert limited.status_code == 429
        assert "再试" in limited.json()["detail"]


# --------------------------------------------------------------------------- #
# 写门禁与角色
# --------------------------------------------------------------------------- #
def _create_incident(client: TestClient, extra_headers: Dict[str, str] = None) -> Any:
    return client.post(
        "/api/incidents",
        json={"title": "演练：图书馆 3 楼断网", "severity": "warning"},
        headers=extra_headers or {},
    )


def test_write_requires_login_and_identity_comes_from_session(tmp_path: Path):
    for client in make_app(tmp_path):
        blocked = _create_incident(client)
        assert blocked.status_code == 401
        assert blocked.json()["detail"] == "请先登录后再执行写操作"

        session = login(client)
        headers = bearer(session["token"])
        denied = [
            row for row in audit_rows(client, headers=headers)
            if row["action"] == "access.unauthorized"
        ]
        assert denied and denied[0]["result"] == "rejected"
        assert denied[0]["operator"] == "anonymous"

        # 会话身份说了算：头里自报别人也会被改写成登录用户
        response = _create_incident(client, {"X-Operator": "someone-else", **headers})
        assert response.status_code == 200, response.text
        created = next(
            row for row in audit_rows(client, headers=headers)
            if row["action"] == "incident.create"
        )
        assert created["operator"] == "admin"


def test_viewer_role_cannot_write_but_can_change_own_password(tmp_path: Path):
    for client in make_app(tmp_path):
        admin = login(client)
        created = client.post("/api/users", json={
            "username": "watcher", "password": "viewer-pass", "role": "viewer", "display_name": "访客",
        }, headers=bearer(admin["token"]))
        assert created.status_code == 200, created.text

        viewer = login(client, "watcher", "viewer-pass")
        assert viewer["role_label"] == "只读"
        assert client.get("/api/devices", headers=bearer(viewer["token"])).status_code == 200
        blocked = _create_incident(client, bearer(viewer["token"]))
        assert blocked.status_code == 403
        assert blocked.json()["detail"] == "只读账号没有写权限，请联系管理员调整角色"

        # 只读账号也能改自己的密码；改完旧会话立即失效
        changed = client.post("/api/auth/change-password", json={
            "old_password": "viewer-pass", "new_password": "viewer-pass-2",
        }, headers=bearer(viewer["token"]))
        assert changed.status_code == 200
        assert client.get(
            "/api/auth/me", headers=bearer(viewer["token"])
        ).json()["authenticated"] is False
        assert login(client, "watcher", "viewer-pass-2")["token"]


def test_operator_can_write_but_not_manage_users(tmp_path: Path):
    for client in make_app(tmp_path):
        admin = login(client)
        client.post("/api/users", json={
            "username": "zhangsan", "password": "operator-pass", "role": "operator",
            "display_name": "张三",
        }, headers=bearer(admin["token"]))
        duty = login(client, "zhangsan", "operator-pass")
        assert duty["role_label"] == "值班员"

        ok = _create_incident(client, bearer(duty["token"]))
        assert ok.status_code == 200
        created = next(
            row for row in audit_rows(client, headers=bearer(duty["token"]))
            if row["action"] == "incident.create"
        )
        assert created["operator"] == "zhangsan"

        listing = client.get("/api/users", headers=bearer(duty["token"]))
        assert listing.status_code == 403
        assert listing.json()["detail"] == "该操作需要管理员账号"
        writing = client.post("/api/users", json={
            "username": "intruder", "password": "whatever", "role": "admin",
        }, headers=bearer(duty["token"]))
        assert writing.status_code == 403
        assert writing.json()["detail"] == "该操作需要管理员账号"


def test_service_token_keeps_working_but_cannot_manage_users(tmp_path: Path):
    for client in make_app(tmp_path, api_token="svc-token-123"):
        # Agent / CLI：服务令牌 + X-Operator 自报身份（现状不变）
        ok = _create_incident(client, {"X-API-Token": "svc-token-123", "X-Operator": "agent"})
        assert ok.status_code == 200, ok.text
        created = next(
            row for row in audit_rows(client, headers={"X-API-Token": "svc-token-123"})
            if row["action"] == "incident.create"
        )
        assert created["operator"] == "agent"

        bad = _create_incident(client, {"X-API-Token": "wrong"})
        assert bad.status_code == 401
        assert bad.json()["detail"] == "缺少或错误的 X-API-Token"

        users = client.post("/api/users", json={
            "username": "svc-user", "password": "whatever", "role": "admin",
        }, headers={"X-API-Token": "svc-token-123"})
        assert users.status_code == 403
        assert users.json()["detail"] == "用户管理只能由管理员账号在页面上操作"

        # 服务身份要进 HTTP 头与审计，必须 ASCII（否则头无法安全编码）。
        # HTTP 头按字节发送：这里模拟一个 ISO-8859-1 的 é，Starlette 解出来后非 ASCII。
        non_ascii = _create_incident(
            client, [("X-API-Token", "svc-token-123"), (b"X-Operator", b"ops-\xe9")]
        )
        assert non_ascii.status_code == 400
        assert "ASCII" in non_ascii.json()["detail"]


def test_disabled_user_loses_session_and_cannot_login(tmp_path: Path):
    for client in make_app(tmp_path):
        admin = login(client)
        client.post("/api/users", json={
            "username": "leaver", "password": "leaver-pass", "role": "operator",
        }, headers=bearer(admin["token"]))
        leaver = login(client, "leaver", "leaver-pass")
        assert _create_incident(client, bearer(leaver["token"])).status_code == 200

        updated = client.put("/api/users/leaver", json={"disabled": True}, headers=bearer(admin["token"]))
        assert updated.status_code == 200 and updated.json()["disabled"] is True
        assert client.get(
            "/api/auth/me", headers=bearer(leaver["token"])
        ).json()["authenticated"] is False  # 旧会话立即失效
        assert _create_incident(client, bearer(leaver["token"])).status_code == 401
        blocked = client.post("/api/auth/login", json={"username": "leaver", "password": "leaver-pass"})
        assert blocked.status_code == 403
        assert "停用" in blocked.json()["detail"]


def test_admin_user_management_rules(tmp_path: Path):
    for client in make_app(tmp_path):
        admin = login(client)
        # 用户名必须 ASCII
        bad_name = client.post("/api/users", json={
            "username": "张三", "password": "whatever-1", "role": "operator",
        }, headers=bearer(admin["token"]))
        assert bad_name.status_code == 422
        assert "ASCII" in bad_name.json()["detail"]
        # 弱口令 / 重名
        assert client.post("/api/users", json={
            "username": "ops1", "password": "123", "role": "operator",
        }, headers=bearer(admin["token"])).status_code == 422
        assert client.post("/api/users", json={
            "username": "ops1", "password": "whatever-1", "role": "operator",
        }, headers=bearer(admin["token"])).status_code == 200
        assert client.post("/api/users", json={
            "username": "ops1", "password": "whatever-2", "role": "operator",
        }, headers=bearer(admin["token"])).status_code == 409

        # 不能停用自己
        assert client.put(
            "/api/users/admin", json={"disabled": True}, headers=bearer(admin["token"])
        ).status_code == 422

        # 重置口令：目标账号旧会话失效，审计留痕
        ops_session = login(client, "ops1", "whatever-1")
        reset = client.post(
            "/api/users/ops1/password", json={"new_password": "brand-new-pass"},
            headers=bearer(admin["token"]),
        )
        assert reset.status_code == 200
        assert client.get(
            "/api/auth/me", headers=bearer(ops_session["token"])
        ).json()["authenticated"] is False
        assert login(client, "ops1", "brand-new-pass")["token"]
        reset_rows = [
            row for row in audit_rows(client, headers=bearer(admin["token"]))
            if row["action"] == "auth.password.reset"
        ]
        assert reset_rows and reset_rows[0]["operator"] == "admin"


def test_change_password_rules(tmp_path: Path):
    for client in make_app(tmp_path):
        admin = login(client)
        headers = bearer(admin["token"])
        wrong_old = client.post("/api/auth/change-password", json={
            "old_password": "not-my-password", "new_password": "new-pass-123",
        }, headers=headers)
        assert wrong_old.status_code == 401
        too_short = client.post("/api/auth/change-password", json={
            "old_password": "admin-pass-123", "new_password": "123",
        }, headers=headers)
        assert too_short.status_code == 422
        same_as_name = client.post("/api/auth/change-password", json={
            "old_password": "admin-pass-123", "new_password": "admin",
        }, headers=headers)
        assert same_as_name.status_code == 422

        ok = client.post("/api/auth/change-password", json={
            "old_password": "admin-pass-123", "new_password": "brand-new-pass",
        }, headers=headers)
        assert ok.status_code == 200
        assert client.get("/api/auth/me", headers=headers).json()["authenticated"] is False
        assert login(client, "admin", "brand-new-pass")["token"]


def test_legacy_mode_allows_anonymous_writes_with_header_operator(tmp_path: Path):
    """AUTH_REQUIRED=false（本机开发 / 已有自动化）：写请求匿名放行，操作人取 X-Operator。"""
    for client in make_app(tmp_path, auth_required=False):
        ok = _create_incident(client, {"X-Operator": "ops-console"})
        assert ok.status_code == 200
        created = next(row for row in audit_rows(client) if row["action"] == "incident.create")
        assert created["operator"] == "ops-console"


def test_read_like_post_is_not_gated(tmp_path: Path):
    """/api/path-trace 是只读语义但用 POST：不登录也能用（不判 401/403）。"""
    for client in make_app(tmp_path):
        response = client.post("/api/path-trace", json={"source_ip": "192.168.20.10", "dest_ip": "192.168.50.10"})
        assert response.status_code not in (401, 403)
