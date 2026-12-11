"""覆盖解析规则，并用实际本地 MCP 验证首版诊断。"""

import asyncio
import subprocess
import sys
from pathlib import Path

from obsidian_migration.audit import audit_note, extract_images
from obsidian_migration.preview import preview_note


# 从测试文件的位置找到样例，避免依赖启动 pytest 时的当前目录。
DEMO = Path(__file__).resolve().parents[1] / "fixtures" / "demo"


def test_image_line_numbers_and_code_examples():
    # 这个测试直接传字符串给解析器。正文里的两张图应被识别，
    # 行内代码和围栏代码块里的语法示例应被跳过。
    markdown = (
        "同一段落的第一行\n"
        "第二行含图片 ![甲](../a.png) 和 `![代码](ignore.png)`\n\n"
        "```md\n![代码块](ignore.png)\n```\n\n"
        "> 引用中的图片 ![乙][asset]\n\n"
        "[asset]: <../相机 图.png>\n"
    )

    # 图片标记来自源文本，解析后的 destination 仍遵循 Markdown 的编码规则。
    first, second = extract_images(markdown)
    assert (first.line, first.markup, first.destination) == (2, "![甲](../a.png)", "../a.png")
    assert second.line == 8
    assert second.markup == "![乙][asset]"
    assert second.destination.endswith("%20%E5%9B%BE.png")


def test_demo_audit_via_local_mcp():
    # 这次读取真实样例。asyncio.run 让同步测试等待异步诊断结束。
    # 最后的字节对比用于确认诊断过程不会改写样例笔记。
    note = DEMO / "notes" / "demo.md"
    original = note.read_bytes()
    findings = asyncio.run(audit_note(DEMO, "notes/demo.md"))
    assert [(item.reference.line, item.status) for item in findings] == [
        (7, "ok"), (11, "wrong_path"), (15, "missing"), (19, "ambiguous"),
    ]
    _, bad_path, missing, uncertain = findings
    assert bad_path.checked_path == "images/calibration.png"
    assert bad_path.candidates == ("assets/calibration.png",)
    assert bad_path.suggested_destination == "../assets/calibration.png"
    assert not missing.candidates
    assert uncertain.candidates == ("archive/grid.png", "assets/grid.png")
    assert uncertain.suggested_destination is None
    assert note.read_bytes() == original


def test_url_decoding_and_local_scope(tmp_path):
    # tmp_path 由 pytest 为当前测试提供。测试可以在里面自由建文件，
    # 因而不必改变项目里已经准备好的审核样例。
    (tmp_path / "notes").mkdir()
    (tmp_path / "assets").mkdir()
    # 图片内容复用有效 PNG。包含空格和井号的实际文件名用于验证 URL 解析。
    (tmp_path / "assets" / "图 #1.png").write_bytes((DEMO / "assets" / "calibration.png").read_bytes())
    (tmp_path / "notes" / "note.md").write_text(
        "![根路径](/assets/%E5%9B%BE%20%231.png)\n"
        "![错目录](../other/%E5%9B%BE%20%231.png?raw=1#preview)\n"
        "![外链](https://example.test/photo.png)\n"
        "![仓库外](../../photo.png)\n",
        encoding="utf-8",
    )

    exact, bad_path, remote, outside = asyncio.run(audit_note(tmp_path, "notes/note.md"))
    assert exact.status == "ok"
    assert exact.checked_path == "assets/图 #1.png"
    assert bad_path.suggested_destination == "../assets/%E5%9B%BE%20%231.png?raw=1#preview"
    assert remote.status == "skipped"
    assert outside.status == "skipped"


def test_filename_case_candidates_and_verified_preview(tmp_path):
    # 复用合成 PNG，使测试真的经过 Filesystem MCP 的文件核验。
    png = (DEMO / "assets" / "calibration.png").read_bytes()
    for relative in ("assets/CalibCase.PNG", "assets/Grid.PNG", "archive/grid.png"):
        image = tmp_path / relative
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(png)
    (tmp_path / "notes").mkdir()
    note = tmp_path / "notes" / "case.md"
    note.write_text(
        '![大小写图](../assets/calibcase.png "保留标题")\n'
        '![多个变体](../images/gRiD.pNg)\n'
        '![已正确](../assets/Grid.PNG)\n'
        '![目录错](../images/grid.png)\n',
        encoding="utf-8",
    )
    original = note.read_bytes()

    async def verify():
        findings = await audit_note(tmp_path, "notes/case.md")
        return findings, await preview_note(tmp_path, "notes/case.md", findings)

    (unique, ambiguous, exact, same_name), previews = asyncio.run(verify())
    assert unique.status == "wrong_path"
    assert unique.checked_path == "assets/calibcase.png"
    assert unique.suggested_destination == "../assets/CalibCase.PNG"
    assert "大小写" in unique.reason
    assert ambiguous.status == "ambiguous"
    assert ambiguous.candidates == ("archive/grid.png", "assets/Grid.PNG")
    assert exact.status == "ok"
    assert same_name.candidates == ("archive/grid.png",)
    assert set(previews) == {0, 3}
    assert '+![大小写图](../assets/CalibCase.PNG "保留标题")' in previews[0].diff
    assert note.read_bytes() == original


def test_cli_reports_missing_note():
    # MCP 的读取异常会沿 CLI 返回失败，而不是打印「共检查 0 条」。
    result = subprocess.run(
        [sys.executable, "-m", "obsidian_migration", "audit",
         "--repo", str(DEMO), "--note", "notes/nonexistent.md"],
        check=False, capture_output=True, text=True, timeout=15,
    )
    # 退出码可以被脚本读取，stderr 是用户看到的具体错误。
    assert result.returncode == 1
    assert "诊断失败" in result.stderr
    assert "nonexistent.md" in result.stderr
