# -*- coding: utf-8 -*-
"""W15 RAG 评测闭环（纯标准库，离线可重复）。

对比：
- 3 种 chunking：fixed / section / semantic；
- 4 种检索配置：BM25 / 向量 / hybrid（RRF）/ hybrid+rerank。

指标（相关判定统一按「知识主题」：命中块与标准答案属于同一主题文档即算相关，
所以三种 chunking 的数字可以直接比；核心整段块和它的章节块算同一主题）：
- recall@5：top5 内是否命中 gold（gold id 或 gold 关键词；一条题可以有多个 gold）；
- MRR：第一个 gold 的倒数排名；
- 引用准确率：top5 引用中与 gold 同主题的占比（citation_precision）；
- 引用可溯源率：引用 chunk id 都能在语料中找到（citation_traceability）；
- faithfulness：引用 chunk 文本对 query 关键词的覆盖率（启发式，可选接入 LLM judge）。

上面的网格不经过无命中门槛（只比排序）。线上实际配置（默认章节语料 + 门槛）单列在
``runtime`` 里，并配一组「无关问题应当无命中」的负例（``NEGATIVE_QUERIES``）。

输出：``app/agent/eval/rag_report.json`` + 控制台表格。
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.agent.rag.chunking import chunk_documents, chunk_stats
from app.agent.rag.corpus import SOURCE_DOCUMENTS, get_chunks, knowledge_family
from app.agent.rag.hybrid import (
    DEFAULT_MIN_BM25_SCORE,
    DEFAULT_MIN_COVERAGE,
    DEFAULT_MIN_STRONG_BM25,
    DEFAULT_MIN_TITLE_COVERAGE,
    HybridSearcher,
    _coverage,
)
from app.agent.rag.index import fold_yes_no_question, strip_urls, tokenize

ROOT = Path(__file__).resolve().parents[3]
REPORT_PATH = ROOT / "app" / "agent" / "eval" / "rag_report.json"

STRATEGIES: Tuple[str, ...] = ("fixed", "section", "semantic")
MODES: Tuple[str, ...] = ("bm25", "vector", "hybrid", "hybrid_rerank")
RUNTIME_MODE = "hybrid_rerank"

#: 无关问题（线上必须返回空）：除了完全离题的，故意放几条和知识库共用词面的硬负例
#: （食堂 Wi-Fi、宿舍断电、开机密码、校园 WiFi）——只靠词面交集不该判成有知识
NEGATIVE_QUERIES: Tuple[str, ...] = (
    "食堂的 Wi-Fi 密码是多少？", "食堂今天吃什么", "今天天气怎么样", "xyzzy 不存在的问题",
    "学校校长是谁", "明天会不会下雨", "帮我写一首关于春天的诗", "北京到上海的高铁几点发车",
    "宿舍晚上几点断电", "校园卡在哪里充值", "学费怎么交", "图书馆几点开门",
    "怎么重置电脑的开机密码", "食堂的饭菜好吃吗", "校历什么时候放寒假",
    "学校有哪些社团", "寒假宿舍能住吗", "怎么用手机连接校园 WiFi", "食堂几点开门",
    "学校运动会什么时候开",
)

#: 评测 query（条数见 report.queries.count），覆盖 8 类；gold_ids 可列多个（都是正确答案）
EVAL_QUERIES: List[Dict[str, Any]] = [
    # 配置（7）
    {"id": "q01", "category": "配置", "query": "2960 上联核心 trunk 怎么配置",
     "gold_ids": ["K-CFG-2960-UPLINK"], "gold_keywords": ["trunk", "switchport mode trunk"]},
    {"id": "q02", "category": "配置", "query": "3650 核心 SVI 网关地址怎么配",
     "gold_ids": ["K-CFG-CORE3650-S03"], "gold_keywords": ["SVI", "192.168.10.1"]},
    {"id": "q03", "category": "配置", "query": "4331 边界路由器 NAT 怎么做",
     "gold_ids": ["K-CFG-ROUTER4331-S03"], "gold_keywords": ["NAT", "ip nat inside"]},
    {"id": "q04", "category": "配置", "query": "接入端口 access VLAN 和 portfast 怎么配",
     "gold_ids": ["K-CFG-2960-GENERIC-S03"], "gold_keywords": ["switchport access vlan", "portfast"]},
    {"id": "q05", "category": "配置", "query": "核心 Gi1/0/x 下联端口映射",
     "gold_ids": ["K-TOPO-PORTMAP-S01"], "gold_keywords": ["Gi1/0/1", "trunk"]},
    {"id": "q06", "category": "配置", "query": "2960 管理 SVI 地址和默认网关",
     "gold_ids": ["K-CFG-SWJX2960-S02"], "gold_keywords": ["192.168.10.11", "default-gateway"]},
    {"id": "q07", "category": "配置", "query": "路由器静态路由和默认路由怎么配",
     "gold_ids": ["K-CFG-ROUTER4331-S02"], "gold_keywords": ["ip route", "0.0.0.0"]},
    # 拓扑/IP（7）
    {"id": "q08", "category": "拓扑", "query": "VLAN40 宿舍楼网段和网关是多少",
     "gold_ids": ["K-VLAN-PLAN-S04"], "gold_keywords": ["VLAN40", "192.168.40.0/24"]},
    {"id": "q09", "category": "拓扑", "query": "VLAN50 服务器网段规划",
     "gold_ids": ["K-VLAN-PLAN-S05"], "gold_keywords": ["VLAN50", "192.168.50.0/24"]},
    {"id": "q10", "category": "拓扑", "query": "校园网核心、接入、终端设备清单",
     "gold_ids": ["K-TOPO-DEVICES-DETAIL-S01"], "gold_keywords": ["Core-3650", "SW-JX-2960"]},
    {"id": "q11", "category": "拓扑", "query": "NC 纳管需要默认网关吗",
     "gold_ids": ["K-NC-MANAGE-S01"], "gold_keywords": ["默认网关", "192.168.10.1"]},
    {"id": "q12", "category": "拓扑", "query": "终端自动发现依赖什么",
     "gold_ids": ["K-NC-MANAGE-S02"], "gold_keywords": ["终端", "发现"]},
    {"id": "q13", "category": "拓扑", "query": "核心到三栋楼的端口和 VLAN",
     "gold_ids": ["K-TOPO-PORTMAP-S01"], "gold_keywords": ["Gi1/0/1", "VLAN"]},
    {"id": "q14", "category": "拓扑", "query": "Server-1 接核心哪个端口和 VLAN",
     "gold_ids": ["K-TOPO-PORTMAP-S02"], "gold_keywords": ["Gi1/0/5", "VLAN50"]},
    # 故障（9）
    {"id": "q15", "category": "故障", "query": "主机离线 host_down 怎么排查",
     "gold_ids": ["K-RB-HOST-DOWN-S01"], "gold_keywords": ["host_down", "ping_status"]},
    {"id": "q16", "category": "故障", "query": "设备不可达 device_unreachable 怎么定位",
     "gold_ids": ["K-RB-DEVICE-UNREACHABLE-S01"], "gold_keywords": ["设备不可达", "管理 IP"]},
    {"id": "q17", "category": "故障", "query": "端口 shutdown 后怎么恢复",
     "gold_ids": ["K-RB-PORT-DOWN-S02"], "gold_keywords": ["no shutdown", "interface Fa0"]},
    {"id": "q18", "category": "故障", "query": "链路中断如何定位断点",
     "gold_ids": ["K-RB-LINK-DOWN-S01"], "gold_keywords": ["show interfaces", "cdp neighbors"]},
    {"id": "q19", "category": "故障", "query": "跨网段不通怀疑路由缺失",
     "gold_ids": ["K-RB-ROUTING-MISSING-S01"], "gold_keywords": ["show ip route", "默认路由"]},
    {"id": "q20", "category": "故障", "query": "VLAN 错配终端拿不到网关",
     "gold_ids": ["K-RB-VLAN-MISCONFIG-S01"], "gold_keywords": ["switchport access vlan", "VLAN"]},
    {"id": "q21", "category": "故障", "query": "广播风暴和环路怎么排查",
     "gold_ids": ["K-RB-BROADCAST-STORM-S01"], "gold_keywords": ["广播", "spanning-tree"]},
    {"id": "q22", "category": "故障", "query": "设备 CPU 高怎么定位",
     "gold_ids": ["K-RB-HIGH-CPU-S01"], "gold_keywords": ["CPU", "show processes"]},
    {"id": "q23", "category": "故障", "query": "上联带宽拥塞怎么处理",
     "gold_ids": ["K-RB-BANDWIDTH-S01"], "gold_keywords": ["utilization", "丢包"]},
    # 项目约束（12）
    {"id": "q24", "category": "约束", "query": "NC 告警为什么清除慢",
     "gold_ids": ["K-CONSTRAINT-NC-LAG"], "gold_keywords": ["滞后", "stale_source"]},
    {"id": "q25", "category": "约束", "query": "observed_at 和 source_ts 双时间基准",
     "gold_ids": ["K-CONSTRAINT-TIME-S01"], "gold_keywords": ["observed_at", "source_ts"]},
    {"id": "q26", "category": "约束", "query": "告警生命周期和 dedup 去重",
     "gold_ids": ["K-CONSTRAINT-ALERT-LIFECYCLE-S01"], "gold_keywords": ["告警状态", "dedup"]},
    {"id": "q27", "category": "约束", "query": "根因分组优先级和上游抑制",
     "gold_ids": ["K-CONSTRAINT-ALERT-GROUPS-S01"], "gold_keywords": ["link_down", "抑制"]},
    {"id": "q28", "category": "约束", "query": "软删除审计与撤销",
     "gold_ids": ["K-CONSTRAINT-SOFT-DELETE-S01"], "gold_keywords": ["软删除", "审计"]},
    {"id": "q29", "category": "约束", "query": "写操作确认 TTL 和 CAS 防重",
     "gold_ids": ["K-CONSTRAINT-ACTION-S02"], "gold_keywords": ["TTL", "CAS"]},
    {"id": "q30", "category": "约束", "query": "SSE 事件有哪些、断线怎么处理",
     "gold_ids": ["K-CONSTRAINT-SSE-S01", "K-OFF-SSE-SPEC-S03"], "gold_keywords": ["text/event-stream", "done"]},
    {"id": "q31", "category": "约束", "query": "RAG 无命中应该怎么回答",
     "gold_ids": ["K-CONSTRAINT-RAG-S02"], "gold_keywords": ["知识库无相关内容", "不得编造"]},
    {"id": "q32", "category": "约束", "query": "LangGraph interrupt 节点重跑陷阱",
     "gold_ids": ["K-CONSTRAINT-LANGGRAPH-S03", "K-OFF-LANGGRAPH-HITL-S01"],
     "gold_keywords": ["interrupt", "从头重跑"]},
    {"id": "q33", "category": "约束", "query": "checkpointer thread_id 会话恢复",
     "gold_ids": ["K-CONSTRAINT-LANGGRAPH-S02", "K-OFF-LANGGRAPH-HITL-S02"],
     "gold_keywords": ["SqliteSaver", "thread_id"]},
    {"id": "q34", "category": "约束", "query": "规则优先路由和反例保护",
     "gold_ids": ["K-ROUTING-RULES-S01"], "gold_keywords": ["route_source", "规则"]},
    {"id": "q35", "category": "约束", "query": "工具结果截断导致动作丢失的修复",
     "gold_ids": ["K-ROUTING-TRUNCATION-S02"], "gold_keywords": ["截断", "summary"]},
    # MCP（7）
    {"id": "q36", "category": "MCP", "query": "MCP 的 tools resources prompts 是什么",
     "gold_ids": ["K-MCP-PROTOCOL-S01", "K-OFF-MCP-SPEC-S02"],
     "gold_keywords": ["tools", "resources", "prompts"]},
    {"id": "q37", "category": "MCP", "query": "MCP Server 10 个工具清单",
     "gold_ids": ["K-CONSTRAINT-MCP-SERVER-S01"], "gold_keywords": ["get_devices", "trace_path"]},
    {"id": "q38", "category": "MCP", "query": "MCP 4 个 resources 和 3 个 prompts",
     "gold_ids": ["K-CONSTRAINT-MCP-SERVER-S02"], "gold_keywords": ["campus://scene", "troubleshoot"]},
    {"id": "q39", "category": "MCP", "query": "MCP Client 桥接架构怎么工作",
     "gold_ids": ["K-CONSTRAINT-MCP-BRIDGE-S01"], "gold_keywords": ["Bridge", "stdio"]},
    {"id": "q40", "category": "MCP", "query": "MCP Bridge 安全白名单边界",
     "gold_ids": ["K-CONSTRAINT-MCP-BRIDGE-S02"], "gold_keywords": ["白名单", "127.0.0.1"]},
    {"id": "q41", "category": "MCP", "query": "MCP 和 function calling 的区别",
     "gold_ids": ["K-MCP-PROTOCOL-S02"], "gold_keywords": ["function calling", "MCP"]},
    {"id": "q42", "category": "MCP", "query": "MCP tools 里怎么查告警和路径",
     "gold_ids": ["K-MCP-TOOLS-SERVER-S01"], "gold_keywords": ["get_alerts", "trace_path"]},
    # 评测/工程（8）
    {"id": "q43", "category": "评测", "query": "42 场景评测有哪些指标",
     "gold_ids": ["K-CONSTRAINT-EVAL-S01"], "gold_keywords": ["根因", "动作正确率"]},
    {"id": "q44", "category": "评测", "query": "RAG 评测 recall@5 MRR faithfulness",
     "gold_ids": ["K-EVAL-RAG-S01", "K-OFF-RAG-PAPERS-S06"], "gold_keywords": ["recall@5", "faithfulness"]},
    {"id": "q45", "category": "评测", "query": "3D 大屏和 AI 面板有哪些能力",
     "gold_ids": ["K-CONSTRAINT-FRONTEND-S01"], "gold_keywords": ["Three.js", "路径追踪"]},
    {"id": "q46", "category": "评测", "query": "部署边界和生产化差距",
     "gold_ids": ["K-CONSTRAINT-DEPLOY-S01"], "gold_keywords": ["单机", "生产"]},
    {"id": "q47", "category": "评测", "query": "自动执行违规和动作安全门",
     "gold_ids": ["K-CONSTRAINT-EVAL-S02"], "gold_keywords": ["自动执行违规", "pending"]},
    {"id": "q48", "category": "评测", "query": "告警抑制会不会删除告警",
     "gold_ids": ["K-CONSTRAINT-ALERT-GROUPS-S02"], "gold_keywords": ["展示层", "不删除"]},
    # 真实运维边界（2）
    {"id": "q49", "category": "真实运维", "query": "AI 助手发起的网络变更会被拒绝吗",
     "gold_ids": ["K-CONSTRAINT-REAL-OPS-S06"], "gold_keywords": ["确认卡片", "拒绝"]},
    {"id": "q50", "category": "真实运维", "query": "变更下发之后怎么验证，不一致怎么办",
     "gold_ids": ["K-CONSTRAINT-REAL-OPS-S01", "K-OFF-NETWORK-SERVICES-S08"],
     "gold_keywords": ["回读验证", "自动回滚"]},
    # 官方文档出处（25）——检索参数定稿之后才写的题，当留出集用
    {"id": "q51", "category": "官方文档", "query": "NTP 是干什么的，设备上怎么配",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S01"], "gold_keywords": ["ntp server", "show ntp status"]},
    {"id": "q52", "category": "官方文档", "query": "syslog 的 0 到 7 级别是什么意思",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S02"], "gold_keywords": ["emergencies", "debugging"]},
    {"id": "q53", "category": "官方文档", "query": "NetFlow 用哪个端口，是标准端口吗",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S03", "K-OFF-NETWORK-SERVICES-S06"], "gold_keywords": ["9995", "4739"]},
    {"id": "q54", "category": "官方文档", "query": "flexible netflow 的 flow monitor 怎么配",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S03"], "gold_keywords": ["flow record", "flow exporter"]},
    {"id": "q55", "category": "官方文档", "query": "交换机上 ip name-server 最多能配几个",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S04"], "gold_keywords": ["ip name-server", "6"]},
    {"id": "q56", "category": "官方文档", "query": "开 aaa new-model 之前要注意什么，会不会把自己锁在外面",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S05"], "gold_keywords": ["aaa new-model", "本地用户"]},
    {"id": "q57", "category": "官方文档", "query": "tacacs 和 radius 分别用哪个端口",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S05", "K-OFF-NETWORK-SERVICES-S06"], "gold_keywords": ["49", "1812"]},
    {"id": "q58", "category": "官方文档", "query": "catalyst center 的 network settings 是全局的还是按站点的",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S07"], "gold_keywords": ["Global", "Site"]},
    {"id": "q59", "category": "官方文档", "query": "PT 的 Network Controller 有官方 API 文档吗",
     "gold_ids": ["K-OFF-PT-NC-API-S01"], "gold_keywords": ["Northbound API", "ticket"]},
    {"id": "q60", "category": "官方文档", "query": "NC 的 network-wide-setting 要不要带 wan 前缀",
     "gold_ids": ["K-OFF-PT-NC-API-S03"], "gold_keywords": ["wan/network-wide-setting"]},
    {"id": "q61", "category": "官方文档", "query": "MTTA 和 MTTR 有什么区别",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S02"], "gold_keywords": ["mean time to acknowledge"]},
    {"id": "q62", "category": "官方文档", "query": "维护窗口期间 zabbix 还采不采数据，告警通知发不发",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S04"], "gold_keywords": ["Maintenance", "suppress"]},
    {"id": "q63", "category": "官方文档", "query": "alertmanager 的 inhibition 规则是什么意思",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S04"], "gold_keywords": ["inhibition rule"]},
    {"id": "q64", "category": "官方文档", "query": "sre 说的 every page should be actionable 是什么意思",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S03"], "gold_keywords": ["actionable"]},
    {"id": "q65", "category": "官方文档", "query": "变更回滚为什么要在测试环境先演练",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S06"], "gold_keywords": ["rollback"]},
    {"id": "q66", "category": "官方文档", "query": "MCP 的 tools resources prompts 分别是给谁控制的",
     "gold_ids": ["K-OFF-MCP-SPEC-S02"], "gold_keywords": ["model-controlled", "user-controlled"]},
    {"id": "q67", "category": "官方文档", "query": "MCP 最新的协议版本还需要 initialize 握手吗",
     "gold_ids": ["K-OFF-MCP-SPEC-S05"], "gold_keywords": ["handshake", "UnsupportedProtocolVersionError"]},
    {"id": "q68", "category": "官方文档", "query": "我们用的 mcp SDK 支持哪些协议版本",
     "gold_ids": ["K-OFF-MCP-SPEC-S06"], "gold_keywords": ["2025-11-25", "1.30.0"]},
    {"id": "q69", "category": "官方文档", "query": "SSE 的 Last-Event-ID 和 retry 字段是干什么的",
     "gold_ids": ["K-OFF-SSE-SPEC-S01", "K-OFF-SSE-SPEC-S02"], "gold_keywords": ["Last-Event-ID", "retry"]},
    {"id": "q70", "category": "官方文档", "query": "langgraph interrupt 恢复时节点会从头重跑吗",
     "gold_ids": ["K-OFF-LANGGRAPH-HITL-S01"], "gold_keywords": ["re-executed"]},
    {"id": "q71", "category": "官方文档", "query": "langgraph 的 double texting 有哪几种处理策略",
     "gold_ids": ["K-OFF-LANGGRAPH-HITL-S05"], "gold_keywords": ["Reject", "Rollback"]},
    {"id": "q72", "category": "官方文档", "query": "RRF 的 k 为什么取 60，出处是哪篇论文",
     "gold_ids": ["K-OFF-RAG-PAPERS-S03"], "gold_keywords": ["Reciprocal Rank Fusion", "60"]},
    {"id": "q73", "category": "官方文档", "query": "RAGAS 论文里定义了哪三个指标",
     "gold_ids": ["K-OFF-RAG-PAPERS-S04"], "gold_keywords": ["Faithfulness", "Answer Relevance"]},
    {"id": "q74", "category": "官方文档", "query": "MRR 这个指标最早出自哪次评测",
     "gold_ids": ["K-OFF-RAG-PAPERS-S05"], "gold_keywords": ["TREC-8"]},
    {"id": "q75", "category": "官方文档", "query": "本平台的 faithfulness 和 RAGAS 的是一回事吗",
     "gold_ids": ["K-OFF-RAG-PAPERS-S06"], "gold_keywords": ["启发式"]},
    # 换个说法再问一遍（12）——q51~q75 暴露的问题处理完之后才写，用来检验是否只对见过的问法有效
    {"id": "q76", "category": "官方文档", "query": "设备时钟对不上，想让它们时间一致该怎么办",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S01"], "gold_keywords": ["ntp server"]},
    {"id": "q77", "category": "官方文档", "query": "日志服务器怎么配，级别 3 代表什么",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S02"], "gold_keywords": ["logging host", "errors"]},
    {"id": "q78", "category": "官方文档", "query": "想把接口流量导出到采集器，传统 netflow 怎么做",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S03"], "gold_keywords": ["ip flow-export destination"]},
    {"id": "q79", "category": "官方文档", "query": "协议端口号的官方登记表在哪查，ntp 是 123 吗",
     "gold_ids": ["K-OFF-NETWORK-SERVICES-S06"], "gold_keywords": ["IANA", "123"]},
    {"id": "q80", "category": "官方文档", "query": "NC 的 API 怎么拿 token，放在哪个请求头",
     "gold_ids": ["K-OFF-PT-NC-API-S01"], "gold_keywords": ["X-Auth-Token"]},
    {"id": "q81", "category": "官方文档", "query": "为什么告警要连续三次才生成",
     "gold_ids": ["K-RB-SILENCE-NOISE-S01", "K-OFF-INCIDENT-SLA-S03"], "gold_keywords": ["防抖"]},
    {"id": "q82", "category": "官方文档", "query": "出了故障的时候谁来指挥，谁才能动系统",
     "gold_ids": ["K-OFF-INCIDENT-SLA-S05"], "gold_keywords": ["Incident Commander"]},
    {"id": "q83", "category": "官方文档", "query": "streamable http 和 stdio 有什么不同",
     "gold_ids": ["K-OFF-MCP-SPEC-S04"], "gold_keywords": ["Streamable HTTP", "stdio"]},
    {"id": "q84", "category": "官方文档", "query": "SSE 默认的事件类型叫什么",
     "gold_ids": ["K-OFF-SSE-SPEC-S01"], "gold_keywords": ["message"]},
    {"id": "q85", "category": "官方文档", "query": "checkpointer 用 sqlite 行不行，生产环境呢",
     "gold_ids": ["K-OFF-LANGGRAPH-HITL-S02"], "gold_keywords": ["SqliteSaver", "PostgresSaver"]},
    {"id": "q86", "category": "官方文档", "query": "bm25 的 k1 和 b 分别控制什么",
     "gold_ids": ["K-OFF-RAG-PAPERS-S02"], "gold_keywords": ["k1", "长度归一化"]},
    {"id": "q87", "category": "官方文档", "query": "我们的流式问答为什么不用 EventSource",
     "gold_ids": ["K-OFF-SSE-SPEC-S02"], "gold_keywords": ["POST", "GET"]},
]


def build_chunk_sets() -> Dict[str, List[Dict[str, Any]]]:
    documents = SOURCE_DOCUMENTS
    return {
        "fixed": chunk_documents(documents, "fixed", target_chars=240, overlap=40),
        "section": chunk_documents(documents, "section"),
        "semantic": chunk_documents(documents, "semantic", target_chars=280),
    }


def _query_keywords(query: str) -> List[str]:
    ascii_tokens, bigrams = tokenize(fold_yes_no_question(query))
    keywords: List[str] = []
    for token in ascii_tokens:
        if token.isascii() and len(token) >= 2 and token not in keywords:
            keywords.append(token)
    for token in bigrams:
        if token not in keywords:
            keywords.append(token)
    return keywords[:30]


def _gold_document_keys(spec: Dict[str, Any], lookup: Optional[Dict[str, Dict[str, Any]]] = None) -> set:
    """gold 所属的知识主题。gold id 在当前 chunk 集里时按它真实的 doc_id 归主题，
    不在时（fixed/semantic 集的 id 不同）从 id 推导。"""
    keys = set()
    for chunk_id in spec.get("gold_ids") or []:
        chunk = (lookup or {}).get(str(chunk_id))
        keys.add(knowledge_family(chunk) if chunk else knowledge_family({"id": str(chunk_id)}))
    return keys


def _is_relevant(
    hit: Dict[str, Any],
    spec: Dict[str, Any],
    lookup: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """命中块与任一 gold 同主题即相关（三种 chunking 同一口径）。"""
    gold_families = _gold_document_keys(spec, lookup)
    if gold_families:
        chunk = (lookup or {}).get(str(hit.get("id"))) or hit
        return knowledge_family(chunk) in gold_families
    body = "%s %s %s" % (hit.get("title") or "", hit.get("section") or "", hit.get("text") or "")
    lowered = body.lower()
    return any(str(keyword).lower() in lowered for keyword in (spec.get("gold_keywords") or []))


def _faithfulness(query: str, hits: Sequence[Dict[str, Any]]) -> float:
    keywords = _query_keywords(query)
    if not keywords:
        return 0.0
    context = strip_urls(
        " ".join(
            "%s %s %s" % (hit.get("title") or "", hit.get("section") or "", hit.get("text") or "")
            for hit in hits
        )
    ).lower()
    matched = sum(1 for keyword in keywords if keyword.lower() in context)
    return round(matched / float(len(keywords)), 4)


def evaluate_retrieval(
    queries: Sequence[Dict[str, Any]],
    chunks: Sequence[Dict[str, Any]],
    mode: str,
    dim: int = 384,
    top_k: int = 5,
    filter_min_bm25: bool = False,
) -> Dict[str, Any]:
    """对一份 chunk 集 + 一种检索模式计算 recall@5 / MRR / 引用/faithfulness。

    ``filter_min_bm25=True`` 时经过线上无命中门槛（网格对比默认关闭，只比排序）。
    """
    searcher = HybridSearcher(chunks, dim=dim)
    chunks_by_id = {str(chunk.get("id")): chunk for chunk in chunks}
    recall = 0
    reciprocal_ranks: List[float] = []
    cited_total = 0
    cited_relevant = 0
    traceable_total = 0
    traceable_hits = 0
    no_hit = 0
    faithfulness: List[float] = []
    per_query: List[Dict[str, Any]] = []
    for spec in queries:
        hits = searcher.search(
            str(spec.get("query") or ""),
            top_k=top_k,
            mode=mode,
            filter_min_bm25=filter_min_bm25,
        )
        ranks = [index for index, hit in enumerate(hits, start=1) if _is_relevant(hit, spec, chunks_by_id)]
        if ranks:
            recall += 1
            reciprocal_ranks.append(1.0 / ranks[0])
        else:
            reciprocal_ranks.append(0.0)
        no_hit += 0 if hits else 1
        for hit in hits:
            cited_total += 1
            if _is_relevant(hit, spec, chunks_by_id):
                cited_relevant += 1
            traceable_total += 1
            if str(hit.get("id")) in chunks_by_id:
                traceable_hits += 1
        faithfulness.append(_faithfulness(str(spec.get("query") or ""), hits))
        per_query.append(
            {
                "id": spec.get("id"),
                "category": spec.get("category"),
                "hit_ids": [hit.get("id") for hit in hits],
                "first_gold_rank": ranks[0] if ranks else None,
                "faithfulness": faithfulness[-1],
            }
        )
    total = len(queries) or 1
    return {
        "recall_at_5": round(recall / float(total), 4),
        "mrr": round(sum(reciprocal_ranks) / float(total), 4),
        "citation_precision": round(cited_relevant / float(cited_total), 4) if cited_total else 0.0,
        "citation_traceability": round(traceable_hits / float(traceable_total), 4) if traceable_total else 0.0,
        "faithfulness": round(sum(faithfulness) / float(total), 4),
        "queries": len(queries),
        "no_hit_rate": round(no_hit / float(total), 4),
        "per_query": per_query,
    }


def _passing_evidence(
    query: str, searcher: HybridSearcher, families: Optional[set] = None
) -> List[Tuple[float, float, float]]:
    """过了 bm25 下限的块的 (bm25, 正文覆盖, 标题覆盖)；``families`` 非空时只看这些主题。"""
    lookup = searcher.chunks_by_id
    evidence: List[Tuple[float, float, float]] = []
    for hit in searcher.bm25.search(query, top_k=80, min_score=DEFAULT_MIN_BM25_SCORE):
        chunk = lookup.get(str(hit.get("id"))) or hit
        if families is not None and knowledge_family(chunk) not in families:
            continue
        body = "%s %s %s" % (chunk.get("title") or "", chunk.get("section") or "", chunk.get("text") or "")
        evidence.append((
            float(hit.get("score") or 0.0),
            _coverage(query, body),
            _coverage(query, str(chunk.get("title") or "")),
        ))
    return evidence


def evaluate_runtime(
    chunks: Sequence[Dict[str, Any]],
    queries: Sequence[Dict[str, Any]],
    dim: int = 384,
    top_k: int = 5,
) -> Dict[str, Any]:
    """线上配置（默认章节语料 + 无命中门槛）下的表现，以及门槛两侧的余量。"""
    metrics = evaluate_retrieval(
        queries, chunks, RUNTIME_MODE, dim=dim, top_k=top_k, filter_min_bm25=True
    )
    metrics.pop("per_query", None)
    searcher = HybridSearcher(chunks, dim=dim)
    lookup = {str(chunk.get("id")): chunk for chunk in chunks}
    false_positives = [
        query for query in NEGATIVE_QUERIES
        if searcher.search(query, top_k=top_k, mode=RUNTIME_MODE, filter_min_bm25=True)
    ]
    # 过线倍数：正文覆盖/正文门槛 与 标题覆盖/标题门槛 的较大者，≥1 表示能靠覆盖率过线
    def _pass_ratio(evidence: Sequence[Tuple[float, float, float]]) -> float:
        return max(
            (
                max(body_cov / DEFAULT_MIN_COVERAGE, title_cov / DEFAULT_MIN_TITLE_COVERAGE)
                for _, body_cov, title_cov in evidence
            ),
            default=0.0,
        )

    # 有效侧：gold 没到强匹配线、只能靠覆盖率过线的题，离门槛最近是多少倍
    relying: List[float] = []
    for spec in queries:
        evidence = _passing_evidence(
            str(spec.get("query") or ""), searcher, _gold_document_keys(spec, lookup)
        )
        if evidence and not any(item[0] >= DEFAULT_MIN_STRONG_BM25 for item in evidence):
            relying.append(_pass_ratio(evidence))
    # 无关侧：没被库外标识符守卫接住的题，没到强匹配线的块最高能到多少倍
    # （覆盖率越线的无关题只会出现在守卫名单里）
    negative_max = {"bm25": 0.0, "body_coverage": 0.0, "title_coverage": 0.0, "pass_ratio": 0.0}
    guarded: List[str] = []
    for query in NEGATIVE_QUERIES:
        below = [
            item for item in _passing_evidence(query, searcher)
            if item[0] < DEFAULT_MIN_STRONG_BM25
        ]
        if searcher._names_unknown_anchor(query):
            if _pass_ratio(below) >= 1.0:
                guarded.append(query)
            continue
        for bm25, body_cov, title_cov in below:
            negative_max["bm25"] = max(negative_max["bm25"], bm25)
            negative_max["body_coverage"] = max(negative_max["body_coverage"], body_cov)
            negative_max["title_coverage"] = max(negative_max["title_coverage"], title_cov)
        negative_max["pass_ratio"] = max(negative_max["pass_ratio"], _pass_ratio(below))
    return {
        "mode": RUNTIME_MODE,
        "gate": True,
        **metrics,
        "negative_queries": len(NEGATIVE_QUERIES),
        "false_positive_rate": round(len(false_positives) / float(len(NEGATIVE_QUERIES) or 1), 4),
        "false_positives": false_positives,
        # 语料增删后重跑：relying_on_coverage.min_pass_ratio 要保持在 1 以上并且留出余量，
        # negative_max.pass_ratio 要保持在 1 以下（守卫名单之外）
        "gate_margins": {
            "thresholds": {
                "min_bm25": DEFAULT_MIN_BM25_SCORE,
                "min_coverage": DEFAULT_MIN_COVERAGE,
                "min_title_coverage": DEFAULT_MIN_TITLE_COVERAGE,
                "min_strong_bm25": DEFAULT_MIN_STRONG_BM25,
            },
            "relying_on_coverage": {
                "queries": len(relying),
                "min_pass_ratio": round(min(relying, default=0.0), 3),
            },
            "negative_max": {key: round(value, 4) for key, value in negative_max.items()},
            "unknown_identifier_guarded": guarded,
        },
    }


def run_evaluation(
    queries: Optional[Sequence[Dict[str, Any]]] = None,
    report_path: Optional[Path] = None,
    dim: int = 384,
    write_report: bool = True,
) -> Dict[str, Any]:
    started = time.perf_counter()
    specs = list(queries or EVAL_QUERIES)
    chunk_sets = build_chunk_sets()
    strategies: Dict[str, Any] = {}
    for strategy, chunks in chunk_sets.items():
        configs: Dict[str, Any] = {}
        for mode in MODES:
            configs[mode] = evaluate_retrieval(specs, chunks, mode, dim=dim)
            configs[mode].pop("per_query", None)  # report 里保留汇总，避免过大
        strategies[strategy] = {
            "stats": chunk_stats(chunks),
            "configs": configs,
        }
    # 选最佳 chunking：hybrid_rerank recall@5 优先，其次 MRR，再 citation_precision
    def _rank(strategy: str) -> Tuple[float, float, float]:
        metrics = strategies[strategy]["configs"]["hybrid_rerank"]
        return (
            float(metrics["recall_at_5"]),
            float(metrics["mrr"]),
            float(metrics["citation_precision"]),
        )

    best_strategy = max(STRATEGIES, key=_rank)
    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": "pure-stdlib-hash-embedding-bm25-rrf-rerank",
        "relevance": "topic（命中块与 gold 同一主题文档即算相关；核心整段块与其章节块同主题）",
        "corpus": {
            "documents": len(SOURCE_DOCUMENTS),
            "default_chunks": len(get_chunks()),
            "strategies": {name: data["stats"] for name, data in strategies.items()},
        },
        "queries": {
            "count": len(specs),
            "categories": sorted({str(spec.get("category") or "-") for spec in specs}),
        },
        "top_k": 5,
        "embedding": {
            "type": "feature_hashing",
            "dim": dim,
            "signed": True,
            "neural": False,
            "reason": "本机 pip/代理受限，无法安装 torch/sentence-transformers/chromadb/faiss，且不能联网下载模型；接口已预留 Chroma/FAISS/BGE",
        },
        "strategies": strategies,
        "best_strategy": best_strategy,
        "configs": strategies[best_strategy]["configs"],
        "runtime": evaluate_runtime(chunk_sets["section"], specs, dim=dim),
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
    }
    target = Path(report_path) if report_path else REPORT_PATH
    if write_report:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(str(target), "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
        report["report_path"] = str(target)
    return report


def print_report(report: Dict[str, Any]) -> None:
    print("=" * 92)
    print("W15 RAG 评测闭环（纯标准库：feature hashing + BM25 + RRF + rerank）")
    print(
        "语料：%d docs / %d default chunks | query=%d | best chunking=%s | %.1fms"
        % (
            report["corpus"]["documents"],
            report["corpus"]["default_chunks"],
            report["queries"]["count"],
            report["best_strategy"],
            report["elapsed_ms"],
        )
    )
    print("-" * 92)
    print("%-10s %8s %8s %10s %10s %10s %10s" % (
        "strategy", "chunks", "avg_len", "config", "recall@5", "MRR", "cite_prec"))
    for strategy, payload in report["strategies"].items():
        stats = payload["stats"]
        for mode, metrics in payload["configs"].items():
            print(
                "%-10s %8d %8.1f %10s %10.3f %8.3f %10.3f"
                % (
                    strategy,
                    stats["count"],
                    stats["avg_length"],
                    mode,
                    metrics["recall_at_5"],
                    metrics["mrr"],
                    metrics["citation_precision"],
                )
            )
    print("-" * 92)
    best = report["configs"]
    print("最佳 chunking = %s；4 组配置：" % report["best_strategy"])
    for mode in MODES:
        m = best[mode]
        print(
            "  %-14s recall@5=%.3f MRR=%.3f citation_precision=%.3f traceability=%.3f faithfulness=%.3f"
            % (mode, m["recall_at_5"], m["mrr"], m["citation_precision"],
               m["citation_traceability"], m["faithfulness"])
        )
    runtime = report["runtime"]
    print(
        "线上配置（默认章节语料 + 无命中门槛）：recall@5=%.3f MRR=%.3f 无命中率=%.3f | "
        "无关问题误命中 %d/%d"
        % (
            runtime["recall_at_5"], runtime["mrr"], runtime["no_hit_rate"],
            len(runtime["false_positives"]), runtime["negative_queries"],
        )
    )
    print("报告：%s" % report.get("report_path", REPORT_PATH))
    print("=" * 92)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="W15 RAG 评测闭环")
    parser.add_argument("--report", default=None, help="报告输出路径")
    parser.add_argument("--dim", type=int, default=384, help="哈希向量维度（256/512）")
    parser.add_argument("--quiet", action="store_true", help="只输出报告路径")
    args = parser.parse_args(argv)
    report = run_evaluation(
        report_path=Path(args.report) if args.report else None,
        dim=args.dim,
    )
    if args.quiet:
        print(report.get("report_path"))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
