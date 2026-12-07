# -*- coding: utf-8 -*-
"""登录与角色：本地账号 + 会话令牌 + 写权限门禁。

身份的两种来源
==============
- **浏览器用户**：``POST /api/auth/login`` 用用户名 / 口令换一个 HMAC 签名的会话令牌
  （``Authorization: Bearer <token>``），令牌自带用户名 / 角色 / 令牌版本 / 过期时间，
  服务端不存会话状态；改密码或停用账号把 ``users.token_version`` +1，该用户已签发的
  令牌立即全部失效；
- **服务调用**（Agent / MCP / CLI）：维持现状——配置了 ``API_TOKEN`` 时带
  ``X-API-Token`` 头，身份取 ``X-Operator`` 头（服务身份必须 ASCII，审计里能对上）。

角色（``users.role``）
=====================
- ``admin``    管理员：全部写操作 + 用户管理（建号 / 改角色 / 停用 / 重置口令）；
- ``operator`` 值班员：告警处置、故障单、维护窗口、变更、巡检等运维写操作；
- ``viewer``   只读：只有 GET（未登录的请求也按只读对待——大屏 / 演示不登录能看）。

用户名一律 ASCII（``^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$``）：它要进 HTTP 头与审计记录；
口令 PBKDF2-HMAC-SHA256 存储，不落明文。首次建库 seed 一个管理员（口令来自
``ADMIN_INITIAL_PASSWORD``，README 提醒登录后立即修改）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, List, Optional

from .config import Settings
from .store import Store

logger = logging.getLogger("campus_twin.auth")

#: 角色 → 界面用语；``operator`` 及以上可以执行运维写操作
ROLE_LABELS: Dict[str, str] = {"admin": "管理员", "operator": "值班员", "viewer": "只读"}
ROLES: tuple = ("admin", "operator", "viewer")
#: 可以执行运维写操作的角色
WRITE_ROLES: tuple = ("admin", "operator")
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
#: 口令最短长度：演示平台从宽，但至少不能是空的
MIN_PASSWORD_LEN = 6
#: PBKDF2 迭代次数（2026 年的本机性能，登录一次 ~几十毫秒）
PBKDF2_ITERATIONS = 60000
TOKEN_ALGO = "HS256-style-HMAC-SHA256"


class AuthError(Exception):
    """登录 / 账号操作不合法；``status`` 是接口层应返回的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- #
# 口令哈希
# --------------------------------------------------------------------------- #
def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    return "pbkdf2_sha256${}${}${}".format(iterations, salt.hex(), digest.hex())


def verify_password(password: str, stored: str) -> bool:
    """校验口令；格式不对（历史脏数据）一律判不匹配，不抛异常。"""
    try:
        algo, iterations, salt_hex, digest_hex = str(stored).split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------- #
# 会话令牌（无状态：payload + HMAC 签名；改密码 / 停用靠 token_version 失效）
# --------------------------------------------------------------------------- #
def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def issue_token(payload: Dict[str, Any], secret: str) -> str:
    body = _b64url_encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return "{}.{}".format(body, signature)


def read_token(token: str, secret: str) -> Optional[Dict[str, Any]]:
    """验签 + 验过期；任何不合法都返回 None（调用方按未登录处理）。"""
    try:
        body, signature = str(token or "").split(".", 1)
    except ValueError:
        return None
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        payload = json.loads(_b64url_decode(body))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) <= time.time():
        return None
    return payload


# --------------------------------------------------------------------------- #
# 登录限速：同一用户名连续失败太快就先锁一会儿（内存态，重启即清；LAN 演示够用）
# --------------------------------------------------------------------------- #
class LoginThrottle:
    def __init__(self, max_failures: int = 5, window_seconds: float = 60.0, clock: Any = time.time) -> None:
        self.max_failures = int(max_failures)
        self.window = float(window_seconds)
        self._clock = clock
        self._failures: Dict[str, List[float]] = {}

    def check(self, username: str) -> None:
        """超过窗口内的失败上限就拒绝登录尝试（429）。"""
        now = float(self._clock())
        recent = [ts for ts in self._failures.get(username, []) if now - ts < self.window]
        self._failures[username] = recent
        if len(recent) >= self.max_failures:
            raise AuthError("失败次数过多，请 {} 秒后再试".format(int(self.window)), status=429)

    def record_failure(self, username: str) -> None:
        self._failures.setdefault(username, []).append(float(self._clock()))

    def reset(self, username: str) -> None:
        self._failures.pop(username, None)


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
class AuthService:
    """账号校验、会话签发 / 校验、用户管理；审计由接口层写。"""

    name = "auth"

    def __init__(self, store: Store, settings: Settings, *, clock: Any = time.time) -> None:
        self.store = store
        self.settings = settings
        self._clock = clock
        self._secret: Optional[str] = None
        self.throttle = LoginThrottle(clock=clock)

    # ---- 签名密钥：第一次用时生成并存 meta，重启不丢（令牌跨重启仍有效）----
    def _signing_secret(self) -> str:
        if self._secret is None:
            stored = self.store.get_meta("auth_secret")
            self._secret = stored if stored else secrets.token_hex(32)
            if not stored:
                self.store.set_meta("auth_secret", self._secret)
        return self._secret

    # ---- 首次建库：表为空才 seed 管理员 ----
    def ensure_admin(self) -> bool:
        if self.store.count_users() > 0:
            return False
        username = str(getattr(self.settings, "admin_initial_username", "admin") or "admin")
        password = str(getattr(self.settings, "admin_initial_password", "") or "")
        self.store.create_user(username, hash_password(password), "admin", "管理员")
        logger.warning(
            "已创建初始管理员账号 %s（口令来自 ADMIN_INITIAL_PASSWORD）——请立即登录修改口令",
            username,
        )
        return True

    # ---- 登录 / 会话 ----
    def authenticate(self, username: str, password: str) -> Dict[str, Any]:
        username = str(username or "").strip()
        self.throttle.check(username)
        user = self.store.get_user(username)
        if user is None or not verify_password(str(password or ""), str(user.get("password_hash") or "")):
            self.throttle.record_failure(username)
            # 用户名与口令错误给出同一个提示，不给枚举账号留口子
            raise AuthError("用户名或密码不正确", status=401)
        if user.get("disabled"):
            raise AuthError("账号已停用，请联系管理员", status=403)
        self.throttle.reset(username)
        return user

    def issue_session(self, user: Dict[str, Any]) -> Dict[str, Any]:
        ttl_hours = float(getattr(self.settings, "session_ttl_hours", 12.0) or 12.0)
        now = float(self._clock())
        expires_at = now + max(0.5, ttl_hours) * 3600.0
        payload = {
            "username": user["username"],
            "role": str(user.get("role") or "viewer"),
            "display_name": str(user.get("display_name") or ""),
            "version": int(user.get("token_version") or 0),
            "exp": expires_at,
        }
        return {
            "token": issue_token(payload, self._signing_secret()),
            "expires_at": expires_at,
            "username": user["username"],
            "role": payload["role"],
            "role_label": ROLE_LABELS.get(payload["role"], payload["role"]),
            "display_name": payload["display_name"],
        }

    def verify_session(self, token: str) -> Optional[Dict[str, Any]]:
        payload = read_token(token, self._signing_secret())
        if payload is None:
            return None
        user = self.store.get_user(str(payload.get("username") or ""))
        if user is None or user.get("disabled"):
            return None
        # 令牌版本对不上 = 改过密码 / 被管理员重置，旧令牌全部作废
        # （version 为 0 是合法值，不能用 "or -1" 兜底——0 是假值会被误判成缺失）
        version = payload.get("version")
        if version is None or int(version) != int(user.get("token_version") or 0):
            return None
        return {
            "username": user["username"],
            "role": str(user.get("role") or "viewer"),
            "role_label": ROLE_LABELS.get(str(user.get("role")), str(user.get("role"))),
            "display_name": str(user.get("display_name") or ""),
            "expires_at": payload.get("exp"),
        }

    def session_from_header(self, authorization: str) -> Optional[Dict[str, Any]]:
        text = str(authorization or "").strip()
        if not text.lower().startswith("bearer "):
            return None
        return self.verify_session(text[7:].strip())

    # ---- 口令 ----
    @staticmethod
    def _validate_new_password(username: str, password: str) -> str:
        password = str(password or "")
        if len(password) < MIN_PASSWORD_LEN:
            raise AuthError("密码至少 {} 位".format(MIN_PASSWORD_LEN))
        if password == username:
            raise AuthError("密码不能与用户名相同")
        return password

    def change_password(self, username: str, old_password: str, new_password: str) -> None:
        user = self.store.get_user(str(username or ""))
        if user is None or not verify_password(str(old_password or ""), str(user.get("password_hash") or "")):
            raise AuthError("当前密码不正确", status=401)
        password = self._validate_new_password(user["username"], new_password)
        self.store.update_user(
            user["username"], password_hash=hash_password(password),
            token_version=int(user.get("token_version") or 0) + 1,
        )

    def reset_password(self, operator: str, username: str, new_password: str) -> None:
        user = self.store.get_user(str(username or ""))
        if user is None:
            raise AuthError("账号不存在：{}".format(username), status=404)
        password = self._validate_new_password(user["username"], new_password)
        self.store.update_user(
            user["username"], password_hash=hash_password(password),
            token_version=int(user.get("token_version") or 0) + 1,
        )
        logger.info("管理员 %s 重置了账号 %s 的口令（旧会话已全部失效）", operator, user["username"])

    # ---- 用户管理 ----
    def create_user(
        self, operator: str, username: str, password: str, role: str, display_name: str = ""
    ) -> Dict[str, Any]:
        username = str(username or "").strip()
        if not USERNAME_RE.match(username):
            raise AuthError(
                "用户名只能用字母 / 数字 / 点 / 下划线 / 连字符（ASCII，2~32 位，字母开头）"
            )
        if role not in ROLES:
            raise AuthError("角色只能是：" + " / ".join(ROLE_LABELS[r] + "(" + r + ")" for r in ROLES))
        if self.store.get_user(username) is not None:
            raise AuthError("用户名已存在：{}".format(username), status=409)
        password = self._validate_new_password(username, password)
        self.store.create_user(username, hash_password(password), role, str(display_name or "").strip()[:40])
        logger.info("管理员 %s 创建账号 %s（%s）", operator, username, ROLE_LABELS.get(role, role))
        return self.public_user(self.store.get_user(username) or {})

    def update_user(
        self,
        operator: str,
        username: str,
        *,
        role: Optional[str] = None,
        display_name: Optional[str] = None,
        disabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        user = self.store.get_user(str(username or ""))
        if user is None:
            raise AuthError("账号不存在：{}".format(username), status=404)
        fields: Dict[str, Any] = {}
        if role is not None:
            if role not in ROLES:
                raise AuthError("角色只能是：" + " / ".join(ROLE_LABELS[r] + "(" + r + ")" for r in ROLES))
            fields["role"] = role
        if display_name is not None:
            fields["display_name"] = str(display_name).strip()[:40]
        if disabled is not None:
            if username == operator and disabled:
                raise AuthError("不能停用自己的账号")
            fields["disabled"] = 1 if disabled else 0
        if fields:
            # 角色 / 停用变化都让旧会话失效（角色提升要重新登录才生效）
            if "role" in fields or fields.get("disabled"):
                fields["token_version"] = int(user.get("token_version") or 0) + 1
            self.store.update_user(user["username"], **fields)
            logger.info(
                "管理员 %s 更新账号 %s：%s", operator, user["username"],
                "、".join(sorted(fields)) or "无变化",
            )
        return self.public_user(self.store.get_user(user["username"]) or {})

    @staticmethod
    def public_user(row: Dict[str, Any]) -> Dict[str, Any]:
        role = str(row.get("role") or "viewer")
        return {
            "username": row.get("username"),
            "display_name": str(row.get("display_name") or ""),
            "role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "disabled": bool(row.get("disabled")),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def list_users(self) -> List[Dict[str, Any]]:
        return [self.public_user(row) for row in self.store.list_users()]
