"""本地 FastAPI 服务，提供创建会话、追问、查看历史和清除会话的接口。"""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired

from fastapi import FastAPI, HTTPException, Response
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool, ToolException
from mcp import McpError
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field
from pymilvus.exceptions import MilvusException

from .agent import deepseek_model, run_agent
from .diagnostics import ReportValidationError
from .memory import SavedTurn, SessionChanged, SessionHistory, SessionInfo, SessionNotFound, SessionStore
from .official_web import official_web_tool
from .rag import PROJECT, build_retrieval_tool, configured_key, dashscope_embeddings


class NewSession(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    repository: str = Field(min_length=1, description="相对于服务工作区根目录的 Git 仓库路径。")
    note: str = Field(min_length=1, description="仓库内的 Markdown 相对路径。")
    use_rag: bool = Field(default=False, description="是否使用官方文档检索和只读修改预览。")


class NewMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, description="本轮问题，可指代上一轮的图片。")
    ref: str = Field(default="HEAD", min_length=1, description="本轮要查的 Git ref；省略时重新解析当前 HEAD。")


def _scoped_paths(root: Path, repository: str, note: str) -> tuple[Path, str]:
    # 使用服务端指定的工作区根目录。创建和继续会话都核对当前真实路径，
    # 因此即使某个目录后来变成符号链接，也不能跳出服务的工作区。
    repo_path = PurePosixPath(repository)
    note_path = PurePosixPath(note)
    if repo_path.is_absolute() or ".." in repo_path.parts:
        raise HTTPException(422, "repository 必须是服务工作区下的相对路径。")
    if note_path.is_absolute() or ".." in note_path.parts or note_path.suffix.lower() != ".md":
        raise HTTPException(422, "note 必须是仓库内的 Markdown 相对路径。")
    try:
        repo = (root / repo_path).resolve(strict=True)
        source = (repo / note_path).resolve(strict=True)
    except OSError as exc:
        raise HTTPException(422, "仓库或笔记路径不存在或无法访问。") from exc
    if not repo.is_relative_to(root) or not repo.is_dir() or not (repo / ".git").exists():
        raise HTTPException(422, "repository 必须指向工作区内的 Git 仓库根目录。")
    if not source.is_relative_to(repo) or not source.is_file():
        raise HTTPException(422, "note 必须指向该仓库内实际存在的 Markdown 文件。")
    return repo, note_path.as_posix()


type RagTools = tuple[BaseTool, BaseTool | None]


def _setup_rag() -> RagTools:
    docs = build_retrieval_tool(dashscope_embeddings(), PROJECT / "data/runtime")
    tavily_key = configured_key("TAVILY_API_KEY")
    return docs, official_web_tool(tavily_key) if tavily_key else None


def create_app(
    workspace_root: Path | None = None,
    database: Path | None = None,
    *,
    model_factory: Callable[[], BaseChatModel] = deepseek_model,
    rag_factory: Callable[[], RagTools] = _setup_rag,
) -> FastAPI:
    """创建 API 应用。测试可注入模型，文件工具与 SQLite 仍走实际流程。"""
    root = (workspace_root or Path(os.getenv("OBSIDIAN_WORKSPACE_ROOT", str(PROJECT / "data/runtime")))).resolve()
    database_path = database or Path(os.getenv("OBSIDIAN_MEMORY_DB", str(PROJECT / "data/runtime/sessions.sqlite3")))
    store = SessionStore(database_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # lifespan 在开始处理请求前执行。只准备本地表和延迟加载用的锁，
        # 因此打开 /docs 和查看会话不需要连接 DeepSeek 或 DashScope。
        await asyncio.to_thread(store.initialize)
        app.state.rag_lock = asyncio.Lock()
        app.state.rag_tools = None
        yield

    app = FastAPI(title="Obsidian 笔记迁移诊断", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/sessions", status_code=201)
    async def create_session(data: NewSession) -> SessionInfo:
        repository, note = _scoped_paths(root, data.repository, data.note)
        return await asyncio.to_thread(store.create, repository.relative_to(root).as_posix(), note, data.use_rag)

    @app.get("/sessions/{session_id}/messages")
    async def list_messages(session_id: str) -> SessionHistory:
        try:
            return await asyncio.to_thread(store.get, session_id, history=True)
        except SessionNotFound as exc:
            raise HTTPException(404, "会话不存在。") from exc

    @app.post("/sessions/{session_id}/messages", status_code=201)
    async def send_message(session_id: str, data: NewMessage) -> SavedTurn:
        try:
            current = await asyncio.to_thread(store.get, session_id)
        except SessionNotFound as exc:
            raise HTTPException(404, "会话不存在。") from exc
        session = current.session
        repository, note = _scoped_paths(root, session.repository, session.note)
        if repository.relative_to(root).as_posix() != session.repository:
            raise HTTPException(422, "会话绑定的仓库路径已改变，请重新创建会话。")

        docs = web = None
        try:
            model = model_factory()
            if session.use_rag:
                # 首次使用 RAG 时才载入 Milvus 索引。一个服务进程中的多个
                # 会话可共享公开文档索引，每轮命中的引用仍由 Agent 独立记录。
                async with app.state.rag_lock:
                    if app.state.rag_tools is None:
                        app.state.rag_tools = await asyncio.to_thread(rag_factory)
                    docs, web = app.state.rag_tools
        except (ValueError, OSError, MilvusException) as exc:
            raise HTTPException(503, "模型或文档检索暂不可用，请核对本机配置。") from exc

        # 上一轮只提供指代线索。run_agent 每次重新解析 data.ref，
        # 再调用本轮的工作区和 Git 工具，最后执行证据校验。
        previous = current.turns[-1].report if current.turns else None
        try:
            report = await run_agent(
                model, repository, note, data.ref, data.question,
                docs_tool=docs, web_tool=web, previous_report=previous,
            )
        except ReportValidationError as exc:
            # 细分报告校验失败。接口只返回应用生成的阶段、原因码和工具轨迹。
            # 响应仍在写数据库前结束，失败的轮次不会覆盖上一轮成功记录。
            raise HTTPException(502, {
                "message": "报告证据校验失败，本轮未保存。",
                **exc.public_diagnostics(),
            }) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "诊断超时，本轮未保存。") from exc
        except (APIError, McpError, ToolException, OSError, ValueError, TimeoutExpired, MilvusException, ExceptionGroup) as exc:
            # 服务提供方的异常可能含请求内容。HTTP 返回可区分的状态，
            # 保留旧历史，避免把失败的一轮当作下一轮的指代依据。
            raise HTTPException(502, "诊断失败，本轮未保存。") from exc

        try:
            return await asyncio.to_thread(store.append, session, data.question, data.ref, report)
        except SessionNotFound as exc:
            raise HTTPException(404, "诊断期间该会话已被清除。") from exc
        except SessionChanged as exc:
            raise HTTPException(409, "会话已更新，请查看历史后重试。") from exc

    @app.delete("/sessions/{session_id}", status_code=204)
    async def delete_session(session_id: str) -> Response:
        try:
            await asyncio.to_thread(store.delete, session_id)
        except SessionNotFound as exc:
            raise HTTPException(404, "会话不存在。") from exc
        return Response(status_code=204)

    return app


# uvicorn 通过模块名找到 app。默认将数据库保存在 data/runtime，
# 测试和审核脚本可通过环境变量指定独立的工作区和数据库文件。
app = create_app()
