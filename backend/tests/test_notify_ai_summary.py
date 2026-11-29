# -*- coding: utf-8 -*-
"""告警卡片的 AI 根因摘要（NotifyService → Agent POST /api/summarize）。

Webhook 和摘要请求都走注入的 httpx.MockTransport：不触碰本机运行中的服务，
也不会产生真实的大模型调用。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from app.config import Settings
from app.models import Alert
from app.notify import NotifyService
from tests.helpers import run_async

SUMMARY = "最可能是终端到接入交换机的链路故障，先检查 SW-JX-2960 对应端口状态。"


class FakeAgentAndWebhook:
    """同时充当 Agent 的 /api/summarize 和 Webhook 接收器。"""

    def __init__(
        self,
        summary: str = SUMMARY,
        status: int = 200,
        error: Optional[Exception] = None,
    ) -> None:
        self.summary = summary
        self.status = status
        self.error = error
        self.summarize_requests: List[httpx.Request] = []
        self.webhook_payloads: List[Dict[str, Any]] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/summarize":
            self.summarize_requests.append(request)
            if self.error is not None:
                raise self.error
            return httpx.Response(
                self.status,
                json={"summary": self.summary, "engine": "llm", "citations": [], "elapsed_ms": 12.5},
            )
        self.webhook_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={})


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: Dict[str, Any] = dict(
        db_path=str(tmp_path / "ai_summary.db"),
        driver="simulator",
        poll_interval=3600.0,
        simulate_metrics=False,
        log_level="WARNING",
        notify_enabled=True,
        notify_webhook_url="http://127.0.0.1:9999/webhook",
        notify_webhook_type="feishu",
        notify_min_severity="critical",
        notify_dedup_seconds=300.0,
        notify_timeout=2.0,
        notify_retry_delays=(0.01, 0.01),
        notify_on_recovery=True,
        notify_ai_summary=True,
        notify_summary_timeout=2.0,
        agent_base_url="http://127.0.0.1:8100",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def make_alert(severity: str = "critical", dedup_key: str = "host_down:pc-jx1", **overrides: Any) -> Alert:
    data: Dict[str, Any] = dict(
        alert_type="host_down",
        severity=severity,
        title="主机离线：PC-JX1",
        detail="主机 PC-JX1(192.168.20.21) 与网络失联（接入交换机 SW-JX-2960 FastEthernet0/1）",
        dedup_key=dedup_key,
        device_id="PC-JX1",
        observed_at=time.time(),
        state="active",
        status="open",
    )
    data.update(overrides)
    return Alert(**data)


def deliver(tmp_path: Path, fake: FakeAgentAndWebhook, enqueue: Any, **overrides: Any):
    """启动通知服务、投递、等队列发完；返回 (enqueue 的返回值, service)。"""
    service = NotifyService(make_settings(tmp_path, **overrides), transport=fake.transport)

    async def scenario():
        await service.start()
        try:
            result = enqueue(service)
            await asyncio.wait_for(service._queue.join(), timeout=5)
            return result
        finally:
            await service.stop()

    return run_async(scenario()), service


def plain_texts(payload: Dict[str, Any]) -> str:
    """把飞书卡片里所有文本字段拼成一串，便于断言。"""
    texts: List[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            content = node.get("content")
            if isinstance(content, str):
                texts.append(content)
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(payload)
    return "\n".join(texts)


class TestAlertCardGetsAiSummary:
    def test_feishu_card_has_ai_note(self, tmp_path):
        fake = FakeAgentAndWebhook()

        enqueued, service = deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()))

        assert enqueued is True
        assert len(fake.summarize_requests) == 1
        request = fake.summarize_requests[0]
        assert str(request.url) == "http://127.0.0.1:8100/api/summarize"
        body = json.loads(request.content.decode("utf-8"))
        assert body["kind"] == "alert"
        assert body["data"]["title"] == "主机离线：PC-JX1"
        assert body["data"]["alert_type"] == "host_down"
        assert body["data"]["device"] == "PC-JX1"
        assert len(fake.webhook_payloads) == 1
        assert "🤖 AI 分析：" + SUMMARY in plain_texts(fake.webhook_payloads[0])
        assert service.sent_count == 1
        assert service.last_error is None

    def test_generic_payload_carries_ai_summary_field(self, tmp_path):
        fake = FakeAgentAndWebhook()

        deliver(
            tmp_path,
            fake,
            lambda s: s.enqueue(make_alert()),
            notify_webhook_type="generic",
        )

        assert fake.webhook_payloads[0]["ai_summary"] == SUMMARY


class TestScopeOfSummaryCalls:
    def test_warning_alert_is_delivered_without_summary(self, tmp_path):
        fake = FakeAgentAndWebhook()

        deliver(
            tmp_path,
            fake,
            lambda s: s.enqueue(make_alert(severity="warning")),
            notify_min_severity="warning",
        )

        assert fake.summarize_requests == []
        assert "ai_summary" not in fake.webhook_payloads[0]

    def test_recovery_card_does_not_call_summary(self, tmp_path):
        fake = FakeAgentAndWebhook()

        def enqueue(service: NotifyService):
            alert = make_alert()
            return service.enqueue(alert), service.enqueue_recovery(alert.model_dump(mode="json"))

        (first, second), _ = deliver(tmp_path, fake, enqueue)

        assert first is True
        assert second is True
        assert len(fake.webhook_payloads) == 2
        assert len(fake.summarize_requests) == 1, "恢复卡片用不上摘要，不应再调一次"

    def test_report_card_does_not_call_summary(self, tmp_path):
        fake = FakeAgentAndWebhook()
        report = {
            "generated_at": time.time(),
            "trigger": "manual",
            "devices": {"total": 14, "reachable": 14, "unreachable": 0, "links": 18},
            "hosts": {"total": 15, "ok": 15, "failed": 0},
            "alerts": {"active": 0, "cleared": 620, "last24h": 4, "by_type": {}, "top_flaps": []},
            "issues": {"active": 0, "stale_source": 0},
            "collection": {"stale": False, "polls": 900, "collect_errors": 3, "endpoint_errors": {}},
            "summary": ["设备 14 台全部在线", "24 小时告警 4 条，当前活跃 0 条"],
        }

        enqueued, _ = deliver(tmp_path, fake, lambda s: s.enqueue_report(report))

        assert enqueued is True
        assert fake.summarize_requests == []
        assert len(fake.webhook_payloads) == 1

    def test_summary_is_reused_on_redelivery(self, tmp_path):
        fake = FakeAgentAndWebhook()
        service = NotifyService(make_settings(tmp_path), transport=fake.transport)
        item = {"kind": "alert", "data": make_alert().model_dump(mode="json")}

        async def scenario():
            await service.start()
            try:
                # Webhook 失败后 worker 会拿同一个 item 重试：卡片仍带 AI 段，但不重复调大模型
                await service._deliver_with_retries(item)
                await service._deliver_with_retries(item)
            finally:
                await service.stop()

        run_async(scenario())

        assert len(fake.summarize_requests) == 1
        assert len(fake.webhook_payloads) == 2
        assert all(SUMMARY in plain_texts(payload) for payload in fake.webhook_payloads)


class TestDegradesSilently:
    def agent_raises(self, fake: FakeAgentAndWebhook, tmp_path):
        _, service = deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()))

        assert len(fake.webhook_payloads) == 1
        assert "AI 分析" not in plain_texts(fake.webhook_payloads[0])
        assert service.sent_count == 1
        assert service.last_error is None

    def test_agent_unreachable(self, tmp_path):
        self.agent_raises(FakeAgentAndWebhook(error=httpx.ConnectError("Agent 未启动")), tmp_path)

    def test_agent_read_timeout(self, tmp_path):
        # MockTransport 不实现超时，这里让摘要服务直接抛 ReadTimeout，
        # 覆盖与真实超时（NOTIFY_SUMMARY_TIMEOUT）相同的降级分支。
        self.agent_raises(FakeAgentAndWebhook(error=httpx.ReadTimeout("等待摘要超时")), tmp_path)

    def test_agent_returns_error_status(self, tmp_path):
        fake = FakeAgentAndWebhook(status=500)

        deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()))

        assert len(fake.webhook_payloads) == 1
        assert "AI 分析" not in plain_texts(fake.webhook_payloads[0])

    def test_blank_summary_is_ignored(self, tmp_path):
        fake = FakeAgentAndWebhook(summary="   ")

        deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()))

        assert len(fake.webhook_payloads) == 1
        assert "AI 分析" not in plain_texts(fake.webhook_payloads[0])

    def test_disabled_by_setting(self, tmp_path):
        fake = FakeAgentAndWebhook()

        deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()), notify_ai_summary=False)

        assert fake.summarize_requests == []
        assert len(fake.webhook_payloads) == 1
        assert "AI 分析" not in plain_texts(fake.webhook_payloads[0])


class TestApiToken:
    def test_token_is_forwarded_when_configured(self, tmp_path):
        fake = FakeAgentAndWebhook()

        deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()), agent_api_token="s3cret-token")

        assert fake.summarize_requests[0].headers["x-api-token"] == "s3cret-token"

    def test_no_token_header_by_default(self, tmp_path):
        fake = FakeAgentAndWebhook()

        deliver(tmp_path, fake, lambda s: s.enqueue(make_alert()))

        assert "x-api-token" not in fake.summarize_requests[0].headers


class TestSettings:
    def test_agent_token_prefers_dedicated_env(self, monkeypatch):
        monkeypatch.setenv("API_TOKEN", "shared-token")
        monkeypatch.setenv("AGENT_API_TOKEN", "agent-only")

        assert Settings.from_env().agent_api_token == "agent-only"

    def test_agent_token_falls_back_to_shared_api_token(self, monkeypatch):
        monkeypatch.delenv("AGENT_API_TOKEN", raising=False)
        monkeypatch.setenv("API_TOKEN", "shared-token")

        assert Settings.from_env().agent_api_token == "shared-token"

    def test_summary_switch_reads_env(self, monkeypatch):
        monkeypatch.setenv("NOTIFY_AI_SUMMARY", "0")
        assert Settings.from_env().notify_ai_summary is False
        monkeypatch.setenv("NOTIFY_AI_SUMMARY", "1")
        assert Settings.from_env().notify_ai_summary is True
