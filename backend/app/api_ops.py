# -*- coding: utf-8 -*-
"""真实运维类 API：变更闭环 / 故障单 / 维护窗口。

与 main.py 里"端点都写在 create_app 闭包内"的做法不同，这组端点用 APIRouter 承载
（main.py 已经很长，运维三件套自成一块），服务实例通过 ``request.app.state`` 取，
由 lifespan 创建。Origin / API_TOKEN 门禁是应用级中间件，对这些端点同样生效。

约定
====
- ``X-Operator`` 头记入审计与变更记录；``X-Operator: agent`` 表示 AI 助手发起，
  变更类请求会按 ``AGENT_NETWORK_CHANGES`` 单独把关；
- 被策略或校验拒绝的操作（请求没到 NC）也要进审计，``result="rejected"``；
- 错误一律是中文 ``detail``：403 策略拒绝、409 状态冲突、422 参数不合法、
  502 已提交但失败（详见变更记录）、503 数据源 / NC 不可用。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from app.incidents import (
    IncidentError,
    IncidentService,
    SEVERITY_LABELS,
    STATUS_LABELS,
)
from app.maintenance import MaintenanceService, REPEAT_LABELS, WindowError
from app.nc_changes import ChangeError, ChangeService
from app.ops_report import DEFAULT_WINDOW, ReportError
from app.postmortem import PostmortemError
from app.schemas import (
    IncidentAckRequest,
    IncidentAssignRequest,
    IncidentCreateRequest,
    IncidentNoteRequest,
    MaintenanceWindowRequest,
    NetworkSettingsChangeRequest,
    OnboardDeviceRequest,
    PostmortemSaveRequest,
)

router = APIRouter(tags=["ops"])


def _service(request: Request, name: str) -> Any:
    service = getattr(request.app.state, name, None)
    if service is None:
        raise HTTPException(status_code=503, detail="服务尚未启动")
    return service


def _operator(x_operator: Optional[str] = Header(default=None)) -> str:
    """X-Operator 处理头规范化（与 main.normalize_operator 同口径）。"""
    text = str(x_operator or "").strip()
    return (text or "web-ui")[:64]


def _source(operator: str) -> str:
    """Agent 的动作执行器带 ``X-Operator: agent``，据此把变更来源标成 agent。"""
    return "agent" if operator == "agent" else "web-ui"


def _raise(exc: Exception) -> None:
    raise HTTPException(
        status_code=int(getattr(exc, "status", 400) or 400),
        detail=str(getattr(exc, "message", exc)),
    )


def _rejected(request: Request, operator: str, action: str, exc: Exception) -> None:
    """被策略 / 校验拒绝的写操作也要进审计。"""
    try:
        request.app.state.store.add_audit(
            operator, action, "ops", {"reason": str(getattr(exc, "message", exc))}, result="rejected"
        )
    except Exception:  # noqa: BLE001 - 审计失败不改变原本的错误响应
        pass


# --------------------------------------------------------------------------- #
# 变更闭环
# --------------------------------------------------------------------------- #
@router.get("/api/changes/capabilities")
async def change_capabilities(request: Request) -> Dict[str, Any]:
    """当前能不能下发变更、支持哪几类、为什么不行。"""
    try:
        return await _service(request, "changes").capabilities()
    except ChangeError as exc:
        _raise(exc)
    return {}


@router.get("/api/changes/settings")
async def get_network_settings(request: Request) -> Dict[str, Any]:
    """NC 当前保存的网络级设置（NTP / Syslog / NetFlow / DNS / AAA）。"""
    try:
        return await _service(request, "changes").get_settings()
    except ChangeError as exc:
        _raise(exc)
    return {}


@router.post("/api/changes/settings")
async def apply_network_settings(
    request: Request,
    body: NetworkSettingsChangeRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """下发网络级设置：预检 → PUT → 回读验证 → 不一致自动回滚。

    返回变更记录（``status=verified``）；失败返回 502，原因与回滚结果写在 detail 里。
    """
    operator = _operator(x_operator)
    try:
        return await _service(request, "changes").apply_network_settings(
            body.patch, operator=operator, source=_source(operator)
        )
    except ChangeError as exc:
        if exc.status != 502:  # 502 时服务已把全过程写进变更记录
            _rejected(request, operator, "change.apply", exc)
        _raise(exc)
    return {}


@router.post("/api/changes/onboard")
async def onboard_device(
    request: Request,
    body: OnboardDeviceRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """把设备加入 NC 纳管（POST /network-device），等待 NC 完成发现后回读确认。"""
    operator = _operator(x_operator)
    try:
        return await _service(request, "changes").onboard_device(
            body.ip_address, credential_id=body.credential_id,
            operator=operator, source=_source(operator),
        )
    except ChangeError as exc:
        if exc.status != 502:
            _rejected(request, operator, "change.onboard", exc)
        _raise(exc)
    return {}


@router.get("/api/changes")
async def list_changes(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
) -> Dict[str, Any]:
    """变更历史（时间倒序）。"""
    return {"changes": _service(request, "changes").list_changes(limit=limit)}


@router.get("/api/changes/{change_id}")
async def get_change(request: Request, change_id: int) -> Dict[str, Any]:
    record = _service(request, "changes").get_change(change_id)
    if record is None:
        raise HTTPException(status_code=404, detail="变更记录不存在：#{}".format(change_id))
    return record


@router.post("/api/changes/{change_id}/rollback")
async def rollback_change(
    request: Request,
    change_id: int,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """回滚一条变更：恢复为变更前的值并回读验证（按后进先出）。"""
    operator = _operator(x_operator)
    try:
        return await _service(request, "changes").rollback(
            change_id, operator=operator, source=_source(operator)
        )
    except ChangeError as exc:
        if exc.status != 502:
            _rejected(request, operator, "change.rollback", exc)
        _raise(exc)
    return {}


# --------------------------------------------------------------------------- #
# 故障单
# --------------------------------------------------------------------------- #
@router.get("/api/incidents")
async def list_incidents(
    request: Request,
    status: Optional[str] = Query(
        default=None, pattern="^(open|acknowledged|resolved|closed|open,acknowledged|all)$",
        description="按状态过滤；open,acknowledged = 未处理；不传 = 全部",
    ),
    limit: int = Query(default=100, ge=1, le=1000),
) -> Dict[str, Any]:
    service: IncidentService = _service(request, "incidents")
    rows = service.list(None if status in (None, "all") else status, limit=limit)
    return {
        "count": len(rows),
        "status": status,
        "incidents": rows,
        "metrics": service.metrics(hours=24.0),
        "status_labels": STATUS_LABELS,
        "severity_labels": SEVERITY_LABELS,
    }


@router.get("/api/incidents/metrics")
async def incident_metrics(
    request: Request,
    hours: float = Query(default=24.0, gt=0, le=24 * 30),
) -> Dict[str, Any]:
    """MTTA / MTTR / SLA 达成率等（统计窗口内建的故障单）。"""
    return _service(request, "incidents").metrics(hours=hours)


@router.post("/api/incidents")
async def create_incident(
    request: Request,
    body: IncidentCreateRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """人工建单（电话 / 口头报障，没有对应告警）。"""
    try:
        return _service(request, "incidents").create_manual(
            title=body.title, severity=body.severity, device_id=body.device_id,
            detail=body.detail, operator=_operator(x_operator), assignee=body.assignee,
        )
    except IncidentError as exc:
        _rejected(request, _operator(x_operator), "incident.create", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/close-resolved")
async def close_resolved_incidents(
    request: Request,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """一键关闭全部已解决的故障单；返回关闭数量。"""
    return {"closed": _service(request, "incidents").close_resolved(operator=_operator(x_operator))}


@router.get("/api/incidents/{incident_id}")
async def get_incident(request: Request, incident_id: int) -> Dict[str, Any]:
    try:
        return _service(request, "incidents").get(incident_id)
    except IncidentError as exc:
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/ack")
async def acknowledge_incident(
    request: Request,
    incident_id: int,
    body: IncidentAckRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """认领（open → acknowledged）；可同时指定责任人。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "incidents").acknowledge(
            incident_id, operator=operator, assignee=body.assignee, note=body.note
        )
    except IncidentError as exc:
        _rejected(request, operator, "incident.ack", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/assign")
async def assign_incident(
    request: Request,
    incident_id: int,
    body: IncidentAssignRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """分派责任人。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "incidents").assign(
            incident_id, operator=operator, assignee=body.assignee
        )
    except IncidentError as exc:
        _rejected(request, operator, "incident.assign", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/resolve")
async def resolve_incident(
    request: Request,
    incident_id: int,
    body: IncidentNoteRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """标记解决（open / acknowledged → resolved）；``note`` 写处理结论。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "incidents").resolve(incident_id, operator=operator, note=body.note)
    except IncidentError as exc:
        _rejected(request, operator, "incident.resolve", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/close")
async def close_incident(
    request: Request,
    incident_id: int,
    body: IncidentNoteRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """关闭（resolved → closed）；可补充结单说明。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "incidents").close(incident_id, operator=operator, note=body.note)
    except IncidentError as exc:
        _rejected(request, operator, "incident.close", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/notes")
async def add_incident_note(
    request: Request,
    incident_id: int,
    body: IncidentNoteRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """追加一条处理备注（写进时间线）。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "incidents").add_note(incident_id, operator=operator, note=body.note)
    except IncidentError as exc:
        _rejected(request, operator, "incident.note", exc)
        _raise(exc)
    return {}


# --------------------------------------------------------------------------- #
# 故障复盘
# --------------------------------------------------------------------------- #
@router.get("/api/incidents/{incident_id}/postmortem")
async def get_postmortem(request: Request, incident_id: int) -> Dict[str, Any]:
    """复盘文档：``facts``（事实，由平台数据现算）+ ``review``（判断，人工确认后保存）。

    只有已解决 / 已关闭的故障单能复盘；没解决的单先看时间线。
    """
    try:
        return _service(request, "postmortem").document(incident_id)
    except (PostmortemError, IncidentError) as exc:
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/postmortem")
async def save_postmortem(
    request: Request,
    incident_id: int,
    body: PostmortemSaveRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """保存复盘的"判断"部分（只传要改的字段也行）；写时间线和审计，返回完整文档。"""
    operator = _operator(x_operator)
    try:
        return _service(request, "postmortem").save(
            incident_id, patch=body.model_dump(exclude_unset=True), operator=operator
        )
    except (PostmortemError, IncidentError) as exc:
        _rejected(request, operator, "incident.postmortem.save", exc)
        _raise(exc)
    return {}


@router.post("/api/incidents/{incident_id}/postmortem/draft")
async def draft_postmortem(
    request: Request,
    incident_id: int,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """生成复盘草稿（不保存）：大模型给不出合格结果时用规则模板，``engine`` 说明来源。"""
    operator = _operator(x_operator)
    try:
        draft = await _service(request, "postmortem").draft(incident_id)
    except (PostmortemError, IncidentError) as exc:
        _rejected(request, operator, "incident.postmortem.draft", exc)
        _raise(exc)
    # 出草稿会调用大模型，留痕便于核对用量
    request.app.state.store.add_audit(
        operator, "incident.postmortem.draft", "incident:{}".format(incident_id),
        {"engine": draft.get("engine")},
    )
    return draft


@router.get("/api/incidents/{incident_id}/postmortem/export.md")
async def export_postmortem(request: Request, incident_id: int) -> Response:
    """复盘导出为 Markdown 文件。"""
    try:
        content = _service(request, "postmortem").markdown(incident_id)
    except (PostmortemError, IncidentError) as exc:
        _raise(exc)
    return Response(
        content=content or "",
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": "attachment; filename=postmortem-{}.md".format(incident_id),
        },
    )


# --------------------------------------------------------------------------- #
# 维护窗口
# --------------------------------------------------------------------------- #
@router.get("/api/maintenance-windows")
async def list_maintenance_windows(request: Request) -> Dict[str, Any]:
    """维护窗口列表（含"是否进行中""下一次窗口"）。"""
    service: MaintenanceService = _service(request, "maintenance")
    windows = service.list_windows()
    return {
        "count": len(windows),
        "active": sum(1 for window in windows if window.get("active_now")),
        "windows": windows,
        "repeat_labels": REPEAT_LABELS,
    }


@router.post("/api/maintenance-windows")
async def create_maintenance_window(
    request: Request,
    body: MaintenanceWindowRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    operator = _operator(x_operator)
    try:
        return _service(request, "maintenance").save_window(
            body.model_dump(), operator=operator
        )
    except WindowError as exc:
        _rejected(request, operator, "maintenance.save", exc)
        _raise(exc)
    return {}


@router.put("/api/maintenance-windows/{window_id}")
async def update_maintenance_window(
    request: Request,
    window_id: int,
    body: MaintenanceWindowRequest,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    operator = _operator(x_operator)
    try:
        return _service(request, "maintenance").save_window(
            body.model_dump(), window_id, operator=operator
        )
    except WindowError as exc:
        _rejected(request, operator, "maintenance.update", exc)
        _raise(exc)
    return {}


@router.delete("/api/maintenance-windows/{window_id}")
async def delete_maintenance_window(
    request: Request,
    window_id: int,
    x_operator: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    operator = _operator(x_operator)
    try:
        deleted = _service(request, "maintenance").delete_window(window_id, operator=operator)
    except WindowError as exc:
        _rejected(request, operator, "maintenance.delete", exc)
        _raise(exc)
    return {"deleted": deleted, "id": window_id}


# --------------------------------------------------------------------------- #
# 运维报表
# --------------------------------------------------------------------------- #
@router.get("/api/reports/ops")
async def ops_report(
    request: Request,
    window: str = Query(default=DEFAULT_WINDOW, description="统计窗口：24h / 7d / 30d"),
) -> Dict[str, Any]:
    """运维报表：可用率与观测覆盖、故障单与复盘、变更、告警、维护窗口、被拒请求。

    纯计算，不经过大模型；可用率的分母是平台实际采到数据的时间，口径见 ``notes``。
    """
    try:
        return _service(request, "reports").build(window)
    except ReportError as exc:
        _raise(exc)
    return {}


@router.get("/api/reports/ops/export.md")
async def export_ops_report(
    request: Request,
    window: str = Query(default=DEFAULT_WINDOW, description="统计窗口：24h / 7d / 30d"),
) -> Response:
    """报表导出为 Markdown 文件（与页面是同一份数据）。"""
    try:
        content = _service(request, "reports").markdown(window)
    except ReportError as exc:
        _raise(exc)
    return Response(
        content=content or "",
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=ops-report-{}.md".format(window)},
    )
