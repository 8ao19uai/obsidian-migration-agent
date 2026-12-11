"""从 Markdown 图片引用和 MCP 返回的仓库文件中生成可核对的诊断。"""

import json
import posixpath
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import SplitResult, quote, unquote, urlsplit, urlunsplit

from langchain_core.tools import ToolException
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline, image, link

from .filesystem import filesystem_tools, tool_text


# Literal 列出了报告允许出现的状态。missing 表示在扫描范围没找到同名文件。
# skipped 表示当前引用不在本地检查范围内，unverified 表示尝试检查但证据不全。
type Status = Literal["ok", "wrong_path", "missing", "ambiguous", "skipped", "unverified"]
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".avif", ".ico"}


# dataclass 根据字段生成构造方法。frozen=True 让诊断中保存的引用不能被
# 后续步骤误改。例如 line=3、markup="![标定板](../assets/calibration.png)"。
@dataclass(frozen=True)
class ImageReference:
    line: int
    markup: str
    # 解析器提取的图片地址。它不包含 ![...]，并可能已经把空格编码成 %20。
    destination: str
    syntax: Literal["markdown", "obsidian"] = "markdown"
    kind: Literal["image", "note"] = "image"


@dataclass(frozen=True)
class Finding:
    # 把原文和判断保存在同一个对象中，终端或 Agent 可以一起拿到它们。
    reference: ImageReference
    status: Status
    reason: str
    # str | None 表示字符串或没有值。外链等未检查的地址没有仓库相对路径。
    checked_path: str | None = None
    # 候选用元组保存，可包含零个、一个或多个同名文件。
    candidates: tuple[str, ...] = ()
    suggested_destination: str | None = None


def _image_with_source(state: StateInline, silent: bool) -> bool:
    """沿用 Markdown-it 的图片规则，并给图片 token 记录源文本。"""
    # state.pos 是解析器当前读到的字符索引。原规则识别成功后会把它移到
    # 图片标记的末尾。silent=True 是解析器的试探模式，此时不记录 token。
    start = state.pos
    matched = image(state, silent)
    if matched and not silent:
        # Markdown-it 只给外层段落标行号。这个规则可以拿到图片的起止
        # 字符位置，数出它在段落里前面有几次换行，多行段落也能定位。
        token = state.tokens[-1]
        token.meta["line_offset"] = state.src.count("\n", 0, start)
        token.meta["markup"] = state.src[start:state.pos]
    return matched


def _note_link(state: StateInline, silent: bool) -> bool:
    start, index = state.pos, len(state.tokens)
    matched = link(state, silent)
    if matched and not silent:
        token = state.tokens[index]
        try:
            target_path = urlsplit(token.attrs["href"]).path
        except ValueError:
            return matched
        if target_path.lower().endswith(".md"):
            token.meta["line_offset"] = state.src.count("\n", 0, start)
            token.meta["markup"] = state.src[start:state.pos]
    return matched


def _obsidian_reference(state: StateInline, silent: bool, *, include_notes: bool) -> bool:
    # 将 Wiki 语法加到 Markdown-it 的行内规则，代码和转义仍由解析器处理。
    start = state.pos
    embedded = state.src.startswith("![[", start)
    if not embedded and not (include_notes and state.src.startswith("[[", start)):
        return False
    if not embedded and start > 0 and state.src[start - 1] == "!":
        return False
    content_start = start + (3 if embedded else 2)
    end = state.src.find("]]", content_start, state.posMax)
    if end < 0:
        return False
    target = state.src[content_start:end].partition("|")[0].strip()
    suffix = PurePosixPath(target if embedded else target.partition("#")[0]).suffix.lower()
    if not target or "\n" in target or (embedded and suffix not in IMAGE_SUFFIXES):
        return False
    if not embedded and suffix not in ("", ".md"):
        return False
    if not silent:
        token = state.push("obsidian_image" if embedded else "obsidian_note", "", 0)
        token.attrs["src"] = target
        token.meta["line_offset"] = state.src.count("\n", 0, start)
        token.meta["markup"] = state.src[start:end + 2]
    state.pos = end + 2
    return True


def extract_images(
    markdown: str, *, obsidian: bool = False, include_notes: bool = False,
) -> Iterator[ImageReference]:
    """提取 Markdown 认可的图片语法。代码块和行内代码由解析器识别。"""
    parser = MarkdownIt("commonmark")
    # token 是解析器给某段文本的结构化标签。只替换图片这一条规则，其余
    # Markdown 语法仍由库处理。比如代码块里演示的图片标记不会变成图片 token。
    parser.inline.ruler.at("image", _image_with_source)
    if include_notes:
        parser.inline.ruler.at("link", _note_link)
    if obsidian:
        parser.inline.ruler.before("link", "obsidian_reference", lambda state, silent:
                                  _obsidian_reference(state, silent, include_notes=include_notes))
    for block in parser.parse(markdown):
        if block.type == "inline" and block.map is not None:
            for token in block.children or []:
                if "markup" in token.meta and token.type in ("image", "obsidian_image", "obsidian_note", "link_open"):
                    # block.map 使用 0 基行号，报告使用编辑器里常见的 1 基行号。
                    # yield 每次交出一条引用。调用方可以用 list(...) 收集所有结果。
                    yield ImageReference(
                        line=block.map[0] + token.meta["line_offset"] + 1,
                        markup=token.meta["markup"],
                        destination=token.attrs["href" if token.type == "link_open" else "src"],
                        syntax="obsidian" if token.type.startswith("obsidian_") else "markdown",
                        kind="note" if token.type in ("obsidian_note", "link_open") else "image",
                    )


def _listed_paths(entries: list[dict], parent: str = "") -> Iterator[str]:
    """将 MCP 的嵌套目录树展开成仓库相对文件路径。"""
    for entry in entries:
        # 遇到目录就递归处理子项，并传入目前的路径。例如先进入 assets，
        # 再取 calibration.png，最后交出的就是 assets/calibration.png。
        name = posixpath.join(parent, entry["name"])
        if entry["type"] == "directory":
            yield from _listed_paths(entry["children"], name)
        else:
            yield name


def resolve_local_path(note: PurePosixPath, url: SplitResult) -> str:
    # 先拆 URL，再将路径部分解码一次。这样 %23 是文件名中的井号，
    # 普通 # 后的片段则保留在 URL 上，两者不会混淆。
    path = unquote(url.path, errors="strict")
    if not path or "\x00" in path or "\\" in path:
        raise ValueError("引用地址为空或使用了当前阶段未支持的路径写法。")
    # GitHub 仓库内，/ 从仓库根目录起算，普通相对路径从笔记所在目录起算。
    base = path.lstrip("/") if path.startswith("/") else posixpath.join(note.parent, path)
    # notes/demo.md 里的 ../assets/calibration.png 会先拼成
    # notes/../assets/calibration.png。normpath 折叠其中的 ..，得到 assets 下的路径。
    # 这里处理的是字符串，路径能否访问仍由 MCP 核验。
    checked = posixpath.normpath(base)
    if checked in (".", "..") or checked.startswith("../"):
        raise ValueError("解析后未指向仓库内的文件。")
    return checked


def image_url(reference: ImageReference) -> SplitResult:
    if reference.syntax == "obsidian":
        # Obsidian 库内路径的空格和井号属于文件名。先编码，再交给通用
        # 路径解析。带目录的嵌入从库根开始，./ 与 ../ 从笔记目录开始。
        target = reference.destination
        fragment = ""
        if reference.kind == "note":
            target, _, fragment = target.partition("#")
            if target and not target.lower().endswith(".md"):
                target += ".md"
        if not target:
            return urlsplit("")
        if not target.startswith(("./", "../")):
            target = "/" + target.lstrip("/")
        return urlsplit(urlunsplit(("", "", quote(target, safe="/"), "", quote(fragment))))
    return urlsplit(reference.destination)


def relative_destination(note: PurePosixPath, candidate: str, url: SplitResult) -> str:
    relative = posixpath.relpath(candidate, note.parent.as_posix())
    return urlunsplit(("", "", quote(relative, safe="/"), url.query, url.fragment))


async def audit_note(repository: Path, note_path: str, *, obsidian: bool = False, include_notes: bool = False) -> list[Finding]:
    """用 Filesystem MCP 读取一份笔记，诊断其中的 Markdown 图片引用。"""
    # repository 是本机上的真实目录。note_path 是目录里面的 Markdown 路径。
    # 先验证输入，再启动工具，避免把未检查的地址直接交给文件服务。
    repository = repository.resolve(strict=True)
    if not repository.is_dir():
        raise ValueError("需要提供一个仓库目录。")
    note = PurePosixPath(note_path)
    if note.is_absolute() or ".." in note.parts or note.suffix.lower() != ".md":
        raise ValueError("请提供仓库内的 Markdown 相对路径，例如 notes/demo.md。")

    async with filesystem_tools(repository) as tools:
        # await 等待读工具返回文件内容。这个阶段按 UTF-8 处理，遇到疑似
        # 解码失败的内容先报错，免得乱码中的路径被当成真的缺图。
        markdown = await tool_text(tools["read_text_file"], path=str(repository / note))
        if "\x00" in markdown or "\ufffd" in markdown:
            raise ValueError("笔记含空字符或解码替换字符，请先核对文件编码，本阶段使用 UTF-8。")
        references = list(extract_images(markdown, obsidian=obsidian, include_notes=include_notes))
        if not references:
            return []

        # 扫描一次目录树，再按文件名分组。文件名只用于找候选，判断
        # 原路径是否正确时需要匹配完整路径。忽略依赖和应用元数据目录。
        tree = await tool_text(
            tools["directory_tree"],
            path=str(repository),
            excludePatterns=[".git", ".obsidian", ".venv", "node_modules"],
        )
        # 集合 paths 用来问「这个完整路径是不是目录树中的条目」。
        # names 保存按原拼写查找的索引。folded_names 保存按 casefold()
        # 查找的索引，例如 CalibCase.PNG 和 calibcase.png 会得到同一个键。
        # 两张索引都保存实际路径，以便预览采用仓库中的精确拼写。
        paths = set(_listed_paths(json.loads(tree)))
        names: dict[str, list[str]] = defaultdict(list)
        folded_names: dict[str, list[str]] = defaultdict(list)
        for path in sorted(paths):
            name = posixpath.basename(path)
            names[name].append(path)
            folded_names[name.casefold()].append(path)

        # 目录树只提供条目。这里记录逐项核验的结果，True 是文件，
        # False 是非文件，None 是工具检查失败。同一轮里相同路径只查一次。
        confirmed: dict[str, bool | None] = {}

        async def verify_file(path: str) -> bool | None:
            """对目录树条目再做一次 MCP 文件检查，复用重名条目的结果。"""
            if path not in confirmed:
                try:
                    info = await tool_text(tools["get_file_info"], path=str(repository / path))
                except ToolException:
                    # 例如扫描后文件被移走，或条目是指向仓库外的符号链接。
                    # 无法核验的条目要显式保留，不能当成已找到的候选。
                    confirmed[path] = None
                else:
                    # get_file_info 返回多行文本。只读 isFile 这一项即可，
                    # 因为本阶段只核对文件是否存在，不需要读图片二进制数据。
                    confirmed[path] = "isFile: true" in info.splitlines()
            return confirmed[path]

        findings: list[Finding] = []
        for reference in references:
            try:
                # urlsplit 分开协议、主机、路径、查询参数和片段。判断
                # 这是本地地址后，才会将它换算成仓库中的文件路径。
                url = image_url(reference)
                if url.scheme or url.netloc:
                    findings.append(Finding(reference, "skipped", "网络或其他协议地址，跳过本地诊断。"))
                    continue
                checked = resolve_local_path(note, url)
            except ValueError as exc:
                findings.append(Finding(reference, "skipped", str(exc)))
                continue

            bare_embed = reference.syntax == "obsidian" and "/" not in reference.destination
            if not bare_embed and checked in paths and await verify_file(checked) is True:
                portable = relative_destination(note, checked, url) if reference.syntax == "obsidian" else None
                findings.append(Finding(reference, "ok", "原路径指向存在的文件。", checked, suggested_destination=portable))
                continue

            # 原地址必须按完整拼写通过上面的检查。出现断链时，先按原
            # 文件名找候选；没有原拼写时再查大小写变体。这样能保留
            # 原有的同名候选规则，也避免多个大小写变体时擅自选图。
            name = posixpath.basename(checked)
            exact_names = names.get(name, [])
            matches = exact_names or folded_names.get(name.casefold(), [])
            candidates: list[str] = []
            unverified = False
            for path in matches:
                found = await verify_file(path)
                if found is True:
                    candidates.append(path)
                if found is None:
                    unverified = True

            # 「没找到」需要扫描结果支持。只要某个同名条目查不清，
            # 就先报告 unverified，保留能确认的候选，等证据齐全再建议改法。
            if unverified:
                findings.append(Finding(
                    reference, "unverified", "部分同名条目无法核验。", checked, tuple(candidates),
                ))
            elif not candidates:
                findings.append(Finding(reference, "missing", "在已扫描目录中未找到同名文件。", checked))
            elif len(candidates) > 1:
                findings.append(Finding(
                    reference, "ambiguous", "存在多个同名文件，需要确认目标。", checked, tuple(candidates),
                ))
            elif bare_embed and exact_names:
                # 只有唯一同名文件时，才能用库中的真实路径核验短嵌入。
                # 有多个候选就留给用户确认。
                candidate = candidates[0]
                findings.append(Finding(reference, "ok", "库中只有一个同名文件。", candidate,
                                        suggested_destination=relative_destination(note, candidate, url)))
            else:
                # 从笔记目录算出新路径，再做 URL 编码。查询参数和片段沿用
                # 原引用，空格等字符在建议里会得到正确的百分号编码。
                suggestion = relative_destination(note, candidates[0], url)
                reason = "原路径失效，找到唯一同名文件。"
                if posixpath.basename(candidates[0]) != name:
                    reason = "原路径失效，找到唯一文件名大小写不同的候选。"
                findings.append(Finding(
                    reference, "wrong_path", reason,
                    checked, tuple(candidates), suggestion,
                ))
        # 报告顺序沿用笔记里的引用顺序，方便根据行号回去核对。
        return findings
