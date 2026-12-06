# -*- coding: utf-8 -*-
"""W9 管理类 API 请求模型（告警数据管理 / 场景配置）。

响应统一用 dict 组装（便于附带 version/审计信息），请求体用 Pydantic 做基础校验。
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field


class Position2(BaseModel):
    x: float = 0.0
    z: float = 0.0


class Position3(BaseModel):
    x: float = 0.0
    y: Optional[float] = None
    z: float = 0.0


class Size3(BaseModel):
    width: float = 40.0
    depth: float = 30.0
    height: float = 16.0


class BuildingCreate(BaseModel):
    """POST /api/scene/buildings 请求体。"""

    name: str = Field(min_length=1, max_length=80, description="楼栋中文名")
    id: Optional[str] = Field(
        default=None, max_length=64, description="可选自定义 id（默认自动生成 bld-N）"
    )
    position: Optional[Position2] = Field(default=None, description="地面中心坐标 {x,z}")
    size: Optional[Size3] = Field(default=None, description="体块尺寸 {width,depth,height}")
    style: Optional[Dict[str, Any]] = Field(default=None, description="低模风格（颜色/透明度等）")
    status: Literal["pending", "confirmed"] = Field(
        default="pending", description="默认 pending，确认后才算正式场景"
    )


class DeviceUpsert(BaseModel):
    """POST /api/scene/buildings/{id}/devices 请求体（按 name upsert）。"""

    name: str = Field(min_length=1, max_length=120, description="设备名（全局唯一键）")
    type: Optional[str] = Field(
        default="unknown",
        max_length=32,
        description="设备类型：switch/router/server/pc/controller/unknown",
    )
    position: Optional[Position3] = Field(
        default=None, description="世界坐标 {x,y,z}；不传则按楼栋自动落位"
    )
    status: Optional[Literal["pending", "confirmed"]] = Field(
        default=None, description="不传：新设备 pending，已有设备保持原状态"
    )
    source: Optional[str] = Field(default="manual", max_length=32)
    model: Optional[str] = Field(default=None, max_length=120)
    mgmt_ip: Optional[str] = Field(default=None, max_length=64)


class SceneDeviceRenameRequest(BaseModel):
    """PATCH /api/scene/devices/{name} 请求体。"""

    new_name: str = Field(
        min_length=1,
        max_length=64,
        description="新设备名；必须与设备类型前缀一致（pc→PC-、switch→SW- 等）",
    )


class PathTraceRequest(BaseModel):
    """POST /api/path-trace 请求体。"""

    source_ip: str = Field(min_length=1, max_length=64, description="源 IP（如主机/服务器）")
    dest_ip: str = Field(min_length=1, max_length=64, description="目的 IP")


class AlertClearRequest(BaseModel):
    """POST /api/alerts/clear 请求体。"""

    scope: Literal["cleared", "all_cleared"] = Field(
        default="cleared",
        description="cleared=仅已恢复告警；all_cleared=已恢复+info 一次性事件（active 永不删除）",
    )
    before: Optional[float] = Field(
        default=None, description="可选 epoch：仅删除 observed_at < before 的告警"
    )


# --------------------------------------------------------------------------- #
# 真实运维：变更闭环 / 故障单 / 维护窗口
# --------------------------------------------------------------------------- #
class NetworkSettingsChangeRequest(BaseModel):
    """POST /api/changes/settings 请求体：要下发的网络级设置。

    合并语义，只写要改的字段，例如 ``{"patch": {"ntp": {"serverIp": "203.0.113.123"}}}``；
    空字符串表示清空该字段。
    """

    patch: Dict[str, Any] = Field(description="设置组 → 字段 → 值")


class OnboardDeviceRequest(BaseModel):
    """POST /api/changes/onboard 请求体。"""

    ip_address: str = Field(min_length=1, max_length=64, description="设备管理 IP（IPv4）")
    credential_id: Optional[str] = Field(
        default=None, max_length=64, description="NC 的 CLI 凭据 id；不传则用 NC 里第一条"
    )


class IncidentCreateRequest(BaseModel):
    """POST /api/incidents 请求体（人工建单，如电话报障）。"""

    title: str = Field(min_length=1, max_length=200)
    severity: Literal["critical", "warning", "info"] = "warning"
    device_id: Optional[str] = Field(default=None, max_length=120)
    detail: str = Field(default="", max_length=500)
    assignee: Optional[str] = Field(default=None, max_length=64)


class IncidentAckRequest(BaseModel):
    """POST /api/incidents/{id}/ack 请求体。"""

    assignee: Optional[str] = Field(
        default=None, max_length=64, description="责任人；不传则记为操作者本人"
    )
    note: str = Field(default="", max_length=500)


class IncidentAssignRequest(BaseModel):
    """POST /api/incidents/{id}/assign 请求体。"""

    assignee: str = Field(min_length=1, max_length=64)


class IncidentNoteRequest(BaseModel):
    """POST /api/incidents/{id}/notes、/resolve、/close 请求体。"""

    note: str = Field(default="", max_length=1000)


class PostmortemItemRequest(BaseModel):
    """复盘改进项的一条。"""

    text: str = Field(min_length=1, max_length=200)
    done: bool = False


class PostmortemAiRequest(BaseModel):
    """这份结论是否基于 AI 草稿：只记来源，便于事后区分人工撰写与模型生成。"""

    engine: Literal["llm", "template"] = "llm"
    generated_at: Optional[float] = None


class PostmortemSaveRequest(BaseModel):
    """POST /api/incidents/{id}/postmortem 请求体：只传要改的字段，没传的沿用已保存的值。"""

    category: Optional[str] = Field(default=None, max_length=32)
    root_cause: Optional[str] = Field(default=None, max_length=2100)
    what_went_well: Optional[str] = Field(default=None, max_length=2100)
    what_went_wrong: Optional[str] = Field(default=None, max_length=2100)
    action_items: Optional[List[PostmortemItemRequest]] = None
    ai: Optional[PostmortemAiRequest] = None


class MaintenanceWindowRequest(BaseModel):
    """POST/PUT /api/maintenance-windows 请求体。

    ``scope`` 为 ``"all"`` 或 ``{"device_ids": [...], "host_ids": [...], "link_ids": [...]}``；
    时间接受 epoch 秒或 ISO 8601 字符串。
    """

    name: str = Field(min_length=1, max_length=80)
    scope: Union[str, Dict[str, Any]] = Field(default="all")
    starts_at: Union[float, str]
    ends_at: Union[float, str]
    repeat_mode: Literal["none", "daily", "weekly"] = "none"
    enabled: bool = True
    note: str = Field(default="", max_length=500)


class LoginRequest(BaseModel):
    """POST /api/auth/login 请求体。"""

    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    """POST /api/auth/change-password 请求体（自己改自己的）。"""

    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class UserCreateRequest(BaseModel):
    """POST /api/users 请求体（管理员）。"""

    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=1, max_length=128)
    role: Literal["admin", "operator", "viewer"]
    display_name: str = Field(default="", max_length=40)


class UserUpdateRequest(BaseModel):
    """PUT /api/users/{username} 请求体（管理员）：只传要改的字段。"""

    role: Optional[Literal["admin", "operator", "viewer"]] = None
    display_name: Optional[str] = Field(default=None, max_length=40)
    disabled: Optional[bool] = None


class UserPasswordResetRequest(BaseModel):
    """POST /api/users/{username}/password 请求体（管理员重置口令）。"""

    new_password: str = Field(min_length=1, max_length=128)
