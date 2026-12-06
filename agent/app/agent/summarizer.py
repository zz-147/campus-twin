# -*- coding: utf-8 -*-
"""AI 摘要服务：把结构化运维事件（告警/巡检）压成一句话根因 + 建议。

三个用途方：告警 Webhook 卡片（AI 分析段）、巡检通知、前端巡检页。
三级降级，保证任何环境都有产出：

1. ``llm``：provider 可用且非 mock → 取 KB top-2 命中作上下文，生成 100 字内
   根因 + 建议（超时/失败自动降级）；
2. ``template``：按告警类型映射的规则模板（离线 mock provider、无 key 环境用）；
3. 异常兜底：返回"未能生成摘要"，绝不抛出——摘要失败不能影响告警通知主链路。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from app.agent.rag.retriever import search as kb_search

#: 告警类型 → 模板（根因方向 + 第一步动作）。与 detection/rules.py 的告警类型对齐。
_ALERT_TEMPLATES: Dict[str, str] = {
    "host_down": "终端主机离线：上一轮采集正常时多为链路/端口问题，先查接入交换机端口状态和线缆；若近期改过配置，检查 access VLAN 与网关连通",
    "device_unreachable": "设备不可达：先 ping 管理地址确认是设备宕机还是管理路径断了；查上联口和路由，NC 凭据错误也会表现为不可达",
    "device_credential": "设备凭据错误：NC 无法登录采集——核对用户名/密码是否被改动（本项目约定 admin/cisco）",
    "link_down": "链路中断：两端端口状态先看一遍，一根线松动或对端设备断电都会触发；若连接光口的先看光模块",
    "health_issue": "NC 报告健康问题：以 NC 原始描述为准，结合该设备近期告警判断是否为新故障还是滞后记录",
    "device_offline": "设备掉线：检查电源和上联链路；若刚重启过属于引导期现象，等 1~2 分钟自动恢复",
}

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _display_device(value: Any) -> str:
    """设备展示名：只保留像主机名或 IP 的值。

    告警里的 ``device_id`` 常常是 NC 的内部 ID（``FTX1524U9UL-uuid``、``auto-0c7fda96``），
    对读者没有意义，真实设备名在告警标题和详情里——这类值不进摘要前缀，也不进提示词。
    """
    text = str(value or "").strip()
    if not text or not _HOSTNAME_RE.match(text):
        return ""
    lowered = text.lower()
    if "uuid" in lowered or lowered.startswith("auto-"):
        return ""
    return text


def summarize_alert(
    alert: Dict[str, Any],
    provider: Optional[Any] = None,
    kb_top_k: int = 2,
) -> Dict[str, Any]:
    """生成告警的 AI 根因摘要。返回 {summary, engine, elapsed_ms, citations}。"""
    started = time.perf_counter()
    detail = str(alert.get("detail") or alert.get("title") or "")
    rule = str(alert.get("alert_type") or alert.get("rule") or "")
    device = _display_device(alert.get("device_name") or alert.get("device_id"))

    citations: List[Dict[str, Any]] = []
    kb_context = ""
    try:
        hits = kb_search("%s %s %s" % (rule, device, detail[:120]), top_k=kb_top_k)
        for hit in hits:
            citations.append({
                "id": str(hit.get("id") or ""),
                "title": str(hit.get("title") or ""),
            })
            kb_context += "\n[%s] %s: %s" % (
                hit.get("title", ""), hit.get("section", ""),
                str(hit.get("text", ""))[:220],
            )
    except Exception:  # noqa: BLE001 - KB 检索失败不影响模板兜底
        kb_context = ""

    engine = "template"
    summary = ""
    if provider is not None:
        try:
            info = provider.info()
            if getattr(info, "provider", "") not in ("", "mock"):
                summary = _llm_summary(provider, alert, kb_context, device)
                if summary:
                    engine = "llm"
        except Exception:  # noqa: BLE001 - LLM 失败降级模板
            summary = ""

    if not summary:
        summary = _template_summary(rule, device, detail)

    return {
        "summary": summary,
        "engine": engine,
        "citations": citations,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
    }


def _llm_summary(provider: Any, alert: Dict[str, Any], kb_context: str, device: str = "") -> str:
    """LLM 生成一句话根因 + 一句建议（100 字内）；失败抛给上层降级。"""
    system = (
        "你是校园网运维助手。根据告警信息和知识库要点，输出一段不超过 100 字的"
        "根因分析与处置建议（两句话以内：第一句最可能的原因，第二句先做什么）。"
        "不要编造知识库里没有的命令或参数，不确定就给排查方向。直接输出正文。"
    )
    user = (
        "告警：类型={alert_type} 设备={device} 标题={title} 详情={detail}\n"
        "知识库要点：{kb}".format(
            alert_type=alert.get("alert_type") or "-",
            device=device or "-",
            title=alert.get("title") or "-",
            detail=str(alert.get("detail") or "-")[:200],
            kb=kb_context or "（无命中）",
        )
    )
    message = provider.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        tools=None,
    )
    text = str(getattr(message, "content", "") or "").strip()
    return text[:200]


def _template_summary(rule: str, device: str, detail: str) -> str:
    hint = _ALERT_TEMPLATES.get(rule)
    if not hint:
        # 按关键词粗分（health_issue 的子类型等）
        lowered = ("%s %s" % (rule, detail)).lower()
        if "cpu" in lowered:
            hint = "设备 CPU 升高：先看进程/广播量，排查环路或路由震荡"
        elif "bandwidth" in lowered or "拥塞" in detail:
            hint = "带宽拥塞：看接口流量趋势，确认是突发业务还是链路降级"
        else:
            hint = "结合该设备近期告警与采集状态判断；可用路径追踪和设备详情进一步定位"
    prefix = "{}：".format(device) if device and device != "-" else ""
    return prefix + hint


# --------------------------------------------------------------------------- #
# 巡检解读
# --------------------------------------------------------------------------- #
def _num(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def summarize_inspection(
    report: Dict[str, Any],
    provider: Optional[Any] = None,
    kb_top_k: int = 2,
) -> Dict[str, Any]:
    """把巡检报告压成一段解读：总体结论 + 风险点 + 建议动作。

    返回 ``{summary, risks, actions, engine, citations, elapsed_ms}``。
    LLM 路径要求模型回 JSON；解析不了、provider 不可用或超时，都用规则模板
    （直接从报告里的数字推结论），保证 mock / 离线环境也有可读的解读。
    """
    started = time.perf_counter()
    report = report if isinstance(report, dict) else {}
    result = _template_inspection(report)

    citations: List[Dict[str, Any]] = []
    kb_context = ""
    try:
        query = "巡检解读 " + " ".join(str(line) for line in (report.get("summary") or []))[:120]
        hits = kb_search(query, top_k=kb_top_k)
        for hit in hits:
            citations.append({
                "id": str(hit.get("id") or ""),
                "title": str(hit.get("title") or ""),
            })
            kb_context += "\n[%s] %s: %s" % (
                hit.get("title", ""), hit.get("section", ""),
                str(hit.get("text", ""))[:220],
            )
    except Exception:  # noqa: BLE001 - KB 检索失败不影响模板兜底
        kb_context = ""

    engine = "template"
    if provider is not None:
        try:
            info = provider.info()
            if getattr(info, "provider", "") not in ("", "mock"):
                parsed = _llm_inspection(provider, report, kb_context)
                if parsed:
                    result, engine = parsed, "llm"
        except Exception:  # noqa: BLE001 - LLM 失败降级模板
            pass

    result.update({
        "engine": engine,
        "citations": citations,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
    })
    return result


def _template_inspection(report: Dict[str, Any]) -> Dict[str, Any]:
    """规则模板：直接从报告里的数字推出结论、风险和建议（不需要大模型）。"""
    devices = report.get("devices") or {}
    hosts = report.get("hosts") or {}
    alerts = report.get("alerts") or {}
    collection = report.get("collection") or {}

    total, reachable = _num(devices.get("total")), _num(devices.get("reachable"))
    unreachable = _num(devices.get("unreachable"))
    hosts_total, hosts_failed = _num(hosts.get("total")), _num(hosts.get("failed"))
    hosts_ok = _num(hosts.get("ok"))
    active, last24h = _num(alerts.get("active")), _num(alerts.get("last24h"))
    # 只有反复出现（≥2 次）的才算抖动；后端 top_flaps 已经过滤，这里再兜一层
    flaps = [
        item
        for item in (alerts.get("top_flaps") or [])
        if isinstance(item, dict) and _num(item.get("count")) >= 2
    ]
    stale = bool(collection.get("stale"))

    risks: List[str] = []
    actions: List[str] = []
    if stale:
        risks.append("采集数据已过期：NC 当前不可达，报告反映的是最后一次成功快照")
        actions.append("先确认 Packet Tracer 与 NC 是否在运行、Real World Access 是否在监听")
    if unreachable:
        risks.append("{} 台设备不可达".format(unreachable))
        actions.append("逐台确认不可达设备：先 ping 管理地址，再查上联端口和路由")
    if hosts_failed:
        risks.append("{} 台主机 ping 不通".format(hosts_failed))
        actions.append("到对应接入交换机核对端口状态、access VLAN 与网关连通")
    if active:
        risks.append("当前有 {} 条活跃告警".format(active))
        actions.append("在告警中心按根因分组处理，避免逐条看单点现象")
    if flaps:
        risks.append(
            "有反复出现的抖动告警："
            + "、".join(
                "{}（{} 次）".format(item.get("title") or item.get("dedup_key"), _num(item.get("count")))
                for item in flaps[:3]
            )
        )
        actions.append("抖动多来自采集侧的瞬时超时：先确认链路与设备负载，再决定是否调整检测阈值")

    if total == 0 and hosts_total == 0:
        summary = "没有采集到设备数据，暂时无法判断网络状态。"
        if not risks:
            risks.append("报告里没有设备和主机数据")
            actions.append("确认数据源在线后重新巡检")
    elif not risks:
        summary = (
            "网络运行平稳：设备 {} 台全部在线，主机 {}/{} 可达，没有活跃告警。".format(
                total, hosts_ok, hosts_total
            )
        )
        actions.append("保持例行巡检；新增设备或变更配置后再手动巡检一次")
    else:
        summary = (
            "设备 {}/{} 在线，主机 {}/{} 可达，活跃告警 {} 条，24 小时新增 {} 条；"
            "有 {} 个需要关注的问题。".format(
                reachable, total, hosts_ok, hosts_total, active, last24h, len(risks)
            )
        )
    return {"summary": summary, "risks": risks, "actions": actions}


_INSPECTION_SYSTEM = (
    "你是校园网运维助手。根据巡检报告和知识库要点，只输出一个 JSON 对象，不要输出其他文字："
    '{"summary": "不超过 80 字的总体结论", "risks": ["需要关注的风险，最多 3 条"], '
    '"actions": ["建议动作，最多 3 条，与风险一一对应"]}。'
    "只依据报告里的数字下结论，不要编造报告里没有的设备、告警或命令。"
)


def _llm_inspection(
    provider: Any, report: Dict[str, Any], kb_context: str
) -> Optional[Dict[str, Any]]:
    """LLM 解读巡检报告（要求回 JSON）；拿不到合法结构时返回 None，交给模板。"""
    compact = json.dumps(report, ensure_ascii=False, default=str)[:1500]
    message = provider.chat(
        [
            {"role": "system", "content": _INSPECTION_SYSTEM},
            {"role": "user", "content": "巡检报告：{}\n知识库要点：{}".format(
                compact, kb_context or "（无命中）"
            )},
        ],
        tools=None,
    )
    return _parse_inspection_json(str(getattr(message, "content", "") or ""))


def _parse_inspection_json(text: str) -> Optional[Dict[str, Any]]:
    """解析模型返回的 JSON（容忍 ``` 围栏和前后多余文字），并裁剪长度。"""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    summary = str(data.get("summary") or "").strip() if isinstance(data, dict) else ""
    if not summary:
        return None

    def lines(key: str) -> List[str]:
        items = data.get(key)
        if isinstance(items, str):
            items = [items]
        if not isinstance(items, list):
            return []
        return [str(item).strip()[:120] for item in items if str(item).strip()][:5]

    return {"summary": summary[:300], "risks": lines("risks"), "actions": lines("actions")}


# --------------------------------------------------------------------------- #
# 故障复盘草稿
# --------------------------------------------------------------------------- #
#: 与后端 app/postmortem.py 的 POSTMORTEM_CATEGORIES 保持一致
_POSTMORTEM_CATEGORIES = ("network", "device", "config", "human", "external", "unknown")
_POSTMORTEM_SYSTEM = (
    "你是校园网运维助手，正在为一张已解决的故障单写复盘草稿。这是无责复盘：只谈过程和改进，不追究个人。"
    "只依据给出的事实：事实不足以确定根因时写明“待确认”并给出下一步排查方向，不要编造没有出现过的设备、"
    "命令或原因。只输出一个 JSON 对象，不要任何其它文字，字段如下："
    "category（network / device / config / human / external / unknown 之一）；"
    "root_cause（不超过 150 字）；"
    "what_went_well（这次处置做得好的地方，不超过 150 字，没有就留空字符串）；"
    "what_went_wrong（可以改进的地方，不超过 150 字，没有就留空字符串）；"
    "action_items（字符串数组，最多 5 条，每条不超过 60 字，要具体可执行）。"
)


def summarize_postmortem(
    data: Dict[str, Any],
    provider: Optional[Any] = None,
    kb_top_k: int = 2,
) -> Dict[str, Any]:
    """已解决故障单的复盘草稿：类别 / 根因 / 做得好的 / 待改进的 / 改进项。

    这里只做大模型这一路。事实由后端从平台数据汇总好传进来，规则模板兜底也在后端
    （它才拿得到全部事实）。provider 不可用、是 mock、或模型输出不合格时返回
    ``engine="none"`` 且各字段为空，后端据此改用自己的规则模板。
    """
    started = time.perf_counter()
    data = data if isinstance(data, dict) else {}
    result: Dict[str, Any] = {
        "summary": "", "root_cause": "", "category": "",
        "what_went_well": "", "what_went_wrong": "", "action_items": [], "engine": "none",
    }
    citations: List[Dict[str, Any]] = []
    kb_context = ""
    try:
        query = "故障复盘 {} {}".format(data.get("alert_type") or "", data.get("alert_title") or "")
        for hit in kb_search(query, top_k=kb_top_k):
            citations.append({
                "id": str(hit.get("id") or ""),
                "title": str(hit.get("title") or ""),
            })
            kb_context += "\n[%s] %s: %s" % (
                hit.get("title", ""), hit.get("section", ""), str(hit.get("text", ""))[:220],
            )
    except Exception:  # noqa: BLE001 - KB 检索失败不影响草稿
        kb_context = ""

    if provider is not None:
        try:
            info = provider.info()
            if getattr(info, "provider", "") not in ("", "mock"):
                parsed = _llm_postmortem(provider, data, kb_context)
                if parsed:
                    result.update(parsed)
                    result["summary"] = "复盘草稿已生成（大模型）"
                    result["engine"] = "llm"
        except Exception:  # noqa: BLE001 - LLM 失败由后端的规则模板兜底
            pass

    result.update({
        "citations": citations,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
    })
    return result


def _llm_postmortem(
    provider: Any, data: Dict[str, Any], kb_context: str
) -> Optional[Dict[str, Any]]:
    """LLM 写复盘草稿（要求回 JSON）；输出不合格时返回 None。"""
    compact = json.dumps(data, ensure_ascii=False, default=str)[:2400]
    message = provider.chat(
        [
            {"role": "system", "content": _POSTMORTEM_SYSTEM},
            {"role": "user", "content": "故障事实：{}\n知识库要点：{}".format(
                compact, kb_context or "（无命中）"
            )},
        ],
        tools=None,
    )
    return _parse_postmortem_json(str(getattr(message, "content", "") or ""))


def _parse_postmortem_json(text: str) -> Optional[Dict[str, Any]]:
    """解析并校验模型返回的复盘 JSON：类别只认约定值，文本裁剪，改进项最多 5 条。"""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    parsed: Dict[str, Any] = {"root_cause": "", "what_went_well": "", "what_went_wrong": "", "action_items": []}
    for key in ("root_cause", "what_went_well", "what_went_wrong"):
        parsed[key] = str(data.get(key) or "").strip()[:600]
    category = str(data.get("category") or "").strip().lower()
    parsed["category"] = category if category in _POSTMORTEM_CATEGORIES else ""
    items = data.get("action_items")
    if isinstance(items, str):
        items = [items]
    if isinstance(items, list):
        parsed["action_items"] = [str(item).strip()[:120] for item in items if str(item).strip()][:5]
    # 一个有效字段都没有就当失败
    if not any(parsed[key] for key in ("root_cause", "what_went_well", "what_went_wrong", "category", "action_items")):
        return None
    return parsed
