# -*- coding: utf-8 -*-
"""巡检报告的 AI 解读（InspectionService → Agent POST /api/summarize kind=inspection）。

Agent 请求走注入的 httpx.MockTransport：不触碰本机运行中的服务，也不产生真实的大模型调用。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai_summary import SummaryClient
from app.config import Settings
from app.inspection import InspectionService
from app.main import create_app
from app.notify import NotifyService
from app.store import Store
from tests.helpers import run_async
from tests.test_inspection import NotifyRecorder, StubPipeline

AI_RESULT: Dict[str, Any] = {
    "summary": "整体平稳，设备与主机全部在线。",
    "risks": [],
    "actions": ["保持例行巡检"],
    "engine": "llm",
    "citations": [],
    "elapsed_ms": 18.0,
}


class FakeAgent:
    """Agent /api/summarize 的替身。"""

    def __init__(
        self,
        result: Optional[Dict[str, Any]] = AI_RESULT,
        status: int = 200,
        raw: Optional[str] = None,
        error: Optional[Exception] = None,
    ) -> None:
        self.result = result
        self.status = status
        self.raw = raw
        self.error = error
        self.requests: List[httpx.Request] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.raw is not None:
            return httpx.Response(self.status, text=self.raw)
        return httpx.Response(self.status, json=self.result)

    def bodies(self) -> List[Dict[str, Any]]:
        return [json.loads(request.content.decode("utf-8")) for request in self.requests]


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: Dict[str, Any] = dict(
        db_path=str(tmp_path / "campus.db"),
        driver="simulator",
        poll_interval=3600.0,
        simulate_metrics=False,
        log_level="WARNING",
        nc_timeout=0.5,
        inspection_interval_seconds=0,  # 关定时：只测手动 run_once
        inspection_ai_summary=True,
        notify_summary_timeout=2.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def make_service(
    tmp_path: Path,
    fake: Optional[FakeAgent] = None,
    notify: Any = None,
    **overrides: Any,
) -> InspectionService:
    settings = make_settings(tmp_path, **overrides)
    store = Store(settings.db_path)
    store.init_db()
    client = (
        SummaryClient(
            base_url=settings.agent_base_url,
            timeout=settings.notify_summary_timeout,
            transport=fake.transport,
        )
        if fake is not None
        else None
    )
    return InspectionService(store, settings, notify, StubPipeline(), summary_client=client)


def run(service: InspectionService, trigger: str = "manual") -> Dict[str, Any]:
    return run_async(service.run_once(trigger=trigger))


class TestSummaryClient:
    def test_returns_payload_and_sends_kind(self):
        fake = FakeAgent()
        client = SummaryClient(base_url="http://127.0.0.1:8100/", transport=fake.transport)

        result = run_async(client.fetch("inspection", {"devices": {"total": 1}}))

        assert result == AI_RESULT
        assert str(fake.requests[0].url) == "http://127.0.0.1:8100/api/summarize"
        assert fake.bodies()[0] == {"kind": "inspection", "data": {"devices": {"total": 1}}}

    @pytest.mark.parametrize(
        "fake",
        [
            FakeAgent(error=httpx.ConnectError("Agent 未启动")),
            FakeAgent(status=500),
            FakeAgent(raw="not json"),
            FakeAgent(result={"summary": "   "}),
            FakeAgent(result=["not", "an", "object"]),
        ],
    )
    def test_failures_degrade_to_none(self, fake: FakeAgent):
        client = SummaryClient(transport=fake.transport)

        assert run_async(client.fetch("inspection", {})) is None

    def test_forwards_token_and_uses_settings(self):
        fake = FakeAgent()
        settings = make_settings(Path("."), agent_api_token="s3cret")
        client = SummaryClient.from_settings(settings, transport=fake.transport)

        run_async(client.fetch("inspection", {}))

        assert fake.requests[0].headers["x-api-token"] == "s3cret"


class TestInspectionAiSummary:
    def test_report_gets_ai_summary_and_is_persisted(self, tmp_path):
        fake = FakeAgent()
        recorder = NotifyRecorder()
        service = make_service(tmp_path, fake, recorder)

        report = run(service)

        ai = report["ai_summary"]
        assert ai["summary"] == "整体平稳，设备与主机全部在线。"
        assert ai["actions"] == ["保持例行巡检"]
        assert ai["engine"] == "llm"
        assert ai["generated_at"] <= time.time()
        body = fake.bodies()[0]
        assert body["kind"] == "inspection"
        assert body["data"]["devices"]["total"] == 1
        assert "ai_summary" not in body["data"], "发给 Agent 的是原始报告，不带解读自身"
        # 随报告落盘；推给通知队列的也是带解读的同一份
        persisted = json.loads((tmp_path / "inspection_latest.json").read_text(encoding="utf-8"))
        assert persisted["ai_summary"]["engine"] == "llm"
        assert recorder.reports[0]["ai_summary"] == ai
        assert service.last_error is None

    def test_agent_down_leaves_report_intact(self, tmp_path):
        fake = FakeAgent(error=httpx.ConnectError("Agent 未启动"))
        recorder = NotifyRecorder()
        service = make_service(tmp_path, fake, recorder)

        report = run(service)

        assert "ai_summary" not in report
        assert len(recorder.reports) == 1
        assert service.last_error is None

    def test_disabled_by_setting_skips_agent(self, tmp_path):
        fake = FakeAgent()
        service = make_service(tmp_path, fake, inspection_ai_summary=False)

        report = run(service)

        assert fake.requests == []
        assert "ai_summary" not in report

    def test_no_client_means_no_network_call(self, tmp_path):
        # 不传摘要客户端（单测、离线脚本的默认情况）：开关默认开着也不会去调 Agent
        report = run(make_service(tmp_path))

        assert "ai_summary" not in report

    def test_long_fields_are_trimmed(self, tmp_path):
        fake = FakeAgent(result={
            "summary": "长" * 900,
            "risks": ["风险" * 200] * 9,
            "actions": "只有一条字符串也算一条建议",
            "engine": "llm",
        })

        ai = run(make_service(tmp_path, fake))["ai_summary"]

        assert len(ai["summary"]) == 300
        assert len(ai["risks"]) == 5
        assert all(len(item) == 120 for item in ai["risks"])
        assert ai["actions"] == ["只有一条字符串也算一条建议"]

    def test_restart_restores_report_with_ai_summary(self, tmp_path):
        report = run(make_service(tmp_path, FakeAgent()))

        restored = make_service(tmp_path)
        restored._load_latest()

        assert restored.latest["ai_summary"] == report["ai_summary"]

    def test_app_wires_summary_client(self, tmp_path):
        # 启动入口负责装配：开关默认开着时巡检服务一定拿得到客户端（这里不触发巡检，不联网）
        app = create_app(make_settings(tmp_path))
        with TestClient(app):
            assert app.state.inspection.ai_summary_enabled is True
            assert isinstance(app.state.inspection._summary_client, SummaryClient)


def sample_report(with_ai: bool = True) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "generated_at": time.time(),
        "trigger": "schedule",
        "devices": {"total": 14, "reachable": 12, "unreachable": 2, "links": 18},
        "hosts": {"total": 15, "ok": 13, "failed": 2},
        "alerts": {"active": 3, "cleared": 620, "last24h": 9, "by_type": {}, "top_flaps": []},
        "issues": {"active": 0, "stale_source": 0},
        "collection": {"stale": False, "polls": 900, "collect_errors": 3, "endpoint_errors": {}},
        "summary": ["设备 12/14 台在线，2 台不可达"],
    }
    if with_ai:
        report["ai_summary"] = {
            "summary": "两台接入交换机不可达，先确认上联。",
            "risks": ["2 台设备不可达", "2 台主机 ping 不通"],
            "actions": ["逐台确认不可达设备：先 ping 管理地址"],
            "engine": "llm",
            "generated_at": time.time(),
        }
    return report


def make_notify_service(tmp_path: Path, webhook_type: str) -> NotifyService:
    settings = make_settings(
        tmp_path,
        notify_enabled=True,
        notify_webhook_url="http://127.0.0.1:9999/webhook",
        notify_webhook_type=webhook_type,
        notify_ai_summary=False,
    )
    return NotifyService(
        settings, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    )


class TestReportCard:
    def test_feishu_card_renders_ai_section(self, tmp_path):
        service = make_notify_service(tmp_path, "feishu")

        text = str(service._payload_for_report(sample_report())["card"])

        assert "AI 解读" in text
        assert "两台接入交换机不可达" in text
        assert "风险" in text and "2 台设备不可达" in text
        assert "建议" in text and "逐台确认不可达设备" in text

    def test_feishu_card_without_ai_summary_is_unchanged(self, tmp_path):
        service = make_notify_service(tmp_path, "feishu")
        card = service._payload_for_report(sample_report(with_ai=False))["card"]

        assert "AI 解读" not in str(card)
        assert len([element for element in card["elements"] if element["tag"] == "hr"]) == 1

    @pytest.mark.parametrize("webhook_type", ["dingtalk", "wecom"])
    def test_markdown_channels_append_ai_section(self, tmp_path, webhook_type):
        service = make_notify_service(tmp_path, webhook_type)

        payload = service._payload_for_report(sample_report())
        # 钉钉用 text 字段，企业微信用 content 字段
        markdown_text = payload["markdown"].get("text") or payload["markdown"]["content"]

        assert "AI 解读" in markdown_text
        assert "逐台确认不可达设备" in markdown_text

    def test_generic_payload_carries_ai_summary(self, tmp_path):
        service = make_notify_service(tmp_path, "generic")

        assert service._payload_for_report(sample_report())["ai_summary"]["engine"] == "llm"
        assert service._payload_for_report(sample_report(with_ai=False))["ai_summary"] is None


class TestSettings:
    def test_env_switch(self, monkeypatch):
        monkeypatch.setenv("INSPECTION_AI_SUMMARY", "0")
        assert Settings.from_env().inspection_ai_summary is False
        monkeypatch.setenv("INSPECTION_AI_SUMMARY", "1")
        assert Settings.from_env().inspection_ai_summary is True
