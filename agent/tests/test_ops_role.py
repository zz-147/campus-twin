# -*- coding: utf-8 -*-
"""运维变更 Agent（ops）测试：规则路由 / 参数提取 / 确认卡片 / 执行回读验证 / 端到端。

全部离线：fixture 后端在内存里模拟变更与故障单接口，不碰真实 NC。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.agent.actions import (
    ACTION_TYPES,
    DANGER_ACTION_TYPES,
    NETWORK_ACTION_TYPES,
    ActionError,
    ActionExecutor,
    ActionStore,
)
from app.agent.backend import BackendError, FixtureBackendClient
from app.agent.conversations import ConversationStore
from app.agent.providers.mock import MockProvider
from app.agent.roles.base import RoleContext
from app.agent.roles.ops import OpsRole, describe_patch, extract_patch
from app.agent.roles.orchestrator import Orchestrator
from app.agent.routing import route_question
from app.agent.tools import OpsToolkit
from app.config import AgentSettings
from tests.conftest import MOCK_ENV

NTP_IP = "203.0.113.123"


def ops_backend(**overrides: Any) -> FixtureBackendClient:
    """带变更 / 故障单状态的 fixture 后端（默认不允许 AI 发起网络变更，同后端默认）。"""
    now = time.time()
    ops: Dict[str, Any] = {
        "settings": {
            "ntp": {"serverIp": "203.0.113.10"}, "syslog": [],
            "netflow": {"reflectionIp": "", "port": ""}, "dns": [], "aaa": {"ipAddress": ""},
        },
        "agent_network_changes": False,
        "changes": [
            {
                "id": 1, "kind": "network_settings", "status": "verified",
                "title": "下发网络级设置：NTP 服务器=203.0.113.10",
                "operator": "web-ui", "source": "web-ui", "created_at": now - 900,
                "payload": {"ntp": {"serverIp": "203.0.113.10"}},
                "before": {"ntp": {"serverIp": "198.51.100.1"}},
            },
            {
                "id": 2, "kind": "network_settings", "status": "rolled_back",
                "title": "下发网络级设置：Syslog=[203.0.113.99]",
                "operator": "web-ui", "source": "web-ui", "created_at": now - 600,
                "payload": {"syslog": [{"serverIp": "203.0.113.99"}]}, "before": {},
            },
        ],
        "incidents": [
            {
                "id": 1, "title": "教学楼交换机 SW-JX-2960 不可达", "severity": "critical",
                "status": "acknowledged", "assignee": "张三", "opened_at": now - 3600,
                "acknowledged_at": now - 3000, "sla_minutes": 60, "escalation_level": 0,
                "timeline": [{"at": now - 3600, "event": "opened", "operator": "system"}],
            },
            {
                "id": 2, "title": "宿舍楼 PC-SS1 离线", "severity": "warning",
                "status": "open", "assignee": None, "opened_at": now - 600,
                "sla_minutes": 60, "escalation_level": 0, "timeline": [],
            },
            {
                "id": 3, "title": "图书馆断网（电话报障）", "severity": "warning",
                "status": "resolved", "assignee": "李四", "opened_at": now - 7200,
                "acknowledged_at": now - 7100, "resolved_at": now - 100, "sla_minutes": 60,
                "escalation_level": 0, "timeline": [],
            },
        ],
    }
    ops.update(overrides)
    return FixtureBackendClient({"ops": ops})


def run_role(question: str, backend: FixtureBackendClient, route: bool = True):
    toolkit = OpsToolkit(backend)
    role = OpsRole(toolkit)
    ctx = RoleContext(
        question=question,
        route=route_question(question).to_trace() if route else None,
        tools_used=[],
    )
    return role.run(ctx)


# --------------------------------------------------------------------------- #
# 规则路由
# --------------------------------------------------------------------------- #
class TestRouting:
    @pytest.mark.parametrize("question", [
        "把全网的 NTP 服务器改成 203.0.113.123",
        "syslog 改成 203.0.113.10 和 203.0.113.11",
        "清空 syslog 服务器",
        "把 netflow 采集器指向 203.0.113.5 端口 9995",
        "帮我把 dns 改成 203.0.113.53",
    ])
    def test_settings_apply(self, question: str) -> None:
        decision = route_question(question)
        assert decision.source == "rule", question
        assert decision.rule == "ops_settings_apply", question
        assert decision.action_hint == "apply_network_settings", question
        assert [role for role, _ in decision.plan] == ["ops"], question

    @pytest.mark.parametrize("question", [
        "查看当前的网络级设置",
        "NC 现在能下发哪些设置",
        "平台支不支持改 AAA 服务器",
    ])
    def test_settings_query(self, question: str) -> None:
        decision = route_question(question)
        assert decision.rule == "ops_settings_query", question
        assert decision.action_hint is None, question

    @pytest.mark.parametrize("question", [
        "2960 交换机上怎么配置 NTP 服务器",
        "如何在 3650 上写 syslog 的命令",
        "设备时间不同步是为什么",
    ])
    def test_device_howto_is_not_ops(self, question: str) -> None:
        # 问的是设备命令（知识库 / 诊断），不能被平台下发规则吞掉
        decision = route_question(question)
        assert not any(role == "ops" for role, _ in decision.plan), question

    @pytest.mark.parametrize("question", [
        "回滚最近一次变更",
        "撤销刚才下发的 ntp",
        "回滚变更 #2",
    ])
    def test_rollback(self, question: str) -> None:
        decision = route_question(question)
        assert decision.rule == "ops_rollback", question
        assert decision.action_hint == "rollback_change", question

    def test_rollback_questions_and_scene_delete(self) -> None:
        assert route_question("回滚是怎么做的").rule != "ops_rollback"
        assert route_question("撤销刚才下发的变更").plan == [
            ("ops", "处理真实运维请求（网络级设置下发 / 变更回滚 / 设备纳管 / 故障单），只生成确认卡片"),
        ]
        # 既有场景删除路由不受影响
        scene = route_question("撤销刚加的设备")
        assert [role for role, _ in scene.plan] == ["onboarding"]
        assert scene.action_hint == "remove_scene_device"

    @pytest.mark.parametrize("question", ["把 10.0.0.9 纳管", "帮我把 10.0.0.9 加入 NC 管理"])
    def test_onboard(self, question: str) -> None:
        decision = route_question(question)
        assert decision.rule == "ops_onboard", question
        assert decision.action_hint == "onboard_device", question

    def test_onboard_question_is_not_action(self) -> None:
        decision = route_question("什么是纳管")
        assert decision.action_hint != "onboard_device"

    @pytest.mark.parametrize("question,hint", [
        ("有哪些没处理的故障单", None),
        ("查看工单", None),
        ("认领故障单 #2", "ack_incident"),
        ("把故障单 #2 分给王五", "assign_incident"),
        ("给故障单 #2 备注：已到现场", "add_incident_note"),
        ("把故障单 #2 标记解决", "resolve_incident"),
        ("关闭故障单 #3", "close_incident"),
        ("新建故障单：图书馆三楼断网", "create_incident"),
    ])
    def test_incidents(self, question: str, hint: str) -> None:
        decision = route_question(question)
        assert decision.rule == "incident", question
        assert decision.action_hint == hint, question
        assert [role for role, _ in decision.plan] == ["ops"], question

    def test_incident_explanation_is_query(self) -> None:
        decision = route_question("为什么故障单还没有被解决")
        assert decision.rule == "incident"
        assert decision.action_hint is None

    @pytest.mark.parametrize("question,hint", [
        ("把 1 号故障单解决掉，结论是主机已重新上线", "resolve_incident"),
        ("帮我解决故障单 #3", "resolve_incident"),
        ("把故障单 #3 标记为解决", "resolve_incident"),
        ("故障单 #3 处理完成了", "resolve_incident"),
        ("帮我把 3 号故障单标记解决，好吗", "resolve_incident"),
        ("把 2 号故障单关了", "close_incident"),
    ])
    def test_incident_colloquial_verbs(self, question: str, hint: str) -> None:
        decision = route_question(question)
        assert decision.rule == "incident", question
        assert decision.action_hint == hint, question
        # 只派给运维角色：“重新上线”里的“新上线”不能把接入侦察也拉进来
        assert [role for role, _ in decision.plan] == ["ops"], question

    @pytest.mark.parametrize("question", [
        "故障单 #3 解决了吗",
        "这个故障单谁能解决",
        "谁解决了故障单 3",
        "请帮我看看这个故障单是谁解决的",
        "故障单 3 能不能解决",
    ])
    def test_resolve_questions_are_not_actions(self, question: str) -> None:
        decision = route_question(question)
        assert decision.rule == "incident", question
        assert decision.action_hint is None, question

    def test_reonline_is_not_a_new_device(self) -> None:
        decision = route_question("主机已重新上线了")
        assert "recon" not in [role for role, _ in decision.plan]
        # 真的新设备照常进侦察
        assert [role for role, _ in route_question("新上线的设备有哪些").plan] == ["recon"]

    def test_capability_and_current_value_queries(self) -> None:
        for question in ("平台能下发什么", "NC 支持哪些变更", "当前的 ntp 是什么", "syslog 现在指向哪"):
            decision = route_question(question)
            assert decision.rule == "ops_settings_query", question
            assert decision.action_hint is None, question
        # 概念问答不是 ops 的事
        assert route_question("syslog 是什么").rule is None

    def test_action_registry(self) -> None:
        assert NETWORK_ACTION_TYPES <= set(ACTION_TYPES)
        assert NETWORK_ACTION_TYPES <= DANGER_ACTION_TYPES
        for action_type in ("ack_incident", "resolve_incident", "create_incident"):
            assert action_type not in DANGER_ACTION_TYPES


# --------------------------------------------------------------------------- #
# 参数提取（纯函数）
# --------------------------------------------------------------------------- #
class TestExtractPatch:
    def test_single_group(self) -> None:
        assert extract_patch("把全网的 NTP 服务器改成 203.0.113.123") == {
            "ntp": {"serverIp": NTP_IP},
        }

    def test_syslog_list_takes_all_ips(self) -> None:
        assert extract_patch("syslog 改成 203.0.113.10 和 203.0.113.11") == {
            "syslog": [{"serverIp": "203.0.113.10"}, {"serverIp": "203.0.113.11"}],
        }

    def test_netflow_port(self) -> None:
        assert extract_patch("把 netflow 采集器指向 203.0.113.5 端口 9995") == {
            "netflow": {"reflectionIp": "203.0.113.5", "port": 9995},
        }

    def test_clear_without_ip(self) -> None:
        assert extract_patch("清空 syslog 服务器") == {"syslog": []}
        assert extract_patch("清空 dns") == {"dns": []}

    def test_missing_pieces_yields_empty(self) -> None:
        assert extract_patch("把 NTP 服务器改一下") == {}  # 没给地址：回问
        assert extract_patch("把地址改成 203.0.113.123") == {}  # 没说是哪类设置
        assert extract_patch("改成 999.999.1.1 的 ntp") == {}  # 非法 IP

    def test_describe(self) -> None:
        assert describe_patch({"ntp": {"serverIp": NTP_IP}}) == "NTP服务器=203.0.113.123"
        assert describe_patch({"syslog": []}) == "Syslog=[清空]"
        assert "NetFlow采集器=203.0.113.5" in describe_patch(
            {"netflow": {"reflectionIp": "203.0.113.5", "port": 9995}}
        )


# --------------------------------------------------------------------------- #
# 角色：变更
# --------------------------------------------------------------------------- #
class TestChangeCards:
    def test_apply_generates_danger_card_with_patch(self) -> None:
        result = run_role("把全网的 NTP 服务器改成 203.0.113.123", ops_backend())
        assert result.error is None
        assert len(result.actions) == 1
        action = result.actions[0]
        assert action.type == "apply_network_settings"
        assert action.danger is True
        assert action.params == {"patch": {"ntp": {"serverIp": NTP_IP}}}
        assert "自动回滚" in action.confirm_text and NTP_IP in action.confirm_text
        assert "203.0.113.10" in result.answer  # 变更前
        assert "AI 只能提议" in result.answer  # 后端默认拒绝 AI 发起
        assert "get_change_capabilities" in result.tools_used

    def test_apply_allowed_when_backend_opts_in(self) -> None:
        backend = ops_backend(agent_network_changes=True)
        result = run_role("帮我把 ntp 改成 203.0.113.123", backend)
        assert result.actions[0].danger is True
        assert "AI 只能提议" not in result.answer

    def test_apply_without_address_asks_instead_of_guessing(self) -> None:
        result = run_role("把 NTP 服务器改一下", ops_backend())
        assert result.actions == []
        assert "没识别到" in result.answer
        assert "203.0.113.10" in result.answer  # 顺带报出当前值

    def test_apply_blocked_when_capabilities_unavailable(self) -> None:
        backend = ops_backend(capabilities={
            "available": False, "reasons": ["NC 不可达或认证失败，暂时无法下发变更"],
            "agent_allowed": False, "kinds": [],
        })
        result = run_role("把 ntp 改成 203.0.113.123", backend)
        assert result.actions == []
        assert "NC 不可达" in result.answer

    def test_rollback_picks_latest_verified_change(self) -> None:
        result = run_role("回滚最近一次变更", ops_backend())
        assert result.actions[0].type == "rollback_change"
        assert result.actions[0].params == {"change_id": 1}  # #2 已回滚过，跳过
        assert result.actions[0].danger is True
        assert "#1" in result.actions[0].confirm_text

    def test_rollback_by_id_rejects_non_verified(self) -> None:
        result = run_role("回滚变更 #2", ops_backend())
        assert result.actions == []
        assert "没有可回滚" in result.answer

    def test_onboard_needs_ip(self) -> None:
        result = run_role("把 10.0.0.9 纳管", ops_backend())
        assert result.actions[0].type == "onboard_device"
        assert result.actions[0].params == {"ip_address": "10.0.0.9"}
        assert result.actions[0].danger is True
        assert run_role("帮我纳管一台设备", ops_backend(), route=False).actions == []

    def test_query_is_read_only(self) -> None:
        result = run_role("查看当前的网络级设置", ops_backend())
        assert result.actions == []
        assert "203.0.113.10" in result.answer
        assert "网络级设置" in result.answer


# --------------------------------------------------------------------------- #
# 角色：故障单
# --------------------------------------------------------------------------- #
class TestIncidentCards:
    def test_query_lists_unresolved_with_metrics(self) -> None:
        result = run_role("有哪些没处理的故障单", ops_backend())
        assert result.actions == []
        assert "教学楼交换机 SW-JX-2960 不可达" in result.answer
        assert "宿舍楼 PC-SS1 离线" in result.answer
        assert "图书馆断网" not in result.answer or "已解决" in result.answer
        assert "MTTA" in result.answer and "MTTR" in result.answer

    def test_ack_latest_open_incident(self) -> None:
        result = run_role("认领最新的故障单", ops_backend())
        action = result.actions[0]
        assert action.type == "ack_incident" and action.danger is False
        assert action.params["incident_id"] == 2  # 最新的未处理单（按 opened_at）
        assert "宿舍楼 PC-SS1 离线" in action.confirm_text

    def test_ack_by_id_with_assignee(self) -> None:
        result = run_role("把故障单 #2 分给王五", ops_backend())
        action = result.actions[0]
        assert action.type == "assign_incident"
        assert action.params == {"incident_id": 2, "assignee": "王五"}
        # “N 号故障单 / N 号变更”这种写法也能定位到编号
        assert run_role("把 2 号故障单分给王五", ops_backend()).actions[0].params == {
            "incident_id": 2, "assignee": "王五",
        }
        assert run_role("回滚 1 号变更", ops_backend()).actions[0].params == {"change_id": 1}

    def test_resolve_close_note(self) -> None:
        resolve = run_role("把故障单 #2 标记解决", ops_backend()).actions[0]
        assert resolve.type == "resolve_incident" and resolve.params["incident_id"] == 2
        note = run_role("给故障单 #2 备注：已到现场，端口灯不亮", ops_backend()).actions[0]
        assert note.type == "add_incident_note"
        assert note.params == {"incident_id": 2, "note": "已到现场，端口灯不亮"}
        closed = run_role("关闭故障单 #3", ops_backend()).actions[0]
        assert closed.type == "close_incident" and closed.params["incident_id"] == 3

    def test_close_unresolved_incident_refuses(self) -> None:
        result = run_role("关闭故障单 #2", ops_backend())
        assert result.actions == []
        assert "只有已解决的单才能关闭" in result.answer

    def test_assign_without_name_asks(self) -> None:
        result = run_role("把故障单 #2 分给 一下", ops_backend())
        assert result.actions == []
        assert "没识别到责任人" in result.answer

    def test_create_incident(self) -> None:
        result = run_role("新建故障单：图书馆三楼断网（严重）", ops_backend())
        action = result.actions[0]
        assert action.type == "create_incident"
        assert action.params["title"] == "图书馆三楼断网"
        assert action.params["severity"] == "critical"

    def test_no_incidents_to_act_on(self) -> None:
        backend = ops_backend(incidents=[])
        result = run_role("认领最新的故障单", backend)
        assert result.actions == []
        assert "没有未处理的故障单" in result.answer

    def test_resolve_carries_resolution_text(self) -> None:
        result = run_role("把 1 号故障单解决掉，结论是主机已重新上线", ops_backend())
        action = result.actions[0]
        assert action.type == "resolve_incident" and action.params["incident_id"] == 1
        assert action.params["note"] == "主机已重新上线"
        assert "处理结论：主机已重新上线" in action.confirm_text
        # 没说结论时用默认说明
        plain = run_role("把故障单 #2 标记解决", ops_backend()).actions[0]
        assert plain.params["note"] == "由 AI 助手按用户指示标记解决"

    def test_named_incident_outside_unresolved_list_explains_status(self) -> None:
        # #3 已解决：不能再次“标记解决”，要如实说它现在的状态，而不是笼统说“没有未处理的故障单”
        result = run_role("把 3 号故障单标记解决", ops_backend())
        assert result.actions == []
        assert "图书馆断网" in result.answer and "已解决" in result.answer and "不能解决" in result.answer
        assert "没有未处理的故障单" not in result.answer

    def test_named_incident_not_found(self) -> None:
        result = run_role("认领故障单 #99", ops_backend())
        assert result.actions == []
        assert "找不到编号 #99" in result.answer


# --------------------------------------------------------------------------- #
# 执行器：确认后调用后端 + 回读验证
# --------------------------------------------------------------------------- #
class TestExecution:
    def _executor(self, backend: FixtureBackendClient, tmp_path: Path) -> ActionExecutor:
        return ActionExecutor(backend, ConversationStore(tmp_path / "agent.db"))

    def test_network_change_rejected_for_agent_by_default(self, tmp_path: Path) -> None:
        backend = ops_backend()
        with pytest.raises(BackendError) as excinfo:
            self._executor(backend, tmp_path).execute(
                "apply_network_settings", {"patch": {"ntp": {"serverIp": NTP_IP}}}
            )
        assert "HTTP 403" in str(excinfo.value)
        assert "AI 只能提议" in str(excinfo.value)
        assert backend.get("/api/changes/settings")["settings"]["ntp"]["serverIp"] == "203.0.113.10"

    def test_network_change_applies_and_verifies_when_allowed(self, tmp_path: Path) -> None:
        backend = ops_backend(agent_network_changes=True)
        executor = self._executor(backend, tmp_path)
        result = executor.execute("apply_network_settings", {"patch": {"ntp": {"serverIp": NTP_IP}}})
        assert result["status"] == "verified"
        assert result["verification"] == {
            "checked": True, "ok": True,
            "detail": "变更 #3 status=verified，回读与请求一致",
        }
        assert backend.get("/api/changes/settings")["settings"]["ntp"]["serverIp"] == NTP_IP
        audit = backend.get("/api/audit", params={"limit": 5})["items"]
        assert audit[0]["action"] == "change.apply" and audit[0]["operator"] == "agent"

        rolled = executor.execute("rollback_change", {"change_id": 3})
        assert rolled["status"] == "rolled_back"
        assert rolled["verification"]["ok"] is True
        assert backend.get("/api/changes/settings")["settings"]["ntp"]["serverIp"] == "203.0.113.10"

    def test_onboard_executes_and_verifies(self, tmp_path: Path) -> None:
        backend = ops_backend(agent_network_changes=True)
        result = self._executor(backend, tmp_path).execute("onboard_device", {"ip_address": "10.0.0.9"})
        assert result["status"] == "verified"
        assert result["verification"]["ok"] is True
        with pytest.raises(BackendError):
            self._executor(backend, tmp_path).execute("onboard_device", {"ip_address": "not-an-ip"})

    def test_incident_lifecycle_through_executor(self, tmp_path: Path) -> None:
        backend = ops_backend()  # 故障单不受"AI 只能提议"限制
        executor = self._executor(backend, tmp_path)
        ack = executor.execute("ack_incident", {"incident_id": 2, "assignee": "王五", "note": "去看"})
        assert ack["status"] == "acknowledged"
        assert ack["verification"]["ok"] is True
        assert "责任人 王五" in ack["verification"]["detail"]

        assigned = executor.execute("assign_incident", {"incident_id": 2, "assignee": "赵六"})
        assert assigned["verification"]["ok"] is True
        noted = executor.execute("add_incident_note", {"incident_id": 2, "note": "换了网线"})
        assert noted["backend"]["timeline"][-1]["event"] == "note"
        resolved = executor.execute("resolve_incident", {"incident_id": 2, "note": "换线后恢复"})
        assert resolved["verification"]["detail"] == "故障单 #2 status=resolved"
        with pytest.raises(BackendError) as excinfo:
            executor.execute("close_incident", {"incident_id": 1})  # 未解决不能关
        assert "请先标记为已解决" in str(excinfo.value)
        closed = executor.execute("close_incident", {"incident_id": 2})
        assert closed["status"] == "closed"
        with pytest.raises(BackendError):
            executor.execute("ack_incident", {"incident_id": 2})  # 已关闭不能再认领

        created = executor.execute("create_incident", {
            "title": "体育馆 AP 离线", "severity": "warning", "detail": "电话报障",
        })
        assert created["status"] == "open" and created["incident_id"] == 4
        metrics = backend.get("/api/incidents/metrics")
        assert metrics["mtta_minutes"] is not None and metrics["resolved"] == 2

    def test_invalid_params(self, tmp_path: Path) -> None:
        executor = self._executor(ops_backend(), tmp_path)
        with pytest.raises(ActionError):
            executor.execute("apply_network_settings", {"patch": {}})
        with pytest.raises(ActionError):
            executor.execute("rollback_change", {})
        with pytest.raises(ActionError):
            executor.execute("assign_incident", {"incident_id": 2})


# --------------------------------------------------------------------------- #
# 端到端：Orchestrator → pending action → confirm
# --------------------------------------------------------------------------- #
class TestEndToEnd:
    def _orchestrator(self, backend: FixtureBackendClient, tmp_path: Path) -> Orchestrator:
        return Orchestrator(
            provider=MockProvider(),
            toolkit=OpsToolkit(backend),
            conversations=ConversationStore(tmp_path / "agent.db"),
            actions=ActionStore(tmp_path / "agent.db", ttl_s=600),
            settings=AgentSettings.from_env(env=dict(MOCK_ENV)),
        )

    def test_incident_ack_via_chat_and_confirm(self, tmp_path: Path) -> None:
        backend = ops_backend()
        orchestrator = self._orchestrator(backend, tmp_path)
        outcome = orchestrator.handle("认领故障单 #2")
        assert len(outcome.actions) == 1
        action = outcome.actions[0]
        assert action["type"] == "ack_incident"
        assert action["status"] == "pending"  # chat 阶段绝不自动执行
        assert action["danger"] is False
        assert "宿舍楼 PC-SS1 离线" in action["confirm_text"]
        assert backend.get("/api/incidents/2")["status"] == "open"
        assert [item["role"] for item in outcome.trace["plan"]] == ["ops"]

        executed = orchestrator.handle(
            "认领故障单 #2"
        )  # 再问一次仍然是 pending（不重复执行的保证在 confirm 的 CAS）
        assert len(executed.actions) == 1

    def test_network_change_is_pending_danger_card(self, tmp_path: Path) -> None:
        backend = ops_backend()
        outcome = self._orchestrator(backend, tmp_path).handle(
            "把全网的 NTP 服务器改成 203.0.113.123"
        )
        assert len(outcome.actions) == 1
        action = outcome.actions[0]
        assert action["type"] == "apply_network_settings"
        assert action["status"] == "pending" and action["danger"] is True
        # 没确认之前 NC 侧的设置没有变
        assert backend.get("/api/changes/settings")["settings"]["ntp"]["serverIp"] == "203.0.113.10"
# --------------------------------------------------------------------------- #
# 运维报表（只读）：路由 / 窗口提取 / 回答组装 / 接口不可用
# --------------------------------------------------------------------------- #
class TestReport:
    @pytest.mark.parametrize("question", [
        "最近一周的可用率怎么样？哪台设备最差？",
        "看看今天的运维报表",
        "出一份月报",
        "哪些告警在抖动",
        "这个月不可用时长有多少",
    ])
    def test_routing(self, question: str) -> None:
        decision = route_question(question)
        assert decision.source == "rule", question
        assert "ops_report" in decision.matched, question
        assert decision.action_hint is None, question

    @pytest.mark.parametrize("question", [
        "可用率是怎么算的",
        "可用率的口径是什么",
        "给我看看上周报告",
    ])
    def test_knowledge_questions_do_not_hit_report(self, question: str) -> None:
        decision = route_question(question)
        assert "ops_report" not in decision.matched, question

    def test_role_answers_the_report(self) -> None:
        result = run_role("最近一周可用率怎么样？哪台设备最差？", ops_backend())
        assert result.error is None
        assert result.tools_used == ["get_ops_report"]
        assert "## 运维报表（近 7 天）" in result.answer
        assert "- 设备：" in result.answer
        assert "SW-JX-2960 99.392%（不可用 35.0 分钟）" in result.answer
        assert "### 看这些数字之前" in result.answer  # 覆盖率偏低是提醒，要跟数字一起说
        assert "完整报表见页面「运维报表」" in result.answer

    @pytest.mark.parametrize("question, label", [
        ("今天的可用率怎么样", "近 24 小时"),
        ("出一份月报", "近 30 天"),
        ("最近一周可用率", "近 7 天"),
    ])
    def test_window_comes_from_the_question(self, question: str, label: str) -> None:
        result = run_role(question, ops_backend())
        assert "## 运维报表（{}）".format(label) in result.answer

    def test_custom_fixture_report_is_returned_as_is(self) -> None:
        backend = ops_backend(reports={"7d": {
            "window": "7d", "window_label": "近 7 天", "summary": ["统计窗口 近 7 天"],
            "notes": [{"level": "warning", "text": "告警明细只保留 7 天，比统计窗口短。"}],
            "devices": {"worst": [
                {"name": "SW-TS-2960", "availability": 97.0, "downtime_minutes": 430.0},
            ]},
        }})
        result = run_role("最近一周可用率", backend)
        assert "统计窗口 近 7 天" in result.answer
        assert "SW-TS-2960 97.0%（不可用 430.0 分钟）" in result.answer
        assert "告警明细只保留 7 天，比统计窗口短。" in result.answer

    def test_report_unavailable_is_honest(self) -> None:
        class Down(FixtureBackendClient):
            def get(self, path, params=None):
                if path.startswith("/api/reports"):
                    raise BackendError("后端不可达")
                return super().get(path, params)

        result = run_role("最近一周可用率怎么样", Down({"ops": {}}))
        assert "暂时读不到报表" in result.answer
        assert result.error == "report_unavailable"
        assert result.actions == []
