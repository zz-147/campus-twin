# -*- coding: utf-8 -*-
"""调用 Agent 的 ``POST /api/summarize`` 取 AI 摘要（告警卡片、巡检解读共用）。

摘要是锦上添花：Agent 未启动、超时、返回非 200、返回体不是对象时一律返回
``None``，由调用方决定怎么降级——它绝不能影响告警通知和巡检这两条主链路。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger("campus_twin.ai_summary")

DEFAULT_AGENT_BASE_URL = "http://127.0.0.1:8100"
DEFAULT_TIMEOUT = 8.0


class SummaryClient:
    """Agent 摘要端点的最小客户端。``transport`` 供单测注入 mock。"""

    def __init__(
        self,
        base_url: str = DEFAULT_AGENT_BASE_URL,
        token: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._base_url = str(base_url or DEFAULT_AGENT_BASE_URL).rstrip("/")
        self._headers = {"X-API-Token": token} if token else None
        self._timeout = httpx.Timeout(float(timeout), connect=min(float(timeout), 2.0))
        self._transport = transport

    @classmethod
    def from_settings(
        cls, settings: Any, transport: Optional[httpx.AsyncBaseTransport] = None
    ) -> "SummaryClient":
        """按后端配置构造：Agent 地址 / 令牌 / 超时与告警卡片那一路共用同一组设置。"""
        return cls(
            base_url=str(getattr(settings, "agent_base_url", "") or DEFAULT_AGENT_BASE_URL),
            token=str(getattr(settings, "agent_api_token", "") or "").strip(),
            timeout=float(getattr(settings, "notify_summary_timeout", DEFAULT_TIMEOUT)),
            transport=transport,
        )

    async def fetch(self, kind: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """返回 Agent 的摘要对象；任何失败都返回 ``None``（只记 debug 日志）。"""
        try:
            # 与 Webhook 共用注入的 transport（单测里一并 mock，不会落到真实服务）；
            # Agent 在本机，不能走系统代理
            async with httpx.AsyncClient(
                timeout=self._timeout,
                trust_env=False,
                transport=self._transport,
                headers=self._headers,
            ) as client:
                response = await client.post(
                    "%s/api/summarize" % self._base_url, json={"kind": kind, "data": data}
                )
        except Exception as exc:  # noqa: BLE001 - 摘要失败绝不能影响调用方的主链路
            logger.debug("AI 摘要服务不可达（kind=%s），降级：%s", kind, exc)
            return None
        if response.status_code != 200:
            logger.debug("AI 摘要服务返回 %s（kind=%s），降级", response.status_code, kind)
            return None
        try:
            result = response.json()
        except ValueError:
            logger.debug("AI 摘要服务返回的不是 JSON（kind=%s），降级", kind)
            return None
        if not isinstance(result, dict) or not str(result.get("summary") or "").strip():
            logger.debug("AI 摘要为空（kind=%s），降级", kind)
            return None
        return result
