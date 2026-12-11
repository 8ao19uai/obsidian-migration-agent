"""验证固定 GitHub 提交与本地 Obsidian 文件的对照。"""

import asyncio
import json
from base64 import b64encode
from pathlib import Path

import httpx
import pytest

from obsidian_migration.audit import audit_note, extract_images
from obsidian_migration.github_snapshot import compare_github_note, detect_open_vault, parse_github_note
from obsidian_migration.preview import preview_note


COMMIT, ROOT, NOTES, ASSETS, BLOB = [digit * 40 for digit in "12345"]


def _entry(name: str, sha: str = BLOB, *, directory: bool = False) -> dict:
    return {"path": name, "sha": sha, "mode": "040000" if directory else "100644",
            "type": "tree" if directory else "blob"}


def test_wiki_parser_ignores_code_samples_and_preserves_ordinary_images():
    source = '![普通](../assets/a.png)\n![[assets/中文图.png|300]]\n\n'
    source += '```md\n![[assets/示例.png]]\n```\n\n`![[assets/示例2.png]]`\n'
    refs = list(extract_images(source, obsidian=True))
    assert [(r.line, r.destination, r.syntax) for r in refs] == [
        (1, "../assets/a.png", "markdown"), (2, "assets/中文图.png", "obsidian"),
    ]
    assert len(list(extract_images(source))) == 1


def test_vault_sample_checks_six_references_and_verifies_four_previews():
    root = Path(__file__).resolve().parents[1] / "fixtures/obsidian-vault"
    note = "迁移诊断样例/notes/迁移案例.md"
    original = (root / note).read_bytes()

    async def check():
        findings = await audit_note(root, note, obsidian=True, include_notes=True)
        return findings, await preview_note(root, note, findings)

    findings, patches = asyncio.run(check())
    assert [(item.reference.line, item.reference.kind, item.status) for item in findings] == [
        (7, "image", "ok"), (11, "image", "wrong_path"), (15, "image", "ok"),
        (19, "note", "ok"), (23, "note", "ok"), (27, "note", "wrong_path"),
    ]
    assert {patch.line for patch in patches.values()} == {11, 15, 19, 27}
    assert "+[查看操作说明](%E6%93%8D%E4%BD%9C%E8%AF%B4%E6%98%8E.md)" in patches[3].diff
    assert (root / note).read_bytes() == original


def test_wiki_note_alias_fragment_and_code():
    source = "[[folder/目标#标题|别名]]\n[本地](folder/目标.md)\n`[[跳过]]`\n![[嵌入笔记]]"
    refs = list(extract_images(source, obsidian=True, include_notes=True))
    assert [(r.line, r.destination, r.kind, r.syntax) for r in refs] == [
        (1, "folder/目标#标题", "note", "obsidian"),
        (2, "folder/%E7%9B%AE%E6%A0%87.md", "note", "markdown"),
    ]


def test_url_mapping_uses_local_path_and_supports_branch_slashes(tmp_path):
    note = tmp_path / "notes/中文 笔记.md"
    note.parent.mkdir()
    note.touch()
    match = parse_github_note(
        "https://github.com/example/vault/blob/feature/photos/notes/%E4%B8%AD%E6%96%87%20%E7%AC%94%E8%AE%B0.md",
        tmp_path,
    )
    assert (match.ref, match.path) == ("feature/photos", "notes/中文 笔记.md")
    with pytest.raises(ValueError, match="github.com"):
        parse_github_note("https://github.com@example.test/example/vault/blob/main/notes/index.md", tmp_path)


def test_only_a_unique_open_vault_can_be_selected_automatically(tmp_path):
    config = tmp_path / "obsidian.json"
    vaults = [tmp_path / name for name in ("笔记库", "第二个库")]
    for vault in vaults:
        (vault / ".obsidian").mkdir(parents=True)
    entries = {str(i): {"path": str(vault), "open": i == 0} for i, vault in enumerate(vaults)}
    config.write_text(json.dumps({"vaults": entries}), encoding="utf-8")
    assert detect_open_vault(config) == vaults[0]
    entries["1"]["open"] = True
    config.write_text(json.dumps({"vaults": entries}), encoding="utf-8")
    assert detect_open_vault(config) is None


def test_upload_comparison_distinguishes_missing_file_and_broken_path(tmp_path):
    note = tmp_path / "notes/demo.md"
    note.parent.mkdir()
    assets = tmp_path / "assets"
    assets.mkdir()
    source = Path(__file__).resolve().parents[1] / "fixtures/demo/assets/calibration.png"
    for name in ("present.png", "漏图.png", "removed.png"):
        (assets / name).write_bytes(source.read_bytes())
    text = (
        "![正常](../assets/present.png)\n"
        "![路径错](../images/present.png)\n"
        "![[assets/漏图.png|300]]\n"
        "![引用已变化](../assets/removed.png)\n"
    )
    note.write_text(text, encoding="utf-8")
    # 远端保存了同一本笔记的旧版本，漏了 Wiki 图片，且删掉第 4 个引用。
    remote_markdown = "\n".join(text.splitlines()[:3])
    paths = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == "Bearer mock-token"
        path = request.url.path.removeprefix("/repos/example/vault")
        paths.append(path)
        responses = {
            "/commits/feature/photos": {"sha": COMMIT, "commit": {"tree": {"sha": ROOT}}},
            f"/git/trees/{ROOT}": {"truncated": False, "tree": [
                _entry("notes", NOTES, directory=True), _entry("assets", ASSETS, directory=True),
            ]},
            f"/git/trees/{NOTES}": {"truncated": False, "tree": [_entry("demo.md")]},
            f"/git/trees/{ASSETS}": {"truncated": False, "tree": [_entry("present.png")]},
            f"/git/blobs/{BLOB}": {"encoding": "base64", "content": b64encode(remote_markdown.encode()).decode()},
        }
        return httpx.Response(200, json=responses[path])

    report = asyncio.run(compare_github_note(
        "https://github.com/example/vault/blob/feature/photos/notes/demo.md", tmp_path,
        token="mock-token", transport=httpx.MockTransport(handle),
    ))
    assert report.sha == COMMIT and f"/blob/{COMMIT}/" in report.url
    assert [(item.target_entry, item.remote_reference, item.candidate_entry) for item in report.images] == [
        ("file", True, None), ("missing", True, "file"),
        ("missing", True, None), ("missing", False, None),
    ]
    assert "地址写错" in report.images[1].reason
    assert "缺少该附件" in report.images[2].reason
    assert "未保留" in report.images[3].reason
    assert paths.count(f"/git/trees/{ASSETS}") == 1
    assert note.read_text(encoding="utf-8") == text


def test_remote_note_links_share_exact_github_tree_evidence(tmp_path):
    (tmp_path / "notes").mkdir()
    text = "[[notes/操作说明|别名]]\n[错目录](../docs/操作说明.md)\n"
    (tmp_path / "notes/demo.md").write_text(text, encoding="utf-8")
    (tmp_path / "notes/操作说明.md").touch()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        payloads = {
            "/commits/main": {"sha": COMMIT, "commit": {"tree": {"sha": ROOT}}},
            f"/git/trees/{ROOT}": {"truncated": False, "tree": [_entry("notes", NOTES, directory=True)]},
            f"/git/trees/{NOTES}": {"truncated": False, "tree": [_entry("demo.md"), _entry("操作说明.md")]},
            f"/git/blobs/{BLOB}": {"encoding": "base64", "content": b64encode(text.encode()).decode()},
        }
        return httpx.Response(200, json=payloads[request.url.path.removeprefix("/repos/example/vault")])

    report = asyncio.run(compare_github_note(
        "https://github.com/example/vault/blob/main/notes/demo.md", tmp_path,
        transport=httpx.MockTransport(handle),
    ))
    assert [item.local.reference.kind for item in report.images] == ["note", "note"]
    assert [(item.target_entry, item.remote_reference, item.candidate_entry) for item in report.images] == [
        ("file", True, None), ("missing", True, "file"),
    ]


@pytest.mark.parametrize(("status", "body", "word"), [
    (404, {}, "GITHUB_TOKEN"),
    (200, {"truncated": True, "tree": []}, "目录清单不完整"),
])
def test_permission_or_tree_errors_cannot_be_reported_as_missing(tmp_path, status, body, word):
    (tmp_path / "demo.md").write_text("![图](photo.png)\n", encoding="utf-8")

    def handle(request: httpx.Request) -> httpx.Response:
        if "/commits/" in request.url.path:
            return httpx.Response(200, json={"sha": COMMIT, "commit": {"tree": {"sha": ROOT}}})
        return httpx.Response(status, json=body)

    with pytest.raises(ValueError, match=word):
        asyncio.run(compare_github_note(
            "https://github.com/example/vault/blob/main/demo.md", tmp_path,
            transport=httpx.MockTransport(handle),
        ))
