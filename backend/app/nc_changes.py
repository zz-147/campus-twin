# -*- coding: utf-8 -*-
"""真实变更闭环：预检 → 下发（NC 北向 API）→ 回读验证 → 不一致自动回滚。

这一层做什么
============
PT Network Controller 的北向 API 里有两类**会改到设备状态**的写入能力，本模块把它们
包成"可审计、可验证、可回滚"的变更：

- ``PUT /wan/network-wide-setting``：网络级设置（NTP / Syslog / NetFlow / DNS / AAA），
  下发后被管设备的 running-config 随之变化（2026-12-05 在 PT 9.0.0 + campus-v2 上实测）；
- ``POST /network-device``：带凭据把设备加入 NC 纳管。

接口语义（都来自实测，改动这里之前先在真实 NC 上复测）：

- PUT 是**合并**语义：省略的字段不会变，提交 ``{}`` 什么也不清；清空要提交空字符串。
- DELETE 必须带 ``Content-Type: application/json``，否则 500。
- API 读不到设备 running-config，所以"回读验证"核对的是 NC 侧保存值与请求是否一致；
  设备侧是否生效要在设备 CLI 上人工确认（README 如实说明这一点）。

QoS 策略接口（``/policy*``）在该版本返回畸形响应，本模块不提供。

安全闸门
========
- ``NC_WRITE_ENABLED=false``：所有写入口抛 :class:`ChangeBlocked`（接口层 403）；
- ``source="agent"``（AI 助手发起）默认被拒绝，需 ``AGENT_NETWORK_CHANGES=true``；
- 每次变更落 ``change_records``（含变更前值）并写审计；验证不过自动回滚，回滚同样回读验证。
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .collectors.netcon import NetconError
from .config import Settings
from .store import Store

logger = logging.getLogger(__name__)

SETTINGS_PATH = "wan/network-wide-setting"
DEVICES_PATH = "network-device"
DEVICE_BY_IP_PATH = "network-device/ip-address/{}"
CREDENTIALS_PATH = "global-credential/cli"
DISCOVERY_PATH = "discovery/{}"
# 纳管提交后等待 NC 完成发现的时间；超时不算失败，记为 unverified（待确认）
ONBOARD_WAIT_SECONDS = 20.0
MAX_LIST_ITEMS = 8
# PT NC 的 DELETE 不带请求体也要求这个头，否则 500 "Content type '' not supported"
JSON_HEADERS = {"Content-Type": "application/json"}

STATUS_LABELS = {
    "applying": "下发中",
    "verified": "已验证",
    "failed": "失败",
    "unverified": "待确认",
    "rolled_back": "已回滚",
    "rollback_failed": "回滚失败",
}
KIND_LABELS = {
    "network_settings": "网络级设置",
    "onboard_device": "设备纳管",
}
SOURCE_LABELS = {"web-ui": "页面操作", "agent": "AI 助手", "api": "API 调用"}


# ---------------------------------------------------------------------- #
# 异常：status 是接口层应该返回的 HTTP 状态码
# ---------------------------------------------------------------------- #
class ChangeError(Exception):
    status = 400

    def __init__(self, message: str, *, change_id: Optional[int] = None) -> None:
        super().__init__(message)
        self.message = message
        self.change_id = change_id


class ChangeBlocked(ChangeError):
    """平台策略拒绝（总开关关闭 / AI 发起未授权）——请求没有到达 NC。"""

    status = 403


class ChangeInvalid(ChangeError):
    """请求内容不合法（IP / 端口 / 字段）——请求没有到达 NC。"""

    status = 422


class ChangeConflict(ChangeError):
    """与当前状态冲突（设备已在清单、回滚顺序不对）——请求没有到达 NC。"""

    status = 409


class ChangeUnavailable(ChangeError):
    """数据源不支持变更，或 NC 不可达。"""

    status = 503


class ChangeFailed(ChangeError):
    """已提交但没成功：验证不过且自动回滚未恢复，或 NC 拒绝。"""

    status = 502


# ---------------------------------------------------------------------- #
# 设置模型
# ---------------------------------------------------------------------- #
# 设置组 → ((字段名, 中文名, 类型), ...)。类型：ip / port / text / secret。
# secret = 共享密钥：平台既不支持修改也不回显、不落库，只用于识别该字段。
SETTING_FIELDS: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "ntp": (("serverIp", "NTP 服务器", "ip"),),
    "syslog": (("serverIp", "Syslog 服务器", "ip"),),
    "netflow": (
        ("reflectionIp", "NetFlow 采集器", "ip"),
        ("port", "NetFlow 端口", "port"),
    ),
    "dns": (("ipAddress", "DNS 地址", "ip"), ("name", "域名", "text")),
    "aaa": (("ipAddress", "AAA 服务器", "ip"), ("key", "共享密钥", "secret")),
}
LIST_GROUPS = ("syslog", "dns")
GROUP_LABELS = {"ntp": "NTP", "syslog": "Syslog", "netflow": "NetFlow", "dns": "DNS", "aaa": "AAA"}
# 平台可读可写的字段（去掉 secret）
MANAGEABLE: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    group: tuple(f for f in fields if f[2] != "secret")
    for group, fields in SETTING_FIELDS.items()
}
MANAGEABLE_GROUPS = tuple(MANAGEABLE)
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def _valid_ip(value: str) -> bool:
    match = _IPV4_RE.match(value or "")
    return bool(match) and all(0 <= int(part) <= 255 for part in match.groups())


def _field_label(group: str, field: str) -> str:
    for name, label, _ in MANAGEABLE[group]:
        if name == field:
            return label
    return field


def _empty_item(group: str) -> Dict[str, str]:
    """一个组"全部清空"的形态；列表组用它表示清空（空数组的语义未实测，不用）。"""
    return {name: "" for name, _, _ in MANAGEABLE[group]}


def _check_value(label: str, kind: str, value: Any) -> Any:
    """校验单个字段；空字符串合法（表示清空）。"""
    if kind == "port":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ChangeInvalid("{}必须是 1~65535 的整数".format(label))
        text = str(value).strip()
        if not text.isdigit() or not 1 <= int(text) <= 65535:
            raise ChangeInvalid("{}必须是 1~65535 的整数：{}".format(label, text))
        return int(text)
    if not isinstance(value, str):
        raise ChangeInvalid("{}必须是字符串".format(label))
    text = value.strip()
    if text and kind == "ip" and not _valid_ip(text):
        raise ChangeInvalid("{}不是合法的 IPv4 地址：{}".format(label, text))
    if len(text) > 128 or any(ord(ch) < 32 for ch in text):
        raise ChangeInvalid("{}含有控制字符或超过 128 个字符".format(label))
    return text


def _clean_item(group: str, item: Dict[str, Any], *, fill: bool = True) -> Dict[str, Any]:
    """校验一个组 / 列表项的字段。

    ``fill=True``（列表项）把没给的字段补成空字符串；``fill=False``（标量组）只保留
    提交的字段——PUT 是合并语义，补空等于顺手把用户没提的字段清空。
    """
    spec = {name: (label, kind) for name, label, kind in SETTING_FIELDS[group]}
    cleaned = _empty_item(group) if fill else {}
    for name, value in item.items():
        if name not in spec:
            raise ChangeInvalid("{}不支持的字段：{}".format(GROUP_LABELS[group], name))
        label, kind = spec[name]
        if kind == "secret":
            raise ChangeInvalid("{}不支持经平台修改，请在 NC 管理页操作".format(label))
        cleaned[name] = _check_value(label, kind, value)
    return cleaned


def validate_patch(patch: Any) -> Dict[str, Any]:
    """校验并规整变更内容；任何一项不合法都抛 ChangeInvalid（请求不会到达 NC）。

    返回 ``{组: {字段: 值}}``，列表组为 ``[{字段: 值}]``。空字符串表示清空。
    """
    if not isinstance(patch, dict) or not patch:
        raise ChangeInvalid("变更内容不能为空")
    clean: Dict[str, Any] = {}
    for group, value in patch.items():
        if group not in MANAGEABLE:
            raise ChangeInvalid("不支持的设置组：{}".format(group))
        if group in LIST_GROUPS:
            if not isinstance(value, list):
                raise ChangeInvalid("{}必须是服务器列表".format(GROUP_LABELS[group]))
            items = []
            for item in value:
                if not isinstance(item, dict):
                    raise ChangeInvalid("{}列表的每一项都必须是对象".format(GROUP_LABELS[group]))
                cleaned = _clean_item(group, item)
                if any(v != "" for v in cleaned.values()):
                    items.append(cleaned)
            if len(items) > MAX_LIST_ITEMS:
                raise ChangeInvalid("{}最多配置 {} 项".format(GROUP_LABELS[group], MAX_LIST_ITEMS))
            clean[group] = items if items else [_empty_item(group)]
        else:
            if not isinstance(value, dict) or not value:
                raise ChangeInvalid("{}的取值必须是非空对象".format(GROUP_LABELS[group]))
            clean[group] = _clean_item(group, value, fill=False)
    return clean


def _norm_value(kind: str, value: Any) -> Any:
    """把 NC 返回的字段值规整成与 validate_patch 相同的形态（端口转 int，其余转 str）。"""
    if value is None:
        return "" if kind != "port" else ""
    if kind == "port":
        text = str(value).strip()
        return int(text) if text.isdigit() else text
    return str(value).strip()


def normalize_settings(raw: Any) -> Dict[str, Any]:
    """把 NC 的 network-wide-setting 规整为 ``{组: {字段: 值} | [{字段: 值}]}``，缺失的组补空。"""
    doc = raw if isinstance(raw, dict) else {}
    out: Dict[str, Any] = {}
    for group, fields in MANAGEABLE.items():
        value = doc.get(group)
        if group in LIST_GROUPS:
            items: List[Dict[str, Any]] = []
            for item in value if isinstance(value, list) else []:
                if not isinstance(item, dict):
                    continue
                entry = {name: _norm_value(kind, item.get(name)) for name, _, kind in fields}
                if any(v != "" for v in entry.values()):
                    items.append(entry)
            out[group] = items
        else:
            source = value if isinstance(value, dict) else {}
            out[group] = {
                name: _norm_value(kind, source.get(name)) for name, _, kind in fields
            }
    return out


def expected_after(before: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """按合并语义推演下发后的完整设置（用于回读比对）。"""
    expected = copy.deepcopy(before)
    for group, value in patch.items():
        if group in LIST_GROUPS:
            expected[group] = copy.deepcopy(value)
        else:
            expected[group] = {**expected[group], **value}
    return expected


def _canon_list(items: Any) -> List[Tuple[Tuple[str, Any], ...]]:
    rows = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and any(v != "" for v in item.values()):
            rows.append(tuple(sorted((k, v) for k, v in item.items())))
    return rows


def _show(value: Any) -> str:
    """把字段值 / 列表写成一行可读文本（验证不一致的原因里用）。"""
    if isinstance(value, list):
        items = ["/".join(str(v) for v in item.values() if v != "") for item in value]
        return "[" + "，".join(items) + "]" if items else "（空）"
    return str(value) if value not in ("", None) else "（空）"


def verify_settings(
    expected: Dict[str, Any], actual: Dict[str, Any], patch: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    """只比对这次触及的组 / 字段（PUT 是合并语义，未触及的字段不在验证范围内）。"""
    mismatches: List[str] = []
    for group, value in patch.items():
        if group in LIST_GROUPS:
            want, got = _canon_list(expected[group]), _canon_list(actual[group])
            if want != got:
                mismatches.append(
                    "{}：期望 {}，实际 {}".format(GROUP_LABELS[group], _show(value), _show(actual[group]))
                )
        else:
            for name in value:
                if expected[group].get(name) != actual[group].get(name):
                    mismatches.append(
                        "{}：期望 {}，实际 {}".format(
                            _field_label(group, name),
                            expected[group].get(name) or "（空）",
                            actual[group].get(name) or "（空）",
                        )
                    )
    return not mismatches, mismatches


def diff_settings(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    """两组设置之间的差异行（页面预览 / 变更详情用）。"""
    rows: List[Dict[str, Any]] = []
    for group in MANAGEABLE_GROUPS:
        label = GROUP_LABELS[group]
        if group in LIST_GROUPS:
            if _canon_list(before[group]) != _canon_list(after[group]):
                rows.append({
                    "group": group, "groupLabel": label, "field": "", "fieldLabel": label + " 列表",
                    "before": _show(before[group]), "after": _show(after[group]),
                })
        else:
            for name, field_label, _ in MANAGEABLE[group]:
                if before[group].get(name) != after[group].get(name):
                    rows.append({
                        "group": group, "groupLabel": label, "field": name, "fieldLabel": field_label,
                        "before": before[group].get(name) or "", "after": after[group].get(name) or "",
                    })
    return rows


def describe_patch(patch: Dict[str, Any]) -> str:
    """变更标题用的可读摘要，例如 "NTP 服务器=203.0.113.123"。"""
    parts: List[str] = []
    for group, value in patch.items():
        if group in LIST_GROUPS:
            shown = [
                "，".join("{}={}".format(_field_label(group, n), v) for n, v in item.items() if v != "")
                for item in value if any(v != "" for v in item.values())
            ]
            parts.append("{}=[{}]".format(GROUP_LABELS[group], "；".join(shown) or "清空"))
        else:
            parts.append("，".join(
                "{}={}".format(_field_label(group, n), v or "清空") for n, v in value.items()
            ))
    return "；".join(parts)


def setting_schema() -> List[Dict[str, Any]]:
    """给前端 / Agent 渲染表单用的结构描述。"""
    return [
        {
            "id": group,
            "label": GROUP_LABELS[group],
            "list": group in LIST_GROUPS,
            "fields": [{"name": name, "label": label, "type": kind} for name, label, kind in fields],
        }
        for group, fields in MANAGEABLE.items()
    ]


def _restore_patch(before: Dict[str, Any], groups: List[str]) -> Dict[str, Any]:
    """把指定组恢复成 before 的 patch；列表组原来为空时用"清空"形态。"""
    patch: Dict[str, Any] = {}
    for group in groups:
        if group not in MANAGEABLE:
            continue
        if group in LIST_GROUPS:
            patch[group] = copy.deepcopy(before[group]) or [_empty_item(group)]
        else:
            patch[group] = {name: before[group][name] for name, _, _ in MANAGEABLE[group]}
    return patch


def _unwrap(doc: Any) -> Any:
    """NC 多数响应包在 response 里，少数端点（按 IP 查设备）直接返回裸对象。"""
    if isinstance(doc, dict) and "response" in doc:
        return doc["response"]
    return doc


def _history(result: Optional[Dict[str, Any]], event: str, operator: str, detail: str = "") -> Dict[str, Any]:
    out = dict(result or {})
    items = list(out.get("history") or [])
    items.append({"at": time.time(), "event": event, "operator": operator, "detail": detail})
    out["history"] = items
    return out


def _is_managed(device: Dict[str, Any]) -> bool:
    status = str(device.get("inventoryStatusDetail") or device.get("collectionStatus") or "")
    return status.strip().lower() == "managed"


HISTORY_LABELS = {
    "created": "预检通过，开始下发",
    "submitted": "NC 已受理",
    "verified": "回读验证通过",
    "failed": "下发失败",
    "unverified": "已受理，等待纳管结果",
    "auto_rollback": "验证不一致，自动回滚",
    "rollback_verified": "回滚后回读验证通过",
    "rollback_failed": "回滚后回读验证未通过",
    "manual_rollback": "人工发起回滚",
}


class ChangeService:
    """把"下发网络级设置 / 纳管设备"包成可审计、可验证、可回滚的变更。

    所有写操作经同一把 ``asyncio.Lock`` 串行化：两个人的变更交错下发时，
    "变更前值"和回读结果才不会被对方污染。
    """

    name = "changes"
    PROBE_TTL = 15.0

    def __init__(self, store: Store, settings: Settings, driver: Any, notify: Any = None) -> None:
        self.store = store
        self.settings = settings
        self.driver = driver
        self.notify = notify
        self._lock = asyncio.Lock()
        self._probe: Tuple[float, bool] = (0.0, False)
        # 供 /api/health 观测
        self.apply_count = 0
        self.rollback_count = 0
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ #
    # 门禁与底层请求
    # ------------------------------------------------------------------ #
    def _driver_name(self) -> str:
        return str(getattr(self.driver, "name", "") or "")

    def _require_write(self, source: str) -> None:
        if not self.settings.nc_write_enabled:
            raise ChangeBlocked("变更功能已关闭（NC_WRITE_ENABLED=false），平台当前为只读")
        if source == "agent" and not self.settings.agent_network_changes:
            raise ChangeBlocked(
                "AI 助手发起的网络变更未启用：AI 只能提议，请由人在变更管理页执行"
                "（AGENT_NETWORK_CHANGES=true 可开启）"
            )
        if not self._supported():
            raise ChangeUnavailable(
                "当前数据源为 {}，不支持变更（需要真实 NC，driver=netcon）".format(
                    self._driver_name() or "未知"
                )
            )

    def _supported(self) -> bool:
        return (
            self._driver_name() == "netcon"
            and callable(getattr(self.driver, "admin_request", None))
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            doc = await self.driver.admin_request(method, path, **kwargs)
        except NetconError as exc:
            raise ChangeUnavailable("NC 请求失败（{} /{}）：{}".format(method, path, exc)) from exc
        self._probe = (time.time(), True)
        return doc

    async def _read_settings(self) -> Dict[str, Any]:
        doc = await self._request("GET", SETTINGS_PATH)
        return normalize_settings(_unwrap(doc))

    async def nc_reachable(self) -> bool:
        """NC 是否可写（GET 设置接口成功即认为可达）；结果缓存 PROBE_TTL 秒。"""
        if not self._supported():
            return False
        at, ok = self._probe
        if time.time() - at < self.PROBE_TTL:
            return ok
        try:
            await self._read_settings()
            return True
        except ChangeError as exc:
            self._probe = (time.time(), False)
            self.last_error = exc.message
            return False

    async def _lookup_device(self, ip: str) -> Optional[Dict[str, Any]]:
        """按管理 IP 查设备；不在清单里（或暂时查不到）返回 None。"""
        try:
            doc = _unwrap(await self._request("GET", DEVICE_BY_IP_PATH.format(ip)))
        except ChangeError:
            return None
        return doc if isinstance(doc, dict) and doc.get("managementIpAddress") else None

    async def _default_credential(self) -> str:
        doc = _unwrap(await self._request("GET", CREDENTIALS_PATH))
        for row in doc if isinstance(doc, list) else []:
            credential_id = str((row or {}).get("id") or "").strip()
            if credential_id:
                return credential_id
        raise ChangeInvalid("NC 中没有可用的 CLI 凭据，请先在 NC 里添加")

    def _emit(self, event: str, title: str, record: Dict[str, Any]) -> None:
        enqueue = getattr(self.notify, "enqueue_event", None)
        if enqueue is None:
            return
        try:
            enqueue({
                "event": event,
                "title": title,
                "lines": [
                    "变更 #{}：{}".format(record.get("id"), record.get("title")),
                    "发起：{}（{}）".format(record.get("operator"), SOURCE_LABELS.get(record.get("source"), record.get("source"))),
                    "状态：{}".format(STATUS_LABELS.get(record.get("status"), record.get("status"))),
                ],
            })
        except Exception:  # noqa: BLE001 - 通知失败不能影响变更结果
            logger.warning("变更事件通知失败", exc_info=True)

    # ------------------------------------------------------------------ #
    # 能力与当前值
    # ------------------------------------------------------------------ #
    async def capabilities(self) -> Dict[str, Any]:
        reasons: List[str] = []
        if not self.settings.nc_write_enabled:
            reasons.append("变更总开关已关闭（NC_WRITE_ENABLED=false）")
        driver_name = self._driver_name()
        if not self._supported():
            reasons.append("当前数据源为 {}，变更需要真实 NC（driver=netcon）".format(driver_name or "未知"))
        reachable = await self.nc_reachable()
        if self._supported() and not reachable:
            reasons.append("NC 不可达或认证失败，暂时无法下发变更")
        return {
            "available": not reasons,
            "reasons": reasons,
            "driver": driver_name,
            "nc_reachable": reachable,
            "write_enabled": self.settings.nc_write_enabled,
            "agent_allowed": self.settings.agent_network_changes,
            "kinds": [
                {
                    "kind": "network_settings",
                    "label": KIND_LABELS["network_settings"],
                    "available": not reasons,
                    "groups": setting_schema(),
                },
                {
                    "kind": "onboard_device",
                    "label": KIND_LABELS["onboard_device"],
                    "available": not reasons,
                },
                {
                    "kind": "qos_policy",
                    "label": "QoS 策略",
                    "available": False,
                    "note": "PT 9.0.0 的 NC 该组接口返回畸形响应，不可用",
                },
            ],
            "limits": [
                "回读验证核对的是 NC 侧保存值；设备 running-config 是否生效需在设备上人工确认",
                "PUT 为合并语义：只改提交的字段；清空请提交空字符串",
                "AAA 共享密钥与 QoS 策略不支持经平台修改",
            ],
        }

    async def get_settings(self) -> Dict[str, Any]:
        current = await self._read_settings()
        return {
            "settings": current,
            "schema": setting_schema(),
            "labels": GROUP_LABELS,
            "writable": self.settings.nc_write_enabled,
        }

    # ------------------------------------------------------------------ #
    # 下发网络级设置
    # ------------------------------------------------------------------ #
    async def apply_network_settings(
        self, patch: Any, *, operator: str = "web-ui", source: str = "web-ui"
    ) -> Dict[str, Any]:
        self._require_write(source)
        clean = validate_patch(patch)
        async with self._lock:
            before = await self._read_settings()
            if not diff_settings(before, expected_after(before, clean)):
                raise ChangeInvalid("目标值与当前值相同，无需下发")
            change_id = self.store.create_change({
                "operator": operator,
                "source": source,
                "kind": "network_settings",
                "title": "下发网络级设置：{}".format(describe_patch(clean)),
                "status": "applying",
                "payload": clean,
                "before": before,
            })
            self.store.add_audit(
                operator, "change.apply", "change:{}".format(change_id),
                {"kind": "network_settings", "source": source, "patch": clean},
            )
            result = _history(None, "created", operator, describe_patch(clean))
            after: Optional[Dict[str, Any]] = None
            error = ""
            put_done = False
            try:
                await self._request("PUT", SETTINGS_PATH, json_body=clean)
                put_done = True
                after = await self._read_settings()
            except ChangeError as exc:
                error = exc.message
            # PUT 请求本身报错（而不是回读失败）：NC 大概率没改过，回滚确认后记 failed 而非 rolled_back
            put_raised = not put_done
            mismatches = (
                [] if after is None
                else verify_settings(expected_after(before, clean), after, clean)[1]
            )
            if after is not None and not mismatches:
                self.apply_count += 1
                record = self.store.update_change(
                    change_id,
                    status="verified",
                    result=_history(
                        {**result, "after": after}, "verified", operator, "回读与请求一致"
                    ),
                )
                self.store.add_audit(
                    operator, "change.verify", "change:{}".format(change_id), {"verified": True}
                )
                self._emit("change_verified", "变更已下发并通过回读验证", record)
                return record

            # 回读不一致 / 下发异常：把触及的组恢复为变更前的值（同样回读验证）。
            # 即使 PUT 请求本身报错也走一遍——超时的情况下 NC 可能已经生效，不能假设没改。
            reason = error or "回读验证不一致：" + "；".join(mismatches)
            self.last_error = reason
            outcome = await self._restore(before, list(clean.keys()))
            rollback_result = {
                "verified": outcome["verified"],
                "mismatches": outcome["mismatches"],
                "error": outcome["error"],
                "at": time.time(),
            }
            if outcome["verified"]:
                self.rollback_count += 1
                # PUT 请求本身失败且确认 NC 仍是旧值：没有东西被改过，不算"回滚"
                status = "failed" if put_raised else "rolled_back"
                history = _history(
                    {**result, "after": after},
                    "failed" if put_raised else "auto_rollback", operator, reason,
                )
                history = _history(history, "rollback_verified", operator, "已确认 NC 仍是变更前的值")
            else:
                status = "rollback_failed"
                rollback_reason = reason
                if outcome["error"]:
                    rollback_reason += "；回滚出错：" + outcome["error"]
                if outcome["mismatches"]:
                    rollback_reason += "；回滚后仍不一致：" + "；".join(outcome["mismatches"])
                history = _history(
                    {**result, "after": after}, "rollback_failed", operator, rollback_reason
                )
            record = self.store.update_change(
                change_id,
                status=status,
                error=reason,
                result={**history, "auto_rollback": rollback_result},
            )
            self.store.add_audit(
                operator, "change.rollback.auto", "change:{}".format(change_id),
                {"verified": outcome["verified"], "reason": reason},
            )
            self._emit(
                "change_rolled_back" if outcome["verified"] else "change_rollback_failed",
                "变更验证未通过，已自动回滚" if outcome["verified"] else "变更回滚失败，需要人工介入",
                record,
            )
            if outcome["verified"]:
                if put_raised:
                    raise ChangeFailed(
                        "{}。已确认 NC 仍是变更前的值（变更 #{}）".format(reason, change_id),
                        change_id=change_id,
                    )
                raise ChangeFailed(
                    "{}。已自动回滚并验证通过（变更 #{}）".format(reason, change_id),
                    change_id=change_id,
                )
            raise ChangeFailed(
                "{}。自动回滚未能恢复，请立即人工处理（变更 #{}）".format(reason, change_id),
                change_id=change_id,
            )

    async def _restore(self, before: Dict[str, Any], groups: List[str]) -> Dict[str, Any]:
        """把指定组恢复为 before 并回读验证。返回 verified / mismatches / error。"""
        restore = _restore_patch(before, groups)
        try:
            await self._request("PUT", SETTINGS_PATH, json_body=restore)
            actual = await self._read_settings()
        except ChangeError as exc:
            return {"verified": False, "mismatches": [], "error": exc.message}
        ok, mismatches = verify_settings(before, actual, restore)
        return {"verified": ok, "mismatches": mismatches, "error": ""}

    # ------------------------------------------------------------------ #
    # 回滚
    # ------------------------------------------------------------------ #
    async def rollback(
        self, change_id: int, *, operator: str = "web-ui", source: str = "web-ui"
    ) -> Dict[str, Any]:
        self._require_write(source)
        async with self._lock:
            record = self.store.get_change(change_id)
            if record is None:
                raise ChangeInvalid("变更记录不存在：#{}".format(change_id))
            if record.get("status") == "applying":
                raise ChangeConflict("变更 #{} 仍在下发中".format(change_id))
            if record.get("status") == "rolled_back":
                raise ChangeConflict("变更 #{} 已经回滚过".format(change_id))
            if record.get("kind") == "onboard_device":
                return await self._rollback_onboard(record, operator)
            groups = list((record.get("payload") or {}).keys())
            if not groups:
                raise ChangeInvalid("变更 #{} 没有可回滚的内容".format(change_id))
            # 后进先出：更新的已验证变更动过同一组时，直接回滚旧的会把新的覆盖掉
            for newer in self.store.load_changes(limit=200):
                if (
                    newer.get("id", 0) <= change_id
                    or newer.get("status") != "verified"
                    or newer.get("kind") != "network_settings"
                ):
                    continue
                overlap = sorted(set(newer.get("payload") or {}) & set(groups))
                if overlap:
                    raise ChangeConflict(
                        "已有更新的变更 #{} 修改了 {}，请先回滚它（回滚按后进先出）".format(
                            newer.get("id"), "、".join(GROUP_LABELS[g] for g in overlap)
                        )
                    )
            before = record.get("before") or normalize_settings(None)
            result = _history(record.get("result"), "manual_rollback", operator)
            outcome = await self._restore(before, groups)
            result["manual_rollback"] = {
                "at": time.time(), "operator": operator,
                "verified": outcome["verified"], "mismatches": outcome["mismatches"],
            }
            if not outcome["verified"]:
                self.last_error = "回滚失败：变更 #{}：{}".format(change_id, outcome["error"] or outcome["mismatches"])
                record = self.store.update_change(
                    change_id,
                    status="rollback_failed",
                    error="人工回滚未通过回读验证",
                    result=_history(result, "rollback_failed", operator),
                )
                self.store.add_audit(
                    operator, "change.rollback", "change:{}".format(change_id), {"verified": False}
                )
                self._emit("change_rollback_failed", "人工回滚失败，需要人工介入", record)
                raise ChangeFailed(
                    "回滚后回读验证未通过，请立即人工处理（变更 #{}）".format(change_id),
                    change_id=change_id,
                )
            self.rollback_count += 1
            record = self.store.update_change(
                change_id,
                status="rolled_back",
                result=_history(result, "rollback_verified", operator),
            )
            self.store.add_audit(
                operator, "change.rollback", "change:{}".format(change_id), {"verified": True}
            )
            self._emit("change_rolled_back", "变更已回滚并通过回读验证", record)
            return record

    async def _rollback_onboard(self, record: Dict[str, Any], operator: str) -> Dict[str, Any]:
        """撤销纳管：只对"已受理但未完成"的记录有效，做法是删掉那条发现记录。"""
        if record.get("status") == "verified":
            raise ChangeInvalid(
                "设备已纳管成功；撤销纳管请在 NC 管理页删除设备（变更 #{}）".format(record.get("id"))
            )
        discovery_id = str((record.get("result") or {}).get("discoveryId") or "")
        if not discovery_id:
            raise ChangeInvalid("变更 #{} 没有可撤销的发现记录".format(record.get("id")))
        try:
            await self._request(
                "DELETE", DISCOVERY_PATH.format(discovery_id), headers=dict(JSON_HEADERS)
            )
        except ChangeError as exc:
            raise ChangeFailed(
                "撤销纳管失败（变更 #{}）：{}".format(record.get("id"), exc.message),
                change_id=record.get("id"),
            ) from exc
        record = self.store.update_change(
            record["id"],
            status="rolled_back",
            result=_history(record.get("result"), "rollback_verified", operator, "已删除发现记录 " + discovery_id),
        )
        self.rollback_count += 1
        self.store.add_audit(
            operator, "change.rollback", "change:{}".format(record["id"]),
            {"kind": "onboard_device", "discoveryId": discovery_id},
        )
        self._emit("change_rolled_back", "已撤销设备纳管", record)
        return record

    # ------------------------------------------------------------------ #
    # 设备纳管
    # ------------------------------------------------------------------ #
    async def onboard_device(
        self,
        ip_address: str,
        *,
        credential_id: Optional[str] = None,
        operator: str = "web-ui",
        source: str = "web-ui",
        wait_seconds: float = ONBOARD_WAIT_SECONDS,
        poll_interval: float = 1.0,
    ) -> Dict[str, Any]:
        self._require_write(source)
        ip = str(ip_address or "").strip()
        if not _valid_ip(ip):
            raise ChangeInvalid("设备管理 IP 不是合法的 IPv4 地址：{}".format(ip or "（空）"))
        async with self._lock:
            existing = await self._lookup_device(ip)
            if existing is not None:
                raise ChangeConflict(
                    "设备 {} 已在 NC 清单中（{}），无需重复纳管".format(ip, existing.get("hostname") or "已纳管")
                )
            credential = str(credential_id or "").strip() or await self._default_credential()
            change_id = self.store.create_change({
                "operator": operator,
                "source": source,
                "kind": "onboard_device",
                "title": "纳管设备 {}".format(ip),
                "status": "applying",
                "payload": {"ipAddress": ip, "credentialId": credential},
                "before": None,
            })
            self.store.add_audit(
                operator, "change.onboard", "change:{}".format(change_id),
                {"ipAddress": ip, "source": source},
            )
            result = _history(None, "created", operator, "预检通过，开始提交")
            try:
                created = _unwrap(await self._request(
                    "POST", DEVICES_PATH,
                    json_body={"ipAddress": ip, "globalCredentialId": credential},
                ))
            except ChangeError as exc:
                self.last_error = exc.message
                self.store.update_change(
                    change_id, status="failed", error=exc.message,
                    result=_history(result, "failed", operator, exc.message),
                )
                raise ChangeFailed(
                    "NC 拒绝了纳管请求（变更 #{}）：{}".format(change_id, exc.message),
                    change_id=change_id,
                ) from exc
            discovery_id = str(created.get("discoveryId") or "") if isinstance(created, dict) else ""
            result = {**result, "discoveryId": discovery_id}
            result = _history(result, "submitted", operator, "discoveryId=" + (discovery_id or "（无）"))
            device: Optional[Dict[str, Any]] = None
            deadline = time.time() + max(float(wait_seconds), 0.0)
            while True:
                device = await self._lookup_device(ip)
                if device is not None and _is_managed(device):
                    break
                if time.time() >= deadline:
                    device = None
                    break
                await asyncio.sleep(max(poll_interval, 0.01))
            if device is not None:
                self.apply_count += 1
                record = self.store.update_change(
                    change_id, status="verified",
                    result=_history(
                        {**result, "device": {
                            "id": device.get("id"), "hostname": device.get("hostname"),
                            "platformId": device.get("platformId"),
                        }}, "verified", operator,
                        "已纳管为 {}（{}）".format(device.get("hostname"), device.get("platformId")),
                    ),
                )
                self.store.add_audit(
                    operator, "change.verify", "change:{}".format(change_id),
                    {"kind": "onboard_device", "hostname": device.get("hostname")},
                )
                self._emit("change_verified", "设备已纳管", record)
                return record
            record = self.store.update_change(
                change_id, status="unverified",
                error="NC 已受理，{} 秒内未完成纳管".format(int(wait_seconds)),
                result=_history(result, "unverified", operator,
                                "NC 已受理，{} 秒内未完成纳管".format(int(wait_seconds))),
            )
            self._emit("change_unverified", "设备纳管待确认", record)
            return record

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def list_changes(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.store.load_changes(limit=limit)

    def get_change(self, change_id: int) -> Optional[Dict[str, Any]]:
        return self.store.get_change(change_id)
