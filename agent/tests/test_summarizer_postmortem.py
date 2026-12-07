# -*- coding: utf-8 -*-
"""故障复盘草稿（summarize_postmortem）：只走大模型这一路，输出不合格一律 engine=none；
端点契约（kind=postmortem）。

规则模板兜底在后端（backend/app/postmortem.py），由后端自己的用例覆盖，这里不重复。
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient

from app.agent.summarizer import summarize_postmortem
from app.api import create_app
from app.config import AgentSettings

EMPTY_FIELDS = {"summary": "", "root_cause": "", "category": "", "what_went_well": "", "what_went_wrong": ""}


def _facts(**overrides: Any) -> Dict[str, Any]:
    """后端 compact_facts 会传来的事实摘要（节选）。"""
    data: Dict[str, Any] = {
        "title": "主机离线：PC-JX1",
        "severity": "critical",
        "alert_type": "host_down",
        "device_id": "d1",
        "detection": "监控自动建单",
        "alert_title": "主机离线：PC-JX1",
        "alert_detail": "NC /host pingStatus=FAILURE；主机 PC-JX1(192.168.20.24) 与网络失联",
        "clear_reason": "ping 恢复",
        "resolution": "换了网线",
        "opened_at": "2026-12-06 09:00",
        "resolved_at": "2026-12-06 09:40",
        "mtta_minutes": 5.0,
        "mttr_minutes": 40.0,
        "sla_minutes": 60,
        "sla_breached": False,
        "escalation_level": 0,
        "timeline": [
            "2026-12-06 09:00 自动建单：NC /host pingStatus=FAILURE",
            "2026-12-06 09:05 认领：收到",
        ],
        "human_notes": ["网线被踢松，已重插"],
        "related_alerts": [],
        "changes_before": [],
        "repeats_last_7d": 0,
    }
    data.update(overrides)
    return data


class _MockProvider:
    """mock provider：不应该被调用。"""

    def info(self) -> Any:
        return SimpleNamespace(provider="mock")

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[Any] = None) -> Any:
        raise AssertionError("mock provider 不应该调用 chat")


class _StubLlmProvider:
    """非 mock provider 桩：返回固定文本。"""

    reply = "{}"

    def info(self) -> Any:
        return SimpleNamespace(provider="deepseek")

    def chat(self, messages: List[Dict[str, Any]], tools: Optional[Any] = None) -> Any:
        return SimpleNamespace(content=type(self).reply)


def _provider(reply: str) -> _StubLlmProvider:
    class _Provider(_StubLlmProvider):
        pass

    _Provider.reply = reply
    return _Provider()


VALID_REPLY = json.dumps({
    "category": "network",
    "root_cause": "待确认：终端网线松动导致离线，重插后恢复。",
    "what_went_well": "5 分钟内完成认领，处理过程留有备注。",
    "what_went_wrong": "处理备注只写了一句，缺少定位过程。",
    "action_items": ["整理机柜线缆并固定", "给该端口配置端口安全"],
}, ensure_ascii=False)


class TestDegradation:
    def test_no_provider_means_none(self):
        result = summarize_postmortem(_facts(), provider=None)
        assert result["engine"] == "none"
        assert result["action_items"] == []
        for key, value in EMPTY_FIELDS.items():
            assert result[key] == value

    def test_mock_provider_is_skipped(self):
        result = summarize_postmortem(_facts(), provider=_MockProvider())
        assert result["engine"] == "none"
        assert result["root_cause"] == ""

    def test_garbage_reply_is_none(self):
        result = summarize_postmortem(_facts(), provider=_provider("根因是网线松了……（不是 JSON）"))
        assert result["engine"] == "none"

    def test_raising_provider_is_none(self):
        class _Boom(_StubLlmProvider):
            def chat(self, messages, tools=None):
                raise RuntimeError("LLM 超时")

        result = summarize_postmortem(_facts(), provider=_Boom())
        assert result["engine"] == "none"
        assert result["elapsed_ms"] < 2000

    def test_structurally_empty_json_is_none(self):
        result = summarize_postmortem(_facts(), provider=_provider('{"category": "nope", "action_items": []}'))
        assert result["engine"] == "none"

    def test_empty_data_does_not_crash(self):
        result = summarize_postmortem({}, provider=None)
        assert result["engine"] == "none"
        assert isinstance(result["citations"], list)


class TestLlmPath:
    def test_valid_json_is_parsed(self):
        result = summarize_postmortem(_facts(), provider=_provider(VALID_REPLY))
        assert result["engine"] == "llm"
        assert result["summary"]
        assert result["category"] == "network"
        assert result["root_cause"].startswith("待确认")
        assert result["action_items"] == ["整理机柜线缆并固定", "给该端口配置端口安全"]

    def test_fenced_json_with_trailing_text_is_parsed(self):
        reply = "```json\n{}\n```\n以上是复盘草稿。".format(VALID_REPLY)
        result = summarize_postmortem(_facts(), provider=_provider(reply))
        assert result["engine"] == "llm"
        assert result["category"] == "network"

    def test_invalid_category_is_dropped_and_items_capped(self):
        reply = json.dumps({
            "category": "Weather",
            "root_cause": "  待确认  ",
            "action_items": ["一", "二", "三", "四", "五", "六", ""],
        }, ensure_ascii=False)
        result = summarize_postmortem(_facts(), provider=_provider(reply))
        # 类别不合法不采用，但其它字段有效 → 仍算大模型结果（类别由后端模板值兜底）
        assert result["engine"] == "llm"
        assert result["category"] == ""
        assert result["root_cause"] == "待确认"
        assert result["action_items"] == ["一", "二", "三", "四", "五"]

    def test_long_text_is_truncated(self):
        reply = json.dumps({"root_cause": "长" * 2000}, ensure_ascii=False)
        result = summarize_postmortem(_facts(), provider=_provider(reply))
        assert len(result["root_cause"]) == 600


def _client() -> TestClient:
    settings = AgentSettings.from_env(env={
        "LLM_PROVIDER": "mock",
        "AGENT_DATA_SOURCE": "fixture",
        "BACKEND_BASE_URL": "http://127.0.0.1:1",
    })
    return TestClient(create_app(settings))


class TestEndpoint:
    def test_postmortem_kind_returns_none_fields_in_mock_env(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "postmortem", "data": _facts()})
            assert resp.status_code == 200
            body = resp.json()
            # mock 环境不调大模型：字段为空、engine=none，由后端改用规则模板
            assert body["engine"] == "none"
            assert body["root_cause"] == "" and body["action_items"] == []
            assert "elapsed_ms" in body

    def test_postmortem_kind_without_data_still_returns(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "postmortem"})
            assert resp.status_code == 200
            assert resp.json()["engine"] == "none"

    def test_unknown_kind_is_rejected_with_updated_message(self):
        with _client() as client:
            resp = client.post("/api/summarize", json={"kind": "postmortemx", "data": {}})
            assert resp.status_code == 400
            assert "postmortem" in resp.json()["detail"]
