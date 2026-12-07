# -*- coding: utf-8 -*-
"""真实运维 · 故障复盘：事实由平台数据自动汇总，"判断"部分人工保存或先出 AI / 规则模板草稿。

纯函数部分（事实汇总 / 模板 / 校验 / 合并大模型结果 / 导出）直接调用；接口流程走 TestClient。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Alert
from app.postmortem import (
    POSTMORTEM_CATEGORIES,
    PostmortemError,
    _ALERT_HINTS,
    _CATEGORY_ACTIONS,
    build_facts,
    merge_llm_review,
    normalize_review,
    review_markdown,
    template_review,
)

T0 = 1793340000.0  # 告警首次出现
MINUTE = 60.0


def _incident(**overrides: Any) -> Dict[str, Any]:
    incident: Dict[str, Any] = {
        "id": 1, "title": "主机离线：PC-JX1", "severity": "critical", "status": "resolved",
        "dedup_key": "host_down:h1", "device_id": "d1", "alert_type": "host_down",
        "opened_at": T0 + 10 * MINUTE, "clock_at": T0 + 10 * MINUTE,
        "acknowledged_at": T0 + 20 * MINUTE, "resolved_at": T0 + 30 * MINUTE,
        "assignee": "zsj", "sla_minutes": 60, "escalation_level": 0, "escalated_at": None,
        "sla_breached_at": None, "clock_paused_minutes": 0.0,
        "timeline": [
            {"at": T0 + 10 * MINUTE, "event": "opened", "operator": "system", "detail": "ping FAILURE"},
            {"at": T0 + 20 * MINUTE, "event": "acknowledged", "operator": "zsj", "detail": "收到"},
            {"at": T0 + 25 * MINUTE, "event": "note", "operator": "zsj", "detail": "网线松了，已重插"},
            {"at": T0 + 30 * MINUTE, "event": "auto_resolved", "operator": "system", "detail": "关联告警恢复"},
        ],
    }
    incident.update(overrides)
    return incident


def _own_alerts() -> list:
    return [
        {  # 20 天前的一次发生（历史）
            "id": 3, "title": "主机离线：PC-JX1", "detail": "ping FAILURE", "alert_type": "host_down",
            "severity": "critical", "observed_at": T0 - 20 * 86400, "created_at": T0 - 20 * 86400,
            "resolved_at": T0 - 20 * 86400 + 900, "clear_reason": "ping 恢复", "state": "cleared",
        },
        {  # 本次
            "id": 9, "title": "主机离线：PC-JX1", "detail": "NC /host pingStatus=FAILURE", "alert_type": "host_down",
            "severity": "critical", "observed_at": T0, "created_at": T0,
            "resolved_at": T0 + 30 * MINUTE, "clear_reason": "ping 恢复", "state": "cleared",
        },
    ]


def _facts(**overrides: Any) -> Dict[str, Any]:
    return build_facts(
        _incident(**overrides), _own_alerts(),
        related_alerts=[{
            "title": "链路中断：SW-JX → PC-JX1", "alert_type": "link_down", "severity": "warning",
            "observed_at": T0 + 30, "created_at": T0 + 30, "resolved_at": None, "state": "cleared",
        }],
        changes=[{
            "id": 5, "kind": "network_settings", "title": "下发 NTP 203.0.113.123", "status": "verified",
            "operator": "zsj", "created_at": T0 + 5 * MINUTE,
        }],
        repeat_counts={"last_7d": 1, "last_30d": 2},
        now=T0 + 60 * MINUTE,
    )


# --------------------------------------------------------------------------- #
# 类别一致性：草稿能给出的类别，保存必须收得下
# --------------------------------------------------------------------------- #
class TestCategoryConsistency:
    def test_every_alert_hint_category_is_saveable(self):
        """草稿按告警类型给类别；任何一个类别保存时被 422 拒绝，
        就意味着这类故障的 AI 草稿永远存不下去（安全类告警曾踩过这个坑）。"""
        for alert_type, hint in _ALERT_HINTS.items():
            category = hint["category"]
            assert category in POSTMORTEM_CATEGORIES, (
                "{} 的草稿类别 {!r} 不在 POSTMORTEM_CATEGORIES 里，保存会被 422 拒绝".format(
                    alert_type, category,
                )
            )
            # 保存路径真的收得下（normalize_review 是保存的校验入口）
            assert normalize_review({"category": category})["category"] == category

    def test_every_category_action_has_a_matching_category(self):
        for category in _CATEGORY_ACTIONS:
            assert category in POSTMORTEM_CATEGORIES

    def test_security_category_is_offered_to_the_ui(self):
        """安全类告警（IP 冲突 / ARP 欺骗 / 非法接入等）要有可选的中文类别。"""
        assert POSTMORTEM_CATEGORIES["security"] == "安全事件"


# --------------------------------------------------------------------------- #
# 事实：全部来自记录，时间线按时间排好
# --------------------------------------------------------------------------- #
class TestBuildFacts:
    def test_timeline_merges_alert_change_and_incident_events(self):
        facts = _facts()
        assert [event["label"] for event in facts["timeline"]] == [
            "告警首次出现", "变更：下发 NTP 203.0.113.123", "自动建单", "认领", "备注",
            "告警恢复", "关联告警恢复，自动置为已解决",  # 同一时刻：告警事件排在故障单事件前
        ]
        assert {event["source"] for event in facts["timeline"]} == {"alert", "change", "incident"}
        assert all(event["at_iso"] for event in facts["timeline"])

    def test_metrics_detection_and_related_records(self):
        facts = _facts()
        metrics = facts["metrics"]
        assert metrics["mtta_minutes"] == 10.0 and metrics["mttr_minutes"] == 20.0
        assert metrics["sla_breached"] is False and metrics["sla_minutes"] == 60
        assert facts["detection"] == {"mode": "auto", "label": "监控自动建单"}
        assert facts["alert_type"] == "host_down"
        assert facts["alert"]["id"] == 9  # 本次对应的是建单时正活跃的那次发生
        assert [item["duration_label"] for item in facts["alert_history"]] == ["15 分钟"]
        assert facts["related_alerts"][0]["title"].startswith("链路中断")
        assert facts["changes_before"][0]["minutes_before"] == 5.0
        assert facts["repeats"] == {"last_7d": 1, "last_30d": 2, "label": "近 7 天 1 次、近 30 天 2 次"}
        assert facts["human_notes"] == ["网线松了，已重插"]

    def test_summary_sentence(self):
        summary = _facts()["summary"]
        assert "监控自动建单" in summary
        assert "20 分钟" in summary  # MTTR
        assert "10 分钟后由 zsj 认领" in summary
        assert "在 SLA（60 分钟）内解决" in summary
        manual = _facts(dedup_key=None, acknowledged_at=None, assignee=None,
                        sla_breached_at=T0 + 70 * MINUTE, escalation_level=2)["summary"]
        assert "人工建单" in manual and "尚未认领" in manual and "超过 SLA" in manual and "第 2 级" in manual

    def test_manual_incident_without_alert_still_works(self):
        facts = build_facts(
            _incident(dedup_key=None, alert_type="manual", status="closed"), [], [], [],
            {"last_7d": 0, "last_30d": 0}, T0 + 60 * MINUTE,
        )
        assert facts["alert"] is None and facts["alert_history"] == []
        assert facts["detection"]["mode"] == "manual"
        assert facts["alert_type"] == "manual"
        assert facts["timeline"][0]["label"] == "自动建单"  # 时间线里保留故障单自己的事件


# --------------------------------------------------------------------------- #
# 规则模板：只写事实撑得住的结论
# --------------------------------------------------------------------------- #
class TestTemplateReview:
    def test_clean_auto_incident(self):
        review = template_review(_facts(), now=T0 + 3600)
        assert review["category"] == "network"  # host_down → 链路 / 网络
        assert review["root_cause"].startswith("待确认。排查方向：")
        assert "先查接入交换机端口状态" in review["root_cause"]
        # 故障前 5 分钟有变更 → 提示先核对是否与变更有关
        assert "故障前 5 分钟内执行过变更" in review["root_cause"]
        assert "故障由监控自动发现并建单" in review["what_went_well"]
        assert "在 SLA（60 分钟）内解决" in review["what_went_well"]
        # 有伴生告警 + 近 7 天重复 + 变更 → 都进"待改进"
        assert "同一设备在故障期间还有 1 条其它告警" in review["what_went_wrong"]
        assert "近 7 天同类故障出现 1 次" in review["what_went_wrong"]
        assert "同类故障短期重复出现，安排一次根因排查" in [item["text"] for item in review["action_items"]]
        assert review["ai"]["engine"] == "template"
        assert len(review["action_items"]) <= 5

    def test_escalated_breached_manual_incident(self):
        escalated = T0 + 10 * MINUTE + 30 * MINUTE
        facts = build_facts(
            _incident(
                dedup_key=None, acknowledged_at=None, assignee=None, alert_type="manual",
                sla_breached_at=T0 + 70 * MINUTE, escalation_level=2,
                resolved_at=T0 + 130 * MINUTE,
                timeline=[
                    {"at": T0 + 10 * MINUTE, "event": "manual_open", "operator": "zsj", "detail": "电话报障"},
                    {"at": escalated, "event": "escalated", "operator": "system", "detail": "已 30 分钟无人认领（第 1 级）"},
                    {"at": escalated + 30 * MINUTE, "event": "escalated", "operator": "system", "detail": "已 60 分钟无人认领（第 2 级）"},
                ],
            ),
            [], [], [], {"last_7d": 0, "last_30d": 0}, T0 + 200 * MINUTE,
        )
        assert facts["metrics"]["first_escalation_minutes"] == 30.0
        review = template_review(facts, now=T0 + 200 * MINUTE)
        assert review["category"] == "unknown"
        wrong = review["what_went_wrong"]
        assert "建单后 30 分钟无人认领，升级到第 2 级" in wrong
        assert "超过 SLA（60 分钟）才解决" in wrong
        assert "故障不是监控发现的，依赖人工报障" in wrong
        assert "处理过程没有留备注" in wrong
        texts = [item["text"] for item in review["action_items"]]
        assert "明确这类告警的认领责任人，避免再次升级" in texts
        assert "评估能否为这类故障补一条检测规则，让监控先发现" in texts


# --------------------------------------------------------------------------- #
# 校验 / 合并
# --------------------------------------------------------------------------- #
class TestNormalizeAndMerge:
    def test_partial_patch_merges_with_current(self):
        current = normalize_review({
            "category": "device", "root_cause": "电源松动",
            "action_items": [{"text": "更换电源线", "done": True}],
        })
        merged = normalize_review({"what_went_wrong": "  没有备用电源 "}, current)
        assert merged["category"] == "device"
        assert merged["root_cause"] == "电源松动"
        assert merged["what_went_wrong"] == "没有备用电源"
        assert merged["action_items"] == [{"text": "更换电源线", "done": True}]

    def test_blank_items_are_dropped_and_defaults_apply(self):
        review = normalize_review({"action_items": [{"text": "  ", "done": True}, "有效的一条", ""]})
        assert review["action_items"] == [{"text": "有效的一条", "done": False}]
        assert review["category"] == "unknown"
        assert review["ai"] is None

    @pytest.mark.parametrize("patch, message", [
        ({"category": "bug"}, "类别只能是"),
        ({"root_cause": "长" * 2001}, "根因最多 2000 字"),
        ({"action_items": [{"text": "长" * 201}]}, "单条改进项最多 200 字"),
        ({"action_items": ["条目"] * 21}, "改进项最多 20 条"),
        ({"action_items": 42}, "action_items 必须是列表"),
    ])
    def test_invalid_input_is_rejected(self, patch, message):
        with pytest.raises(PostmortemError) as excinfo:
            normalize_review(patch)
        assert message in excinfo.value.message
        assert excinfo.value.status == 422

    def test_ai_source_is_recorded_only_for_known_engines(self):
        assert normalize_review({"ai": {"engine": "llm", "generated_at": 1.5}})["ai"] == {
            "engine": "llm", "generated_at": 1.5,
        }
        assert normalize_review({"ai": {"engine": "none"}})["ai"] is None
        assert normalize_review({})["ai"] is None

    def test_merge_takes_only_valid_remote_fields(self):
        base = template_review(_facts(), now=0)
        merged = merge_llm_review(base, {
            "category": "weather", "root_cause": "网线松动", "what_went_well": "  ",
            "action_items": [{"text": "固定线缆"}, "补备注", "", {"text": "   "}],
        })
        assert merged["category"] == base["category"]  # 非法类别不覆盖
        assert merged["root_cause"] == "网线松动"
        assert merged["what_went_well"] == base["what_went_well"]  # 空串不覆盖
        assert merged["action_items"] == [{"text": "固定线缆", "done": False}, {"text": "补备注", "done": False}]
        assert merge_llm_review(base, {}) is None
        assert merge_llm_review(base, {"category": "human"})["category"] == "human"


# --------------------------------------------------------------------------- #
# 接口流程
# --------------------------------------------------------------------------- #
def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "postmortem.db"), driver="simulator", poll_interval=3600.0,
        log_level="WARNING", nc_timeout=0.5, inspection_ai_summary=False,
        simulate_metrics=False,
    )


class StubSummaryClient:
    """替代 Agent 摘要服务：``result`` 为 None 表示 Agent 不可达。"""

    def __init__(self, result: Optional[Dict[str, Any]]) -> None:
        self.result = result
        self.calls: list = []

    async def fetch(self, kind: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        self.calls.append((kind, data))
        return self.result


def _add_alert(store, key: str, *, severity: str = "critical", device_id: str = "d1") -> None:
    alert_type, _, target = key.partition(":")
    store.save_alert_events([Alert(
        alert_type=alert_type, severity=severity, title="{}：{}".format(alert_type, target),
        dedup_key=key, device_id=device_id, observed_at=time.time(), status="open",
    )])


def _resolved_incident(app, key: str = "host_down:h1") -> int:
    """走一遍：告警 → 自动建单 → 认领 → 备注 → 解决。"""
    store, incidents = app.state.store, app.state.incidents
    _add_alert(store, key)
    incidents.reconcile(store.load_active_alerts())
    incident_id = incidents.list()[0]["id"]
    incidents.acknowledge(incident_id, operator="zsj", note="收到")
    incidents.add_note(incident_id, operator="zsj", note="网线松了，已重插")
    incidents.resolve(incident_id, operator="zsj", note="重插后恢复")
    return incident_id


def test_postmortem_api_flow(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        store = app.state.store
        service = app.state.postmortem
        service.summary_client = None  # 默认不连 Agent；下面按需注入桩

        # 还没解决的单不能复盘
        _add_alert(store, "host_down:open-one", device_id="d9")
        app.state.incidents.reconcile(store.load_active_alerts())
        open_id = app.state.incidents.list()[0]["id"]
        resp = client.get("/api/incidents/{}/postmortem".format(open_id))
        assert resp.status_code == 409
        assert "还没有解决" in resp.json()["detail"]

        incident_id = _resolved_incident(app)
        _add_alert(store, "link_down:sw-jx", severity="warning")  # 同设备的伴生告警
        change_id = store.create_change({
            "operator": "zsj", "source": "web-ui", "kind": "network_settings",
            "title": "下发 NTP 203.0.113.123", "status": "verified", "payload": {},
            "result": {"verified": True},
        })
        # 把这条变更的时间拨到建单前约 12 分钟（create_change 记的是当前时间）
        conn = sqlite3.connect(store.db_path)
        conn.execute("UPDATE change_records SET created_at=? WHERE id=?", (time.time() - 700, change_id))
        conn.commit()
        conn.close()

        # 读文档：事实齐全，判断为空（尚未保存）
        resp = client.get("/api/incidents/{}/postmortem".format(incident_id))
        assert resp.status_code == 200
        doc = resp.json()
        assert doc["facts"]["detection"]["mode"] == "auto"
        assert "备注" in [event["label"] for event in doc["facts"]["timeline"]]
        assert doc["facts"]["related_alerts"][0]["alert_type"] == "link_down"
        assert 9 < doc["facts"]["changes_before"][0]["minutes_before"] < 12
        assert doc["review"]["saved"] is False and doc["review"]["category"] == "unknown"
        assert [item["key"] for item in doc["categories"]] == list(POSTMORTEM_CATEGORIES)

        # 草稿：Agent 不可达 → 规则模板，且不会保存
        resp = client.post("/api/incidents/{}/postmortem/draft".format(incident_id), headers={"X-Operator": "zsj"})
        assert resp.status_code == 200
        assert resp.json()["engine"] == "template"
        assert resp.json()["root_cause"].startswith("待确认")
        assert client.get("/api/incidents/{}/postmortem".format(incident_id)).json()["review"]["saved"] is False

        # 草稿：大模型给得出合格结果 → 采用
        stub = StubSummaryClient({
            "summary": "ok", "engine": "llm", "category": "network", "root_cause": "终端网线松动，重插后恢复",
            "what_went_well": "认领及时", "what_went_wrong": "", "action_items": [{"text": "固定线缆"}],
        })
        service.summary_client = stub
        resp = client.post("/api/incidents/{}/postmortem/draft".format(incident_id), headers={"X-Operator": "zsj"})
        assert resp.status_code == 200
        assert resp.json()["engine"] == "llm"
        assert resp.json()["root_cause"] == "终端网线松动，重插后恢复"
        assert resp.json()["action_items"] == [{"text": "固定线缆", "done": False}]
        kind, sent = stub.calls[-1]
        assert kind == "postmortem" and sent["title"].startswith("host_down") and sent["changes_before"]
        assert client.get("/api/incidents/{}/postmortem".format(incident_id)).json()["review"]["saved"] is False

        # 保存：空白改进项被丢弃；写时间线与审计
        resp = client.post(
            "/api/incidents/{}/postmortem".format(incident_id),
            json={
                "category": "network", "root_cause": "终端网线松动，重插后恢复",
                "what_went_well": "认领及时",
                "action_items": [{"text": "固定机柜线缆", "done": True}, {"text": "   "}],
                "ai": {"engine": "llm", "generated_at": 1.5},
            },
            headers={"X-Operator": "zsj"},
        )
        assert resp.status_code == 200
        review = resp.json()["review"]
        assert review["saved"] is True and review["updated_by"] == "zsj"
        assert review["action_items"] == [{"text": "固定机柜线缆", "done": True}]
        assert review["ai"]["engine"] == "llm"
        incident = client.get("/api/incidents/{}".format(incident_id)).json()
        assert incident["timeline"][-1]["label"] == "保存复盘"
        audit = client.get("/api/audit", params={"family": "incident", "limit": 50}).json()["items"]
        assert {"incident.postmortem.save", "incident.postmortem.draft"} <= {row["action"] for row in audit}
        saved_row = next(row for row in audit if row["action"] == "incident.postmortem.save")
        assert saved_row["result"] == "ok"

        # 部分更新：只改类别，其它沿用（HTTP 头的值只能是 ASCII，所以操作人名用英文）
        resp = client.post(
            "/api/incidents/{}/postmortem".format(incident_id), json={"category": "human"},
            headers={"X-Operator": "student-a"},
        )
        assert resp.json()["review"]["root_cause"] == "终端网线松动，重插后恢复"
        assert resp.json()["review"]["category"] == "human"
        assert resp.json()["review"]["updated_by"] == "student-a"

        # 非法取值：422 + rejected 审计
        resp = client.post(
            "/api/incidents/{}/postmortem".format(incident_id), json={"category": "bug"},
            headers={"X-Operator": "zsj"},
        )
        assert resp.status_code == 422
        rejected = client.get("/api/audit", params={"action": "incident.postmortem.save", "result": "rejected"}).json()
        assert rejected["total"] == 1

        # 导出 Markdown
        resp = client.get("/api/incidents/{}/postmortem/export.md".format(incident_id))
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/markdown")
        assert "attachment" in resp.headers["content-disposition"]
        assert "# 故障复盘 #{}：host_down：h1".format(incident_id) in resp.text
        assert "## 时间线" in resp.text and "告警首次出现" in resp.text
        assert "- [x] 固定机柜线缆" in resp.text
        assert "大模型草稿，已人工确认" in resp.text

        # 不存在的单
        assert client.get("/api/incidents/9999/postmortem").status_code == 404


def test_markdown_without_saved_review_says_so(tmp_path):
    facts = _facts()
    document = {
        "incident": {**_incident(), "id": 7},
        "facts": facts,
        "review": {**normalize_review({}), "saved": False, "category_label": "待确认"},
    }
    text = review_markdown(document)
    assert "## 复盘结论（尚未保存，以下为空）" in text
    assert "（暂无）" in text
    assert "未使用" in text
    assert "同类故障：近 7 天 1 次、近 30 天 2 次" in text
