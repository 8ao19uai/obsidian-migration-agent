"""读取固定的本地 Git 快照。此模块只使用 Git 的只读操作。"""

import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

from .schemas import TreeEntry


def _git(repository: Path, *arguments: str) -> str:
    # *arguments 收集额外参数，例如 ("rev-parse", "--show-toplevel")。
    # 列表中的每项作为一个参数传给 Git，-C 把命令限定到指定仓库运行。
    # capture_output 将标准输出和错误分别保存，调用方可以据此区分结果与失败。
    result = subprocess.run(
        ["git", "-C", str(repository), "--literal-pathspecs", *arguments],
        capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=10,
    )
    if result.returncode:
        raise ValueError(f"Git 核验失败 · {result.stderr.strip()}")
    return result.stdout


def pin_commit(repository: Path, ref: str) -> str:
    """把分支、标签或 SHA 固定到一次运行内使用的 commit。"""
    # Git 可以从子目录向上找到仓库，但这里用仓库根目录解释笔记相对路径。
    # 要求两者一致，保证 Filesystem MCP 和 Git 查找的是同一个目录基准。
    root = Path(_git(repository, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    if repository != root:
        raise ValueError(f"请把 --repo 指向仓库根目录 {root}")
    # 禁止把 ref 解释为命令选项。^{commit} 也会拒绝树和文件对象。
    return _git(repository, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()


def tree_entry(repository: Path, sha: str, path: str) -> TreeEntry:
    """核对精确的 Git tree 条目，无需读取图片字节。"""
    # Git tree 是提交记录的目录清单。工作区新复制来的图片可以出现在
    # 文件系统中，但只有进入提交的文件才会出现在这份清单里。
    # Git MCP 的目录输出以换行分隔。这里用 Git 的 NUL 分隔结果精确区分
    # 文件名、目录、符号链接和子模块，也能明确区分「路径缺失」与工具失败。
    entries = _git(repository, "ls-tree", "--full-tree", "-z", sha, "--", path)
    for entry in entries.split("\0"):
        # 单条结果由「元数据、制表符、路径」组成。100644 和 100755
        # 是普通文件的两种模式，其他模式会给出 other 以保留这一区别。
        metadata, _, name = entry.partition("\t")
        if name == path:
            return "file" if metadata.split(" ", 1)[0] in {"100644", "100755"} else "other"
    return "missing"


@asynccontextmanager
async def git_show_tool(repository: Path) -> AsyncIterator[BaseTool]:
    """复用本地 Git MCP 会话，暴露读取提交内容所需的 git_show。"""
    # Git MCP 有自己的虚拟环境。通过 stdio 交换消息，主程序可以用
    # LangChain 适配器访问服务，无需在同一个 Python 进程导入服务端 SDK。
    binary = Path(__file__).resolve().parents[2] / "mcp/git/.venv/bin/mcp-server-git"
    if not binary.is_file():
        raise OSError("请先运行 uv sync --project mcp/git --locked 安装本地 Git MCP。")
    client = MultiServerMCPClient({
        "git": {"transport": "stdio", "command": str(binary), "args": ["--repository", str(repository)]},
    })
    async with client.session("git") as session:
        tools = await load_mcp_tools(session, handle_tool_errors=False)
        # next 从工具列表拿到 git_show。调用方只使用这一项来读取
        # <SHA>:<笔记相对路径> 中保存的文本。
        yield next(tool for tool in tools if tool.name == "git_show")
