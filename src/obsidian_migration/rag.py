"""以课程的 LangChain 文档切分和 Milvus 向量库检索官方资料。"""

import json
import os
from hashlib import sha256
from pathlib import Path

from dotenv import dotenv_values
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.prompts import PromptTemplate
from langchain_core.tools import BaseTool
from langchain_core.tools.retriever import create_retriever_tool
from langchain_milvus import Milvus
from langchain_text_splitters import MarkdownHeaderTextSplitter


PROJECT = Path(__file__).resolve().parents[2]
CORPUS = PROJECT / "data/knowledge"
EMBEDDING_MODEL = "text-embedding-v4"
RETRIEVAL_TOOL = "retrieve_official_docs"
DOCUMENT_PROMPT = PromptTemplate.from_template(
    "[{chunk_id}] {title}\n官方来源 {source_url}\n{page_content}"
)


def load_official_docs(directory: Path = CORPUS) -> list[Document]:
    """分段后的 Document 包含中文摘要、标题、片段编号和官方链接。"""
    sources = json.loads((directory / "sources.json").read_text(encoding="utf-8"))
    # 一段对应一个官方小节。固定的片段编号贯穿语料、检索和最终引用。
    splitter = MarkdownHeaderTextSplitter([("#", "title")])
    documents: list[Document] = []
    for file, sections in sources.items():
        parts = splitter.split_text((directory / file).read_text(encoding="utf-8"))
        if [part.metadata["title"] for part in parts] != list(sections):
            raise ValueError(f"语料标题和来源清单不一致 · {file}")
        for part in parts:
            chunk_id, uri = sections[part.metadata["title"]]
            part.metadata.update(chunk_id=chunk_id, source_url=uri)
        documents.extend(parts)
    if not documents or len({doc.metadata["chunk_id"] for doc in documents}) != len(documents):
        raise ValueError("官方语料不能为空，片段编号必须唯一。")
    return documents


def configured_key(name: str) -> str | None:
    """读当前项目的配置，优先使用终端环境变量。"""
    return os.getenv(name) or dotenv_values(PROJECT / ".env").get(name)


def dashscope_embeddings() -> Embeddings:
    from langchain_community.embeddings import DashScopeEmbeddings

    key = configured_key("DASHSCOPE_API_KEY")
    if not key:
        raise ValueError("请在项目的 .env 配置 DASHSCOPE_API_KEY，再启用 --rag。")
    # 课程适配器把文档和检索问题投影到同一个向量空间。
    return DashScopeEmbeddings(model=EMBEDDING_MODEL, dashscope_api_key=key, max_retries=1)


def build_retrieval_tool(
    embeddings: Embeddings,
    storage: Path,
    *,
    embedding_id: str = EMBEDDING_MODEL,
) -> BaseTool:
    """打开与当前语料及向量模型匹配的索引，返回 LangChain 检索工具。"""
    documents = load_official_docs()
    serialized = json.dumps(
        [embedding_id, [doc.model_dump() for doc in documents]],
        ensure_ascii=False, sort_keys=True,
    )
    # 语料或向量模型变化时，哈希改变，会建立新索引。避免把旧向量与
    # 新模型的查询向量混用。运行数据保存在项目已忽略的 data/runtime。
    version = sha256(serialized.encode()).hexdigest()[:16]
    storage.mkdir(parents=True, exist_ok=True)
    store = Milvus(
        embedding_function=embeddings,
        collection_name="official_docs",
        connection_args={"uri": str(storage / f"official-{version}.db")},
        index_params={"index_type": "FLAT", "metric_type": "COSINE", "params": {}},
        search_params={"metric_type": "COSINE", "params": {}},
    )
    ids = [doc.metadata["chunk_id"] for doc in documents]
    existing = set(store.get_pks('pk != ""') or [])
    # add_documents 会在首次写入时建立 collection。只写缺少的主键，
    # 如果上次中途退出，重跑只补齐缺失部分。
    missing = [(key, doc) for key, doc in zip(ids, documents) if key not in existing]
    if missing:
        store.add_documents([doc for _, doc in missing], ids=[key for key, _ in missing])

    # 内容给模型阅读，artifact 里的 Document 给 Python 核验引用来源。
    # 检索工具由 LangChain 生成，应用无需重新实现搜索参数与消息格式。
    return create_retriever_tool(
        store.as_retriever(search_kwargs={"k": 3}),
        RETRIEVAL_TOOL,
        "用通用技术问题检索 GitHub 和 Obsidian 官方文档的中文摘要。不要传用户笔记正文或私有路径。",
        document_prompt=DOCUMENT_PROMPT,
        response_format="content_and_artifact",
    )
