# -*- coding: utf-8 -*-
"""RAG 知识库扩充：项目文档动态加载 + 手写运维 runbook。

两部分来源（都汇入 corpus.SOURCE_DOCUMENTS，按章节 chunking 展开成知识块）：

1. ``load_project_docs()``：启动时扫描仓库文档（README.md + docs/*.md，排除
   非本项目文件）——文档更新后知识库跟着更新，不需要手工同步语料；
   文件缺失（打包部署等场景）时静默跳过，不影响知识库其余部分。
2. ``RUNBOOK_DOCS``：手写的运维 runbook / 能力说明，覆盖配置生成器支持的
   校园网家族高频问题（OSPF/HSRP/DHCP/NAT/ACL/分校区路由）、平台新能力
   （拓扑搭建助手 / 安全门禁 / 静默降噪）与 PT 仿真平台限制备忘——这些是
   AI 助手与 AI 运维助手最常被问到、而通用语料没有的内容。

source 归一到既有 4 类，保持 citation 语义与评测兼容。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

from app.config import AGENT_ROOT

#: agent/ -> campus-twin 仓库根（app/agent/rag/project_docs.py 上四级）
REPO_ROOT = Path(__file__).resolve().parents[4]
DOCS_DIR = REPO_ROOT / "docs"

#: 排除的非本项目文档（用户放在 docs 里的其他课程/项目文件）
#: 求职材料不进运维助手的知识库：高频词密集，会把“无命中”判定带偏
EXCLUDE_PATTERNS = (
    "FDE", "temp_reading", "面试问答手册", "简历精修版", "作品集",
    "软件工程过程复盘", "面试官视角", "项目总结与简历", "讲解视频", "录屏演示",
    "演示脚本", "逐字稿", "简历", "进度交接", "需求分析",
)

#: 仓库内要索引的根文档
ROOT_DOC_FILES = ("README.md",)


def _sec(section: str, text: str) -> Dict[str, str]:
    return {"section": section, "text": text}


def _slug(name: str) -> str:
    keep = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", name).strip("-")
    return keep[:40] or "doc"


def _split_markdown_sections(text: str) -> List[Dict[str, str]]:
    """按 markdown 二级标题切 section；无标题的长文档按 ~900 字硬切。"""
    lines = text.replace("\r\n", "\n").split("\n")
    sections: List[Dict[str, str]] = []
    current_title = "概述"
    buffer: List[str] = []

    def flush(title: str, lines_buf: List[str]) -> None:
        body = "\n".join(lines_buf).strip()
        if len(body) < 40:
            return
        if len(body) <= 1200:
            sections.append(_sec(title, body))
            return
        # 超长 section 硬切成 ~900 字的块（在行边界断开）
        chunk_lines: List[str] = []
        size = 0
        for line in body.split("\n"):
            chunk_lines.append(line)
            size += len(line) + 1
            if size >= 900:
                sections.append(_sec(title, "\n".join(chunk_lines).strip()))
                chunk_lines, size = [], 0
        if chunk_lines:
            rest = "\n".join(chunk_lines).strip()
            if len(rest) >= 40:
                sections.append(_sec(title + "（续）", rest))

    for line in lines:
        heading = re.match(r"^##\s+(.*)$", line)
        if heading:
            flush(current_title, buffer)
            buffer = []
            current_title = heading.group(1).strip()[:60]
        else:
            buffer.append(line)
    flush(current_title, buffer)
    return sections


def load_project_docs() -> List[Dict[str, Any]]:
    """扫描仓库文档转成 SOURCE DOCUMENTS；文件缺失/不可读时跳过。"""
    paths: List[Path] = [REPO_ROOT / name for name in ROOT_DOC_FILES]
    if DOCS_DIR.is_dir():
        paths += sorted(DOCS_DIR.glob("*.md"))
    docs: List[Dict[str, Any]] = []
    for path in paths:
        name = path.name
        if any(pattern in name for pattern in EXCLUDE_PATTERNS):
            continue
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        sections = _split_markdown_sections(text)
        if not sections:
            continue
        docs.append({
            "doc_id": "PROJ-%s" % _slug(path.stem),
            "title": name,
            "source": "项目约束",
            "sections": sections,
        })
    return docs


# --------------------------------------------------------------------------- #
# 手写运维 runbook（配置生成器校园网家族 + 平台能力 + PT 限制）
# --------------------------------------------------------------------------- #
RUNBOOK_DOCS: List[Dict[str, Any]] = [
    {
        "doc_id": "RB-HOST-DOWN-CASE",
        "title": "终端连不上网关 / 主机离线处置（host_down 实战案例）",
        "source": "故障 runbook",
        "sections": [
            _sec("现象", "实训楼的 PC-SX1 为什么连不上网关：终端 ping 网关（192.168.30.1）全超时，同网段其他终端正常——平台判定为终端主机离线（host_down，PC-SX1 ping 失败）。"),
            _sec("排查顺序", "①接入交换机对应端口状态（show interface / 灯）：down 就是线缆或网卡问题；②端口 access VLAN 是否还在正确网段（show vlan brief）；③终端本机 IP 配置（DHCP 没拿到地址会 169.254 开头）；④ping 网关和同网段邻居区分是终端问题还是 VLAN 网关问题。"),
            _sec("结论判据", "网关和同网段其他终端都正常、只有这一台不通 → 终端侧问题（网卡/系统/线缆），不是网络配置；恢复后平台告警自动清除（pingStatus FAILURE → SUCCESS）。"),
            _sec("常见问题", "PC 连不上网关是网络坏了还是电脑坏了？——看别人通不通：同 VLAN 别人正常就是这台终端自己的问题；都不通才查网关/交换机/VLAN 配置。"),
        ],
    },
    {
        "doc_id": "RB-OSPF",
        "title": "OSPF 邻居起不来 / 路由缺失排查",
        "source": "故障 runbook",
        "sections": [
            _sec("现象", "核心与出口路由器 show ip ospf neighbor 为空或停留在 INIT/EXSTART；路由表里学不到对方网段；PC 跨网段 ping 不通。"),
            _sec("排查顺序", "①接口 up/up 且直连 ping 通（三层口 no switchport、IP 同网段）；②router ospf 1 的 network 声明覆盖互联网段（network 10.0.0.0 0.0.0.3 area 0），两端 area 号一致；③两端子网掩码一致（/30 对 /30），掩码不一致邻居起不来；④show ip ospf interface 确认接口已启用 OSPF；⑤PT 里注意设备刚启动要等 1~2 分钟再查。"),
            _sec("修复", "补 network 声明或改正 area；接口没起来先修物理/端口配置；确认 no shutdown。核心网段通告用 network 192.168.0.0 0.0.255.255 area 0 一条覆盖所有 SVI。"),
            _sec("验证", "show ip ospf neighbor 应为 FULL；show ip route 里有 O 学到的路由；ping 对端环回口通。"),
        ],
    },
    {
        "doc_id": "RB-HSRP",
        "title": "HSRP 网关不生效 / 双主排查",
        "source": "故障 runbook",
        "sections": [
            _sec("现象", "终端 ping 网关（HSRP 虚地址 .1）不通；两台核心都认为自己是 Active；主核心挂掉后备用没有接管。"),
            _sec("排查顺序", "①两台核心同一 VLAN 的 standby 组号一致、standby ip 虚地址一致；②priority 高者为主（110/100），配了 preempt 才会抢占回切；③两台核心之间必须有互联链路（trunk 互备心跳），链路断了 HSRP 各自为政；④show standby brief 看状态与优先级。"),
            _sec("本项目约定", "VLAN 号十位为奇数（20/40…）主核心 A、偶数十位（30/50…）主核心 B，负载分担；管理 VLAN 10 与业务 VLAN 都有 HSRP 虚地址 .1；接入交换机 ip default-gateway 指向虚地址 192.168.10.1。"),
            _sec("验证", "show standby brief：一台 Active 一台 Standby；shutdown 主核心上联口，备用 10 秒内接管，PC ping 网关不断。"),
        ],
    },
    {
        "doc_id": "RB-DHCP",
        "title": "DHCP 不发地址 / 终端拿不到 IP 排查",
        "source": "故障 runbook",
        "sections": [
            _sec("现象", "PC 设成 DHCP 后地址是 0.0.0.0 或 APIPA（169.254.x.x）；或拿到的地址不属于本网段。"),
            _sec("排查顺序", "①服务器 DHCP 服务开启且地址池的 network/gateway/dns 配置正确（本项目 SRV-DNS 192.168.50.11 承担 5 个业务网段）；②业务网段的网关 SVI 上要有 ip helper-address 192.168.50.11（跨网段 DHCP 中继，缺了就是拿不到）；③PC 所在端口 access VLAN 与池网段对应；④SVI up 且 PC→网关 ping 通（DHCP 请求先到网关才能被中继）。"),
            _sec("验证", "PC ipconfig 拿到池内地址；ping 网关与 192.168.50.11 通。"),
        ],
    },
    {
        "doc_id": "RB-NAT-ACL",
        "title": "NAT 不生效 / 出口被 ACL 拦排查",
        "source": "故障 runbook",
        "sections": [
            _sec("现象", "内网 PC ping 外网服务器不通；show ip nat translations 为空；或回程包被丢。"),
            _sec("排查顺序", "①NAT-OK 扩展 ACL 是否 permit 了该业务网段（管理段 10 默认不转换）；②inside/outside 方向：内网口 ip nat inside、外网口 ip nat outside，别标反；③PT 不接受以 Vlan90 作为 overload 出口——用地址池 ip nat pool WAN <ip> <ip> + ip nat inside source list NAT-OK pool WAN overload；④出口外网口 ip access-group WAN-IN in 只放行回包：外网主动进内网一律 deny（NAT 不等于防火墙）；去分校区的流量要先 permit（它是自己的站点）。"),
            _sec("本项目要点", "WAN-IN 顺序有意义：先放行 echo-reply / www 回包 / unreachable / 分校区互访 / NC 管理回包，最后 deny ip any 192.168.0.0 0.0.255.255。分校区双向不通的历史根因就是 WAN-IN 拦了自己的站点。"),
            _sec("验证", "PC ping 203.0.113.10 通；show ip nat translations 有对应表项；外网主动 ping 内网地址被拒。"),
        ],
    },
    {
        "doc_id": "RB-BRANCH",
        "title": "分校区与主校区互通排查（五条路由模式）",
        "source": "故障 runbook",
        "sections": [
            _sec("背景", "分校区经 ISP 明文静态路由互联（PT 里 GRE/IPsec 数据面做不成，IPsec 配置见文档附录备查）。互通依赖五条路由缺一不可。"),
            _sec("五条路由", "①EDGE：ip route 192.168.80.0 255.255.255.0 10.0.1.1（交给 ISP）；②ISP：ip route 192.168.80.0 255.255.255.0 203.0.114.2（接力到分校区）+ 回程 ip route 192.168.0.0 255.255.0.0 10.0.1.2；③两台 CORE：ip route 192.168.80.0 255.255.255.0 <本侧 EDGE 地址>（没有它主校区侧包死在核心）；④BRANCH：ip route 192.168.0.0 255.255.0.0 203.0.114.1 + 默认路由。"),
            _sec("常见断点", "WAN-IN 漏了分校区 permit（回程被拦、表现为无任何回包）；CORE 缺 /24 路由（主校区 ping 不出去）；NAT-OK 没 deny 分校区网段（流量被 NAT 后绕路）。"),
            _sec("验证", "PC-BR1 ping 主校区 PC 通；分校区 ping 外网走自己的 NAT；NC 里 RTR-BRANCH/SW-BRANCH 为 Managed。"),
        ],
    },
    {
        "doc_id": "RB-TOPOLOGY-BUILDER",
        "title": "拓扑搭建助手使用指南（画布 / AI / 导入 / 生成配置 / 应用场景）",
        "source": "项目约束",
        "sections": [
            _sec("入口与四种方式", "左侧导航「拓扑管理 → 拓扑规划」。四种方式出设计稿：①器件栏点角色后点画布放置（自动命名/型号），连线模式点两台设备（核心↔接入自动 trunk、路由器↔核心自动 routed）；②侧栏「AI 拓扑规划助手」一句话需求生成方案，点确认保存草案；③「导入」读设计 JSON 文件（同学间交换）；④「从实测导入」把当前 NC 采集的真实拓扑反向转成可编辑设计稿。"),
            _sec("画布操作", "拖动设备移动；选中设备/链路出编辑表单（改名/分楼栋/VLAN/删除）并在元素旁出现红色 × 删除徽标；双击也可删除；空白拖动平移画布；滚轮缩放（35%~300%，右下角有 −/＋/复位）；改动后点「保存草案」才落库。"),
            _sec("生成配置", "「生成配置」把设计变成每台设备的 PT 粘贴 CLI（VLAN/HSRP/OSPF/NAT/分校区路由/管理面限源/空闲口关闭自动规划），弹窗里逐台复制或一键下载全部；附设计校验提示（单核心单点、未连出口、分校区未接 ISP 等）。"),
            _sec("闭环", "照配置在 PT 里搭建 → 点「应用到 3D 场景」（设备以 pending 黄框进入，不影响现有设备）→ NC 自动发现 → 走新设备确认横幅纳管进入运维。"),
        ],
    },
    {
        "doc_id": "RB-GENERATOR-BOUNDARY",
        "title": "配置生成器能力边界与 IP 自动规划",
        "source": "项目约束",
        "sections": [
            _sec("能力边界", "只生成有把握的校园网家族配置：核心 1~2 台（两台自动 HSRP 互备，奇数十位 VLAN 主 A、偶数十位主 B）、接入 N 台、出口/ISP/分校区路由器各 ≤1；超限报中文错误。终端（PC/服务器/AP）不生成 CLI，只给地址规划提示。"),
            _sec("IP 自动规划", "管理 VLAN 10 = 192.168.10.0/24（核心 .2/.3、接入 .11 起）；业务 VLAN 按接入交换机自动分配 20/30/40…，子网 192.168.{vlan}.0/24，网关 HSRP 虚地址 .1（单核心直接 .1）；核心↔出口三层互联 /30 从 10.0.0.0/30 顺序分配（避开 10.0.1.0/30——它保留给出口↔ISP）；分校区 WAN 203.0.114.0/30、LAN 默认 192.168.80.0/24；外网服务器段 203.0.113.0/24。"),
            _sec("端口规则", "3650 用 Gi1/0/x；2960 上行 Gi0/x、终端 Fa0/x；4331 三层口 Gi0/0/x + 二层口 Gi0/1/x——WAN 地址按 PT 实测套路配在 Vlan90（出口↔ISP）/Vlan91（ISP↔分校区）上，因为 4331 的 WAN 侧是二层交换口不能直接配 IP。"),
            _sec("设计校验", "保存草案只做轻校验（结构/命名/链路端点）；「生成配置」做完整校验并给 warnings：单核心提示单点、两核心无互联链路、未连出口/ISP、接入未连核心、分校区未接 ISP 等——warnings 不影响生成，作为改进建议。"),
            _sec("常见问题", "生成器最多支持几台核心？——核心 1~2 台，两台时自动 HSRP 互备（奇数十位 VLAN 主 A、偶数十位主 B）；出口路由器、ISP 路由器、分校区路由器各最多 1 台；接入交换机数量不限。超过限制保存/生成时直接报中文错误。改设备名会不会影响生成？——会，名字前缀必须匹配角色（核心/接入 SW-、路由器 RTR-、终端 PC-/SRV-/AP-），导入的现网名不规范时生成前先改名。"),
        ],
    },
    {
        "doc_id": "RB-SECURITY",
        "title": "平台安全设计：Origin 门禁 / API_TOKEN / 审计 / 确认协议",
        "source": "项目约束",
        "sections": [
            _sec("状态变更门禁", "后端与 Agent 对 POST/DELETE/PUT/PATCH 统一两层防护：Origin 不在白名单一律 403（防跨站伪造——恶意网页借用户浏览器发起 AI 对话或确认设备级操作）；API_TOKEN 环境变量非空时写请求必须带 X-API-Token 头（局域网/公网部署启用）。不带 Origin 的同机 CLI/服务间调用放行；GET 只读不设门禁。"),
            _sec("白名单与配置", "默认白名单 5173（大屏 dev）/5199（构建产物预览）/8100（同源部署）；CORS_ORIGINS / AGENT_CORS_ORIGINS 环境变量逗号分隔覆盖。前端部署令牌：localStorage.setItem('api_token', '<令牌>') 一次即可。"),
            _sec("审计与确认协议", "所有写操作记审计日志（operator/action/target/result）——AI 经 action 确认协议执行的操作 operator=agent，前端操作 operator=web-ui；设备级操作（场景变更等）必须人工点确认卡片（pending 600 秒过期，CAS 防重复执行）。"),
            _sec("AI 写边界", "Agent 对话中绝不直接执行写操作，只产出待确认 action；拓扑草案落库后也不动 3D 场景——生成配置、应用到场景需用户在画布二次确认。"),
        ],
    },
    {
        "doc_id": "RB-SILENCE-NOISE",
        "title": "告警降噪：防抖 / 静默生效 / 恢复宽限期",
        "source": "故障 runbook",
        "sections": [
            _sec("防抖", "同一故障连续 3 轮采集异常（ALERT_CONFIRM_ROUNDS）才生成告警，单轮抖动被拦；采集中断 ≥6 轮后恢复的宽限期内，新告警要连续 12 轮确认——覆盖 NC 重启引导期的瞬态误报。"),
            _sec("静默生效", "静默针对「这类故障」而不是某一行告警：同源（dedup_key）告警在静默后 1 小时内复发不再发通知（SILENCE_ECHO_WINDOW_S=3600）；窗口外复发照常通知——静默不是永久屏蔽。撤销静默随时可做。"),
            _sec("目标消失", "告警指向的设备连续 12 轮不在采集结果里，按「目标已不存在」清除（不发恢复通知），避免孤儿告警悬挂。"),
            _sec("恢复通知", "告警 cleared 时按 NOTIFY_ON_RECOVERY 发恢复卡片；单轮恢复过多自动合并成一张批量恢复卡片防刷屏。"),
        ],
    },
    {
        "doc_id": "RB-PT-LIMITS",
        "title": "Packet Tracer 9 平台限制备忘（配置生成与排障相关）",
        "source": "项目约束",
        "sections": [
            _sec("接口与命令", "ISR4331 的 Gi0/1/0-0/1/3 与 Gi0/2/0-0/2/3 是二层交换口（ip address 报 Invalid input），三层口只有 Gi0/0/0-0/0/2 且 Gi0/0/2 在连线菜单选不到——WAN 地址配在 Vlan90/91 上；SVI 下不支持 crypto map / tunnel source / description；2960/3650 的 SVI 承载数据面。"),
            _sec("ACL", "扩展 ACL 不识别 time-exceeded 关键字（实测 Invalid input；echo-reply/unreachable 正常）——代价是校内 tracert 外网中间跳显示 * * *，平台路径追踪走 NC flow-analysis 不受影响。"),
            _sec("粘贴配置", "接口配置段之后的全局命令（ip route 等）必须显式 exit 退出接口模式，否则 PT 静默丢弃（真 IOS 会接受）；粘贴前先 enable（有 enable 密码时 Password 提示不收粘贴）。"),
            _sec("其他", "NC 清单管理地址由 NC 自挑（不影响纳管）；发现种子不能用 HSRP 虚地址；NC 主机表的残留记录无法 API 删除——空 id 记录按备用键去重，主机换 IP 后旧地址记录 ping 永远失败，平台按 MAC 把同一块网卡的多条记录合并成一条、保留 ping 成功的（常见问法：换过 IP 的电脑为什么一直报主机离线？）；2911 不被 NC 支持（Unsupported 拉低健康度），路由器一律 ISR4331。"),
        ],
    },
    {
        "doc_id": "RB-INSPECTION",
        "title": "巡检报告与告警趋势接口",
        "source": "项目约束",
        "sections": [
            _sec("巡检", "app/inspection.py 定时聚合设备/主机/告警/采集状态生成巡检报告（INSPECTION_INTERVAL_SECONDS 默认 3600，0=只手动）；POST /api/inspection/run 手动触发；报告落 data/inspection_latest.json；通知开启时同时推送飞书卡片（绿色【巡检】头）。前端「巡检报告」视图与告警面板「巡检」按钮都可触发。"),
            _sec("告警趋势", "GET /api/alerts/trend?hours=24&points=48 返回 24 小时分桶计数；告警面板顶部 104px 迷你曲线 + 点击弹出 880px 大图浮层。"),
            _sec("排查", "巡检不执行：查 INSPECTION_INTERVAL_SECONDS 是否为 0、后端日志 inspection 相关报错；手动触发返回错误时看 /api/health 采集状态是否正常。"),
        ],
    },
    {
        "doc_id": "RB-OPS-REPORT",
        "title": "运维报表与可用率口径（日报 / 周报 / 月报）",
        "source": "项目约束",
        "sections": [
            _sec("在哪看", "左侧导航「运维报表」页：近 24 小时 / 近 7 天 / 近 30 天三个页签，可导出 Markdown。AI 助手直接问「最近一周可用率怎么样」「出一份月报」「哪台设备最差」会拉同一份报表（GET /api/reports/ops，窗口 24h / 7d / 30d）。OPS_REPORT_INTERVAL_HOURS（默认 0 关闭）定时把报表摘要推成通知卡片。"),
            _sec("可用率口径", "可用率 = 1 − 不可用时长 ÷ 观测时长。分母是平台实际采到数据的时间（observation_log 按分钟桶记账），不是日历时间：平台没运行、PT 关着、NC 不可达的时间不算「观测到可用」也不进分母；某一轮某个采集接口失败时，依赖它的那类对象这一轮也不记观测。"),
            _sec("不可用时长", "每轮成功采集时，仍活跃的不可用类告警（设备不可达 / 离线、主机离线、链路中断）对应的对象记「距上一轮的时间」；维护窗口内被抑制的告警是计划内的事，不计不可用；同一对象同时挂两条不可用告警只记一次。"),
            _sec("怎么读数字", "观测不足 10 分钟的对象不给可用率数字（显示 —），而不是给一个虚高的 100%；观测覆盖率偏低时报表提醒「有 X 小时平台没在采，这段时间的可用情况未知」；告警明细只保留 ALERT_RETENTION_DAYS（默认 7 天），30 天报表的告警统计只覆盖保留期内的部分。报表底部「口径说明」逐条写明这些局限。"),
            _sec("常见问题", "刚部署 / 刚升级的报表覆盖率很低？——可用率账本从升级到带报表功能的版本起才开始记（报表会写明起点），之前没有数据。单台主机离线严重吗？——主机不参与「严重」判断（终端离线很常见），掉 0.1% 观测时间只是提醒；网络设备掉 1% 才算严重。停机那段时间算可用吗？——不算：两轮成功采集间隔超过 max(30 秒, 3×轮询周期) 的时间既不算观测也不算不可用，报表如实显示覆盖率。"),
        ],
    },
]
