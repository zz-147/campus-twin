# -*- coding: utf-8 -*-
"""拓扑规划 Agent（topology_plan）：把自然语言需求变成可保存的校园网拓扑设计草案。

产出是一个 ``save_topology_draft`` 确认卡片（params 携带完整设计 JSON）：
用户点确认 → ActionExecutor POST /api/topology-design 存为草案（不动 3D 场景）→
用户在「拓扑管理 → 拓扑规划」画布里查看/修改，再"生成配置"或"应用到场景"。

生成路径（两层）：
1. LLM：provider 可用且非 mock 时，让模型按 schema 输出 JSON（失败自动降级）；
2. 启发式：关键词解析（几栋楼/双核心/分校区/无线/服务器），离线 mock provider
   和无 key 环境下也能出合理草案（答辩演示不依赖网络）。

设计约束与后端生成器对齐：核心 ≤2（两台自动 HSRP）、出口/ISP/分校区各 ≤1、
命名前缀 SW-/RTR-/PC-/SRV-/AP-（后端 save_design 会再校验一遍）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from app.agent.roles.base import ActionDraft, BaseRole, RoleContext, RoleResult

#: 校园网常见楼栋命名（按顺序取用）
BUILDING_NAMES = ("教学楼", "实验楼", "办公楼", "宿舍楼", "图书馆", "食堂")
#: 楼栋 → 接入交换机命名段
_BUILDING_CODES = {"教学楼": "JX", "实验楼": "SYS", "办公楼": "BG",
                   "宿舍楼": "SS", "图书馆": "TSG", "食堂": "SC", "分校区": "BR"}

_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}

#: 设计 schema（LLM 提示与本地校验共用）
_DESIGN_SCHEMA_HINT = """{
  "buildings": [{"id": "b1", "name": "教学楼"}],
  "devices": [
    {"name": "SW-CORE-A", "role": "core", "building_id": "b1", "x": 380, "y": 220},
    {"name": "SW-JX", "role": "access", "building_id": "b1", "x": 200, "y": 380},
    {"name": "PC-1", "role": "pc", "building_id": "b1", "x": 140, "y": 500}
  ],
  "links": [{"source": "SW-CORE-A", "target": "SW-JX", "type": "trunk"}]
}"""

_ALLOWED_ROLES = ("core", "access", "edge", "isp", "branch", "pc", "server", "ap")
_ROLE_PREFIX = {"core": "SW", "access": "SW", "edge": "RTR", "isp": "RTR",
                "branch": "RTR", "pc": "PC", "server": "SRV", "ap": "AP"}


class TopologyPlanRole(BaseRole):
    """拓扑规划子 Agent：自然语言 → 设计草案 JSON → 确认卡片。"""

    name = "topology_plan"
    label = "拓扑规划"
    allowed_tools = ("get_scene", "get_topology", "get_devices", "search_knowledge")

    def run(self, ctx: RoleContext) -> RoleResult:
        started = self._start()
        scene = self._safe_scene(ctx)
        mode = "heuristic"
        design: Optional[Dict[str, Any]] = None
        llm_error = ""

        provider = getattr(ctx, "provider", None)
        if provider is not None:
            try:
                info = provider.info()
                if getattr(info, "provider", "") != "mock":
                    design, llm_error = self._design_with_llm(ctx, provider, scene)
            except Exception as exc:  # noqa: BLE001 - LLM 失败自动降级启发式
                llm_error = str(exc)[:200]

        if design is not None:
            ok, error = self._validate_local(design)
            if not ok:
                # LLM 产出不合法 → 丢弃，降级启发式模板（给用户一个可用的草案）
                llm_error = "invalid_design: {}".format(error)
                design = None
            else:
                mode = "llm"
        if design is None:
            design = self._design_heuristic(ctx.question, scene)
            ok, error = self._validate_local(design)
            if not ok:
                return self._finish(
                    ctx, started,
                    "生成的设计草案没通过本地校验：{}。请换个说法再试（例如："
                    "「帮我设计一个两栋楼、双核心、带分校区的校园网拓扑」）。".format(error),
                    error="invalid_design: {}".format(error),
                )

        summary = self._summarize(design)
        confirm_text = (
            "保存拓扑规划草案：{}。确认后到「拓扑管理 → 拓扑规划」画布查看，"
            "可在那里生成 PT 配置或应用到 3D 场景。".format(summary)
        )
        answer = self._answer(design, scene, mode, llm_error)
        return self._finish(
            ctx, started, answer,
            actions=[ActionDraft(
                type="save_topology_draft",
                params={"design": design},
                confirm_text=confirm_text,
                danger=False,
            )],
            data={
                "devices": len(design.get("devices") or []),
                "links": len(design.get("links") or []),
                "mode": mode,
                "llm_error": llm_error,
            },
        )

    # ------------------------------------------------------------------ #
    # LLM 路径
    # ------------------------------------------------------------------ #
    def _design_with_llm(
        self, ctx: RoleContext, provider: Any, scene: Dict[str, Any]
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        building_lines = "；".join(
            "{}（{}）".format(b.get("name"), b.get("id"))
            for b in (scene.get("buildings") or []) if isinstance(b, dict)
        ) or "（当前场景还没有楼栋）"
        system = (
            "你是校园网拓扑规划助手。根据用户需求输出一个校园网拓扑设计 JSON，"
            "字段：%s\n"
            "硬性约束：core 角色 1~2 台（两台时名字 SW-CORE-A/SW-CORE-B）；"
            "edge/isp/branch 各最多 1 台；access 数量=楼栋数；每栋楼至少 1 台接入交换机"
            "和 1~2 台 PC；终端 role 用 pc/server/ap。\n"
            "命名前缀：核心与接入 SW- 开头、路由器 RTR- 开头、终端 PC-/SRV-/AP- 开头。\n"
            "链路 type：交换机↔交换机=trunk；路由器↔核心=routed；其余留空。\n"
            "x/y 是画布坐标（0~1000 / 0~560），按层次排布：路由器在上（y≈80）、"
            "核心在中（y≈220）、接入在下（y≈380）、终端在底（y≈500）。\n"
            "只输出 JSON，不要解释。" % _DESIGN_SCHEMA_HINT
        )
        user = "用户需求：{}\n当前 3D 场景楼栋（命名可参考）：{}".format(
            ctx.question, building_lines)
        try:
            message = provider.chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                tools=None,
            )
        except Exception as exc:  # noqa: BLE001 - 降级启发式
            return None, str(exc)[:200]
        content = (getattr(message, "content", "") or "").strip()
        if not content:
            return None, "empty_response"
        design = _extract_json(content)
        if design is None:
            return None, "json_parse_failed"
        return design, ""

    # ------------------------------------------------------------------ #
    # 启发式路径（mock provider / 无 key / LLM 失败）
    # ------------------------------------------------------------------ #
    def _design_heuristic(self, question: str, scene: Dict[str, Any]) -> Dict[str, Any]:
        text = question or ""
        n_buildings = self._parse_building_count(text)
        dual_core = bool(re.search(r"双核心|两台核心|两个核心|核心互备|冗余", text))
        has_branch = bool(re.search(r"分校区|分校|第二校区|新校区", text))
        has_internet = bool(re.search(r"出口|外网|上网|互联网|NAT|网络边界", text)) or has_branch
        has_server = bool(re.search(r"服务器|WEB|DNS|SRV", text))
        has_ap = bool(re.search(r"无线|AP|Wi-?Fi|WiFi", text))
        has_ext_server = has_internet

        devices: List[Dict[str, Any]] = []
        links: List[Dict[str, str]] = []
        buildings: List[Dict[str, str]] = []
        branch_devices: List[str] = []

        if dual_core:
            devices.append(_dev("SW-CORE-A", "core", "b-main", 380, 220))
            devices.append(_dev("SW-CORE-B", "core", "b-main", 620, 220))
            links.append(_link("SW-CORE-A", "SW-CORE-B", "trunk"))
            core_names = ["SW-CORE-A", "SW-CORE-B"]
        else:
            devices.append(_dev("SW-CORE-A", "core", "b-main", 480, 220))
            core_names = ["SW-CORE-A"]

        if has_internet:
            devices.append(_dev("RTR-EDGE", "edge", "b-main", 500, 80))
            for core in core_names:
                links.append(_link(core, "RTR-EDGE", "routed"))
            devices.append(_dev("RTR-ISP", "isp", "b-wan", 860, 80))
            links.append(_link("RTR-EDGE", "RTR-ISP", ""))

        campus_codes = _BUILDING_CODES
        y_access, y_term = 380, 500
        for i in range(n_buildings):
            if i == 0:
                bid, label, code = "b-main", "教学楼", "JX"
            else:
                label = BUILDING_NAMES[i] if i < len(BUILDING_NAMES) else "楼栋{}".format(i)
                bid = "b-{}".format(i)
                code = campus_codes.get(label, "B{}".format(i))
            if not any(b["id"] == bid for b in buildings):
                buildings.append({"id": bid, "name": label})
            sw_name = "SW-{}1".format(code)
            x = 160 + (i % 3) * 260
            devices.append(_dev(sw_name, "access", bid, x, y_access))
            for core in core_names:
                links.append(_link(core, sw_name, "trunk"))
            for k in range(2):
                pc = "PC-{}{}".format(code, k + 1)
                devices.append(_dev(pc, "pc", bid, x - 60 + k * 120, y_term))
                links.append(_link(sw_name, pc, ""))
            if has_ap:
                ap = "AP-{}1".format(code)
                devices.append(_dev(ap, "ap", bid, x, y_access - 60))
                links.append(_link(sw_name, ap, ""))

        if has_server:
            devices.append(_dev("SRV-WEB", "server", "b-main", 480, 120))
            links.append(_link(core_names[0], "SRV-WEB", ""))

        if has_branch:
            buildings.append({"id": "b-branch", "name": "分校区"})
            devices.append(_dev("RTR-BRANCH", "branch", "b-branch", 860, 300))
            if devices_has("RTR-ISP", devices):
                links.append(_link("RTR-ISP", "RTR-BRANCH", ""))
            devices.append(_dev("SW-BR", "access", "b-branch", 860, 420))
            links.append(_link("RTR-BRANCH", "SW-BR", ""))
            branch_devices = ["SW-BR"]
            devices.append(_dev("PC-BR1", "pc", "b-branch", 800, 520))
            links.append(_link("SW-BR", "PC-BR1", ""))
            devices.append(_dev("PC-BR2", "pc", "b-branch", 920, 520))
            links.append(_link("SW-BR", "PC-BR2", ""))

        if has_ext_server and devices_has("RTR-ISP", devices):
            devices.append(_dev("SRV-WEB-EXT", "server", "b-wan", 960, 120))
            links.append(_link("RTR-ISP", "SRV-WEB-EXT", ""))
        if has_internet and not any(b["id"] == "b-wan" for b in buildings):
            buildings.append({"id": "b-wan", "name": "外网区"})

        return {"buildings": buildings, "devices": devices, "links": links, "vlan_plan": []}

    def _parse_building_count(self, text: str) -> int:
        m = re.search(r"(\d+)\s*栋", text)
        if m:
            return max(1, min(5, int(m.group(1))))
        for cn, val in _CN_NUM.items():
            if re.search(r"{}\s*栋".format(cn), text):
                return val
        if re.search(r"分校区|分校|第二校区", text):
            return 2  # 主校区 + 分校区
        return 1

    # ------------------------------------------------------------------ #
    # 校验 / 输出辅助
    # ------------------------------------------------------------------ #
    def _validate_local(self, design: Dict[str, Any]) -> Tuple[bool, str]:
        devices = design.get("devices") or []
        if not devices:
            return False, "设计里没有任何设备"
        names = set()
        for d in devices:
            name = str(d.get("name") or "")
            role = str(d.get("role") or "")
            if role not in _ALLOWED_ROLES:
                return False, "设备 {} 的角色 {} 非法".format(name, role)
            prefix = _ROLE_PREFIX.get(role, "")
            if prefix and not name.startswith(prefix + "-"):
                return False, "设备 {} 的名字前缀与角色 {} 不匹配".format(name, role)
            if name in names:
                return False, "设备重名：{}".format(name)
            names.add(name)
        links = design.get("links") or []
        for l in links:
            if str(l.get("source")) not in names or str(l.get("target")) not in names:
                return False, "链路引用了不存在的设备：{} - {}".format(
                    l.get("source"), l.get("target"))
        building_ids = {str(b.get("id")) for b in (design.get("buildings") or [])}
        for d in devices:
            bid = d.get("building_id")
            if bid and str(bid) not in building_ids:
                return False, "设备 {} 的楼栋 {} 未定义".format(d.get("name"), bid)
        return True, ""

    def _safe_scene(self, ctx: RoleContext) -> Dict[str, Any]:
        try:
            scene = ctx.call_tool(self.toolkit, "get_scene")
            return scene if isinstance(scene, dict) else {}
        except Exception:  # noqa: BLE001 - 场景拿不到不影响规划
            return {}

    def _summarize(self, design: Dict[str, Any]) -> str:
        devices = design.get("devices") or []
        by_role: Dict[str, int] = {}
        for d in devices:
            role = str(d.get("role"))
            by_role[role] = by_role.get(role, 0) + 1
        parts = []
        label_map = {"core": "核心", "access": "接入交换机", "edge": "出口路由器",
                     "isp": "ISP", "branch": "分校区路由器", "pc": "PC",
                     "server": "服务器", "ap": "无线 AP"}
        for role in ("core", "access", "edge", "isp", "branch", "server", "ap", "pc"):
            if by_role.get(role):
                parts.append("{}台{}".format(by_role[role], label_map[role]))
        buildings = design.get("buildings") or []
        building_txt = "，覆盖 {} 个楼栋".format(len(buildings)) if buildings else ""
        return "{}（{}）{}".format(
            len(devices), "+".join(parts), building_txt
        ) + "，共 {} 条链路".format(len(design.get("links") or []))

    def _answer(self, design: Dict[str, Any], scene: Dict[str, Any],
                mode: str, llm_error: str) -> str:
        lines = ["## 拓扑规划草案", ""]
        lines.append("生成方式：{}。".format(
            "大模型按需求定制" if mode == "llm" else "内置校园网模板（关键词解析）"))
        if mode == "heuristic" and llm_error:
            lines.append("（大模型生成未成功：{}，已用模板方案兜底）".format(llm_error))
        lines.append("")
        buildings = design.get("buildings") or []
        if buildings:
            lines.append("**楼栋**：" + "、".join(str(b.get("name")) for b in buildings))
            lines.append("")
        lines.append("| 设备 | 角色 | 楼栋 |")
        lines.append("|---|---|---|")
        building_names = {str(b.get("id")): str(b.get("name")) for b in buildings}
        for d in design.get("devices") or []:
            role_label = {"core": "核心交换机", "access": "接入交换机", "edge": "出口路由器",
                          "isp": "ISP 路由器", "branch": "分校区路由器", "pc": "PC",
                          "server": "服务器", "ap": "无线 AP"}.get(str(d.get("role")), "")
            lines.append("| {} | {} | {} |".format(
                d.get("name"), role_label,
                building_names.get(str(d.get("building_id")), "—")))
        lines.append("")
        lines.append("链路 {} 条；VLAN 与 IP 地址规划将在生成配置时自动完成"
                     "（管理 VLAN 10 / 业务 VLAN 按接入交换机分配 / 三层互联 10.0.0.0/24 段）。"
                     .format(len(design.get("links") or [])))
        lines.append("")
        real_count = len(scene.get("buildings") or [])
        if real_count:
            lines.append("说明：当前 3D 场景已有 {} 个楼栋；本方案应用后设备以 pending 状态"
                         "进入场景，不影响现有设备。".format(real_count))
        lines.append("")
        lines.append("**下一步**：点下方确认卡片保存草案 → 到「拓扑管理 → 拓扑规划」"
                     "查看/调整 → 生成 PT 配置（每台设备可复制的 CLI）→ 照配置在 PT 里搭建 → "
                     "NC 自动发现后确认纳管。")
        return "\n".join(lines)


def _dev(name: str, role: str, building_id: str, x: float, y: float) -> Dict[str, Any]:
    return {"name": name, "role": role, "building_id": building_id,
            "x": x, "y": y, "vlans": [], "access_vlan": None}


def _link(source: str, target: str, ltype: str) -> Dict[str, str]:
    return {"source": source, "target": target, "type": ltype}


def devices_has(name: str, devices: List[Dict[str, Any]]) -> bool:
    return any(d.get("name") == name for d in devices)


def _extract_json(content: str) -> Optional[Dict[str, Any]]:
    """从模型输出里提取第一个 JSON 对象（兼容 ```json 围栏）。"""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.DOTALL)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        start = content.find("{")
        end = content.rfind("}")
        if start < 0 or end <= start:
            return None
        candidate = content[start:end + 1]
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
