# -*- coding: utf-8 -*-
"""pytest 公共配置：把 backend/ 加入 sys.path，并提供 JSON fixture 读取工具。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> Any:
    """读取 tests/fixtures 下固定 JSON 样本（不依赖 PT 在线）。"""
    path = FIXTURES_DIR / name
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture()
def fixture_loader():
    return load_fixture


@pytest.fixture(autouse=True)
def auth_gate_off_by_default(monkeypatch):
    """测试默认关掉登录门禁（绝大多数用例不关心登录，写请求按旧行为匿名放行）。

    生产默认 AUTH_REQUIRED=true；这里只改测试里构造出来的 Settings，不碰生产默认值。
    要验证门禁本身的用例显式传 auth_required=True（见 test_auth.py）。
    """
    from app import config as config_module

    original_init = config_module.Settings.__init__

    def init(self, *args, **kwargs):
        kwargs.setdefault("auth_required", False)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(config_module.Settings, "__init__", init)
