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
