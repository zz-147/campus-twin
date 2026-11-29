# -*- coding: utf-8 -*-
"""拓扑搭建助手：设计文档服务（存储 / 校验 / 生成 / 应用到 3D 场景）。

设计文档（topology_design 表，单行 JSON）：
- ``devices``  ：{name, role, model, building_id, x, y, vlans, access_vlan}
- ``links``    ：{source, target, type=trunk|routed}（type 可省略，生成器按角色推断）
- ``buildings``：{id, name}（应用到 3D 场景时建楼）
- ``vlan_plan``：{vlan_id, name, subnet}（可省略，生成器按接入交换机自动分配）
- ``generated_configs``：生成后的 {设备名: CLI 文本}
- ``warnings``        ：生成器的设计校验提示

与 scene_config 的关系：应用（apply）时把设计的楼栋/设备写进 3D 场景
（SceneService.add_building / upsert_device，设备 status=pending）——学生照生成
的配置在 PT 里搭建，NC 自动发现后走现有"新设备确认"横幅流程进正式场景。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional

from app.design_generator import (
    ROLE_MODEL,
    ROLE_TO_SCENE_TYPE,
    DesignError,
    generate_configs,
)
from app.design_lint import lint_configs
from app.store import Store

logger = logging.getLogger("campus_twin.topology_design")

_NAME_RE = re.compile(r"^(PC|SW|SRV|AP|RTR|NC)-[A-Za-z0-9\-]{1,31}$")

#: 画布坐标 → 场景世界坐标（SVG viewBox 1000x560 → 场景 x∈[-260,260], z∈[-180,180]）
CANVAS_W = 1000.0
CANVAS_H = 560.0
WORLD_SPAN_X = 520.0
WORLD_SPAN_Z = 360.0


class TopologyDesignService:
    """拓扑设计文档的读写/生成/应用（写操作统一 version+1 + 审计）。"""

    def __init__(self, store: Store, scene: Any = None) -> None:
        self.store = store
        self.scene = scene  # SceneService；测试可传 None（不测 apply）

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def get_design(self) -> Dict[str, Any]:
        """当前设计草案；未保存过返回空骨架。"""
        document = self.store.load_topology_design()
        if document is None:
            return {
                "version": 0,
                "exists": False,
                "updated_by": None,
                "source": None,
                "buildings": [],
                "devices": [],
                "links": [],
                "vlan_plan": [],
                "generated_configs": None,
                "warnings": [],
            }
        document["exists"] = True
        document.setdefault("buildings", [])
        document.setdefault("devices", [])
        document.setdefault("links", [])
        document.setdefault("vlan_plan", [])
        document.setdefault("generated_configs", None)
        document.setdefault("warnings", [])
        return document

    def has_design(self) -> bool:
        return self.store.load_topology_design() is not None

    # ------------------------------------------------------------------ #
    # 保存草案（画布 / AI 确认后统一入口）
    # ------------------------------------------------------------------ #
    def save_design(self, payload: Dict[str, Any], operator: str, source: str = "manual") -> Dict[str, Any]:
        """校验并保存设计草案（轻校验：结构合法即可存；生成时才做完整性校验）。"""
        design = self._validate(payload)
        design["source"] = source
        design["updated_by"] = operator
        design["generated_configs"] = None  # 设计变了，旧配置作废
        design["warnings"] = []
        document = self._commit(design, operator, "topology.design.save", "topology-design",
                                {"devices": len(design["devices"]),
                                 "links": len(design["links"]),
                                 "source": source})
        return {"ok": True, "version": document["version"], "design": self.get_design()}

    def _validate(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise DesignError("设计必须是一个 JSON 对象")
        devices = payload.get("devices")
        if not isinstance(devices, list) or not devices:
            raise DesignError("设计里至少需要一台设备")
        names = set()
        clean_devices: List[Dict[str, Any]] = []
        for d in devices:
            if not isinstance(d, dict):
                raise DesignError("设备必须是对象")
            name = str(d.get("name") or "").strip()
            role = str(d.get("role") or "").strip()
            if not name or not _NAME_RE.match(name):
                raise DesignError(
                    "设备名 {} 非法：必须是 PC-/SW-/SRV-/AP-/RTR-/NC- 开头".format(name or "(空)")
                )
            if role not in ROLE_TO_SCENE_TYPE:
                raise DesignError(
                    "设备 {} 的角色 {} 非法（可选：{}）".format(
                        name, role, "/".join(ROLE_TO_SCENE_TYPE)
                    )
                )
            if name in names:
                raise DesignError("设备重名：{}".format(name))
            names.add(name)
            clean_devices.append({
                "name": name,
                "role": role,
                "model": str(d.get("model") or ROLE_MODEL.get(role, "")),
                "building_id": d.get("building_id"),
                "x": _num(d.get("x"), 500.0),
                "y": _num(d.get("y"), 280.0),
                "vlans": [int(v) for v in (d.get("vlans") or [])],
                "access_vlan": int(d["access_vlan"]) if d.get("access_vlan") else None,
            })

        links_in = payload.get("links") or []
        clean_links: List[Dict[str, str]] = []
        seen_link = set()
        for l in links_in:
            if not isinstance(l, dict):
                raise DesignError("链路必须是对象")
            a, b = str(l.get("source") or ""), str(l.get("target") or "")
            if a == b:
                raise DesignError("链路两端不能是同一台设备：{}".format(a))
            if a not in names or b not in names:
                raise DesignError("链路引用了不存在的设备：{} - {}".format(a, b))
            key = (a, b) if a < b else (b, a)
            if key in seen_link:
                continue  # 重复链路静默去重
            seen_link.add(key)
            ltype = str(l.get("type") or "")
            if ltype not in ("", "trunk", "routed"):
                raise DesignError("链路类型 {} 非法（trunk/routed）".format(ltype))
            clean_links.append({"source": a, "target": b, "type": ltype})

        buildings_in = payload.get("buildings") or []
        clean_buildings: List[Dict[str, str]] = []
        seen_bid = set()
        for b in buildings_in:
            bid = str(b.get("id") or "").strip()
            bname = str(b.get("name") or "").strip()
            if not bid or not bname:
                raise DesignError("楼栋需要 id 和 name")
            if bid in seen_bid:
                raise DesignError("楼栋 id 重复：{}".format(bid))
            seen_bid.add(bid)
            clean_buildings.append({"id": bid, "name": bname})
        for d in clean_devices:
            bid = d.get("building_id")
            if bid and bid not in seen_bid:
                raise DesignError("设备 {} 的楼栋 {} 不在楼栋清单里".format(d["name"], bid))

        vlan_plan = payload.get("vlan_plan") or []
        clean_vlans: List[Dict[str, Any]] = []
        seen_vid = set()
        for v in vlan_plan:
            vid = int(v.get("vlan_id") or 0)
            if not 1 <= vid <= 4094:
                raise DesignError("VLAN 号越界：{}".format(vid))
            if vid in seen_vid:
                raise DesignError("VLAN 号重复：{}".format(vid))
            seen_vid.add(vid)
            clean_vlans.append({
                "vlan_id": vid,
                "name": str(v.get("name") or "VLAN{}".format(vid)),
                "subnet": str(v.get("subnet") or "192.168.{}.0/24".format(vid)),
            })

        return {
            "buildings": clean_buildings,
            "devices": clean_devices,
            "links": clean_links,
            "vlan_plan": clean_vlans,
        }

    # ------------------------------------------------------------------ #
    # 生成配置
    # ------------------------------------------------------------------ #
    def generate(self, operator: str) -> Dict[str, Any]:
        """对当前设计跑配置生成器（完整性校验在这里做，失败 400 中文报错）。"""
        design = self.store.load_topology_design()
        if design is None:
            raise DesignError("还没有保存设计草案，先在画布里画并保存")
        result = generate_configs(design)
        # 配置预检：对照 PT 已知陷阱规则扫一遍（正常全绿 = 生成器内置规避的机器证明；
        # 学生手改配置后重跑 generate 也能抓出手工引入的问题）
        precheck = lint_configs(result["configs"])
        design["generated_configs"] = result["configs"]
        design["warnings"] = result["warnings"]
        design["precheck"] = precheck
        document = self._commit(design, operator, "topology.design.generate", "topology-design",
                                {"devices": len(result["configs"]),
                                 "warnings": len(result["warnings"]),
                                 "precheck_issues": len(precheck["issues"])})
        logger.info("拓扑配置生成完成：%d 台设备，%d 条提示，预检 %d 条问题（operator=%s）",
                    len(result["configs"]), len(result["warnings"]),
                    len(precheck["issues"]), operator)
        return {"ok": True, "version": document["version"], "design": self.get_design()}

    def lint(self, configs: Dict[str, str]) -> Dict[str, Any]:
        """对任意配置文本跑 PT 陷阱预检（手改/手写配置场景）。"""
        return lint_configs(configs)

    # ------------------------------------------------------------------ #
    # 应用到 3D 场景
    # ------------------------------------------------------------------ #
    def apply_to_scene(self, operator: str) -> Dict[str, Any]:
        """把设计的楼栋/设备写进 3D 场景（设备 status=pending，等 NC 发现后确认）。"""
        if self.scene is None:
            raise DesignError("场景服务不可用")
        design = self.store.load_topology_design()
        if design is None or not design.get("devices"):
            raise DesignError("还没有可应用的设计草案")
        existing = {b["name"]: b["id"] for b in self.scene.get_scene()["buildings"]}
        building_map: Dict[str, str] = {}
        for b in design.get("buildings") or []:
            if b["name"] in existing:
                building_map[b["id"]] = existing[b["name"]]
            else:
                res = self.scene.add_building(operator, name=b["name"], status="confirmed")
                building_map[b["id"]] = res["building"]["id"]

        unassigned = [d for d in design["devices"]
                      if not d.get("building_id") or d["building_id"] not in building_map]
        if unassigned and "_unassigned" not in building_map:
            if "待规划区" in existing:
                building_map["_unassigned"] = existing["待规划区"]
            else:
                res = self.scene.add_building(operator, name="待规划区", status="confirmed")
                building_map["_unassigned"] = res["building"]["id"]

        applied = 0
        for d in design["devices"]:
            bid = building_map.get(d.get("building_id")) or building_map.get("_unassigned")
            if not bid:
                continue
            stype = ROLE_TO_SCENE_TYPE.get(d.get("role"), "switch")
            position = self._device_position(bid)
            self.scene.upsert_device(
                operator,
                building_id=bid,
                name=d["name"],
                device_type=stype,
                position=position,
                status="pending",
                source="manual",
                model=d.get("model") or None,
            )
            applied += 1
        design["applied_at"] = time.time()
        self._commit(design, operator, "topology.design.apply", "topology-design",
                     {"applied": applied})
        logger.info("拓扑设计已应用到 3D 场景：%d 台设备（operator=%s）", applied, operator)
        return {"ok": True, "applied": applied, "design": self.get_design()}

    def _device_position(self, building_id: str) -> Dict[str, float]:
        """设备放进所属楼栋：楼栋中心 + 简单横向排开（碰撞由 scene 自动偏移兜底）。"""
        document = self.scene.get_scene()
        building = next((b for b in document["buildings"] if b["id"] == building_id), None)
        if building is None:
            return {"x": 0.0, "y": 8.0, "z": 0.0}
        count = len(building.get("devices") or [])
        offset = -20.0 + 10.0 * (count % 6)
        return {
            "x": float(building["position"]["x"]) + offset,
            "y": 8.0,
            "z": float(building["position"]["z"]),
        }

    # ------------------------------------------------------------------ #
    # 清空
    # ------------------------------------------------------------------ #
    def clear(self, operator: str) -> Dict[str, Any]:
        design = {
            "buildings": [], "devices": [], "links": [], "vlan_plan": [],
            "generated_configs": None, "warnings": [],
            "source": "manual", "updated_by": operator,
        }
        document = self._commit(design, operator, "topology.design.clear", "topology-design", {})
        return {"ok": True, "version": document["version"], "design": self.get_design()}

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _commit(self, document: Dict[str, Any], operator: str, action: str,
                target: str, detail: Any) -> Dict[str, Any]:
        """版本 +1、落库、写审计（所有写操作统一出口；版本基于已存文档）。"""
        current = self.store.load_topology_design()
        document["version"] = int((current or {}).get("version", 0)) + 1
        document["updated_at"] = time.time()
        self.store.save_topology_design(document)
        self.store.add_audit(operator=operator, action=action, target=target, detail=detail)
        return document


def _num(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
