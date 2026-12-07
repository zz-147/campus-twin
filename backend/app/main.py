# -*- coding: utf-8 -*-
"""FastAPI 应用：REST 查询 + WebSocket 实时推送 + 后台采集任务生命周期。

接口一览
========
- ``GET  /api/health``               服务健康 + 采集状态（NC 是否可达、轮次、错误）
- ``GET  /api/devices``              设备快照
- ``GET  /api/topology``             拓扑节点 + 链路
- ``GET  /api/hosts``                主机/终端清单
- ``GET  /api/issues``               当前活跃健康问题
- ``GET  /api/alerts?limit=100&state=all`` 历史告警（active/cleared/info）
- ``GET  /api/metrics/{device_id}``  设备指标时序（source=simulator）
- ``GET  /api/network-health``       网络健康总览
- ``GET  /api/drivers``              可用/当前驱动信息
- ``GET  /api/detection/rules``      W3 检测规则目录 + 告警生命周期统计
- ``DELETE /api/alerts/{id}``         软删除已恢复告警（active 只能静默，不可删除）
- ``POST /api/alerts/clear``          批量清空已恢复告警（scope=cleared|all_cleared）
- ``POST /api/alerts/{id}/silence``   静默活跃告警；``POST /api/alerts/{id}/restore`` 撤销软删
- ``GET  /api/audit``                 操作审计（可筛选 / 分页；含被门禁拒绝的写请求）
- ``GET  /api/audit/export.csv``      审计日志导出 CSV（筛选条件与列表一致）
- ``POST /api/path-trace``           W10 路径追踪（NC flow-analysis，2 分钟缓存）
- ``GET  /api/alerts/groups``         W10 告警根因分组 + 下游抑制（展示层）
- ``POST /api/alerts/groups/{id}/ack`` 整组确认（审计）
- ``GET  /api/notify/status`` / ``POST /api/notify/test``  W10 Webhook 通知状态/测试
- ``POST /api/notify/config``          W15 通知运行时配置（持久化 data/notify_config.json）
- ``GET  /api/scene`` / ``/api/scene/pending``  场景配置（4 楼栋/12 设备，配置驱动）
- ``POST /api/scene/buildings`` 等    场景写操作（X-Operator + 审计 + version++）
- ``POST /api/debug/simulator/*``    仿真故障注入（仅仿真模式，用于演示/联调）
- ``/api/changes/*``                 真实运维 · 变更闭环（能力查询 / 下发网络级设置 / 纳管 / 回滚 / 历史）
- ``/api/incidents/*``               真实运维 · 故障单（自动建单 / 认领 / 分派 / 解决 / 关闭 / MTTA、MTTR / 复盘）
- ``/api/maintenance-windows``       真实运维 · 维护窗口（期间告警不通知、不建单）
                                     （以上三组端点实现在 app/api_ops.py）
- ``WS   /ws``                       连接即推一份全量快照，之后每轮推快照 + 增量告警

启动：``uvicorn app.main:app --host 127.0.0.1 --port 8000``
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app import __version__
from app.ai_summary import SummaryClient
from app.alert_groups import build_alert_groups
from app.api_auth import router as auth_router
from app.api_ops import router as ops_router
from app.auth import AuthService
from app.audit import (
    ACTION_FAMILIES,
    ACTION_LABELS,
    OPERATOR_LABELS,
    action_label,
    families,
    family_key,
    family_prefixes,
    operator_label,
    result_label,
)
from app.collectors.simulator import SimulatorDriver
from app.config import BACKEND_DIR, Settings
from app.incidents import IncidentService
from app.inspection import InspectionService
from app.maintenance import MaintenanceService
from app.nc_changes import ChangeService
from app.notify import NotifyConfigError, NotifyService
from app.ops_report import OpsReportService
from app.path_trace import PathTraceService
from app.pipeline import CollectorPipeline, build_drivers, iso_time
from app.postmortem import PostmortemService
from app.security import SecurityDetector, SecuritySimulator
from app.schemas import (
    AlertClearRequest,
    BuildingCreate,
    DeviceUpsert,
    PathTraceRequest,
    SceneDeviceRenameRequest,
)
from app.design_generator import DesignError
from app.scene import SceneError, SceneService
from app.topology_design import TopologyDesignService
from app.store import Store

logger = logging.getLogger("campus_twin.api")


def setup_logging(level: str = "INFO") -> None:
    """统一日志格式（uvicorn 启动后 root handler 可能已存在，避免重复添加）。"""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        )
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # httpx 每个请求一条 INFO，5 秒轮询下太吵，压到 WARNING。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def normalize_operator(value: Optional[str]) -> str:
    """X-Operator 头规范化：默认 web-ui，最长 64 字符，用于审计。"""
    text = str(value or "").strip()
    return (text or "web-ui")[:64]


# 审计"类型"筛选可选的族（Query 的 pattern 要在定义时给定，所以在这里拼好）
_AUDIT_FAMILY_KEYS = "|".join(family["key"] for family in ACTION_FAMILIES)
# 审计 CSV 一次最多导出的条数（分页取，避免一次把几万行读进内存）
AUDIT_EXPORT_LIMIT = 5000


class ConnectionManager:
    """WebSocket 连接管理：单个发送锁保证快照/告警不会交错写坏帧。"""

    def __init__(self) -> None:
        self._connections: Set[WebSocket] = set()
        self._send_locks: Dict[WebSocket, asyncio.Lock] = {}
        # Python 3.9 的 asyncio.Lock 在“无当前事件循环”时创建会报错；应用工厂
        # 可能在 asyncio.run() 之后被调用（如测试），因此延迟到首次异步使用再创建。
        self._registry_lock: Optional[asyncio.Lock] = None

    def _lock(self) -> asyncio.Lock:
        if self._registry_lock is None:
            self._registry_lock = asyncio.Lock()
        return self._registry_lock

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock():
            self._connections.add(websocket)
            self._send_locks[websocket] = asyncio.Lock()
        logger.info("WebSocket 客户端接入（当前 %d 个连接）", len(self._connections))

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock():
            self._connections.discard(websocket)
            self._send_locks.pop(websocket, None)
        logger.info("WebSocket 客户端断开（当前 %d 个连接）", len(self._connections))

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    async def send(self, websocket: WebSocket, message: Dict[str, Any]) -> None:
        lock = self._send_locks.get(websocket)
        if lock is None:
            return
        async with lock:
            await websocket.send_json(message)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        async with self._lock():
            targets = list(self._connections)
        dead: List[WebSocket] = []
        for websocket in targets:
            try:
                await self.send(websocket, message)
            except Exception:  # noqa: BLE001 - 单个客户端写失败不影响其它客户端
                dead.append(websocket)
        for websocket in dead:
            await self.disconnect(websocket)


# --------------------------------------------------------------------------- #
# W15：飞书通知运行时配置（持久化 + 启动加载）
# --------------------------------------------------------------------------- #
#: 覆盖默认配置文件路径（测试用临时目录；生产默认 backend/data/notify_config.json）
NOTIFY_CONFIG_PATH_ENV = "NOTIFY_CONFIG_PATH"
DEFAULT_NOTIFY_CONFIG_PATH = BACKEND_DIR / "data" / "notify_config.json"
NOTIFY_CONFIG_TYPES = ("generic", "dingtalk", "feishu", "wecom")
NOTIFY_CONFIG_SEVERITIES = ("critical", "warning")
NOTIFY_CONFIG_MAX_URL_LENGTH = 2048


class NotifyConfigRequest(BaseModel):
    """POST /api/notify/config 请求体（所有字段可选，只提交需要修改的项）。"""

    enabled: Optional[bool] = Field(default=None, description="是否启用通知")
    webhook_url: Optional[str] = Field(
        default=None, max_length=NOTIFY_CONFIG_MAX_URL_LENGTH, description="Webhook 地址（http/https）"
    )
    webhook_type: Optional[str] = Field(
        default=None, description="generic | dingtalk | feishu | wecom"
    )
    min_severity: Optional[str] = Field(
        default=None, description="触发通知的最低级别：critical | warning"
    )
    on_recovery: Optional[bool] = Field(
        default=None, description="告警恢复时是否发送恢复通知"
    )
    link_url: Optional[str] = Field(
        default=None,
        max_length=NOTIFY_CONFIG_MAX_URL_LENGTH,
        description="飞书卡片「打开 3D 大屏」按钮链接（http/https；空字符串可清除按钮）",
    )


class NotifyTestRequest(BaseModel):
    """POST /api/notify/test 可选请求体。"""

    kind: Optional[str] = Field(
        default=None, description="test（默认）| recovery（恢复通知测试卡）"
    )


def notify_config_path() -> Path:
    """运行时配置文件路径（测试可用 NOTIFY_CONFIG_PATH 指向 tmp_path）。"""
    configured = os.environ.get(NOTIFY_CONFIG_PATH_ENV, "").strip()
    return Path(configured) if configured else DEFAULT_NOTIFY_CONFIG_PATH


def _mask_webhook_url(url: str) -> str:
    """日志/状态只展示前缀，避免 webhook token 泄露。"""
    text = str(url or "")
    if not text:
        return ""
    return text[:40] + "..." if len(text) > 40 else text


def _validate_webhook_url(value: Any, *, allow_empty: bool = False) -> str:
    url = str(value or "").strip()
    if not url:
        if allow_empty:
            return ""
        raise ValueError("webhook_url 不能为空（需 http:// 或 https:// 开头）")
    if len(url) > NOTIFY_CONFIG_MAX_URL_LENGTH:
        raise ValueError("webhook_url 过长（最多 {} 字符）".format(NOTIFY_CONFIG_MAX_URL_LENGTH))
    if any(ch in url for ch in (" ", "\n", "\r", "\t")):
        raise ValueError("webhook_url 不能包含空白字符")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("webhook_url 必须是合法的 http:// 或 https:// 地址")
    return url


def _normalize_notify_config_request(request: NotifyConfigRequest) -> Dict[str, Any]:
    """校验并转换成 notify.apply_config 的参数；非法时抛 HTTP 400（中文）。"""
    provided = request.model_dump(exclude_unset=True)
    changes: Dict[str, Any] = {}
    if "enabled" in provided and provided["enabled"] is not None:
        changes["enabled"] = bool(provided["enabled"])
    if "on_recovery" in provided and provided["on_recovery"] is not None:
        changes["notify_on_recovery"] = bool(provided["on_recovery"])
    if "webhook_url" in provided and provided["webhook_url"] is not None:
        try:
            changes["webhook_url"] = _validate_webhook_url(provided["webhook_url"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "webhook_type" in provided and provided["webhook_type"] is not None:
        value = str(provided["webhook_type"]).strip().lower()
        if value not in NOTIFY_CONFIG_TYPES:
            raise HTTPException(
                status_code=400,
                detail="webhook_type 必须是 {} 之一，收到：{!r}".format(
                    "|".join(NOTIFY_CONFIG_TYPES), provided["webhook_type"]
                ),
            )
        changes["webhook_type"] = value
    if "min_severity" in provided and provided["min_severity"] is not None:
        value = str(provided["min_severity"]).strip().lower()
        if value not in NOTIFY_CONFIG_SEVERITIES:
            raise HTTPException(
                status_code=400,
                detail="min_severity 必须是 {} 之一，收到：{!r}".format(
                    "|".join(NOTIFY_CONFIG_SEVERITIES), provided["min_severity"]
                ),
            )
        changes["min_severity"] = value
    if "link_url" in provided and provided["link_url"] is not None:
        try:
            changes["link_url"] = _validate_webhook_url(
                provided["link_url"], allow_empty=True
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="link_url 非法：{}".format(exc)
            ) from exc
    if not changes:
        raise HTTPException(
            status_code=400,
            detail="至少提供一个需要更新的配置项：enabled/webhook_url/webhook_type/min_severity/on_recovery",
        )
    return changes


def _read_notify_config_file() -> Optional[Dict[str, Any]]:
    """读取并宽松校验持久化配置；不存在/非法时返回 None（绝不阻塞启动）。"""
    path = notify_config_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("通知配置文件读取失败，忽略（%s）：%s", path, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("通知配置文件格式非法（非 JSON 对象），忽略：%s", path)
        return None
    applied: Dict[str, Any] = {}
    if "enabled" in data:
        applied["enabled"] = bool(data["enabled"])
    if "on_recovery" in data:
        applied["on_recovery"] = bool(data["on_recovery"])
    if "webhook_type" in data:
        value = str(data["webhook_type"]).strip().lower()
        if value in NOTIFY_CONFIG_TYPES:
            applied["webhook_type"] = value
        else:
            logger.warning("通知配置文件 webhook_type 非法，忽略该字段：%r", data["webhook_type"])
    if "min_severity" in data:
        value = str(data["min_severity"]).strip().lower()
        if value in NOTIFY_CONFIG_SEVERITIES:
            applied["min_severity"] = value
        else:
            logger.warning("通知配置文件 min_severity 非法，忽略该字段：%r", data["min_severity"])
    if "webhook_url" in data:
        try:
            applied["webhook_url"] = _validate_webhook_url(data["webhook_url"], allow_empty=True)
        except ValueError as exc:
            logger.warning("通知配置文件 webhook_url 非法，忽略该字段：%s", exc)
    if "link_url" in data:
        try:
            applied["link_url"] = _validate_webhook_url(data["link_url"], allow_empty=True)
        except ValueError as exc:
            logger.warning("通知配置文件 link_url 非法，忽略该字段：%s", exc)
    return applied or None


def _persist_notify_config(notify: NotifyService) -> Path:
    """把当前生效配置原子写入 JSON（权限尽量 600；失败抛 OSError 由 API 返回 500）。"""
    payload = {
        "enabled": bool(getattr(notify, "enabled_requested", False)),
        "webhook_url": str(getattr(notify, "webhook_url", "") or ""),
        "webhook_type": str(getattr(notify, "webhook_type", "generic") or "generic"),
        "min_severity": str(getattr(notify, "min_severity", "critical") or "critical"),
        "on_recovery": bool(getattr(notify, "notify_on_recovery", True)),
        "link_url": str(getattr(notify, "link_url", "") or ""),
        "updated_at": time.time(),
    }
    path = notify_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(str(temp_path), 0o600)
    except OSError:
        # Windows 上 chmod 语义有限；写权限收敛失败不阻塞配置持久化
        pass
    os.replace(str(temp_path), str(path))
    return path


# --------------------------------------------------------------------------- #
# 应用工厂（测试可传入独立 Settings：临时 DB / 仿真驱动 / 超时）
# --------------------------------------------------------------------------- #
def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    setup_logging(settings.log_level)
    manager = ConnectionManager()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(settings.db_path)
        # 先建表（幂等）：登录账号的 seed、场景 seed 都依赖表已就绪
        store.init_db()
        app.state.store = store
        app.state.settings = settings
        app.state.manager = manager
        # 登录与角色：本地账号 + 会话令牌；首次建库 seed 初始管理员（见 app/auth.py）
        auth = AuthService(store, settings)
        auth.ensure_admin()
        app.state.auth = auth
        # W9：场景配置服务（首次访问自动 seed 默认 4 楼栋/12 设备）
        scene = SceneService(store)
        app.state.scene = scene
        # 拓扑搭建助手：设计文档服务（画布/AI 生成 → 配置生成 → 应用到场景）
        app.state.topology_design = TopologyDesignService(store, scene)
        driver, metrics_driver = await build_drivers(settings)
        # W10：路径追踪服务（NC flow-analysis + 缓存）与 Webhook 通知服务
        app.state.path_trace = PathTraceService(driver, settings)
        # W15：启动时若存在 data/notify_config.json，用运行时配置覆盖 env（保留 env_defaults）
        notify = NotifyService(settings)
        persisted_notify_config = _read_notify_config_file()
        if persisted_notify_config:
            startup_changes = {
                "enabled": persisted_notify_config.get("enabled"),
                "webhook_url": persisted_notify_config.get("webhook_url"),
                "webhook_type": persisted_notify_config.get("webhook_type"),
                "min_severity": persisted_notify_config.get("min_severity"),
                "notify_on_recovery": persisted_notify_config.get("on_recovery"),
                "link_url": persisted_notify_config.get("link_url"),
            }
            startup_changes = {
                key: value for key, value in startup_changes.items() if value is not None
            }
            try:
                await notify.apply_config(**startup_changes)
                notify.config_source = "file"
                logger.info(
                    "已加载持久化通知配置：enabled=%s type=%s min_severity=%s "
                    "on_recovery=%s url=%s",
                    notify.status().get("enabled"),
                    notify.webhook_type,
                    notify.min_severity,
                    notify.notify_on_recovery,
                    _mask_webhook_url(notify.webhook_url),
                )
            except NotifyConfigError as exc:
                logger.warning("持久化通知配置非法，回退 env 配置：%s", exc)
        app.state.notify = notify
        await notify.start()
        # 安全事件：真实信号（非法接入/位置变化/IP 冲突）+ 仿真演练（ARP/DDoS）
        security_sim = SecuritySimulator()
        security = SecurityDetector(settings, store, simulator=security_sim)
        app.state.security_sim = security_sim
        app.state.security = security
        # 真实运维三件套：维护窗口（抑制通知）→ 故障单（自动建单 / 恢复 / 超时升级）
        # → 变更闭环（预检 → 下发 → 回读验证 → 自动回滚）
        maintenance = MaintenanceService(store)
        incidents = IncidentService(store, settings, maintenance=maintenance, notify=notify)
        changes = ChangeService(store, settings, driver, notify)
        app.state.maintenance = maintenance
        app.state.incidents = incidents
        app.state.changes = changes
        # 故障复盘：事实由平台数据汇总；"判断"部分的 AI 草稿走 Agent 摘要服务，拿不到就用规则模板
        app.state.postmortem = PostmortemService(
            store, incidents, summary_client=SummaryClient.from_settings(settings)
        )
        pipeline = CollectorPipeline(
            settings=settings,
            store=store,
            driver=driver,
            metrics_driver=metrics_driver,
            broadcast=manager.broadcast,
            scene=scene,
            notify=notify,
            maintenance=maintenance,
            incidents=incidents,
            security=security,
        )
        app.state.pipeline = pipeline
        await pipeline.start()
        # 智能巡检：定时生成巡检报告并推送通知（INSPECTION_INTERVAL_SECONDS，0 = 只手动）
        # 摘要客户端在这里显式创建：Agent 地址 / 令牌 / 超时与告警卡片的 AI 摘要共用同一组配置
        inspection = InspectionService(
            store, settings, notify, pipeline,
            summary_client=SummaryClient.from_settings(settings),
            incidents=incidents,
            changes=changes,
            maintenance=maintenance,
        )
        app.state.inspection = inspection
        await inspection.start()
        # 运维报表：「运维报表」页随时可查 / 可导出；OPS_REPORT_INTERVAL_HOURS > 0 时定时推送
        reports = OpsReportService(store, incidents, settings, notify=notify)
        app.state.reports = reports
        await reports.start()
        try:
            yield
        finally:
            await reports.stop()
            await inspection.stop()
            await pipeline.stop()
            await notify.stop()
            logger.info("HTTP 服务已关闭")

    app = FastAPI(
        title="Campus Twin API",
        version=__version__,
        description=(
            "校园网数字孪生运维平台后端：采集 Packet Tracer Network Controller 的"
            "真实 REST 数据，指标由行为仿真引擎补齐（source=simulator）。"
        ),
        lifespan=lifespan,
    )
    app.state.manager = manager
    # 真实运维端点（变更闭环 / 故障单 / 维护窗口）：实现在 app/api_ops.py
    app.include_router(ops_router)
    app.include_router(auth_router)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=False,
    )

    # ------------------------------------------------------------------ #
    # 状态变更门禁：跨站浏览器请求（Origin 不在白名单）一律 403；
    # 配置了 API_TOKEN 时进一步要求所有状态变更请求携带 X-API-Token（部署到局域网/公网用）。
    # 不带 Origin 的请求（同机 CLI / 服务间调用 / 测试）放行——信任域为本机。
    # ------------------------------------------------------------------ #
    trusted_origins = {o.rstrip("/") for o in settings.cors_origins if o.strip()}

    # 只读语义但用 POST 的接口（不产生状态变化），不进写门禁
    READ_LIKE_POSTS = {"/api/path-trace"}
    # 登录与自助改密本身就是换凭据：门禁放行，端点内部自己要求会话 / 写审计
    AUTH_POSTS = {"/api/auth/login", "/api/auth/change-password"}
    # 只有登录的管理员能动：服务令牌（X-API-Token）也不放行——改账号必须是有登录态的人
    ADMIN_WRITE_PREFIXES = ("/api/users",)
    # 只读但敏感：审计日志含操作人与操作详情，要求登录会话或服务令牌。
    # GET 默认不设门禁（大屏数据匿名可读），这两个路径单独收紧。
    READ_PROTECTED_PREFIXES = ("/api/audit", "/api/alerts/audit")

    def _authorize_write(request: Request) -> "tuple[bool, Optional[str], Optional[tuple]]":
        """写请求的身份判定：会话令牌 → 服务令牌 → （门禁关闭时）匿名放行。

        返回 ``(放行?, 操作人, (状态码, 提示))``；拒绝时提示是给前端展示的中文。
        """
        auth: AuthService = getattr(app.state, "auth", None)
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer ") and auth is not None:
            session = auth.session_from_header(authorization)
            if session is None:
                return False, None, (401, "登录会话无效或已过期，请重新登录")
            if session.get("role") == "viewer":
                return False, None, (403, "只读账号没有写权限，请联系管理员调整角色")
            # 值班员打到 /api/users 的 403 由端点内的管理员校验给出（提示更具体）
            return True, str(session.get("username") or ""), None
        api_token = str(getattr(settings, "api_token", "") or "")
        if api_token:
            if request.headers.get("x-api-token", "") != api_token:
                return False, None, (401, "缺少或错误的 X-API-Token")
            if request.url.path.startswith(ADMIN_WRITE_PREFIXES):
                return False, None, (403, "用户管理只能由管理员账号在页面上操作")
            operator = normalize_operator(request.headers.get("x-operator")) or "api"
            # 服务身份要进 HTTP 头与审计，必须是 ASCII（见 app/auth.py 的约定）
            if any(ord(ch) > 127 for ch in operator):
                return False, None, (400, "X-Operator 只能是 ASCII 字符")
            return True, operator, None
        if not getattr(settings, "auth_required", True):
            # 门禁关闭（本机开发 / 已有自动化）：回到旧行为，操作人取 X-Operator 头
            return True, normalize_operator(request.headers.get("x-operator")) or "web-ui", None
        return False, None, (401, "请先登录后再执行写操作")

    def _authorize_read(request: Request) -> "tuple[bool, Optional[str], Optional[tuple]]":
        """敏感只读接口的身份判定：有效会话（任意角色）→ 服务令牌 → 门禁关闭时放行。"""
        auth: AuthService = getattr(app.state, "auth", None)
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer ") and auth is not None:
            session = auth.session_from_header(authorization)
            if session is None:
                return False, None, (401, "登录会话无效或已过期，请重新登录")
            return True, str(session.get("username") or ""), None
        api_token = str(getattr(settings, "api_token", "") or "")
        if api_token and request.headers.get("x-api-token", "") == api_token:
            return True, normalize_operator(request.headers.get("x-operator")) or "api", None
        if not getattr(settings, "auth_required", True):
            return True, normalize_operator(request.headers.get("x-operator")) or "web-ui", None
        return False, None, (401, "查看审计日志需要先登录")

    def _audit_denied(request: Request, action: str, detail: Dict[str, Any]) -> None:
        """被门禁拒绝的写请求也留痕（operator=anonymous，result=rejected）。

        审计是安全上"谁试图做什么"的唯一记录；写审计本身失败不能影响拒绝响应。
        """
        store = getattr(app.state, "store", None)
        if store is None:  # lifespan 还没跑（例如直接调用端点函数）
            return
        try:
            store.add_audit(
                "anonymous", action, "{} {}".format(request.method, request.url.path[:120]),
                detail, result="rejected",
            )
        except Exception:  # noqa: BLE001
            logger.debug("被拒请求的审计写入失败", exc_info=True)

    @app.middleware("http")
    async def state_change_guard(request: Request, call_next):
        path = request.url.path
        if request.method in ("POST", "DELETE", "PUT", "PATCH"):
            origin = request.headers.get("origin", "")
            if origin and origin.rstrip("/") not in trusted_origins:
                _audit_denied(request, "access.denied", {
                    "origin": origin[:200], "reason": "origin_not_allowed",
                })
                return JSONResponse(
                    {"detail": "跨站请求被拒绝：来源 {} 不在白名单".format(origin or "未知")},
                    status_code=403,
                )
            if path not in READ_LIKE_POSTS and path not in AUTH_POSTS:
                allowed, operator, failure = _authorize_write(request)
                if not allowed:
                    status, detail = failure or (401, "请先登录")
                    _audit_denied(request, "access.unauthorized", {
                        "origin": origin[:200], "path": path[:120],
                        "reason": "auth_failed", "status": status,
                        # 只记有没有带令牌 / 会话，不记令牌内容
                        "token_present": bool(request.headers.get("x-api-token")),
                        "bearer_present": bool(request.headers.get("authorization")),
                    })
                    return JSONResponse({"detail": detail}, status_code=status)
                # 操作人统一以身份为准（会话用户名 / 服务令牌的 X-Operator）：改写请求头，
                # 各端点继续读 X-Operator，不给"会话是 A、头里写 B"的伪造留口子
                if operator and operator.isascii():
                    request.scope["headers"] = [
                        (key, value) for key, value in request.scope["headers"]
                        if key != b"x-operator"
                    ] + [(b"x-operator", operator.encode("ascii"))]
        elif request.method == "GET" and path.startswith(READ_PROTECTED_PREFIXES):
            # 审计日志含操作人与详情：只读但敏感，匿名一律 401
            allowed, _operator, failure = _authorize_read(request)
            if not allowed:
                status, detail = failure or (401, "查看审计日志需要先登录")
                return JSONResponse({"detail": detail}, status_code=status)
        return await call_next(request)

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _pipeline() -> CollectorPipeline:
        pipeline = getattr(app.state, "pipeline", None)
        if pipeline is None:  # lifespan 未执行（例如直接 import 后调用端点）
            raise HTTPException(status_code=503, detail="采集流水线尚未启动")
        return pipeline

    def _simulator() -> Optional[SimulatorDriver]:
        pipeline = _pipeline()
        for candidate in (pipeline.metrics_driver, pipeline.driver):
            if isinstance(candidate, SimulatorDriver):
                return candidate
        return None

    # ------------------------------------------------------------------ #
    # REST
    # ------------------------------------------------------------------ #
    @app.get("/", tags=["meta"])
    def root() -> Dict[str, Any]:
        return {
            "name": "Campus Twin API",
            "version": __version__,
            "docs": "/docs",
            "websocket": "/ws",
            "endpoints": [
                "/api/health",
                "/api/devices",
                "/api/topology",
                "/api/hosts",
                "/api/issues",
                "/api/alerts",
                "/api/metrics/{device_id}",
                "/api/network-health",
                "/api/drivers",
                "/api/detection/rules",
                "/api/alerts/clear",
                "/api/audit",
                "/api/scene",
                "/api/scene/pending",
                "/api/scene/devices/{name}",
                "/api/path-trace",
                "/api/alerts/groups",
                "/api/notify/status",
                "/api/notify/test",
                "/api/notify/config",
                "/api/changes/capabilities",
                "/api/changes/settings",
                "/api/changes",
                "/api/incidents",
                "/api/incidents/metrics",
                "/api/maintenance-windows",
            ],
        }

    @app.get("/api/health", tags=["meta"])
    def health() -> Dict[str, Any]:
        """服务健康 + 采集状态。无论 NC 是否在线，本服务自身返回 status=ok。"""
        pipeline = _pipeline()
        payload: Dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "server_time": iso_time(time.time()),
        }
        payload.update(pipeline.status())
        try:
            payload["db"] = app.state.store.stats()
        except Exception:  # noqa: BLE001 - 诊断信息缺失不影响健康检查
            logger.exception("读取 DB 统计失败")
            payload["db"] = {"error": "unavailable"}
        payload["websocket_clients"] = manager.connection_count
        try:
            payload["scene_version"] = app.state.scene.current_version()
        except Exception:  # noqa: BLE001 - 诊断字段缺失不影响健康检查
            payload["scene_version"] = None
        # 真实运维概览：未处理故障单 / 24h MTTA、MTTR / 变更计数
        try:
            payload["ops"] = {
                "incidents": app.state.incidents.metrics(hours=24.0),
                "changes": {
                    "applied": app.state.changes.apply_count,
                    "rolled_back": app.state.changes.rollback_count,
                    "last_error": app.state.changes.last_error,
                },
                "write_enabled": settings.nc_write_enabled,
            }
        except Exception:  # noqa: BLE001 - 诊断字段缺失不影响健康检查
            logger.exception("读取运维概览失败")
            payload["ops"] = {"error": "unavailable"}
        return payload

    @app.get("/api/devices", tags=["data"])
    def list_devices() -> Dict[str, Any]:
        data = _pipeline().snapshot_data()
        return {
            "source": data["source"],
            "stale": data["stale"],
            "captured_at": data["captured_at"],
            "captured_at_iso": data["captured_at_iso"],
            "count": len(data["devices"]),
            "devices": data["devices"],
        }

    @app.get("/api/topology", tags=["data"])
    def get_topology() -> Dict[str, Any]:
        data = _pipeline().snapshot_data()
        topology = data["topology"]
        return {
            "source": topology["source"],
            "stale": data["stale"],
            "captured_at": topology["captured_at"],
            "captured_at_iso": iso_time(topology["captured_at"]),
            "counts": {
                "nodes": len(topology["nodes"]),
                "links": len(topology["links"]),
            },
            "nodes": topology["nodes"],
            "links": topology["links"],
        }

    @app.get("/api/hosts", tags=["data"])
    def list_hosts() -> Dict[str, Any]:
        """主机快照（含 ping_status 与新鲜度时间）。

        W3-A：netcon 驱动每轮都会重新拉取 /host 并用 seen_at=now 重建 host 模型，
        响应里的 ``observed_at`` / ``hosts_observed_at`` 可用于确认不是旧缓存。
        """
        data = _pipeline().snapshot_data()
        observed_at = data.get("hosts_observed_at") or data.get("captured_at")
        return {
            "source": data["source"],
            "stale": data["stale"],
            "count": len(data["hosts"]),
            "observed_at": observed_at,
            "observed_at_iso": iso_time(observed_at),
            "snapshot_age_seconds": (
                round(max(time.time() - observed_at, 0.0), 1) if observed_at else None
            ),
            "hosts": data["hosts"],
        }

    @app.get("/api/issues", tags=["data"])
    def list_issues(
        limit: int = Query(default=200, ge=1, le=1000)
    ) -> Dict[str, Any]:
        data = _pipeline().snapshot_data()
        issues = data["issues"][:limit]
        return {
            "source": data["source"],
            "stale": data["stale"],
            "observed_at": data.get("observed_at"),
            "observed_at_iso": iso_time(data.get("observed_at")),
            "count": len(issues),
            "issues": issues,
        }

    @app.get("/api/network-health", tags=["data"])
    def network_health() -> Dict[str, Any]:
        """网络健康总览（W3.1 字段自洽口径）。

        ``network_health.device_*`` / ``health_percentage`` 由当前设备列表自算
        （Managed 且非 Unreachable 视为健康，``source_of_truth=computed_from_devices``）；
        NC 原始汇总字段保留在 ``nc_*`` 中用于审计对比；``device_count`` 便于与
        ``/api/devices`` 交叉校验。
        """
        data = _pipeline().snapshot_data()
        health = data["network_health"]
        return {
            "source": data["source"],
            "stale": data["stale"],
            "device_count": len(data["devices"]),
            "source_of_truth": (health or {}).get("source_of_truth"),
            "network_health": health,
        }

    @app.get("/api/alerts", tags=["data"])
    def list_alerts(
        limit: int = Query(default=min(settings.max_alerts, 1000), ge=1, le=1000),
        severity: Optional[str] = Query(default=None),
        state: str = Query(
            default="all",
            pattern="^(all|active|cleared|info)$",
            description="告警生命周期过滤：active/cleared/info/all；默认 all",
        ),
        include_deleted: bool = Query(
            default=False,
            description="是否包含已软删除告警（默认 False；审计/内部用）",
        ),
        status: Optional[str] = Query(
            default=None,
            pattern="^(open|silenced|all)$",
            description="W9 静默状态过滤：open/silenced/all",
        ),
    ) -> Dict[str, Any]:
        """告警历史（W3-C：一个 dedup_key 同时最多一条 active，恢复只改状态）。

        - ``state=active``：当前进行中的告警；
        - ``state=cleared``：已恢复的历史（含 stale_source 标记）；
        - ``state=info``：一次性信息事件（设备上线/新增链路）；
        - "已清除"通知不再逐条入库，历史查询与 WebSocket 恢复摘要均不刷屏。
        """
        store = app.state.store
        alerts = store.load_alerts(
            limit=limit,
            severity=severity,
            state=state,
            include_deleted=include_deleted,
            status=status,
        )
        # 维护窗口内的告警只是打标注（maintenance / maintenance_window），数据不变
        maintenance = getattr(app.state, "maintenance", None)
        if maintenance is not None:
            try:
                maintenance.annotate(alerts)
            except Exception:  # noqa: BLE001 - 标注失败不影响告警查询
                logger.exception("维护窗口标注失败")
        return {
            "count": len(alerts),
            "state": state,
            "include_deleted": include_deleted,
            "summary": store.alert_stats(),
            "alerts": alerts,
        }

    @app.get("/api/alerts/export.csv", tags=["data"])
    def export_alerts_csv(
        limit: int = Query(default=1000, ge=1, le=1000),
        state: str = Query(
            default="all", pattern="^(all|active|cleared|info)$"
        ),
    ) -> Response:
        """告警历史导出 CSV（带 BOM，Excel 直接打开中文不乱码）。"""
        store = app.state.store
        alerts = store.load_alerts(limit=limit, state=state)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "告警类型", "级别", "生命周期", "静默", "标题",
            "设备", "产生时间", "恢复时间", "详情",
        ])
        for a in alerts:
            writer.writerow([
                a.get("id"),
                a.get("alert_type") or "-",
                a.get("severity") or "-",
                a.get("state") or "-",
                a.get("status") or "open",
                a.get("title") or "",
                a.get("device_id") or "-",
                a.get("observed_at_iso") or "-",
                a.get("resolved_at_iso") or "-",
                (a.get("detail") or "").replace("\n", " ")[:200],
            ])
        content = "﻿" + buf.getvalue()
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="alerts.csv"'},
        )

    @app.get("/api/alerts/summary", tags=["data"])
    def alerts_summary() -> Dict[str, Any]:
        """告警生命周期统计（active/cleared/info）。"""
        return app.state.store.alert_stats()

    @app.get("/api/alerts/trend", tags=["data"])
    def alerts_trend(
        hours: float = Query(default=24.0, ge=0.5, le=168.0, description="统计最近多少小时"),
        points: int = Query(default=48, ge=6, le=200, description="时间桶数量"),
    ) -> Dict[str, Any]:
        """告警 24 小时趋势（等宽时间桶计数，前端告警面板画曲线用）。"""
        return app.state.store.alert_trend(hours=hours, points=points)

    # ------------------------------------------------------------------ #
    # 智能巡检报告
    # ------------------------------------------------------------------ #
    @app.get("/api/inspection", tags=["inspection"])
    def inspection_latest() -> Dict[str, Any]:
        """最近一份巡检报告（服务启动时会尝试从 data/inspection_latest.json 恢复）。"""
        service: Optional[InspectionService] = getattr(app.state, "inspection", None)
        return {"available": bool(service and service.latest), "report": service.latest if service else None}

    @app.post("/api/inspection/run", tags=["inspection"])
    async def inspection_run(raw_request: Request) -> Dict[str, Any]:
        """立即执行一次巡检：生成报告、落盘并投递通知（通知未开启时只落盘）。"""
        service: Optional[InspectionService] = getattr(app.state, "inspection", None)
        if service is None:
            raise HTTPException(status_code=503, detail="巡检服务未就绪")
        report = await service.run_once(trigger="manual")
        # 手动巡检可能触发对外推送，属于人的操作：留痕
        app.state.store.add_audit(
            normalize_operator(raw_request.headers.get("x-operator")), "inspection.run", "inspection",
            {"score": report.get("score"), "grade": report.get("grade"),
             "unreachable_devices": (report.get("devices") or {}).get("unreachable")},
        )
        return {"ok": True, "report": report}

    @app.get("/api/inspection/history", tags=["inspection"])
    def inspection_history() -> Dict[str, Any]:
        """最近巡检报告列表（最新在前，最多 10 份；meta 不含全量明细）。"""
        service: Optional[InspectionService] = getattr(app.state, "inspection", None)
        if service is None:
            raise HTTPException(status_code=503, detail="巡检服务未就绪")
        reports = service.history_meta()
        return {"count": len(reports), "reports": reports}

    @app.get("/api/inspection/report", tags=["inspection"])
    def inspection_report(
        generated_at: str = Query(description="报告 generated_at（来自 /api/inspection/history）")
    ) -> Dict[str, Any]:
        """按 generated_at 取一份历史巡检报告全文。"""
        service: Optional[InspectionService] = getattr(app.state, "inspection", None)
        if service is None:
            raise HTTPException(status_code=503, detail="巡检服务未就绪")
        report = service.report_at(generated_at)
        if report is None:
            raise HTTPException(status_code=404, detail="没有这份历史巡检报告")
        return {"available": True, "report": report}

    # ------------------------------------------------------------------ #
    # W9 告警数据管理（软删除 / 清空 / 静默 / 恢复 + 审计）
    # 不变式：active 告警不可删除（只能 silence），避免误删进行中的故障；
    # 硬删除仅由 TTL 后台清理执行。
    # ------------------------------------------------------------------ #
    @app.delete("/api/alerts/{alert_id}", tags=["alerts-manage"])
    def delete_alert(
        alert_id: int,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """软删除一条已恢复告警（deleted_at）；active 告警返回 409。"""
        store = app.state.store
        operator = normalize_operator(x_operator)
        row = store.get_alert(alert_id)
        if row is None or row.get("deleted_at"):
            store.add_audit(
                operator, "alert.delete", str(alert_id), {"reason": "not_found"},
                result="rejected",
            )
            raise HTTPException(status_code=404, detail="告警不存在或已删除")
        if row.get("state") == "active":
            store.add_audit(
                operator, "alert.delete", str(alert_id), {"state": "active"},
                result="rejected",
            )
            raise HTTPException(
                status_code=409, detail="active 告警不可删除，请使用 silence 静默接口"
            )
        updated = store.soft_delete_alert(alert_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="告警不存在或已删除")
        store.add_audit(
            operator,
            "alert.delete",
            str(alert_id),
            {"alert_type": row.get("alert_type"), "state": row.get("state")},
        )
        logger.info("告警软删除 id=%s operator=%s", alert_id, operator)
        return {"deleted": 1, "id": alert_id, "deleted_at": updated.get("deleted_at")}

    @app.post("/api/alerts/clear", tags=["alerts-manage"])
    def clear_alerts(
        request: AlertClearRequest,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """批量清空已恢复告警（软删除，可 restore 撤销；active 永不删除）。"""
        store = app.state.store
        operator = normalize_operator(x_operator)
        deleted = store.clear_alerts(scope=request.scope, before=request.before)
        store.add_audit(
            operator,
            "alert.clear",
            "alerts",
            {"scope": request.scope, "before": request.before, "deleted": deleted},
        )
        logger.info(
            "清空告警 scope=%s deleted=%d operator=%s",
            request.scope, deleted, operator,
        )
        return {"deleted": deleted, "scope": request.scope, "before": request.before}

    @app.post("/api/alerts/{alert_id}/silence", tags=["alerts-manage"])
    def silence_alert(
        alert_id: int,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """静默一条活跃告警（status=silenced，不删除、不改 state）。"""
        store = app.state.store
        operator = normalize_operator(x_operator)
        row = store.get_alert(alert_id)
        if row is None or row.get("deleted_at"):
            store.add_audit(
                operator, "alert.silence", str(alert_id), {"reason": "not_found"},
                result="rejected",
            )
            raise HTTPException(status_code=404, detail="告警不存在或已删除")
        if row.get("state") != "active":
            store.add_audit(
                operator,
                "alert.silence",
                str(alert_id),
                {"state": row.get("state")},
                result="rejected",
            )
            raise HTTPException(status_code=409, detail="只能静默 active 告警")
        updated = store.silence_alert(alert_id)
        store.add_audit(
            operator, "alert.silence", str(alert_id),
            {"alert_type": row.get("alert_type")},
        )
        logger.info("告警静默 id=%s operator=%s", alert_id, operator)
        return {
            "silenced": 1,
            "id": alert_id,
            "state": (updated or {}).get("state"),
            "status": (updated or {}).get("status"),
            "silenced_at": (updated or {}).get("silenced_at"),
        }

    @app.post("/api/alerts/{alert_id}/restore", tags=["alerts-manage"])
    def restore_alert(
        alert_id: int,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """撤销软删除（deleted_at 置空）。"""
        store = app.state.store
        operator = normalize_operator(x_operator)
        row = store.get_alert(alert_id)
        if row is None:
            store.add_audit(
                operator, "alert.restore", str(alert_id), {"reason": "not_found"},
                result="rejected",
            )
            raise HTTPException(status_code=404, detail="告警不存在")
        if not row.get("deleted_at"):
            store.add_audit(
                operator, "alert.restore", str(alert_id), {"reason": "not_deleted"},
                result="rejected",
            )
            raise HTTPException(status_code=409, detail="告警未被删除，无需恢复")
        store.restore_alert(alert_id)
        store.add_audit(
            operator, "alert.restore", str(alert_id),
            {"alert_type": row.get("alert_type")},
        )
        logger.info("告警恢复 id=%s operator=%s", alert_id, operator)
        return {"restored": 1, "id": alert_id, "deleted_at": None}

    def _audit_filters(
        action: Optional[str] = Query(default=None, description="按 action 精确过滤，如 incident.ack"),
        family: Optional[str] = Query(
            default=None, pattern="^({})$".format(_AUDIT_FAMILY_KEYS),
            description="按动作族过滤：" + " / ".join(family["key"] for family in ACTION_FAMILIES),
        ),
        operator: Optional[str] = Query(default=None, description="按操作人过滤"),
        result: Optional[str] = Query(
            default=None, pattern="^(ok|rejected)$", description="ok=成功，rejected=被拒",
        ),
        since: Optional[float] = Query(default=None, description="起始时间（epoch 秒，含）"),
        until: Optional[float] = Query(default=None, description="结束时间（epoch 秒，含）"),
        q: Optional[str] = Query(
            default=None, min_length=1, max_length=100, description="对象 / 详情关键字（子串匹配）",
        ),
    ) -> Dict[str, Any]:
        """审计列表与 CSV 导出共用的一组筛选参数（FastAPI 依赖）。"""
        return {
            "action": action, "operator": operator, "result": result,
            "since": since, "until": until, "keyword": q,
            "prefixes": family_prefixes(family),
        }

    @app.get("/api/audit", tags=["audit"])
    @app.get("/api/alerts/audit", tags=["audit"], include_in_schema=False)
    def list_audit(
        filters: Dict[str, Any] = Depends(_audit_filters),
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        """操作审计（时间倒序，可筛选、分页）。

        所有写操作都留痕：告警管理、场景与拓扑、故障单、变更、维护窗口、通知配置与
        测试通知、手动巡检，以及被门禁拒绝的跨站 / 无令牌写请求（anonymous / rejected）。
        ``facets`` 只按时间和关键字收窄，用来给筛选下拉提供候选与计数。
        """
        store = app.state.store
        page = store.query_audit(limit=limit, offset=offset, **filters)
        facets = store.audit_facets(
            since=filters["since"], until=filters["until"], keyword=filters["keyword"],
        )
        # 每个动作属于哪一族：前端按族汇总下拉里的计数
        facets["actions"] = [
            {**row, "family": family_key(row.get("action"))} for row in facets["actions"]
        ]
        items = []
        for row in page["items"]:
            items.append({
                **row,
                "created_at_iso": iso_time(row.get("created_at")),
                "action_label": action_label(row.get("action")),
                "family": family_key(row.get("action")),
                "operator_label": operator_label(row.get("operator")),
                "result_label": result_label(row.get("result")),
            })
        return {
            "count": len(items),
            "total": page["total"],
            "offset": offset,
            "limit": limit,
            "items": items,
            "facets": {**facets, "latest_at_iso": iso_time(facets.get("latest_at"))},
            "families": families(),
            "labels": {"actions": ACTION_LABELS, "operators": OPERATOR_LABELS},
        }

    @app.get("/api/audit/export.csv", tags=["audit"])
    def export_audit_csv(filters: Dict[str, Any] = Depends(_audit_filters)) -> Response:
        """审计日志导出 CSV（带 BOM，Excel 直接打开中文不乱码；筛选条件与列表一致）。"""
        store = app.state.store
        family_labels = {family["key"]: family["label"] for family in ACTION_FAMILIES}
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["id", "时间", "操作人", "动作", "类型", "对象", "结果", "详情"])
        for offset in range(0, AUDIT_EXPORT_LIMIT, 1000):
            page = store.query_audit(limit=1000, offset=offset, **filters)["items"]
            for row in page:
                key = family_key(row.get("action")) or ""
                writer.writerow([
                    row.get("id"),
                    iso_time(row.get("created_at")) or "-",
                    operator_label(row.get("operator")),
                    action_label(row.get("action")),
                    family_labels.get(key, "-"),
                    (row.get("target") or "").replace("\n", " "),
                    result_label(row.get("result")),
                    (row.get("detail") or "").replace("\r", "").replace("\n", " ")[:500],
                ])
            if len(page) < 1000:
                break
        return Response(
            content="\ufeff" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="audit.csv"'},
        )

    @app.get("/api/detection/rules", tags=["meta"])
    def detection_rules() -> Dict[str, Any]:
        """W3 检测规则目录 + 引擎状态（规则结构化，便于文档/评审核对）。"""
        pipeline = _pipeline()
        status = pipeline.status()
        return {
            "engine": status.get("detection", {}).get("engine"),
            "rules": pipeline.detector.rule_catalog(),  # type: ignore[attr-defined]
            "alert_states": app.state.store.alert_stats(),
            "notes": [
                "恢复判定优先使用 host.ping_status / device.reachabilityStatus 实际状态，",
                "不等待 NC /assurance/health-issues 清除（NC 实测延迟 >3 分钟）。",
                "NC issue 仍在但数据源已恢复时，告警 cleared 会带 stale_source=true。",
                "observed_at=宿主机采集时间（展示用）；source_ts=NC 原始时间（审计用）。",
            ],
        }

    @app.get("/api/metrics/{device_id}", tags=["data"])
    def device_metrics(
        device_id: str,
        limit: int = Query(default=240, ge=1, le=5000),
        metric: Optional[str] = Query(default=None, description="过滤单个指标名，如 if_utilization_pct"),
    ) -> Dict[str, Any]:
        pipeline = _pipeline()
        data = pipeline.snapshot_data()
        known = any(device["id"] == device_id for device in data["devices"])
        points = app.state.store.load_metrics(device_id=device_id, limit=limit, metric=metric)
        return {
            "device_id": device_id,
            "known_device": known,
            "source": "simulator",  # PT 不暴露计数器，指标恒为行为仿真数据
            "physical_constraint": "if_*_bps <= speed_bps（超出会被钳制并标记 clamped）",
            "count": len(points),
            "metrics": points,
        }

    @app.get("/api/drivers", tags=["meta"])
    def drivers_info() -> Dict[str, Any]:
        pipeline = _pipeline()
        return {
            "active": getattr(pipeline.driver, "name", "unknown"),
            "metrics_generator": getattr(pipeline.metrics_driver, "name", None),
            "available": ["netcon", "simulator"],
            "selection": settings.driver,
            "driver_status": pipeline.status().get("driver_status"),
            "signature": {
                "netcon": "GET /network-device, /topology/physical-topology, /host, /assurance/health-issues, /network-health",
                "simulator": "行为模型：分时段负载 + 故障后流量重分布（source=simulator）",
            },
        }

    # ------------------------------------------------------------------ #
    # W9 场景配置（配置驱动 3D 场景；写操作 X-Operator + 审计 + version++）
    # ------------------------------------------------------------------ #
    @app.get("/api/scene", tags=["scene"])
    def get_scene() -> Dict[str, Any]:
        """场景配置（4 楼栋 / 12 设备默认 seed，配置驱动前端渲染）。"""
        return app.state.scene.get_scene()

    @app.get("/api/scene/pending", tags=["scene"])
    def get_scene_pending() -> Dict[str, Any]:
        """待确认新设备：inventory 中存在但 scene_config 未纳管的设备（每轮采集后刷新）。"""
        service = app.state.scene
        payload = service.pending_devices()
        payload["scene_version"] = service.current_version()
        payload["note"] = (
            "inventory 中尚未纳入 scene_config 的设备；含管理 IP/型号/可达性/拓扑连接关系"
            "与五级归属推断前三级结果（topology_neighbor→hostname_keyword→ip_prefix）"
        )
        return payload

    def _scene_http_error(exc: SceneError) -> HTTPException:
        return HTTPException(status_code=getattr(exc, "status_code", 400), detail=str(exc))

    @app.post("/api/scene/buildings", tags=["scene"])
    def add_scene_building(
        request: BuildingCreate,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """新增楼栋（默认 status=pending，确认后才算正式场景）。"""
        operator = normalize_operator(x_operator)
        try:
            return app.state.scene.add_building(
                operator,
                name=request.name,
                position=request.position.model_dump() if request.position else None,
                size=request.size.model_dump() if request.size else None,
                style=request.style,
                status=request.status,
                building_id=request.id,
            )
        except SceneError as exc:
            raise _scene_http_error(exc) from exc

    @app.post("/api/scene/buildings/{building_id}/devices", tags=["scene"])
    def upsert_scene_device(
        building_id: str,
        request: DeviceUpsert,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """新增/更新设备位置（upsert；同楼坐标冲突自动偏移并在响应提示）。"""
        operator = normalize_operator(x_operator)
        try:
            return app.state.scene.upsert_device(
                operator,
                building_id=building_id,
                name=request.name,
                device_type=request.type,
                position=request.position.model_dump() if request.position else None,
                status=request.status,
                source=request.source,
                model=request.model,
                mgmt_ip=request.mgmt_ip,
            )
        except SceneError as exc:
            raise _scene_http_error(exc) from exc

    @app.post("/api/scene/devices/{name}/confirm", tags=["scene"])
    def confirm_scene_device(
        name: str,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """确认新设备（pending → confirmed）。"""
        try:
            return app.state.scene.confirm_device(normalize_operator(x_operator), name)
        except SceneError as exc:
            raise _scene_http_error(exc) from exc

    @app.patch("/api/scene/devices/{name}", tags=["scene"])
    def rename_scene_device(
        name: str,
        request: SceneDeviceRenameRequest,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """重命名场景设备（校验类型前缀/重名；version++ + 审计）。

        - 新名称必须非空且与设备类型前缀一致（pc→PC-、switch→SW-、server→SRV-、
          router→RTR-、ap→AP-、controller→NC/NC-）；
        - 与其它设备重名 → 409；不存在 → 404；非法字符/超长 → 422。
        """
        try:
            return app.state.scene.rename_device(
                normalize_operator(x_operator), name, request.new_name
            )
        except SceneError as exc:
            raise _scene_http_error(exc) from exc

    @app.delete("/api/scene/devices/{name}", tags=["scene"])
    def delete_scene_device(
        name: str,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """删除场景设备位置（版本化 tombstone + 审计）。"""
        try:
            return app.state.scene.delete_device(normalize_operator(x_operator), name)
        except SceneError as exc:
            raise _scene_http_error(exc) from exc

    @app.post("/api/scene/reset", tags=["scene"])
    def reset_scene(
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """重置为默认 4 楼栋 / 12 设备（审计 + version++）。"""
        return app.state.scene.reset(normalize_operator(x_operator))

    # ------------------------------------------------------------------ #
    # 拓扑搭建助手：设计草案 → 生成 PT 配置 → 应用到 3D 场景
    # 写操作自动被状态变更门禁（Origin 白名单）覆盖；operator 记入审计。
    # ------------------------------------------------------------------ #
    def _design_http_error(exc: DesignError) -> HTTPException:
        return HTTPException(status_code=getattr(exc, "status_code", 400), detail=str(exc))

    @app.get("/api/topology-design", tags=["topology-design"])
    def get_topology_design() -> Dict[str, Any]:
        """当前拓扑设计草案（画布/AI 共用；未保存过返回空骨架）。"""
        return app.state.topology_design.get_design()

    @app.post("/api/topology-design", tags=["topology-design"])
    def save_topology_design(
        payload: Dict[str, Any],
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """保存设计草案（轻校验：结构合法即可存；完整性在生成配置时校验）。"""
        try:
            return app.state.topology_design.save_design(
                payload, normalize_operator(x_operator),
                source=str(payload.get("source") or "manual"),
            )
        except DesignError as exc:
            raise _design_http_error(exc) from exc

    @app.post("/api/topology-design/generate", tags=["topology-design"])
    def generate_topology_design(
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """对当前草案跑配置生成器 → 每台设备的 PT 可粘贴 CLI + 设计校验提示 + 预检。"""
        try:
            return app.state.topology_design.generate(normalize_operator(x_operator))
        except DesignError as exc:
            raise _design_http_error(exc) from exc

    @app.post("/api/topology-design/lint", tags=["topology-design"])
    def lint_topology_configs(
        payload: Dict[str, Any],
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """对任意配置文本跑 PT 陷阱预检（手工修改/手写配置后检查是否踩坑）。"""
        configs = payload.get("configs")
        if not isinstance(configs, dict) or not configs:
            raise HTTPException(status_code=400, detail="需要 configs 对象（设备名 -> CLI 文本）")
        return app.state.topology_design.lint(configs)

    @app.post("/api/topology-design/apply", tags=["topology-design"])
    def apply_topology_design(
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """把草案的楼栋/设备应用进 3D 场景（设备 pending，NC 发现后走确认流程）。"""
        try:
            return app.state.topology_design.apply_to_scene(normalize_operator(x_operator))
        except DesignError as exc:
            raise _design_http_error(exc) from exc

    @app.delete("/api/topology-design", tags=["topology-design"])
    def clear_topology_design(
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """清空设计草案（审计 + version++）。"""
        return app.state.topology_design.clear(normalize_operator(x_operator))

    # ------------------------------------------------------------------ #
    # 仿真故障注入（仅 DRIVER=simulator 或启用仿真指标时可用）
    # ------------------------------------------------------------------ #
    @app.post("/api/debug/simulator/link-failure", tags=["debug"])
    def inject_link_failure(payload: Dict[str, Any]) -> Dict[str, Any]:
        simulator = _simulator()
        if simulator is None:
            raise HTTPException(
                status_code=409,
                detail="当前未启用仿真驱动/仿真指标（DRIVER=simulator 或 SIMULATE_METRICS=1 时可用）",
            )
        link_id = str(payload.get("link_id") or "")
        if not link_id:
            raise HTTPException(status_code=422, detail="缺少 link_id")
        ok = simulator.inject_link_failure(link_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未知仿真链路：" + link_id)
        logger.info("仿真故障注入：链路 %s 中断（下一轮采集生效）", link_id)
        return {"ok": True, "failed_links": sorted(simulator.failed_links)}

    @app.post("/api/debug/simulator/device-failure", tags=["debug"])
    def inject_device_failure(payload: Dict[str, Any]) -> Dict[str, Any]:
        simulator = _simulator()
        if simulator is None:
            raise HTTPException(status_code=409, detail="当前未启用仿真驱动")
        device_id = str(payload.get("device_id") or "")
        if not device_id:
            raise HTTPException(status_code=422, detail="缺少 device_id")
        ok = simulator.inject_device_failure(device_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未知仿真设备：" + device_id)
        logger.info("仿真故障注入：设备 %s 不可达（下一轮采集生效）", device_id)
        return {"ok": True, "failed_devices": sorted(simulator.failed_devices)}

    @app.post("/api/debug/simulator/reset", tags=["debug"])
    def reset_simulator_failures() -> Dict[str, Any]:
        simulator = _simulator()
        if simulator is None:
            raise HTTPException(status_code=409, detail="当前未启用仿真驱动")
        simulator.clear_failures()
        logger.info("仿真故障已全部清除（下一轮采集生效）")
        return {"ok": True}

    # ------------------------------------------------------------------ #
    # 安全事件：真实信号（非法接入/位置变化/IP 冲突）+ 仿真演练（ARP/DDoS）
    # ------------------------------------------------------------------ #
    @app.get("/api/security/overview", tags=["security"])
    def security_overview() -> Dict[str, Any]:
        """安全资产计数 + 活跃安全事件 + 当前演练事件（只读）。"""
        store = app.state.store
        return app.state.security.overview(store.load_active_alerts())

    @app.get("/api/security/assets", tags=["security"])
    def list_security_assets(
        status: str = Query(
            default="all", pattern="^(all|known|pending|ignored)$"
        ),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> Dict[str, Any]:
        items = app.state.store.load_security_assets(status=status)[:limit]
        return {"count": len(items), "status": status, "items": items}

    @app.post("/api/security/assets/{mac}/confirm", tags=["security"])
    def confirm_security_asset(
        mac: str,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """确认资产：新主机加入白名单 / 接受当前接入位置（审计）。"""
        try:
            asset = app.state.security.confirm_asset(mac)
        except KeyError:
            raise HTTPException(status_code=404, detail="安全资产不存在：" + mac)
        app.state.store.add_audit(
            normalize_operator(x_operator),
            "security.asset_confirm",
            "security:{}".format(mac.upper()),
            {"status": "known"},
        )
        return {"ok": True, "asset": asset}

    @app.post("/api/security/assets/{mac}/ignore", tags=["security"])
    def ignore_security_asset(
        mac: str,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """忽略资产：不再对它的接入/位置变化告警（审计）。"""
        try:
            asset = app.state.security.ignore_asset(mac)
        except KeyError:
            raise HTTPException(status_code=404, detail="安全资产不存在：" + mac)
        app.state.store.add_audit(
            normalize_operator(x_operator),
            "security.asset_ignore",
            "security:{}".format(mac.upper()),
            {"status": "ignored"},
        )
        return {"ok": True, "asset": asset}

    @app.post("/api/debug/security/arp-spoof", tags=["debug"])
    def inject_security_arp_spoof(
        payload: Dict[str, Any],
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """注入 ARP 欺骗演练事件（仿真，非真实抓包；PT 无 ARP/DAI 日志）。"""
        if not app.state.settings.security_simulation_enabled:
            raise HTTPException(
                status_code=403,
                detail="安全演练注入已关闭（SECURITY_SIMULATION_ENABLED=false）",
            )
        host_ip = str(payload.get("host_ip") or "").strip()
        fake_mac = str(payload.get("fake_mac") or "").strip()
        if not host_ip or not fake_mac:
            raise HTTPException(status_code=422, detail="缺少 host_ip / fake_mac")
        try:
            seconds = float(payload.get("seconds") or 300.0)
            event = app.state.security_sim.inject_arp_spoof(
                host_ip, fake_mac, seconds=min(max(seconds, 1.0), 86400.0)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        app.state.store.add_audit(
            normalize_operator(x_operator),
            "security.simulate_arp_spoof",
            "security:{}".format(host_ip),
            {"fake_mac": fake_mac, "seconds": event.expires_at - time.time()},
        )
        return {"ok": True, "event": event.to_dict()}

    @app.post("/api/debug/security/ddos", tags=["debug"])
    def inject_security_ddos(
        payload: Dict[str, Any],
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """注入 DDoS 流量异常演练事件（仿真；PT 无接口计数器）。"""
        if not app.state.settings.security_simulation_enabled:
            raise HTTPException(
                status_code=403,
                detail="安全演练注入已关闭（SECURITY_SIMULATION_ENABLED=false）",
            )
        device = str(payload.get("device") or "").strip()
        interface = str(payload.get("interface") or "").strip() or None
        if not device:
            raise HTTPException(status_code=422, detail="缺少 device")
        try:
            seconds = float(payload.get("seconds") or 300.0)
            event = app.state.security_sim.inject_ddos(
                device, interface, seconds=min(max(seconds, 1.0), 86400.0)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        app.state.store.add_audit(
            normalize_operator(x_operator),
            "security.simulate_ddos",
            "security:{}".format(device),
            {"interface": interface, "seconds": event.expires_at - time.time()},
        )
        return {"ok": True, "event": event.to_dict()}

    @app.post("/api/debug/security/reset", tags=["debug"])
    def reset_security_simulation(
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """清除全部安全演练事件（告警在下一轮检测自动 cleared）。"""
        cleared = app.state.security_sim.clear()
        app.state.store.add_audit(
            normalize_operator(x_operator),
            "security.simulate_reset",
            "security:simulation",
            {"cleared": cleared},
        )
        return {"ok": True, "cleared": cleared}

    # ------------------------------------------------------------------ #
    # W10 路径追踪（NC flow-analysis；缓存 2 分钟）
    # ------------------------------------------------------------------ #
    @app.post("/api/path-trace", tags=["path-trace"])
    async def path_trace(request: PathTraceRequest) -> Dict[str, Any]:
        """追踪 source_ip → dest_ip 的转发路径（NC flow-analysis 实时结果）。"""
        pipeline = _pipeline()
        return await app.state.path_trace.trace(
            request.source_ip, request.dest_ip, pipeline.snapshot_data()
        )

    # ------------------------------------------------------------------ #
    # W10 告警聚合与根因分组（展示层，不修改告警状态）
    # ------------------------------------------------------------------ #
    @app.get("/api/alerts/groups", tags=["alerts-manage"])
    def list_alert_groups(
        state: str = Query(
            default="active",
            pattern="^(active|cleared|info|all)$",
            description="按告警生命周期过滤：active（默认）/cleared/info/all",
        ),
    ) -> Dict[str, Any]:
        """告警根因分组：同链路/同设备归组，根因优先级
        link_down > device_unreachable > device_offline > host_down；下游
        host/device 告警标记 ``suppressed_by``（仅展示层抑制）。"""
        snapshot = _pipeline().snapshot_data()
        alerts = app.state.store.load_alerts(limit=1000, state=state)
        return build_alert_groups(alerts, snapshot, state=state)

    @app.post("/api/alerts/groups/{group_id}/ack", tags=["alerts-manage"])
    def ack_alert_group(
        group_id: str,
        x_operator: str = Header(default="web-ui", alias="X-Operator"),
    ) -> Dict[str, Any]:
        """整组确认：把该分组内所有成员告警 acknowledged=1（写审计）。"""
        store = app.state.store
        operator = normalize_operator(x_operator)
        snapshot = _pipeline().snapshot_data()
        alerts = store.load_alerts(limit=1000, state="active")
        groups = build_alert_groups(alerts, snapshot, state="active")
        group = next(
            (item for item in groups["groups"] if item["group_id"] == group_id), None
        )
        if group is None:
            store.add_audit(
                operator, "alert.group_ack", group_id,
                {"reason": "not_found"}, result="rejected",
            )
            raise HTTPException(status_code=404, detail="告警分组不存在或已过期")
        member_ids = [
            member.get("id")
            for member in group.get("members", [])
            if member.get("id") is not None
        ]
        acknowledged = store.ack_alerts(member_ids)
        store.add_audit(
            operator,
            "alert.group_ack",
            group_id,
            {
                "root_cause": group.get("root_cause"),
                "root_device_id": group.get("root_device_id"),
                "acknowledged": acknowledged,
            },
        )
        return {
            "ok": True,
            "group_id": group_id,
            "acknowledged": acknowledged,
            "root_cause": group.get("root_cause"),
        }

    # ------------------------------------------------------------------ #
    # W10 Webhook 通知状态 / 测试
    # ------------------------------------------------------------------ #
    @app.get("/api/notify/status", tags=["notify"])
    def notify_status() -> Dict[str, Any]:
        """Webhook 通知配置与发送状态（enabled/type/min_severity/统计）。"""
        return app.state.notify.status()

    @app.post("/api/notify/config", tags=["notify"])
    async def notify_config(raw_request: Request, request: NotifyConfigRequest) -> Dict[str, Any]:
        """运行时更新通知配置（不重启）：校验 → apply_config → 持久化。

        - body 所有字段可选：`enabled` / `webhook_url` / `webhook_type` /
          `min_severity` / `on_recovery`；
        - URL 必须 http(s)，type/severity 非法 → 400（中文错误）；
        - 成功后写 `backend/data/notify_config.json`（gitignore，权限尽量 600），
          下次启动 lifespan 自动加载；
        - 响应只返回 masked URL，不泄露 webhook token。
        """
        changes = _normalize_notify_config_request(request)
        operator = normalize_operator(raw_request.headers.get("x-operator"))
        app.state.store.add_audit(
            operator, "notify.config", "notification",
            {"enabled": request.enabled, "webhook_type": request.webhook_type,
             "min_severity": request.min_severity, "on_recovery": request.on_recovery},
        )
        try:
            status = await app.state.notify.apply_config(**changes)
        except NotifyConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 运行时配置失败给出明确中文错误
            logger.exception("通知运行时配置应用失败")
            raise HTTPException(
                status_code=500, detail="通知配置应用失败：{}".format(exc)
            ) from exc
        try:
            config_path = _persist_notify_config(app.state.notify)
        except OSError as exc:
            logger.exception("通知配置持久化失败")
            raise HTTPException(
                status_code=500,
                detail="通知配置已运行时生效，但持久化失败：{}".format(exc),
            ) from exc
        logger.info(
            "通知配置 API 更新成功：enabled=%s type=%s min_severity=%s on_recovery=%s url=%s "
            "persisted=%s",
            status.get("enabled"),
            status.get("type"),
            status.get("min_severity"),
            status.get("on_recovery"),
            status.get("webhook_url"),
            config_path.name,
        )
        return {
            "ok": True,
            "persisted": True,
            "config_file": config_path.name,
            "status": status,
        }

    @app.post("/api/notify/test", tags=["notify"])
    async def notify_test(
        raw_request: Request,
        request: Optional[NotifyTestRequest] = Body(default=None),
    ) -> Dict[str, Any]:
        """立即发送一条测试 Webhook 消息（可选 kind=test|recovery）。"""
        kind = "test"
        if request is not None and request.kind is not None:
            kind = str(request.kind).strip().lower()
            if kind not in ("test", "recovery"):
                raise HTTPException(
                    status_code=400, detail="kind 只能是 test 或 recovery，收到：{!r}".format(request.kind)
                )
        result = await app.state.notify.send_test(kind)
        result["status"] = app.state.notify.status()
        # 往外部群发消息是对外动作：留痕，发送结果如实记
        app.state.store.add_audit(
            normalize_operator(raw_request.headers.get("x-operator")), "notify.test", "notification",
            {"kind": kind, "sent": bool(result.get("sent"))},
            result="ok" if result.get("sent") else "rejected",
        )
        return result

    # ------------------------------------------------------------------ #
    # WebSocket：连接即推快照，之后由采集流水线广播
    # ------------------------------------------------------------------ #
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await manager.connect(websocket)
        try:
            pipeline = getattr(app.state, "pipeline", None)
            if pipeline is not None:
                await manager.send(
                    websocket, {"type": "snapshot", "data": pipeline.snapshot_data()}
                )
            while True:
                message = await websocket.receive_text()
                # 客户端心跳；也用来让服务端及时发现断连。
                if message.strip().lower() in ("ping", "heartbeat"):
                    await manager.send(websocket, {"type": "pong", "ts": time.time()})
        except WebSocketDisconnect:
            await manager.disconnect(websocket)
        except Exception:  # noqa: BLE001 - 单连接异常不能影响服务
            logger.exception("WebSocket 连接异常")
            await manager.disconnect(websocket)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8000,
        log_level=Settings.from_env().log_level.lower(),
    )
