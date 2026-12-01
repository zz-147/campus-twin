# -*- coding: utf-8 -*-
"""MCP Bridge 可靠性：单次调用超时、失效会话断开、/health 如实反映、死掉的 server 自动重连。

运行：
    .venv-mcp314\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import unittest
from unittest import mock

from mcp import types

import bridge
from bridge import MCPBridgeManager


def _config(**extra):
    return {
        "servers": [
            {
                "name": "filesystem",
                "command": "npx",
                "args": ["-y", "server-filesystem"],
                "env": {},
                "allowed_tools": ["read_text_file"],
            }
        ],
        **extra,
    }


def _ok_result():
    return types.CallToolResult(content=[types.TextContent(type="text", text="HELLO")], isError=False)


async def _hang(_session):
    await asyncio.sleep(5)


def _boom(_session):
    raise RuntimeError("BrokenResourceError")


class _Session:
    """ClientSession 替身：按注入的行为响应 call_tool。"""

    def __init__(self, behavior=None) -> None:
        self.calls = 0
        self._behavior = behavior

    async def call_tool(self, tool, arguments):
        self.calls += 1
        if self._behavior is not None:
            return await self._behavior(self)
        return _ok_result()


def _connected(behavior=None, **config):
    manager = MCPBridgeManager(_config(**config))
    session = _Session(behavior)
    manager._sessions["filesystem"] = session
    manager._tools["filesystem"] = [{"name": "read_text_file"}]
    return manager, session


def _status(manager: MCPBridgeManager):
    return {item["name"]: item for item in manager.health()["servers"]}["filesystem"]


class ConfigDefaultTests(unittest.TestCase):
    def test_timeouts_have_safe_defaults(self):
        self.assertEqual(MCPBridgeManager(_config())._call_timeout, 15.0)
        self.assertEqual(MCPBridgeManager(_config())._reconnect_cooldown, 30.0)
        self.assertEqual(MCPBridgeManager(_config(call_timeout_seconds="x"))._call_timeout, 15.0)
        self.assertEqual(MCPBridgeManager(_config(call_timeout_seconds=0))._call_timeout, 15.0)
        self.assertEqual(MCPBridgeManager(_config(call_timeout_seconds=2.5))._call_timeout, 2.5)


class CallTests(unittest.TestCase):
    def test_healthy_call_returns_result(self):
        manager, session = _connected()

        payload = asyncio.run(manager.call("filesystem", "read_text_file", {"path": "a.txt"}))

        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["result"]["text"], "HELLO")
        self.assertEqual(session.calls, 1)
        self.assertTrue(_status(manager)["connected"])

    def test_hung_call_times_out_and_disconnects(self):
        manager, _ = _connected(_hang, call_timeout_seconds=0.05)

        payload = asyncio.run(manager.call("filesystem", "read_text_file", {}))

        self.assertFalse(payload["ok"])
        self.assertIn("超时", payload["error"])
        status = _status(manager)
        self.assertFalse(status["connected"], "卡死的 server 不能继续在 /health 里显示已连接")
        self.assertEqual(status["tools_count"], 0)
        self.assertIn("超时", status["error"])

    def test_timeout_releases_the_bridge_lock(self):
        # 一座 server 卡死之后，另一座 server 的调用不能被那把全局锁堵住
        config = _config(call_timeout_seconds=0.05)
        config["servers"].append(
            {"name": "memory", "command": "npx", "args": [], "env": {}, "allowed_tools": ["search_nodes"]}
        )
        manager = MCPBridgeManager(config)
        manager._sessions["filesystem"] = _Session(_hang)
        manager._sessions["memory"] = _Session()
        manager._tools["memory"] = [{"name": "search_nodes"}]

        first = asyncio.run(manager.call("filesystem", "read_text_file", {}))
        second = asyncio.run(manager.call("memory", "search_nodes", {}))

        self.assertFalse(first["ok"])
        self.assertTrue(second["ok"], second)

    def test_transport_error_disconnects_session(self):
        manager, _ = _connected(_boom)

        payload = asyncio.run(manager.call("filesystem", "read_text_file", {}))

        self.assertFalse(payload["ok"])
        self.assertIn("BrokenResourceError", payload["error"])
        self.assertFalse(_status(manager)["connected"])

    def test_disconnected_server_fails_fast_before_started(self):
        manager, _ = _connected(_boom)
        asyncio.run(manager.call("filesystem", "read_text_file", {}))

        again = asyncio.run(manager.call("filesystem", "read_text_file", {}))

        self.assertFalse(again["ok"])
        self.assertIn("未连接", again["error"])


class ReconnectTests(unittest.TestCase):
    """server 子进程死掉后，下一次调用自动把它拉起来（冷却时间外；并发只连一次）。"""

    def test_dead_server_is_reconnected_on_next_call(self):
        manager = MCPBridgeManager(_config(reconnect_cooldown_seconds=0.0))
        manager._started = True
        manager._stack = contextlib.AsyncExitStack()
        state = {"connects": 0}

        @contextlib.asynccontextmanager
        async def fake_stdio(params):
            state["connects"] += 1
            yield ("read", "write")

        class FakeClientSession:
            def __init__(self, read_stream, write_stream) -> None:
                state["session"] = _Session()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def initialize(self):
                return None

            async def list_tools(self):
                return types.ListToolsResult(
                    tools=[types.Tool(name="read_text_file", description="read", inputSchema={"type": "object"})]
                )

            async def call_tool(self, tool, arguments):
                return await state["session"].call_tool(tool, arguments)

        with mock.patch.object(bridge, "stdio_client", fake_stdio), mock.patch.object(
            bridge, "ClientSession", FakeClientSession
        ):
            payload = asyncio.run(manager.call("filesystem", "read_text_file", {}))

        self.assertTrue(payload["ok"], payload)
        self.assertEqual(state["connects"], 1)
        self.assertTrue(_status(manager)["connected"])

    def test_failed_reconnect_is_not_retried_within_cooldown(self):
        manager = MCPBridgeManager(_config(reconnect_cooldown_seconds=60.0))
        manager._started = True
        manager._stack = contextlib.AsyncExitStack()
        # 基线不依赖机器开机时长：上次尝试定在 2 分钟前，冷却期已过，下一次调用允许重连
        manager._last_connect_attempt["filesystem"] = time.monotonic() - 120.0
        attempts = []

        @contextlib.asynccontextmanager
        async def failing_stdio(params):
            attempts.append(1)
            raise RuntimeError("spawn failed")
            yield  # pragma: no cover - 让这个函数成为异步生成器

        with mock.patch.object(bridge, "stdio_client", failing_stdio):
            first = asyncio.run(manager.call("filesystem", "read_text_file", {}))
            second = asyncio.run(manager.call("filesystem", "read_text_file", {}))

        self.assertFalse(first["ok"])
        self.assertIn("spawn failed", first["error"])
        self.assertFalse(second["ok"])
        self.assertIn("未连接", second["error"])
        self.assertEqual(len(attempts), 1, "冷却时间内不能每次调用都去重启进程")
        self.assertFalse(_status(manager)["connected"])
