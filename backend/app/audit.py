# -*- coding: utf-8 -*-
"""操作审计的动作目录。

审计表里存的是代码里的 action 字符串（``incident.ack``、``change.apply`` …）。这里集中
维护两件事：界面上怎么称呼它、它属于哪一类对象（动作族）。

新增写操作时在 :data:`ACTION_LABELS` 里加一行即可。没登记的 action 一样能正常显示和
查询（界面原样显示字符串），只是归不到任何一族；``tests/test_audit.py`` 里有一条
用例会扫源码，发现没登记的 action 就报错。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

ACTION_LABELS: Dict[str, str] = {
    "alert.delete": "删除告警",
    "alert.clear": "清空已恢复告警",
    "alert.silence": "静默告警",
    "alert.restore": "撤销删除告警",
    "alert.group_ack": "认领告警组",
    "incident.open": "自动建故障单",
    "incident.create": "新建故障单",
    "incident.ack": "认领故障单",
    "incident.assign": "分派故障单",
    "incident.note": "故障单备注",
    "incident.resolve": "标记故障单已解决",
    "incident.close": "关闭故障单",
    "incident.postmortem.save": "保存故障复盘",
    "incident.postmortem.draft": "生成复盘 AI 草稿",
    "change.apply": "下发网络级设置",
    "change.onboard": "设备纳管",
    "change.verify": "变更回读验证",
    "change.rollback": "回滚变更",
    "change.rollback.auto": "回读不一致，自动回滚",
    "maintenance.save": "新建维护窗口",
    "maintenance.update": "修改维护窗口",
    "maintenance.delete": "删除维护窗口",
    "scene.building.add": "新增楼栋",
    "scene.device.upsert": "新增场景设备",
    "scene.device.confirm": "确认新设备",
    "scene.device.rename": "重命名场景设备",
    "scene.device.delete": "删除场景设备",
    "scene.reset": "重置场景布局",
    "topology.design.save": "保存拓扑草案",
    "topology.design.generate": "生成设备配置",
    "topology.design.apply": "把拓扑草案应用到场景",
    "topology.design.clear": "清空拓扑草案",
    "notify.config": "修改通知配置",
    "notify.test": "发送测试通知",
    "inspection.run": "手动巡检",
    "auth.login": "登录",
    "auth.login_failed": "登录失败",
    "auth.password.change": "修改自己的密码",
    "auth.password.reset": "重置用户密码",
    "user.create": "创建用户",
    "user.update": "更新用户（角色 / 停用）",
    "access.denied": "跨站写请求被拒绝",
    "access.unauthorized": "接口令牌校验失败",
}

# 动作族：界面上的"类型"筛选项。顺序即界面顺序。
ACTION_FAMILIES: Tuple[Dict[str, Any], ...] = (
    {"key": "alert", "label": "告警", "prefixes": ("alert",)},
    {"key": "incident", "label": "故障单", "prefixes": ("incident",)},
    {"key": "change", "label": "变更", "prefixes": ("change",)},
    {"key": "maintenance", "label": "维护窗口", "prefixes": ("maintenance",)},
    {"key": "scene", "label": "场景与拓扑", "prefixes": ("scene", "topology")},
    {"key": "notify", "label": "通知与巡检", "prefixes": ("notify", "inspection")},
    {"key": "auth", "label": "登录与用户", "prefixes": ("auth", "user")},
    {"key": "access", "label": "访问控制", "prefixes": ("access",)},
)

OPERATOR_LABELS: Dict[str, str] = {
    "web-ui": "页面操作",
    "agent": "AI 助手",
    "api": "API 调用",
    "system": "系统",
    "anonymous": "匿名请求",
}

RESULT_LABELS: Dict[str, str] = {"ok": "成功", "rejected": "被拒"}


def action_label(action: Any) -> str:
    return ACTION_LABELS.get(str(action or ""), str(action or "-"))


def family_key(action: Any) -> Optional[str]:
    """动作所属的族；没登记前缀的 action 返回 None。"""
    name = str(action or "")
    for family in ACTION_FAMILIES:
        if any(name == prefix or name.startswith(prefix + ".") for prefix in family["prefixes"]):
            return family["key"]
    return None


def family_prefixes(key: Optional[str]) -> Tuple[str, ...]:
    """按族的 key 取 action 前缀；未知或未指定返回空元组（不过滤）。"""
    for family in ACTION_FAMILIES:
        if family["key"] == key:
            return tuple(family["prefixes"])
    return ()


def operator_label(operator: Any) -> str:
    name = str(operator or "")
    return OPERATOR_LABELS.get(name, name or "-")


def result_label(result: Any) -> str:
    return RESULT_LABELS.get(str(result or ""), str(result or "-"))


def families() -> List[Dict[str, str]]:
    return [{"key": family["key"], "label": family["label"]} for family in ACTION_FAMILIES]
