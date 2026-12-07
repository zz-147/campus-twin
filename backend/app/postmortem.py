# -*- coding: utf-8 -*-
"""故障复盘（postmortem）：把一张已解决的故障单整理成"发生了什么 / 为什么 / 下次怎么避免"。

分工（重要）
============
- **事实**由平台数据自动汇总，不经过大模型：发现方式、MTTA / MTTR / SLA、合并后的时间线
  （告警首次出现 → 变更 → 建单 → 认领 → 备注 → 解决）、同设备的伴生告警、故障发生前一
  小时内的变更、同类故障重复次数。每一项都能在库里找到出处；
- **判断**（类别 / 根因 / 做得好的 / 待改进的 / 改进项）由人填写。可以先用 AI 出草稿再改：
  Agent 的大模型只拿到上面这些事实；它给不出合格结果时这里用规则模板兜底，而模板只陈述
  事实撑得住的结论（比如"建单后 45 分钟无人认领"），不猜根因。

落库的只有"判断"部分（``incidents.postmortem``，JSON）；事实每次读取时现算，不会过期。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Sequence

from .incidents import EVENT_LABELS, IncidentError, IncidentService
from .nc_changes import KIND_LABELS, STATUS_LABELS
from .store import Store

POSTMORTEM_CATEGORIES: Dict[str, str] = {
    "network": "链路 / 网络",
    "device": "设备硬件 / 系统",
    "config": "配置变更",
    # security_* 告警的草稿类别（见 _ALERT_HINTS / _CATEGORY_ACTIONS）。
    # 漏掉这一项会让安全类故障的 AI 草稿永远存不下去（保存校验 422）。
    "security": "安全事件",
    "human": "人为操作",
    "external": "外部因素（供电 / 上游）",
    "unknown": "待确认",
}
#: 只有已解决 / 已关闭的单才能复盘
REVIEW_STATES = ("resolved", "closed")
#: 故障发生前多长时间内执行的变更算"刚改过"
CHANGE_LOOKBACK_SECONDS = 3600.0
TEXT_MAX = 2000
ITEM_TEXT_MAX = 200
ITEMS_MAX = 20
AI_ENGINES = ("llm", "template", "none")
REPEAT_WINDOWS = (("last_7d", "近 7 天", 7), ("last_30d", "近 30 天", 30))

_FIELD_LABELS = {"root_cause": "根因", "what_went_well": "做得好的", "what_went_wrong": "待改进的"}
_SOURCE_ORDER = {"alert": 0, "change": 1, "incident": 2}
_SOURCE_LABELS = {"alert": "告警", "change": "变更", "incident": "故障单"}

# 告警类型 → 默认类别 / 排查方向。模板只给方向，不下根因结论。
_ALERT_HINTS: Dict[str, Dict[str, str]] = {
    "host_down": {
        "category": "network",
        "direction": "先查接入交换机端口状态与线缆，再核对该主机的地址、网关和所在 VLAN",
    },
    "device_unreachable": {
        "category": "device",
        "direction": "先 ping 管理地址，区分设备宕机和管理路径中断，再查上联口、路由和 NC 凭据",
    },
    "device_credential": {
        "category": "config",
        "direction": "核对 NC 保存的设备凭据与设备上的实际配置是否一致",
    },
    "link_down": {"category": "network", "direction": "逐段核对链路两端端口状态、光模块与线缆"},
    "device_isolation": {
        "category": "device",
        "direction": "按隔离设备的上联逐条核对端口/线缆/电源，确认是设备级故障还是多条上联同时中断",
    },
    "health_issue": {
        "category": "unknown",
        "direction": "以 NC 的原始健康问题描述为准，结合该设备近期告警判断是新故障还是滞后记录",
    },
    "device_offline": {
        "category": "device",
        "direction": "检查设备电源与上联链路；刚重启过的话等引导期结束再判断",
    },
    "security_rogue_host": {
        "category": "security",
        "direction": "核对新 MAC 的接入端口与使用人，确认是否授权；未授权则隔离端口并加入黑名单",
    },
    "security_host_changed": {
        "category": "security",
        "direction": "核对主机换端口/换 IP 的原因与变更记录，确认是否为私接、搬迁或 DHCP 变更",
    },
    "security_ip_conflict": {
        "category": "security",
        "direction": "在接入交换机上核对 ARP/MAC 表与端口安全配置，定位伪造 MAC 的来源端口",
    },
    "security_arp_spoof": {
        "category": "security",
        "direction": "这是仿真演练事件；真实环境需结合 DAI/DHCP Snooping 与交换机 ARP 表定位",
    },
    "security_ddos": {
        "category": "security",
        "direction": "这是仿真演练事件；真实环境需结合 SNMP/NetFlow 流量与端口利用率确认攻击源",
    },
}
_DEFAULT_HINT = {"category": "unknown", "direction": "结合该设备近期告警、采集状态和路径追踪结果进一步定位"}

_CATEGORY_ACTIONS = {
    "network": "核对接入端口与线缆，必要时更换后观察",
    "device": "检查设备电源与运行状态，必要时重启后观察",
    "config": "核对变更前后的配置差异，确认是否需要回退",
    "security": "隔离可疑终端/端口，核对资产白名单与交换机 ARP/端口安全配置",
    "human": "把这次涉及的步骤补进操作手册，避免再次误操作",
    "external": "与供电 / 上游线路的责任方确认原因，并补一条检测规则让监控先发现",
    "unknown": "确认根因后在复盘中补全",
}


class PostmortemError(Exception):
    """复盘操作不合法；``status`` 是接口层应返回的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _text(value: Any) -> str:
    return str(value or "").strip()


def _float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _round1(value: Optional[float]) -> Optional[float]:
    return round(value, 1) if value is not None else None


def _fmt_ts(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts is not None else "—"


def _fmt_duration(minutes: Optional[float]) -> str:
    if minutes is None:
        return "—"
    minutes = max(minutes, 0.0)
    if minutes < 1.0:
        return "不到 1 分钟"
    if minutes < 60.0:
        return "{} 分钟".format(int(minutes))
    return "{} 小时 {} 分钟".format(int(minutes // 60), int(minutes % 60))


# --------------------------------------------------------------------------- #
# 事实：全部来自平台数据
# --------------------------------------------------------------------------- #
def _alert_entry(alert: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": alert.get("id"),
        "title": _text(alert.get("title")),
        "detail": _text(alert.get("detail")),
        "alert_type": alert.get("alert_type"),
        "severity": alert.get("severity"),
        "first_seen_at": _float(alert.get("observed_at") or alert.get("created_at")),
        "cleared_at": _float(alert.get("resolved_at")) if alert.get("state") == "cleared" else None,
        "clear_reason": alert.get("clear_reason"),
    }


def build_facts(
    incident: Dict[str, Any],
    own_alerts: Sequence[Dict[str, Any]],
    related_alerts: Sequence[Dict[str, Any]],
    changes: Sequence[Dict[str, Any]],
    repeat_counts: Dict[str, int],
    now: float,
) -> Dict[str, Any]:
    """把故障单和它的关联记录整理成复盘用的事实（纯函数，便于单测）。"""
    opened_at = _float(incident.get("opened_at")) or now
    resolved_at = _float(incident.get("resolved_at"))
    acknowledged_at = _float(incident.get("acknowledged_at"))
    end = resolved_at if resolved_at is not None else now
    auto = bool(_text(incident.get("dedup_key")))
    sla_minutes = int(incident.get("sla_minutes") or 0)
    mtta = (acknowledged_at - opened_at) / 60.0 if acknowledged_at is not None else None
    mttr = (resolved_at - opened_at) / 60.0 if resolved_at is not None else None
    level = int(incident.get("escalation_level") or 0)

    # 本次故障对应的那次告警发生：建单时它正活跃，所以首次出现不晚于建单后 1 分钟；
    # 取其中最晚的一次。其余的（更早的、之后的）算历史发生。
    entries = [_alert_entry(alert) for alert in own_alerts]
    current = [e for e in entries if e["first_seen_at"] is not None and e["first_seen_at"] <= opened_at + 60]
    primary = current[-1] if current else None
    history = [e for e in entries if e is not primary]

    events: List[Dict[str, Any]] = []
    if primary is not None:
        events.append({
            "at": primary["first_seen_at"], "source": "alert", "label": "告警首次出现",
            "detail": primary["title"], "operator": "system",
        })
        if primary["cleared_at"] is not None:
            events.append({
                "at": primary["cleared_at"], "source": "alert", "label": "告警恢复",
                "detail": _text(primary.get("clear_reason")) or "关联告警恢复", "operator": "system",
            })
    for item in incident.get("timeline") or []:
        if not isinstance(item, dict) or _float(item.get("at")) is None:
            continue
        events.append({
            "at": _float(item.get("at")), "source": "incident",
            "label": EVENT_LABELS.get(item.get("event"), str(item.get("event"))),
            "detail": _text(item.get("detail")), "operator": str(item.get("operator") or ""),
        })
    for change in changes:
        at = _float(change.get("created_at"))
        if at is None:
            continue
        events.append({
            "at": at, "source": "change",
            "label": "变更：{}".format(_text(change.get("title"))),
            "detail": "{} · {} · 发起人 {}".format(
                KIND_LABELS.get(change.get("kind"), change.get("kind")),
                STATUS_LABELS.get(change.get("status"), change.get("status")),
                change.get("operator") or "-",
            ),
            "operator": str(change.get("operator") or ""),
        })
    events.sort(key=lambda event: (event["at"], _SOURCE_ORDER[event["source"]]))
    for event in events:
        event["source_label"] = _SOURCE_LABELS[event["source"]]
        event["at_iso"] = _fmt_ts(event["at"])

    human_notes = [
        _text(item.get("detail")) for item in (incident.get("timeline") or [])
        if isinstance(item, dict) and item.get("event") == "note" and _text(item.get("detail"))
    ]
    repeats = {
        key: int(repeat_counts.get(key) or 0) for key, _, _ in REPEAT_WINDOWS
    }
    repeats["label"] = "、".join(
        "{} {} 次".format(label, repeats[key]) for key, label, _ in REPEAT_WINDOWS
    )
    # 第一次升级是建单后多久：取时间线里最早的"超时升级"事件（escalated_at 记的是最近一次）
    escalated_events = [
        _float(item.get("at")) for item in (incident.get("timeline") or [])
        if isinstance(item, dict) and item.get("event") == "escalated" and _float(item.get("at")) is not None
    ]
    first_escalation = (
        (min(escalated_events) - opened_at) / 60.0 if escalated_events else None
    )

    summary = "{} {}".format(_fmt_ts(opened_at), _text(incident.get("title")) or "未命名故障")
    summary += "，{}；".format("监控自动建单" if auto else "人工建单")
    if resolved_at is not None:
        summary += "{} 解决，历时 {}".format(_fmt_ts(resolved_at), _fmt_duration(mttr))
    else:
        summary += "尚未标记解决"
    summary += "；" + (
        "{}后由 {} 认领".format(_fmt_duration(mtta), incident.get("assignee") or "值班员")
        if acknowledged_at is not None else "尚未认领"
    )
    if incident.get("sla_breached_at") is not None:
        summary += "；超过 SLA（{} 分钟）".format(sla_minutes)
    elif resolved_at is not None and sla_minutes > 0:
        summary += "；在 SLA（{} 分钟）内解决".format(sla_minutes)
    if level > 0:
        summary += "；无人认领升级到第 {} 级".format(level)
    summary += "。"

    return {
        "summary": summary,
        "opened_at": opened_at,
        "resolved_at": resolved_at,
        "alert_type": (primary or {}).get("alert_type") or incident.get("alert_type"),
        "detection": {"mode": "auto" if auto else "manual", "label": "监控自动建单" if auto else "人工建单"},
        "metrics": {
            "mtta_minutes": _round1(mtta),
            "mttr_minutes": _round1(mttr),
            "duration_minutes": _round1((end - opened_at) / 60.0),
            "mtta_label": _fmt_duration(mtta),
            "mttr_label": _fmt_duration(mttr),
            "sla_minutes": sla_minutes,
            "sla_breached": incident.get("sla_breached_at") is not None,
            "escalation_level": level,
            "first_escalation_minutes": _round1(first_escalation),
            "clock_paused_minutes": _round1(_float(incident.get("clock_paused_minutes"))),
        },
        "alert": primary,
        "alert_history": [
            {
                "first_seen_at": e["first_seen_at"], "cleared_at": e["cleared_at"],
                "duration_label": _fmt_duration(
                    (e["cleared_at"] - e["first_seen_at"]) / 60.0
                    if e["cleared_at"] is not None and e["first_seen_at"] is not None else None
                ),
            }
            for e in reversed(history[-5:])
        ],
        "timeline": events,
        "human_notes": human_notes,
        "related_alerts": [
            {
                "title": _text(alert.get("title")), "severity": alert.get("severity"),
                "alert_type": alert.get("alert_type"),
                "first_seen_at": _float(alert.get("observed_at") or alert.get("created_at")),
                "cleared_at": _float(alert.get("resolved_at")) if alert.get("state") == "cleared" else None,
            }
            for alert in related_alerts
        ],
        "changes_before": [
            {
                "id": change.get("id"), "kind": change.get("kind"), "title": _text(change.get("title")),
                "status": change.get("status"), "operator": change.get("operator"),
                "created_at": _float(change.get("created_at")),
                "minutes_before": _round1((opened_at - _float(change.get("created_at"))) / 60.0)
                if _float(change.get("created_at")) is not None else None,
            }
            for change in changes
        ],
        "change_lookback_minutes": int(CHANGE_LOOKBACK_SECONDS // 60),
        "repeats": repeats,
    }


# --------------------------------------------------------------------------- #
# 判断：规则模板（兜底）与人工填写的校验
# --------------------------------------------------------------------------- #
def template_review(facts: Dict[str, Any], now: float) -> Dict[str, Any]:
    """规则模板草稿：只写事实撑得住的结论，根因一律标"待确认"并给排查方向。"""
    alert_type = str(facts.get("alert_type") or "")
    hint = _ALERT_HINTS.get(alert_type, _DEFAULT_HINT)
    metrics = facts.get("metrics") or {}
    detection = facts.get("detection") or {}
    mtta, mttr = metrics.get("mtta_minutes"), metrics.get("mttr_minutes")
    sla = int(metrics.get("sla_minutes") or 0)
    level = int(metrics.get("escalation_level") or 0)
    changes = facts.get("changes_before") or []
    repeats = facts.get("repeats") or {}

    direction = hint["direction"]
    if changes:
        direction = "故障前 {} 分钟内执行过变更（{}），先核对是否与这次变更有关；".format(
            int(changes[-1].get("minutes_before") or 0), "、".join(c["title"] for c in changes[:3])
        ) + direction
    root_cause = "待确认。排查方向：{}。".format(direction)

    well: List[str] = []
    if detection.get("mode") == "auto":
        well.append("故障由监控自动发现并建单")
    if mtta is not None:
        well.append(
            "{} 分钟内完成认领".format(int(mtta)) if sla > 0 and mtta <= sla / 2.0
            else "建单后 {} 认领".format(_fmt_duration(mtta))
        )
    if mttr is not None and not metrics.get("sla_breached") and sla > 0:
        well.append("在 SLA（{} 分钟）内解决".format(sla))
    notes = facts.get("human_notes") or []
    if notes:
        well.append("处理过程留有 {} 条备注，过程可追溯".format(len(notes)))

    wrong: List[str] = []
    first_escalation = metrics.get("first_escalation_minutes")
    if level > 0:
        wrong.append("建单后 {}无人认领，升级到第 {} 级".format(_fmt_duration(first_escalation), level))
    if metrics.get("sla_breached"):
        wrong.append("超过 SLA（{} 分钟）才解决，MTTR {}".format(sla, _fmt_duration(mttr)))
    elif mttr is not None and mttr >= 120:
        wrong.append("恢复耗时较长（MTTR {}）".format(_fmt_duration(mttr)))
    if detection.get("mode") == "manual":
        wrong.append("故障不是监控发现的，依赖人工报障")
    if not notes:
        wrong.append("处理过程没有留备注，恢复原因只能从告警状态推断")
    related = facts.get("related_alerts") or []
    if related:
        wrong.append("同一设备在故障期间还有 {} 条其它告警，注意是否同源".format(len(related)))
    if int(repeats.get("last_7d") or 0) > 0:
        wrong.append("近 7 天同类故障出现 {} 次".format(repeats["last_7d"]))
    if changes:
        wrong.append("故障前 {} 分钟内执行过变更：{}".format(
            int(changes[-1].get("minutes_before") or 0), "、".join(c["title"] for c in changes[:3]),
        ))

    actions: List[str] = []
    if level > 0:
        actions.append("明确这类告警的认领责任人，避免再次升级")
    if metrics.get("sla_breached"):
        actions.append("复盘处置步骤里最耗时的环节，压缩恢复时间")
    if detection.get("mode") == "manual":
        actions.append("评估能否为这类故障补一条检测规则，让监控先发现")
    if not notes:
        actions.append("处理过程随手记备注，复盘时才有依据")
    if int(repeats.get("last_7d") or 0) > 0:
        actions.append("同类故障短期重复出现，安排一次根因排查")
    actions.append(_CATEGORY_ACTIONS[hint["category"]])

    return {
        "category": hint["category"],
        "root_cause": root_cause,
        "what_went_well": "；".join(dict.fromkeys(well)),
        "what_went_wrong": "；".join(dict.fromkeys(wrong)) or "未发现明显的处置问题",
        "action_items": [{"text": text, "done": False} for text in dict.fromkeys(actions)][:5],
        "ai": {"engine": "template", "generated_at": now},
    }


def empty_review() -> Dict[str, Any]:
    return {
        "category": "unknown", "root_cause": "", "what_went_well": "", "what_went_wrong": "",
        "action_items": [], "ai": None,
    }


def normalize_review(patch: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把一次保存请求归一成完整的复盘结论。没传的字段沿用已保存的值。

    非法取值抛 :class:`PostmortemError`（422）；空的改进项直接丢弃，不算错误。
    """
    current = current or {}
    category = _text(patch["category"]) if "category" in patch else _text(current.get("category"))
    category = category or "unknown"
    if category not in POSTMORTEM_CATEGORIES:
        raise PostmortemError("类别只能是：" + " / ".join(POSTMORTEM_CATEGORIES.values()))
    review: Dict[str, Any] = {"category": category}
    for key, label in _FIELD_LABELS.items():
        raw = patch[key] if key in patch else current.get(key)
        text = _text(raw)
        if len(text) > TEXT_MAX:
            raise PostmortemError("{}最多 {} 字".format(label, TEXT_MAX))
        review[key] = text

    raw_items = patch["action_items"] if "action_items" in patch else current.get("action_items")
    if raw_items is None or isinstance(raw_items, (str, dict)):
        raw_items = []
    if not isinstance(raw_items, list):
        raise PostmortemError("action_items 必须是列表")
    items: List[Dict[str, Any]] = []
    for raw in raw_items:
        if isinstance(raw, dict):
            text, done = _text(raw.get("text")), bool(raw.get("done"))
        else:
            text, done = _text(raw), False
        if not text:
            continue
        if len(text) > ITEM_TEXT_MAX:
            raise PostmortemError("单条改进项最多 {} 字".format(ITEM_TEXT_MAX))
        items.append({"text": text, "done": done})
    if len(items) > ITEMS_MAX:
        raise PostmortemError("改进项最多 {} 条".format(ITEMS_MAX))
    review["action_items"] = items

    raw_ai = patch["ai"] if "ai" in patch else current.get("ai")
    engine = _text((raw_ai or {}).get("engine")) if isinstance(raw_ai, dict) else ""
    generated_at = _float((raw_ai or {}).get("generated_at")) if isinstance(raw_ai, dict) else None
    review["ai"] = (
        {"engine": engine, "generated_at": generated_at}
        if engine in AI_ENGINES and engine != "none" else None
    )
    return review


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
class PostmortemService:
    """故障复盘：读取（事实现算）/ 保存判断 / 出草稿（AI 或规则模板）/ 导出 Markdown。"""

    name = "postmortem"

    def __init__(
        self,
        store: Store,
        incidents: IncidentService,
        *,
        summary_client: Any = None,
        clock: Any = time.time,
    ) -> None:
        self.store = store
        self.incidents = incidents
        self.summary_client = summary_client
        self._clock = clock
        self.draft_count = 0
        self.draft_llm_count = 0

    def _load(self, incident_id: int) -> Dict[str, Any]:
        incident = self.incidents.get(incident_id)  # 不存在 → IncidentError(404)
        if incident.get("status") not in REVIEW_STATES:
            raise PostmortemError(
                "故障单 #{} 还没有解决，暂时不能复盘（可以先看时间线）".format(incident_id), status=409,
            )
        return incident

    def _repeat_counts(self, incident: Dict[str, Any], now: float) -> Dict[str, int]:
        """同类故障（同 dedup_key）在各时间窗内建过多少单，不含自己。"""
        key = _text(incident.get("dedup_key"))
        if not key:
            return {window: 0 for window, _, _ in REPEAT_WINDOWS}
        opened = float(incident.get("opened_at") or now)
        counts = {window: 0 for window, _, _ in REPEAT_WINDOWS}
        for row in self.store.load_incidents(status=None, limit=1000):
            if row.get("id") == incident.get("id") or row.get("dedup_key") != key:
                continue
            at = float(row.get("opened_at") or 0)
            for window, _, days in REPEAT_WINDOWS:
                if opened - days * 86400.0 <= at <= opened + days * 86400.0:
                    counts[window] += 1
        return counts

    def document(self, incident_id: int) -> Dict[str, Any]:
        """复盘文档：``incident``（故障单）/ ``facts``（事实，现算）/ ``review``（判断）。"""
        incident = self._load(incident_id)
        now = self._clock()
        opened_at = float(incident.get("opened_at") or now)
        resolved_at = _float(incident.get("resolved_at"))
        end = resolved_at if resolved_at is not None else now
        alerts = self.store.alerts_for_postmortem(
            incident.get("dedup_key"), incident.get("device_id"),
            since=opened_at - 600.0, until=end + 600.0,
        )
        changes = self.store.changes_in_window(opened_at - CHANGE_LOOKBACK_SECONDS, opened_at)
        facts = build_facts(
            incident, alerts["own"], alerts["related"], changes,
            self._repeat_counts(incident, now), now,
        )
        stored = incident.get("postmortem")
        stored = stored if isinstance(stored, dict) else None
        review = normalize_review({}, stored)
        # 谁在什么时候确认的：跟着已保存的结论一起带出去
        review["updated_by"] = (stored or {}).get("updated_by")
        review["updated_at"] = (stored or {}).get("updated_at")
        review["saved"] = stored is not None
        review["category_label"] = POSTMORTEM_CATEGORIES[review["category"]]
        return {
            "incident": incident,
            "facts": facts,
            "review": review,
            "categories": [{"key": key, "label": label} for key, label in POSTMORTEM_CATEGORIES.items()],
        }

    def save(self, incident_id: int, *, patch: Dict[str, Any], operator: str) -> Dict[str, Any]:
        """保存"判断"部分（只传要改的字段也行）；写时间线和审计。"""
        self._load(incident_id)
        current = (self.store.get_incident(incident_id) or {}).get("postmortem")
        review = normalize_review(patch, current if isinstance(current, dict) else None)
        review["updated_by"] = operator
        review["updated_at"] = self._clock()
        self.store.update_incident(incident_id, postmortem=review)
        self.incidents.record_event(
            incident_id, event="postmortem_saved", operator=operator,
            detail="类别：{}；改进项 {} 条".format(
                POSTMORTEM_CATEGORIES[review["category"]], len(review["action_items"]),
            ),
        )
        self.store.add_audit(operator, "incident.postmortem.save", "incident:{}".format(incident_id), {
            "category": review["category"],
            "action_items": len(review["action_items"]),
            "ai_engine": (review.get("ai") or {}).get("engine"),
        })
        return self.document(incident_id)

    async def draft(self, incident_id: int) -> Dict[str, Any]:
        """出一份草稿（不保存）：先有规则模板打底，Agent 的大模型给得出合格结果就覆盖。

        返回 ``{category, root_cause, what_went_well, what_went_wrong, action_items, engine, generated_at}``。
        """
        document = self.document(incident_id)
        now = self._clock()
        review = template_review(document["facts"], now)
        engine = "template"
        if self.summary_client is not None:
            remote = await self.summary_client.fetch("postmortem", compact_facts(document))
            merged = merge_llm_review(review, remote or {})
            if merged is not None:
                review, engine = merged, "llm"
        self.draft_count += 1
        if engine == "llm":
            self.draft_llm_count += 1
        return {
            "category": review["category"], "root_cause": review["root_cause"],
            "what_went_well": review["what_went_well"], "what_went_wrong": review["what_went_wrong"],
            "action_items": review["action_items"],
            "engine": engine, "generated_at": now,
        }

    def markdown(self, incident_id: int) -> str:
        return review_markdown(self.document(incident_id))


def compact_facts(document: Dict[str, Any]) -> Dict[str, Any]:
    """给大模型看的事实摘要：只保留判断需要的字段，每项限长，避免把整份记录塞进提示词。"""
    incident, facts = document.get("incident") or {}, document.get("facts") or {}
    alert = facts.get("alert") or {}
    metrics = facts.get("metrics") or {}
    return {
        "title": _text(incident.get("title")),
        "severity": incident.get("severity"),
        "alert_type": alert.get("alert_type") or incident.get("alert_type"),
        "device_id": incident.get("device_id"),
        "detection": (facts.get("detection") or {}).get("label"),
        "alert_title": _text(alert.get("title")),
        "alert_detail": _text(alert.get("detail"))[:300],
        "clear_reason": _text(alert.get("clear_reason"))[:120],
        "resolution": _text(incident.get("resolution"))[:300],
        "opened_at": _fmt_ts(_float(incident.get("opened_at"))),
        "resolved_at": _fmt_ts(_float(incident.get("resolved_at"))),
        "mtta_minutes": metrics.get("mtta_minutes"),
        "mttr_minutes": metrics.get("mttr_minutes"),
        "sla_minutes": metrics.get("sla_minutes"),
        "sla_breached": bool(metrics.get("sla_breached")),
        "escalation_level": metrics.get("escalation_level"),
        "timeline": [
            "{} {}：{}".format(event["at_iso"], event["label"], event["detail"][:80])
            for event in (facts.get("timeline") or [])[:14]
        ],
        "human_notes": [note[:120] for note in (facts.get("human_notes") or [])[:6]],
        "related_alerts": [item["title"] for item in (facts.get("related_alerts") or [])[:6]],
        "changes_before": [
            "故障前 {} 分钟：{}".format(int(item["minutes_before"] or 0), item["title"])
            for item in (facts.get("changes_before") or [])[:4]
        ],
        "repeats_last_7d": int((facts.get("repeats") or {}).get("last_7d") or 0),
    }


def merge_llm_review(base: Dict[str, Any], remote: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """用大模型的结果覆盖模板草稿。模型给出的每一项都要合格才采用，整体没内容就返回 None。"""
    merged = dict(base)
    used = False
    for key in _FIELD_LABELS:
        text = _text(remote.get(key))
        if text:
            merged[key] = text[:TEXT_MAX]
            used = True
    category = _text(remote.get("category"))
    if category in POSTMORTEM_CATEGORIES:
        merged["category"] = category
        used = True
    raw_items = remote.get("action_items")
    items = []
    if isinstance(raw_items, list):
        for raw in raw_items:
            text = _text(raw.get("text") if isinstance(raw, dict) else raw)
            if text:
                items.append({"text": text[:ITEM_TEXT_MAX], "done": False})
    if items:
        merged["action_items"] = items[:5]
        used = True
    return merged if used else None


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def review_markdown(document: Dict[str, Any]) -> str:
    incident, facts, review = document["incident"], document["facts"], document["review"]
    metrics = facts["metrics"]
    lines: List[str] = []
    lines.append("# 故障复盘 #{}：{}".format(incident.get("id"), _text(incident.get("title"))))
    lines.append("")
    lines.append("- 级别：{}".format({"critical": "严重", "warning": "警告", "info": "提示"}.get(
        incident.get("severity"), incident.get("severity"))))
    lines.append("- 状态：{}".format({"resolved": "已解决", "closed": "已关闭"}.get(
        incident.get("status"), incident.get("status"))))
    if incident.get("device_id"):
        lines.append("- 设备：{}".format(incident.get("device_id")))
    lines.append("- 发现方式：{}".format(facts["detection"]["label"]))
    lines.append("- 建单时间：{}".format(_fmt_ts(_float(incident.get("opened_at")))))
    lines.append("- 解决时间：{}".format(_fmt_ts(_float(incident.get("resolved_at")))))
    lines.append("- 认领：{}".format(
        "未认领" if metrics["mtta_minutes"] is None else "{}，MTTA {}".format(
            incident.get("assignee") or "值班员", metrics["mtta_label"])))
    lines.append("- MTTR：{}".format(metrics["mttr_label"]))
    lines.append("- SLA：{}".format(
        "已违约（{} 分钟）".format(metrics["sla_minutes"]) if metrics["sla_breached"]
        else "{} 分钟内解决".format(metrics["sla_minutes"]) if metrics["mttr_minutes"] is not None
        else "未设置"))
    if metrics["escalation_level"]:
        lines.append("- 升级：第 {} 级（无人认领）".format(metrics["escalation_level"]))
    lines.append("")
    lines.append("## 摘要")
    lines.append("")
    lines.append(facts["summary"])
    lines.append("")
    lines.append("## 时间线")
    lines.append("")
    lines.append("| 时间 | 来源 | 事件 | 说明 | 操作人 |")
    lines.append("|---|---|---|---|---|")
    for event in facts["timeline"]:
        lines.append("| {} | {} | {} | {} | {} |".format(
            event["at_iso"], event["source_label"], event["label"], event["detail"] or "-", event["operator"] or "-",
        ))
    lines.append("")
    lines.append("## 关联情况")
    lines.append("")
    related = facts["related_alerts"]
    lines.append("- 同设备在故障期间的其它告警：{}".format(
        "、".join(item["title"] for item in related) if related else "无"))
    changes = facts["changes_before"]
    lines.append("- 故障发生前 {} 分钟内的变更：{}".format(
        facts["change_lookback_minutes"],
        "、".join("{}（{} 分钟前，{}）".format(
            item["title"], int(item["minutes_before"] or 0), item["operator"] or "-") for item in changes[:5])
        if changes else "无",
    ))
    lines.append("- 同类故障：{}".format(facts["repeats"]["label"]))
    if facts["alert_history"]:
        lines.append("- 该告警近 30 天的其它发生：{}".format("、".join(
            "{} → {}（{}）".format(_fmt_ts(item["first_seen_at"]), _fmt_ts(item["cleared_at"]), item["duration_label"])
            for item in facts["alert_history"][:5])))
    lines.append("")
    lines.append("## 复盘结论{}".format("" if review.get("saved") else "（尚未保存，以下为空）"))
    lines.append("")
    lines.append("- 类别：{}".format(review["category_label"]))
    for key in ("root_cause", "what_went_well", "what_went_wrong"):
        lines.append("- {}：{}".format(_FIELD_LABELS[key], review.get(key) or "（未填写）"))
    lines.append("")
    lines.append("## 改进项")
    lines.append("")
    items = review.get("action_items") or []
    if items:
        lines.extend(
            "- [{}] {}".format("x" if item.get("done") else " ", item["text"]) for item in items
        )
    else:
        lines.append("（暂无）")
    lines.append("")
    ai = review.get("ai") or {}
    engine_label = {"llm": "大模型草稿，已人工确认", "template": "规则模板草稿，已人工确认"}.get(
        ai.get("engine"), "未使用")
    lines.append("---")
    lines.append("> 事实部分（摘要 / 时间线 / 关联情况）由平台数据自动汇总；结论部分由 {} 于 {} 确认；草稿来源：{}。".format(
        review.get("updated_by") or "—", _fmt_ts(review.get("updated_at")), engine_label))
    return "\n".join(lines) + "\n"
