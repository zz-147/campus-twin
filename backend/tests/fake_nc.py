# -*- coding: utf-8 -*-
"""内存版 NC：给变更闭环测试当数据源，不碰真实 Packet Tracer。

模拟的是 2026-12-05 在 PT 9.0.0 上实测到的接口行为：

- ``PUT /wan/network-wide-setting`` 是合并语义（没提交的字段不动）；
- ``GET /network-device/ip-address/{ip}`` 返回裸对象，查不到是 404；
- ``DELETE /discovery/{id}`` 不带 ``Content-Type: application/json`` 就 500；
- ``globalCredentialId`` 是字符串 id。

另提供几个"故障开关"（dropped / tamper / list_mode / put_error / reachable），
用来构造"回读不一致""NC 拒绝""NC 离线"等场景。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Set, Tuple

from app.collectors.netcon import NetconEndpointError, NetconUnavailable

SETTINGS_PATH = "wan/network-wide-setting"
CREDENTIALS_PATH = "global-credential/cli"
DEVICES_PATH = "network-device"
LIST_GROUPS = ("syslog", "dns")


class FakeNC:
    name = "netcon"

    def __init__(self) -> None:
        self.doc: Dict[str, Any] = {"ntp": {"serverIp": ""}}
        self.devices: List[Dict[str, Any]] = []
        self.discovery: List[Dict[str, Any]] = []
        self.credentials: List[Dict[str, Any]] = [
            {"id": "cred-1", "username": "admin", "password": "secret", "enablePassword": "secret"}
        ]
        self.calls: List[Dict[str, Any]] = []
        # ---- 故障开关 ----
        self.reachable = True
        self.list_mode = "replace"  # replace | append | ignore：列表组 PUT 的语义
        self.dropped: Set[Tuple[str, str]] = set()  # PUT 时被静默忽略的 (组, 字段)
        self.tamper: Dict[Tuple[str, str], Any] = {}  # PUT 后被 NC 改写成别的值
        self.put_error = ""  # 非空时 PUT 抛这个错误（前 put_fail_times 次）
        self.put_fail_times = 0  # 0 且 put_error 非空 = 每次 PUT 都失败
        self.onboard_adds_device = True
        self.wrap_discovery_response = False
        self.delete_discovery_fails = False
        self._put_failures_left = 10 ** 9
        self._next_id = 100

    def fail_next_puts(self, message: str, times: int = 1) -> None:
        """让接下来 ``times`` 次 PUT 抛错（模拟 NC 偶发 500 / 拒绝）。"""
        self.put_error = message
        self.put_fail_times = times
        self._put_failures_left = times

    # ------------------------------------------------------------------ #
    async def admin_request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        self.calls.append({
            "method": method, "path": path,
            "body": copy.deepcopy(json_body), "headers": dict(headers or {}),
        })
        if not self.reachable:
            raise NetconUnavailable("NC 离线")
        if path == SETTINGS_PATH:
            if method == "GET":
                return {"response": copy.deepcopy(self.doc), "version": "1.0"}
            if self.put_error and (self.put_fail_times == 0 or self._put_failures_left > 0):
                if self.put_fail_times:
                    self._put_failures_left -= 1
                raise NetconEndpointError(self.put_error)
            self._merge(json_body or {})
            return {"response": "success"}
        if path == CREDENTIALS_PATH:
            return {"response": copy.deepcopy(self.credentials)}
        if path == DEVICES_PATH and method == "POST":
            ip = str((json_body or {}).get("ipAddress") or "")
            self._next_id += 1
            discovery_id = self._next_id
            self.discovery.append({
                "id": str(discovery_id), "ipAddressList": ip, "discoveryStatus": "Active",
            })
            if self.onboard_adds_device:
                self.devices.append(self._managed(ip, "NEW-{}".format(ip)))
            # 实测返回 201，body 里带 discoveryId；包装形态不确定，两种都要能解析
            body = {"discoveryId": discovery_id}
            return {"response": body} if self.wrap_discovery_response else body
        if path.startswith("network-device/ip-address/"):
            ip = path.rsplit("/", 1)[1]
            for device in self.devices:
                if device.get("managementIpAddress") == ip:
                    return dict(device)
            raise NetconEndpointError("/{} -> HTTP 404".format(path))
        if path.startswith("discovery/") and method == "DELETE":
            # 实测：不带 Content-Type 时 NC 返回 500 "Content type '' not supported"
            if "content-type" not in {k.lower() for k in (headers or {})}:
                raise NetconEndpointError("HTTP 500 Content type '' not supported")
            if self.delete_discovery_fails:
                raise NetconEndpointError("HTTP 500 delete failed")
            discovery_id = path.rsplit("/", 1)[1]
            before = len(self.discovery)
            self.discovery = [row for row in self.discovery if str(row.get("id")) != discovery_id]
            return {"response": "success" if len(self.discovery) < before else "not found"}
        raise NetconEndpointError("/{} -> HTTP 404".format(path))

    # ------------------------------------------------------------------ #
    def _managed(self, ip: str, hostname: str) -> Dict[str, Any]:
        return {
            "managementIpAddress": ip, "hostname": hostname, "id": "uuid-{}".format(ip),
            "inventoryStatusDetail": "Managed", "collectionStatus": "Managed",
            "platformId": "2960", "reachabilityStatus": "Reachable",
        }

    def _merge(self, patch: Dict[str, Any]) -> None:
        for group, value in patch.items():
            if group in LIST_GROUPS:
                if self.list_mode == "ignore":
                    continue
                items = copy.deepcopy(value)
                if self.list_mode == "append":
                    existing = list(self.doc.get(group) or [])
                    self.doc[group] = existing + [i for i in items if i not in existing]
                else:
                    self.doc[group] = items
                continue
            current = dict(self.doc.get(group) or {})
            for field, field_value in (value or {}).items():
                if (group, field) in self.dropped:
                    continue
                current[field] = self.tamper.get((group, field), field_value)
            self.doc[group] = current

    # ------------------------------------------------------------------ #
    def puts(self) -> List[Dict[str, Any]]:
        return [
            dict(call["body"] or {}) for call in self.calls
            if call["method"] == "PUT" and call["path"] == SETTINGS_PATH
        ]


class RecorderNotify:
    """记录通知入队（事件 / 告警），不真的发送。"""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []
        self.alerts: List[Any] = []

    def enqueue_event(self, event: Dict[str, Any]) -> bool:
        self.events.append(event)
        return True

    def enqueue(self, alert: Any) -> bool:
        self.alerts.append(alert)
        return True

    def notify_recoveries(self, alerts: Any) -> int:
        return 0
