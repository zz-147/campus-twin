# -*- coding: utf-8 -*-
"""检索质量回归：查询去噪 / 斜杠清单分词 / 库外标识符守卫 / 同主题合并 / 无命中负例。

每条用例对应 2026-12-05 那轮对照实验里实际观察到的缺陷。
"""
import json
from pathlib import Path

import pytest

from app.agent.rag.corpus import collapse_families, knowledge_family
from app.agent.rag.eval_rag import NEGATIVE_QUERIES
from app.agent.rag.hybrid import HybridSearcher
from app.agent.rag.index import query_token_weights, tokenize
from app.agent.rag.retriever import search
from app.agent.rag.vector_store import InMemoryVectorStore, build_vector_store


def _chunk(chunk_id: str, title: str, text: str, section: str = "概述") -> dict:
    return {"id": chunk_id, "doc_id": chunk_id, "title": title, "source": "项目约束",
            "section": section, "text": text, "length": len(text)}


# --------------------------------------------------------------------------- #
# 查询分词
# --------------------------------------------------------------------------- #
def test_query_weights_drop_fragments_made_of_function_chars() -> None:
    weights = query_token_weights("核心到三栋楼的端口和 VLAN")
    # 跨词边界的碎片只会稀释覆盖率
    for fragment in ("心到", "到三", "楼的", "的端", "口和", "的", "和"):
        assert fragment not in weights, fragment
    for word in ("核心", "三栋", "栋楼", "端口", "vlan"):
        assert word in weights, word


def test_real_words_containing_function_chars_are_kept() -> None:
    for query, word in (
        ("上联带宽饱和了怎么办", "饱和"),
        ("静默的有效期是多久", "有效"),
        ("待确认的动作多久到期", "到期"),
    ):
        assert word in query_token_weights(query), word


def test_yes_no_question_is_folded_to_its_content() -> None:
    base = query_token_weights("NC 的设置要带 wan 前缀")
    assert query_token_weights("NC 的设置要不要带 wan 前缀") == base
    assert query_token_weights("NC 的设置需不需要带 wan 前缀") == query_token_weights("NC 的设置需要带 wan 前缀")
    for question, statement in (("会不会下雨", "会下雨"), ("有没有用", "有用"), ("ping 通不通", "ping 通")):
        assert query_token_weights(question) == query_token_weights(statement), question


def test_slash_joined_lists_are_indexed_per_item() -> None:
    ascii_tokens, _ = tokenize("tools/resources/prompts")
    for item in ("tools/resources/prompts", "tools", "resources", "prompts"):
        assert item in ascii_tokens, item


def test_tool_name_inside_slash_list_is_searchable() -> None:
    searcher = HybridSearcher([
        _chunk("K-TOOLS-S01", "MCP Server 工具清单", "10 tools：get_devices/get_alerts/trace_path/get_scene"),
        _chunk("K-OTHER-S01", "无关", "今天食堂开放时间和图书馆座位安排"),
    ])
    searcher.min_bm25_score = 0.0
    assert searcher.search("get_alerts", top_k=5, mode="bm25")[0]["id"] == "K-TOOLS-S01"


# --------------------------------------------------------------------------- #
# 无命中门槛
# --------------------------------------------------------------------------- #
def test_unknown_identifier_closes_coverage_channel() -> None:
    searcher = HybridSearcher([
        _chunk("K-A-S01", "目标消失", "告警指向的设备不存在时，这个问题按目标已不存在清除"),
        _chunk("K-B-S01", "trunk 配置", "switchport mode trunk allowed vlan 10,20"),
    ])
    searcher.min_bm25_score = 0.0
    # 没有 ASCII 标识符：靠“不存在/问题”的覆盖率过线
    assert searcher.search("不存在的问题怎么处理", top_k=5)
    # 点名的 xyzzy 语料里没有：同样的覆盖率不再算证据
    assert searcher.search("xyzzy 不存在的问题", top_k=5) == []
    assert searcher._names_unknown_anchor("xyzzy 不存在的问题") is True
    # 只要有一个标识符在库里就不触发
    assert searcher._names_unknown_anchor("trunk 不存在的问题") is False
    # 短词 / 纯数字不算标识符
    assert searcher._names_unknown_anchor("v2 不存在的问题") is False


def test_gate_keeps_legitimate_short_queries() -> None:
    """曾经被门槛误杀或挤出去的查询（正确块覆盖率被碎片 bigram 稀释）。"""
    for query, family in (
        ("核心到三栋楼的端口和 VLAN", "TOPO-PORTMAP"),
        ("MCP 和 function calling 的区别", "MCP-PROTOCOL"),
        ("MCP tools 里怎么查告警和路径", "MCP-TOOLS-SERVER"),
        ("设备 CPU 高怎么定位", "RB-HIGH-CPU"),
        ("端口 shutdown 后怎么恢复", "RB-PORT-DOWN"),
    ):
        hits = search(query, top_k=5)
        assert hits, query
        assert any(knowledge_family(hit) == family for hit in hits), (query, [hit["id"] for hit in hits])


def test_negative_queries_return_no_hit() -> None:
    for query in NEGATIVE_QUERIES:
        assert search(query, top_k=5) == [], query


# --------------------------------------------------------------------------- #
# 同主题合并
# --------------------------------------------------------------------------- #
def test_collapse_families_promotes_full_chunk_over_fragments() -> None:
    hits = [{"id": chunk_id} for chunk_id in (
        "K-RB-PORT-DOWN-S02", "K-CFG-2960-UPLINK", "K-RB-PORT-DOWN", "K-RB-PORT-DOWN-S01", "K-OSPF-S01",
    )]
    assert [hit["id"] for hit in collapse_families(hits)] == [
        "K-RB-PORT-DOWN", "K-CFG-2960-UPLINK", "K-OSPF-S01",
    ]
    # 整段块没检索到：章节块照常保留
    assert collapse_families(hits[:1] + hits[3:]) == hits[:1] + hits[3:]
    assert knowledge_family({"id": "K-RB-PORT-DOWN-S02"}) == "RB-PORT-DOWN"
    assert knowledge_family({"id": "K-RB-PORT-DOWN", "doc_id": "LEGACY-K-RB-PORT-DOWN"}) == "RB-PORT-DOWN"


def test_runtime_results_do_not_pair_full_chunk_with_its_fragments() -> None:
    """同一主题曾经在 top5 里占 3 个引用位（整段块 + 两个章节碎片）。"""
    for query, family in (
        ("链路中断如何定位断点", "RB-LINK-DOWN"),
        ("根因分组优先级和上游抑制", "CONSTRAINT-ALERT-GROUPS"),
        ("NC 告警为什么清除慢？", "CONSTRAINT-NC-LAG"),
    ):
        families = [knowledge_family(hit) for hit in search(query, top_k=5)]
        assert families.count(family) == 1, (query, families)


# --------------------------------------------------------------------------- #
# 向量库
# --------------------------------------------------------------------------- #
def test_vector_store_rejects_vectors_from_another_embedding(tmp_path: Path) -> None:
    store = build_vector_store([_chunk("c1", "trunk", "switchport mode trunk")], dim=256)
    path = tmp_path / "vectors.json"
    store.persist(path)
    loaded = InMemoryVectorStore()
    loaded.load(path)
    assert loaded.search("trunk", top_k=1)[0]["id"] == "c1"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["version"] = 1  # 带符号哈希之前的格式：向量与现在的查询向量不同系
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="版本"):
        InMemoryVectorStore().load(path)
