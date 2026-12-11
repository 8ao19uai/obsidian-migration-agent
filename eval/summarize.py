"""从实际 JSONL 生成 Markdown 摘要。各维度分别使用适用的评测轮数。"""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import median

from .run import DIMENSIONS


LABELS = {"selection": "引用选择", "diagnosis": "诊断分类", "git": "提交证据",
          "citation": "官方引用", "preview": "预览"}
METHODS = {"rules": "规则基线", "agent": "完整 Agent"}


def summarize(path: Path) -> str:
    grouped = defaultdict(list)
    seen = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        key = (row["method"], row["case_id"])
        if key in seen:
            raise ValueError(f"重复记录 {key}")
        seen.add(key)
        grouped[row["method"]].append(row)
    columns = [LABELS[key] for key in DIMENSIONS]
    header = ["方法", "题目通过", *columns, "每轮耗时中位数"]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * len(header)) + " |"]
    for method, rows in sorted(grouped.items(), reverse=True):
        turns = [turn for row in rows for turn in row["turns"]]
        counts = []
        for key in DIMENSIONS:
            results = [turn["checks"][key] for turn in turns if turn["checks"][key] is not None]
            counts.append(f"{sum(results)}/{len(results)}" if results else "—")
        values = [METHODS[method], f'{sum(row["passed"] for row in rows)}/{len(rows)}',
                  *counts, f'{median(turn["seconds"] for turn in turns):.3f} s']
        lines.append("| " + " | ".join(values) + " |")
    for method, rows in sorted(grouped.items(), reverse=True):
        # 保留失败题号和维度，便于按题号回到实际报告、预览和轨迹。
        failures = []
        for row in sorted(rows, key=lambda item: item["case_id"]):
            checks = {key for turn in row["turns"] for key, ok in turn["checks"].items() if ok is False}
            if checks:
                failures.append(f'{row["case_id"]}（{"、".join(LABELS[key] for key in DIMENSIONS if key in checks)}）')
        lines.extend(("", f'{METHODS[method]}未通过题目 {"，".join(failures) or "无"}。'))
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    print(summarize(parser.parse_args().results))
