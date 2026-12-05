# -*- coding: utf-8 -*-
"""真实运维 · 变更闭环：预检 → 下发 → 回读验证 → 自动回滚（内存版 NC，不依赖 PT）。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.nc_changes import (
    ChangeBlocked,
    ChangeConflict,
    ChangeFailed,
    ChangeInvalid,
    ChangeService,
    ChangeUnavailable,
    describe_patch,
    diff_settings,
    normalize_settings,
    setting_schema,
    validate_patch,
)
from app.store import Store
from tests.fake_nc import FakeNC, RecorderNotify

NTP = {"ntp": {"serverIp": "203.0.113.123"}}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: Dict[str, Any] = {
        "db_path": str(tmp_path / "ops.db"),
        "driver": "netcon",
        "nc_write_enabled": True,
        "poll_interval": 3600.0,
        "log_level": "WARNING",
        "nc_timeout": 0.5,
    }
    values.update(overrides)
    return Settings(**values)


def make_service(tmp_path: Path, fake: FakeNC = None, name: str = "ops.db", **overrides: Any):
    store = Store(str(tmp_path / name))
    store.init_db()
    fake = fake or FakeNC()
    notify = RecorderNotify()
    service = ChangeService(store, make_settings(tmp_path, **overrides), fake, notify)
    return service, store, fake, notify


def audit_actions(store: Store) -> List[str]:
    return [row["action"] for row in store.load_audit()]


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
def test_validate_patch_rejects_bad_input_before_touching_nc():
    with pytest.raises(ChangeInvalid):
        validate_patch({})
    with pytest.raises(ChangeInvalid):  # 非法 IPv4
        validate_patch({"ntp": {"serverIp": "999.1.1.1"}})
    with pytest.raises(ChangeInvalid):  # 未支持的组
        validate_patch({"qos": {"policy": "x"}})
    with pytest.raises(ChangeInvalid):  # 密钥不经平台
        validate_patch({"aaa": {"key": "cisco"}})
    with pytest.raises(ChangeInvalid):  # 端口越界
        validate_patch({"netflow": {"port": 70000}})
    with pytest.raises(ChangeInvalid):  # 列表组必须是数组
        validate_patch({"syslog": "1.1.1.1"})
    with pytest.raises(ChangeInvalid):  # 控制字符
        validate_patch({"dns": [{"ipAddress": "1.1.1.1", "name": "a\nb"}]})


def test_validate_patch_normalizes_and_keeps_untouched_fields_out():
    clean = validate_patch({"ntp": {"serverIp": " 203.0.113.123 "}, "netflow": {"port": "9995"}})
    # 标量组只保留提交的字段：补空会顺手把 reflectionIp 清掉
    assert clean == {
        "ntp": {"serverIp": "203.0.113.123"},
        "netflow": {"port": 9995},
    }
    # 列表项补齐缺失字段、丢掉全空项；空列表 = 清空
    assert validate_patch({"syslog": [{"serverIp": "1.1.1.1"}, {"serverIp": ""}]}) == {
        "syslog": [{"serverIp": "1.1.1.1"}]
    }
    assert validate_patch({"dns": []}) == {"dns": [{"ipAddress": "", "name": ""}]}


def test_normalize_settings_fills_missing_groups_and_drops_empty_rows():
    settings = normalize_settings({"syslog": [{"serverIp": "1.1.1.1"}, {"serverIp": ""}],
                                   "netflow": {"port": 9995}})
    assert settings["ntp"] == {"serverIp": ""}
    assert settings["syslog"] == [{"serverIp": "1.1.1.1"}]
    assert settings["netflow"] == {"reflectionIp": "", "port": 9995}
    assert settings["aaa"] == {"ipAddress": ""}  # key 不出现
    assert [group["id"] for group in setting_schema()] == ["ntp", "syslog", "netflow", "dns", "aaa"]


def test_diff_and_describe_are_human_readable():
    before = normalize_settings(None)
    after = normalize_settings({"ntp": {"serverIp": "203.0.113.123"}})
    rows = diff_settings(before, after)
    assert rows == [{
        "group": "ntp", "groupLabel": "NTP", "field": "serverIp", "fieldLabel": "NTP 服务器",
        "before": "", "after": "203.0.113.123",
    }]
    assert describe_patch(validate_patch(NTP)) == "NTP 服务器=203.0.113.123"
    assert describe_patch(validate_patch({"syslog": []})) == "Syslog=[清空]"


# --------------------------------------------------------------------------- #
# 下发 → 验证 → 回滚
# --------------------------------------------------------------------------- #
def test_apply_verifies_records_history_and_notifies(tmp_path):
    service, store, fake, notify = make_service(tmp_path)

    async def scenario():
        record = await service.apply_network_settings(NTP, operator="zsj")
        assert record["status"] == "verified"
        assert record["kind"] == "network_settings"
        assert record["source"] == "web-ui"
        assert record["operator"] == "zsj"
        assert record["before"]["ntp"]["serverIp"] == ""
        assert record["result"]["after"]["ntp"]["serverIp"] == "203.0.113.123"
        assert [item["event"] for item in record["result"]["history"]] == ["created", "verified"]
        assert fake.doc["ntp"]["serverIp"] == "203.0.113.123"
        # 只提交了用户给的字段（合并语义）
        assert fake.puts() == [NTP]
        # 审计按时间倒序返回：先 apply 后 verify
        assert list(reversed(audit_actions(store))) == ["change.apply", "change.verify"]
        assert notify.events[-1]["event"] == "change_verified"
        assert service.apply_count == 1

        caps = await service.capabilities()
        assert caps["available"] is True
        assert caps["agent_allowed"] is False
        assert [kind["kind"] for kind in caps["kinds"]] == [
            "network_settings", "onboard_device", "qos_policy",
        ]
        assert caps["kinds"][2]["available"] is False  # QoS 在 PT 9.0.0 上不可用
        current = await service.get_settings()
        assert current["settings"]["ntp"]["serverIp"] == "203.0.113.123"

    asyncio.run(scenario())


def test_readback_mismatch_triggers_verified_auto_rollback(tmp_path):
    fake = FakeNC()
    fake.dropped.add(("ntp", "serverIp"))  # NC 静默忽略这个字段
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeFailed) as excinfo:
            await service.apply_network_settings(NTP)
        assert excinfo.value.status == 502
        assert "已自动回滚" in excinfo.value.message
        record = store.get_change(excinfo.value.change_id)
        assert record["status"] == "rolled_back"
        assert record["error"].startswith("回读验证不一致")
        assert "实际 （空）" in record["error"]
        assert record["result"]["auto_rollback"]["verified"] is True
        assert [item["event"] for item in record["result"]["history"]] == [
            "created", "auto_rollback", "rollback_verified",
        ]
        # 回滚提交的是变更前的值
        assert fake.puts()[1] == {"ntp": {"serverIp": ""}}
        assert fake.doc["ntp"]["serverIp"] == ""
        assert [event["event"] for event in notify.events] == ["change_rolled_back"]
        assert "change.rollback.auto" in audit_actions(store)
        assert service.rollback_count == 1

    asyncio.run(scenario())


def test_rollback_failure_is_flagged_for_human(tmp_path):
    fake = FakeNC()
    fake.tamper[("ntp", "serverIp")] = "9.9.9.9"  # NC 接受请求却存成别的值
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeFailed) as excinfo:
            await service.apply_network_settings(NTP)
        assert "自动回滚未能恢复" in excinfo.value.message
        record = store.get_change(excinfo.value.change_id)
        assert record["status"] == "rollback_failed"
        assert "回滚后仍不一致" in record["result"]["history"][-1]["detail"]
        assert notify.events[-1]["event"] == "change_rollback_failed"
        assert "NC 仍为变更前的值" not in excinfo.value.message
        assert service.last_error

    asyncio.run(scenario())


def test_put_rejected_is_failed_not_rolled_back(tmp_path):
    fake = FakeNC()
    fake.fail_next_puts("/wan/network-wide-setting -> HTTP 500 boom")
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeFailed) as excinfo:
            await service.apply_network_settings(NTP)
        record = store.get_change(excinfo.value.change_id)
        # PUT 请求本身被拒 + 确认 NC 没变：记 failed，不算"回滚"
        assert record["status"] == "failed"
        assert "HTTP 500" in record["error"]
        assert [item["event"] for item in record["result"]["history"]] == [
            "created", "failed", "rollback_verified",
        ]
        assert "已确认 NC 仍是变更前的值" in excinfo.value.message
        assert len(fake.puts()) == 2  # 下发一次 + 兜底恢复一次

    asyncio.run(scenario())


def test_manual_rollback_restores_before_and_enforces_lifo(tmp_path):
    service, store, fake, notify = make_service(tmp_path)

    async def scenario():
        first = await service.apply_network_settings(NTP)
        second = await service.apply_network_settings({"ntp": {"serverIp": "203.0.113.124"}})
        # 更新的变更动过同一组：必须先回滚新的
        with pytest.raises(ChangeConflict) as excinfo:
            await service.rollback(first["id"])
        assert "后进先出" in excinfo.value.message
        assert excinfo.value.status == 409
        rolled = await service.rollback(second["id"], operator="zsj")
        assert rolled["status"] == "rolled_back"
        assert fake.doc["ntp"]["serverIp"] == "203.0.113.123"
        assert rolled["result"]["manual_rollback"] == {
            "at": rolled["result"]["manual_rollback"]["at"],
            "operator": "zsj", "verified": True, "mismatches": [],
        }
        with pytest.raises(ChangeConflict):
            await service.rollback(second["id"])  # 已经回滚过
        # 不同组的更新变更不拦截旧变更的回滚
        third = await service.apply_network_settings({"netflow": {"port": 9995}})
        assert third["status"] == "verified"
        assert (await service.rollback(first["id"]))["status"] == "rolled_back"
        assert fake.doc["ntp"]["serverIp"] == ""
        assert fake.doc["netflow"]["port"] == 9995
        assert audit_actions(store).count("change.rollback") == 2

    asyncio.run(scenario())


def test_noop_change_is_rejected_without_writing(tmp_path):
    fake = FakeNC()
    fake.doc["syslog"] = [{"serverIp": "1.1.1.1"}, {"serverIp": "2.2.2.2"}]
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeInvalid) as excinfo:
            # 与当前值完全相同（顺序也一样）：没有东西要改
            await service.apply_network_settings(
                {"syslog": [{"serverIp": "1.1.1.1"}, {"serverIp": "2.2.2.2"}]}
            )
        assert "无需下发" in excinfo.value.message
        assert fake.puts() == []
        assert store.load_changes() == []
        # 调换顺序是一次真实变更（列表是整体替换）
        record = await service.apply_network_settings(
            {"syslog": [{"serverIp": "2.2.2.2"}, {"serverIp": "1.1.1.1"}]}
        )
        assert record["status"] == "verified"
        assert [row["serverIp"] for row in fake.doc["syslog"]] == ["2.2.2.2", "1.1.1.1"]

    asyncio.run(scenario())


def test_list_group_clear_then_rollback_restores_entries(tmp_path):
    fake = FakeNC()
    fake.doc["syslog"] = [{"serverIp": "1.1.1.1"}, {"serverIp": "2.2.2.2"}]
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        record = await service.apply_network_settings({"syslog": []})
        assert record["status"] == "verified"
        # 清空用"空字符串条目"而不是空数组（空数组的语义未实测）
        assert fake.puts() == [{"syslog": [{"serverIp": ""}]}]
        assert fake.doc["syslog"] == [{"serverIp": ""}]
        assert (await service.rollback(record["id"]))["status"] == "rolled_back"
        assert fake.doc["syslog"] == [{"serverIp": "1.1.1.1"}, {"serverIp": "2.2.2.2"}]

    asyncio.run(scenario())


def test_unknown_list_semantics_fails_safe(tmp_path):
    fake = FakeNC()
    fake.list_mode = "append"  # 假设 NC 对列表是追加语义：删不掉旧条目
    fake.doc["syslog"] = [{"serverIp": "1.1.1.1"}]
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeFailed):
            await service.apply_network_settings({"syslog": [{"serverIp": "2.2.2.2"}]})
        record = store.load_changes()[0]
        # 回读发现不一致，回滚也恢复不了（追加语义下旧的没被替换掉）→ 明确标红
        assert record["status"] == "rollback_failed"
        assert "回滚后仍不一致" in record["result"]["history"][-1]["detail"]

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 门禁
# --------------------------------------------------------------------------- #
def test_agent_source_requires_opt_in(tmp_path):
    service, store, fake, notify = make_service(tmp_path)

    async def scenario():
        with pytest.raises(ChangeBlocked) as excinfo:
            await service.apply_network_settings(NTP, operator="agent", source="agent")
        assert excinfo.value.status == 403
        assert "AI 只能提议" in excinfo.value.message
        assert fake.calls == []  # 请求没有到达 NC
        assert store.load_changes() == []

    asyncio.run(scenario())
    allowed, store, fake, notify = make_service(
        tmp_path, name="allowed.db", agent_network_changes=True
    )
    assert allowed.settings.agent_network_changes is True
    record = asyncio.run(allowed.apply_network_settings(NTP, operator="agent", source="agent"))
    assert record["status"] == "verified"
    assert record["source"] == "agent"


def test_write_switch_and_driver_gate(tmp_path):
    locked, store, fake, notify = make_service(tmp_path, nc_write_enabled=False)

    async def locked_scenario():
        for call in (
            lambda: locked.apply_network_settings(NTP),
            lambda: locked.rollback(1),
            lambda: locked.onboard_device("10.0.0.1"),
        ):
            with pytest.raises(ChangeBlocked):
                await call()
        caps = await locked.capabilities()
        assert caps["available"] is False
        assert any("NC_WRITE_ENABLED" in reason for reason in caps["reasons"])

    asyncio.run(locked_scenario())

    class SimulatorLike:
        name = "simulator"

    unsupported = ChangeService(store, make_settings(tmp_path), SimulatorLike(), None)
    caps = asyncio.run(unsupported.capabilities())
    assert caps["available"] is False
    assert any("simulator" in reason for reason in caps["reasons"])
    with pytest.raises(ChangeUnavailable) as excinfo:
        asyncio.run(unsupported.apply_network_settings(NTP))
    assert excinfo.value.status == 503


def test_nc_unreachable_leaves_no_record(tmp_path):
    fake = FakeNC()
    fake.reachable = False
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeUnavailable):
            await service.apply_network_settings(NTP)
        assert store.load_changes() == []
        caps = await service.capabilities()
        assert caps["nc_reachable"] is False
        assert caps["available"] is False

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 设备纳管
# --------------------------------------------------------------------------- #
def test_onboard_device_lifecycle(tmp_path):
    fake = FakeNC()
    fake.devices.append(fake._managed("10.0.0.9", "SW-OLD"))
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        with pytest.raises(ChangeConflict):  # 已在清单里
            await service.onboard_device("10.0.0.9")
        with pytest.raises(ChangeInvalid):  # 不是 IP
            await service.onboard_device("not-an-ip")
        assert fake.calls[-1]["method"] == "GET"  # 预检失败：没有提交过 POST

        record = await service.onboard_device(
            "10.0.0.10", operator="zsj", wait_seconds=1, poll_interval=0.01
        )
        assert record["status"] == "verified"
        assert record["kind"] == "onboard_device"
        assert record["result"]["device"]["hostname"] == "NEW-10.0.0.10"
        assert record["result"]["discoveryId"] == "101"
        posts = [call for call in fake.calls if call["method"] == "POST"]
        assert posts[0]["body"] == {"ipAddress": "10.0.0.10", "globalCredentialId": "cred-1"}
        assert "change.onboard" in audit_actions(store)
        # 纳管成功的不允许经平台撤销（要去 NC 删设备）
        with pytest.raises(ChangeInvalid):
            await service.rollback(record["id"])

        # NC 受理但没在时限内完成 → unverified，保留 discoveryId
        fake.onboard_adds_device = False
        pending = await service.onboard_device("10.0.0.11", wait_seconds=0, poll_interval=0.01)
        assert pending["status"] == "unverified"
        assert pending["result"]["discoveryId"] == "102"
        assert len(fake.discovery) == 2
        # 撤销 = 删除发现记录；DELETE 必须带 Content-Type
        gone = await service.rollback(pending["id"], operator="zsj")
        assert gone["status"] == "rolled_back"
        assert len(fake.discovery) == 1
        delete_call = [call for call in fake.calls if call["method"] == "DELETE"][0]
        assert delete_call["headers"]["Content-Type"] == "application/json"

    asyncio.run(scenario())


def test_onboard_parses_wrapped_response_and_survives_delete_failure(tmp_path):
    fake = FakeNC()
    fake.wrap_discovery_response = True
    fake.onboard_adds_device = False
    fake.delete_discovery_fails = True
    service, store, fake, notify = make_service(tmp_path, fake=fake)

    async def scenario():
        pending = await service.onboard_device("10.0.0.12", wait_seconds=0, poll_interval=0.01)
        assert pending["status"] == "unverified"
        assert pending["result"]["discoveryId"] == "101"
        with pytest.raises(ChangeFailed) as excinfo:
            await service.rollback(pending["id"])
        assert "撤销纳管失败" in excinfo.value.message
        assert store.get_change(pending["id"])["status"] == "unverified"

    asyncio.run(scenario())


def test_onboard_rejected_by_nc_is_recorded_as_failed(tmp_path):
    fake = FakeNC()
    service, store, fake, notify = make_service(tmp_path, fake=fake)
    original = fake.admin_request

    async def patched(method, path, **kwargs):
        if method == "POST":
            raise ChangeUnavailable("NC 请求失败（POST /network-device）：HTTP 400")
        return await original(method, path, **kwargs)

    fake.admin_request = patched

    async def scenario():
        with pytest.raises(ChangeFailed) as excinfo:
            await service.onboard_device("10.0.0.13", wait_seconds=0, poll_interval=0.01)
        record = store.get_change(excinfo.value.change_id)
        assert record["status"] == "failed"
        assert len(fake.discovery) == 0

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# REST（TestClient；simulator 应用 + 把变更服务的数据源换成内存版 NC）
# --------------------------------------------------------------------------- #
def test_api_blocks_changes_when_datasource_cannot_write(tmp_path):
    settings = make_settings(tmp_path, driver="simulator", nc_write_enabled=True)
    app = create_app(settings)
    with TestClient(app) as client:
        caps = client.get("/api/changes/capabilities").json()
        assert caps["available"] is False
        assert caps["driver"] == "simulator"
        assert any("simulator" in reason for reason in caps["reasons"])
        kinds = {kind["kind"]: kind for kind in caps["kinds"]}
        assert set(kinds) == {"network_settings", "onboard_device", "qos_policy"}
        assert kinds["qos_policy"]["available"] is False

        resp = client.post(
            "/api/changes/settings", json={"patch": NTP}, headers={"X-Operator": "zsj"}
        )
        assert resp.status_code == 503
        audit = client.get("/api/audit", params={"action": "change.apply"}).json()["items"]
        assert audit[0]["result"] == "rejected"
        assert audit[0]["operator"] == "zsj"
        assert client.post("/api/changes/1/rollback").status_code == 503
        # 只读端点在 simulator 下照常工作
        assert client.get("/api/incidents").json()["count"] == 0
        assert client.get("/api/incidents/metrics").json()["mtta_minutes"] is None
        assert client.get("/api/maintenance-windows").json()["count"] == 0


def test_api_end_to_end_with_fake_nc(tmp_path):
    app = create_app(make_settings(tmp_path, driver="simulator"))
    with TestClient(app) as client:
        fake = FakeNC()
        app.state.changes.driver = fake
        assert client.get("/api/changes/capabilities").json()["available"] is True
        settings = client.get("/api/changes/settings").json()
        assert [group["id"] for group in settings["schema"]] == [
            "ntp", "syslog", "netflow", "dns", "aaa",
        ]

        resp = client.post("/api/changes/settings", json={"patch": NTP},
                           headers={"X-Operator": "zsj"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "verified"
        change_id = resp.json()["id"]
        assert client.get("/api/changes").json()["changes"][0]["id"] == change_id
        assert client.get("/api/changes/{}".format(change_id)).json()["id"] == change_id

        # AI 助手发起：默认 403，且留下 rejected 审计
        resp = client.post(
            "/api/changes/settings",
            json={"patch": {"ntp": {"serverIp": "203.0.113.124"}}},
            headers={"X-Operator": "agent"},
        )
        assert resp.status_code == 403
        assert "AI 助手" in resp.json()["detail"]
        # 非法参数：422，请求没有到 NC
        resp = client.post("/api/changes/settings",
                           json={"patch": {"ntp": {"serverIp": "999.9.9.9"}}})
        assert resp.status_code == 422
        assert len(fake.puts()) == 1

        resp = client.post("/api/changes/{}/rollback".format(change_id))
        assert resp.status_code == 200
        assert resp.json()["status"] == "rolled_back"
        assert client.get("/api/changes/404404").status_code == 404

        health = client.get("/api/health").json()
        assert health["ops"]["changes"]["applied"] == 1
        assert health["ops"]["changes"]["rolled_back"] == 1
        assert health["ops"]["write_enabled"] is True
        ops_audit = client.get("/api/audit", params={"limit": 50}).json()["items"]
        assert {row["action"] for row in ops_audit} >= {
            "change.apply", "change.verify", "change.rollback",
        }
