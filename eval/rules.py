"""规则基线。使用同一份笔记和 Git 证据，通过固定规则选择引用和资料。"""

import asyncio
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from obsidian_migration.audit import Finding, audit_note, extract_images
from obsidian_migration.filesystem import tool_text
from obsidian_migration.git_snapshot import git_show_tool, pin_commit, tree_entry
from obsidian_migration.preview import preview_note
from obsidian_migration.rag import load_official_docs
from obsidian_migration.schemas import AgentFinding, AgentReport, CommitEvidence, OfficialCitation


def select(question: str, findings: list[Finding], previous: AgentReport | None) -> list[int]:
    # 支持按行号、图片说明、文件名选择，以及使用上次回复中的图片地址
    # 解释常见的追问。没有匹配时，只有明确要求全部检查才返回整篇。
    # 只匹配「只查」「只核验」等限定词，避免把「只差大小写」当选择命令。
    # 当限定语只有「这张」这类代词时，再回到整句话寻找已经点出的图名。
    focus = re.split(r"只(?:想|需)?(?:检查|核对|核验|报告|查|看|找)", question)[-1]
    selectors: list[tuple[int, int, str, str]] = []
    for index, finding in enumerate(findings):
        reference = finding.reference
        label = reference.markup.partition("]")[0][2:]
        filename = Path(unquote(urlsplit(reference.destination).path)).name
        selectors.append((index, reference.line, label, filename))
    for text in dict.fromkeys((focus, question)):
        lines = {int(value) for value in re.findall(r"第\s*(\d+)\s*行", text)}
        selection = [
            index for index, line, label, filename in selectors
            if line in lines or (label and label in text) or (filename and filename in text)
        ]
        if selection:
            return selection
    if previous and any(word in question for word in ("刚才", "上一轮", "之前")):
        prior = {item.worktree.reference.destination for item in previous.findings}
        return [i for i, item in enumerate(findings) if item.reference.destination in prior]
    if any(word in question for word in ("全部", "整篇", "所有图片")):
        return list(range(len(findings)))
    return []


def cite(question: str, *, has_images: bool) -> list[OfficialCitation]:
    # 用固定关键词选择相同语料库中的一个小节。规则基线可以引用官方
    # 资料，但不调用 embedding、向量检索或语言模型。
    topics = (
        (("附件目录", "附件存放"), "obsidian-attachments"),
        (("嵌入格式", "![["), "obsidian-embeds"),
        (("wikilink", "双链"), "obsidian-links"),
    )
    chosen = next((key for words, key in topics if any(w in question.lower() for w in words)), None)
    if chosen is None and has_images:
        chosen = "github-relative-links"
    if chosen is None:
        return []
    document = next(doc for doc in load_official_docs() if doc.metadata["chunk_id"] == chosen)
    return [OfficialCitation(chunk_id=chosen, title=document.metadata["title"],
                             url=document.metadata["source_url"], excerpt=document.page_content)]


async def run_rules(
    repo: Path, note: str, ref: str, question: str, previous: AgentReport | None,
) -> AgentReport:
    sha = await asyncio.to_thread(pin_commit, repo, ref)
    observed = await audit_note(repo, note, obsidian=True, include_notes=True)
    selected = select(question, observed, previous)
    items = [observed[i] for i in selected]
    trace = ["规则 → Filesystem MCP"]
    committed_references = []
    note_entry = "missing"
    if any(item.checked_path is not None for item in items):
        note_entry = await asyncio.to_thread(tree_entry, repo, sha, note)
        if note_entry == "file":
            async with git_show_tool(repo) as show:
                markdown = await tool_text(show, repo_path=str(repo), revision=f"{sha}:{note}")
            committed_references = list(extract_images(markdown, obsidian=True, include_notes=True))
            trace.append("规则 → Git MCP / ls-tree")
    previews = await preview_note(repo, note, items)
    findings = []
    for index, item in enumerate(items):
        evidence = None
        if item.checked_path is not None:
            evidence = CommitEvidence(
                note_entry=note_entry,
                matching_lines=[
                    ref.line for ref in committed_references
                    if (ref.destination, ref.kind) == (item.reference.destination, item.reference.kind)
                ],
                target_entry=await asyncio.to_thread(tree_entry, repo, sha, item.checked_path),
            )
        findings.append(AgentFinding(
            reference_id=selected[index] + 1, worktree=item, committed=evidence, preview=previews.get(index),
        ))
    return AgentReport(note=note, sha=sha, findings=findings, trace=trace, citations=cite(question, has_images=bool(items)))
