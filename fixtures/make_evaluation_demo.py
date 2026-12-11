"""构造可分发的脱敏评测仓库。两份 Git 提交可用固定标签复查。"""

import argparse
import os
import shutil
import subprocess
from pathlib import Path


NOTES = {
    "notes/mixed.md": """# 混合故障

![标定板](../assets/calibration.png)

![路径测试](../images/published.png "迁移后的网格")

![曝光截图](../assets/exposure-missing.png)

![网格对照](../images/grid.png)

![在线图](https://example.invalid/remote.png)

![仓库外图](../../outside.png)
""",
    "notes/syntax.md": """# 常见写法

![仓库根图](/assets/published.png)

![空格图](<../assets/相机 图.png>)

![井号图](../assets/hash%20%231.png)

![查询图](../images/published.png?raw=1#focus)

![引用式图][board]

[board]: ../old/calibration.png

```md
![代码示例图](../not-real.png)
```
""",
    "notes/git.md": """# 提交核验

![待发布标定板](../assets/live.png)

![已发布网格](../assets/published.png)

![历史缺图](../assets/lost.png)
""",
    "notes/case.md": """# 文件名大小写

![大小写图](../assets/calibcase.png)
""",
    "notes/nested/view.md": """# 嵌套笔记

![深目录正常图](../../assets/published.png)

![深目录错链图](../assets/calibration.png)
""",
    "notes/blank.md": """# 无图片笔记

只有文字与行内代码 `![演示](example.png)`。
""",
}


def build_demo(target: Path) -> Path:
    """用合成笔记和此前生成的 PNG 构造评测仓库。"""
    target.mkdir(parents=True, exist_ok=False)
    source = Path(__file__).resolve().parent / "demo"
    for name, markdown in NOTES.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")
    assets = {
        "assets/published.png": "assets/grid.png", "assets/calibration.png": "assets/calibration.png",
        "assets/grid.png": "assets/grid.png", "archive/grid.png": "archive/grid.png",
        "assets/hash #1.png": "assets/calibration.png", "assets/相机 图.png": "assets/calibration.png",
        "assets/CalibCase.PNG": "assets/calibration.png",
    }
    for name, original in assets.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / original, path)

    def git(*args: str) -> None:
        # 固定日期、作者、换行与签名选项。每次重新生成的标签指向相同提交。
        subprocess.run(
            ["git", "-C", str(target), "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
             "-c", "commit.gpgsign=false", "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", *args],
            env={**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
                 "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"},
            check=True, capture_output=True, timeout=12,
        )

    git("init", "-q")
    git("add", "-f", "assets", "archive", "notes")
    git("commit", "-qm", "Initial evaluation notes")
    git("tag", "before-attachment")
    shutil.copyfile(source / "assets/calibration.png", target / "assets/live.png")
    git("add", "-f", "assets/live.png")
    git("commit", "-qm", "Publish late attachment")
    git("tag", "after-attachment")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/runtime/evaluation-demo"))
    try:
        print(build_demo(parser.parse_args().output))
    except FileExistsError:
        parser.exit(1, "目标目录已存在，请指定一个新路径。\n")
