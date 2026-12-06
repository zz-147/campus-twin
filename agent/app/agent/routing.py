# -*- coding: utf-8 -*-
"""W12.1 规则优先层：写操作/明确意图在 LLM 之前确定性短路路由。

背景：真实 LLM 下“把已恢复的告警清空”意图路由不稳定，偶尔不生成危险 action 卡片。
本模块提供**纯规则、确定性、零网络**的路由层：

- 先匹配显式写操作 / onboarding / path / alert_groups / notify / recon / ops 规则；
- 命中则直接给出 plan，trace 标 ``route_source=rule``，不进入 LLM 路由；
- 未命中才回退到原有启发式/LLM 路由，trace 标 ``route_source=llm``；
- 规则带反例保护：解释型问题（“删除告警后为什么还在”“谁删了告警？看审计”）不会被吞成写操作。

优先级（先命中先短路，plan 按固定优先级合并）：
1. 清空/删除/清理/移除 + 告警 → steward（action_hint=clear_cleared_alerts）
2. 静默/忽略/屏蔽 + 告警 → steward（action_hint=silence_alert）
3. 删除/清空 + 对话/会话/历史记录 → steward（delete_conversation/clear_conversations）
4. 路径/怎么走/断点 + 两个端点 → path_trace
5. 告警根因/分组/抑制 → alert_groups
6. 通知/Webhook → notify
7. 新设备/发现设备/加到场景 → recon
8. 加设备/新增/接入 + 设备 + 配置/怎么加 → onboarding
9. 真实运维（ops）：设置词 + 改动词 → 下发网络级设置；回滚/撤销 + 变更 → 回滚；
   纳管 → 设备纳管；故障单 + 认领/分派/解决/关闭 → 故障单处置（都只生成确认卡片）；
   可用率 / 报表 / 日报周报月报 / 抖动 → 运维报表（只读，统计窗口从问题里取，默认近 7 天）
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: campus-twin 项目根（routing.py -> agent/app/agent -> agent/app -> agent -> campus-twin）
PROJECT_ROOT = Path(__file__).resolve().parents[3]


# --------------------------------------------------------------------------- #
# 词表
# --------------------------------------------------------------------------- #
_WRITE_VERBS = ("清空", "删除", "删掉", "清理", "移除", "清除", "清掉", "清除掉",
                "clear", "delete", "remove", "clean")
_ALERT_OBJECTS = ("告警", "故障记录", "健康问题", "alert")
_CONVERSATION_OBJECTS = ("对话", "会话", "聊天记录", "聊天历史", "历史记录",
                         "conversation", "history", "chat")
_SILENCE_VERBS = ("静默", "忽略", "屏蔽", "忽略掉", "silence", "mute", "ignore")
_EXPLANATORY_MARKERS = (
    "为什么", "为何", "为啥", "原因", "怎么还", "还在", "是否", "会不会",
    "怎么解决", "如何解决", "审计", "谁删", "谁清", "谁改", "操作记录",
    "查看", "查询", "看看", "记录里", "怎么办",
)
_PATH_WORDS = ("路径", "怎么走", "经过", "trace", "path", "哪条链路",
               "通路上", "哪里断", "断点", "哪一跳", "哪一段", "路由路径")
_ACCESS_FAIL_WORDS = ("访问不通", "访问不了", "通不通", "怎么访问", "为什么访问")
_ALERT_GROUP_WORDS = ("根因", "分组", "聚合", "抑制", "告警组", "根因分析")
_ALERT_GROUP_QUERY_WORDS = ("有哪些", "哪些", "多少", "几条", "概况", "情况", "状态", "现在", "当前")
_NOTIFY_WORDS = ("通知", "webhook", "钉钉", "飞书", "企微", "告警推送", "告警通知")
#: 拓扑规划：动作词 + 对象词同时出现才命中（"查看拓扑/现在拓扑什么样"不会误入）
_TOPOLOGY_PLAN_ACTIONS = ("设计", "规划", "搭建", "生成", "画", "出个", "出一份", "推荐")
_TOPOLOGY_PLAN_OBJECTS = ("拓扑", "组网", "校园网", "网络结构", "网络规划")

_RECON_WORDS = ("新设备", "发现新设备", "发现设备", "新接入", "新加的", "新上线",
                "待确认的新设备", "pending", "加到场景", "加入场景", "加进场景")
#: “主机已重新上线”里的“新上线”不是说有新设备，匹配前先摘掉
_NOT_RECON_PHRASES = ("重新上线", "重新接入")
#: W15：场景设备删除（删除/移除/撤销 + 设备/场景/刚加…）
_SCENE_DELETE_VERBS = ("删除", "删掉", "移除", "撤销", "去掉", "清掉", "清理", "清除")
_SCENE_DELETE_SPECIFIC = (
    "刚加", "刚才", "刚刚", "新加", "新增", "加的设备", "场景设备",
    "场景里的设备", "3d场景", "设备删",
)
_SCENE_DELETE_DEVICE_NAME_RE = re.compile(
    # 注意：不能用 \b —— Python 的 \w 含中文，"PC-JX3从场景..." 中 3 与 从 都是 word 字符，\b 不成立
    r"(?<![A-Za-z0-9])(?:PC|SW|AP|SRV|RTR|NC)[A-Za-z0-9_-]*(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ONBOARDING_STRONG = ("加设备", "新增设备", "接入一台", "接入交换机", "加一台", "新增一台",
                      "再加一台", "再接一台", "想加", "帮我加", "加个", "放一台", "放个",
                      "部署一台", "新装", "新接入", "新建一栋", "建一栋", "新建楼")
_DEVICE_WORDS = ("交换机", "路由器", "服务器", "2960", "3650", "4331", "设备", "pc", "电脑")
_ONBOARDING_HOW_WORDS = ("怎么", "如何", "方案", "步骤", "配置", "教程", "接线", "部署", "怎么加")
_DIAGNOSIS_HINTS = ("离线", "掉线", "故障", "不可达", "异常", "ping", "断了", "中断",
                    "为什么", "宕", "卡", "丢包")
_ENDPOINT_RE = re.compile(
    r"(?:\d{1,3}\.){3}\d{1,3}|pc-[a-z0-9-]+|server-\d+|sw-[a-z0-9-]+|core-\d+|router-\d+",
    re.IGNORECASE,
)
#: IPv4（真实运维：从问题里提取 NTP / Syslog / 待纳管设备的地址）
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
#: “NC”整词（避免 sync 之类单词里的 nc 误命中）
_NC_WORD_RE = re.compile(r"(?<![a-z])nc(?![a-z])")
#: W13：MCP filesystem 文件读取（configs/docs 下路径）
_MCP_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/])?(?:configs|docs)[\\/][^\s，。；;\"'<>|]+", re.IGNORECASE
)
_MCP_READ_MARKERS = ("读", "读取", "看一下", "看下", "内容", "vlan", "配置", "文件", "有什么")

#: 真实运维（ops）：网络级设置下发 / 变更回滚 / 设备纳管 —— 动作词与对象词同时出现才命中
_OPS_SETTING_WORDS = ("ntp", "syslog", "netflow", "dns", "aaa", "时间同步", "时间服务器",
                      "时钟同步", "日志服务器", "系统日志", "域名服务器", "域名解析",
                      "认证服务器", "网络级设置", "网络设置")
_OPS_CHANGE_VERBS = ("改成", "改为", "设置为", "设置成", "配置为", "配置成", "换成", "换为",
                     "指向", "设为", "下发", "统一下", "统一为", "统一成", "推送", "清空", "清除",
                     "取消", "改一下", "修改", "调整", "更新")
#: 查询语境：出现这些词且没给地址 → 是在问现值，不是要下发
_OPS_QUERY_MARKERS = ("查看", "查询", "看看", "哪些", "能不能", "支不支持", "能力", "限制")
#: 问现值的语境（“当前的 ntp 是什么”）
_OPS_CURRENT_WORDS = ("当前", "现在", "目前", "查看", "查询", "看看")
#: 变更能力查询（“平台能下发什么”“支持哪些变更”）
_OPS_CAPABILITY_WORDS = ("能下发", "可以下发", "下发什么", "哪些变更", "变更能力", "能改哪些",
                         "能不能改", "支持哪些设置", "支持哪些变更")
#: “怎么/如何/命令”= 在问设备上的配置方法（知识库），不是让平台下发
_OPS_KNOWLEDGE_MARKERS = ("怎么", "如何", "命令", "cli", "ios", "写法", "模板", "语法")
_OPS_ROLLBACK_WORDS = ("回滚", "回退", "撤销", "rollback", "恢复到变更前", "恢复变更前")
_OPS_CHANGE_OBJECTS = ("变更", "下发", "上一次设置", "刚才的设置")
_OPS_ONBOARD_WORDS = ("纳管", "加入管理", "纳入管理", "加入 nc", "加到 nc", "交给 nc 管理", "onboard")
#: 故障单：动作词按"建单 > 分派 > 认领 > 备注 > 解决 > 关闭"取第一个命中的
_INCIDENT_WORDS = ("故障单", "工单", "incident")
_INCIDENT_CREATE_WORDS = ("新建", "创建", "建一个", "建一张", "提一个", "登记", "报障")
_INCIDENT_ASSIGN_WORDS = ("分给", "分配给", "指派", "派给", "转给", "责任人")
_INCIDENT_ACK_WORDS = ("认领", "我来处理", "我来跟", "接单", "开始处理", "处理一下")
_INCIDENT_NOTE_WORDS = ("备注", "记一下", "补充说明", "补充一句")
#: 明确的“标记解决”说法；其余说法（解决了 / 解决掉 / 把…解决）在疑问句里不算动作
_INCIDENT_RESOLVE_EXPLICIT = (
    "标记解决", "标记已解决", "标记为已解决", "标记为解决",
    "设为已解决", "置为已解决", "设为解决", "置为解决",
)
_INCIDENT_RESOLVE_WORDS = _INCIDENT_RESOLVE_EXPLICIT + (
    "已修复", "修好了", "处理完", "处理完成", "解决了", "解决掉", "结案",
)
#: “把 3 号故障单解决”“帮我解决故障单”——“解决”单独出现时要有祈使/处置语境才算动作
_INCIDENT_RESOLVE_RE = re.compile(r"(?:把|将|帮我|帮忙|请|麻烦|给我|现在)[^，。；;]{0,14}解决")
#: “故障单 3 解决了吗”“这个故障单谁能解决”是在问，不是让平台去改
_INCIDENT_QUESTION_WORDS = ("谁", "吗", "呢", "是不是", "能否", "能不能")
_INCIDENT_CLOSE_WORDS = ("关闭", "关掉", "关了", "结单")
#: 运维报表：问可用率 / 观测覆盖 / 抖动 / 报表 / 日报周报月报（"上周报告"里的"周报"不算）
_REPORT_WORD_RE = re.compile(r"可用率|观测覆盖|报表|[日周月]报(?!告)|抖动|不可用时长|sla ?达成率")
#: "可用率是怎么算的"问的是口径（知识库回答），不是要一份报表
_REPORT_KNOWLEDGE_MARKERS = ("什么是", "是什么", "定义", "口径", "怎么算", "如何计算", "计算方式")


@dataclass
class RouteDecision:
    """规则/回退路由结果（可安全写入 trace，不含敏感信息）。"""

    intent: str
    source: str = "llm"  # rule | llm
    rule: Optional[str] = None
    confidence: float = 0.5
    reason: str = ""
    matched: List[str] = field(default_factory=list)
    plan: List[Tuple[str, str]] = field(default_factory=list)
    action_hint: Optional[str] = None

    def to_trace(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "intent": self.intent,
            "rule": self.rule,
            "confidence": self.confidence,
            "reason": self.reason,
            "matched": list(self.matched),
            "action_hint": self.action_hint,
            "plan": [{"role": role, "objective": objective} for role, objective in self.plan],
        }


def _contains_any(text: str, words: Tuple[str, ...]) -> bool:
    return any(word in text for word in words)


def _has_explanatory_marker(text: str) -> bool:
    return any(marker in text for marker in _EXPLANATORY_MARKERS)


def _endpoints(text: str) -> List[str]:
    return sorted(set(match.group(0).lower() for match in _ENDPOINT_RE.finditer(text or "")))


def extract_mcp_path(question: str) -> Optional[str]:
    """从问题中提取 MCP filesystem 路径（configs/docs 下），供 mcp_read 节点使用。

    相对路径（如 ``configs/core-3650.txt``）会解析为 campus-twin 项目根下的绝对路径，
    以匹配 MCP filesystem server 的 allowed directories。
    """
    match = _MCP_PATH_RE.search(question or "")
    if not match:
        return None
    raw = match.group(0).replace("/", "\\")
    if re.match(r"^[A-Za-z]:", raw):
        return raw
    return str((PROJECT_ROOT / raw).resolve())


def _match_write_alerts(text: str) -> Optional[Tuple[str, str, str]]:
    """返回 (intent, rule, action_hint) 或 None。"""
    if not (_contains_any(text, _WRITE_VERBS) and _contains_any(text, _ALERT_OBJECTS)):
        return None
    if _has_explanatory_marker(text):
        return None
    return "steward", "write_clear_alerts", "clear_cleared_alerts"


def _match_silence_alerts(text: str) -> Optional[Tuple[str, str, str]]:
    if not (_contains_any(text, _SILENCE_VERBS) and _contains_any(text, _ALERT_OBJECTS)):
        return None
    if _has_explanatory_marker(text):
        return None
    return "steward", "write_silence_alerts", "silence_alert"


def _match_write_conversations(text: str) -> Optional[Tuple[str, str, str]]:
    if not (_contains_any(text, _WRITE_VERBS) and _contains_any(text, _CONVERSATION_OBJECTS)):
        return None
    if _has_explanatory_marker(text):
        return None
    # “删除/移除 + 会话” → delete_conversation；“清空/清理 + 所有/历史” → clear_conversations
    delete_style = any(word in text for word in ("删除", "删掉", "移除", "delete", "remove"))
    clear_style = any(word in text for word in ("清空", "清理", "清除", "所有", "全部", "历史",
                                                "clear", "clean"))
    hint = "delete_conversation" if delete_style and not clear_style else "clear_conversations"
    return "steward", "write_conversations", hint


def _match_path(text: str) -> Optional[Tuple[str, str, str]]:
    if _contains_any(text, _PATH_WORDS):
        return "path_trace", "path_explicit", None
    endpoints = _endpoints(text)
    if len(endpoints) >= 2 and _contains_any(text, _ACCESS_FAIL_WORDS):
        return "path_trace", "path_endpoints", None
    return None


def _match_alert_groups(text: str) -> Optional[Tuple[str, str, str]]:
    if _contains_any(text, _ALERT_GROUP_WORDS):
        return "alert_groups", "alert_groups_keyword", None
    if _contains_any(text, _NOTIFY_WORDS):
        return None
    if _contains_any(text, ("告警", "故障记录", "健康问题")) and _contains_any(
        text, _ALERT_GROUP_QUERY_WORDS
    ):
        return "alert_groups", "alert_groups_query", None
    return None


def _match_notify(text: str) -> Optional[Tuple[str, str, str]]:
    if _contains_any(text, _NOTIFY_WORDS):
        return "notify", "notify_keyword", None
    return None


def _match_topology_plan(text: str) -> Optional[Tuple[str, str, str]]:
    has_object = _contains_any(text, _TOPOLOGY_PLAN_OBJECTS)
    if not has_object:
        return None
    # 疑问句是知识问答（"怎么把拓扑导入画布？"问的是操作方法，不是要设计方案）
    if _contains_any(text, ("怎么", "如何", "什么是", "为什么", "吗")):
        return None
    if _contains_any(text, _TOPOLOGY_PLAN_ACTIONS):
        return "topology_plan", "topology_plan_keyword", None
    if re.search(r"帮我?设计|帮我?规划|帮我?搭", text):
        return "topology_plan", "topology_plan_keyword", None
    return None


def _match_scene_delete(text: str) -> Optional[Tuple[str, str, str]]:
    if not _contains_any(text, _SCENE_DELETE_VERBS):
        return None
    if _has_explanatory_marker(text):
        return None
    # “撤销刚才下发的变更”是变更回滚，不是删场景设备
    if _contains_any(text, _OPS_CHANGE_OBJECTS):
        return None
    has_specific = _contains_any(text, _SCENE_DELETE_SPECIFIC)
    has_device_name = bool(_SCENE_DELETE_DEVICE_NAME_RE.search(text))
    # 复合句里“发现新设备/删除历史对话”不能误判为删除场景设备
    has_other_objects = _contains_any(text, _ALERT_OBJECTS + _CONVERSATION_OBJECTS)
    if has_other_objects and not has_specific and not has_device_name:
        return None
    if has_specific or has_device_name:
        return "onboarding", "scene_delete", "remove_scene_device"
    if "设备" in text:
        return "onboarding", "scene_delete", "remove_scene_device"
    return None


def _match_recon(text: str) -> Optional[Tuple[str, str, str]]:
    # “主机已重新上线”里的“新上线”不是说有新设备，匹配前先摘掉
    probe = text
    for phrase in _NOT_RECON_PHRASES:
        probe = probe.replace(phrase, "")
    if _contains_any(probe, _RECON_WORDS):
        return "recon", "recon_keyword", None
    if "发现" in probe and "设备" in probe:
        return "recon", "recon_discover", None
    return None


def _match_onboarding(text: str) -> Optional[Tuple[str, str, str]]:
    if not _contains_any(text, _DEVICE_WORDS):
        return None
    # “发现新设备/加到场景”属于 recon，不是加设备
    if _contains_any(text, ("加到场景", "加入场景", "加进场景", "发现新设备", "待确认的新设备")):
        return None
    # 故障描述优先诊断，不能当“加设备”
    if _contains_any(text, _DIAGNOSIS_HINTS) and not any(
        word in text for word in ("怎么加", "如何加", "方案", "配置", "接线")
    ):
        return None
    if _contains_any(text, _ONBOARDING_STRONG):
        return "onboarding", "onboarding_device", None
    if "接入" in text and _contains_any(text, _ONBOARDING_HOW_WORDS):
        return "onboarding", "onboarding_how", None
    if _contains_any(text, ("加", "新增", "新装", "装一台")) and _contains_any(
        text, ("交换机", "路由器", "2960", "3650", "4331", "服务器")
    ):
        return "onboarding", "onboarding_add", None
    return None


def _match_mcp_read(text: str) -> Optional[Tuple[str, str, str]]:
    match = _MCP_PATH_RE.search(text)
    if not match:
        return None
    if not any(marker in text for marker in _MCP_READ_MARKERS):
        return None
    return "mcp_read", "mcp_read_file", None


def _match_mcp_tools(text: str) -> Optional[Tuple[str, str, str]]:
    if "mcp" not in text:
        return None
    if any(word in text for word in ("工具", "tool", "接入", "server", "服务", "能力")):
        return "mcp_tools", "mcp_list_tools", None
    return None


def _ops_settings(text: str) -> Optional[Tuple[str, str, str]]:
    """设置词 + 改动词 → 下发；设置词 + 查询语境 / 能力词 → 查询当前值 / 能力。

    “2960 上怎么配置 NTP”“syslog 是什么”问的是设备命令或概念（知识库），不是让平台
    下发——带"怎么/如何/命令"且没有"帮我/平台/NC"这类祈使或平台语境时不命中；
    “当前的 ntp 是什么”问的是现值，照常进入查询。
    """
    # 回滚另有规则（“撤销刚才下发的 ntp”不能被当成再下发一次）
    if _contains_any(text, _OPS_ROLLBACK_WORDS):
        return None
    wants_current = _contains_any(text, _OPS_CURRENT_WORDS)
    conceptual = _contains_any(text, ("什么是", "是什么", "意思")) and not wants_current
    relevant = _contains_any(text, _OPS_CAPABILITY_WORDS) or (
        _contains_any(text, _OPS_SETTING_WORDS) and not conceptual
    )
    if not relevant:
        return None
    on_platform = _contains_any(
        text, ("帮我", "请", "麻烦", "执行", "平台", "全网", "所有设备", "全部设备")
    ) or bool(_NC_WORD_RE.search(text))
    if _contains_any(text, _OPS_KNOWLEDGE_MARKERS) and not on_platform:
        return None
    # “平台能下发什么”是在问能力，即使句子里有“下发”也不是要下发
    if _contains_any(text, _OPS_CAPABILITY_WORDS):
        return "ops", "ops_settings_query", None
    has_ip = bool(_IPV4_RE.search(text))
    # 给了地址 = 明确要下发；没给地址时，"现在/当前/查看…"是在问现值，不算下发
    wants_apply = _contains_any(text, _OPS_CHANGE_VERBS) and (
        has_ip or (not wants_current and not _contains_any(text, _OPS_QUERY_MARKERS))
    )
    if wants_apply:
        return "ops", "ops_settings_apply", "apply_network_settings"
    return "ops", "ops_settings_query", None


def _match_ops_settings_apply(text: str) -> Optional[Tuple[str, str, str]]:
    result = _ops_settings(text)
    return result if result is not None and result[2] else None


def _match_ops_settings_query(text: str) -> Optional[Tuple[str, str, str]]:
    result = _ops_settings(text)
    return result if result is not None and not result[2] else None


def _match_ops_rollback(text: str) -> Optional[Tuple[str, str, str]]:
    if not _contains_any(text, _OPS_ROLLBACK_WORDS):
        return None
    has_change = _contains_any(text, _OPS_CHANGE_OBJECTS) or bool(
        re.search(r"(?:变更|change)\s*#?\s*\d+", text)
    )
    if not has_change:
        return None
    # “回滚是怎么做的”是知识问答；除非有明确祈使词
    if _has_explanatory_marker(text) and not _contains_any(
        text, ("请", "帮我", "帮忙", "执行", "立即", "立刻", "现在把", "麻烦")
    ):
        return None
    return "ops", "ops_rollback", "rollback_change"


def _match_ops_onboard(text: str) -> Optional[Tuple[str, str, str]]:
    if not _contains_any(text, _OPS_ONBOARD_WORDS):
        return None
    if any(word in text for word in ("什么", "怎么", "如何", "为什么")):
        return None
    return "ops", "ops_onboard", "onboard_device"


def _match_incident(text: str) -> Optional[Tuple[str, str, str]]:
    if not _contains_any(text, _INCIDENT_WORDS):
        return None
    if _has_explanatory_marker(text) and not _contains_any(
        text, ("请", "帮我", "帮忙", "执行", "立即", "立刻", "现在把", "麻烦")
    ):
        return "ops", "incident_query", None
    asking = _contains_any(text, _INCIDENT_QUESTION_WORDS)
    explicit_resolve = _contains_any(text, _INCIDENT_RESOLVE_EXPLICIT)
    for words, hint in (
        (_INCIDENT_CREATE_WORDS, "create_incident"),
        (_INCIDENT_ASSIGN_WORDS, "assign_incident"),
        (_INCIDENT_ACK_WORDS, "ack_incident"),
        (_INCIDENT_NOTE_WORDS, "add_incident_note"),
        (_INCIDENT_RESOLVE_WORDS, "resolve_incident"),
        (_INCIDENT_CLOSE_WORDS, "close_incident"),
    ):
        if hint == "resolve_incident" and asking and not explicit_resolve:
            continue
        if _contains_any(text, words):
            return "ops", "incident", hint
    # “把 3 号故障单解决”“帮我解决故障单”：光一个“解决”要有处置语境才算动作
    if not asking and _INCIDENT_RESOLVE_RE.search(text):
        return "ops", "incident", "resolve_incident"
    return "ops", "incident", None


def _match_ops_report(text: str) -> Optional[Tuple[str, str, str]]:
    """问可用率 / 报表 → 运维报表（只读）。统计窗口由角色从问题里取，默认近 7 天。"""
    if not _REPORT_WORD_RE.search(text):
        return None
    if _contains_any(text, _REPORT_KNOWLEDGE_MARKERS):
        return None
    return "ops", "ops_report", None


#: 规则匹配器（顺序即优先级；命中后合并 plan 仍按固定优先级）
_MATCHERS = (
    ("mcp_read", _match_mcp_read),
    ("mcp_tools", _match_mcp_tools),
    ("topology_plan", _match_topology_plan),
    ("ops_settings_apply", _match_ops_settings_apply),
    ("ops_settings_query", _match_ops_settings_query),
    ("ops_rollback", _match_ops_rollback),
    ("ops_onboard", _match_ops_onboard),
    ("ops_report", _match_ops_report),
    ("incident", _match_incident),
    ("write_clear_alerts", _match_write_alerts),
    ("write_silence_alerts", _match_silence_alerts),
    ("write_conversations", _match_write_conversations),
    ("scene_delete", _match_scene_delete),
    ("path", _match_path),
    ("alert_groups", _match_alert_groups),
    ("notify", _match_notify),
    ("recon", _match_recon),
    ("onboarding", _match_onboarding),
)

#: plan 固定优先级（与 classic plan 的既有顺序一致：steward → path → alert_groups → notify → recon → onboarding）
_PLAN_PRIORITY = (
    "mcp_read",
    "mcp_tools",
    "topology_plan",
    "ops",
    "steward",
    "path_trace",
    "alert_groups",
    "notify",
    "recon",
    "onboarding",
    "scene",
)

#: 对外暴露的规则名（/api/roles、README、测试用）
ROUTE_RULE_NAMES: Tuple[str, ...] = tuple(name for name, _ in _MATCHERS)

_OBJECTIVES = {
    "topology_plan": "根据需求描述生成校园网拓扑设计草案（确认后存入拓扑规划）",
    "ops": "处理真实运维请求（网络级设置下发 / 变更回滚 / 设备纳管 / 故障单），只生成确认卡片",
    "mcp_read": "通过 MCP filesystem 读取 configs/docs 文件（只读）",
    "mcp_tools": "列出外部 MCP servers 接入的工具（只读）",
    "steward": "处理数据管理请求（告警 / 会话 / 审计）",
    "path_trace": "追踪源/目的主机之间的网络路径",
    "alert_groups": "查询告警根因分组与上游抑制情况",
    "notify": "查询告警通知（Webhook）状态",
    "scene_delete": "解析场景设备并生成 remove_scene_device 确认卡片",
    "recon": "侦察新设备并推断归属（可加入场景）",
    "onboarding": "生成设备接入方案与场景操作",
    "scene": "生成 3D 场景布局建议",
}


def route_question(question: str) -> RouteDecision:
    """规则优先路由：命中返回 source=rule；未命中返回 source=llm（空 plan，由调用方回退）。"""
    text = (question or "").strip().lower()
    if not text:
        return RouteDecision(intent="", source="llm", reason="empty question")
    matched: List[Tuple[str, str, str]] = []
    for rule_name, matcher in _MATCHERS:
        result = matcher(text)
        if result is not None:
            matched.append((rule_name, result[0], result[2] or ""))
    if not matched:
        return RouteDecision(intent="", source="llm", reason="no explicit rule matched")
    roles: List[str] = []
    action_hint: Optional[str] = None
    for rule_name, role, hint in matched:
        if role not in roles:
            roles.append(role)
        if hint and action_hint is None:
            action_hint = hint
    roles.sort(key=lambda role: _PLAN_PRIORITY.index(role) if role in _PLAN_PRIORITY else 99)
    plan = [(role, _OBJECTIVES.get(role, role)) for role in roles[:3]]
    return RouteDecision(
        intent=roles[0],
        source="rule",
        rule="+".join(name for name, _, _ in matched),
        confidence=1.0,
        reason="explicit rule matched: %s" % ", ".join(name for name, _, _ in matched),
        matched=[name for name, _, _ in matched],
        plan=plan,
        action_hint=action_hint,
    )
