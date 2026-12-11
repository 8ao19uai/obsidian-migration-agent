"""生成第二阶段用的本地 Git 步骤样例。"""

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path


def make_demo(target: Path, *, with_rag_case: bool = False, with_memory_case: bool = False) -> Path:
    """建立具有本地附件与提交差异的样例仓库。"""
    # target 由 --output 指定。先转为绝对路径，已有目录和链接都保留，
    # 方便你审核之前生成的样例或用新路径复现。
    target = target.absolute()
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"样例目录已存在，请使用现有样例或指定新目录 · {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    images = Path(__file__).resolve().parent / "demo" / "assets"

    # 先在临时目录准备提交。中途失败不会留下半成品或覆盖用户的仓库。
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        repo = Path(temp) / "repo"
        (repo / "notes").mkdir(parents=True)
        (repo / "assets").mkdir()

        def git(*args: str) -> None:
            # -C 只在这个临时样例仓库里运行 Git，-c 给这一条命令设置
            # Git 选项。check=True 让失败尽早抛出异常。
            subprocess.run(
                ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                check=True, timeout=10,
            )

        # 笔记提前引用两张图，但提交前只复制 published.png。
        # Git 提交保存暂存区的内容，因此初次提交缺一张图。
        (repo / "notes" / "demo.md").write_text(
            "# Git 迁移样例\n\n"
            "![标定板](../assets/calibration.png)\n\n"
            "![已发布网格](../assets/published.png)\n"
            + ('\n![路径测试](../images/published.png "迁移后的网格")\n' if with_rag_case else ""),
            encoding="utf-8",
        )
        shutil.copyfile(images / "grid.png", repo / "assets" / "published.png")
        git("init", "-q")
        git("add", "notes/demo.md", "assets/published.png")
        git("-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Add note and published image")
        # 这张图只进入工作区，HEAD 的笔记却已引用它。
        shutil.copyfile(images / "calibration.png", repo / "assets" / "calibration.png")
        if with_memory_case:
            # 两个标签指向不同的提交。审阅者可以直接切换 ref 来复现，
            # 无需修改样例文件或签入额外提交。
            git("tag", "before-attachment")
            git("add", "assets/calibration.png")
            git("-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Publish the calibration image")
            git("tag", "after-attachment")
        # 样例全部准备好之后才移动到要交付的目录。
        repo.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/runtime/git-demo"))
    parser.add_argument("--with-rag-case", action="store_true", help="加一条有唯一正确候选的图片引用")
    parser.add_argument("--with-memory-case", action="store_true", help="创建发图前与发图后的两个提交标签")
    try:
        args = parser.parse_args()
        print(make_demo(args.output, with_rag_case=args.with_rag_case, with_memory_case=args.with_memory_case))
    except FileExistsError as error:
        parser.exit(1, f"{error}\n")
