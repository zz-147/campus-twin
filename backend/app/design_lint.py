# -*- coding: utf-8 -*-
"""配置预检 linter：对照 PT 已知陷阱规则扫描设备配置文本。

规则全部来自本项目实测与社区资料（docs/PT配置命令报错对照.md、
docs/PT排错手册-网络资料整理.md）。两个用途：

1. ``generate`` 生成配置后自动跑一遍——正常应全绿，作为"生成器内置规避"的
   机器证明；
2. ``POST /api/topology-design/lint`` 独立端点——学生手工修改/手写配置后
   检查是否踩坑。

level：``error``（PT 会拒绝或静默丢失）/ ``warning``（可用但有代价）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

__all__ = ["lint_configs"]

#: ISR4331 的二层交换口（地址应配在 Vlan90/91 SVI 上）
_L2_PORT_RE = re.compile(r"^interface (GigabitEthernet0/[12]/\d+)\s*$")
_INTERFACE_RE = re.compile(r"^interface (\S+)")
_GLOBAL_COMMAND_RE = re.compile(
    r"^(ip route|ip nat (inside|outside) source|ip nat pool|access-list|ip access-list|"
    r"router |line |hostname |enable secret|username |no ip domain-lookup|"
    r"ip domain-name|vlan \d+|spanning-tree mode|ip dhcp |errdisable |ip default-gateway)"
)


def lint_configs(configs: Dict[str, str]) -> Dict[str, Any]:
    """扫描 {设备名: CLI 文本}，返回 {checked_rules, passed, issues}。"""
    issues: List[Dict[str, Any]] = []
    checked = 0
    for device, text in (configs or {}).items():
        lines = text.replace("\r\n", "\n").split("\n")
        # 纯注释文档（终端提示）跳过：所有非空行都是注释
        if not text or all(
            not line.strip() or line.strip().startswith("!") for line in lines
        ):
            continue
        checks = (
            _rule_time_exceeded,
            _rule_crypto_on_svi,
            _rule_nat_interface_overload,
            _rule_tunnel_description,
            _rule_global_after_interface,
            _rule_ip_address_on_l2_port,
            _rule_model_2911,
            _rule_missing_write_memory,
        )
        for check in checks:
            checked += 1
            issue = check(device, lines)
            if issue:
                issues.append({"device": device, **issue})
    return {
        "checked_rules": checked,
        "passed": not any(i["level"] == "error" for i in issues),
        "issues": issues,
    }


# --------------------------------------------------------------------------- #
# 各规则：返回 None = 通过；返回 dict = 问题
# --------------------------------------------------------------------------- #
def _rule_time_exceeded(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    for line in lines:
        if "time-exceeded" in line and line.strip().startswith("permit"):
            return {
                "level": "error",
                "rule": "PT 不识别 time-exceeded",
                "message": "ISR4331 扩展 ACL 不认 time-exceeded（实测 Invalid input）"
                           "——删掉该行；代价是 tracert 中间跳显示超时",
                "line": line.strip(),
            }
    return None


def _rule_crypto_on_svi(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    interface = None
    for line in lines:
        match = _INTERFACE_RE.match(line)
        if match:
            interface = match.group(1)
            continue
        if interface is None:
            continue
        is_svi = interface.lower().startswith("vlan")
        if is_svi and re.search(r"\bcrypto map\b", line):
            return {
                "level": "error",
                "rule": "SVI 不支持 crypto map",
                "message": "PT 的 SVI（%s）不接受 crypto map——加密配置挂物理三层口，"
                           "或用明文静态路由" % interface,
                "line": line.strip(),
            }
        if re.match(r"^\s*tunnel source (Vlan|Vlanif)", line, re.IGNORECASE):
            return {
                "level": "error",
                "rule": "tunnel source 不能是 SVI",
                "message": "tunnel source 指向 SVI（名字或 IP）在 PT 均被拒——"
                           "隧道端点换物理口或改用其他方案",
                "line": line.strip(),
            }
    return None


def _rule_nat_interface_overload(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    for line in lines:
        if re.search(r"ip nat inside source list .+interface .+overload", line):
            interface = re.search(r"interface\s+(\S+)\s+overload", line)
            if interface and interface.group(1).lower().startswith("vlan"):
                return {
                    "level": "error",
                    "rule": "SVI 不能作 NAT overload 出口",
                    "message": "PT 不接受以 %s 作为 overload 出口——"
                               "用地址池指同一地址（ip nat pool + pool overload）" % interface.group(1),
                    "line": line.strip(),
                }
    return None


def _rule_tunnel_description(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    interface = None
    for line in lines:
        match = _INTERFACE_RE.match(line)
        if match:
            interface = match.group(1)
            continue
        if interface and interface.lower().startswith("tunnel") and line.strip().startswith("description"):
            return {
                "level": "warning",
                "rule": "隧道接口不支持 description",
                "message": "PT 隧道接口 description 报 Invalid input（纯外观，删掉即可）",
                "line": line.strip(),
            }
    return None


def _rule_global_after_interface(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    """接口段之后未 exit 就写全局命令 → PT 静默丢弃（最隐蔽的坑）。

    只检查顶格命令（生成器输出的接口子命令都带缩进；`!` 注释不退出接口模式）。
    """
    in_interface = False
    for line in lines:
        stripped = line.strip()
        if _INTERFACE_RE.match(line):
            in_interface = True
            continue
        if in_interface:
            if stripped == "exit":
                in_interface = False
            elif (
                line[:1] not in ("", " ", "!")
                and stripped
                and _GLOBAL_COMMAND_RE.match(stripped)
            ):
                return {
                    "level": "error",
                    "rule": "接口模式下写全局命令（会被静默丢弃）",
                    "message": "「%s…」跟在 interface 段之后且没有 exit——PT 会静默丢弃"
                               "（真 IOS 会接受），必须在接口段后显式 exit" % stripped[:40],
                    "line": stripped,
                }
    return None


def _rule_ip_address_on_l2_port(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    interface = None
    for line in lines:
        match = _INTERFACE_RE.match(line)
        if match:
            interface = match.group(1)
            continue
        if (
            interface
            and _L2_PORT_RE.match("interface " + interface)
            and line.strip().startswith("ip address ")
            and "no ip address" not in line
        ):
            return {
                "level": "error",
                "rule": "二层交换口不能直接配 IP",
                "message": "%s 是 ISR4331 的二层交换模块口（ip address 报 Invalid input）——"
                           "划 access vlan 后把地址配在 Vlan SVI 上" % interface,
                "line": line.strip(),
            }
    return None


def _rule_model_2911(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    for line in lines:
        if line.strip().startswith(("! 型号", "!型号")) and "2911" in line:
            return {
                "level": "warning",
                "rule": "2911 不被 NC 支持",
                "message": "NC 会把 2911 列成 Unsupported 拉低健康度——路由器一律 ISR4331",
                "line": line.strip(),
            }
    return None


def _rule_missing_write_memory(device: str, lines: List[str]) -> Optional[Dict[str, Any]]:
    if not any("write memory" in line for line in lines):
        return {
            "level": "warning",
            "rule": "缺少 write memory",
            "message": "配置末尾没有 write memory——PT 重启/重开会丢配置",
            "line": "",
        }
    return None
