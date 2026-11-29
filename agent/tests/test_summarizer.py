# -*- coding: utf-8 -*-
"""AI 摘要服务测试：模板兜底 / LLM 路径 / 端点契约（后端通知链路调用方）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient

from app.agent.summarizer import summarize_alert
from app.api import create_app
from app.config import AgentSettings


def _alert(**overrides: Any) -> Dict[str, Any]:
    data = {
        "alert_type": "host_down",
        "title": "主机离线：PC-JX1",
        "detail": "主机 PC-JX1(192.168.20.21) 与网络失联（SW-JX-2960 Fa0/1）",
        "device_id": "PC-JX1",
    }
    data.update(overrides)
    return data


class TestTemplateFallback:
    def test_known_type_uses_template(self):
        result = summarize_alert(_alert(), provider=None)
        assert result["engine"] == "template"
        assert "主机离线" in result["summary"] or "离线" in result["summary"]
        assert "接入交换机" in result["summary"] or "端口" in result["summary"]
        assert result["elapsed_ms"] < 500

    def test_unknown_type_still_returns_summary(self):
        result = summarize_alert(_alert(alert_type="weird_rule"), provider=None)
        assert result["engine"] == "template"
        assert result["summary"]

    def test_device_prefix_when_present(self):
        result = summarize_alert(_alert(), provider=None)
        assert result["summary"].startswith("PC-JX1")

    def test_kb_citations_attached(self):
        result = summarize_alert(_alert(), provider=None)
        assert isinstance(result["citations"], list)


class _StubLlmProvider:
    """非 mock provider 桩：返回固定一句话。"""

    def info(self) -> Any:
        class _Info:
            provider = "deepseek"

        return _Info()

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[Any] = None) -> Any:
        class _Msg:
            content = "最可能是终端到接入交换机的链路故障，先检查 SW-JX-2960 对应端口状态。"

        return _Msg()


class TestLlmPath:
    def test_llm_summary_used_when_provider_available(self):
        result = summarize_alert(_alert(), provider=_StubLlmProvider())
        assert result["engine"] == "llm"
        assert "SW-JX-2960" in result["summary"]

    def test_llm_error_falls_back_to_template(self):
        class _BrokenProvider(_StubLlmProvider):
            def chat(self, messages: List[Dict[str, Any]], tools: Optional[Any] = None) -> Any:
                raise RuntimeError("LLM 超时")

        result = summarize_alert(_alert(), provider=_BrokenProvider())
        assert result["engine"] == "template"
        assert result["summary"]

    def test_mock_provider_uses_template(self):
        from app.agent.providers.mock import MockProvider

        result = summarize_alert(_alert(), provider=MockProvider())
        assert result["engine"] == "template", "mock 环境走模板（保证离线可用）"


class TestEndpoint:
    def test_summarize_endpoint(self):
        settings = AgentSettings.from_env(env={
            "LLM_PROVIDER": "mock",
            "AGENT_DATA_SOURCE": "fixture",
            "BACKEND_BASE_URL": "http://127.0.0.1:1",
        })
        with TestClient(create_app(settings)) as client:
            resp = client.post("/api/summarize", json={"kind": "alert", "data": _alert()})
            assert resp.status_code == 200
            body = resp.json()
            assert body["summary"]
            assert body["engine"] in ("template", "llm")

    def test_summarize_requires_data_object(self):
        settings = AgentSettings.from_env(env={
            "LLM_PROVIDER": "mock",
            "AGENT_DATA_SOURCE": "fixture",
            "BACKEND_BASE_URL": "http://127.0.0.1:1",
        })
        with TestClient(create_app(settings)) as client:
            resp = client.post("/api/summarize", json={"kind": "alert"})
            assert resp.status_code == 200, "缺 data 也应兜底返回模板摘要"
            assert resp.json()["summary"]

    def test_summarize_rejects_unknown_kind(self):
        settings = AgentSettings.from_env(env={
            "LLM_PROVIDER": "mock",
            "AGENT_DATA_SOURCE": "fixture",
            "BACKEND_BASE_URL": "http://127.0.0.1:1",
        })
        with TestClient(create_app(settings)) as client:
            resp = client.post("/api/summarize", json={"kind": "poem"})
            assert resp.status_code == 400


class TestDeviceDisplayName:
    """NC 内部 ID 不能当成设备名出现在摘要里。"""

    def test_internal_nc_id_is_not_used_as_device(self):
        result = summarize_alert(_alert(device_id="FTX1524U9UL-uuid"), provider=None)
        assert result["engine"] == "template"
        assert not result["summary"].startswith("FTX1524U9UL-uuid")
        assert "主机离线" in result["summary"]

    def test_auto_fallback_id_is_dropped(self):
        result = summarize_alert(_alert(device_id="auto-0c7fda96cbf0"), provider=None)
        assert "auto-" not in result["summary"]

    def test_llm_prompt_uses_clean_device_name(self):
        seen = {}

        class _Recorder(_StubLlmProvider):
            def chat(self, messages, tools=None):
                seen["user"] = messages[-1]["content"]
                return super().chat(messages, tools)

        summarize_alert(_alert(device_id="CAT10109K2T-uuid"), provider=_Recorder())
        assert "CAT10109K2T-uuid" not in seen["user"]
        assert "设备=- " in seen["user"]

    def test_endpoint_drops_internal_id(self):
        settings = AgentSettings.from_env(env={
            "LLM_PROVIDER": "mock",
            "AGENT_DATA_SOURCE": "fixture",
            "BACKEND_BASE_URL": "http://127.0.0.1:1",
        })
        with TestClient(create_app(settings)) as client:
            resp = client.post("/api/summarize", json={
                "kind": "alert",
                "data": dict(_alert(), device="CAT10109K2T-uuid"),
            })
            assert resp.status_code == 200
            assert not resp.json()["summary"].startswith("CAT10109K2T-uuid")
