# -*- coding: utf-8 -*-
"""拓扑搭建助手测试：设计校验 / 配置生成 / API 端点 / 应用到 3D 场景。

场景（对应毕设叙事"设计→搭建→运维"闭环）：
1. 画布/AI 保存设计草案（轻校验，非法结构 400 中文报错）；
2. 生成配置：核心 HSRP、出口 NAT+WAN ACL、分校区五条路由模式、/30 无重叠；
3. 应用到场景：楼栋/设备进 scene_config（pending），等 NC 发现后走确认流程。
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.design_generator import DesignError, generate_configs
from app.main import create_app
from app.store import Store
from app.topology_design import TopologyDesignService

from tests.test_api import make_settings

FULL_DESIGN = {
    "buildings": [
        {"id": "b1", "name": "教学楼"},
        {"id": "b2", "name": "分校区"},
    ],
    "devices": [
        {"name": "RTR-EDGE", "role": "edge", "x": 500, "y": 80},
        {"name": "RTR-ISP", "role": "isp", "x": 820, "y": 80},
        {"name": "RTR-BRANCH", "role": "branch", "x": 820, "y": 300},
        {"name": "SW-CORE-A", "role": "core", "x": 380, "y": 220},
        {"name": "SW-CORE-B", "role": "core", "x": 620, "y": 220},
        {"name": "SW-JX", "role": "access", "x": 200, "y": 380},
        {"name": "SW-SS", "role": "access", "x": 500, "y": 380},
        {"name": "SW-BR", "role": "access", "x": 820, "y": 460},
        {"name": "PC-1", "role": "pc", "x": 140, "y": 500},
        {"name": "PC-2", "role": "pc", "x": 500, "y": 500},
        {"name": "PC-BR1", "role": "pc", "x": 820, "y": 540},
        {"name": "SRV-WEB-EXT", "role": "server", "x": 940, "y": 80},
    ],
    "links": [
        {"source": "SW-CORE-A", "target": "SW-CORE-B", "type": "trunk"},
        {"source": "SW-CORE-A", "target": "RTR-EDGE", "type": "routed"},
        {"source": "SW-CORE-B", "target": "RTR-EDGE", "type": "routed"},
        {"source": "RTR-EDGE", "target": "RTR-ISP"},
        {"source": "RTR-ISP", "target": "RTR-BRANCH"},
        {"source": "RTR-BRANCH", "target": "SW-BR"},
        {"source": "SW-BR", "target": "PC-BR1"},
        {"source": "RTR-ISP", "target": "SRV-WEB-EXT"},
        {"source": "SW-CORE-A", "target": "SW-JX"},
        {"source": "SW-CORE-B", "target": "SW-SS"},
        {"source": "SW-JX", "target": "PC-1"},
        {"source": "SW-SS", "target": "PC-2"},
    ],
}


# --------------------------------------------------------------------------- #
# 生成器单元测试
# --------------------------------------------------------------------------- #
class TestGenerator:
    def test_full_design_key_features(self):
        result = generate_configs(FULL_DESIGN)
        configs = result["configs"]
        assert result["warnings"] == []
        core = configs["SW-CORE-A"]
        assert "standby 20 ip 192.168.20.1" in core, "双核心要 HSRP"
        assert "standby 30 ip 192.168.30.1" in core
        assert "ip route 0.0.0.0 0.0.0.0" in core
        assert "ip route 192.168.80.0 255.255.255.0" in core, "分校区路由"
        edge = configs["RTR-EDGE"]
        assert "ip nat pool WAN" in edge and "ip access-group WAN-IN in" in edge
        assert "permit ip 192.168.80.0 0.0.0.255 192.168.0.0 0.0.255.255" in edge, \
            "分校区是自己的站点（WAN-IN 教训）"
        assert "ip address 10.0.1.2" in edge, "出口 Vlan90 地址（PT 二层口套路）"
        isp = configs["RTR-ISP"]
        assert "ip route 192.168.0.0 255.255.0.0 10.0.1.2" in isp, "回程路由让 NC 能 ping"
        assert "ip route 192.168.80.0 255.255.255.0 203.0.114.2" in isp
        branch = configs["RTR-BRANCH"]
        assert "deny ip 192.168.80.0 0.0.0.255" in branch, "NAT 不转换去主校区的流量"
        assert "ip route 192.168.0.0 255.255.0.0 203.0.114.1" in branch
        brsw = configs["SW-BR"]
        assert "interface Vlan1" in brsw and "192.168.80.3" in brsw, "分校区交换机 VLAN1 管理"
        assert "192.168.20.0/24" in configs["PC-1"], "终端地址提示"
        assert "192.168.80" in configs["PC-BR1"], "分校区终端提示"
        assert "203.0.113.10" in configs["SRV-WEB-EXT"], "外网服务器提示"

    def test_p2p_no_overlap_with_isp_net(self):
        """核心-出口第二条 /30 不得占用出口↔ISP 的 10.0.1.0/30。"""
        result = generate_configs(FULL_DESIGN)
        edge = result["configs"]["RTR-EDGE"]
        addrs = re.findall(r" ip address (\d+\.\d+\.\d+\.\d+) 255\.255\.255\.252", edge)
        assert "10.0.1.2" in addrs  # Vlan90（出口↔ISP）
        # 两条核心互联的 /30 网段都不能是 10.0.1.x
        nets = {a.rsplit(".", 1)[0] for a in addrs if a.startswith("10.0.") and a != "10.0.1.2"}
        assert all(not n.endswith(".1") for n in nets), nets

    def test_single_core_no_hsrp(self):
        design = {
            "devices": [
                {"name": "SW-CORE-A", "role": "core"},
                {"name": "SW-JX", "role": "access"},
                {"name": "PC-1", "role": "pc"},
            ],
            "links": [
                {"source": "SW-CORE-A", "target": "SW-JX"},
                {"source": "SW-JX", "target": "PC-1"},
            ],
        }
        result = generate_configs(design)
        core = result["configs"]["SW-CORE-A"]
        assert "standby" not in core, "单核心没有 HSRP"
        assert "ip address 192.168.20.1" in core, "单核心网关直接 .1"
        assert any("单核心" in w for w in result["warnings"])

    def test_missing_core_rejected(self):
        design = {
            "devices": [{"name": "SW-JX", "role": "access"}, {"name": "PC-1", "role": "pc"}],
            "links": [{"source": "SW-JX", "target": "PC-1"}],
        }
        with pytest.raises(DesignError) as exc:
            generate_configs(design)
        assert "核心" in str(exc.value)

    def test_name_prefix_mismatch_rejected(self):
        design = {
            "devices": [
                {"name": "PC-CORE", "role": "core"},
                {"name": "SW-JX", "role": "access"},
            ],
            "links": [{"source": "PC-CORE", "target": "SW-JX"}],
        }
        with pytest.raises(DesignError) as exc:
            generate_configs(design)
        assert "前缀" in str(exc.value)

    def test_three_cores_rejected(self):
        design = {
            "devices": [
                {"name": "SW-CORE-A", "role": "core"},
                {"name": "SW-CORE-B", "role": "core"},
                {"name": "SW-CORE-C", "role": "core"},
            ],
            "links": [],
        }
        with pytest.raises(DesignError) as exc:
            generate_configs(design)
        assert "最多 2 台" in str(exc.value)


# --------------------------------------------------------------------------- #
# 服务层：保存 / 版本 / 应用到场景
# --------------------------------------------------------------------------- #
class TestDesignService:
    def _service(self, tmp_path) -> TopologyDesignService:
        store = Store(str(tmp_path / "design.db"))
        store.init_db()
        from app.scene import SceneService

        return TopologyDesignService(store, SceneService(store))

    def test_save_validate_version(self, tmp_path):
        service = self._service(tmp_path)
        assert service.get_design()["exists"] is False
        res = service.save_design(dict(FULL_DESIGN), "web-ui")
        assert res["ok"] is True
        assert res["version"] == 1
        res = service.save_design(dict(FULL_DESIGN), "web-ui")
        assert res["version"] == 2, "每次保存版本 +1"

    def test_save_rejects_bad_payload(self, tmp_path):
        service = self._service(tmp_path)
        bad = {"devices": [{"name": "SW-1", "role": "astronaut"}]}
        with pytest.raises(DesignError):
            service.save_design(bad, "web-ui")
        dup = {"devices": [
            {"name": "SW-1", "role": "core"}, {"name": "SW-1", "role": "access"}]}
        with pytest.raises(DesignError) as exc:
            service.save_design(dup, "web-ui")
        assert "重名" in str(exc.value)

    def test_generate_fills_configs(self, tmp_path):
        service = self._service(tmp_path)
        service.save_design(dict(FULL_DESIGN), "web-ui")
        res = service.generate("web-ui")
        design = res["design"]
        assert "RTR-EDGE" in design["generated_configs"]
        assert design["warnings"] == []
        # 修改设计后配置作废
        changed = dict(FULL_DESIGN)
        changed["devices"] = [d for d in changed["devices"] if d["name"] != "PC-1"]
        changed["links"] = [l for l in changed["links"] if "PC-1" not in (l["source"], l["target"])]
        res = service.save_design(changed, "web-ui")
        assert res["design"]["generated_configs"] is None

    def test_apply_creates_scene_pending(self, tmp_path):
        service = self._service(tmp_path)
        service.save_design(dict(FULL_DESIGN), "web-ui")
        res = service.apply_to_scene("web-ui")
        assert res["applied"] == len(FULL_DESIGN["devices"])
        scene = service.scene.get_scene()
        names = {b["name"] for b in scene["buildings"]}
        assert "教学楼" in names and "分校区" in names
        all_devices = {d["name"]: d for b in scene["buildings"] for d in b["devices"]}
        assert all_devices["RTR-EDGE"]["status"] == "pending"
        assert all_devices["SW-CORE-A"]["type"] == "switch"
        assert all_devices["RTR-ISP"]["type"] == "router"
        # 审计
        audits = [a for a in service.store.load_audit(limit=20)
                  if a["action"].startswith("topology.design")]
        assert any(a["action"] == "topology.design.apply" for a in audits)

    def test_clear(self, tmp_path):
        service = self._service(tmp_path)
        service.save_design(dict(FULL_DESIGN), "web-ui")
        res = service.clear("web-ui")
        assert res["ok"] is True
        design = service.get_design()
        assert design["devices"] == [] and design["exists"] is True


# --------------------------------------------------------------------------- #
# API 端点（TestClient，simulator 驱动）
# --------------------------------------------------------------------------- #
class TestDesignApi:
    def test_design_endpoints_flow(self, tmp_path):
        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            # 空骨架
            empty = client.get("/api/topology-design").json()
            assert empty["exists"] is False

            # 保存
            res = client.post(
                "/api/topology-design",
                json={**FULL_DESIGN, "source": "manual"},
                headers={"X-Operator": "web-ui"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["version"] == 1

            # 非法载荷 → 400 中文
            res = client.post(
                "/api/topology-design",
                json={"devices": [{"name": "SW-1", "role": "magic"}]},
            )
            assert res.status_code == 400
            assert "角色" in res.json()["detail"]

            # 生成
            res = client.post(
                "/api/topology-design/generate",
                headers={"X-Operator": "web-ui"},
            )
            assert res.status_code == 200, res.text
            design = res.json()["design"]
            assert "SW-CORE-A" in design["generated_configs"]

            # 应用到场景
            res = client.post(
                "/api/topology-design/apply",
                headers={"X-Operator": "web-ui"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["applied"] == len(FULL_DESIGN["devices"])

            # 跨站来源写请求被门禁拦截（与全局约定一致）
            res = client.post(
                "/api/topology-design",
                json={**FULL_DESIGN},
                headers={"Origin": "http://evil.example.com"},
            )
            assert res.status_code == 403

            # 清空
            res = client.delete("/api/topology-design", headers={"X-Operator": "web-ui"})
            assert res.status_code == 200
            assert client.get("/api/topology-design").json()["devices"] == []
