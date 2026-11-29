# -*- coding: utf-8 -*-
"""W9 静默生效测试：同源（dedup_key）告警在静默后 1 小时内复发不再发 Webhook 通知。

背景：用户静默的是"这类故障的通知"，而不是某一行告警。旧行恢复（cleared）后
新行重新 active 时，pipeline 必须查最近一次静默时间并在窗口内跳过通知——
否则"告警+恢复+复发"循环会把通知群继续刷屏。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import List

from app.config import Settings
from app.models import Alert
from app.pipeline import CollectorPipeline, SILENCE_ECHO_WINDOW_S
from app.notify import NotifyService
from app.store import Store
from tests.helpers import ScriptedDriver, make_host, make_result, run_async


def make_settings(url: str, tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        db_path=str(tmp_path / "silence.db"),
        driver="netcon",
        poll_interval=3600.0,
        simulate_metrics=False,
        log_level="WARNING",
        nc_timeout=0.5,
        alert_confirm_rounds=1,  # 考察静默窗口，不是防抖
        notify_enabled=True,
        notify_webhook_url=url,
        notify_webhook_type="generic",
        notify_min_severity="critical",
        notify_dedup_seconds=300.0,
        notify_timeout=2.0,
        notify_retry_delays=(0.01, 0.01),
        notify_ai_summary=False,  # 本文件用真实本地接收器、不 mock Agent；AI 摘要见 test_notify_ai_summary.py
        notify_on_recovery=False,  # 只考察故障通知，排除恢复通知干扰计数
    )
    defaults.update(overrides)
    return Settings(**defaults)


# --------------------------------------------------------------------------- #
# Store 层：last_silenced_at
# --------------------------------------------------------------------------- #
class TestLastSilencedAt:
    def test_unknown_key_returns_none(self, tmp_path):
        store = Store(str(tmp_path / "s.db"))
        store.init_db()
        assert store.last_silenced_at("host_down:h9") is None

    def test_silence_then_resolve_still_visible(self, tmp_path):
        """静默过的行后来恢复（cleared）也要能查到——复发发生在恢复之后。"""
        store = Store(str(tmp_path / "s.db"))
        store.init_db()
        alert = Alert(
            alert_type="host_down",
            severity="critical",
            title="主机离线",
            dedup_key="host_down:h1",
            observed_at=time.time(),
            created_at=time.time(),
        )
        store.save_alert_events([alert])
        row = store.active_alert("host_down:h1")
        store.silence_alert(row["id"])

        stamp = store.last_silenced_at("host_down:h1")
        assert stamp is not None
        assert abs(stamp - time.time()) < 5

        # 恢复后（该行 state=cleared）最近静默时间仍可查
        store.resolve_alert("host_down:h1", observed_at=time.time(), reason="恢复")
        assert store.last_silenced_at("host_down:h1") == stamp

    def test_different_key_isolated(self, tmp_path):
        store = Store(str(tmp_path / "s.db"))
        store.init_db()
        alert = Alert(
            alert_type="host_down",
            severity="critical",
            title="主机离线",
            dedup_key="host_down:h1",
            observed_at=time.time(),
            created_at=time.time(),
        )
        store.save_alert_events([alert])
        row = store.active_alert("host_down:h1")
        store.silence_alert(row["id"])
        assert store.last_silenced_at("host_down:h2") is None


# --------------------------------------------------------------------------- #
# Pipeline 层：静默窗口判定
# --------------------------------------------------------------------------- #
class TestRecentlySilenced:
    def _pipeline(self, tmp_path) -> CollectorPipeline:
        from tests.helpers import make_result

        settings = make_settings("http://127.0.0.1:1", tmp_path, notify_enabled=False)
        store = Store(settings.db_path)
        store.init_db()
        return CollectorPipeline(
            settings=settings,
            store=store,
            driver=ScriptedDriver([make_result()]),
            metrics_driver=None,
        )

    def test_within_window(self, tmp_path):
        pipeline = self._pipeline(tmp_path)
        alert = Alert(
            alert_type="host_down",
            severity="critical",
            title="主机离线",
            dedup_key="host_down:h1",
            observed_at=time.time(),
            created_at=time.time(),
        )
        pipeline.store.save_alert_events([alert])
        row = pipeline.store.active_alert("host_down:h1")
        pipeline.store.silence_alert(row["id"])
        assert pipeline._recently_silenced("host_down:h1") is True

    def test_beyond_window(self, tmp_path):
        pipeline = self._pipeline(tmp_path)
        alert = Alert(
            alert_type="host_down",
            severity="critical",
            title="主机离线",
            dedup_key="host_down:h1",
            observed_at=time.time(),
            created_at=time.time(),
        )
        pipeline.store.save_alert_events([alert])
        row = pipeline.store.active_alert("host_down:h1")
        # 静默发生在窗口之外（2 小时前）
        pipeline.store.silence_alert(row["id"], silenced_at=time.time() - 7200)
        assert pipeline._recently_silenced("host_down:h1") is False
        assert SILENCE_ECHO_WINDOW_S == 3600

    def test_never_silenced(self, tmp_path):
        pipeline = self._pipeline(tmp_path)
        assert pipeline._recently_silenced("host_down:nobody") is False


# --------------------------------------------------------------------------- #
# 端到端：静默后同源复发不发通知
# --------------------------------------------------------------------------- #
class TestSilenceEchoIntegration:
    def test_recurrence_within_window_not_notified(self, tmp_path):
        from tests.test_notify import receiver

        with receiver() as server:
            settings = make_settings(server.url, tmp_path)
            store = Store(settings.db_path)
            store.init_db()
            healthy = make_result(
                hosts=[make_host("h1", hostname="PC-1", ping_status="SUCCESS")]
            )
            fault = make_result(
                hosts=[make_host("h1", hostname="PC-1", ping_status="FAILURE")]
            )
            # healthy → fault(发通知) → healthy(恢复) → fault(复发：静默窗口内，不发)
            driver = ScriptedDriver([healthy, fault, healthy, fault])

            async def scenario():
                service = NotifyService(settings)
                await service.start()
                pipeline = CollectorPipeline(
                    settings=settings,
                    store=store,
                    driver=driver,
                    metrics_driver=None,
                    notify=service,
                )
                try:
                    await pipeline.poll_once()  # 基线：健康
                    await pipeline.poll_once()  # 故障 → 通知 1
                    await service._queue.join()

                    # 用户静默该告警
                    row = store.active_alert("host_down:h1")
                    assert row is not None
                    assert store.silence_alert(row["id"]) is not None

                    await pipeline.poll_once()  # 恢复（notify_on_recovery=False 不发）
                    await pipeline.poll_once()  # 复发 → 静默窗口内，跳过通知
                    await service._queue.join()
                    return service.status()
                finally:
                    await service.stop()

            status = run_async(scenario())
            assert status["sent_count"] == 1, status
            assert len(server.requests) == 1

    def test_recurrence_beyond_window_notified(self, tmp_path):
        """窗口外复发照常通知——静默不是永久屏蔽。"""
        from tests.test_notify import receiver

        with receiver() as server:
            # 关掉 notify 层自身的 5 分钟去重，避免与静默窗口互相干扰计数
            settings = make_settings(server.url, tmp_path, notify_dedup_seconds=0.0)
            store = Store(settings.db_path)
            store.init_db()
            healthy = make_result(
                hosts=[make_host("h1", hostname="PC-1", ping_status="SUCCESS")]
            )
            fault = make_result(
                hosts=[make_host("h1", hostname="PC-1", ping_status="FAILURE")]
            )
            driver = ScriptedDriver([healthy, fault, healthy, fault])

            async def scenario():
                service = NotifyService(settings)
                await service.start()
                pipeline = CollectorPipeline(
                    settings=settings,
                    store=store,
                    driver=driver,
                    metrics_driver=None,
                    notify=service,
                )
                try:
                    await pipeline.poll_once()
                    await pipeline.poll_once()  # 通知 1
                    await service._queue.join()

                    # 静默发生在 2 小时前（窗口外）
                    row = store.active_alert("host_down:h1")
                    store.silence_alert(row["id"], silenced_at=time.time() - 7200)

                    await pipeline.poll_once()  # 恢复
                    await pipeline.poll_once()  # 复发 → 窗口外，照常通知
                    await service._queue.join()
                    return service.status()
                finally:
                    await service.stop()

            status = run_async(scenario())
            assert status["sent_count"] == 2, status
            assert len(server.requests) == 2
