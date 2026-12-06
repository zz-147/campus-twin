# -*- coding: utf-8 -*-
"""知识库补充：官方文档出处。

与 corpus_ext / project_docs 的分工：那里写的是“本项目怎么做的”，这里写的是
“官方或权威来源怎么说”。AI 助手回答概念类问题（NTP 是干什么的、MTTA 怎么定义、
MCP 的三种服务端能力、interrupt 恢复时会不会重跑）时，引用块里会出现
「来源：官方文档」，和项目笔记区分开。

约定
====
- 每个章节末尾写「出处」。链接在 2026-12-05 逐个抓取核对过；写成引号里的英文
  都是页面原话，没有核实到的说法不写成引文。
- 链接只给人核对、给模型引用，不参与检索（``index.strip_urls``）。
- 涉及本平台的句子都对照过代码；没在 PT 上实测过的会明说。
"""
from __future__ import annotations

from typing import Any, Dict, List


def _sec(section: str, text: str) -> Dict[str, str]:
    return {"section": section, "text": text}


#:Cisco Networking Academy 的 Packet Tracer 教程站（PT 官方帮助与 API 文档都在这里）
_PT_API = "https://tutorials.ptnetacad.net/help/default/NetconRestAPI/index.html"
_PT_NC_HELP = "https://tutorials.ptnetacad.net/help/default/config_NetworkControllers.htm"
_MCP = "https://modelcontextprotocol.io/specification"
#:LangGraph 官方文档站已迁到 docs.langchain.com（1.x）；0.6.11 的内容以仓库 tag 下的源文件为准
_LG = "https://github.com/langchain-ai/langgraph/blob/0.6.11/docs/docs"
_CC = "https://www.cisco.com/c/en/us/td/docs/cloud-systems-management/network-automation-and-management/catalyst-center/2-3-7/user_guide/b_cisco_catalyst_center_user_guide_237/m_configure-network-settings.html"
_IANA = "https://www.iana.org/assignments/service-names-port-numbers/service-names-port-numbers.xhtml"

OFFICIAL_DOCS: List[Dict[str, Any]] = [
    {
        "doc_id": "OFF-NETWORK-SERVICES",
        "title": "网络级设置五项（NTP / Syslog / NetFlow / DNS / AAA）：作用、设备侧命令与验证（Cisco 官方文档）",
        "source": "官方文档",
        "sections": [
            _sec("NTP 时间同步",
                 "NTP（Network Time Protocol）让网络里的设备时钟保持同步——Cisco 的定义："
                 "“The NTP is designed to time-synchronize a network of devices.”。"
                 "设备做客户端：ntp server <服务器IP> [version n] [prefer]（prefer 表示优先用这台）。"
                 "验证：show ntp status（看到 Clock is synchronized 与 stratum 层级）、show ntp associations。"
                 "端口 UDP 123。平台对应：NC「网络级设置」里的 NTP 服务器；时钟对齐是日志、告警时间戳能互相比较的前提。"
                 "出处：Catalyst 3650 16.12《Administering the Device》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3650/software/release/16-12/configuration_guide/sys_mgmt/b_1612_sys_mgmt_3650_cg/administering_the_device.html ；"
                 "IOS 15 M&T《Setting Time and Calendar Services》"
                 "https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/bsm/configuration/15-mt/bsm-15-mt-book/bsm-time-calendar-set.html"),
            _sec("Syslog 日志外送",
                 "Syslog 把设备的系统日志消息发给远程日志服务器，集中留存和检索。"
                 "配置：logging host <服务器IP>；logging trap <级别> 指定发给服务器的最低详细级别（默认 informational，"
                 "比它更严重的消息都会发）。严重级别 0~7，数字越小越严重：0 emergencies 系统不可用、1 alerts 必须立即处理、"
                 "2 critical 严重状况、3 errors、4 warnings、5 notifications 正常但重要、6 informational 信息消息、7 debugging 调试消息。"
                 "验证：show logging（看日志配置与缓冲区内容）。端口 UDP 514。"
                 "出处：Cisco 系统消息日志严重级别表 "
                 "https://www.cisco.com/c/en/us/td/docs/routers/access/wireless/software/guide/SysMsgLogging.html ；"
                 "Catalyst 2960 15.0(1)SE《Configuring System Message Logging》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960/software/release/15-0_1_se/configuration/guide/scg2960/swlog.html"),
            _sec("NetFlow 流量统计",
                 "NetFlow 让设备把“谁和谁在通信、多少流量”汇总成流记录发给采集器。两种配法："
                 "①传统 NetFlow——接口下 ip flow ingress / ip flow egress；全局 ip flow-export destination <采集器IP> <UDP端口>、"
                 "ip flow-export version 9；验证 show ip cache flow、show ip flow export。"
                 "②Flexible NetFlow（模块化）——先定义 flow record（采哪些字段）和 flow exporter（发到哪里），"
                 "再用 flow monitor 把两者绑起来，接口下 ip flow monitor <名字> input 挂载；验证 show flow exporter、show flow monitor、show flow record。"
                 "Cisco 对 Flexible NetFlow 的定位：“Flexible NetFlow uses flows to provide statistics for accounting, network monitoring, and network planning.”。"
                 "端口：NetFlow 没有 IANA 登记的标准端口，2055 / 9995 / 9996 都是习惯用法；IPFIX 的标准端口是 4739。"
                 "平台对应：NC 网络级设置里的 NetFlow 采集器地址和端口。本平台自己没有部署 NetFlow 采集器，带宽数据取自 NC 的接口统计。"
                 "出处：IOS-XE 16《NetFlow》"
                 "https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/netflow/configuration/xe-16/test/nf-xe-16-book/cfg-nflow-data-expt-xe.html ；"
                 "Catalyst 2960-X 15.2(7)E《Flexible NetFlow》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960x/software/15-2_7_e/configuration_guide/b_1527e_consolidated_2960x_cg/m_1525e_flxble_netflow_and_lite.html"),
            _sec("DNS 域名解析",
                 "设备做 DNS 客户端：ip name-server <服务器IP>（最多配 6 个）；ip domain-lookup（域名解析开关，默认开启）；"
                 "ip domain name <域名>（补全主机名用的后缀）。验证：show hosts（默认域名、名称服务器列表、缓存的域名与地址映射）。"
                 "Cisco 对 DNS 的定义：“The DNS protocol controls the Domain Name System (DNS), a distributed database with which you can map hostnames to IP addresses.”。"
                 "端口 53（TCP 与 UDP）。平台对应：NC 网络级设置里的 DNS 服务器；本项目由 SRV-DNS（192.168.50.11）提供解析。"
                 "出处：IOS-XE 17《Configuring DNS》"
                 "https://www.cisco.com/c/en/us/td/docs/routers/ios/config/17-x/ip-addressing/b-ip-addressing/m_configuring_dns.html ；"
                 "Catalyst 2960-X 15.2(7)E《Administering the System》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960x/software/15-2_7_e/configuration_guide/b_1527e_consolidated_2960x_cg/m_sm_swadmn_cg.html"),
            _sec("AAA 认证授权计费",
                 "AAA = Authentication 认证（你是谁）、Authorization 授权（你能做什么）、Accounting 计费（你做了什么）。"
                 "要先 aaa new-model 才能用其它 AAA 命令——Cisco 原文：“To use any of the AAA commands listed in this section or elsewhere, "
                 "you must first enable AAA with the aaa new-model command.”。服务器写法分新旧：IOS-XE（3650 / ISR4331）用 "
                 "tacacs server <名字>，再 address ipv4 <IP> 与 key <密钥>；旧 IOS（如 2960 15.0）用 tacacs-server host <IP> key <密钥>，"
                 "2960-X 从 15.2(7)E3 起这条旧命令已弃用。登录认证：aaa authentication login default group tacacs+ local"
                 "（先走 TACACS+，服务器不可用时回落到本地用户）。验证：show aaa servers。"
                 "端口：TACACS+ 用 TCP 49；RADIUS 认证 UDP 1812、计费 UDP 1813。"
                 "注意：开 AAA 之前先建好本地用户、留一条控制台兜底——Cisco 的提醒是在确认安全服务器正常工作之前，要保留最后手段的访问方式，否则可能把自己锁在外面。"
                 "出处：Catalyst 3650 16.12《Configuring TACACS+》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst3650/software/release/16-12/configuration_guide/sec/b_1612_sec_3650_cg/configuring_tacacs.html ；"
                 "Catalyst 2960-X 15.2(7)E《TACACS+》"
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960x/software/15-2_7_e/configuration_guide/b_1527e_consolidated_2960x_cg/m_sec_tacacs_cg_cauvery.html ；"
                 "show aaa servers 见 Catalyst 2960-X 15.2(4)E 命令参考 "
                 "https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960x/software/15-2_4_e/command_reference/b_1524e_consolidated_2960x_cr/b_1524e_consolidated_2960x_cr_chapter_01001.html ；"
                 "锁定警告出自 Cisco AS5300 配置指南 "
                 "https://www.cisco.com/en/US/docs/routers/access/as5300/software/configuration/guide/5300sec2.html"),
            _sec("端口一览",
                 "协议与端口（IANA 服务名与端口号登记表）：NTP 123/UDP；Syslog 514/UDP；DNS domain 53/TCP+UDP；"
                 "TACACS tacacs 49/TCP；RADIUS radius 1812/UDP+TCP、radius-acct 1813/UDP+TCP；IPFIX ipfix 4739/TCP+UDP。"
                 "登记表里没有 netflow 这个服务名——NetFlow 没有标准端口。"
                 "出处：IANA《Service Name and Transport Protocol Port Number Registry》"
                 "https://www.iana.org/assignments/service-names-port-numbers/service-names-port-numbers.xhtml"),
            _sec("和 Catalyst Center 的对应关系",
                 "Cisco 官方的控制器产品 Catalyst Center 里，Network Settings 在一个页面上配全网的服务器参数。"
                 "官方说明：“You can create network settings that become the default for your entire network.”；"
                 "全局设置（Global）影响整个网络，包含 DHCP、DNS、AAA、NTP 等服务器；站点设置（Site）覆盖全局设置；"
                 "遥测类（Syslog、SNMP Trap、NetFlow 采集器）也在这里配。"
                 "Packet Tracer 的 Network Controller 是它的教学简化版。本平台的「网络级设置」对应的就是这个概念：一处修改、全网设备生效，而不是逐台敲命令。"
                 "出处：Cisco Catalyst Center User Guide 2.3.7《Configure Network Settings》"
                 "https://www.cisco.com/c/en/us/td/docs/cloud-systems-management/network-automation-and-management/catalyst-center/2-3-7/user_guide/b_cisco_catalyst_center_user_guide_237/m_configure-network-settings.html"),
            _sec("常见问题",
                 "平台的网络级设置改的到底是什么？——改的是 NC 上那一份全网配置（NTP / Syslog / NetFlow / DNS / AAA 五组），由 NC 下发给纳管设备；"
                 "平台的动作是预览逐行差异 → 人工确认 → 下发 → 回读验证 → 不一致自动回滚。"
                 "交换机上 ip name-server 最多能配几个？——最多 6 个（ip name-server <服务器IP>，可重复配置）。"
                 "tacacs 和 radius 分别用哪个端口？——TACACS+ 用 TCP 49；RADIUS 认证用 UDP 1812、计费用 UDP 1813。"
                 "下发之后怎么在设备上确认？——按上面各项的验证命令在设备 CLI 上看（show ntp status、show logging 等）。"
                 "NC 的北向 API 读不到设备的 running-config，平台的回读验证核对的是 NC 侧保存值，设备侧要人工确认。"
                 "Packet Tracer 里这些命令都支持吗？——上面写的是真实 IOS / IOS-XE 的命令，PT 只实现了其中一部分，以实际敲命令的结果为准。"
                 "本平台在 PT 9.0.0 上做过端到端实测的是 NTP 一项（2026-12-05：下发 → NC 回读一致 → 回滚 → 整份设置与变更前相同；"
                 "设备侧按当时的实测记录人工核对过 running-config），其余四项的下发表单已实现，但没有做过设备侧验证。"
                 "出处：Cisco Catalyst Center User Guide 2.3.7《Configure Network Settings》"
                 + _CC
                 + " ；IANA 端口登记表 " + _IANA + "；设备侧命令的出处见本篇各节的 Cisco 配置指南链接"),
        ],
    },
    {
        "doc_id": "OFF-PT-NC-API",
        "title": "Packet Tracer Network Controller 北向 REST API（Cisco 官方文档）",
        "source": "官方文档",
        "sections": [
            _sec("官方文档在哪",
                 "Cisco Networking Academy 的 Packet Tracer 教程站上有官方的《Cisco Packet Tracer Northbound API for Network Controller Device》"
                 "（版本 1.0.0），是一份单页 API 参考。官方对 NC 的描述：“Various features and information state available on Network Controller "
                 "devices can be accessed programmatically via extensive REST API over HTTP.”。"
                 "请求基址 http://<NC地址>:<端口>/api/v1/；认证用 POST /ticket 换令牌，后续请求放在 X-Auth-Token 请求头里。"
                 "仓库 docs/pt-network-controller-help.md 是 NC 帮助页的摘录，只覆盖概念和 ticket / inventory-count / flow-analysis 三个示例，"
                 "完整端点要查官方 API 页。"
                 "出处：" + _PT_API + " ；NC 帮助页 " + _PT_NC_HELP),
            _sec("端点分组",
                 "官方 API 页按功能分组：Tickets（令牌）、Inventory（network-device 设备清单）、Host Operation（host 终端）、"
                 "Global Credentials（设备凭据）、Assurance / Dashboard（健康与状态）、Discovery（自动发现）、Flow Analysis（路径分析）、"
                 "Network Wide Settings（网络级设置）、QoS（策略与标签）、Topology（物理拓扑）、Users / User Roles（用户与角色）。"
                 "本平台后端用到的：ticket、network-device、host、global-credential/cli、discovery、flow-analysis、wan/network-wide-setting。"
                 "出处：" + _PT_API),
            _sec("网络级设置的读与写",
                 "官方 API 页在 Network Wide Settings 下给出两个函数：getNetworkWideSetting 对应 GET /api/v1/wan/network-wide-setting，"
                 "updateNetworkWideSetting 对应 PUT /api/v1/wan/network-wide-setting，说明是“Save and apply the network wide settings to managed devices”，"
                 "并注明只支持运行 IOS-XE 的设备和 Switch 2960-24TT。本平台在 PT 9.0.0 上实测的也是这条路径：GET 读整份设置，PUT 写回，五个设置组是 "
                 "ntp{serverIp}、syslog[{serverIp}]、netflow{port, reflectionIp}、dns[{ipAddress, name}]、aaa{ipAddress, key}。"
                 "PUT 是合并语义：没提交的字段保持不变，要清空得提交空字符串（NC 自己的 Web 界面就是这么做的）。"
                 "平台的做法是先读出来留底，回滚时把留底原样写回。路径必须带 wan/ 前缀——写成 /network-wide-setting 时 PT 9 返回 500。"
                 "实测记录（2026-12-05，campus-v2 拓扑）：下发 NTP 服务器 203.0.113.123 → NC 回读一致 → 回滚 → 整份设置的 SHA-256 与变更前相同，"
                 "14 台设备全程 Managed / Reachable；同一变更重复回滚返回 409。"
                 "出处：" + _PT_API + "（合并语义、返回码与 PT 9.0.0 上的实际表现为本平台实测）"),
            _sec("能力与边界",
                 "NC API 读到的是 NC 自己的数据（设备清单、健康度、告警、拓扑、路径分析），读不到设备的 running-config；"
                 "设备侧的配置变化只能在设备 CLI 上人工核对。写入接口只对 NC 支持的设备生效。"
                 "PT 9.0.0 上的实测情况：网络级设置可用；设备纳管 POST /network-device 可用（返回 201 和 discoveryId）；"
                 "QoS 策略接口（/policy、/policy/tag 等）返回畸形响应，本平台因此不提供 QoS 下发；"
                 "取票 POST /ticket 成功时返回的状态码是 201。"
                 "本平台对 NC 的写入都走后端的变更闭环（NC_WRITE_ENABLED）；AI 助手发起的网络变更默认被后端拒绝"
                 "（AGENT_NETWORK_CHANGES=false，实测返回 403 且 NC 设置不变），必须由人在页面上确认。"
                 "出处：" + _PT_API + "（可用性为本平台实测）；变更流程见本项目的真实运维边界条目"),
        ],
    },
    {
        "doc_id": "OFF-INCIDENT-SLA",
        "title": "故障单 / SLA / MTTA / MTTR / 维护窗口 / 变更管理：行业定义与官方出处",
        "source": "官方文档",
        "sections": [
            _sec("故障与服务请求",
                 "ITIL 4 的定义：incident（故障）是 “An unplanned interruption to a service or reduction in the quality of a service.”"
                 "（对服务的计划外中断，或服务质量下降）；incident management 实践的目标是 "
                 "“minimizing the negative impact of incidents by restoring normal service operation as quickly as possible。”。"
                 "service request（服务请求）是用户发起、已被约定为服务交付正常一部分的请求，它不是故障。"
                 "major incident 是有重大业务影响、需要立即协同处置的故障；known error 是已分析但尚未解决的问题；"
                 "workaround 是彻底解决之前用来降低或消除影响的临时办法。"
                 "平台对应：告警回答“哪里出了问题”，故障单回答“谁在处理、到哪一步、花了多久”；静默的告警和维护窗口内的告警不建单。"
                 "出处：PeopleCert《ITIL 4 Foundation Glossary》（官方术语表 PDF，词条 incident / incident management / major incident / "
                 "service request / known error / workaround）"),
            _sec("MTTA / MTTR / MTBF 怎么定义",
                 "Atlassian 的事故指标页：MTTA（mean time to acknowledge）是 “the average time it takes from when an alert is triggered to "
                 "when work begins on the issue.”——从告警触发到有人开始处理。MTTR 里的 R 有四种含义："
                 "“The R can stand for repair, recovery, respond, or resolve.”——报这个指标时必须说明口径。"
                 "PagerDuty 的口径从事故创建时刻起算：MTTA 到首次确认，MTTR（mean time to resolve）到解决。"
                 "MTBF 是两次可修复故障之间的平均运行时间；可用度 Availability = MTBF / (MTBF + MTTR)。"
                 "平台口径：MTTA = 认领时间 − 建单时间；MTTR = 标记解决时间 − 建单时间；SLA 和超时升级都从建单时刻（clock_at）起算，"
                 "默认 60 分钟内未解决记一次违约；未认领的单每到 30 / 60 / 120 分钟升级一次。"
                 "常见问法：SLA 从什么时候开始算？——从建单时刻算，不是从告警第一次出现算，所以平台停机期间积压的告警、"
                 "熬过维护窗口才建单的告警，不会一建出来就已超时。停机的那段时间算不算超时？——不算：平台采不到数据的时段"
                 "（服务停机、PT 关着、NC 长时间不可用）不计时，恢复后把计时起点整体顺延，时间线上记一条“计时顺延”。"
                 "出处：Atlassian《Common incident metrics》https://www.atlassian.com/incident-management/kpis/common-metrics ；"
                 "PagerDuty《Incident analytics》https://docs.pagerduty.com/incident-management/analytics"),
            _sec("告警必须可执行",
                 "Google SRE Book 第 6 章《Monitoring Distributed Systems》：“Every page should be actionable.”——每条寻呼都应该可以行动；"
                 "一条告警规则该不该保留，看它检测的是不是紧急、可行动、用户正在或即将受影响的状况。"
                 "该章提出的四个黄金信号——“The four golden signals of monitoring are latency, traffic, errors, and saturation.”"
                 "（延迟、流量、错误、饱和度）。"
                 "SRE Workbook《Alerting on SLOs》一章把 SLO 转成告警时明确要求做告警抑制："
                 "“To avoid multiple alerts from firing if all conditions are true, you need to implement alert suppression.”。"
                 "平台对应：同一故障连续 3 轮采集异常才生成告警（防抖）；同源告警归并；上游设备故障时抑制下游派生告警。"
                 "出处：https://sre.google/sre-book/monitoring-distributed-systems/ ；"
                 "https://sre.google/workbook/alerting-on-slos/"),
            _sec("维护窗口期间告警怎么办",
                 "Zabbix 官方手册：“Maintenance is used to suppress problems during predefined time periods.”——维护期用于在预先定义的时间段里抑制问题；"
                 "“the Zabbix server (or proxy) always collects data regardless of the maintenance type”——无论哪种维护期，数据采集都不停。"
                 "勾选 Pause operations for suppressed problems 后，维护期间升级步骤（发通知、执行远程命令）会被忽略；"
                 "维护期间新产生的问题不发恢复通知。Prometheus Alertmanager：Silences 是 “a straightforward way to simply mute alerts for a given time”；"
                 "inhibition 规则是 “An inhibition rule mutes an alert (target) matching a set of matchers when an alert (source) exists that "
                 "matches another set of matchers.”——源告警存在时静音目标告警，也就是根因 / 上游抑制；"
                 "mute_time_intervals 让路由在指定时间段 “will not send any notifications, but otherwise acts normally”。"
                 "平台对应：维护窗口命中的告警不通知、不建故障单，但采集、告警记录、恢复判定照常；窗口结束后自动恢复通知。"
                 "出处：Zabbix《Maintenance》https://www.zabbix.com/documentation/current/en/manual/maintenance ；"
                 "Prometheus《Alertmanager》https://prometheus.io/docs/alerting/latest/alertmanager/ ；"
                 "《Alertmanager configuration》https://prometheus.io/docs/alerting/latest/configuration/"),
            _sec("事故响应角色与复盘",
                 "Google SRE Book 第 14 章《Managing Incidents》（ITIL 把 incident 译作事件，本平台叫故障；这一节里“事故”和“故障”是同一个意思）："
                 "事故指挥（Incident Commander）掌握事故的全局状态——"
                 "“The incident commander holds the high-level state about the incident.”；"
                 "处置期间只有运维组可以改系统——“The operations team should be the only group modifying the system during an incident.”；"
                 "首要原则是 “Stop the bleeding, restore service, and preserve the evidence for root-causing.”。"
                 "常见问法：出了故障谁来指挥、谁才能动系统？——指挥是 Incident Commander，动系统的只能是运维组。"
                 "第 15 章《Postmortem Culture》：复盘对事不对人——“Blameless postmortems are a tenet of SRE culture.”。"
                 "平台对应：故障单的责任人字段和时间线（认领 / 升级 / 解决 / 关闭都留痕）就是最小的“谁在处理”记录。"
                 "出处：https://sre.google/sre-book/managing-incidents/ ；https://sre.google/sre-book/postmortem-culture/"),
            _sec("变更管理与回滚",
                 "ITIL 4 的 change enablement 实践：“The practice of ensuring that risks are properly assessed, authorizing changes to proceed "
                 "and managing a change schedule in order to maximize the number of successful service and product changes.”——"
                 "先评估风险、再授权、再排期；standard change 是低风险、预先授权、有文档的变更；变更实施后要做实施后评审（post-implementation review）。"
                 "AWS Well-Architected（Reliability Pillar）：把自动回滚放进发布流程，能 “return your workload to its previously-working operational state”。"
                 "SRE Book 的应急响应章用一次事故说明回滚流程必须事先演练——那次事故里 “we hadn't tested our rollback procedures in a test environment”，"
                 "有缺陷的回滚流程拖长了故障时间。"
                 "平台对应：变更前预览逐行差异 → 人工确认执行 → 回读验证 → 与预期不一致自动回滚；同一变更重复回滚返回 409。"
                 "出处：AWS《REL08-BP05 Deploy changes with automation》"
                 "https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_tracking_change_management_automated_changemgmt.html ；"
                 "https://sre.google/sre-book/emergency-response/ ；ITIL 术语出处同上"),
            _sec("自动化要不要留人工确认",
                 "Google SRE Book 第 7 章《The Evolution of Automation at Google》：“automation is a force multiplier, not a panacea.”——"
                 "自动化是放大器，不是万灵药；“doing automation thoughtlessly can create as many problems as it solves”——"
                 "不动脑子的自动化制造的问题和解决的一样多，自动流程应当限定在定义清楚的范围内。"
                 "平台对应：AI 助手只产出待确认的动作，不直接执行写操作；AI 发起的网络变更被后端拒绝；人在页面确认之后才下发。"
                 "出处：https://sre.google/sre-book/automation-at-google/"),
            _sec("常见问题",
                 "MTTA 和 MTTR 有什么区别？——MTTA 是“多久有人响应”，MTTR 是“多久恢复”；本平台分别从建单时刻算到认领、算到标记解决。"
                 "维护窗口期间还会发告警通知吗？——不会。窗口内命中的告警只记录不通知，采集和恢复判定照常，窗口结束后恢复通知。"
                 "为什么 AI 不能直接改网络配置？——AI 只产出待确认动作，写操作由人确认后经后端变更闭环执行；AI 发起的网络变更会被后端拒绝。"
                 "变更下发了但结果不对怎么办？——平台回读验证，发现与预期不一致就自动回滚到下发前留底的那份设置。"
                 "故障单的优先级怎么定？——Atlassian Jira Service Management（与 ITIL 对齐）的说法是 “Priority is based on impact and urgency”，"
                 "即影响面 × 紧急程度；本平台由告警级别决定，critical 告警自动建单。"
                 "出处：https://support.atlassian.com/jira-service-management-cloud/docs/how-impact-and-urgency-are-used-to-calculate-priority/ ；其余同上各节"),
        ],
    },
    {
        "doc_id": "OFF-MCP-SPEC",
        "title": "MCP（Model Context Protocol）官方规范要点（含版本差异）",
        "source": "官方文档",
        "sections": [
            _sec("是什么、三种角色",
                 "MCP 是让 LLM 应用和外部能力对接的开放协议。官方架构页：“The Model Context Protocol (MCP) follows a client-host-server "
                 "architecture where each host can run multiple client instances.”。三个角色：Host（发起连接的 LLM 应用）、"
                 "Client（宿主内部的连接器，每个 client 只与一个 server 一对一）、Server（提供上下文和能力的服务）。"
                 "平台对应：自建 MCP Server（campus-twin/mcp_server/，stdio）对外开放 10 个只读工具、4 个资源、3 个提示词；"
                 "MCP Client 桥接（mcp_bridge/）让 AI 运维助手能调用外部 MCP Server。"
                 "出处：" + _MCP + "/2026-07-28/architecture.md"),
            _sec("服务端三种能力",
                 "Tools（工具）：模型可以调用的函数，官方定位是 model-controlled，模型可以自动发现并调用。"
                 "Prompts（提示词）：给用户选用的消息模板，定位是 user-controlled。"
                 "Resources（资源）：给模型或用户用的上下文数据，由宿主应用决定如何纳入——2025-11-25 及之前叫 application-controlled，"
                 "2026-07-28 版改称 application-driven。"
                 "平台对应：10 个 tools（get_devices、get_alerts、trace_path 等）全部只读；4 个 resources（campus://scene、campus://topology 等）；"
                 "3 个 prompts（troubleshoot_port_down 等）。"
                 "出处：" + _MCP + "/2026-07-28/server/tools.md ；" + _MCP + "/2026-07-28/server/prompts.md ；"
                 + _MCP + "/2026-07-28/server/resources.md"),
            _sec("客户端提供的能力",
                 "Server 也可以反向请求 Client：Sampling（让 server 经 client 请求一次 LLM 补全）、Roots（client 告诉 server 它关心的目录边界，"
                 "只是提示，不是访问控制）、Elicitation（server 经 client 向用户要信息）。"
                 "2026-07-28 版起 Sampling 与 Roots 标为弃用（SEP-2577）：规范里至少再保留 12 个月，新实现不应再采用。"
                 "本平台的 MCP Server 没有用到这三项。"
                 "出处：" + _MCP + "/2026-07-28/client/sampling.md ；" + _MCP + "/2026-07-28/client/roots.md ；"
                 + _MCP + "/2026-07-28/client/elicitation.md"),
            _sec("传输层",
                 "两种标准传输：stdio（client 把 server 作为子进程启动，用换行分隔的 JSON-RPC 消息）和 Streamable HTTP。"
                 "官方说明：“Streamable HTTP was introduced in protocol version 2025-03-26 as a replacement for the HTTP+SSE transport "
                 "from protocol version 2024-11-05.”——最早的 HTTP+SSE 传输已被取代。2026-07-28 版又去掉了 GET 流端点和协议级会话，"
                 "每个请求自带协议版本（HTTP 上放在 MCP-Protocol-Version 请求头）。本平台的 Server 与 Client 桥接都用 stdio。"
                 "出处：" + _MCP + "/2026-07-28/basic/transports/streamable-http.md"),
            _sec("连接生命周期：握手还是无握手",
                 "2025-11-25 及之前的版本必须握手：“The initialization phase MUST be the first interaction between client and server.”——"
                 "client 发 initialize（带上支持的协议版本与能力）→ server 响应 → client 发 initialized 通知，之后才是正常请求。"
                 "2026-07-28 版改成无状态：“There is no negotiation handshake. Every request carries its protocol version, and the server "
                 "accepts or rejects each request independently.”——每个请求在 _meta 里带协议版本（HTTP 上还有 MCP-Protocol-Version 请求头），"
                 "server 不支持该版本就返回 UnsupportedProtocolVersionError，并列出自己支持的版本。"
                 "出处：" + _MCP + "/2025-11-25/basic/lifecycle.md ；" + _MCP + "/2026-07-28/basic/versioning.md"),
            _sec("版本与本平台用的 SDK",
                 "规范站当前列出的版本：2024-11-05、2025-03-26、2025-06-18、2025-11-25、2026-07-28（最新）。"
                 "本平台 mcp_bridge 用的 Python SDK 是 mcp 1.30.0：LATEST_PROTOCOL_VERSION = 2025-11-25，"
                 "DEFAULT_NEGOTIATED_VERSION = 2025-03-26，支持 2024-11-05 / 2025-03-26 / 2025-06-18 / 2025-11-25——"
                 "也就是还停在“有握手”的这一代，不支持 2026-07-28 的无握手方式"
                 "（2026-12-05 核对 SDK 源码 mcp/types.py 与 mcp/shared/version.py）。"
                 "出处：" + _MCP + "/2025-11-25 ；" + _MCP + "/2026-07-28/basic/versioning.md"),
            _sec("授权",
                 "授权是可选的，只在 HTTP 传输上适用；规范要求基于 OAuth 2.1：受保护的 MCP server 是 OAuth 2.1 的 resource server，"
                 "MCP client 是 OAuth 2.1 client；stdio 传输不走这套，凭据从环境取。"
                 "平台对应：Server 只走本机 stdio，不做协议层授权；能做什么由工具白名单限制（全部只读）。"
                 "出处：" + _MCP + "/2026-07-28/basic/authorization.md"),
            _sec("常见问题",
                 "MCP 和 function calling 有什么区别？——function calling 解决“某个模型 ↔ 它的宿主”之间的工具调用；"
                 "MCP 把工具、资源、提示词做成跨客户端复用的标准协议，同一个 MCP Server 可以被不同宿主使用。两者不冲突："
                 "原生工具走 function calling，外部工具走 MCP 桥。"
                 "tools、resources、prompts 分别是给谁控制的？——tools 由模型控制（model-controlled），模型可以自动发现并调用；"
                 "prompts 由用户控制（user-controlled），用户显式选用；resources 由宿主应用决定如何使用"
                 "（旧版叫 application-controlled，2026-07-28 版叫 application-driven）。"
                 "MCP 现在还要不要 initialize 握手？——看协议版本：2025-11-25 及之前必须；2026-07-28 起改为每个请求自带版本，没有握手。"
                 "Sampling 和 Roots 是什么？——客户端提供给 server 的能力（借 client 请求 LLM 补全、声明工作目录边界），2026-07-28 版起都已弃用。"
                 "出处："
                 + _MCP + "/2026-07-28/server/tools.md ；" + _MCP + "/2026-07-28/server/prompts.md ；"
                 + _MCP + "/2026-07-28/server/resources.md ；" + _MCP + "/2026-07-28/basic/versioning.md"),
        ],
    },
    {
        "doc_id": "OFF-SSE-SPEC",
        "title": "SSE（Server-Sent Events）规范要点与 /api/chat/stream 的对应",
        "source": "官方文档",
        "sections": [
            _sec("规范要点",
                 "SSE 是服务器向浏览器单向推送文本事件的机制，定义在 WHATWG HTML 标准的 Server-sent events 一章。"
                 "事件流的 MIME 类型是 text/event-stream，编码必须是 UTF-8（“Event streams in this format must always be encoded as UTF-8.”）。"
                 "一个事件由若干字段行组成：event（事件类型，缺省是 message——“The default event type is message”）、"
                 "data（数据；多行 data 用换行拼接）、id（事件 ID，记入 last event ID）、retry（纯数字时设为重连等待的毫秒数）。"
                 "出处：WHATWG HTML Standard《Server-sent events》https://html.spec.whatwg.org/multipage/server-sent-events.html"),
            _sec("断线了怎么处理",
                 "规范层的约定：浏览器的 EventSource 连接断开后默认自动重连，重连时把最后收到的事件 ID 放进 Last-Event-ID 请求头"
                 "（“Set (Last-Event-ID, lastEventIDValue) in request's header list.”），服务端可以据此补发；"
                 "服务端用 retry 字段控制客户端多久后重试。"
                 "本平台的做法不同：/api/chat/stream 是 POST（要在请求体里带问题），而 EventSource 只支持 GET，"
                 "所以前端用 fetch + ReadableStream 手工解析 data: 行——没有 EventSource 的自动重连，一次问答对应一个请求，"
                 "中断后由用户重新提问（「停止生成」按钮主动中断）。服务端检测到客户端断开就停止推送并释放资源；"
                 "流式失败只发 error 事件，不影响非流式 /api/chat。"
                 "出处：WHATWG HTML Standard《Server-sent events》https://html.spec.whatwg.org/multipage/server-sent-events.html ；"
                 "平台实现见 frontend/src/api/agentClient.js 的 chatStream"),
            _sec("常见问题：事件有哪些",
                 "SSE 事件有哪些？——POST /api/chat/stream 返回 text/event-stream，每行 data: {json}，事件类型："
                 "meta（conversation_id / provider / model / engine）、status（stage：classify / retrieve / tool / aggregate）、"
                 "tool（name / ok / elapsed_ms）、token（text 增量）、action（待确认的 action 对象）、"
                 "done（answer / trace / elapsed_ms / conversation_id）、error（message）。"
                 "断线怎么处理？——见上一节：规范里 EventSource 会自动重连并带 Last-Event-ID；本平台的流式问答是 POST + fetch，不自动重连，"
                 "断开后服务端停止推送，用户重新提问即可。"
                 "出处：WHATWG HTML Standard《Server-sent events》https://html.spec.whatwg.org/multipage/server-sent-events.html ；"
                 "事件契约见本项目的 SSE 流式契约条目"),
        ],
    },
    {
        "doc_id": "OFF-LANGGRAPH-HITL",
        "title": "LangGraph interrupt / checkpointer 的官方语义（0.6.11 文档）",
        "source": "官方文档",
        "sections": [
            _sec("interrupt 恢复时节点会重跑",
                 "官方 Human-in-the-loop 文档：恢复执行时 “The graph resumes execution from the beginning of the node where interrupt(...) "
                 "was initially called.”，从节点开头到 interrupt 之间的代码都会再执行一遍——"
                 "“All code from the beginning of the node to the interrupt will be re-executed.”。"
                 "所以 interrupt 之前的代码必须幂等、不能有重复执行的副作用；interrupt 最好放在节点开头或单独的节点里。"
                 "平台对应：待确认动作落库带 CAS 防重，人工确认后才执行，恢复时不会重复下发。"
                 "出处：" + _LG + "/how-tos/human_in_the_loop/add-human-in-the-loop.md"),
            _sec("checkpointer 与 thread_id",
                 "用 interrupt 必须配 checkpointer（“A checkpointer is required to persist graph state.”）；"
                 "调用带 checkpointer 的图必须指定 thread_id；SqliteSaver 适合实验和本地，生产用 PostgresSaver；"
                 "graph.get_state(config) 看最新状态，graph.get_state_history(config) 看整条历史。"
                 "某个节点失败时，同一个 superstep 里已经成功的节点不会重跑——LangGraph 会存下这些待写入的结果"
                 "（“we don't re-run the successful nodes”）。"
                 "平台对应：thread_id = conversation_id，SqliteSaver 持久化，每个 superstep 存档。"
                 "出处：" + _LG + "/concepts/persistence.md"),
            _sec("恢复与一次恢复多个中断",
                 "用 Command(resume=...) 恢复；一个节点里有多个 interrupt 时，可以用 Command(resume={...}) 传字典、"
                 "按 interrupt id 一次性恢复多个。"
                 "恢复前可以先用 update_state(..., as_node=...) 校验或修改状态；as_node 表示这次更新算作哪个节点做的，从而控制下一个执行的节点。"
                 "出处：" + _LG + "/how-tos/human_in_the_loop/add-human-in-the-loop.md ；" + _LG + "/concepts/persistence.md"),
            _sec("静态断点与动态中断",
                 "官方把中断分两类：动态中断——在节点内部按当前状态调用 interrupt；"
                 "静态中断——编译时用 interrupt_before / interrupt_after 指定在某个节点之前或之后暂停。"
                 "静态断点同样需要 checkpointer，用 graph.invoke(None, config) 继续。"
                 "出处：" + _LG + "/concepts/human_in_the_loop.md"),
            _sec("同一会话连续发消息",
                 "同一个 thread 上一次运行还没结束又提交了新输入，官方叫 double texting；"
                 "LangGraph Platform 的处理策略有 Reject（拒绝）、Enqueue（排队）、Interrupt（打断当前运行）、Rollback（回滚后重跑）。"
                 "这是平台侧的概念——开源库本身不限制并发提交，要应用自己处理。"
                 "出处：" + _LG + "/concepts/double_texting.md"),
            _sec("文档版本说明",
                 "LangGraph 官方文档站已从 langchain-ai.github.io/langgraph 迁到 docs.langchain.com（现在是 1.x 文档，部分写法与 0.6.x 不同，"
                 "例如 1.x 不推荐在循环里反复调用 interrupt）。本平台用的是 langgraph 0.6.11，"
                 "这里引用的是官方仓库 tag 0.6.11 下的文档源文件，与依赖版本对应。"
                 "出处：https://docs.langchain.com/oss/python/langgraph/interrupts ；" + _LG + "/concepts/human_in_the_loop.md"),
        ],
    },
    {
        "doc_id": "OFF-RAG-PAPERS",
        "title": "RAG 检索与评测的原始出处：RAG / BM25 / RRF / RAGAS / MRR",
        "source": "官方文档",
        "sections": [
            _sec("RAG",
                 "RAG（Retrieval-Augmented Generation）来自 Lewis 等人 2020 年的论文《Retrieval-Augmented Generation for Knowledge-Intensive "
                 "NLP Tasks》（NeurIPS 2020，arXiv:2005.11401）：把预训练的参数化记忆（模型参数）和非参数化记忆（检索到的文档）结合起来——"
                 "摘要原话：“models which combine pre-trained parametric and non-parametric memory for language generation”。"
                 "出处：https://arxiv.org/abs/2005.11401"),
            _sec("BM25",
                 "BM25 是概率检索框架 PRF 下最成功的文本检索算法，系统的总结是 Robertson 与 Zaragoza 2009 年的"
                 "《The Probabilistic Relevance Framework: BM25 and Beyond》（Foundations and Trends in Information Retrieval）。"
                 "要点是两个参数：k1 控制词频饱和——词频再高分数也不无限涨，本平台取 1.5；"
                 "b 控制文档长度归一化——长文档被压低多少，取 0.75。更早的出处是 1995 年 TREC-3 的 Okapi 系统。"
                 "出处：https://doi.org/10.1561/1500000019 ；https://trec.nist.gov/pubs/trec3/t3_proceedings.html"),
            _sec("RRF",
                 "RRF（Reciprocal Rank Fusion）来自 Cormack、Clarke 与 Büttcher 的 SIGIR 2009 论文《Reciprocal Rank Fusion outperforms Condorcet "
                 "and individual Rank Learning Methods》：只按各路的名次融合，不依赖分数的量纲——每路贡献 1/(k + 名次)，"
                 "常数 k = 60（论文说明 “k = 60 was fixed during a pilot investigation”）。本平台用 k=60 融合 BM25 与向量两路。"
                 "出处：https://doi.org/10.1145/1571941.1572114"),
            _sec("RAGAS 评测指标",
                 "RAGAS 来自 Es 等人的 EACL 2024 Demo 论文《RAGAs: Automated Evaluation of Retrieval Augmented Generation》"
                 "（arXiv:2309.15217，arXiv 上题名首字母写作 Ragas）。"
                 "论文定义了三个指标：Faithfulness（答案里的说法能否由检索到的上下文推出）、Answer Relevance（答案是否直接回应了问题）、"
                 "Context Relevance（上下文里是否只包含回答问题所需的信息）。"
                 "后来 RAGAS 库的文档又增加了 Context Precision（相关块是否排在前面）和 Context Recall（需要的信息有多少被检索到），"
                 "这两个不在论文正文里。"
                 "出处：https://arxiv.org/abs/2309.15217 ；https://aclanthology.org/2024.eacl-demo.16/ ；"
                 "https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/context_precision/"),
            _sec("MRR",
                 "MRR（Mean Reciprocal Rank）在问答评测里的用法出自 Voorhees 与 Tice 的 TREC-8 Question Answering Track 评测报告（1999）："
                 "每道题的得分是 “the reciprocal of the rank at which the first correct response was returned”，"
                 "前几个回答里没有正确答案记 0，再对所有题取平均。"
                 "出处：https://trec.nist.gov/pubs/trec8/papers/qa8.ps"),
            _sec("本平台评测口径",
                 "RAG 评测（eval_rag.py）对比 3 种分块策略 × 4 种检索配置，指标是 recall@5、MRR、引用准确率、引用可溯源率和 faithfulness；"
                 "相关判定按“知识主题”——命中的块与标准答案属于同一主题文档就算相关，三种分块的数字可以直接比。两点要说清楚："
                 "①引用准确率偏低是标注不全造成的——每道题只标了标准答案所在的主题，其余被引用的块没有标注，不代表无关；"
                 "②这里的 faithfulness 是启发式指标（引用文本对查询关键词的覆盖率），不是 RAGAS 那种用 LLM 判断“答案是否忠于上下文”的 faithfulness。"
                 "另配一组无关问题负例，要求线上配置全部判无命中。"
                 "出处：指标定义见本篇各节（https://arxiv.org/abs/2309.15217 等）；评测脚本是 app/agent/rag/eval_rag.py"),
        ],
    },
]
