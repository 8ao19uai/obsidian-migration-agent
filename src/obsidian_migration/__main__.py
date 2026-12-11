"""从 VS Code 终端运行本地诊断。"""

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path
from subprocess import TimeoutExpired

from langchain_core.tools import ToolException
from mcp import McpError
from openai import APIError

from .audit import audit_note
from .schemas import AgentReport


def print_agent_report(report: AgentReport) -> None:
    # 这里把已经核验的报告打印到终端。-> None 表示函数负责输出文本，
    # 调用方不需要从它拿回一个新的报告对象。
    print(f"笔记 {report.note}\n本地目标提交 {report.sha}")
    if not report.findings:
        print("Agent 没有选出与问题相关的图片引用。")
    for item in report.findings:
        local = item.worktree
        print(f"\n第 {local.reference.line} 行 [{local.status}] {local.reference.markup}")
        print(f"  工作区 {local.reason}")
        if local.checked_path:
            print(f"  路径 {local.checked_path}")
        if item.committed:
            evidence = item.committed
            labels = {"file": "存在", "missing": "缺失", "other": "存在同路径条目，类型为非普通文件"}
            print(f"  提交中的笔记 {labels[evidence.note_entry]}")
            print(f"  提交中的目标文件 {labels[evidence.target_entry]}")
            if evidence.matching_lines:
                # join 接收字符串。map(str, ...) 先把数字行号转为字符串。
                lines = "、".join(map(str, evidence.matching_lines))
                print(f"  提交中的同地址引用位于第 {lines} 行")
                # 同时满足三件事才给出这句诊断。工作区路径正确，提交里的
                # 笔记确实引用这条地址，提交树却没有该图片。
                if local.status == "ok" and evidence.target_entry == "missing":
                    print("  诊断 · 图片在工作区存在，但未进入目标提交。")
            elif evidence.note_entry == "file":
                print("  目标提交中的笔记没有同地址引用。")
        if local.candidates:
            print(f"  本地候选 {'、'.join(local.candidates)}")
        if local.suggested_destination:
            print(f"  本地建议地址 {local.suggested_destination}")
        if item.preview:
            print(f"  只读预览已复验 · 工作区目标 {item.preview.target}")
            print(item.preview.diff)
    if report.citations:
        print("\n官方文档引用")
        for citation in report.citations:
            print(f"  [{citation.chunk_id}] {citation.title}\n  {citation.url}\n  {citation.excerpt}")
    print("\n工具轨迹 " + "；".join(report.trace))


def main() -> int:
    # argparse 将终端输入转换成 args。两个子命令共享仓库和笔记参数，
    # agent 还需要自然语言问题，可通过 --ref 指定目标提交。
    parser = argparse.ArgumentParser(description="诊断 Obsidian 笔记中的本地 Markdown 图片引用。")
    command = parser.add_subparsers(dest="command", required=True)
    audit = command.add_parser("audit", help="通过本地 Filesystem MCP 检查一篇笔记")
    agent = command.add_parser("agent", help="用 LangChain 比较工作区与本地 Git 提交")
    github = command.add_parser("github", help="用 GitHub 笔记链接核对上传的图片")
    for subparser in (audit, agent):
        subparser.add_argument("--repo", type=Path, required=True, help="要检查的仓库目录")
        subparser.add_argument("--note", required=True, help="笔记在仓库中的相对路径")
    agent.add_argument("--ref", default="HEAD", help="目标 Git 提交、分支或标签，默认 HEAD")
    agent.add_argument("--question", required=True, help="诊断问题")
    agent.add_argument("--rag", action="store_true", help="检索官方文档，并复验本地修改预览")
    github.add_argument("url", help="GitHub 网页上的 Markdown 文件链接")
    github.add_argument("--vault", type=Path, help="本地 Obsidian 库根目录，亦可设置 OBSIDIAN_VAULT")
    args = parser.parse_args()

    try:
        if args.command == "github":
            from .github_snapshot import compare_github_note, detect_open_vault
            from .rag import configured_key

            # 上传核验需要逐条检查图片。这里直接用同一套文件证据生成
            # 完整报告，省去为固定事实开启额外的模型调用。
            vault = args.vault or configured_key("OBSIDIAN_VAULT") or detect_open_vault()
            if not vault:
                raise ValueError("请用 --vault 指定 Obsidian 库根目录，或在项目 .env 设置 OBSIDIAN_VAULT。")
            report = asyncio.run(compare_github_note(args.url, Path(vault), token=configured_key("GITHUB_TOKEN")))
            print(f"GitHub 笔记 {report.url}\n远端提交 {report.sha}")
            labels = {"file": "存在", "missing": "缺失", "other": "非普通文件"}
            for item in report.images:
                finding = item.local
                print(f"\n第 {finding.reference.line} 行 {finding.reference.markup}")
                print(f"  {item.reason}")
                if finding.checked_path:
                    print(f"  原引用路径 {finding.checked_path} · 本地 {finding.status}")
                if item.target_entry:
                    print(f"  原引用目标在远端 {labels[item.target_entry]}")
                if finding.candidates:
                    print(f"  本地候选 {'、'.join(finding.candidates)}")
                if item.candidate_entry:
                    print(f"  候选在远端 {labels[item.candidate_entry]}")
                if finding.suggested_destination:
                    print(f"  Markdown 建议地址 {finding.suggested_destination}")
            print(f"\n共核对 {len(report.images)} 条图片或笔记引用")
            return 0
        if args.command == "agent":
            # 只有走 Agent 命令时才加载模型代码并读取其配置。
            # audit 分支可以单独用于本地诊断，不需要配置模型凭证。
            from .agent import deepseek_model, run_agent

            model = deepseek_model()
            docs_tool = web_tool = None
            if args.rag:
                from .official_web import official_web_tool
                from .rag import PROJECT, build_retrieval_tool, configured_key, dashscope_embeddings

                docs_tool = build_retrieval_tool(dashscope_embeddings(), PROJECT / "data/runtime")
                tavily_key = configured_key("TAVILY_API_KEY")
                if tavily_key:
                    web_tool = official_web_tool(tavily_key)

            # main 是同步入口，asyncio.run 启动事件循环，等待异步 Agent
            # 得到结果后，再回到这里打印报告。
            report = asyncio.run(run_agent(
                model, args.repo, args.note, args.ref, args.question,
                docs_tool=docs_tool, web_tool=web_tool,
            ))
            print_agent_report(report)
            return 0
        findings = asyncio.run(audit_note(args.repo, args.note, obsidian=True, include_notes=True))
    except (OSError, ValueError, ToolException, McpError, APIError, TimeoutExpired, ExceptionGroup) as exc:
        # stdio 子进程错误可能由 asyncio 的任务组包装。显示里面的错误，
        # 这样缺文件、MCP 启动失败等情况能从终端直接区分。
        errors = [exc]
        while errors:
            error = errors.pop(0)
            if isinstance(error, ExceptionGroup):
                errors.extend(error.exceptions)
            elif isinstance(error, APIError):
                # 服务提供方报错正文可能包含输入片段，因此终端只显示异常类型和状态。
                print(f"模型调用失败 · {type(error).__name__} {getattr(error, 'status_code', '')}", file=sys.stderr)
            else:
                print(f"诊断失败 · {error}", file=sys.stderr)
        return 1

    print(f"笔记 {args.note}")
    for result in findings:
        print(f"\n第 {result.reference.line} 行 [{result.status}] {result.reference.markup}")
        print(f"  {result.reason}")
        if result.checked_path:
            print(f"  已检查 {result.checked_path}")
        for path in result.candidates:
            print(f"  候选 {path}")
        if result.suggested_destination:
            print(f"  建议地址 {result.suggested_destination}")

    # Counter 按状态计数，生成一行易于核对的摘要，比如 ok=1、missing=1。
    labels = Counter(result.status for result in findings)
    counts = " · ".join(f"{name}={count}" for name, count in labels.items())
    print(f"\n共检查 {len(findings)} 条图片或笔记引用" + (f" · {counts}" if counts else ""))
    return 0


if __name__ == "__main__":
    # python -m obsidian_migration 会执行这里。main 返回 0 表示命令
    # 正常完成，返回 1 表示执行出错。找到坏链接也是有效的诊断结果。
    raise SystemExit(main())
