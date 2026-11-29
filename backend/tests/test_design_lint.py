# -*- coding: utf-8 -*-
"""配置预检 linter 测试：PT 陷阱规则扫描。

关键验收：①生成器输出的配置（本项目实测验证过的模板）必须全绿——预检是
"生成器内置规避"的机器证明；②手工塞入典型踩坑配置时逐条抓出对应规则。
"""
from __future__ import annotations

import pytest

from app.design_lint import lint_configs
from app.design_generator import generate_configs

from tests.test_topology_design import FULL_DESIGN


class TestGeneratorOutputIsClean:
    def test_full_design_output_passes_all_rules(self):
        """生成器输出的真实配置对全部规则全绿（内置规避的机器证明）。"""
        result = generate_configs(FULL_DESIGN)
        precheck = lint_configs(result["configs"])
        assert precheck["issues"] == [], precheck["issues"]
        assert precheck["passed"] is True
        # 终端提示（纯注释）不参与检查；CLI 设备每台跑 8 条规则
        cli_devices = sum(
            1 for text in result["configs"].values()
            if any(line.strip() and not line.strip().startswith("!") for line in text.splitlines())
        )
        assert precheck["checked_rules"] >= 8 * cli_devices

    def test_terminal_notes_skipped(self):
        """终端提示（纯注释）不参与规则检查。"""
        precheck = lint_configs({"PC-1": "! 终端不需要 CLI\n! IP 配 192.168.20.21\n"})
        assert precheck["issues"] == []


class TestRules:
    def test_time_exceeded_caught(self):
        configs = {"RTR-EDGE": (
            "ip access-list extended WAN-IN\n"
            " permit icmp any 192.168.10.0 0.0.0.255 echo-reply\n"
            " permit icmp any 192.168.0.0 0.0.255.255 time-exceeded\n"
            "!\n"
            "end\nwrite memory\n"
        )}
        precheck = lint_configs(configs)
        assert any(i["rule"].startswith("PT 不识别 time-exceeded") for i in precheck["issues"])
        assert precheck["passed"] is False

    def test_crypto_map_on_svi_caught(self):
        configs = {"RTR-EDGE": (
            "interface Vlan90\n"
            " ip address 10.0.1.2 255.255.255.252\n"
            " crypto map CMAP\n"
            "!\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("SVI 不支持 crypto map" in i["rule"] for i in precheck["issues"])

    def test_tunnel_source_svi_caught(self):
        configs = {"RTR-EDGE": (
            "interface Tunnel0\n"
            " tunnel source Vlan90\n"
            "!\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("tunnel source 不能是 SVI" in i["rule"] for i in precheck["issues"])

    def test_nat_vlan_overload_caught(self):
        configs = {"RTR-EDGE": (
            "ip nat inside source list NAT-OK interface Vlan90 overload\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("SVI 不能作 NAT overload 出口" in i["rule"] for i in precheck["issues"])

    def test_global_after_interface_caught(self):
        """接口段后无 exit 直接写全局路由——PT 静默丢失，必须报 error。"""
        configs = {"RTR-BRANCH": (
            "interface GigabitEthernet0/0/1\n"
            " ip address 192.168.80.1 255.255.255.0\n"
            "ip route 0.0.0.0 0.0.0.0 203.0.114.1\n"
            "!\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("接口模式下写全局命令" in i["rule"] for i in precheck["issues"])

    def test_ip_address_on_l2_port_caught(self):
        configs = {"RTR-ISP": (
            "interface GigabitEthernet0/1/1\n"
            " ip address 203.0.114.1 255.255.255.252\n"
            "!\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("二层交换口不能直接配 IP" in i["rule"] for i in precheck["issues"])

    def test_model_2911_warned(self):
        configs = {"RTR-ISP": (
            "! 型号: 2911    角色: ISP\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        issues = precheck["issues"]
        assert any(i["rule"] == "2911 不被 NC 支持" for i in issues)
        assert all(i["level"] == "warning" for i in issues if i["rule"] == "2911 不被 NC 支持")
        assert precheck["passed"] is True, "warning 不算 error，passed 仍为 True"

    def test_missing_write_memory_warned(self):
        configs = {"SW-1": "hostname SW-1\n"}
        precheck = lint_configs(configs)
        assert any(i["rule"] == "缺少 write memory" for i in precheck["issues"])

    def test_tunnel_description_warned(self):
        configs = {"RTR-EDGE": (
            "interface Tunnel0\n"
            " description TO-BRANCH\n"
            " tunnel source GigabitEthernet0/0/0\n"
            "write memory\n"
        )}
        precheck = lint_configs(configs)
        assert any("隧道接口不支持 description" in i["rule"] for i in precheck["issues"])


class TestLintEndpoint:
    def test_lint_endpoint(self, tmp_path):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from tests.test_api import make_settings

        app = create_app(make_settings(tmp_path))
        with TestClient(app) as client:
            # 生成 → 预检全绿
            client.post("/api/topology-design", json=dict(FULL_DESIGN))
            res = client.post("/api/topology-design/generate")
            assert res.status_code == 200
            precheck = res.json()["design"]["precheck"]
            assert precheck["passed"] is True and precheck["issues"] == []

            # 手工塞坑 → 独立 lint 端点抓出
            res = client.post("/api/topology-design/lint", json={"configs": {
                "RTR-EDGE": "interface Vlan90\n crypto map CMAP\nwrite memory\n"
            }})
            assert res.status_code == 200
            assert res.json()["passed"] is False

            # 空 configs → 400
            res = client.post("/api/topology-design/lint", json={"configs": {}})
            assert res.status_code == 400
