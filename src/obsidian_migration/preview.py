"""在内存中预览一处 Markdown 图片地址修改，并重新解析核验。"""

from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from langchain_core.tools import ToolException
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline

from .audit import Finding, ImageReference, extract_images, resolve_local_path
from .filesystem import filesystem_tools, tool_text


@dataclass(frozen=True)
class PatchPreview:
    path: str
    line: int
    target: str
    original_text_sha256: str
    diff: str


def _replace_destination(reference: ImageReference, replacement: str) -> str | None:
    # Markdown-it 的辅助函数知道怎样跳过转义和方括号。复用它定位 alt
    # 和地址之间的边界，再只替换地址，原来的说明文字和 title 保持原样。
    parser = MarkdownIt("commonmark")
    raw = reference.markup
    if reference.syntax == "obsidian":
        # Wiki 形式可能带显示名或像素宽度。显示名可保留为 Markdown 文本。
        # 宽度参数需要另外处理，所以这种写法只诊断目标，不自动生成转换。
        offset = 3 if reference.kind == "image" else 2
        target, _, alias = raw[offset:-2].partition("|")
        # 笔记标题锚点由两端渲染器分别生成。本地能找到目标文件，仍不足以
        # 证明同名标题在 GitHub 的锚点写法，所以这种 Wiki 链接只核验文件。
        if reference.kind == "note" and "#" in target:
            return None
        if reference.kind == "image" and alias.strip().lower().replace("x", "").isdigit():
            return None
        label = alias or PurePosixPath(target.partition("#")[0] if reference.kind == "note" else target).name
        label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        prefix = "!" if reference.kind == "image" else ""
        return f"{prefix}[{label}]({replacement})"
    state = StateInline(raw, parser, {}, [])
    label_end = parser.helpers.parseLinkLabel(state, 1 if reference.kind == "image" else 0, False)
    if label_end < 0 or raw[label_end + 1:label_end + 2] != "(":
        # 引用式图片的定义可能被其他图片共享。当前只预览行内链接。
        return None
    start = label_end + 2
    while start < len(raw) and raw[start].isspace():
        start += 1
    parsed = parser.helpers.parseLinkDestination(raw, start, len(raw))
    if not parsed.ok or parser.normalizeLink(parsed.str) != reference.destination:
        return None
    new_value = f"<{replacement}>" if raw[start:start + 1] == "<" else replacement
    return raw[:start] + new_value + raw[parsed.pos:]


def prepare_preview(markdown: str, note: str, finding: Finding) -> PatchPreview | None:
    """对一条具有唯一候选的单行图片生成 diff。输入字符串保持不变。"""
    reference = finding.reference
    if finding.status == "wrong_path" and len(finding.candidates) == 1:
        candidate = finding.candidates[0]
    elif finding.status == "ok" and reference.syntax == "obsidian":
        candidate = finding.checked_path
    else:
        return None
    if candidate is None or not finding.suggested_destination or "\n" in reference.markup:
        return None
    parse_options = {"obsidian": True, "include_notes": True}
    before = list(extract_images(markdown, **parse_options))
    lines = markdown.splitlines(keepends=True)
    index = reference.line - 1
    # 重新读取的笔记可能已经被编辑。要求原引用还在对应行且只出现一次，
    # 这样不会替换同一行里的另一个例子或原有引用。
    if reference not in before or index >= len(lines) or lines[index].count(reference.markup) != 1:
        return None
    replacement = _replace_destination(reference, finding.suggested_destination)
    if replacement is None:
        return None
    lines[index] = lines[index].replace(reference.markup, replacement, 1)
    changed = "".join(lines)
    # 用第一阶段同一个解析器复核新文本。只有预期那一条 token 的地址和
    # 写法可以改变，其余图片都必须保持原来的内容与行号。
    updated = ImageReference(reference.line, replacement, finding.suggested_destination, kind=reference.kind)
    expected = [updated if image == reference else image for image in before]
    if list(extract_images(changed, **parse_options)) != expected:
        return None
    target = resolve_local_path(PurePosixPath(note), urlsplit(updated.destination))
    if target != candidate:
        return None
    diff = "\n".join(unified_diff(
        markdown.splitlines(), changed.splitlines(), f"a/{note}", f"b/{note}", lineterm="",
    ))
    return PatchPreview(note, reference.line, target, sha256(markdown.encode("utf-8")).hexdigest(), diff)


async def preview_note(repository: Path, note: str, findings: list[Finding]) -> dict[int, PatchPreview]:
    """通过只读 MCP 重读工作区，并复核被选中的候选附件。"""
    previews: dict[int, PatchPreview] = {}
    if not any(item.suggested_destination for item in findings):
        return previews
    async with filesystem_tools(repository) as tools:
        markdown = await tool_text(tools["read_text_file"], path=str(repository / note))
        for index, finding in enumerate(findings):
            patch = prepare_preview(markdown, note, finding)
            if patch is None:
                continue
            try:
                info = await tool_text(tools["get_file_info"], path=str(repository / patch.target))
            except ToolException:
                # 文件可能在诊断和预览之间被移走。此时保留原诊断，省略失效预览。
                continue
            if "isFile: true" in info.splitlines():
                previews[index] = patch
    return previews
