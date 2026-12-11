"""用真实 Milvus 和 MCP 验证检索、引用以及只读预览。"""

import asyncio
import subprocess
import sys

import pytest
from langchain_core.embeddings import Embeddings

from obsidian_migration.agent import run_agent
from obsidian_migration.audit import Finding, extract_images
from obsidian_migration.official_web import _official_excerpt, official_web_tool
from obsidian_migration.preview import prepare_preview
from obsidian_migration.rag import build_retrieval_tool
from test_agent import PROJECT, ScriptedModel, call


class SampleEmbeddings(Embeddings):
    """用固定向量隔离云 API，Milvus 的入库和检索仍真实执行。"""

    def __init__(self):
        self.insert_calls = 0

    def embed_documents(self, texts):
        self.insert_calls += 1
        return [self.embed_query(text) for text in texts]

    def embed_query(self, text):
        if "相对" in text:
            return [1.0, 0.0]
        return [0.0, 1.0]


def test_retrieval_reuses_index_and_returns_citable_documents(tmp_path):
    embeddings = SampleEmbeddings()
    build_retrieval_tool(embeddings, tmp_path, embedding_id="fixture")
    tool = build_retrieval_tool(embeddings, tmp_path, embedding_id="fixture")
    assert embeddings.insert_calls == 1
    # 工具给模型显示文字，同时给应用保留具有可信元数据的文档对象。
    reply = tool.invoke({
        "type": "tool_call", "id": "lookup", "name": tool.name,
        "args": {"query": "GitHub 如何解析 Markdown 相对图片地址"},
    })
    assert "github-relative-links" in reply.content
    assert any(
        doc.metadata["source_url"].endswith("#relative-links") for doc in reply.artifact
    )


def test_preview_preserves_title_and_rejects_a_stale_or_shared_reference():
    text = '![图](<../img/旧 图.png> "说明")\n'
    finding = Finding(
        next(extract_images(text)), "wrong_path", "有唯一候选",
        "img/旧 图.png", ("assets/旧 图.png",), "../assets/%E6%97%A7%20%E5%9B%BE.png",
    )
    patch = prepare_preview(text, "notes/demo.md", finding)
    assert patch and patch.target == "assets/旧 图.png"
    assert '+![图](<../assets/%E6%97%A7%20%E5%9B%BE.png> "说明")' in patch.diff
    assert prepare_preview(text.replace("说明", "已修改"), "notes/demo.md", finding) is None
    assert prepare_preview(text.strip() + " " + text, "notes/demo.md", finding) is None

    shared = "![图][pic]\n\n[pic]: ../img/grid.png\n"
    reference_style = Finding(
        next(extract_images(shared)), "wrong_path", "有唯一候选",
        "img/grid.png", ("assets/grid.png",), "../assets/grid.png",
    )
    assert prepare_preview(shared, "notes/demo.md", reference_style) is None


def test_tavily_text_requires_the_requested_official_url():
    official = "https://obsidian.md/help/embeds"
    assert _official_excerpt(f"[1]\nURL: {official}\nRaw Content: Official text", official) == "Official text"
    assert not _official_excerpt("URL: https://example.test/embeds\nRaw Content: Wrong site", official)


def test_tavily_mcp_adapter_uses_only_catalogued_urls(monkeypatch):
    calls = []

    class FixtureExtract:
        name = "tavily_extract"

        async def ainvoke(self, arguments):
            calls.append(arguments)
            return [{
                "type": "text",
                "text": "URL: https://obsidian.md/help/embeds\nRaw Content: Official text",
            }]

    async def mock_tools(self, *, server_name):
        assert server_name == "tavily"
        return [FixtureExtract()]

    monkeypatch.setattr("obsidian_migration.official_web.MultiServerMCPClient.get_tools", mock_tools)
    fetch = official_web_tool("fixture-placeholder")

    async def check():
        for key, expected_ids in (
            ("https://example.test/private", []),
            ("obsidian-embeds", ["live-obsidian-embeds"]),
        ):
            reply = await fetch.ainvoke({
                "type": "tool_call", "id": key, "name": fetch.name, "args": {"chunk_id": key},
            })
            assert [doc.metadata["chunk_id"] for doc in reply.artifact] == expected_ids

    asyncio.run(check())
    assert calls == [{"urls": ["https://obsidian.md/help/embeds"], "query": "Obsidian 文件嵌入"}]


@pytest.mark.parametrize(("citation_id", "expected_diff"), [
    ("github-relative-links", True), ("made-up-source", False),
])
def test_agent_links_actual_milvus_evidence_and_writes_no_files(tmp_path, citation_id, expected_diff):
    repository = tmp_path / "demo"
    subprocess.run([
        sys.executable, str(PROJECT / "fixtures/make_git_demo.py"),
        "--with-rag-case", "--output", str(repository),
    ], check=True, capture_output=True, timeout=20)
    docs = build_retrieval_tool(SampleEmbeddings(), tmp_path / "index", embedding_id="fixture")
    note = repository / "notes/demo.md"
    original = note.read_bytes()

    # 模型输出只有引用编号。诊断来自真实 Filesystem、Git 和 Milvus，
    # diff 由程序生成，测试末尾核对原笔记没有被改写。
    model = ScriptedModel(messages=iter([
        call("inspect_worktree", {}, "local"),
        call("inspect_commit", {"reference_id": 3}, "check"),
        call(docs.name, {"query": "GitHub 相对图片路径"}, "lookup"),
        call("SelectReferences", {"reference_ids": [3], "citation_ids": [citation_id]}, "report"),
    ]))
    coroutine = run_agent(model, repository, "notes/demo.md", "HEAD", "路径测试图片为什么打不开？", docs_tool=docs)
    if expected_diff:
        report = asyncio.run(coroutine)
        assert report.citations[0].url.endswith("#relative-links")
        patch = report.findings[0].preview
        assert patch and patch.target == "assets/published.png"
        assert '+![路径测试](../assets/published.png "迁移后的网格")' in patch.diff
        assert any(entry.startswith("preview_note") for entry in report.trace)
    else:
        with pytest.raises(ValueError, match="未检索到"):
            asyncio.run(coroutine)
    assert note.read_bytes() == original


@pytest.mark.parametrize("reference_ids", [[], [1]])
def test_docs_only_does_not_require_the_worktree_but_cannot_report_a_file(tmp_path, reference_ids):
    repository = tmp_path / "demo"
    subprocess.run([
        sys.executable, str(PROJECT / "fixtures/make_evaluation_demo.py"), "--output", str(repository),
    ], check=True, capture_output=True, timeout=20)
    docs = build_retrieval_tool(SampleEmbeddings(), tmp_path / "index", embedding_id="fixture")
    # E25 的模型顺序只有文档检索与结构化提交。加上图片编号重跑一遍，
    # 确认文档命中不会成为跳过文件证据的理由。
    model = ScriptedModel(messages=iter([
        call(docs.name, {"query": "GitHub 相对图片链接"}, "lookup"),
        call("SelectReferences", {
            "reference_ids": reference_ids, "citation_ids": ["github-relative-links"],
        }, "report"),
    ]))
    result = run_agent(model, repository, "notes/blank.md", "HEAD", "只查官方文档", docs_tool=docs)
    if reference_ids:
        with pytest.raises(ValueError, match="未完成工作区检查"):
            asyncio.run(result)
    else:
        report = asyncio.run(result)
        assert report.findings == []
        assert report.citations[0].chunk_id == "github-relative-links"
        assert report.trace == ["retrieve_official_docs → 官方文档"]
