"""通过课程中的 LangChain MCP Adapter 连接现成的 Filesystem 服务。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools


@asynccontextmanager
async def filesystem_tools(repository: Path) -> AsyncIterator[dict[str, BaseTool]]:
    """启动一个只读子进程，供本次诊断共享同一个 MCP 会话。"""
    # __file__ 指向当前 Python 文件。parents[2] 回到项目根目录。
    # repository 是用户选来诊断的仓库，它可以在项目目录以外。
    project = Path(__file__).resolve().parents[2]
    server = project / "node_modules" / ".bin" / "mcp-server-filesystem"
    if not server.is_file():
        raise OSError("Filesystem MCP 未安装，请在项目目录运行 npm ci --ignore-scripts。")

    # stdio 通过进程的输入输出传递 MCP 消息，无需监听端口。根目录由
    # --repo 参数决定。两个选项分别限制访问根目录和移除写入类工具。
    client = MultiServerMCPClient({
        "filesystem": {
            "transport": "stdio",
            "command": str(server),
            "args": ["--read-only", "--confine-roots", str(repository)],
        },
    })
    # 显式复用 session，读笔记、列目录和查文件元数据都走同一个子进程。
    # with 块结束时，适配器负责关闭连接和子进程。
    async with client.session("filesystem") as session:
        # 会话连接的是 MCP 服务。load_mcp_tools 把服务描述的工具变成
        # LangChain 能调用的 BaseTool。这里将失败保留为异常。
        tools = await load_mcp_tools(session, handle_tool_errors=False)
        by_name = {tool.name: tool for tool in tools}
        # @asynccontextmanager 配合 yield，把这个字典交给调用方的
        # async with。业务代码只拿到检查笔记需要的三个工具。
        yield {
            name: by_name[name]
            for name in ("read_text_file", "directory_tree", "get_file_info")
        }


async def tool_text(tool: BaseTool, **arguments: str | list[str]) -> str:
    """取出读取型 MCP 工具返回的单个文本块。"""
    # **arguments 会把 path=... 一类的关键字参数收集成字典，
    # ainvoke 用它调用服务端工具，等待服务返回内容块。
    # 文本块可能是一份 Markdown，也可能是目录树 JSON 或文件元数据。
    # 保留原样，交给知道数据格式的调用方解析。工具失败由适配器抛异常，
    # 避免把「读取失败」错当成普通笔记内容。
    result = await tool.ainvoke(arguments)
    # 预期形状是 [{"type": "text", "text": "..."}]。按顺序核对列表、
    # 元素和字段类型，再读取内容，避免结构变化时把错误数据带进诊断。
    if (
        isinstance(result, list)
        and len(result) == 1
        and isinstance(result[0], dict)
        and result[0].get("type") == "text"
        and isinstance(result[0].get("text"), str)
    ):
        return result[0]["text"]
    raise ValueError(f"MCP 工具 {tool.name} 返回了非预期的文本格式。")
