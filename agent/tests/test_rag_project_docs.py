# -*- coding: utf-8 -*-
"""知识库扩充测试：仓库文档动态索引 + 手写 runbook + no-hit 双门槛。

背景：内置语料只有 ~107 chunk / 1.4 万字，项目自己的文档（docs/、README）
和平台新能力（拓扑搭建助手/安全门禁/静默降噪）AI 都答不上来。扩充后：
- project_docs.load_project_docs() 启动时扫描仓库文档（排除非本项目文件），
  文档更新知识库自动跟随；
- RUNBOOK_DOCS 12 篇手写 runbook 覆盖校园网家族高频问题与 PT 限制；
- 语料扩到仓库规模后弱相关词交集会过 bm25 门槛，no-hit 判定升级为
  bm25 + coverage 双门槛（coverage ≥0.5）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.rag import corpus
from app.agent.rag.project_docs import RUNBOOK_DOCS, load_project_docs
from app.agent.rag.retriever import search


class TestProjectDocsLoader:
    def test_loads_readme_and_docs(self):
        docs = load_project_docs()
        names = [doc["title"] for doc in docs]
        assert "README.md" in names, "仓库根 README 必须被索引"
        assert any(name.startswith("W9") or name.startswith("W10") for name in names), \
            "docs/ 下的设计文档应被索引"
        assert all(not any(p in n for p in ("FDE", "temp_reading")) for n in names), \
            "非本项目文件必须被排除"

    def test_sections_are_sized(self):
        docs = load_project_docs()
        for doc in docs:
            for section in doc["sections"]:
                assert 40 <= len(section["text"]) <= 1400, \
                    (doc["title"], section["section"], len(section["text"]))

    def test_missing_root_is_tolerated(self, tmp_path, monkeypatch):
        """仓库文档缺失（打包部署）时静默跳过，不抛异常。"""
        import app.agent.rag.project_docs as mod

        monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(mod, "DOCS_DIR", tmp_path / "docs")
        monkeypatch.setattr(mod, "ROOT_DOC_FILES", ("不存在.md",))
        assert load_project_docs() == []


class TestRunbookDocs:
    def test_runbook_docs_shape(self):
        for doc in RUNBOOK_DOCS:
            assert doc["doc_id"].startswith("RB-")
            assert doc["source"] in ("故障 runbook", "项目约束")
            assert doc["sections"], doc["title"]

    def test_key_topics_covered(self):
        titles = " ".join(doc["title"] for doc in RUNBOOK_DOCS)
        for keyword in ("OSPF", "HSRP", "DHCP", "NAT", "分校区", "拓扑搭建", "静默", "Packet Tracer"):
            assert keyword in titles, f"runbook 缺少主题：{keyword}"


class TestCorpusExpansion:
    def test_corpus_grew_and_structured(self):
        chunks = corpus.get_chunks()
        # 扩充后应远超原 107 chunk；动态索引随仓库变化，用下限断言
        assert len(chunks) >= 300, len(chunks)
        assert corpus.chunk_count() == len(chunks)
        doc_ids = {c["doc_id"] for c in chunks}
        assert any(d.startswith("RB-") for d in doc_ids), "runbook 未入索引"
        assert any(d.startswith("PROJ-") for d in doc_ids), "仓库文档未入索引"

    def test_new_capability_retrievable(self):
        for query, must_contain in [
            ("怎么把拓扑导入画布", "拓扑搭建助手"),
            ("OSPF 邻居起不来怎么办", "OSPF"),
            ("分校区和主校区 ping 不通", "分校区"),
            ("生成器最多支持几台核心", "核心"),
        ]:
            hits = search(query, top_k=3)
            assert hits, f"无命中：{query}"
            assert any(must_contain in str(h.get("title", "")) + str(h.get("text", ""))
                       for h in hits), f"{query} -> {[h['id'] for h in hits]}"

    def test_pt_error_table_retrievable(self):
        """PT 命令报错对照表：用户实际踩坑的报错现象必须能检索到。"""
        for query, must in [
            ("ip address 报 Invalid input 怎么回事", "Invalid input"),
            ("为什么粘贴的配置没生效", "静默丢弃"),
            ("crypto map 配不了", "crypto"),
            ("整段粘贴配置后面的命令都报错", "enable"),
        ]:
            hits = search(query, top_k=3)
            assert hits, f"无命中：{query}"
            assert any(must.lower() in str(h.get("text", "")).lower()
                       or must in str(h.get("title", "")) for h in hits),                 f"{query} -> {[h['title'] for h in hits]}"

    def test_no_hit_gate_still_blocks_irrelevant(self):
        """双门槛：弱相关词交集（bm25 过线但 coverage 低）必须仍判 no-hit。"""
        for query in ("学校食堂的 Wi-Fi 密码是多少？", "xyzzy 不存在的问题", "今天天气怎么样"):
            assert search(query, top_k=5) == [], query
