"""以固定的模型消息驱动真正的 Agent 循环和本地 MCP 服务。"""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.language_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from obsidian_migration.agent import run_agent
from obsidian_migration.git_snapshot import pin_commit


PROJECT = Path(__file__).resolve().parents[1]


class ScriptedModel(GenericFakeChatModel):
    """固定下一步调用，只替换外部模型。工具执行仍走 LangChain。"""

    def bind_tools(self, tools, **kwargs):
        # 真实模型会读取工具定义。这里的消息已经指定了工具名与参数，
        # 因此只返回当前模型，让 LangChain 继续执行这些预设消息。
        return self


def call(name: str, args: dict, call_id: str) -> AIMessage:
    # AIMessage 表示模型的一条回复。工具请求包含名字、参数与 ID，
    # ID 用于让框架把工具结果对应到原来的请求。
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


@pytest.fixture
def demo(tmp_path):
    # pytest 看到测试函数需要 demo 时，会先生成一份独立的 Git 仓库，
    # 并把仓库路径作为 demo 参数传给测试。
    repository = tmp_path / "demo"
    subprocess.run(
        [sys.executable, str(PROJECT / "fixtures/make_git_demo.py"), "--output", str(repository)],
        check=True, capture_output=True, timeout=20,
    )
    return repository


def test_agent_compares_real_worktree_and_pinned_commit(demo):
    original_sha = pin_commit(demo, "HEAD")
    # 更新工作区里笔记的行号。Agent 必须重新读取目标提交的笔记，
    # 不能把本地看到的行号复制到提交证据中。
    note = demo / "notes/demo.md"
    note.write_text("\n\n" + note.read_text(encoding="utf-8"), encoding="utf-8")
    # iter 让模型每次取下一条预设回复。先查本地，再查两张图片，
    # 最后一条像真实模型那样提交符合结构的引用编号。
    model = ScriptedModel(messages=iter([
        call("inspect_worktree", {}, "local"),
        call("inspect_commit", {"reference_id": 1}, "commit-1"),
        call("inspect_commit", {"reference_id": 2}, "commit-2"),
        call("SelectReferences", {"reference_ids": [1, 2]}, "report"),
    ]))

    report = asyncio.run(run_agent(model, demo, "notes/demo.md", "HEAD", "两张图片进提交了吗？"))
    # 断言核对了两个视角。工作区行号增加了两行，已固定的提交仍使用原行号。
    assert report.sha == original_sha
    local_only, published = report.findings
    assert local_only.worktree.status == "ok"
    assert local_only.worktree.reference.line == 5
    assert local_only.worktree.checked_path == "assets/calibration.png"
    assert local_only.committed
    assert local_only.committed.note_entry == "file" and local_only.committed.matching_lines == [3]
    assert local_only.committed.target_entry == "missing"
    assert published.committed and published.committed.target_entry == "file"
    assert report.trace == [
        "inspect_worktree → Filesystem MCP",
        "git_show → Git MCP",
        "inspect_commit(1) → git ls-tree",
        "inspect_commit(2) → git ls-tree",
    ]
    assert pin_commit(demo, "HEAD") == original_sha


@pytest.mark.parametrize(
    ("reference_id", "message"),
    [(1, "缺少目标提交"), (99, "未读取的引用编号")],
)
def test_report_rejects_unverified_references(demo, reference_id, message):
    # 参数化让相同测试覆盖两种失败。编号 1 可在工作区找到，但少了提交
    # 证据。编号 99 则从未由工具返回。两种报告都应被校验挡住。
    model = ScriptedModel(messages=iter([
        call("inspect_worktree", {}, "local"),
        call("SelectReferences", {"reference_ids": [reference_id]}, "early-report"),
    ]))
    with pytest.raises(ValueError, match=message):
        asyncio.run(run_agent(model, demo, "notes/demo.md", "HEAD", "标定板在提交里吗？"))


@pytest.mark.parametrize("final", [
    call("SelectReferences", {"reference_ids": [1]}, "corrected"),
    AIMessage(content="第二次还是普通文字"),
])
def test_repair_missing_structured_report_is_bounded(demo, final):
    # 模拟 E16 的场景。工作区和 Git 证据齐全，第一次输出只是一段文字。
    # 只补交一次结构化表单，并验证没有重复采集同一份证据。
    model = ScriptedModel(messages=iter([
        call("inspect_worktree", {}, "worktree"),
        call("inspect_commit", {"reference_id": 1}, "git"),
        AIMessage(content="检查结果已经写成了普通文字"),
        final,
    ]))
    request = run_agent(model, demo, "notes/demo.md", "HEAD", "标定板在提交里吗？")
    if not final.tool_calls:
        with pytest.raises(ValueError, match="未返回结构化报告"):
            asyncio.run(request)
    else:
        report = asyncio.run(request)
        assert report.findings[0].committed.target_entry == "missing"
        assert report.trace.count("inspect_worktree → Filesystem MCP") == 1
        assert report.trace[-1] == "补交结构化报告 → 保留本轮工具证据"
