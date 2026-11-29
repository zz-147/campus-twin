# -*- coding: utf-8 -*-
"""拓扑搭建助手：把 topology_design 设计文档生成为每台设备的 PT 可粘贴 CLI 配置。

能力边界（校园网家族，超限直接报错而不是猜配置）：

- 核心 1~2 台（2 台自动 HSRP 互备）；接入交换机 N 台；出口路由器 ≤1；
  分校区路由器 ≤1；ISP 路由器 ≤1；终端（PC/服务器/AP）不生成 CLI（给终端地址提示）。
- IP 自动规划：管理 VLAN 10 = 192.168.10.0/24（核心 .2/.3、接入 .11 起）；
  业务 VLAN 子网 192.168.{vlan}.0/24（网关 HSRP 虚地址 .1，单核心直接 .1）；
  核心↔出口三层互联 /30 从 10.0.0.0/30 起顺序分配；
  出口↔ISP 固定 10.0.1.0/30；ISP↔分校区固定 203.0.114.0/30；
  外网服务器段 203.0.113.0/24；分校区 LAN 默认 192.168.80.0/24。
- 端口自动分配：3650 用 Gi1/0/x、2960 上行 Gi0/x 终端 Fa0/x、4331 三层口 Gi0/0/x +
  二层口 Gi0/1/x（WAN 地址按实测套路配在 Vlan90/91 上——PT 的 ISR4331 二层口
  不能直接配 IP）。

模板全部来自本项目已验证的最终设计（拓扑设计/configs/01～14，在 PT 里逐台验证过），
这里做的是"从固定设计到任意同族设计"的参数化，不发明新配置。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["DesignError", "ROLE_TO_SCENE_TYPE", "generate_configs"]

#: 设计里允许的设备角色 → 场景设备类型（与 scene.py 的 TYPE_PREFIX 对齐）
ROLE_TO_SCENE_TYPE = {
    "core": "switch",
    "access": "switch",
    "edge": "router",
    "isp": "router",
    "branch": "router",
    "pc": "pc",
    "server": "server",
    "ap": "ap",
}

#: 生成 CLI 的角色（终端不生成）
CLI_ROLES = ("core", "access", "edge", "isp", "branch")

#: 角色 → 默认型号（PT 器件库里的实际型号）
ROLE_MODEL = {
    "core": "3650-24PS",
    "access": "2960-24TT",
    "edge": "ISR4331",
    "isp": "ISR4331",
    "branch": "ISR4331",
}

MANAGEMENT_VLAN = 10
MGMT_SUBNET = "192.168.10.0/24"
UNUSED_VLAN = 999
ISP_WAN_NET = "10.0.1.0/30"          # 出口 ↔ ISP
EXT_SERVER_NET = "203.0.113.0/24"    # 外网服务器段
BRANCH_WAN_NET = "203.0.114.0/30"    # ISP ↔ 分校区
BRANCH_LAN_DEFAULT = "192.168.80.0/24"

_NAME_RE = re.compile(r"^(PC|SW|SRV|AP|RTR|NC)-[A-Za-z0-9\-]{1,31}$")


class DesignError(ValueError):
    """设计非法（中文错误信息，直接透给前端/AI）。"""

    status_code = 400


# --------------------------------------------------------------------------- #
# 地址/文本小工具
# --------------------------------------------------------------------------- #
def _netmask_of(subnet: str) -> str:
    bits = subnet.rsplit("/", 1)[-1]
    if bits == "24":
        return "255.255.255.0"
    if bits == "30":
        return "255.255.255.252"
    raise DesignError("不支持的子网掩码（只支持 /24 与 /30）：{}".format(subnet))


def _wildcard(subnet: str) -> str:
    net = subnet.split("/")[0]
    octets = net.split(".")
    bits = subnet.rsplit("/", 1)[-1]
    if bits == "24":
        return ".".join(octets[:3]) + ".0 0.0.0.255"
    if bits == "30":
        return net + " 0.0.0.3"
    raise DesignError("不支持的子网掩码：{}".format(subnet))


def _ip_of(subnet: str, host: int) -> str:
    """192.168.20.0/24 + 1 -> 192.168.20.1；/30 只允许 host 1/2（.1/.2）。"""
    net = subnet.split("/")[0]
    octets = net.split(".")
    bits = subnet.rsplit("/", 1)[-1]
    if bits == "30":
        if host not in (1, 2):
            raise DesignError("/30 互联只能用 .1/.2 两个地址：{}".format(subnet))
        # /30 网段 10.0.1.0 的可用地址是 .1/.2：host 1 -> 网络地址+1
        return ".".join(octets[:3]) + "." + str(int(octets[3]) + host)
    if bits == "24":
        if not 1 <= host <= 254:
            raise DesignError("主机位越界：{}".format(subnet))
        return ".".join(octets[:3]) + "." + str(host)
    raise DesignError("不支持的子网掩码：{}".format(subnet))


def _ranges(nums: List[int]) -> List[Tuple[int, int]]:
    """[1,2,3,7,8] -> [(1,3),(7,8)]，用于 interface range。"""
    if not nums:
        return []
    nums = sorted(nums)
    out: List[Tuple[int, int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    out.append((start, prev))
    return out


def _range_parts(prefix: str, nums: List[int]) -> str:
    return " , ".join(
        "{}{}".format(prefix, a) if a == b else "{}{}-{}".format(prefix, a, b)
        for a, b in _ranges(nums)
    )


def header(title: str, model: str, role: str, ports: List[str], notes: List[str]) -> List[str]:
    lines = [
        "! " + "=" * 58,
        "! " + title,
        "! 型号: {}    角色: {}".format(model, role),
        "! 端口:",
    ]
    lines += ["!   " + p for p in ports]
    lines += ["! 注意: " + n for n in notes]
    lines += ["! " + "=" * 58]
    return lines


def identity(hostname: str, domain: bool = False) -> List[str]:
    out = [
        "hostname {}".format(hostname),
        "enable secret cisco",
        "username admin privilege 15 secret cisco",
        "no ip domain-lookup",
    ]
    if domain:
        out.append("ip domain-name campus.local")
    return out


MGMT_ACL = [
    "! 管理面限源：只允许管理网段登录设备（NC 在 192.168.10.100），业务网段的终端不能 Telnet 进来",
    "ip access-list standard MGMT-ONLY",
    " permit 192.168.10.0 0.0.0.255",
]


def tail_lines(mgmt_acl: List[str]) -> List[str]:
    return (
        ["!"]
        + mgmt_acl
        + [
            "!",
            "line con 0",
            " logging synchronous",
            "line vty 0 4",
            " login local",
            " transport input telnet",
            " access-class MGMT-ONLY in",
            "!",
            "end",
            "write memory",
        ]
    )


def unused_block_2960(used: set) -> List[str]:
    """2960 空闲端口划进 VLAN 999 并关闭（防私接）。"""
    fa = [n for n in range(1, 25) if "FastEthernet0/{}".format(n) not in used]
    gi = [n for n in (1, 2) if "GigabitEthernet0/{}".format(n) not in used]
    out = ["! 空闲端口划进 VLAN {} 并关闭（防私接设备）".format(UNUSED_VLAN)]
    if fa:
        out += ["interface range " + _range_parts("FastEthernet0/", fa),
                " switchport mode access",
                " switchport access vlan {}".format(UNUSED_VLAN), " shutdown", "!"]
    if gi:
        out += ["interface range " + _range_parts("GigabitEthernet0/", gi),
                " switchport mode access",
                " switchport access vlan {}".format(UNUSED_VLAN), " shutdown", "!"]
    return out


def unused_block_3650(used: set) -> List[str]:
    nums = [n for n in range(1, 25) if "GigabitEthernet1/0/{}".format(n) not in used]
    out = ["! 空闲端口划进 VLAN {} 并关闭（防私接设备）".format(UNUSED_VLAN)]
    if nums:
        out += ["interface range " + _range_parts("GigabitEthernet1/0/", nums),
                " switchport mode access",
                " switchport access vlan {}".format(UNUSED_VLAN), " shutdown", "!"]
    return out


# --------------------------------------------------------------------------- #
# 端口分配器
# --------------------------------------------------------------------------- #
class PortAlloc:
    """按型号顺序分配端口。"""

    def __init__(self, model: str) -> None:
        if model == "2960-24TT":
            # 上行优先用 Gi0/1、Gi0/2（千兆上行），终端用 Fa0/1-24
            self._up = ["GigabitEthernet0/1", "GigabitEthernet0/2"]
            self._down = ["FastEthernet0/{}".format(n) for n in range(1, 25)]
        elif model == "3650-24PS":
            self._up = ["GigabitEthernet1/0/{}".format(n) for n in range(1, 25)]
            self._down = self._up
        else:  # ISR4331：Gi0/0/x 是三层路由口，Gi0/1/x 是二层交换口
            self._up = ["GigabitEthernet0/0/0", "GigabitEthernet0/0/1", "GigabitEthernet0/0/2"]
            self._down = ["GigabitEthernet0/1/{}".format(n) for n in range(0, 4)]
        self.used: set = set()

    def take_up(self) -> str:
        for p in self._up:
            if p not in self.used:
                self.used.add(p)
                return p
        raise DesignError("三层/上行端口不够了（{}）".format(self.model_hint()))

    def take_down(self) -> str:
        for p in self._down:
            if p not in self.used:
                self.used.add(p)
                return p
        raise DesignError("下行端口不够了（{}）".format(self.model_hint()))

    def model_hint(self) -> str:
        return self._up[0] if self._up else "?"


def short_port(port: str) -> str:
    return port.replace("GigabitEthernet", "Gi").replace("FastEthernet", "Fa")


# --------------------------------------------------------------------------- #
# 设计解析 + IP/端口规划
# --------------------------------------------------------------------------- #
def role_of(dev: Dict[str, Any]) -> str:
    return str(dev.get("role") or "")


TERMINAL_ROLES = ("pc", "server", "ap")
SWITCH_ROLES = ("core", "access")
ROUTER_ROLES = ("edge", "isp", "branch")


class _Plan:
    """从设计文档解析出的拓扑事实 + 自动分配的地址/端口。"""

    def __init__(self, design: Dict[str, Any]) -> None:
        devices = design.get("devices") or []
        links = design.get("links") or []
        if not devices:
            raise DesignError("设计里没有任何设备")
        self.devices: Dict[str, Dict[str, Any]] = {}
        for d in devices:
            name = str(d.get("name") or "").strip()
            role = str(d.get("role") or "").strip()
            if not name:
                raise DesignError("存在没有名字的设备")
            if not _NAME_RE.match(name):
                raise DesignError(
                    "设备名 {} 不符合前缀约定（PC-/SW-/SRV-/AP-/RTR- 开头）".format(name)
                )
            if role not in ROLE_TO_SCENE_TYPE:
                raise DesignError(
                    "设备 {} 的角色 {} 非法（可选：{}）".format(
                        name, role, "/".join(ROLE_TO_SCENE_TYPE)
                    )
                )
            # 名字前缀必须与角色匹配（与 scene.py 的类型前缀校验一致）
            role_prefix = {"core": "SW", "access": "SW", "edge": "RTR",
                           "isp": "RTR", "branch": "RTR", "pc": "PC",
                           "server": "SRV", "ap": "AP"}.get(role)
            if role_prefix and not name.startswith(role_prefix + "-"):
                raise DesignError(
                    "设备 {} 的名字前缀与角色 {} 不匹配（{} 角色必须 {}- 开头）".format(
                        name, role, role, role_prefix
                    )
                )
            if name in self.devices:
                raise DesignError("设备重名：{}".format(name))
            self.devices[name] = dict(d)

        for name, dev in self.devices.items():
            if not dev.get("model"):
                dev["model"] = ROLE_MODEL.get(role_of(dev), "")
            dev.setdefault("vlans", [])
            dev.setdefault("access_vlan", None)
            dev.setdefault("building_id", None)

        # ---- 链路 ----
        self.links: List[Dict[str, str]] = []
        for l in links:
            a, b = str(l.get("source") or ""), str(l.get("target") or "")
            if a == b:
                raise DesignError("链路两端不能是同一台设备：{}".format(a))
            if a not in self.devices or b not in self.devices:
                raise DesignError("链路引用了不存在的设备：{} - {}".format(a, b))
            self.links.append({"source": a, "target": b,
                               "type": str(l.get("type") or "")})
        self.adj: Dict[str, List[Tuple[str, Dict[str, str]]]] = {
            name: [] for name in self.devices
        }
        for l in self.links:
            self.adj[l["source"]].append((l["target"], l))
            self.adj[l["target"]].append((l["source"], l))

        # ---- 角色清单与数量约束 ----
        def by_role(r: str) -> List[str]:
            return [n for n, d in self.devices.items() if role_of(d) == r]

        self.cores = by_role("core")
        self.access = by_role("access")
        self.edges = by_role("edge")
        self.isps = by_role("isp")
        self.branches = by_role("branch")
        if len(self.cores) > 2:
            raise DesignError(
                "核心交换机最多 2 台（当前 {} 台）：两台互备已是本生成器的能力上限".format(len(self.cores))
            )
        if len(self.edges) > 1:
            raise DesignError("出口路由器最多 1 台")
        if len(self.isps) > 1:
            raise DesignError("ISP 路由器最多 1 台")
        if len(self.branches) > 1:
            raise DesignError("分校区路由器最多 1 台")
        if not self.cores:
            raise DesignError("至少需要 1 台核心交换机（VLAN 网关所在的层）")

        # ---- VLAN 计划：显式 vlan_plan 优先，否则按接入交换机自动分配 ----
        self.vlan_names: Dict[int, str] = {}
        self.vlan_subnets: Dict[int, str] = {}
        seen_ids = set()
        for v in design.get("vlan_plan") or []:
            vid = int(v.get("vlan_id") or 0)
            if not 1 <= vid <= 4094:
                raise DesignError("VLAN 号越界：{}".format(vid))
            if vid in seen_ids:
                raise DesignError("VLAN 号重复：{}".format(vid))
            seen_ids.add(vid)
            self.vlan_names[vid] = str(v.get("name") or "VLAN{}".format(vid))
            self.vlan_subnets[vid] = str(v.get("subnet") or "192.168.{}.0/24".format(vid))
        if MANAGEMENT_VLAN in self.vlan_subnets and self.vlan_subnets[MANAGEMENT_VLAN] != MGMT_SUBNET:
            raise DesignError(
                "管理 VLAN {} 的子网固定为 {}，不能改成别的".format(MANAGEMENT_VLAN, MGMT_SUBNET)
            )
        self.vlan_names.setdefault(MANAGEMENT_VLAN, "MGMT")
        self.vlan_subnets.setdefault(MANAGEMENT_VLAN, MGMT_SUBNET)

        auto_vlan = 20
        # 先标记分校区接入交换机（它们不参与主校区 VLAN 规划，走默认 VLAN 1）
        for name in self.access:
            uplinks = [peer for peer, _ in self.adj[name]
                       if role_of(self.devices[peer]) in SWITCH_ROLES + ROUTER_ROLES]
            if uplinks and any(role_of(self.devices[p]) == "branch" for p in uplinks):
                if any(role_of(self.devices[p]) in ("core", "edge") for p in uplinks):
                    raise DesignError(
                        "接入交换机 {} 同时连接分校区路由器和主校区核心/出口：分校区交换机"
                        "只能接到分校区路由器的 LAN 口".format(name)
                    )
                self.devices[name]["_branch_switch"] = True
            else:
                self.devices[name]["_branch_switch"] = False
        for name in self.access:
            dev = self.devices[name]
            if dev["_branch_switch"]:
                continue
            vlans = [int(v) for v in (dev.get("vlans") or []) if int(v) != MANAGEMENT_VLAN]
            if not vlans:
                while auto_vlan in self.vlan_subnets or auto_vlan in seen_ids:
                    auto_vlan += 10
                vlans = [auto_vlan]
                seen_ids.add(auto_vlan)
            dev["vlans"] = vlans
            dev["access_vlan"] = vlans[0]
            for v in vlans:
                if v in self.vlan_subnets:
                    continue
                self.vlan_names[v] = "VLAN{}".format(v)
                self.vlan_subnets[v] = "192.168.{}.0/24".format(v)

        subnet_owner: Dict[str, int] = {}
        for v, s in self.vlan_subnets.items():
            if s in subnet_owner and subnet_owner[s] != v:
                raise DesignError(
                    "子网 {} 同时被 VLAN {} 和 {} 使用".format(s, subnet_owner[s], v)
                )
            subnet_owner[s] = v
        for v, s in self.vlan_subnets.items():
            if not s.startswith("192.168.") or not s.endswith("/24"):
                raise DesignError(
                    "VLAN {} 的子网 {} 不是 192.168.x.0/24 形式（生成器能力边界）".format(v, s)
                )

        # 业务 VLAN = 被主校区接入交换机引用的 VLAN（管理段除外；分校区交换机不参与）
        campus_access = [n for n in self.access if not self.devices[n]["_branch_switch"]]
        self.business_vlans = sorted(
            v for v in self.vlan_subnets
            if v != MANAGEMENT_VLAN
            and any(v in self.devices[n]["vlans"] for n in campus_access)
        )
        self.campus_vlans = sorted(set([MANAGEMENT_VLAN] + self.business_vlans))

        # 终端继承所在接入交换机的业务 VLAN；接分校区/ISP 的终端单独标记
        for name, dev in self.devices.items():
            if role_of(dev) not in TERMINAL_ROLES:
                continue
            for peer, _ in self.adj[name]:
                rp = role_of(self.devices[peer])
                if rp == "branch":
                    dev["_branch_terminal"] = True
                elif rp == "isp":
                    dev["_ext_terminal"] = True
                elif rp == "access" and self.devices[peer].get("_branch_switch"):
                    dev["_branch_terminal"] = True
                elif rp in SWITCH_ROLES:
                    dev["access_vlan"] = self.devices[peer].get("access_vlan")

        # ---- 分校区 LAN ----
        self.branch_lan = BRANCH_LAN_DEFAULT
        if self.branches:
            lan_vlans = [int(v) for v in self.devices[self.branches[0]].get("vlans") or []]
            if lan_vlans and lan_vlans[0] in self.vlan_subnets:
                self.branch_lan = self.vlan_subnets[lan_vlans[0]]

        # ---- 端口分配 ----
        self.ports: Dict[str, PortAlloc] = {
            n: PortAlloc(self.devices[n]["model"]) for n in self.devices
        }
        self.port_of: Dict[Tuple[str, str], str] = {}
        for link in self.links:
            a, b = link["source"], link["target"]
            ra, rb = role_of(self.devices[a]), role_of(self.devices[b])
            if ra in TERMINAL_ROLES or rb in TERMINAL_ROLES:
                for me, peer, r_me in ((a, b, ra), (b, a, rb)):
                    if r_me in TERMINAL_ROLES:
                        continue
                    self.port_of[(me, peer)] = (
                        self.ports[me].take_down() if r_me in SWITCH_ROLES
                        else self.ports[me].take_up()
                    )
            elif {ra, rb} in ({"edge", "isp"}, {"isp", "branch"}):
                # 外网 WAN 链路：4331 的 WAN 侧都是二层交换口（Gi0/1/x），
                # 地址配在 Vlan90/91 上（PT 实测套路，见 configs/08、09）
                self.port_of[(a, b)] = self.ports[a].take_down()
                self.port_of[(b, a)] = self.ports[b].take_down()
            else:
                # 交换机↔交换机、交换机↔路由器、路由器↔路由器：两端都算上行口
                self.port_of[(a, b)] = self.ports[a].take_up()
                self.port_of[(b, a)] = self.ports[b].take_up()

        # ---- 核心-出口三层互联 /30 池 ----
        self._p2p_next = 0
        self.p2p_map: Dict[Tuple[str, str], str] = {}

        # ---- 环回口 ----
        self.loopback: Dict[str, str] = {}
        if len(self.cores) == 2:
            self.loopback[self.cores[0]] = "192.168.99.2"
            self.loopback[self.cores[1]] = "192.168.99.3"
        if self.edges:
            self.loopback[self.edges[0]] = "192.168.99.254"

    # ---- 核心↔出口三层互联 /30（10.0.0.0 起顺序分配；跳过 10.0.1.x——保留给出口↔ISP） ----
    def _alloc_p2p(self, a: str, b: str) -> str:
        key = (a, b) if a < b else (b, a)
        if key not in self.p2p_map:
            if self._p2p_next >= 60:
                raise DesignError("三层互联网段用尽了（10.0.0.0/24 最多 60 条 /30）")
            if self._p2p_next == 1:
                self._p2p_next = 2  # 10.0.1.0/30 是出口↔ISP 的固定网段，不能复用
            self.p2p_map[key] = "10.0.{}.0/30".format(self._p2p_next)
            self._p2p_next += 1
        return self.p2p_map[key]

    def p2p_pair(self, a: str, b: str) -> Tuple[str, str]:
        """返回 (a 的地址, b 的地址)：名字序在前的设备用 .1。"""
        net = self._alloc_p2p(a, b)
        first, second = (a, b) if a < b else (b, a)
        ip_first = _ip_of(net, 1)
        ip_second = _ip_of(net, 2)
        return (ip_first, ip_second) if first == a else (ip_second, ip_first)

    def ports_doc(self, name: str) -> List[str]:
        out = []
        for peer, _ in self.adj[name]:
            p = self.port_of.get((name, peer))
            if p:
                out.append("{} -> {}".format(short_port(p), peer))
        return out


# --------------------------------------------------------------------------- #
# 各角色配置生成
# --------------------------------------------------------------------------- #
def _vlan_def_lines(plan: _Plan, vlans: List[int]) -> List[str]:
    out: List[str] = []
    for v in vlans:
        out += ["vlan {}".format(v), " name {}".format(plan.vlan_names.get(v, "VLAN{}".format(v)))]
    return out


def _hsrp_primary(v: int, side: str) -> bool:
    """v2 规则：VLAN 号十位为奇数 -> A 为主。"""
    return ((v // 10) % 2 == 1) if side == "A" else ((v // 10) % 2 == 0)


def _access_switch(name: str, plan: _Plan) -> List[str]:
    dev = plan.devices[name]
    uplinks = [peer for peer, _ in plan.adj[name]
               if role_of(plan.devices[peer]) in SWITCH_ROLES + ROUTER_ROLES]
    term_ports = [(peer, plan.port_of[(name, peer)]) for peer, _ in plan.adj[name]
                  if role_of(plan.devices[peer]) in TERMINAL_ROLES]
    main_vlan = int(dev.get("access_vlan") or plan.business_vlans[0])
    vlan_list = sorted(set([MANAGEMENT_VLAN] + [int(v) for v in dev["vlans"]]))

    ports_doc = ["{} -> {}（上行 trunk，放行 {}）".format(
        short_port(plan.port_of[(name, peer)]), peer, ",".join(map(str, vlan_list)))
        for peer in uplinks]
    ports_doc += ["{} -> {}（access VLAN {}）".format(short_port(p), peer, main_vlan)
                  for peer, p in term_ports]
    notes = [
        "管理地址在 Vlan{} 上，网关指向核心的网关地址 192.168.10.1".format(MANAGEMENT_VLAN),
        "终端接入口全部 portfast；空闲口已划 VLAN {} 关闭".format(UNUSED_VLAN),
    ]
    L = header(name, dev["model"], "接入交换机（二层）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name) + ["!"]
    L += _vlan_def_lines(plan, vlan_list) + ["!", "spanning-tree mode rapid-pvst", "!"]
    for peer in uplinks:
        p = plan.port_of[(name, peer)]
        L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
              " switchport mode trunk",
              " switchport trunk allowed vlan {}".format(",".join(map(str, vlan_list))), "!"]
    for peer, p in term_ports:
        L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
              " switchport mode access", " switchport access vlan {}".format(main_vlan),
              " spanning-tree portfast", "!"]
    L += unused_block_2960(plan.ports[name].used) + ["!"]
    mgmt_ip = _ip_of(MGMT_SUBNET, 11 + plan.access.index(name))
    L += ["interface Vlan{}".format(MANAGEMENT_VLAN),
          " ip address {} 255.255.255.0".format(mgmt_ip), " no shutdown", "!",
          "ip default-gateway 192.168.10.1"]
    L += tail_lines(MGMT_ACL)
    return L


def _core_switch(name: str, plan: _Plan, side: str) -> List[str]:
    dev = plan.devices[name]
    last = "2" if side == "A" else "3"
    hsrp = len(plan.cores) == 2
    other = plan.cores[1] if hsrp else None
    edge = plan.edges[0] if plan.edges else None
    edge_linked = edge and any(p == edge for p, _ in plan.adj[name])

    ports_doc, routed_nets = [], []
    for peer, link in plan.adj[name]:
        rp = role_of(plan.devices[peer])
        p = plan.port_of[(name, peer)]
        if rp == "core" and link.get("type") == "routed":
            ports_doc.append("{} -> {}（三层互联）".format(short_port(p), peer))
        elif rp in SWITCH_ROLES:
            ports_doc.append("{} -> {}（trunk {}）".format(
                short_port(p), peer, ",".join(map(str, plan.campus_vlans))))
        elif rp in ROUTER_ROLES:
            ports_doc.append("{} -> {}（三层互联）".format(short_port(p), peer))
        else:
            ports_doc.append("{} -> {}（终端）".format(short_port(p), peer))
    if hsrp:
        ports_doc.append("Lo0 环回口 {}（OSPF 通告；排障用的稳定地址）".format(plan.loopback[name]))
        notes = ["VLAN 网关用 HSRP 互备：奇数十位 VLAN 主在 {}，偶数十位主在 {}。".format(plan.cores[0], plan.cores[1])]
    else:
        notes = ["单核心部署：所有 VLAN 网关在本机（无 HSRP；建议条件允许时上第二台核心）"]
    if plan.branches and edge:
        notes.append("去分校区网段 {} 的流量交给出口路由器转发".format(plan.branch_lan))

    L = header(name, dev["model"], "核心交换机（VLAN 网关 + OSPF）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name, domain=True) + ["!"]
    L += _vlan_def_lines(plan, plan.campus_vlans) + ["!", "spanning-tree mode rapid-pvst"]
    if hsrp:
        mine = [v for v in plan.business_vlans if _hsrp_primary(v, side)]
        theirs = [v for v in plan.business_vlans if not _hsrp_primary(v, side)]
        if mine:
            L += ["spanning-tree vlan {} priority 24576".format(",".join(map(str, mine)))]
        if theirs:
            L += ["spanning-tree vlan {} priority 28672".format(",".join(map(str, theirs)))]
    L += ["!"]

    for peer, link in plan.adj[name]:
        rp = role_of(plan.devices[peer])
        p = plan.port_of[(name, peer)]
        if rp in TERMINAL_ROLES:
            L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
                  " switchport mode access",
                  " switchport access vlan {}".format(dev.get("access_vlan") or MANAGEMENT_VLAN),
                  " spanning-tree portfast", "!"]
        elif rp == "core" and link.get("type") == "routed":
            my_ip, _ = plan.p2p_pair(name, peer)
            net = plan.p2p_map[(name, peer) if name < peer else (peer, name)]
            L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
                  " no switchport", " ip address {} {}".format(my_ip, _netmask_of(net)),
                  " no shutdown", "!"]
            routed_nets.append(_wildcard(net))
        elif rp in SWITCH_ROLES:
            L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
                  " switchport mode trunk",
                  " switchport trunk allowed vlan {}".format(",".join(map(str, plan.campus_vlans))),
                  "!"]
        elif rp in ROUTER_ROLES:
            my_ip, _ = plan.p2p_pair(name, peer)
            net = plan.p2p_map[(name, peer) if name < peer else (peer, name)]
            L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
                  " no switchport", " ip address {} {}".format(my_ip, _netmask_of(net)),
                  " no shutdown", "!"]
            routed_nets.append(_wildcard(net))
        else:
            L += ["interface {}".format(p), " description TO-{}".format(peer.upper()), "!"]

    if hsrp:
        L += ["interface Loopback0", " description ROUTER-ID",
              " ip address {} 255.255.255.255".format(plan.loopback[name]), "!"]
    for v in plan.campus_vlans:
        block = ["interface Vlan{}".format(v)]
        if hsrp:
            prio = 110 if _hsrp_primary(v, side) else 100
            block += [" ip address 192.168.{}.{} 255.255.255.0".format(v, last),
                      " standby {} ip 192.168.{}.1".format(v, v),
                      " standby {} priority {}".format(v, prio),
                      " standby {} preempt".format(v)]
        else:
            block += [" ip address {} 255.255.255.0".format(_ip_of(plan.vlan_subnets[v], 1))]
        block += [" no shutdown", "!"]
        L += block
    L += unused_block_3650(plan.ports[name].used) + ["!"]

    L += ["ip routing", "!"]
    if edge and edge_linked:
        my_edge_ip, _ = plan.p2p_pair(name, edge)
        L += ["! 默认路由走本机到出口路由器的直连链路"]
        L += ["ip route 0.0.0.0 0.0.0.0 {}".format(my_edge_ip)]
        if hsrp:
            L += ["! 备份默认路由指向出口路由器的环回口 {}（OSPF 通告）。不指向另一台核心：".format(plan.loopback[edge]),
                  "! 两条上联同时断开时互相指对方会成环；指向出口环回口则该地址学不到，",
                  "! 备份路由同时失效，结果是干净的不可达而不是环路。",
                  "ip route 0.0.0.0 0.0.0.0 {} 254".format(plan.loopback[edge])]
        if plan.branches:
            L += ["! 分校区网段 {} 经出口路由器转发（两台核心都配，形成互备）".format(plan.branch_lan),
                  "ip route {} {}".format(
                      plan.branch_lan.rsplit("/", 1)[0] + " 255.255.255.0", my_edge_ip)]
    else:
        L += ["! 设计里没有（或未连接）出口路由器：内网可互访，但不能上外网（见设计校验提示）"]
    L += ["!", "! OSPF 通告各网段与三层互联链路", "router ospf 1",
          " network 192.168.0.0 0.0.255.255 area 0"]
    for net in routed_nets:
        L += [" network {} area 0".format(net)]
    L += tail_lines(MGMT_ACL)
    return L


def _wan_acl(plan: _Plan, has_branch: bool) -> List[str]:
    """出口入向 ACL：先放行"校内主动发起的会话"的回包，再拦外网主动进内网。"""
    wan_ip = _ip_of(ISP_WAN_NET, 2)
    out = [
        "! 出口入向 ACL：只放行校内主动发起的会话的回包，外网不能主动访问内网（NAT 不等于防火墙）",
        "ip access-list extended WAN-IN",
        "! NC（192.168.10.100）到 ISP 路由器（10.0.1.1）的管理回包",
        " permit icmp any 192.168.10.0 0.0.0.255 echo-reply",
        " permit tcp 10.0.1.1 0.0.0.0 eq telnet 192.168.10.100 0.0.0.0",
        " permit tcp 10.0.1.1 0.0.0.0 eq 22 192.168.10.100 0.0.0.0",
        "! 路径上的不可达提示。不放行 time-exceeded：PT 的 ISR4331 不认这个关键字（实测 Invalid input）",
        " permit icmp any 192.168.0.0 0.0.255.255 unreachable",
        "! 校内业务网段访问外网的回包（HTTP 与 ping）",
    ]
    for v in plan.business_vlans:
        out += [" permit tcp {} eq www {} echo-reply".format(
            _wildcard(EXT_SERVER_NET), _wildcard(plan.vlan_subnets[v])),
            " permit icmp {} {} echo-reply".format(
                _wildcard(EXT_SERVER_NET), _wildcard(plan.vlan_subnets[v]))]
    if has_branch:
        out += [
            "! 分校区是自己的站点：它与校内的互访必须放行（否则被下面的 deny 拦掉——",
            "! 2026-11-28 分校区双向不通的根因就是漏了这条）",
            " permit ip {} 192.168.0.0 0.0.255.255".format(_wildcard(plan.branch_lan)),
            "! 分校区路由器与 NC（192.168.10.100）的管理互访",
            " permit ip host 203.0.114.2 192.168.10.0 0.0.0.255",
        ]
    out += [
        "! 其余目的地址是校内网段的流量一律丢弃",
        " deny ip any 192.168.0.0 0.0.255.255",
        "! 发给本机外网口地址的流量（NAT 地址池回包）",
        " permit ip any {} 0.0.0.0".format(wan_ip),
    ]
    return out


def _edge_router(name: str, plan: _Plan) -> List[str]:
    dev = plan.devices[name]
    isp = plan.isps[0] if plan.isps else None
    isp_linked = isp and any(p == isp for p, _ in plan.adj[name])
    core_peers = [peer for peer, _ in plan.adj[name] if role_of(plan.devices[peer]) == "core"]
    branch = plan.branches[0] if plan.branches else None

    ports_doc = ["{} -> {}（三层互联）".format(
        short_port(plan.port_of[(name, peer)]), peer) for peer in core_peers]
    if isp_linked:
        ports_doc.append("{} -> {}（{} 二层口，地址配在 Vlan90 上）".format(
            short_port(plan.port_of[(name, isp)]), isp, ISP_WAN_NET))
    ports_doc.append("Lo0 环回口 {}（两台核心的备份默认路由指向它）".format(
        plan.loopback.get(name, "192.168.99.254")))
    notes = [
        "Gi0/1/0 是二层交换口，不能直接配地址：划进 VLAN 90，地址和 NAT 配在 Vlan90 上（PT 实测套路）",
        "Gi0/0/2 连线菜单里选不到，不用",
        "Vlan90 挂入向 ACL WAN-IN：外网不能主动访问内网",
    ]
    if branch:
        notes.append("分校区 {} 是自己的站点：WAN-IN 与 NAT-OK 都要放行它".format(plan.branch_lan))

    L = header(name, dev["model"], "出口路由器（NAT + OSPF + 默认路由）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name, domain=True) + ["!"]
    routed_nets: List[str] = []
    for peer in core_peers:
        p = plan.port_of[(name, peer)]
        my_ip, _ = plan.p2p_pair(name, peer)
        net = plan.p2p_map[(name, peer) if name < peer else (peer, name)]
        L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
              " ip address {} {}".format(my_ip, _netmask_of(net)),
              " ip nat inside", " no shutdown", "!"]
        routed_nets.append(_wildcard(net))
    if isp_linked:
        wan_ip = _ip_of(ISP_WAN_NET, 2)
        isp_ip = _ip_of(ISP_WAN_NET, 1)
        wan_port = plan.port_of[(name, isp)]
        L += ["interface {}".format(wan_port), " description TO-{}".format(isp.upper()),
              " switchport mode access", " switchport access vlan 90",
              " spanning-tree portfast", " no cdp enable", " no shutdown", "!",
              "interface Vlan90", " description TO-{}".format(isp.upper()),
              " ip address {} {}".format(wan_ip, _netmask_of(ISP_WAN_NET)),
              " ip nat outside", " ip access-group WAN-IN in", " no shutdown", "!"]
    if plan.loopback.get(name):
        L += ["interface Loopback0", " description MANAGEMENT",
              " ip address {} 255.255.255.255".format(plan.loopback[name]), "!"]

    L += ["! NAT 只转换去外网的业务流量；去分校区（自己的站点）与管理段的流量不转换",
          "ip access-list extended NAT-OK"]
    if branch:
        L += [" deny ip any {}".format(_wildcard(plan.branch_lan))]
    for v in plan.business_vlans:
        L += [" permit ip {} any".format(_wildcard(plan.vlan_subnets[v]))]
    if isp_linked:
        wan_ip = _ip_of(ISP_WAN_NET, 2)
        L += ["!", "ip route 0.0.0.0 0.0.0.0 {}".format(_ip_of(ISP_WAN_NET, 1))]
        L += ["!",
              "! PT 不接受以 Vlan90 作为 overload 的出口，用地址池指定同一个地址",
              "ip nat pool WAN {} {} netmask 255.255.255.252".format(wan_ip, wan_ip),
              "ip nat inside source list NAT-OK pool WAN overload"]
        if branch:
            L += ["!", "! 去分校区网段交给 ISP（ISP 上有更精确的 /24 路由接力）",
                  "ip route {} {} {}".format(
                      plan.branch_lan.rsplit("/", 1)[0], _netmask_of(plan.branch_lan),
                      _ip_of(ISP_WAN_NET, 1))]
    else:
        L += ["!", "! 设计里没有（或未连接）ISP 路由器：出口没有上联，内网暂时出不了外网"]
    L += ["!"] + _wan_acl(plan, branch is not None) + ["!"]
    L += ["! OSPF 只通告互联链路与环回口；默认路由由核心上的浮动静态承担，不由 OSPF 下发",
          "router ospf 1"]
    for net in routed_nets:
        L += [" network {} area 0".format(net)]
    if plan.loopback.get(name):
        L += [" network {} 0.0.0.0 area 0".format(plan.loopback[name])]
    L += tail_lines(MGMT_ACL)
    return L


def _isp_router(name: str, plan: _Plan) -> List[str]:
    dev = plan.devices[name]
    edge = plan.edges[0] if plan.edges else None
    edge_linked = edge and any(p == edge for p, _ in plan.adj[name])
    branch = plan.branches[0] if plan.branches and any(
        p == plan.branches[0] for p, _ in plan.adj[name]) else None
    ext_servers = [peer for peer, _ in plan.adj[name] if role_of(plan.devices[peer]) == "server"]

    ports_doc = plan.ports_doc(name)
    notes = [
        "型号必须是 ISR4331：2911 不被 NC 支持，会被列成 Unsupported 拉低健康度",
        "回校内的静态路由让 NC 能 ping 到本机，不能省",
    ]
    L = header(name, dev["model"], "模拟运营商（外网）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name, domain=True) + ["!"]
    if edge_linked:
        p = plan.port_of[(name, edge)]
        # ISP 侧出口互联同样是 4331 二层口（Gi0/1/x）：划 Vlan90，地址配 SVI 上
        L += ["interface {}".format(p), " description TO-{}".format(edge.upper()),
              " switchport mode access", " switchport access vlan 90",
              " spanning-tree portfast", " no shutdown", "!",
              "interface Vlan90", " description TO-{}".format(edge.upper()),
              " ip address {} {}".format(_ip_of(ISP_WAN_NET, 1), _netmask_of(ISP_WAN_NET)),
              " no shutdown", "!"]
        L += ["!", "ip route 192.168.0.0 255.255.0.0 {}".format(_ip_of(ISP_WAN_NET, 2))]
    if branch:
        # 分校区互联走二层口 + Vlan91（PT 的 ISR4331 实测套路）
        p = plan.port_of[(name, branch)]
        L += ["interface {}".format(p), " description TO-{}".format(branch.upper()),
              " switchport mode access", " switchport access vlan 91", " no shutdown", "!",
              "interface Vlan91", " description TO-{}".format(branch.upper()),
              " ip address {} {}".format(
                  _ip_of(BRANCH_WAN_NET, 1), _netmask_of(BRANCH_WAN_NET)),
              " no shutdown", "!"]
        L += ["!", "ip route {} {} {}".format(
            plan.branch_lan.rsplit("/", 1)[0], _netmask_of(plan.branch_lan),
            _ip_of(BRANCH_WAN_NET, 2))]
    for srv in ext_servers:
        p = plan.port_of[(name, srv)]
        idx = ext_servers.index(srv) + 10
        L += ["interface {}".format(p), " description TO-{}".format(srv.upper()),
              " ip address 203.0.113.1 255.255.255.0", " no shutdown", "!"]
        L += ["! {} 建议静态地址 203.0.113.{}，网关 203.0.113.1".format(srv, idx)]
    L += tail_lines(MGMT_ACL)
    return L


def _branch_router(name: str, plan: _Plan) -> List[str]:
    dev = plan.devices[name]
    isp = plan.isps[0] if plan.isps and any(
        p == plan.isps[0] for p, _ in plan.adj[name]) else None
    branch_switches = [peer for peer, _ in plan.adj[name] if role_of(plan.devices[peer]) == "access"]
    branch_pcs = [peer for peer, _ in plan.adj[name]
                  if role_of(plan.devices[peer]) in TERMINAL_ROLES]

    lan_net = plan.branch_lan
    lan_gw = _ip_of(lan_net, 1)
    ports_doc = plan.ports_doc(name)
    notes = [
        "分校区上外网走自己的 NAT 和默认路由（不经过主校区）",
        "NAT 只转换去外网的流量：去主校区的流量不转换（否则 ISP 会把 /16 全引回主校区）",
    ]
    L = header(name, dev["model"], "分校区路由器（LAN + NAT + 到主校区静态路由）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name, domain=True) + ["!"]

    wan_ip: Optional[str] = None
    if isp:
        p = plan.port_of[(name, isp)]
        wan_ip = _ip_of(BRANCH_WAN_NET, 2)
        # 分校区 WAN 侧同样是 4331 二层口：划 Vlan91，地址配 SVI 上（与 ISP 侧对称）
        L += ["interface {}".format(p), " description TO-{}".format(isp.upper()),
              " switchport mode access", " switchport access vlan 91",
              " spanning-tree portfast", " no shutdown", "!",
              "interface Vlan91", " description TO-{}".format(isp.upper()),
              " ip address {} {}".format(wan_ip, _netmask_of(BRANCH_WAN_NET)),
              " ip nat outside", " no shutdown", "!"]
    if branch_switches:
        p = plan.port_of[(name, branch_switches[0])]
        L += ["interface {}".format(p), " description TO-{}".format(branch_switches[0].upper()),
              " ip address {} {}".format(lan_gw, _netmask_of(lan_net)),
              " ip nat inside", " no shutdown", "!"]
    elif branch_pcs:
        p = plan.port_of[(name, branch_pcs[0])]
        L += ["interface {}".format(p), " description TO-{}".format(branch_pcs[0].upper()),
              " ip address {} {}".format(lan_gw, _netmask_of(lan_net)),
              " ip nat inside", " no shutdown", "!"]
    if isp:
        isp_ip = _ip_of(BRANCH_WAN_NET, 1)
        L += ["!", "! 到主校区走 ISP 的物理路径（明文互联；IPsec/GRE 在 PT 里做不成，见配置文档）",
              "ip route 192.168.0.0 255.255.0.0 {}".format(isp_ip),
              "!", "! 分校区上外网走自己的默认路由",
              "ip route 0.0.0.0 0.0.0.0 {}".format(isp_ip), "!"]
    else:
        L += ["!", "! 设计里没有（或未连接）ISP：分校区与主校区、外网都暂不通（见设计校验提示）"]
    L += ["!", "! NAT 只转换去外网的流量；去主校区的流量不转换",
          "ip access-list extended NAT-OK",
          " deny ip {} 192.168.0.0 0.0.255.255".format(_wildcard(lan_net)),
          " permit ip {} any".format(_wildcard(lan_net))]
    if wan_ip:
        L += ["!", "ip nat pool WAN {} {} netmask 255.255.255.252".format(wan_ip, wan_ip),
              "ip nat inside source list NAT-OK pool WAN overload"]
    branch_acl = [
        "! 管理面限源（分校区）：本校区网段 + 主校区管理网段（NC 经 ISP 过来）",
        "ip access-list standard MGMT-ONLY",
        " permit {}".format(_wildcard(lan_net)),
        " permit 192.168.10.0 0.0.0.255",
    ]
    L += tail_lines(branch_acl)
    return L


def _branch_switch(name: str, plan: _Plan) -> List[str]:
    """分校区接入交换机（v2 SW-BRANCH 模式）：单网段走默认 VLAN 1，管理地址也在 VLAN 1。"""
    dev = plan.devices[name]
    uplinks = [peer for peer, _ in plan.adj[name] if role_of(plan.devices[peer]) == "branch"]
    term_ports = [(peer, plan.port_of[(name, peer)]) for peer, _ in plan.adj[name]
                  if role_of(plan.devices[peer]) in TERMINAL_ROLES]
    lan_net = plan.branch_lan
    lan_gw = _ip_of(lan_net, 1)

    ports_doc = ["{} -> {}（上行）".format(
        short_port(plan.port_of[(name, p)]), p) for p in uplinks]
    ports_doc += ["{} -> {}（终端）".format(short_port(p), peer) for peer, p in term_ports]
    notes = [
        "分校区只有一个网段，全部走默认 VLAN 1，管理地址也在 VLAN 1 上",
        "管理面限源多放行主校区管理网段：NC 从主校区经 ISP 过来，配置贴完即可纳管",
    ]
    L = header(name, dev["model"], "分校区接入交换机（二层）", ports_doc, notes)
    L += ["enable", "configure terminal", "!"] + identity(name) + ["!",
          "spanning-tree mode rapid-pvst", "!"]
    for peer in uplinks:
        p = plan.port_of[(name, peer)]
        L += ["interface {}".format(p), " description TO-{}".format(peer.upper()), "!"]
    for peer, p in term_ports:
        L += ["interface {}".format(p), " description TO-{}".format(peer.upper()),
              " spanning-tree portfast", "!"]
    L += unused_block_2960(plan.ports[name].used) + ["!"]
    branch_switch_index = [n for n in plan.access if plan.devices[n].get("_branch_switch")].index(name)
    L += ["interface Vlan1", " ip address {} {}".format(
              _ip_of(lan_net, 3 + branch_switch_index), _netmask_of(lan_net)),
          " no shutdown", "!",
          "ip default-gateway {}".format(lan_gw)]
    branch_acl = [
        "! 管理面限源（分校区）：本校区网段 + 主校区管理网段（NC 经 ISP 过来）",
        "ip access-list standard MGMT-ONLY",
        " permit {}".format(_wildcard(lan_net)),
        " permit 192.168.10.0 0.0.0.255",
    ]
    L += tail_lines(branch_acl)
    return L


def _terminal_note(name: str, plan: _Plan) -> str:
    dev = plan.devices[name]
    if dev.get("_ext_terminal"):
        idx = sorted(n for n, d in plan.devices.items()
                     if d.get("_ext_terminal")).index(name) + 10
        return (
            "! {} 是外网服务器，不需要 CLI 配置。\n"
            "! 在 PT 里：静态地址 203.0.113.{}，网关 203.0.113.1（ISP 路由器的内测口）。\n"
        ).format(name, idx)
    if dev.get("_branch_terminal"):
        subnet = plan.branch_lan
        if role_of(dev) == "server":
            return (
                "! {} 是服务器，不需要 CLI 配置。\n"
                "! 建议静态地址 {}（网关 {}）。\n"
            ).format(name, _ip_of(subnet, 11), _ip_of(subnet, 1))
        return (
            "! {} 是终端，不需要 CLI 配置。\n"
            "! 在 PT 里：IP 配 {} 网段（如 {}），网关 {}（分校区网段）。\n"
        ).format(name, subnet, _ip_of(subnet, 21), _ip_of(subnet, 1))
    vlan = int(dev.get("access_vlan") or 0)
    subnet = plan.vlan_subnets.get(vlan)
    if subnet and role_of(dev) != "server":
        return (
            "! {} 是终端，不需要 CLI 配置。\n"
            "! 在 PT 里：IP 配 {} 网段（如 {}），网关 {}，DNS 可填 192.168.50.11。\n"
            "! 在 PC 的 Desktop > IP Configuration 里设置。\n"
        ).format(name, subnet, _ip_of(subnet, 21), _ip_of(subnet, 1))
    if subnet:
        return (
            "! {} 是服务器，不需要 CLI 配置。\n"
            "! 建议静态地址 {}（网关 {}）；提供 DNS 服务的话把地址告知各网段。\n"
        ).format(name, _ip_of(subnet, 11), _ip_of(subnet, 1))
    return "! {} 接入后未规划业务 VLAN（不经过接入交换机），请确认接线和 VLAN 规划。\n".format(name)


# --------------------------------------------------------------------------- #
# 设计校验 warnings + 总入口
# --------------------------------------------------------------------------- #
def _design_warnings(plan: _Plan) -> List[str]:
    warns: List[str] = []
    if len(plan.cores) == 1:
        warns.append("单核心部署：核心是单点故障，建议条件允许时部署两台核心互备（HSRP）")
    if len(plan.cores) == 2:
        core_links = [l for l in plan.links if {l["source"], l["target"]} == set(plan.cores)]
        if not core_links:
            warns.append("两台核心之间没有链路：HSRP 心跳与 VLAN 互备不通，建议在两核心间加 trunk")
    if not plan.edges:
        warns.append("设计里没有出口路由器：内网可以互访，但无法访问外网")
    else:
        edge = plan.edges[0]
        if not plan.isps:
            warns.append("出口路由器没有连接 ISP 路由器：外网侧不通")
        elif not any({l["source"], l["target"]} == {edge, plan.isps[0]} for l in plan.links):
            warns.append("出口路由器与 ISP 路由器都在设计里但没有连线")
        if not any(role_of(plan.devices[p]) == "core" for p, _ in plan.adj[edge]):
            warns.append("出口路由器没有连接任何核心交换机：内网流量到不了出口")
    for name in plan.access:
        if plan.devices[name].get("_branch_switch"):
            continue  # 分校区交换机按分校区模板生成，不接主校区核心是正常的
        if not any(role_of(plan.devices[peer]) in SWITCH_ROLES for peer, _ in plan.adj[name]):
            warns.append("接入交换机 {} 没有连接核心交换机：它下面的终端出不了自己网段".format(name))
    if plan.branches:
        branch = plan.branches[0]
        if not plan.isps:
            warns.append("有分校区但没有 ISP 路由器：分校区与主校区/外网都不通")
        elif not any(role_of(plan.devices[p]) == "isp" for p, _ in plan.adj[branch]):
            warns.append("分校区路由器没有连接 ISP 路由器")
    if not plan.access:
        warns.append("设计里没有接入交换机：终端应该接到接入层")
    return warns


_GLOBAL_CMD_PREFIXES = (
    "ip route", "ip nat inside source", "ip nat outside source", "ip nat pool",
    "access-list", "ip access-list", "router ", "line ", "hostname ",
    "enable secret", "username ", "no ip domain-lookup", "ip domain-name",
    "vlan ", "spanning-tree mode", "ip dhcp ", "errdisable ", "ip default-gateway",
    "ip routing",
)


def _ensure_section_exits(text: str) -> str:
    """接口段之后显式补 exit——PT 在接口模式下会静默丢弃全局命令（真 IOS 会接受）。

    模板以 `!` 分隔段（注释不会退出接口模式），这里做一次后处理保证每段
    interface 后、第一条顶格全局命令前都有 exit。
    """
    lines = text.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    in_interface = False
    for line in lines:
        if line.startswith("interface "):
            in_interface = True
            out.append(line)
            continue
        if in_interface:
            if line.strip() == "exit":
                in_interface = False
                out.append(line)
                continue
            if (
                line
                and not line.startswith((" ", "!"))
                and line.startswith(_GLOBAL_CMD_PREFIXES)
            ):
                out.append("exit")
                in_interface = False
        out.append(line)
    return "\n".join(out)


def generate_configs(design: Dict[str, Any]) -> Dict[str, Any]:
    """设计文档 -> {设备名: CLI 文本} + warnings。非法设计抛 DesignError（中文）。"""
    plan = _Plan(design)
    configs: Dict[str, str] = {}

    for name in plan.access:
        if plan.devices[name].get("_branch_switch"):
            configs[name] = "\n".join(_branch_switch(name, plan)) + "\n"
        else:
            configs[name] = "\n".join(_access_switch(name, plan)) + "\n"
    for i, name in enumerate(plan.cores):
        side = "A" if i == 0 else "B"
        configs[name] = "\n".join(_core_switch(name, plan, side)) + "\n"
    if plan.edges:
        configs[plan.edges[0]] = "\n".join(_edge_router(plan.edges[0], plan)) + "\n"
    if plan.isps:
        configs[plan.isps[0]] = "\n".join(_isp_router(plan.isps[0], plan)) + "\n"
    if plan.branches:
        configs[plan.branches[0]] = "\n".join(_branch_router(plan.branches[0], plan)) + "\n"
    for name, dev in plan.devices.items():
        if role_of(dev) in TERMINAL_ROLES:
            configs[name] = _terminal_note(name, plan)

    # 后处理：接口段后自动补 exit（PT 接口模式静默丢弃全局命令，见 docs 报错对照表）
    configs = {name: _ensure_section_exits(text) for name, text in configs.items()}
    return {"configs": configs, "warnings": _design_warnings(plan)}
