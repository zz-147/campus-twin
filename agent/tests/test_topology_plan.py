# -*- coding: utf-8 -*-
"""拓扑规划 Agent 测试：路由命中 / 启发式生成 / LLM 生成与降级 / action 执行。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from app.agent.actions import ActionExecutor
from app.agent.backend import FixtureBackendClient
from app.agent.conversations import ConversationStore
from app.agent.providers.base import ProviderInfo
from app.agent.providers.mock import MockProvider
from app.agent.roles.base import RoleContext
from app.agent.roles.topology_plan import TopologyPlanRole
from app.agent.routing import route_question
from app.agent.tools import OpsToolkit

try:  # conftest 提供 toolkit / base_snapshot fixtures
    from tests.conftest import base_snapshot, toolkit  # noqa: F401
except ImportError:  # pragma: no cover
    pass


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #
class TestRouting:
    @pytest.mark.parametrize("question", [
        "帮我设计一个两栋楼的校园网拓扑",
        "帮我规划一下组网方案",
        "画一下拓扑，要双核心",
        "生成一个带分校区的校园网拓扑",
        "推荐个网络结构，三栋楼",
    ])
    def test_plan_questions_route_to_topology_plan(self, question):
        decision = route_question(question)
        assert "topology_plan" in decision.plan or decision.rule == "topology_plan", \
            (question, decision.plan)

    @pytest.mark.parametrize("question", [
        "查看当前拓扑",
        "现在拓扑是什么样的",
        "拓扑里有多少条链路",
        "怎么把拓扑导入画布",
        "如何导出拓扑设计",
    ])
    def test_query_questions_do_not_route(self, question):
        decision = route_question(question)
        assert decision.rule != "topology_plan", question


# --------------------------------------------------------------------------- #
# 角色：启发式生成（mock provider 走模板）
# --------------------------------------------------------------------------- #
def _ctx(question: str, provider: Any = None, toolkit: Optional[OpsToolkit] = None) -> RoleContext:
    return RoleContext(question=question, provider=provider, tools_used=[])


class TestHeuristicDesign:
    def test_full_campus_design(self, toolkit: OpsToolkit):
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("帮我设计一个两栋楼、双核心、带分校区和无线AP的校园网拓扑，要有服务器",
                               provider=MockProvider(), toolkit=toolkit))
        assert result.error is None, result.error
        assert len(result.actions) == 1
        action = result.actions[0]
        assert action.type == "save_topology_draft"
        assert action.danger is False
        design = action.params["design"]
        devices = design["devices"]
        names = {d["name"] for d in devices}
        roles = {d["name"]: d["role"] for d in devices}
        assert roles.get("SW-CORE-A") == "core" and roles.get("SW-CORE-B") == "core"
        assert "RTR-EDGE" in names and "RTR-ISP" in names and "RTR-BRANCH" in names
        assert "SW-BR" in names and "PC-BR1" in names, "分校区要有交换机和终端"
        assert any(n.startswith("AP-") for n in names), "要求了无线 AP"
        assert roles.get("SRV-WEB") == "server" and "SRV-WEB-EXT" in names
        # 双核心：核心间 trunk + 每台核心到出口 routed
        links = design["links"]
        assert any({l["source"], l["target"]} == {"SW-CORE-A", "SW-CORE-B"}
                   and l["type"] == "trunk" for l in links)
        assert sum(1 for l in links if l["target"] == "RTR-EDGE") == 2
        # 命名前缀与角色匹配（本地校验已保证）
        assert result.data["mode"] == "heuristic"
        assert "拓扑规划草案" in result.answer
        assert "拓扑管理" in result.actions[0].confirm_text

    def test_single_core_small_campus(self, toolkit: OpsToolkit):
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("帮我设计一个简单的校园网拓扑", toolkit=toolkit))
        design = result.actions[0].params["design"]
        cores = [d for d in design["devices"] if d["role"] == "core"]
        assert len(cores) == 1
        assert len(design["devices"]) >= 4, "至少核心+接入+终端"


class TestLlmDesign:
    def _llm_provider(self, content: str, provider_name: str = "deepseek") -> Any:
        class _StubProvider:
            def __init__(self) -> None:
                self._content = content

            def info(self) -> ProviderInfo:
                return ProviderInfo(provider=provider_name, model="stub",
                                    base_url="", key_configured=True, temperature=0.0)

            def chat(self, messages: List[Dict[str, Any]],
                     tools: Optional[List[Dict[str, Any]]] = None) -> Any:
                class _Msg:
                    content = self._content

                return _Msg()

        return _StubProvider()

    def test_llm_json_used(self, toolkit: OpsToolkit):
        content = json.dumps({
            "buildings": [{"id": "b1", "name": "图书馆"}],
            "devices": [
                {"name": "SW-CORE-A", "role": "core", "building_id": "b1", "x": 400, "y": 200},
                {"name": "SW-TSG", "role": "access", "building_id": "b1", "x": 200, "y": 380},
                {"name": "PC-1", "role": "pc", "building_id": "b1", "x": 200, "y": 500},
            ],
            "links": [{"source": "SW-CORE-A", "target": "SW-TSG", "type": "trunk"}],
        }, ensure_ascii=False)
        provider = self._llm_provider("```json\n{}\n```".format(content))
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("给图书馆设计个网络", provider=provider, toolkit=toolkit))
        assert result.error is None
        design = result.actions[0].params["design"]
        assert result.data["mode"] == "llm"
        names = {d["name"] for d in design["devices"]}
        assert "SW-TSG" in names, "LLM 产出的设计被采用"

    def test_llm_bad_json_falls_back(self, toolkit: OpsToolkit):
        provider = self._llm_provider("这不是 JSON，抱歉")
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("帮我设计一个校园网拓扑", provider=provider, toolkit=toolkit))
        assert result.error is None, result.error
        assert result.data["mode"] == "heuristic", "JSON 解析失败降级模板"
        assert result.data.get("llm_error") == "json_parse_failed"

    def test_llm_invalid_design_falls_back(self, toolkit: OpsToolkit):
        content = json.dumps({
            "buildings": [],
            "devices": [{"name": "PC-BAD", "role": "core"}],
            "links": [],
        })
        provider = self._llm_provider(content)
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("帮我设计一个校园网拓扑", provider=provider, toolkit=toolkit))
        assert result.error is None
        assert result.data["mode"] == "heuristic", "非法设计（前缀不符）降级模板"

    def test_no_provider_uses_heuristic(self, toolkit: OpsToolkit):
        role = TopologyPlanRole(toolkit)
        result = role.run(_ctx("帮我设计一个校园网拓扑", provider=None, toolkit=toolkit))
        assert result.error is None
        assert result.data["mode"] == "heuristic"


# --------------------------------------------------------------------------- #
# Action 执行器：save_topology_draft → POST /api/topology-design
# --------------------------------------------------------------------------- #
class _RecordingBackend:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def post(self, path: str, body: Any = None, operator: str = "agent",
             **kwargs: Any) -> Dict[str, Any]:
        self.calls.append({"path": path, "body": body, "operator": operator})
        return {"ok": True, "version": 7}

    def get(self, path: str, params: Any = None) -> Dict[str, Any]:
        return {}

    def delete(self, path: str, operator: str = "agent", **kwargs: Any) -> Dict[str, Any]:
        return {}


class _StatefulBackend(_RecordingBackend):
    """带可编程读状态的桩：get 按 path 返回配置的快照。"""

    def __init__(self) -> None:
        super().__init__()
        self.get_responses: Dict[str, Any] = {}

    def get(self, path: str, params: Any = None) -> Dict[str, Any]:
        return self.get_responses.get(path, {})


class TestExecutionVerification:
    """执行回读验证：写接口 ok 之后回读读接口确认状态真的变了。"""

    def test_silence_alert_verified_ok(self, tmp_path: Path):
        backend = _StatefulBackend()
        conversations = ConversationStore(tmp_path / "v.db")
        executor = ActionExecutor(backend, conversations)
        backend.get_responses["/api/alerts"] = {
            "alerts": [{"id": 817, "status": "silenced"}]
        }
        result = executor.execute("silence_alert", {"alert_id": 817}, "agent")
        v = result["verification"]
        assert v["checked"] is True and v["ok"] is True
        assert "status=silenced" in v["detail"]

    def test_silence_alert_verified_fail(self, tmp_path: Path):
        backend = _StatefulBackend()
        executor = ActionExecutor(backend, ConversationStore(tmp_path / "v.db"))
        backend.get_responses["/api/alerts"] = {
            "alerts": [{"id": 817, "status": "open"}]  # 后端没真的静默
        }
        result = executor.execute("silence_alert", {"alert_id": 817}, "agent")
        v = result["verification"]
        assert v["checked"] is True and v["ok"] is False

    def test_topology_draft_verified(self, tmp_path: Path):
        backend = _StatefulBackend()
        executor = ActionExecutor(backend, ConversationStore(tmp_path / "v.db"))
        backend.get_responses["/api/topology-design"] = {
            "exists": True, "version": 9, "devices": [{"name": "SW-1"}]
        }
        design = {"buildings": [], "devices": [{"name": "SW-1", "role": "core"}],
                  "links": [], "vlan_plan": []}
        result = executor.execute("save_topology_draft", {"design": design}, "agent")
        v = result["verification"]
        assert v["checked"] is True and v["ok"] is True
        assert "v9" in v["detail"]

    def test_scene_device_removed_verified(self, tmp_path: Path):
        backend = _StatefulBackend()
        executor = ActionExecutor(backend, ConversationStore(tmp_path / "v.db"))
        backend.get_responses["/api/scene"] = {"buildings": [{"id": "b1", "devices": []}]}
        result = executor.execute(
            "remove_scene_device", {"device_name": "SW-1"}, "agent"
        )
        v = result["verification"]
        assert v["checked"] is True and v["ok"] is True

    def test_verify_failure_does_not_break_result(self, tmp_path: Path):
        class _BrokenGetBackend(_StatefulBackend):
            def get(self, path: str, params: Any = None) -> Dict[str, Any]:
                raise RuntimeError("读接口挂了")

        backend = _BrokenGetBackend()
        executor = ActionExecutor(backend, ConversationStore(tmp_path / "v.db"))
        result = executor.execute("silence_alert", {"alert_id": 1}, "agent")
        v = result["verification"]
        assert v["checked"] is False and v["ok"] is None
        assert "读接口挂了" in v["detail"]

    def test_unknown_type_has_no_verification(self, tmp_path: Path):
        executor = ActionExecutor(_StatefulBackend(), ConversationStore(tmp_path / "v.db"))
        with pytest.raises(Exception):
            executor.execute("no_such_type", {}, "agent")


class TestExecutorHandler:
    def test_save_topology_draft_posts_design(self, tmp_path: Path):
        backend = _RecordingBackend()
        conversations = ConversationStore(tmp_path / "conv.db")
        executor = ActionExecutor(backend, conversations)
        design = {"buildings": [], "devices": [{"name": "SW-CORE-A", "role": "core"}],
                  "links": [], "vlan_plan": []}
        result = executor.execute("save_topology_draft", {"design": design}, "agent")
        assert result["version"] == 7
        assert len(backend.calls) == 1
        call = backend.calls[0]
        assert call["path"] == "/api/topology-design"
        assert call["operator"] == "agent"
        assert call["body"]["source"] == "agent", "草案来源标记为 agent"
        assert call["body"]["devices"][0]["name"] == "SW-CORE-A"

    def test_save_topology_draft_requires_design(self, tmp_path: Path):
        executor = ActionExecutor(_RecordingBackend(), ConversationStore(tmp_path / "c.db"))
        with pytest.raises(Exception) as exc:
            executor.execute("save_topology_draft", {}, "agent")
        assert "design" in str(exc.value)


# --------------------------------------------------------------------------- #
# 编排集成：mock provider 下完整走通"问题 → 角色草案"
# --------------------------------------------------------------------------- #
class TestGraphIntegration:
    def test_langgraph_routes_and_generates_action(self, tmp_path: Path):
        from app.agent.actions import ActionStore
        from app.agent.graph.graph import LangGraphEngine
        from app.config import AgentSettings

        settings = AgentSettings.from_env(env={
            "LLM_PROVIDER": "mock",
            "AGENT_DATA_SOURCE": "fixture",
            "BACKEND_BASE_URL": "http://127.0.0.1:1",
            "AGENT_DB_PATH": str(tmp_path / "graph.db"),
            "AGENT_GRAPH_DB_PATH": str(tmp_path / "check.db"),
        })
        backend = FixtureBackendClient({})
        actions = ActionStore(tmp_path / "actions.db", ttl_s=settings.action_ttl_s)
        engine = LangGraphEngine(
            provider=MockProvider(),
            toolkit=OpsToolkit(backend),
            conversations=ConversationStore(tmp_path / "conv.db"),
            actions=actions,
            settings=settings,
            executor=ActionExecutor(backend, ConversationStore(tmp_path / "conv.db")),
            graph_db_path=tmp_path / "graph-state.db",
        )
        outcome = engine.handle("帮我设计一个两栋楼双核心的校园网拓扑", conversation_id=None)
        assert outcome.actions, "应产生 save_topology_draft 待确认 action"
        assert outcome.actions[0]["type"] == "save_topology_draft"
        assert "拓扑" in outcome.answer
        engine.close()
