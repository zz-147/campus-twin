# -*- coding: utf-8 -*-
"""运维变更 Agent（ops）：网络级设置下发 / 变更回滚 / 设备纳管 / 故障单处置 / 运维报表。

安全边界（与其它子 Agent 一致，见 app/agent/actions.py 模块说明）：
- 所有写操作都**只生成 action**（status=pending），用户在界面确认后才由
  ``ActionExecutor`` 带 ``X-Operator: agent`` 调用后端；
- 会改到真实网络的三类动作（下发设置 / 回滚 / 纳管）标记 ``danger=true``；
  后端默认还会拒绝 AI 发起的网络变更（``AGENT_NETWORK_CHANGES=false``），
  此时确认卡片会如实显示后端的拒绝原因，并引导去变更管理页由人执行；
- 参数只从问题里做**确定性提取**（IPv4 / 编号 / 关键词）：提取不到就回问，不猜。

这个角色不依赖 LLM：规则路由把意图和 action_hint 传进来，这里只负责
"取现值 → 组装参数 → 生成确认卡片 + 说明"。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from app.agent.roles.base import ActionDraft, BaseRole, RoleContext, RoleResult
from app.agent.routing import _REPORT_WORD_RE, _match_incident

#: 确定性提取用
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
#: 编号的三种写法：#3 / 变更 3 / 3 号变更（取第一个非空分组）
_CHANGE_ID_RE = re.compile(
    r"(?:变更|change)\s*#?\s*(\d+)|#\s*(\d+)|(\d+)\s*号(?:的)?\s*(?:变更|记录)"
)
_INCIDENT_ID_RE = re.compile(
    r"(?:故障单|工单|incident)\s*#?\s*(\d+)|#\s*(\d+)|(\d+)\s*号(?:的)?\s*(?:故障单|工单)"
)
_NETFLOW_PORT_RE = re.compile(r"端口\s*[:：]?\s*(\d{2,5})")
_ASSIGN_RE = re.compile(
    r"(?:分给|分配给|指派给|指派|派给|转给|交给|责任人(?:改成|设为|改为|改为|为|是)|责任人)"
    r"\s*[:：]?\s*([^\s，。,.;；!！?？的]+)"
)

#: 设置组：问题里出现这些词 + IPv4 → 对应的 patch
_SETTING_GROUPS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("ntp", ("ntp", "时间同步", "时间服务器", "时钟同步"), "NTP 服务器"),
    ("syslog", ("syslog", "日志服务器", "系统日志"), "Syslog 服务器"),
    ("netflow", ("netflow", "流量采集", "采集器"), "NetFlow 采集器"),
    ("dns", ("dns", "域名服务器", "域名解析"), "DNS"),
    ("aaa", ("aaa", "认证服务器"), "AAA 服务器"),
)
_LIST_GROUPS = ("syslog", "dns")

INCIDENT_ACTION_HINTS = (
    "ack_incident", "assign_incident", "resolve_incident", "close_incident",
    "add_incident_note", "create_incident",
)
CHANGE_ACTION_HINTS = ("apply_network_settings", "rollback_change", "onboard_device")

_GROUP_LABELS = {
    "ntp": "NTP", "syslog": "Syslog", "netflow": "NetFlow", "dns": "DNS", "aaa": "AAA",
}
_FIELD_LABELS = {
    "serverIp": "服务器", "reflectionIp": "采集器", "port": "端口",
    "ipAddress": "地址", "name": "域名",
}
_INCIDENT_STATUS_LABELS = {
    "open": "待处理", "acknowledged": "处理中", "resolved": "已解决", "closed": "已关闭",
}


class OpsRole(BaseRole):
    """运维变更子 Agent：只读现值，生成变更 / 故障单类 action。"""

    name = "ops"
    label = "运维变更 Agent"
    allowed_tools = (
        "get_change_capabilities", "get_network_settings", "get_changes", "get_incidents",
        "get_ops_report",
    )

    # ------------------------------------------------------------------ #
    # 对话入口
    # ------------------------------------------------------------------ #
    def run(self, ctx: RoleContext) -> RoleResult:
        started = self._start()
        question = ctx.question
        text = question.lower()
        route = ctx.route if isinstance(ctx.route, dict) else {}
        hint = route.get("action_hint")
        if hint is None and not str(route.get("rule") or "").startswith(("ops_", "incident")):
            # 没走规则路由（LLM 回退/子任务直达）时按关键词再判一次
            hint = _guess_hint(text)
        try:
            rules = str(route.get("rule") or "").split("+")
            if "ops_report" in rules or (
                hint is None and _REPORT_WORD_RE.search(text)
            ):
                return self._handle_report(ctx, started, text)
            if hint in INCIDENT_ACTION_HINTS or hint == "incident_query" or (
                hint is None and _INCIDENT_WORD_RE.search(text)
            ):
                return self._handle_incidents(ctx, started, question, text, hint)
            return self._handle_changes(ctx, started, question, text, hint)
        except Exception as exc:  # noqa: BLE001 - 角色失败要如实汇报，不能吞掉
            return self._finish(
                ctx, started, "运维变更请求处理失败：{}".format(exc), error=str(exc)[:300]
            )

    # ------------------------------------------------------------------ #
    # 故障单
    # ------------------------------------------------------------------ #
    def _handle_incidents(
        self, ctx: RoleContext, started: float, question: str, text: str, hint: Optional[str]
    ) -> RoleResult:
        listing_hint = hint in (None, "incident_query", "close_incident", "create_incident")
        args: Dict[str, Any] = {"limit": 50}
        if not listing_hint:
            args["status"] = "open,acknowledged"
        env = ctx.call_tool(self.toolkit, "get_incidents", args)
        data = env.get("data") if env.get("ok") else None
        if not isinstance(data, dict):
            return self._finish(
                ctx, started,
                "## 故障单\n- 暂时读不到故障单（后端接口未就绪或返回异常）。没有生成任何操作。",
                error="incidents_unavailable",
            )
        incidents = list(data.get("incidents") or [])
        metrics = data.get("metrics") or {}
        actions: List[ActionDraft] = []
        lines: List[str] = ["## 故障单"]
        target = _pick_incident(incidents, question)

        if hint is None or hint == "incident_query":
            lines.extend(_incident_table(incidents))
            lines.append("- " + _metrics_line(metrics))
            return self._finish(
                ctx, started, "\n".join(lines),
                data={"incidents": incidents, "metrics": metrics},
            )

        if hint == "create_incident":
            title = _create_title(question)
            if not title:
                lines.append("- 没识别到故障单标题。示例：**新建故障单：图书馆 3 楼断网（严重）**")
                return self._finish(ctx, started, "\n".join(lines), data={"incidents": incidents})
            severity = "critical" if "严重" in question else "warning"
            actions.append(ActionDraft(
                type="create_incident",
                params={"title": title, "severity": severity, "detail": "由 AI 助手按用户描述创建"},
                confirm_text="将新建故障单「{}」（级别：{}），确认执行？".format(
                    title, "严重" if severity == "critical" else "警告"
                ),
            ))
            lines.append("- 已生成新建故障单的确认卡片。")
            return self._finish(
                ctx, started, "\n".join(lines), actions=actions, data={"incidents": incidents}
            )

        if target is None:
            wanted = _named_incident_id(question)
            if wanted is not None:
                # 指名的那张单不在“未处理”里：按全量（工具上限 100 条）再查一次，如实说明它现在的状态
                all_env = ctx.call_tool(self.toolkit, "get_incidents", {"limit": 100})
                all_data = all_env.get("data") if all_env.get("ok") else None
                named = _find_incident(list((all_data or {}).get("incidents") or []), wanted)
                if named is None:
                    lines.append("- 找不到编号 #{} 的故障单，没有生成操作。".format(wanted))
                else:
                    lines.append("- 故障单 #{}「{}」当前是「{}」，不能{}；没有生成操作。".format(
                        wanted,
                        named.get("title") or "",
                        _INCIDENT_STATUS_LABELS.get(str(named.get("status")), str(named.get("status"))),
                        _hint_verb(hint),
                    ))
            else:
                lines.append("- 当前没有未处理的故障单，没有可{}的对象。".format(_hint_verb(hint)))
            lines.append("- " + _metrics_line(metrics))
            return self._finish(ctx, started, "\n".join(lines), data={"incidents": incidents})

        incident_id = target.get("id")
        title = target.get("title") or "#{}".format(incident_id)
        status = _INCIDENT_STATUS_LABELS.get(str(target.get("status")), str(target.get("status")))
        if hint == "ack_incident":
            assignee = _assignee(question)
            actions.append(ActionDraft(
                type="ack_incident",
                params=_clean({"incident_id": incident_id, "assignee": assignee, "note": "由 AI 助手按用户指示认领"}),
                confirm_text="将认领故障单 #{id}「{title}」（{status} → 处理中{who}），确认执行？".format(
                    id=incident_id, title=title, status=status,
                    who="，责任人 " + assignee if assignee else "",
                ),
            ))
        elif hint == "assign_incident":
            assignee = _assignee(question)
            if not assignee:
                lines.append("- 没识别到责任人。示例：**把故障单 #{} 分给 张三**".format(incident_id))
                lines.append("- 目标故障单：#{}「{}」（{}）".format(incident_id, title, status))
                return self._finish(ctx, started, "\n".join(lines), data={"incidents": incidents})
            actions.append(ActionDraft(
                type="assign_incident",
                params={"incident_id": incident_id, "assignee": assignee},
                confirm_text="将把故障单 #{id}「{title}」的责任人改为 {who}，确认执行？".format(
                    id=incident_id, title=title, who=assignee
                ),
            ))
        elif hint == "add_incident_note":
            note = _note_text(question)
            if not note:
                lines.append("- 没识别到备注内容。示例：**给故障单 #{} 备注：已到现场，端口灯不亮**".format(incident_id))
                return self._finish(ctx, started, "\n".join(lines), data={"incidents": incidents})
            actions.append(ActionDraft(
                type="add_incident_note",
                params={"incident_id": incident_id, "note": note},
                confirm_text="将给故障单 #{id}「{title}」追加备注：{note}，确认执行？".format(
                    id=incident_id, title=title, note=note
                ),
            ))
        elif hint == "resolve_incident":
            resolution = _resolution_text(question)
            actions.append(ActionDraft(
                type="resolve_incident",
                params={"incident_id": incident_id, "note": resolution},
                confirm_text="将把故障单 #{id}「{title}」标记为已解决（{status} → 已解决），处理结论：{note}。确认执行？".format(
                    id=incident_id, title=title, status=status, note=resolution
                ),
            ))
        elif hint == "close_incident":
            if str(target.get("status")) != "resolved":
                lines.append(
                    "- 故障单 #{}「{}」当前是「{}」，只有已解决的单才能关闭；没有生成操作。".format(
                        incident_id, title, status
                    )
                )
                return self._finish(ctx, started, "\n".join(lines), data={"incidents": incidents})
            actions.append(ActionDraft(
                type="close_incident",
                params={"incident_id": incident_id, "note": "由 AI 助手按用户指示关闭"},
                confirm_text="将关闭故障单 #{id}「{title}」（已解决 → 已关闭），确认执行？".format(
                    id=incident_id, title=title
                ),
            ))
        lines.append("- 目标故障单：#{}「{}」（{}，责任人 {}）".format(
            incident_id, title, status, target.get("assignee") or "未分派"
        ))
        lines.append("- 已生成确认卡片，确认后才会真正执行。")
        lines.append("- " + _metrics_line(metrics))
        return self._finish(
            ctx, started, "\n".join(lines), actions=actions, data={"incidents": incidents}
        )

    # ------------------------------------------------------------------ #
    # 变更：下发设置 / 回滚 / 纳管
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # 运维报表（只读）
    # ------------------------------------------------------------------ #
    def _handle_report(self, ctx: RoleContext, started: float, text: str) -> RoleResult:
        window = report_window(text)
        env = ctx.call_tool(self.toolkit, "get_ops_report", {"window": window})
        data = env.get("data") if env.get("ok") else None
        if not isinstance(data, dict):
            return self._finish(
                ctx, started,
                "## 运维报表\n- 暂时读不到报表（后端接口未就绪或返回异常）。",
                error="report_unavailable",
            )
        lines: List[str] = ["## 运维报表（{}）".format(data.get("window_label") or window)]
        lines.extend("- " + str(line) for line in data.get("summary") or [])
        worst = _worst_report_lines(data)
        if worst:
            lines.append("")
            lines.append("### 出现过不可用的对象")
            lines.extend(worst)
        warnings = [
            str(note.get("text"))
            for note in data.get("notes") or []
            if isinstance(note, dict) and note.get("level") == "warning" and note.get("text")
        ]
        if warnings:
            lines.append("")
            lines.append("### 看这些数字之前")
            lines.extend("- " + note for note in warnings)
        lines.append("")
        lines.append("完整报表见页面「运维报表」，可导出 Markdown。")
        return self._finish(ctx, started, "\n".join(lines), data={"report": data})

    def _handle_changes(
        self, ctx: RoleContext, started: float, question: str, text: str, hint: Optional[str]
    ) -> RoleResult:
        caps_env = ctx.call_tool(self.toolkit, "get_change_capabilities", {})
        caps = caps_env.get("data") if caps_env.get("ok") else None
        caps = caps if isinstance(caps, dict) else {}
        settings_env = ctx.call_tool(self.toolkit, "get_network_settings", {})
        current = settings_env.get("data") if settings_env.get("ok") else None
        current_settings = (current or {}).get("settings") or {}
        lines: List[str] = []
        actions: List[ActionDraft] = []
        data: Dict[str, Any] = {"capabilities": caps, "settings": current_settings}

        if hint == "apply_network_settings":
            patch = extract_patch(question)
            if not patch:
                lines.append("## 网络级设置")
                lines.append("- 没识别到要下发的设置。请说明**设置组 + 地址**，例如：")
                lines.append("  - 把 NTP 服务器改成 203.0.113.123")
                lines.append("  - syslog 改成 203.0.113.10 和 203.0.113.11")
                lines.append("  - 清空 syslog 服务器")
                lines.append("- 当前值：" + _settings_line(current_settings))
                return self._finish(ctx, started, "\n".join(lines), data=data)
            if not caps.get("available"):
                lines.append("## 变更能力")
                lines.append("- 当前不能下发变更：{}".format(
                    "；".join(str(item) for item in caps.get("reasons") or ["原因未知"])
                ))
                lines.append("- 没有生成任何操作。")
                return self._finish(ctx, started, "\n".join(lines), data=data)
            actions.append(ActionDraft(
                type="apply_network_settings",
                params={"patch": patch},
                confirm_text="将向 NC 下发网络级设置：{}（回读验证不一致会自动回滚），确认执行？".format(
                    describe_patch(patch)
                ),
                danger=True,
            ))
            lines.append("## 网络级设置变更")
            lines.append("- 变更前：" + _settings_line(current_settings))
            lines.append("- 变更后：" + describe_patch(patch))
            lines.append("- 下发后会回读 NC 保存值逐字段核对；不一致时自动恢复为变更前的值并再次核对。")
            lines.append("- 已生成确认卡片（危险操作，需二次确认），确认后才会真正下发。")
            if not caps.get("agent_allowed"):
                lines.append(
                    "- 注意：后端默认不允许 AI 助手发起网络变更（AI 只能提议）。确认时会收到拒绝说明，"
                    "请在「变更管理」页由人工执行同一份内容。"
                )
            return self._finish(ctx, started, "\n".join(lines), actions=actions, data=data)

        if hint == "rollback_change":
            changes_env = ctx.call_tool(self.toolkit, "get_changes", {"limit": 20})
            changes = list(((changes_env.get("data") or {}).get("changes")) or [])
            target = _pick_change(changes, question)
            if target is None:
                lines.append("## 变更回滚")
                lines.append("- 没有可回滚的变更（只有已验证的下发才能回滚）。")
                lines.append("- 最近变更：{}".format(_changes_line(changes)))
                return self._finish(ctx, started, "\n".join(lines), data=data)
            actions.append(ActionDraft(
                type="rollback_change",
                params={"change_id": target.get("id")},
                confirm_text="将回滚变更 #{id}（{title}）：恢复为变更前的值并回读验证，确认执行？".format(
                    id=target.get("id"), title=target.get("title")
                ),
                danger=True,
            ))
            lines.append("## 变更回滚")
            lines.append("- 目标：#{} {}".format(target.get("id"), target.get("title")))
            lines.append("- 回滚会把这次变更触及的设置恢复为变更前的值，并回读核对；回滚按后进先出。")
            lines.append("- 已生成确认卡片（危险操作，需二次确认），确认后才会真正执行。")
            return self._finish(ctx, started, "\n".join(lines), actions=actions, data=data)

        if hint == "onboard_device":
            ips = _ipv4s(question)
            if not ips:
                lines.append("## 设备纳管")
                lines.append("- 没识别到设备管理 IP。示例：**把 10.0.0.9 纳管到 NC**")
                return self._finish(ctx, started, "\n".join(lines), data=data)
            actions.append(ActionDraft(
                type="onboard_device",
                params={"ip_address": ips[0]},
                confirm_text="将把设备 {ip} 加入 NC 纳管（使用 NC 已保存的 CLI 凭据发起发现），确认执行？".format(
                    ip=ips[0]
                ),
                danger=True,
            ))
            lines.append("## 设备纳管")
            lines.append("- 目标设备：{}".format(ips[0]))
            lines.append("- 提交后等待 NC 完成发现并回读确认；已受理但未完成会记为「待确认」，可撤销。")
            lines.append("- 已生成确认卡片（危险操作，需二次确认），确认后才会真正执行。")
            return self._finish(ctx, started, "\n".join(lines), actions=actions, data=data)

        # 只读：能力 + 当前设置 + 最近变更
        changes_env = ctx.call_tool(self.toolkit, "get_changes", {"limit": 10})
        changes = list(((changes_env.get("data") or {}).get("changes")) or [])
        lines.append("## 变更能力")
        if caps:
            if caps.get("available"):
                lines.append("- 可下发：{}".format("、".join(
                    kind.get("label") for kind in caps.get("kinds") or [] if kind.get("available")
                )))
            else:
                lines.append("- 当前不能下发变更：{}".format(
                    "；".join(str(item) for item in caps.get("reasons") or ["原因未知"])
                ))
            lines.append("- AI 助手{}发起网络变更（仍需人工确认）。".format(
                "已被允许" if caps.get("agent_allowed") else "默认只能提议"
            ))
        else:
            lines.append("- 暂时读不到变更能力（后端接口未就绪）。")
        lines.append("## 当前网络级设置")
        lines.append("- " + _settings_line(current_settings))
        lines.append("## 最近变更")
        lines.append("- " + _changes_line(changes))
        return self._finish(ctx, started, "\n".join(lines), data=data)


# --------------------------------------------------------------------------- #
# 确定性提取（纯函数，便于单测）
# --------------------------------------------------------------------------- #
_INCIDENT_WORD_RE = re.compile(r"故障单|工单|incident")


def _guess_hint(text: str) -> Optional[str]:
    """规则路由没给 hint 时的兜底：只判断"是不是故障单请求"，其余按变更查询处理。

    动作词的口径直接复用路由里的 ``_match_incident``，避免两处词表各说各话。
    """
    if not _INCIDENT_WORD_RE.search(text):
        return None
    matched = _match_incident(text)
    return matched[2] if matched else "incident_query"


def _ipv4s(text: str) -> List[str]:
    return [match.group(0) for match in _IPV4_RE.finditer(text or "")]


def _valid_ip(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 4 and all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def extract_patch(question: str) -> Dict[str, Any]:
    """从问题里提取要下发的设置 patch；提取不到返回 ``{}``（调用方回问，不猜）。

    - "把 NTP 服务器改成 203.0.113.123" → ``{"ntp": {"serverIp": "203.0.113.123"}}``
    - "syslog 改成 1.1.1.1 和 2.2.2.2" → ``{"syslog": [{"serverIp": "1.1.1.1"}, {"serverIp": "2.2.2.2"}]}``
    - "清空 syslog" → ``{"syslog": []}``
    """
    text = question.lower()
    ips = [ip for ip in _ipv4s(text) if _valid_ip(ip)]
    matched = [group for group, words, _ in _SETTING_GROUPS if any(word in text for word in words)]
    if not matched:
        return {}
    if not ips:
        if any(word in text for word in ("清空", "清除", "取消", "删掉")):
            return {group: [] for group in matched if group in _LIST_GROUPS} or {
                group: {"serverIp": ""} for group in matched if group == "ntp"
            }
        return {}
    patch: Dict[str, Any] = {}
    for group in matched:
        if group == "syslog":
            patch[group] = [{"serverIp": ip} for ip in ips]
        elif group == "dns":
            patch[group] = [{"ipAddress": ips[0], "name": ""}]
        elif group == "ntp":
            patch[group] = {"serverIp": ips[0]}
        elif group == "netflow":
            patch[group] = {"reflectionIp": ips[0]}
            port = _NETFLOW_PORT_RE.search(text)
            if port:
                patch[group]["port"] = int(port.group(1))
        else:
            patch[group] = {"ipAddress": ips[0]}
    return patch


def describe_patch(patch: Dict[str, Any]) -> str:
    parts = []
    for group, value in patch.items():
        label = _GROUP_LABELS.get(group, group)
        if isinstance(value, list):
            if not value:
                parts.append("{}=[清空]".format(label))
                continue
            parts.append("{}=[{}]".format(label, "，".join(
                "/".join(str(v) for v in item.values() if v not in ("", None)) for item in value
            )))
        else:
            parts.append("，".join(
                "{}{}={}".format(label, _FIELD_LABELS.get(key, key), val or "（清空）")
                for key, val in value.items()
            ))
    return "；".join(parts)


def _settings_line(settings: Dict[str, Any]) -> str:
    if not settings:
        return "（读不到）"
    return describe_patch(settings) or "全部未配置"


def _changes_line(changes: List[Dict[str, Any]]) -> str:
    if not changes:
        return "还没有变更记录"
    return "；".join(
        "#{} {}（{}）".format(item.get("id"), item.get("title"), item.get("status"))
        for item in changes[:5]
    )


def _first_group(match: "re.Match[str]") -> Optional[str]:
    for group in match.groups():
        if group:
            return group
    return None


def _pick_incident(incidents: List[Dict[str, Any]], question: str) -> Optional[Dict[str, Any]]:
    """按问题里的编号选故障单；没给编号就取最新的一条未处理单。"""
    wanted = _named_incident_id(question)
    if wanted is not None:
        return _find_incident(incidents, wanted)
    return incidents[0] if incidents else None


def _named_incident_id(question: str) -> Optional[str]:
    """问题里指名的故障单编号（#3 / 故障单 3 / 3 号故障单）；没指名返回 None。"""
    match = _INCIDENT_ID_RE.search(question or "")
    return _first_group(match) if match else None


def _find_incident(incidents: List[Dict[str, Any]], wanted: str) -> Optional[Dict[str, Any]]:
    for item in incidents:
        if str(item.get("id")) == str(wanted):
            return item
    return None


#: “结论是主机已重新上线”“原因：端口被拔”→ 处理结论
_RESOLUTION_LEAD_RE = re.compile(r"(?:处理结论|结论|原因|因为)[是为：:]\s*([^，,。；;]{2,80})")


def _resolution_text(question: str) -> str:
    """标记解决时带给后端的处理结论；用户没说结论就用默认说明。"""
    match = _RESOLUTION_LEAD_RE.search(question or "")
    if not match:
        return "由 AI 助手按用户指示标记解决"
    text = match.group(1).strip(" ：:，,。")
    return text[:120] or "由 AI 助手按用户指示标记解决"


def _pick_change(changes: List[Dict[str, Any]], question: str) -> Optional[Dict[str, Any]]:
    """按编号选变更；没给编号取最近一次已验证的变更（只有它才能回滚）。"""
    match = _CHANGE_ID_RE.search(question)
    if match:
        wanted = _first_group(match)
        for item in changes:
            if str(item.get("id")) == str(wanted):
                return item if item.get("status") == "verified" else None
        return None
    return next((item for item in changes if item.get("status") == "verified"), None)


def _assignee(question: str) -> Optional[str]:
    match = _ASSIGN_RE.search(question)
    if not match:
        return None
    name = match.group(1).strip(" ：:，,。")
    if not name or name in ("处理", "一下", "的", "故障单", "工单"):
        return None
    return name


def _note_text(question: str) -> str:
    match = re.search(r"备注\s*[:：]?\s*(.+)$", question)
    if not match:
        return ""
    return match.group(1).strip(" ：:，,。")[:200]


def _create_title(question: str) -> str:
    match = re.search(
        r"(?:新建|创建|建一个|建一张|提一个|登记)(?:一个|一张|一条)?(?:故障单|工单)\s*[:：]?\s*(.*)$",
        question,
    )
    if not match:
        return ""
    title = match.group(1).strip(" ：:，,。\"'“”")
    # 去掉结尾括号里的级别说明
    return re.sub(r"[（(]\s*(严重|警告|提示|一般)\s*[)）]\s*$", "", title).strip()[:120]


def report_window(text: str) -> str:
    """从问题里取报表的统计窗口：月报 / 一个月 → 30d；日报 / 今天 → 24h；其余按近 7 天。"""
    if "月报" in text or any(word in text for word in ("一个月", "30 天", "30天", "本月", "这个月", "近月")):
        return "30d"
    if "日报" in text or any(word in text for word in ("24 小时", "24小时", "今天", "昨天", "近一天", "最近一天")):
        return "24h"
    return "7d"


def _worst_report_lines(report: Dict[str, Any]) -> List[str]:
    """把报表里"出现过不可用"的对象拼成几行（设备 / 主机各取最差 3 个，链路全列）。"""
    lines: List[str] = []
    for key, label in (("devices", "设备"), ("hosts", "主机")):
        worst = [row for row in (report.get(key) or {}).get("worst") or [] if isinstance(row, dict)]
        if not worst:
            continue
        items = "；".join(
            "{} {}%（不可用 {} 分钟）".format(
                row.get("name"), row.get("availability"), row.get("downtime_minutes")
            )
            for row in worst[:3]
        )
        lines.append("- {}：{}".format(label, items))
    links = [
        row for row in (report.get("links") or {}).get("rows") or []
        if isinstance(row, dict) and row.get("downtime_minutes")
    ]
    if links:
        lines.append("- 链路：{}".format("；".join(
            "{}（不可用 {} 分钟）".format(row.get("name"), row.get("downtime_minutes"))
            for row in links[:3]
        )))
    return lines


def _incident_table(incidents: List[Dict[str, Any]]) -> List[str]:
    if not incidents:
        return ["- 当前没有故障单。"]
    lines = ["| # | 标题 | 级别 | 状态 | 责任人 | 已用时 |", "|---|---|---|---|---|---|"]
    for item in incidents[:10]:
        lines.append("| {id} | {title} | {severity} | {status} | {assignee} | {age} |".format(
            id=item.get("id"),
            title=item.get("title"),
            severity={"critical": "严重", "warning": "警告", "info": "提示"}.get(
                str(item.get("severity")), str(item.get("severity"))
            ),
            status=_INCIDENT_STATUS_LABELS.get(str(item.get("status")), str(item.get("status"))),
            assignee=item.get("assignee") or "未分派",
            age="{} 分钟".format(item.get("age_minutes")) if item.get("age_minutes") is not None else "-",
        ))
    return lines


def _metrics_line(metrics: Dict[str, Any]) -> str:
    if not metrics:
        return "24 小时统计暂不可用。"
    compliance = metrics.get("sla_compliance")
    return "24 小时：新建 {total} 张，未处理 {unresolved} 张，平均响应 MTTA {mtta} 分钟，平均恢复 MTTR {mttr} 分钟，SLA 达成率 {sla}。".format(
        total=metrics.get("total", 0),
        unresolved=metrics.get("unresolved", 0),
        mtta=metrics.get("mtta_minutes") if metrics.get("mtta_minutes") is not None else "-",
        mttr=metrics.get("mttr_minutes") if metrics.get("mttr_minutes") is not None else "-",
        sla="{}%".format(compliance) if compliance is not None else "-",
    )


def _hint_verb(hint: str) -> str:
    return {
        "ack_incident": "认领", "assign_incident": "分派", "resolve_incident": "解决",
        "close_incident": "关闭", "add_incident_note": "备注",
    }.get(hint, "处理")


def _clean(params: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in params.items() if value not in (None, "")}
