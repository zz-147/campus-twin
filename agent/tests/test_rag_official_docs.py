# -*- coding: utf-8 -*-
"""官方文档知识块：出处可核对、链接不参与检索、新内容能被检索到。"""
import re

from app.agent.rag.corpus import SOURCE_DOCUMENTS, get_chunks, knowledge_family
from app.agent.rag.eval_rag import EVAL_QUERIES, _gold_document_keys
from app.agent.rag.index import BM25LiteIndex
from app.agent.rag.official_docs import OFFICIAL_DOCS
from app.agent.rag.retriever import search

_URL_RE = re.compile(r"https?://\S+", re.I)


def _lookup() -> dict:
    return {chunk["id"]: chunk for chunk in get_chunks()}


class TestOfficialDocs:
    def test_doc_ids_are_unique(self) -> None:
        doc_ids = [doc["doc_id"] for doc in SOURCE_DOCUMENTS]
        assert len(doc_ids) == len(set(doc_ids)), "doc_id 不能重复"

    def test_every_section_names_its_source(self) -> None:
        for doc in OFFICIAL_DOCS:
            assert doc["doc_id"].startswith("OFF-"), doc["doc_id"]
            assert doc["source"] == "官方文档"
            assert doc["sections"], doc["doc_id"]
            for section in doc["sections"]:
                text = section["text"]
                # 每块都写得出处：要么给链接，要么点名官方出版物（ITIL 术语表没有稳定的网页链接）
                assert "出处" in text, (doc["doc_id"], section["section"])
                assert _URL_RE.search(text) or "PeopleCert" in text, (doc["doc_id"], section["section"])

    def test_citations_show_their_source_label(self) -> None:
        hits = search("MTTA 和 MTTR 有什么区别", top_k=5)
        assert any(hit["source"] == "官方文档" for hit in hits), [hit["id"] for hit in hits]

    def test_links_do_not_enter_the_index(self) -> None:
        chunk = {
            "id": "x", "title": "NTP 配置", "section": "配置", "source": "官方文档",
            "text": "ntp server 192.168.10.1 出处：https://www.cisco.com/c/en/us/td/docs/zxqv.html",
        }
        index = BM25LiteIndex([chunk])
        assert index.df("ntp") == 1
        for token in ("zxqv", "td", "cisco", "https"):  # 只出现在出处链接里
            assert index.df(token) == 0, token


class TestOfficialQueries:
    def test_new_knowledge_is_retrievable(self) -> None:
        lookup = _lookup()
        official = [spec for spec in EVAL_QUERIES if spec["category"] == "官方文档"]
        assert len(official) >= 30
        for spec in official:
            hits = search(spec["query"], top_k=5)
            assert hits, spec["query"]
            families = {knowledge_family(hit) for hit in hits}
            assert _gold_document_keys(spec, lookup) & families, (
                spec["id"], spec["query"], [hit["id"] for hit in hits]
            )
