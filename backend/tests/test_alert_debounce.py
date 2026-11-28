# -*- coding: utf-8 -*-
"""告警防抖与失效告警清除：pipeline 级用例（ScriptedDriver，完全离线）。

背景（2026-11-26，campus-v2 实测）：NC 会偶发单轮超时和 Unreachable，而规则是“观测到
一次即告警”。当晚重启后产生的 181 条告警全部在 30 秒内自愈，却发出了约 200 张飞书卡片；
旧拓扑遗留的 15 条告警因为目标设备已不存在，既等不到恢复也不能删，永远挂在 active 里。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

from app.collectors.base import CollectResult
from app.config import Settings
from app.models import Alert
from app.pipeline import CollectorPipeline
from app.store import Store
from tests.helpers import (
    ScriptedDriver,
    make_device,
    make_host,
    make_issue,
    make_link,
    make_result,
    run_async,
)


def host_round(ping_status: str = "SUCCESS"):
    return make_result(hosts=[make_host("h1", hostname="PC-JX1", ping_status=ping_status)])


def hosts_blind():
    """/host 端点失败：host_down 规则本轮跳过，无法判断。"""
    return make_result(hosts=[], errors={"hosts": "timeout"})


def nc_down():
    """NC 整体无响应的一轮（如 PT 重启）。"""
    return CollectResult.unavailable("netcon", "模拟 NC 无响应")


def two_devices():
    return make_result(devices=[make_device("d1"), make_device("d2", hostname="SW-2")])


def one_device():
    return make_result(devices=[make_device("d1")])


def make_pipeline(tmp_path, results, **overrides):
    settings = Settings(
        db_path=str(tmp_path / "campus.db"),
        driver="netcon",
        poll_interval=3600.0,
        simulate_metrics=False,
        **overrides,
    )
    store = Store(settings.db_path)
    store.init_db()
    messages: List[Dict[str, Any]] = []

    async def broadcast(message: Dict[str, Any]) -> None:
        messages.append(message)

    notified: List[Tuple[str, str]] = []

    class NotifyRecorder:
        """NotifyService 的最小替身：只记下入队的告警与恢复，不联网。"""

        def enqueue(self, alert: Alert) -> bool:
            notified.append(("alert", alert.dedup_key))
            return True

        def notify_recoveries(self, rows: List[Dict[str, Any]]) -> int:
            notified.extend(("recovery", row["dedup_key"]) for row in rows)
            return len(rows)

    pipeline = CollectorPipeline(
        settings=settings,
        store=store,
        driver=ScriptedDriver(results),
        broadcast=broadcast,
        notify=NotifyRecorder(),  # type: ignore[arg-type]
    )
    return pipeline, store, messages, notified


def poll(pipeline: CollectorPipeline, rounds: int = 1) -> None:
    async def scenario():
        for _ in range(rounds):
            await pipeline.poll_once()

    run_async(scenario())


def states(store: Store) -> List[str]:
    """active/cleared 告警的状态（忽略一次性 info 事件）。"""
    return [row["state"] for row in store.load_alerts(limit=100) if row["state"] != "info"]


def alert_frames(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [message["data"] for message in messages if message["type"] == "alert"]


def seed_active(store: Store, **fields: Any) -> None:
    store.save_alert_events([Alert(state="active", **fields)])


# --------------------------------------------------------------------------- #
# 防抖
# --------------------------------------------------------------------------- #
class TestAlertDebounce:
    def test_flap_shorter_than_confirm_rounds_never_alerts(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [
                host_round(),
                host_round("FAILURE"),
                host_round(),
                host_round("FAILURE"),
                host_round("FAILURE"),  # 连续 2 轮，还差 1 轮
                host_round(),
            ],
        )
        poll(pipeline, 6)
        assert states(store) == []  # 既没有告警，也没有随之而来的“恢复”
        assert alert_frames(messages) == []
        assert [m for m in messages if m["type"] == "alerts_cleared"] == []
        assert notified == []

    def test_persistent_fault_alerts_on_third_round_and_recovers_once(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [
                host_round(),
                host_round("FAILURE"),
                host_round("FAILURE"),
                host_round("FAILURE"),  # 连续第 3 轮 → 告警
                host_round(),  # 恢复
            ],
        )
        seen, observed = [], []
        for _ in range(5):
            poll(pipeline)
            seen.append(states(store))
            observed.append(pipeline.state.captured_at)
        assert seen == [[], [], [], ["active"], ["cleared"]]

        frames = alert_frames(messages)
        assert [(item["alert_type"], item["dedup_key"]) for item in frames] == [
            ("host_down", "host_down:h1")
        ]
        # 告警时间取确认轮的观测时间，而不是候选第一次出现的时间
        assert frames[0]["created_at"] == observed[3]
        assert frames[0]["created_at"] > observed[1]

        cleared = [m for m in messages if m["type"] == "alerts_cleared"]
        assert len(cleared) == 1 and cleared[0]["data"]["count"] == 1
        assert notified == [("alert", "host_down:h1"), ("recovery", "host_down:h1")]
        row = store.load_alerts(limit=10)[0]
        assert row["state"] == "cleared" and "FAILURE -> SUCCESS" in row["clear_reason"]

    def test_endpoint_failure_round_keeps_pending_count(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [
                host_round(),
                host_round("FAILURE"),
                hosts_blind(),  # /host 失败：本轮不计也不清零
                host_round("FAILURE"),
                host_round("FAILURE"),
            ],
        )
        pending = []
        for _ in range(5):
            poll(pipeline)
            pending.append(pipeline.status()["detection"]["pending_confirm"])
        assert pending == [0, 1, 1, 1, 0]
        assert states(store) == ["active"]
        assert notified == [("alert", "host_down:h1")]

    def test_vanished_device_alerts_on_third_round_of_absence(self, tmp_path):
        """“设备从采集结果消失”只在变化的那一轮产生候选，之后按目标仍不存在累计。"""
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [two_devices(), one_device()]
        )
        seen = []
        for _ in range(4):
            poll(pipeline)
            seen.append(states(store))
        assert seen == [[], [], [], ["active"]]
        frames = alert_frames(messages)
        assert [(item["alert_type"], item["dedup_key"]) for item in frames] == [
            ("device_offline", "device_offline:d2")
        ]
        assert notified == [("alert", "device_offline:d2")]

    def test_vanished_device_returning_resets_candidate(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [two_devices(), one_device(), two_devices()]
        )
        poll(pipeline, 4)
        assert states(store) == []  # 没有 device_offline
        assert notified == []
        # 只有设备重新上线的一次性 info 事件（info 不防抖）
        assert [(item["alert_type"], item["state"]) for item in alert_frames(messages)] == [
            ("device_online", "info")
        ]

    def test_flapping_nc_issue_never_alerts(self, tmp_path):
        issue = make_issue("i-1", issue_source="PC-JX1")
        clean = make_result(hosts=[make_host("h1", hostname="PC-JX1")])
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [
                clean,
                make_result(issues=[issue]),
                clean,
                make_result(issues=[issue]),
                clean,
            ],
        )
        poll(pipeline, 5)
        assert states(store) == []
        assert notified == []

    def test_baseline_round_records_existing_fault_immediately(self, tmp_path):
        """沿用首轮约定：重启时已存在的故障立即入库（静默），不用再等 3 轮。"""
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [host_round("FAILURE")]
        )
        poll(pipeline, 2)
        assert states(store) == ["active"]
        assert alert_frames(messages) == []  # 基线轮不广播；第二轮去重
        assert notified == []

    def test_status_exposes_confirm_settings(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(tmp_path, [host_round()])
        detection = pipeline.status()["detection"]
        assert detection["confirm_rounds"] == 3
        assert detection["pending_confirm"] == 0

    def test_settings_env_overrides(self, monkeypatch):
        monkeypatch.delenv("ALERT_CONFIRM_ROUNDS", raising=False)
        monkeypatch.delenv("ORPHAN_CONFIRM_ROUNDS", raising=False)
        monkeypatch.delenv("RECOVERY_GRACE_ROUNDS", raising=False)
        monkeypatch.delenv("RECOVERY_OUTAGE_ROUNDS", raising=False)
        defaults = Settings.from_env()
        assert defaults.alert_confirm_rounds == 3
        assert defaults.orphan_confirm_rounds == 12
        assert defaults.recovery_grace_rounds == 12
        assert defaults.recovery_outage_rounds == 6

        monkeypatch.setenv("ALERT_CONFIRM_ROUNDS", "1")
        monkeypatch.setenv("ORPHAN_CONFIRM_ROUNDS", "0")
        monkeypatch.setenv("RECOVERY_GRACE_ROUNDS", "20")
        monkeypatch.setenv("RECOVERY_OUTAGE_ROUNDS", "3")
        custom = Settings.from_env()
        assert custom.alert_confirm_rounds == 1
        assert custom.orphan_confirm_rounds == 0
        assert custom.recovery_grace_rounds == 20
        assert custom.recovery_outage_rounds == 3


# --------------------------------------------------------------------------- #
# 失效告警清除（目标已不存在）
# --------------------------------------------------------------------------- #
class TestOrphanAlertCleanup:
    def test_alert_cleared_once_target_stays_gone_without_recovery_card(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [one_device()], orphan_confirm_rounds=3
        )
        seed_active(
            store,
            alert_type="device_unreachable",
            severity="critical",
            title="设备不可达：SW-OLD",
            dedup_key="device_unreachable:d-old",
            device_id="d-old",
        )
        seen = []
        for _ in range(4):
            poll(pipeline)
            seen.append(states(store))
        # 基线轮计 1，第 2 轮计 2，第 3 轮满 3 → 清除
        assert seen == [["active"], ["active"], ["cleared"], ["cleared"]]

        row = store.load_alerts(limit=10)[0]
        assert row["state"] == "cleared"
        assert "连续 3 轮未出现" in row["clear_reason"]
        assert notified == []  # 目标已不存在，不算“恢复”：不发恢复卡片

        cleared = [m for m in messages if m["type"] == "alerts_cleared"]
        assert len(cleared) == 1
        item = cleared[0]["data"]["items"][0]
        assert item["dedup_key"] == "device_unreachable:d-old"
        assert item["target_gone"] is True
        assert "已失效" in item["title"]

    def test_failed_endpoint_rounds_are_not_counted_and_return_resets(self, tmp_path):
        no_link = make_result(links=[])
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [
                no_link,  # 基线轮：计数 1
                make_result(links=[]),  # 计数 2
                make_result(links=[], errors={"topology": "timeout"}),  # 端点失败：不计
                make_result(links=[make_link("L1", status="down")]),  # 链路回来：清零
                make_result(links=[]),  # 计数 1
                make_result(links=[]),  # 计数 2
                make_result(links=[]),  # 计数 3 → 清除
            ],
            orphan_confirm_rounds=3,
        )
        seed_active(
            store,
            alert_type="link_down",
            severity="warning",
            title="链路故障：d1 <-> d2",
            dedup_key="link_down:L1",
            link_id="L1",
        )
        seen = []
        for _ in range(7):
            poll(pipeline)
            seen.append(states(store))
        assert seen == [["active"]] * 6 + [["cleared"]]
        assert notified == []

    def test_normal_recovery_wins_when_target_is_back(self, tmp_path):
        """目标回来且正常：走正常恢复并发恢复卡片，不会被当成失效。"""
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [one_device(), one_device(), two_devices()], orphan_confirm_rounds=3
        )
        seed_active(
            store,
            alert_type="device_unreachable",
            severity="critical",
            title="设备不可达：SW-2",
            dedup_key="device_unreachable:d2",
            device_id="d2",
        )
        seen = []
        for _ in range(3):
            poll(pipeline)
            seen.append(states(store))
        assert seen == [["active"], ["active"], ["cleared"]]
        assert notified == [("recovery", "device_unreachable:d2")]
        row = store.load_alerts(limit=10)[0]
        assert "恢复" in row["clear_reason"] and "失效" not in row["clear_reason"]

    def test_cleanup_can_be_disabled(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path, [one_device()], orphan_confirm_rounds=0
        )
        seed_active(
            store,
            alert_type="device_offline",
            severity="critical",
            title="设备离线：SW-OLD",
            dedup_key="device_offline:d-old",
            device_id="d-old",
        )
        poll(pipeline, 5)
        assert states(store) == ["active"]


# --------------------------------------------------------------------------- #
# 采集中断后恢复的宽限期
# --------------------------------------------------------------------------- #
class TestRecoveryGrace:
    """NC 重启后会把还在引导的设备报成 Unreachable，不该立刻变成一批告警。"""

    def _pipeline(self, tmp_path, results):
        # 宽限 5 轮、连续失败 2 轮即算采集中断（默认值是 12 / 6，这里调小好数轮次）
        return make_pipeline(
            tmp_path, results, recovery_grace_rounds=5, recovery_outage_rounds=2
        )

    def test_boot_time_fault_after_outage_never_alerts(self, tmp_path):
        pipeline, store, messages, notified = self._pipeline(
            tmp_path,
            [
                host_round(),
                nc_down(),
                nc_down(),
                host_round("FAILURE"),
                host_round("FAILURE"),
                host_round("FAILURE"),  # 3 轮后设备引导完成；不到 5 轮
                host_round(),
            ],
        )
        poll(pipeline, 7)
        assert states(store) == []
        assert notified == []

    def test_real_fault_after_outage_alerts_after_grace_rounds(self, tmp_path):
        pipeline, store, messages, notified = self._pipeline(
            tmp_path,
            [host_round(), nc_down(), nc_down()] + [host_round("FAILURE")] * 5,
        )
        seen = []
        for _ in range(8):
            poll(pipeline)
            seen.append(states(store))
        # 第 4 轮恢复（平时 3 轮就该告警），故障持续到第 8 轮满 5 轮才放行
        assert seen == [[]] * 7 + [["active"]]
        assert notified == [("alert", "host_down:h1")]

    def test_short_outage_keeps_normal_confirm_rounds(self, tmp_path):
        pipeline, store, messages, notified = self._pipeline(
            tmp_path, [host_round(), nc_down()] + [host_round("FAILURE")] * 3
        )
        seen = []
        for _ in range(5):
            poll(pipeline)
            seen.append(states(store))
        # 只中断 1 轮，不算采集中断：仍按 3 轮确认
        assert seen == [[], [], [], [], ["active"]]

    def test_fault_first_seen_late_in_grace_waits_its_full_rounds(self, tmp_path):
        pipeline, store, messages, notified = self._pipeline(
            tmp_path,
            [host_round(), nc_down(), nc_down()] + [host_round()] * 3 + [host_round("FAILURE")] * 3,
        )
        # 第 8 轮是宽限期的最后一轮，故障从这一轮开始：门槛按出现时的 5 轮定，
        # 宽限期结束后不会因为“已满 3 轮”而提前告警
        poll(pipeline, 10)
        assert states(store) == []
        poll(pipeline, 2)  # 第 12 轮满 5 轮
        assert states(store) == ["active"]
        assert notified == [("alert", "host_down:h1")]

    def test_grace_can_be_disabled(self, tmp_path):
        pipeline, store, messages, notified = make_pipeline(
            tmp_path,
            [host_round(), nc_down(), nc_down()] + [host_round("FAILURE")] * 3,
            recovery_grace_rounds=0,
            recovery_outage_rounds=2,
        )
        poll(pipeline, 6)
        assert states(store) == ["active"]  # 仍按 3 轮确认

    def test_status_reports_grace_rounds_left(self, tmp_path):
        pipeline, store, messages, notified = self._pipeline(
            tmp_path, [host_round(), nc_down(), nc_down(), host_round()]
        )
        left = []
        for _ in range(5):
            poll(pipeline)
            left.append(pipeline.status()["detection"]["recovery_grace_rounds_left"])
        # 第 4 轮恢复：宽限从 5 开始，每成功一轮减 1
        assert left == [0, 0, 0, 4, 3]
