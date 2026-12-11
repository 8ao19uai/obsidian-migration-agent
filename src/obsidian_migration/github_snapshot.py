"""通过 GitHub 的只读接口核对某次上传，保留每条结论的文件证据。"""

import base64
import binascii
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

import httpx

from .audit import Finding, audit_note, extract_images, image_url, resolve_local_path


type Entry = Literal["file", "missing", "other"]


@dataclass(frozen=True)
class GitHubNote:
    owner: str
    repo: str
    ref: str
    path: str

    def permalink(self, sha: str) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/blob/{sha}/{quote(self.path)}"


@dataclass(frozen=True)
class UploadFinding:
    local: Finding
    target_entry: Entry | None
    remote_reference: bool | None
    candidate_entry: Entry | None
    reason: str


@dataclass(frozen=True)
class UploadReport:
    url: str
    sha: str
    images: list[UploadFinding]


def detect_open_vault(config: Path | None = None) -> Path | None:
    # Ubuntu 上 Obsidian 会在配置文件里记录打开的库。只在能唯一确定
    # 一个实际存在的库时自动使用它；多库场景由 --vault 明确选择。
    if config is None:
        config = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "obsidian/obsidian.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = data.get("vaults") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return None
    opened = {
        Path(item["path"])
        for item in entries.values()
        if isinstance(item, dict) and item.get("open") is True
        and isinstance(item.get("path"), str) and Path(item["path"]).is_absolute()
        and (Path(item["path"]) / ".obsidian").is_dir()
    }
    return next(iter(opened)) if len(opened) == 1 else None


def parse_github_note(url: str, vault: Path) -> GitHubNote:
    # URL 只用于提取仓库信息。后续请求始终发送到固定的 GitHub API，
    # 避免浏览器链接中的地址或重定向决定 Token 的发送目标。
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError("请提供 https://github.com 上的笔记文件链接。")
    parts = [unquote(item, errors="strict") for item in parsed.path.lstrip("/").split("/")]
    if (
        len(parts) < 5 or parts[2] != "blob"
        or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in (".", "..") for part in parts[:2])
    ):
        raise ValueError("请复制 GitHub 中文件页的链接，格式为 /所有者/仓库/blob/版本/笔记.md。")
    # GitHub 的分支名可以带斜杠。用本地库里实际存在的笔记路径确定
    # 分界，因此不会把 feature/photos 误当成分支 feature 加目录 photos。
    possible = []
    for index in range(4, len(parts)):
        ref, note = parts[3:index], parts[index:]
        if any(piece in ("", ".", "..") or any(ch in piece for ch in "\x00\\/") for piece in note):
            continue
        if any(not piece or "\x00" in piece or "\\" in piece for piece in ref):
            continue
        path = PurePosixPath(*note)
        local = (vault / path).resolve()
        if path.suffix.lower() == ".md" and local.is_relative_to(vault) and local.is_file():
            possible.append(GitHubNote(parts[0], parts[1], "/".join(ref), path.as_posix()))
    if len(possible) != 1:
        raise ValueError(
            "无法把链接唯一对应到本地 Markdown。请检查 --vault 是否是笔记库根目录，"
            "且上传后的路径保持一致。分支和文件夹重名时可使用固定提交的文件链接。"
        )
    return possible[0]


class GitHubSnapshot:
    def __init__(self, client: httpx.AsyncClient, note: GitHubNote):
        self.client = client
        self.prefix = f"/repos/{note.owner}/{note.repo}"
        self.trees: dict[str, dict] = {}

    async def _get(self, path: str) -> dict:
        try:
            response = await self.client.get(self.prefix + path)
        except httpx.RequestError as exc:
            raise ValueError("连接 GitHub API 失败，请检查网络后重试。") from exc
        if response.status_code == 404:
            raise ValueError("GitHub 无法读取该仓库或版本。请核对链接，私有仓库还需有只读权限的 GITHUB_TOKEN。")
        if response.status_code == 401:
            raise ValueError("GitHub 未接受当前凭证，请核对本机配置的 GITHUB_TOKEN。")
        if response.status_code in (403, 429):
            raise ValueError(f"GitHub 拒绝读取或请求达到限制（HTTP {response.status_code}）。")
        if not response.is_success:
            raise ValueError(f"GitHub 读取失败（HTTP {response.status_code}）。")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("GitHub 返回了无法核验的数据。")
        return payload

    @staticmethod
    def _sha(value: object) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError("GitHub 返回的对象 SHA 无法核验。")
        return value

    async def pin(self, ref: str) -> tuple[str, str]:
        # 一次解析分支，拿到完整提交 SHA 和根目录树 SHA。后续只查询
        # 已固定的对象，就算这时有人向该分支提交新内容也不会混读。
        data = await self._get(f"/commits/{quote(ref, safe='')}")
        return self._sha(data.get("sha")), self._sha(data.get("commit", {}).get("tree", {}).get("sha"))

    async def lookup(self, root_tree: str, path: str) -> dict | None:
        # 按实际路径逐级查 Git 树。只有完整目录清单中确实没有该名称
        # 才判缺失。权限问题、网络错误和截断结果都会单独报错。
        tree = root_tree
        parts = PurePosixPath(path).parts
        for index, name in enumerate(parts):
            if tree not in self.trees:
                result = await self._get(f"/git/trees/{tree}")
                if result.get("truncated") is not False or not isinstance(result.get("tree"), list):
                    raise ValueError("GitHub 目录清单不完整，无法确认附件是否缺失。")
                self.trees[tree] = {entry["path"]: entry for entry in result["tree"]}
            entry = self.trees[tree].get(name)
            if entry is None or index == len(parts) - 1:
                return entry
            if entry.get("type") != "tree":
                return None
            tree = self._sha(entry.get("sha"))
        return None

    @staticmethod
    def entry_type(entry: dict | None) -> Entry:
        if entry is None:
            return "missing"
        return "file" if entry.get("mode") in ("100644", "100755") and entry.get("type") == "blob" else "other"

    async def read_note(self, entry: dict) -> str:
        data = await self._get(f"/git/blobs/{self._sha(entry.get('sha'))}")
        if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            raise ValueError("GitHub 未返回可以读取的 Markdown 文件。")
        try:
            return base64.b64decode("".join(data["content"].splitlines()), validate=True).decode("utf-8-sig")
        except (binascii.Error, UnicodeError) as exc:
            raise ValueError("远端 Markdown 文件无法按 UTF-8 读取。") from exc


async def compare_github_note(
    url: str, vault: Path, *, token: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
) -> UploadReport:
    vault = vault.resolve(strict=True)
    note = parse_github_note(url, vault)
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(
        base_url="https://api.github.com", headers=headers, timeout=15, transport=transport,
        follow_redirects=False,
    ) as client:
        snapshot = GitHubSnapshot(client, note)
        sha, tree = await snapshot.pin(note.ref)
        note_entry = await snapshot.lookup(tree, note.path)
        if snapshot.entry_type(note_entry) != "file" or note_entry is None:
            raise ValueError("目标 GitHub 提交中没有该 Markdown 文件，请检查上传的目录。")
        remote_note = await snapshot.read_note(note_entry)
        # 本地与远端分别读资料，先确认远端笔记仍然包含该图片引用，
        # 再给出漏传判断。这样可以区分文件缺失和提交里改过正文。
        local_findings = await audit_note(vault, note.path, obsidian=True, include_notes=True)
        short_embeds = {
            (finding.reference.kind, finding.reference.destination): finding.checked_path
            for finding in local_findings
            if finding.status == "ok" and finding.reference.syntax == "obsidian"
            and "/" not in finding.reference.destination
        }
        remote_paths = set()
        for reference in extract_images(remote_note, obsidian=True, include_notes=True):
            target = image_url(reference)
            if target.scheme or target.netloc:
                continue
            if reference.syntax == "obsidian" and "/" not in reference.destination:
                if path := short_embeds.get((reference.kind, reference.destination)):
                    remote_paths.add((reference.kind, path))
                continue
            try:
                remote_paths.add((reference.kind, resolve_local_path(PurePosixPath(note.path), target)))
            except ValueError:
                continue

        results = []
        for finding in local_findings:
            path = finding.checked_path
            if path is None or finding.status in ("unverified", "ambiguous"):
                results.append(UploadFinding(finding, None, None, None, finding.reason))
                continue
            entry = snapshot.entry_type(await snapshot.lookup(tree, path))
            referenced = (finding.reference.kind, path) in remote_paths
            candidate_entry = None
            if finding.status == "wrong_path":
                candidate = finding.candidates[0]
                candidate_entry = snapshot.entry_type(await snapshot.lookup(tree, candidate))

            if not referenced:
                reason = "远端笔记未保留指向这个路径的引用。"
            elif entry == "file":
                reason = "目标提交包含该目标文件。"
            elif entry == "other":
                reason = "目标提交中的同路径条目不是普通文件。"
            elif finding.status == "ok":
                reason = "本地文件存在，但目标提交中缺少该附件或目标笔记。"
            elif candidate_entry == "file":
                reason = "引用地址写错，正确候选已在目标提交中。"
            elif candidate_entry == "missing":
                reason = "引用地址写错，本地找到的候选也还未进入目标提交。"
            elif candidate_entry == "other":
                reason = "引用地址写错，候选路径在远端不是普通文件。"
            else:
                reason = "本地扫描和目标提交均未找到该附件。"
            results.append(UploadFinding(finding, entry, referenced, candidate_entry, reason))
    return UploadReport(note.permalink(sha), sha, results)
