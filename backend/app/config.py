# -*- coding: utf-8 -*-
"""运行配置。

所有配置都可以通过环境变量覆盖，默认值面向本机开发：

- Packet Tracer 9.x Network Controller 只监听 localhost:58000（Real World Access）。
- SQLite 默认落在 backend/data/campus_twin.db，随仓库外置数据，不进版本库。

设计意图：
    配置只有一个入口（``Settings.from_env()``），方便测试时构造独立实例
    （Temp DB / 模拟驱动 / 超短超时），生产运行时则完全由环境变量控制，
    不需要改代码。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Tuple

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_json_list(name: str, default: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """读取 JSON 数组型环境变量（如 SNMP_DEVICES）；解析失败回退默认值。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    try:
        value = json.loads(raw)
    except ValueError:
        return list(default)
    if not isinstance(value, list):
        return list(default)
    return [item for item in value if isinstance(item, dict)]


def _env_list(name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    """逗号分隔的字符串列表（如 INCIDENT_SEVERITIES=critical,warning）。

    环境变量存在但为空（``NAME=``）表示显式清空，返回空元组；未设置则用默认值。
    """
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _env_int_list(name: str, default: Tuple[int, ...]) -> Tuple[int, ...]:
    """逗号分隔的正整数列表（如 ESCALATION_MINUTES=30,60）；非法项忽略。"""
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    values: List[int] = []
    for part in raw.split(","):
        try:
            value = int(part.strip())
        except ValueError:
            continue
        if value > 0:
            values.append(value)
    return tuple(values)


def _validated_choice(name: str, default: str, choices: Tuple[str, ...]) -> str:
    value = os.environ.get(name, "").strip().lower()
    return value if value in choices else default


@dataclass
class Settings:
    """服务运行配置（默认值即本机开发配置）。"""

    # ---- Packet Tracer Network Controller（真数据源）----
    nc_base_url: str = "http://127.0.0.1:58000/api/v1"
    nc_username: str = "admin"
    nc_password: str = "cisco"
    # 单次 HTTP 请求超时（秒）。本地环回 + 小 JSON，5 秒足够；超时即视为不可用。
    nc_timeout: float = 5.0
    # 连接失败后的重试间隔（秒）：失败指数退避，上限 120 秒，避免 NC 离线时
    # 5 秒一次的空转重试把日志刷爆，也保证 NC 恢复后能在 2 分钟内重新接上。
    nc_retry_interval: float = 15.0
    nc_max_retry_interval: float = 120.0

    # ---- 采集调度 ----
    poll_interval: float = 5.0  # 轮询周期（秒）
    collect_timeout: float = 30.0  # 单轮采集硬超时，兜底防止驱动卡死

    # ---- 驱动选择 ----
    # netcon      : 只用真 REST 数据；NC 不可用时降级为空数据集继续运行
    # simulator   : 纯仿真（用于无 PT 环境开发/演示，所有数据 source=simulator）
    # auto        : 启动时探测 NC，可用则 netcon，否则回退 simulator
    driver: str = "netcon"
    # PT 不暴露接口计数器，指标由行为仿真引擎生成，统一标注 source=simulator。
    simulate_metrics: bool = True

    # ---- 存储 ----
    db_path: str = str(BACKEND_DIR / "data" / "campus_twin.db")
    # 指标点保留时长（秒）：默认 1 小时。5 秒一个点、每轮约数十个点，
    # 定期清理可避免 SQLite 无限膨胀。
    metrics_retention_seconds: int = 3600
    # 历史告警 TTL（天）：默认保留 7 天；只清理已恢复/信息类告警，
    # 仍处于 active 的告警不因时间长被删除（它代表持续中的故障）。
    alert_retention_days: float = 7.0

    # ---- 告警生命周期 ----
    # 防抖：同一故障连续 N 轮采集异常才生成告警（1 = 关闭）。NC 会偶发单轮超时 /
    # Unreachable，不该每次都变成一条告警加一封通知；N=3 时真实故障约晚 10 秒告警。
    alert_confirm_rounds: int = 3
    # 指标阈值告警（逗号分隔，格式 metric:threshold:severity；空 = 关闭）。
    # 指标来自行为仿真（PT 不暴露计数器），默认阈值只在明确拥塞时触发。
    metric_alert_rules: Tuple[str, ...] = (
        "if_utilization_pct:85:warning",
        "cpu_pct:70:warning",
        "mem_pct:60:warning",
    )
    # 连续 N 轮超阈值才告警（与状态规则的 alert_confirm_rounds 独立）。
    metric_alert_confirm_rounds: int = 3
    # 抖动抑制：同一 dedup_key 在窗口内恢复达到 N 次后，新的复发告警只入库/展示、
    # 不再发通知（避免“恢复-复发”循环刷屏）。0 = 关闭。
    flap_suppress_window_seconds: float = 1800.0
    flap_suppress_count: int = 3
    # 设备隔离聚合：一台设备有 >= N 条链路同时中断，且「全部链路」或「全部上联」
    # 都断开时，聚合升级为一条 critical「设备隔离」事件，链路与下游衍生告警统一
    # 抑制在它下面。这样多链路同时中断只会产生一个根因（与 Zabbix/NCE 对齐）。
    # 1 = 关闭（保持逐条链路告警）。
    device_isolation_min_links: int = 2

    # ---- 安全事件（Security）----
    # 非法接入 / 接入位置变化 / IP 冲突：基于 NC /host 的真实 MAC/IP/端口数据。
    # ARP 欺骗 / DDoS：PT 没有 ARP/DAI 日志与接口计数器，只能做仿真演练，
    # 事件会明确标注 source=simulator，不冒充真实抓包检测。
    security_enabled: bool = True
    # 首次运行把当前 /host 当作资产基线（避免 15 台已知主机一次性变成“非法接入”）。
    security_asset_autoseed: bool = True
    # 真实安全事件连续 N 轮成立才告警（防 NC 单轮脏记录）。仿真演练立即触发。
    security_confirm_rounds: int = 3
    # DHCP 环境下 IP 变化是正常的，默认只把“接入设备/端口变化”当作位置异常；
    # 静态 IP 网络需要强约束时置 true，才会把 IP 变化也当安全事件。
    security_alert_on_ip_change: bool = False
    # 是否允许 /api/debug/security/* 注入 ARP/DDoS 仿真演练事件。
    security_simulation_enabled: bool = True
    # 目标实体（设备/主机/链路）连续 N 轮不在采集结果里，它的 active 告警判定失效并清除；
    # 默认 12 轮 = 1 分钟。0 = 关闭（在 NC 里删掉设备后，旧告警会永远挂着）。
    orphan_confirm_rounds: int = 12
    # 采集中断（连续 RECOVERY_OUTAGE_ROUNDS 轮失败）后恢复时，NC 往往还在逐台重新发现设备，
    # 会把还在引导的设备报成 Unreachable。恢复后的前 RECOVERY_GRACE_ROUNDS 轮里，新告警要
    # 连续这么多轮异常才生成：真实故障照常告警，只是晚约 1 分钟。0 = 关闭。
    recovery_grace_rounds: int = 12
    recovery_outage_rounds: int = 6

    # ---- 智能巡检 ----
    # 定时巡检间隔（秒）：每 N 秒生成一份巡检报告并推送通知；0 = 关闭定时，
    # 仍可 POST /api/inspection/run 手动触发。报告同时缓存在 data/inspection_latest.json。
    inspection_interval_seconds: int = 3600
    # 巡检报告的 AI 解读（结论 + 风险 + 建议）：生成报告时调 Agent 的 /api/summarize，
    # 拿不到就不带 ai_summary 字段；Agent 地址、令牌、超时沿用 notify_ai_summary 那几项。
    inspection_ai_summary: bool = True
    # 运维报表定时推送间隔（小时）：每 N 小时生成一份运维报表并推送通知；0 = 关闭定时，
    # 仍可在「运维报表」页随时查看与导出（GET /api/reports/ops）。
    ops_report_interval_hours: int = 0

    # ---- W10 路径追踪 ----
    path_trace_cache_seconds: float = 120.0  # 同 source/dest 缓存 2 分钟
    path_trace_timeout: float = 30.0  # NC flow-analysis 轮询总超时
    path_trace_poll_interval: float = 1.0

    # ---- W10 Webhook 告警通知（W15 增加飞书卡片 / 恢复通知 / 运行时配置）----
    notify_enabled: bool = False
    notify_webhook_url: str = ""
    notify_webhook_type: str = "generic"  # generic | dingtalk | feishu | wecom
    notify_min_severity: str = "critical"  # critical | warning（info 永不通知）
    notify_dedup_seconds: float = 300.0  # 同 dedup_key 5 分钟内只发一次
    notify_timeout: float = 5.0
    # 失败重试 2 次，指数退避 1s / 3s（单测可覆盖成 0 加速）
    notify_retry_delays: Tuple[float, ...] = (1.0, 3.0)
    # W15：告警 cleared（恢复）时是否也推送“恢复卡片”，默认开启（演示需要）
    notify_on_recovery: bool = True
    # W15：飞书卡片底部的可选链接按钮（如 3D 大屏地址）；空 = 不显示按钮
    notify_link_url: str = ""
    # 告警 AI 根因摘要（③）：后端通知 worker 调 Agent 服务的 /api/summarize，
    # 只对 critical 告警生成（控成本/延迟）；失败静默降级为不带 AI 段的卡片
    notify_ai_summary: bool = True
    # 等 AI 摘要的上限。通知 worker 是单任务串行的，所以它也是一条 critical 告警
    # 卡片最多被推迟的时间；超时就发不带 AI 段的卡片。实测大模型一次摘要约 1~2.5 秒，
    # 默认值给偶发的慢调用留出余量。
    notify_summary_timeout: float = 8.0
    agent_base_url: str = "http://127.0.0.1:8100"
    # Agent 配了 API_TOKEN 时，后端调 /api/summarize 要带同一把令牌
    # （AGENT_API_TOKEN 单独配置；留空则沿用 API_TOKEN，与 Agent 侧的取值顺序一致）
    agent_api_token: str = ""

    # ---- W10 SNMP 真实设备驱动 ----
    # SNMP_DEVICES='[{"name":"SW-A","ip":"127.0.0.1","community":"public","version":"2c","building":"core"}]'
    snmp_devices: List[Dict[str, Any]] = field(default_factory=list)
    snmp_timeout: float = 2.0
    snmp_retries: int = 1

    # ---- API / 日志 ----
    log_level: str = "INFO"
    # CORS 白名单：默认只信任本机的大屏（5173 dev / 5199 构建产物预览）与 Agent（8100）来源。
    # 部署到其他来源时用 CORS_ORIGINS 覆盖（逗号分隔，如 "http://192.168.1.10:5173,https://demo.example.com"）。
    cors_origins: Tuple[str, ...] = (
        "http://127.0.0.1:5173", "http://localhost:5173",
        "http://127.0.0.1:5199", "http://localhost:5199",
        "http://127.0.0.1:8100", "http://localhost:8100",
    )
    # 状态变更请求的门禁：跨站浏览器请求（Origin 不在白名单）一律 403。
    # API_TOKEN 非空时进一步要求所有状态变更请求携带 X-API-Token（部署到局域网/公网时启用）。
    api_token: str = ""
    # 单次 REST 查询返回的告警/指标条数上限
    max_alerts: int = 200

    # ---- 真实运维：变更闭环 / 故障单 / 告警治理 ----
    # 是否允许后端向 NC 下发变更（总开关；false = 所有变更接口返回 403，平台只读）。
    nc_write_enabled: bool = True
    # AI 运维助手发起的网络变更：默认关闭——AI 只能提议，由人在页面执行；
    # 置 true 后 Agent 的变更动作才会被后端接受（仍需用户在确认卡片上确认）。
    agent_network_changes: bool = False
    # 哪些级别的告警自动创建故障单（逗号分隔；留空 = 不自动创建）。
    incident_severities: Tuple[str, ...] = ("critical",)
    # 故障单 SLA（分钟）：超时未解决视为违约，计入统计与巡检。
    incident_sla_minutes: int = 60
    # 超时升级阈值（分钟，逗号分隔）：未认领的故障单每到一级推送一次升级通知；留空 = 关闭。
    escalation_minutes: Tuple[int, ...] = (30, 60, 120)

    # ---- 登录与角色 ----
    # 写操作（POST/PUT/PATCH/DELETE）是否要求身份：浏览器会话令牌（登录换取）或服务令牌
    # （X-API-Token，Agent / MCP / CLI 用）。GET 只读不设门禁。关掉后回到旧行为：写请求
    # 匿名放行，操作人取 X-Operator 头（本机开发 / 已有自动化脚本用）。
    auth_required: bool = True
    # 首次建库时自动创建的管理员账号与初始口令（README 有说明，登录后请立即修改）。
    admin_initial_username: str = "admin"
    admin_initial_password: str = "admin123"
    # 会话令牌有效期（小时）：到期后重新登录；改密码 / 停用账号会使旧令牌立即失效。
    session_ttl_hours: float = 12.0

    @classmethod
    def from_env(cls) -> "Settings":
        """从环境变量构造配置；未设置的项使用本机开发默认值。"""
        return cls(
            nc_base_url=_env_str("NC_BASE_URL", cls.nc_base_url),
            nc_username=_env_str("NC_USERNAME", cls.nc_username),
            nc_password=_env_str("NC_PASSWORD", cls.nc_password),
            nc_timeout=_env_float("NC_TIMEOUT", cls.nc_timeout),
            nc_retry_interval=_env_float("NC_RETRY_INTERVAL", cls.nc_retry_interval),
            nc_max_retry_interval=_env_float(
                "NC_MAX_RETRY_INTERVAL", cls.nc_max_retry_interval
            ),
            poll_interval=_env_float("POLL_INTERVAL", cls.poll_interval),
            collect_timeout=_env_float("COLLECT_TIMEOUT", cls.collect_timeout),
            driver=_env_str("DRIVER", cls.driver).lower(),
            simulate_metrics=_env_bool("SIMULATE_METRICS", cls.simulate_metrics),
            db_path=_env_str("DB_PATH", cls.db_path),
            metrics_retention_seconds=int(
                _env_float(
                    "METRICS_RETENTION_SECONDS", float(cls.metrics_retention_seconds)
                )
            ),
            alert_retention_days=_env_float(
                "ALERT_RETENTION_DAYS", cls.alert_retention_days
            ),
            alert_confirm_rounds=int(
                _env_float("ALERT_CONFIRM_ROUNDS", cls.alert_confirm_rounds)
            ),
            orphan_confirm_rounds=int(
                _env_float("ORPHAN_CONFIRM_ROUNDS", cls.orphan_confirm_rounds)
            ),
            recovery_grace_rounds=int(
                _env_float("RECOVERY_GRACE_ROUNDS", cls.recovery_grace_rounds)
            ),
            recovery_outage_rounds=int(
                _env_float("RECOVERY_OUTAGE_ROUNDS", cls.recovery_outage_rounds)
            ),
            inspection_interval_seconds=int(
                _env_float("INSPECTION_INTERVAL_SECONDS", cls.inspection_interval_seconds)
            ),
            inspection_ai_summary=_env_bool(
                "INSPECTION_AI_SUMMARY", cls.inspection_ai_summary
            ),
            ops_report_interval_hours=int(
                _env_float("OPS_REPORT_INTERVAL_HOURS", cls.ops_report_interval_hours)
            ),
            path_trace_cache_seconds=_env_float(
                "PATH_TRACE_CACHE_SECONDS", cls.path_trace_cache_seconds
            ),
            path_trace_timeout=_env_float(
                "PATH_TRACE_TIMEOUT", cls.path_trace_timeout
            ),
            path_trace_poll_interval=_env_float(
                "PATH_TRACE_POLL_INTERVAL", cls.path_trace_poll_interval
            ),
            notify_enabled=_env_bool("NOTIFY_ENABLED", cls.notify_enabled),
            notify_webhook_url=_env_str("NOTIFY_WEBHOOK_URL", cls.notify_webhook_url),
            notify_webhook_type=_validated_choice(
                "NOTIFY_WEBHOOK_TYPE",
                cls.notify_webhook_type,
                ("generic", "dingtalk", "feishu", "wecom"),
            ),
            notify_min_severity=_validated_choice(
                "NOTIFY_MIN_SEVERITY",
                cls.notify_min_severity,
                ("critical", "warning"),
            ),
            notify_dedup_seconds=_env_float(
                "NOTIFY_DEDUP_SECONDS", cls.notify_dedup_seconds
            ),
            notify_timeout=_env_float("NOTIFY_TIMEOUT", cls.notify_timeout),
            notify_retry_delays=(
                _env_float("NOTIFY_RETRY_DELAY_1", cls.notify_retry_delays[0]),
                _env_float("NOTIFY_RETRY_DELAY_2", cls.notify_retry_delays[1]),
            ),
            notify_on_recovery=_env_bool(
                "NOTIFY_ON_RECOVERY", cls.notify_on_recovery
            ),
            notify_link_url=_env_str("NOTIFY_LINK_URL", cls.notify_link_url),
            notify_ai_summary=(_env_str("NOTIFY_AI_SUMMARY", "1") or "1").strip().lower()
            not in ("0", "false", "no", "off"),
            notify_summary_timeout=_env_float("NOTIFY_SUMMARY_TIMEOUT", cls.notify_summary_timeout),
            agent_base_url=_env_str("AGENT_BASE_URL", cls.agent_base_url),
            agent_api_token=_env_str("AGENT_API_TOKEN", "") or _env_str("API_TOKEN", "") or "",
            snmp_devices=_env_json_list("SNMP_DEVICES", []),
            snmp_timeout=_env_float("SNMP_TIMEOUT", cls.snmp_timeout),
            snmp_retries=int(_env_float("SNMP_RETRIES", float(cls.snmp_retries))),
            log_level=_env_str("LOG_LEVEL", cls.log_level).upper(),
            cors_origins=tuple(
                part.strip()
                for part in _env_str("CORS_ORIGINS", ",".join(cls.cors_origins)).split(",")
                if part.strip()
            ) or cls.cors_origins,
            api_token=_env_str("API_TOKEN", cls.api_token),
            max_alerts=int(_env_float("MAX_ALERTS", float(cls.max_alerts))),
            nc_write_enabled=_env_bool("NC_WRITE_ENABLED", cls.nc_write_enabled),
            agent_network_changes=_env_bool(
                "AGENT_NETWORK_CHANGES", cls.agent_network_changes
            ),
            incident_severities=_env_list("INCIDENT_SEVERITIES", cls.incident_severities),
            metric_alert_rules=_env_list("METRIC_ALERT_RULES", cls.metric_alert_rules),
            metric_alert_confirm_rounds=int(
                _env_float(
                    "METRIC_ALERT_CONFIRM_ROUNDS",
                    float(cls.metric_alert_confirm_rounds),
                )
            ),
            flap_suppress_window_seconds=_env_float(
                "FLAP_SUPPRESS_WINDOW_SECONDS", cls.flap_suppress_window_seconds
            ),
            flap_suppress_count=int(
                _env_float("FLAP_SUPPRESS_COUNT", float(cls.flap_suppress_count))
            ),
            device_isolation_min_links=int(
                _env_float(
                    "DEVICE_ISOLATION_MIN_LINKS",
                    float(cls.device_isolation_min_links),
                )
            ),
            security_enabled=_env_bool("SECURITY_ENABLED", cls.security_enabled),
            security_asset_autoseed=_env_bool(
                "SECURITY_ASSET_AUTOSEED", cls.security_asset_autoseed
            ),
            security_confirm_rounds=int(
                _env_float(
                    "SECURITY_CONFIRM_ROUNDS",
                    float(cls.security_confirm_rounds),
                )
            ),
            security_alert_on_ip_change=_env_bool(
                "SECURITY_ALERT_ON_IP_CHANGE", cls.security_alert_on_ip_change
            ),
            security_simulation_enabled=_env_bool(
                "SECURITY_SIMULATION_ENABLED", cls.security_simulation_enabled
            ),
            incident_sla_minutes=int(
                _env_float("INCIDENT_SLA_MINUTES", float(cls.incident_sla_minutes))
            ),
            escalation_minutes=_env_int_list(
                "ESCALATION_MINUTES", cls.escalation_minutes
            ),
            auth_required=_env_bool("AUTH_REQUIRED", cls.auth_required),
            admin_initial_username=_env_str(
                "ADMIN_INITIAL_USERNAME", cls.admin_initial_username
            ),
            admin_initial_password=_env_str(
                "ADMIN_INITIAL_PASSWORD", cls.admin_initial_password
            ),
            session_ttl_hours=_env_float("SESSION_TTL_HOURS", cls.session_ttl_hours),
        )

    def ensure_dirs(self) -> None:
        """确保数据目录存在（SQLite 首次创建库文件需要）。"""
        Path(self.db_path).resolve().parent.mkdir(parents=True, exist_ok=True)
