# -*- coding: utf-8 -*-
"""登录与用户管理接口（/api/auth/*、/api/users*）。

与 api_ops.py 一样用 APIRouter 承载，服务实例在 ``app.state.auth``。写门禁是应用级
中间件（main.py 的 state_change_guard），这两个路径是例外，例外与原因：

- ``POST /api/auth/login``：登录本身就是要换凭据的，门禁里放行；失败与成功都写审计；
- ``POST /api/auth/change-password``：只读账号也要能改自己的密码，端点内自行要求
  会话令牌（服务令牌 / 匿名一律 401），任何角色都可以；
- 其余 ``/api/users*`` 写操作走门禁：只接受登录会话且角色是 admin（服务令牌
  不允许改账号——改账号必须是有登录态的人在页面上做）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request

from app.auth import AuthError, AuthService
from app.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    UserCreateRequest,
    UserPasswordResetRequest,
    UserUpdateRequest,
)

router = APIRouter(tags=["auth"])


def _auth(request: Request) -> AuthService:
    service = getattr(request.app.state, "auth", None)
    if service is None:  # lifespan 还没跑（直接调用端点函数的测试）
        raise HTTPException(status_code=503, detail="认证服务尚未启动")
    return service


def _session(request: Request) -> Dict[str, Any]:
    """当前会话；没有 / 过期 / 不是登录会话一律 401（改密码只认登录会话）。"""
    session = _auth(request).session_from_header(request.headers.get("authorization", ""))
    if session is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return session


def _require_admin(request: Request) -> Dict[str, Any]:
    session = _session(request)
    if session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="该操作需要管理员账号")
    return session


@router.post("/api/auth/login")
async def login(request: Request, body: LoginRequest) -> Dict[str, Any]:
    """用户名 / 口令换会话令牌；失败与成功都留审计。"""
    auth = _auth(request)
    username = str(body.username or "").strip()
    try:
        user = auth.authenticate(username, body.password)
        session = auth.issue_session(user)
    except AuthError as exc:
        request.app.state.store.add_audit(
            "anonymous", "auth.login_failed", "auth:{}".format(username[:64]),
            {"reason": str(getattr(exc, "message", exc))[:120]}, result="rejected",
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    request.app.state.store.add_audit(
        username, "auth.login", "auth", {"role": session["role"]},
    )
    return session


@router.get("/api/auth/me")
async def me(request: Request) -> Dict[str, Any]:
    """当前登录身份；没带 / 带了无效会话令牌时返回 ``authenticated: false``（不报错）。"""
    session = _auth(request).session_from_header(request.headers.get("authorization", ""))
    if session is None:
        return {"authenticated": False, "role_label": "未登录（只读）"}
    return {"authenticated": True, **session}


@router.post("/api/auth/change-password")
async def change_password(request: Request, body: ChangePasswordRequest) -> Dict[str, Any]:
    """自己改自己的密码；旧会话令牌全部失效，需要重新登录。"""
    auth = _auth(request)
    session = _session(request)
    username = str(session.get("username") or "")
    try:
        auth.change_password(username, body.old_password, body.new_password)
    except AuthError as exc:
        request.app.state.store.add_audit(
            username, "auth.password.change", "auth", {"reason": exc.message}, result="rejected",
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    request.app.state.store.add_audit(username, "auth.password.change", "auth", {})
    return {"ok": True, "note": "密码已修改，旧会话已全部失效，请用新密码重新登录"}


@router.get("/api/users")
async def list_users(request: Request) -> Dict[str, Any]:
    """账号清单（管理员；含角色 / 停用状态，不含口令）。"""
    session = _require_admin(request)
    auth = _auth(request)
    return {
        "count": len(auth.list_users()),
        "current": session.get("username"),
        "users": auth.list_users(),
        "role_labels": {"admin": "管理员", "operator": "值班员", "viewer": "只读"},
    }


@router.post("/api/users")
async def create_user(request: Request, body: UserCreateRequest) -> Dict[str, Any]:
    session = _require_admin(request)
    auth = _auth(request)
    operator = str(session.get("username") or "")
    try:
        user = auth.create_user(operator, body.username, body.password, body.role, body.display_name)
    except AuthError as exc:
        request.app.state.store.add_audit(
            operator, "user.create", "user:{}".format(body.username[:64]),
            {"reason": exc.message}, result="rejected",
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    request.app.state.store.add_audit(
        operator, "user.create", "user:{}".format(user["username"]),
        {"role": user["role"]},
    )
    return user


@router.put("/api/users/{username}")
async def update_user(request: Request, username: str, body: UserUpdateRequest) -> Dict[str, Any]:
    session = _require_admin(request)
    auth = _auth(request)
    operator = str(session.get("username") or "")
    try:
        user = auth.update_user(
            operator, username, role=body.role, display_name=body.display_name, disabled=body.disabled,
        )
    except AuthError as exc:
        request.app.state.store.add_audit(
            operator, "user.update", "user:{}".format(username[:64]),
            {"reason": exc.message}, result="rejected",
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    request.app.state.store.add_audit(
        operator, "user.update", "user:{}".format(user["username"]),
        {"role": user["role"], "disabled": user["disabled"]},
    )
    return user


@router.post("/api/users/{username}/password")
async def reset_password(
    request: Request, username: str, body: UserPasswordResetRequest
) -> Dict[str, Any]:
    """管理员重置口令：被重置账号的旧会话立即失效。"""
    session = _require_admin(request)
    auth = _auth(request)
    operator = str(session.get("username") or "")
    try:
        auth.reset_password(operator, username, body.new_password)
    except AuthError as exc:
        request.app.state.store.add_audit(
            operator, "auth.password.reset", "user:{}".format(username[:64]),
            {"reason": exc.message}, result="rejected",
        )
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    request.app.state.store.add_audit(
        operator, "auth.password.reset", "user:{}".format(username), {},
    )
    return {"ok": True, "username": username, "note": "口令已重置，该账号的旧会话已全部失效"}
