# -*- coding: utf-8 -*-
"""巡检 AI 解读（summarize_inspection）：规则模板 / LLM 路径 / 端点契约（kind=inspection）。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient

from app.agent.summarizer import summarize_inspection
from app.api import create_app
from app.config import AgentSettings


def _report(**overrides: Any) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "generated_at": 1796000000.0,
        "trigger": "schedule",
        "devices": {"total": 14, "reachable": 14, "unreachable": 0, "links": 18},
        "hosts": {"total": 15, "ok": 15, "failed": 0},
        "alerts": {"active": 0, "cleared": 620, "last24h": 4, "by_type": {}, "top_flaps": []},
        "issues": {"active": 0, "stale_source": 0},
        "collection": {
            "stale": False,
            "polls": 900,
            "collect_errors": 3,
            "driver_reachable": True,
            "endpoint_errors": {},
        },
        "summary": ["设备 14 台全部在线", "主机全部可达（15/15）", "24 小时告警 4 条，当前活跃 0 条"],
    }
    report.update(overrides)
    return report


def _degraded_report() -> Dict[str, Any]:
    return _report(
        devices={"total": 14, "reachable": 12, "unreachable": 2, "links": 18},
        hosts={"total": 15, "ok": 13, "failed": 2},
        alerts={
            "active": 3,
            "cleared": 10,
            "last24h": 9,
            "by_type": {},
            "top_flaps": [{"dedup_key": "device_unreachable:sw-a", "count": 7}],
        },
        collection={
            "stale": True,
            "polls": 900,
            "collect_errors": 40,
            "driver_reachable": False,
            "endpoint_errors": {},
        },
    )


class _StubLlmProvider:
    """非 mock provider 桩：返回固定文本。"""

    reply = "看起来一切正常。"

    def info(self) -> Any:
        class _Info:
            provider = "deepseek"

        return _Info()

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[Any] = None) -> Any:
        return SimpleNamespace(content=type(self).reply)


class TestTemplate:
    def test_healthy_report(self):
        result = summarize_inspection(_report(), provider=None)
        assert result["engine"] == "template"
        assert "平稳" in result["summary"]
        assert result["risks"] == []
        assert result["actions"]
        assert result["elapsed_ms"] < 500

    def test_degraded_report_lists_risks_and_actions(self):
        result = summarize_inspection(_degraded_report(), provider=None)
        assert len(result["risks"]) == 5
        assert any("不可达" in risk for risk in result["risks"])
        assert any("过期" in risk for risk in result["risks"])
        assert any("抖动" in risk for risk in result["risks"])
        assert len(result["actions"]) == 5
        assert "5 个需要关注的问题" in result["summary"]

    def test_empty_report_does_not_crash(self):
        result = summarize_inspection({}, provider=None)
        assert result["summary"]
        assert result["engine"] == "template"

    def test_garbage_numbers_do_not_crash(self):
        result = summarize_inspection(
            {"devices": {"total": "x", "reachable": None}, "alerts": {"top_flaps": "oops"}}, provider=None
        )
        assert result["summary"]
        assert result["risks"] == ["报告里没有设备和主机数据"]


class TestLlmPath:
    def _provider(self, reply: str) -> _StubLlmProvider:
        class _Provider(_StubLlmProvider):
            pass

        _Provider.reply = reply
        return _Provider()

    def test_llm_json_is_used(self):
        reply = '```json\n{"summary": "整体平稳", "risks": [], "actions": ["保持例行巡检"]}\n```'
        result = summarize_inspection(_report(), provider=self._provider(reply))
        assert result["engine"] == "llm"
        assert result["summary"] == "整体平稳"
        assert result["actions"] == ["保持例行巡检"]

    def test_llm_json_with_trailing_text_is_parsed(self):
        reply = '结论如下：{"summary": "两台设备不可达", "risks": ["2 台设备不可达"], "actions": ["查上联"]} 以上。'
        result = summarize_inspection(_degraded_report(), provider=self._provider(reply))
        assert result["engine"] == "llm"
        assert result["summary"] == "两台设备不可达"
        assert result["risks"] == ["2 台设备不可达"]

    def test_llm_garbage_falls_back_to_template(self):
        result = summarize_inspection(_report(), provider=self._provider("看起来一切正常。"))
        assert result["engine"] == "template"
        assert "平稳" in result["summary"]

    def test_llm_json_without_summary_falls_back_to_template(self):
        result = summarize_inspection(_report(), provider=self._provider('{"risks": []}'))
        assert result["engine"] == "template"

    def test_llm_error_falls_back_to_template(self):
        class _Broken(_StubLlmProvider):
            def chat(self, messages, tools=None):
                raise RuntimeError("LLM 超时")

        result = summarize_inspection(_report(), provider=_Broken())
        assert result["engine"] == "template"

    def test_long_llm_output_is_trimmed(self):
        reply = json.dumps({"summary": "长" * 900, "risks": ["风险" * 200] * 9, "actions": []})
        result = summarize_inspection(_report(), provider=self._provider(reply))
        assert result["engine"] == "llm"
        assert len(result["summary"]) == 300
        assert len(result["risks"]) == 5
        assert all(len(item) == 120 for item in result["risks"])


def _client() -> TestClient:
    settings = AgentSettings.from_env(env={
        "LLM_PROVIDER": "mock",
        "AGENT_DATA_SOURCE": "fixture",
        "BACKEND_BASE_URL": "http://127.0.0.1:1",
    })
    return TestClient(create_app(settings))


class TestEndpoint:
    def test_inspection_kind_returns_interpretation(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "inspection", "data": _degraded_report()})
            assert resp.status_code == 200
            body = resp.json()
            assert {"summary", "risks", "actions", "engine"} <= set(body)
            assert body["engine"] == "template", "mock 环境走规则模板（保证离线可用）"
            assert body["risks"]

    def test_inspection_kind_without_data_still_returns(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "inspection"})
            assert resp.status_code == 200
            assert resp.json()["summary"]

    def test_alert_kind_unchanged(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={
                "kind": "alert",
                "data": {"alert_type": "host_down", "title": "主机离线：PC-JX1", "detail": "失联"},
            })
            assert resp.status_code == 200
            assert "risks" not in resp.json()

    def test_unknown_kind_rejected(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "poem"})
            assert resp.status_code == 400
