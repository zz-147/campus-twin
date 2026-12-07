# -*- coding: utf-8 -*-
"""W9-3 审计接口 + schema v3→v4 迁移测试（离线）。

另含：审计日志页用到的筛选 / 分页 / 导出，被门禁拒绝的写请求留痕，
手动巡检与测试通知留痕，以及"动作名字面量都已登记"的源码检查。
"""
from __future__ import annotations

import csv
import dataclasses
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from app import audit as audit_module
from app.config import Settings
from app.main import create_app
from app.models import Alert
from app.pipeline import iso_time
from app.scene import SceneService
from app.store import SCHEMA_VERSION, Store


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "audit.db"),
        driver="simulator",
        poll_interval=3600.0,
        simulate_metrics=False,
        log_level="WARNING",
        nc_timeout=0.5,
    )


class TestAuditApi:
    def test_audit_records_format_and_filters(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            # 1) 场景写操作（Agent）
            client.post(
                "/api/scene/buildings",
                json={"name": "审计楼"},
                headers={"X-Operator": "agent"},
            )
            # 2) 告警软删除（默认 web-ui）
            store = app.state.store
            store.save_alert_events(
                [
                    Alert(
                        alert_type="host_down",
                        severity="critical",
                        title="审计测试告警",
                        dedup_key="host_down:audit-1",
                        state="cleared",
                    ),
                    Alert(
                        alert_type="host_down",
                        severity="critical",
                        title="活跃告警",
                        dedup_key="host_down:audit-active",
                        state="active",
                    ),
                ]
            )
            rows = {
                row["dedup_key"]: row["id"]
                for row in store.load_alerts(limit=10, state="all", include_deleted=True)
            }
            assert (
                client.delete("/api/alerts/{}".format(rows["host_down:audit-1"])).status_code
                == 200
            )
            # 3) 被拒绝的写操作（active 不可删）也要审计
            assert (
                client.delete("/api/alerts/{}".format(rows["host_down:audit-active"])).status_code
                == 409
            )

            audit = client.get("/api/audit", params={"limit": 50}).json()
            assert audit["count"] >= 3
            first = audit["items"][0]
            for field in (
                "id",
                "created_at",
                "created_at_iso",
                "operator",
                "action",
                "target",
                "detail",
                "result",
            ):
                assert field in first
            # 时间倒序
            timestamps = [item["created_at"] for item in audit["items"]]
            assert timestamps == sorted(timestamps, reverse=True)

            # action 过滤
            deletes = client.get(
                "/api/audit", params={"action": "alert.delete", "limit": 10}
            ).json()
            assert deletes["count"] == 2
            results = {item["result"] for item in deletes["items"]}
            assert "ok" in results
            assert any(result.startswith("rejected") for result in results)
            # operator 过滤
            agent_items = client.get(
                "/api/audit", params={"operator": "agent", "limit": 10}
            ).json()
            assert agent_items["count"] == 1
            assert agent_items["items"][0]["action"] == "scene.building.add"
            # limit 生效
            limited = client.get("/api/audit", params={"limit": 2}).json()
            assert limited["count"] == 2

    def test_audit_alias_endpoint(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            client.post("/api/scene/reset", headers={"X-Operator": "agent"})
            alias = client.get("/api/alerts/audit").json()
            assert alias["count"] == 1
            assert alias["items"][0]["action"] == "scene.reset"

    def test_scene_mutations_audited_by_default_operator(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            client.post("/api/scene/buildings", json={"name": "默认操作人楼"})
            audit = client.get("/api/audit", params={"action": "scene.building.add"}).json()
            assert audit["items"][0]["operator"] == "web-ui"


class TestMigrationV3ToV4:
    def _create_v3_database(self, db_path: str) -> None:
        """造一个 v3 形态的库：alerts 有 W3 字段但无 deleted_at/status/silenced_at。"""
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta(key, value) VALUES('schema_version', '3');
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_type TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL,
                detail TEXT, dedup_key TEXT, device_id TEXT, link_id TEXT, issue_id TEXT,
                created_at REAL NOT NULL, source TEXT,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                observed_at REAL, source_ts TEXT,
                state TEXT NOT NULL DEFAULT 'active',
                resolved_at REAL, clear_reason TEXT,
                stale_source INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO alerts(alert_type, severity, title, dedup_key, created_at, observed_at,
                               source, state, resolved_at)
            VALUES('device_unreachable', 'critical', '旧告警', 'device_unreachable:old',
                   1793340000.0, 1793340000.0, 'netcon', 'cleared', 1793340100.0);
            """
        )
        conn.commit()
        conn.close()

    def test_v3_to_v4_migration_preserves_alerts_and_seeds_scene(self, tmp_path):
        db_path = str(tmp_path / "v3.db")
        self._create_v3_database(db_path)
        store = Store(db_path)
        store.init_db()

        # 版本升级 + 旧告警保留（新字段默认值正确）
        rows = store.load_alerts(limit=10, state="all", include_deleted=True)
        assert len(rows) == 1
        assert rows[0]["title"] == "旧告警"
        assert rows[0]["state"] == "cleared"
        assert rows[0]["deleted_at"] is None
        assert rows[0]["status"] == "open"
        assert rows[0]["silenced_at"] is None
        meta = store.stats()["meta"]
        assert meta.get("schema_version") == str(SCHEMA_VERSION)
        assert SCHEMA_VERSION == 11

        # v5 新增的三张运维表也一并建好（变更记录 / 故障单 / 维护窗口）
        stats = store.stats()
        assert stats["change_rows"] == 0
        assert stats["open_incident_rows"] == 0
        assert store.load_changes() == []
        assert store.load_incidents() == []
        assert store.load_windows() == []

        # scene_config / audit_log 新表存在（scene 首次访问自动 seed 4 楼栋/12 设备）
        assert store.scene_version() == 0
        scene = SceneService(store).get_scene()
        assert len(scene["buildings"]) == 4
        assert sum(len(b["devices"]) for b in scene["buildings"]) == 12
        assert store.scene_version() == 1
        assert store.load_audit() == []

        # 迁移后新字段可正常写入（软删/静默/审计）
        store.add_audit("agent", "migration.check", "db", "ok")
        assert len(store.load_audit()) == 1


class TestMigrationV5ToV6:
    def test_v5_to_v6_backfills_incident_clock_from_opened_at(self, tmp_path):
        """v5 形态的库：故障单表没有 clock_at 列，且有一张未结的单。"""
        db_path = str(tmp_path / "v5.db")
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta(key, value) VALUES('schema_version', '5');
            INSERT INTO meta(key, value) VALUES('last_snapshot_at', '1793340000');
            CREATE TABLE incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT, title TEXT NOT NULL, severity TEXT NOT NULL,
                status TEXT NOT NULL, alert_type TEXT, device_id TEXT,
                opened_at REAL NOT NULL, acknowledged_at REAL, resolved_at REAL,
                closed_at REAL, assignee TEXT, sla_minutes INTEGER,
                escalation_level INTEGER NOT NULL DEFAULT 0, escalated_at REAL,
                sla_breached_at REAL, resolution TEXT, timeline TEXT NOT NULL
            );
            INSERT INTO incidents(dedup_key, title, severity, status, opened_at, sla_minutes, timeline)
            VALUES('host_down:old', '旧故障单', 'critical', 'open', 1793340000.0, 60, '[]');
            """
        )
        conn.commit()
        conn.close()

        store = Store(db_path)
        store.init_db()
        row = store.load_incidents()[0]
        # 计时起点回填为建单时刻：存量故障单升级后不会被追溯判超时
        assert row["clock_at"] == 1793340000.0 == row["opened_at"]
        assert row["status"] == "open"
        assert store.stats()["meta"].get("schema_version") == str(SCHEMA_VERSION)
        # 最近一次入库时刻能读出来（给重启后判断采集中断用）
        assert store.last_snapshot_at() == 1793340000.0
        assert store.update_incident(row["id"], clock_at=1793340060.0)["clock_at"] == 1793340060.0


def test_schema_version_constant():
    assert SCHEMA_VERSION == 11


class TestMigrationV6ToV7:
    def test_v6_to_v7_adds_postmortem_column_without_touching_old_rows(self, tmp_path):
        """v6 形态的库：故障单表有 clock_at、没有 postmortem 列。"""
        db_path = str(tmp_path / "v6.db")
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta(key, value) VALUES('schema_version', '6');
            CREATE TABLE incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT, title TEXT NOT NULL, severity TEXT NOT NULL,
                status TEXT NOT NULL, alert_type TEXT, device_id TEXT,
                opened_at REAL NOT NULL, clock_at REAL, acknowledged_at REAL,
                resolved_at REAL, closed_at REAL, assignee TEXT, sla_minutes INTEGER,
                escalation_level INTEGER NOT NULL DEFAULT 0, escalated_at REAL,
                sla_breached_at REAL, resolution TEXT, timeline TEXT NOT NULL
            );
            INSERT INTO incidents(dedup_key, title, severity, status, opened_at, clock_at, resolved_at, timeline)
            VALUES('host_down:old', '旧故障单', 'critical', 'resolved',
                   1793340000.0, 1793340000.0, 1793340100.0, '[]');
            """
        )
        conn.commit()
        conn.close()

        store = Store(db_path)
        store.init_db()
        row = store.load_incidents()[0]
        assert row["postmortem"] is None  # 老单没有复盘
        assert row["clock_at"] == 1793340000.0
        saved = store.update_incident(row["id"], postmortem={"category": "network", "action_items": []})
        assert saved["postmortem"] == {"category": "network", "action_items": []}
        assert store.get_incident(row["id"])["postmortem"]["category"] == "network"


def test_last_snapshot_at_is_none_on_fresh_database(tmp_path):
    store = Store(str(tmp_path / "fresh.db"))
    store.init_db()
    assert store.last_snapshot_at() is None


# --------------------------------------------------------------------------- #
# 审计日志页：筛选 / 分页 / 导出 / 被拒请求留痕
# --------------------------------------------------------------------------- #
AUDIT_BASE = 1_793_340_000.0
# (相对 AUDIT_BASE 的秒数, operator, action, target, detail, result)
AUDIT_SEED = [
    (0, "web-ui", "incident.ack", "incident:1", {"note": "去看机房"}, "ok"),
    (60, "web-ui", "incident.resolve", "incident:1", {"note": "换了网线 100%_ok"}, "ok"),
    (120, "agent", "change.apply", "nc:network-wide-setting", {"ntp": "203.0.113.123"}, "rejected"),
    (180, "system", "incident.open", "incident:2", {"title": "主机离线"}, "ok"),
    (240, "web-ui", "scene.building.add", "scene", {"name": "审计楼"}, "ok"),
    (300, "anonymous", "access.denied", "POST /api/scene/reset",
     {"origin": "https://evil.example", "reason": "origin_not_allowed"}, "rejected"),
]


def _seed_audit(app: Any) -> None:
    """写一批时间确定的审计记录（直接写库，测试里不用等时间过去）。"""
    conn = sqlite3.connect(app.state.store.db_path)
    for offset, operator, action, target, detail, result in AUDIT_SEED:
        conn.execute(
            "INSERT INTO audit_log(created_at, operator, action, target, detail, result) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (AUDIT_BASE + offset, operator, action, target,
             json.dumps(detail, ensure_ascii=False, sort_keys=True), result),
        )
    conn.commit()
    conn.close()


def _actions(listing: Dict[str, Any]) -> List[str]:
    return [row["action"] for row in listing["items"]]


class TestAuditQuery:
    def test_filters_pagination_and_facets(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            _seed_audit(app)

            # 时间倒序 + 分页：total 是符合条件的总数，不是本页条数
            first = client.get("/api/audit", params={"limit": 2}).json()
            assert first["total"] == len(AUDIT_SEED)
            assert _actions(first) == ["access.denied", "scene.building.add"]
            assert first["items"][0]["operator_label"] == "匿名请求"
            assert first["items"][0]["result_label"] == "被拒"
            assert first["items"][0]["created_at_iso"] == iso_time(AUDIT_BASE + 300)
            assert _actions(client.get("/api/audit", params={"limit": 2, "offset": 2}).json()) == [
                "incident.open", "change.apply",
            ]
            assert client.get("/api/audit", params={"offset": 99}).json()["items"] == []

            # 动作族
            family = client.get("/api/audit", params={"family": "incident"}).json()
            assert _actions(family) == ["incident.open", "incident.resolve", "incident.ack"]
            assert {row["family"] for row in family["items"]} == {"incident"}
            assert [item["key"] for item in family["families"]] == [
                "alert", "incident", "change", "maintenance", "scene", "notify", "auth", "access",
            ]

            # 操作人 + 结果
            ok_web = client.get("/api/audit", params={"operator": "web-ui", "result": "ok"}).json()
            assert _actions(ok_web) == ["scene.building.add", "incident.resolve", "incident.ack"]

            # 时间范围（两端都含）
            timed = client.get(
                "/api/audit", params={"since": AUDIT_BASE + 60, "until": AUDIT_BASE + 180}
            ).json()
            assert _actions(timed) == ["incident.open", "change.apply", "incident.resolve"]

            # 关键字：对象 / 详情子串匹配；% 和 _ 按字面匹配，不当通配符
            assert _actions(client.get("/api/audit", params={"q": "100%_ok"}).json()) == [
                "incident.resolve",
            ]
            assert _actions(client.get("/api/audit", params={"q": "evil.example"}).json()) == [
                "access.denied",
            ]
            assert client.get("/api/audit", params={"q": "___"}).json()["items"] == []

            # facets 只按时间 / 关键字收窄，不受动作 / 操作人 / 结果筛选影响
            narrow = client.get("/api/audit", params={"operator": "system"}).json()
            assert narrow["total"] == 1
            assert narrow["facets"]["total"] == len(AUDIT_SEED)
            assert narrow["facets"]["results"] == {"ok": 4, "rejected": 2}
            # 条数多的在前，一样多的按名字排
            assert [row["operator"] for row in narrow["facets"]["operators"]] == [
                "web-ui", "agent", "anonymous", "system",
            ]
            assert narrow["facets"]["latest_at_iso"] == iso_time(AUDIT_BASE + 300)
            assert narrow["labels"]["actions"]["incident.ack"] == "认领故障单"
            assert narrow["labels"]["operators"]["agent"] == "AI 助手"

            # 非法的族 / 结果 → 422（而不是悄悄当成"全部"）
            assert client.get("/api/audit", params={"family": "nope"}).status_code == 422
            assert client.get("/api/audit", params={"result": "maybe"}).status_code == 422

    def test_csv_export_follows_filters(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            _seed_audit(app)
            response = client.get("/api/audit/export.csv", params={"family": "incident"})
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/csv")
            assert response.headers["content-disposition"] == 'attachment; filename="audit.csv"'
            text = response.text
            assert text.startswith("﻿")  # BOM：Excel 直接打开中文不乱码
            rows = list(csv.reader(io.StringIO(text[1:])))
            assert rows[0] == ["id", "时间", "操作人", "动作", "类型", "对象", "结果", "详情"]
            assert [row[3] for row in rows[1:]] == ["自动建故障单", "标记故障单已解决", "认领故障单"]
            assert {row[4] for row in rows[1:]} == {"故障单"}
            assert rows[2][7] == '{"note": "换了网线 100%_ok"}'


class TestDeniedWritesAreAudited:
    def test_cross_origin_write_is_rejected_and_audited(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            response = client.post(
                "/api/scene/buildings", json={"name": "被拒的楼"}, headers={"Origin": "https://evil.example"}
            )
            assert response.status_code == 403
            rows = client.get("/api/audit", params={"family": "access"}).json()["items"]
            assert len(rows) == 1
            assert rows[0]["action"] == "access.denied"
            assert rows[0]["action_label"] == "跨站写请求被拒绝"
            assert rows[0]["operator"] == "anonymous"
            assert rows[0]["result"] == "rejected"
            assert rows[0]["target"] == "POST /api/scene/buildings"
            assert json.loads(rows[0]["detail"]) == {
                "origin": "https://evil.example", "reason": "origin_not_allowed",
            }

    def test_bad_api_token_is_audited_without_leaking_the_token(self, tmp_path):
        app = create_app(dataclasses.replace(make_settings(tmp_path), api_token="s3cret-token"))
        with TestClient(app) as client:
            assert client.post(
                "/api/scene/buildings", json={"name": "x"}, headers={"X-API-Token": "wrong"}
            ).status_code == 401
            assert client.post("/api/scene/buildings", json={"name": "x"}).status_code == 401
            listing = client.get("/api/audit", params={"family": "access"}).json()
            assert _actions(listing) == ["access.unauthorized", "access.unauthorized"]
            details = [json.loads(row["detail"]) for row in listing["items"]]
            # 新的在前：第二次请求没带令牌，第一次带的是错令牌
            assert [detail["token_present"] for detail in details] == [False, True]
            dumped = json.dumps(listing, ensure_ascii=False)
            assert "s3cret-token" not in dumped and "wrong" not in dumped
            # 令牌正确的请求正常通过，不产生拒绝记录
            ok = client.post(
                "/api/scene/buildings", json={"name": "正常的楼"}, headers={"X-API-Token": "s3cret-token"}
            )
            assert ok.status_code == 200
            assert client.get("/api/audit", params={"family": "access"}).json()["total"] == 2


class TestOperatorActionsAreAudited:
    def test_manual_inspection_and_test_notification_are_audited(self, tmp_path):
        settings = dataclasses.replace(make_settings(tmp_path), inspection_ai_summary=False)
        app = create_app(settings)
        with TestClient(app) as client:
            assert client.post("/api/inspection/run", headers={"X-Operator": "zsj"}).status_code == 200
            sent = client.post("/api/notify/test", headers={"X-Operator": "zsj"}).json().get("sent")
            listing = client.get("/api/audit", params={"family": "notify"}).json()
            assert _actions(listing) == ["notify.test", "inspection.run"]
            assert {row["operator"] for row in listing["items"]} == {"zsj"}
            # 测试通知的发送结果如实记：没发出去就是 rejected
            assert json.loads(listing["items"][0]["detail"]) == {"kind": "test", "sent": bool(sent)}
            assert listing["items"][0]["result"] == ("ok" if sent else "rejected")
            assert "score" in json.loads(listing["items"][1]["detail"])


def test_every_action_literal_in_source_has_a_label():
    """新增写操作时忘了登记动作名，这里会先红：扫 app/ 下所有 "族.动作" 形式的字面量。"""
    root = Path(__file__).resolve().parents[1] / "app"
    pattern = re.compile(
        r"\"((?:alert|incident|change|maintenance|scene|topology|notify|inspection|access)"
        r"\.[a-z_]+(?:\.[a-z_]+)*)\""
    )
    found: set = set()
    for path in root.rglob("*.py"):
        found.update(pattern.findall(path.read_text(encoding="utf-8")))
    missing = sorted(found - set(audit_module.ACTION_LABELS))
    assert not missing, "这些 action 没有登记中文动作名：{}".format(missing)
