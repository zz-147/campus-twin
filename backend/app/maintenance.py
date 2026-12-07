# -*- coding: utf-8 -*-
"""维护窗口：计划内维护期间，命中范围的告警不通知、不自动建故障单。

口径与 Zabbix 的"抑制问题"一致
==============================
维护期里数据照采、告警照常入库与显示，平台只在三个出口**动态判定**：

1. 生成通知时（pipeline：维护中的新告警跳过 Webhook）；
2. 自动建故障单时（IncidentService.reconcile 跳过）；
3. REST ``/api/alerts`` 展示时标注 ``maintenance=true`` 与窗口名。

维护窗口**不修改告警数据**：没有"维护中"这种告警状态，窗口结束或被停用后，
仍在 active 的告警由下一轮对账自然建单，不需要任何"补发"逻辑。

范围（scope）
=============
``"all"`` 表示全网；否则是 ``{"device_ids": [...], "host_ids": [...], "link_ids": [...]}``。
告警的 device_id 可能是 NC 的 UUID、也可能是人工名，所以匹配时把告警的
device_id / link_id / dedup_key / 标题里的对象名都算作目标，任一命中即算在范围内。

时间与重复
==========
``starts_at`` / ``ends_at`` 是 epoch 秒；``repeat_mode`` 为 daily / weekly 时按
"首日起、每天/每周同一时刻、持续同样时长"推算，``active_span()`` 返回覆盖当前时刻的那一次。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .store import Store

REPEAT_MODES = ("none", "daily", "weekly")
REPEAT_LABELS = {"none": "不重复", "daily": "每天", "weekly": "每周"}
#: 重复周期（秒）：按 repeat_mode 取；运维报表统计窗口时长也用它逐次累加
REPEAT_PERIODS: Dict[str, float] = {"daily": 86400.0, "weekly": 7 * 86400.0}
_PERIODS = REPEAT_PERIODS
# 单次窗口最长 30 天：再长的"维护"应该拆成多条，或者干脆别叫维护
MAX_DURATION_SECONDS = 30 * 86400.0
MAX_SCOPE_ITEMS = 200


class WindowError(ValueError):
    """维护窗口参数不合法或状态冲突；``status`` 是接口层应返回的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _as_dict(alert: Any) -> Dict[str, Any]:
    if isinstance(alert, dict):
        return alert
    dump = getattr(alert, "model_dump", None)
    return dict(dump()) if callable(dump) else {}


def _parse_time(value: Any, label: str) -> float:
    """接受 epoch 秒或 ISO 8601 字符串。"""
    if isinstance(value, bool) or value is None:
        raise WindowError("{}不能为空".format(label))
    if isinstance(value, (int, float)):
        stamp = float(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            stamp = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                raise WindowError("{}不是合法时间（epoch 秒或 ISO 8601）".format(label)) from None
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            stamp = parsed.timestamp()
    else:
        raise WindowError("{}不是合法时间（epoch 秒或 ISO 8601）".format(label))
    if stamp <= 0:
        raise WindowError("{}必须晚于 1970-01-01".format(label))
    return stamp


def validate_window(payload: Any) -> Dict[str, Any]:
    """校验并规整窗口参数；不合法抛 WindowError。"""
    if not isinstance(payload, dict):
        raise WindowError("请求体必须是对象")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise WindowError("窗口名称不能为空")
    if len(name) > 80:
        raise WindowError("窗口名称不能超过 80 个字符")

    scope_raw = payload.get("scope", "all")
    if isinstance(scope_raw, str):
        if scope_raw.strip().lower() != "all":
            raise WindowError("scope 只能是 \"all\" 或对象")
        scope: Dict[str, Any] = {"all": True}
    elif isinstance(scope_raw, dict):
        scope = {}
        for key in ("device_ids", "host_ids", "link_ids"):
            values = scope_raw.get(key) or []
            if not isinstance(values, list):
                raise WindowError("scope.{} 必须是数组".format(key))
            cleaned: List[str] = []
            for item in values:
                text = str(item).strip()
                if text and text not in cleaned:
                    cleaned.append(text[:120])
            if cleaned:
                scope[key] = cleaned
        if not scope:
            raise WindowError("scope 至少要包含一个设备、主机或链路，或直接用 \"all\"")
        if sum(len(items) for items in scope.values()) > MAX_SCOPE_ITEMS:
            raise WindowError("scope 最多包含 {} 个对象".format(MAX_SCOPE_ITEMS))
    else:
        raise WindowError("scope 只能是 \"all\" 或对象")

    starts_at = _parse_time(payload.get("starts_at"), "开始时间")
    ends_at = _parse_time(payload.get("ends_at"), "结束时间")
    if ends_at <= starts_at:
        raise WindowError("结束时间必须晚于开始时间")
    if ends_at - starts_at > MAX_DURATION_SECONDS:
        raise WindowError("单次维护窗口不能超过 30 天")

    repeat_mode = str(payload.get("repeat_mode") or "none").strip().lower()
    if repeat_mode not in REPEAT_MODES:
        raise WindowError("repeat_mode 只能是 none / daily / weekly")
    period = _PERIODS.get(repeat_mode)
    if period is not None and ends_at - starts_at > period:
        raise WindowError("{}重复的窗口，单次时长不能超过重复周期".format(REPEAT_LABELS[repeat_mode]))

    enabled = payload.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    note = str(payload.get("note") or "").strip()
    if len(note) > 500:
        raise WindowError("备注不能超过 500 个字符")
    return {
        "name": name,
        "scope": scope,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "repeat_mode": repeat_mode,
        "enabled": bool(enabled),
        "note": note,
    }


def active_span(window: Dict[str, Any], now: float) -> Optional[Tuple[float, float]]:
    """覆盖 ``now`` 的那一次窗口的 (起, 止)；不在任何一次窗口内返回 None。"""
    start = float(window.get("starts_at") or 0.0)
    end = float(window.get("ends_at") or 0.0)
    duration = end - start
    if duration <= 0 or now < start:
        return None
    period = _PERIODS.get(str(window.get("repeat_mode") or "none"))
    if period is None:
        return (start, end) if now < end else None
    offset = int((now - start) // period) * period
    span_start = start + offset
    span_end = min(span_start + duration, span_start + period)
    return (span_start, span_end) if now < span_end else None


def next_span(window: Dict[str, Any], now: float) -> Optional[Tuple[float, float]]:
    """当前或下一次窗口（列表页展示"下次维护"用）；一次性窗口过期后返回 None。"""
    start = float(window.get("starts_at") or 0.0)
    end = float(window.get("ends_at") or 0.0)
    duration = end - start
    if duration <= 0:
        return None
    period = _PERIODS.get(str(window.get("repeat_mode") or "none"))
    if period is None:
        return (start, end) if end > now else None
    if now < start:
        return (start, start + duration)
    offset = int((now - start) // period) * period
    span_start = start + offset
    if now >= span_start + duration:
        span_start += period
    return (span_start, span_start + duration)


def alert_targets(alert: Dict[str, Any]) -> List[str]:
    """告警可能对应的对象标识：device_id / link_id / dedup_key / dedup_key 的目标段 / 标题尾段。"""
    targets: List[str] = []
    for key in ("device_id", "link_id", "issue_id", "dedup_key"):
        value = alert.get(key)
        text = str(value or "").strip()
        if text and text not in targets:
            targets.append(text)
    dedup_key = str(alert.get("dedup_key") or "")
    if ":" in dedup_key:
        tail = dedup_key.split(":", 1)[1].strip()
        if tail and tail not in targets:
            targets.append(tail)
    title = str(alert.get("title") or "")
    for separator in ("：", ":"):
        if separator in title:
            tail = title.rsplit(separator, 1)[1].strip()
            if tail and tail not in targets:
                targets.append(tail)
    return targets


def scope_matches(scope: Dict[str, Any], alert: Dict[str, Any]) -> bool:
    """告警是否落在维护范围内。"""
    if scope.get("all"):
        return True
    wanted = set()
    for key in ("device_ids", "host_ids", "link_ids"):
        wanted.update(str(item).strip() for item in (scope.get(key) or []) if str(item).strip())
    return bool(wanted & set(alert_targets(alert)))


class MaintenanceService:
    """维护窗口的增删改查与"是否维护中"判定。"""

    name = "maintenance"

    def __init__(self, store: Store, *, clock=time.time) -> None:
        self.store = store
        self._clock = clock

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def list_windows(self) -> List[Dict[str, Any]]:
        now = self._clock()
        rows = []
        for window in self.store.load_windows():
            current = active_span(window, now) if window.get("enabled") else None
            upcoming = next_span(window, now) if window.get("enabled") else None
            rows.append({
                **window,
                "repeat_label": REPEAT_LABELS.get(str(window.get("repeat_mode")), str(window.get("repeat_mode"))),
                "active_now": current is not None,
                "current_span": list(current) if current else None,
                "next_span": list(upcoming) if upcoming else None,
            })
        return rows

    def active_windows(self) -> List[Dict[str, Any]]:
        now = self._clock()
        return [w for w in self.store.load_windows() if w.get("enabled") and active_span(w, now)]

    @staticmethod
    def _match(data: Dict[str, Any], windows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        for window in windows:
            scope = window.get("scope") or {}
            if scope.get("all") or scope_matches(scope, data):
                return window
        return None

    def is_suppressed(self, alert: Any) -> Optional[Dict[str, Any]]:
        """告警是否处于维护窗口内；是则返回命中的窗口，否则 None。"""
        data = _as_dict(alert)
        if not data:
            return None
        return self._match(data, self.active_windows())

    def suppressed_keys(self, alerts: Iterable[Any]) -> Dict[str, str]:
        """``{dedup_key: 窗口名}``：这批告警里当前处于维护窗口内的那些。

        展示层（告警列表的“维护中”标注）与流水线的展示版本号都以此为准；
        窗口到点开始 / 结束、被新建或删除时结果会变。
        """
        windows = self.active_windows()
        if not windows:
            return {}
        result: Dict[str, str] = {}
        for alert in alerts:
            data = _as_dict(alert)
            key = str((data or {}).get("dedup_key") or "")
            if not key:
                continue
            window = self._match(data, windows)
            if window is not None:
                result[key] = str(window.get("name") or "")
        return result

    def annotate(self, alerts: List[Dict[str, Any]]) -> int:
        """给告警 dict 就地加上维护标注（``maintenance`` / ``maintenance_window``），返回命中数。"""
        windows = self.active_windows()
        if not windows:
            return 0
        count = 0
        for alert in alerts:
            if not isinstance(alert, dict):
                continue
            window = self._match(alert, windows)
            if window is None:
                continue
            alert["maintenance"] = True
            alert["maintenance_window"] = window.get("name")
            count += 1
        return count

    # ------------------------------------------------------------------ #
    # 增删改
    # ------------------------------------------------------------------ #
    def save_window(
        self, payload: Any, window_id: Optional[int] = None, *, operator: str = "web-ui"
    ) -> Dict[str, Any]:
        clean = validate_window(payload)
        if window_id is not None and not self.store.get_window(window_id):
            raise WindowError("维护窗口不存在：#{}".format(window_id), status=404)
        clean["operator"] = operator
        saved_id = self.store.save_window(clean, window_id)
        self.store.add_audit(
            operator, "maintenance.save" if window_id is None else "maintenance.update",
            "window:{}".format(saved_id),
            {"name": clean["name"], "scope": clean["scope"], "repeat_mode": clean["repeat_mode"],
             "enabled": clean["enabled"]},
        )
        return self.get_window(saved_id) or {**clean, "id": saved_id}

    def delete_window(self, window_id: int, *, operator: str = "web-ui") -> bool:
        window = self.store.get_window(window_id)
        if window is None:
            raise WindowError("维护窗口不存在：#{}".format(window_id), status=404)
        deleted = self.store.delete_window(window_id)
        if deleted:
            self.store.add_audit(
                operator, "maintenance.delete", "window:{}".format(window_id),
                {"name": window.get("name")},
            )
        return deleted

    def get_window(self, window_id: int) -> Optional[Dict[str, Any]]:
        for window in self.list_windows():
            if window.get("id") == int(window_id):
                return window
        return None
