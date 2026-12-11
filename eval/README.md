# 评测怎么复现

题库有 30 题、33 轮，覆盖本地路径、Markdown 写法、自然语言选图、Git 快照、官方资料和多轮追问。输入来自 [cases.json](cases.json)。评测启动时通过 [样例生成脚本](../fixtures/make_evaluation_demo.py) 建立临时 Git 仓库，两个标签各自指向固定的提交。

## 两种做法

- **规则基线**按行号、图片说明和文件名选择引用，对几个常见指代使用上轮结果。官方文档根据固定关键词选择。文件和提交证据来自与 Agent 共用的 Filesystem MCP、Git MCP 和路径判断代码。
- **完整 Agent**通过 FastAPI 创建独立的 SQLite 会话，用 DeepSeek 选择工具和相关图片。官方资料从 DashScope 与 Milvus Lite 索引检索，连续问题使用同一会话。每题运行当中会保留本轮调用轨迹。

两种做法使用相同的题目、Git 快照、官方资料和预览器。Agent 的完整对照依赖项目已有的 DeepSeek 与 DashScope 配置。规则基线可以离线运行。

## 判分与产物

每题包含一个或多个 `turns`。每条 `images` 是四项数组，依次表示笔记行号、本地状态、提交中目标的状态和预览里的目标文件。空列表表示这一问不应报告图片。预期片段编号放在 `cite`，其中任意一个命中即通过官方引用检查。没有预期片段的题不计入该维度。

报告分别检查引用行号、诊断状态、目标 SHA 与附件状态、官方文档编号和预览目标。一题的每一轮、每个适用维度都通过，才计为整题通过。逐轮耗时是本机实测，包括模型、检索和本地工具等待。只用于理解这次运行。

| 文件 | 内容 |
| --- | --- |
| [pre-fix.jsonl](results/pre-fix.jsonl) | 修复前完整运行，60 条方法与题目组合 |
| [post-fix.jsonl](results/post-fix.jsonl) | 修复后用相同题库重新运行 |
| [diagnostic-rerun.jsonl](results/diagnostic-rerun.jsonl) | 低并发复查服务错误，保留上游状态码 |
| [casefix-rerun.jsonl](results/casefix-rerun.jsonl) | 修复文件名大小写后，用同一题库重新完整运行 |
| [delivery-focused.jsonl](results/delivery-focused.jsonl) | 交付前的六题定向回归 |
| [delivery-full.jsonl](results/delivery-full.jsonl) | 首次交付全量复跑，发现 E16 未提交结构化报告 |
| [delivery-final.jsonl](results/delivery-final.jsonl) | 最终交付版全量结果 |
| [评测报告](results/REPORT.md) | 初测、复跑和失败定位，带可核对的统计 |

JSONL 每条记录提供题号、轮次、耗时、各维度通过状态及实际结构化报告。结果还保存题库哈希、应用代码哈希和运行模型，便于区分版本。

## 运行

在项目根目录运行。输出文件使用新路径，便于保留原始结果。

```bash
uv run --locked python -m eval.run --output eval/results/review.jsonl --concurrency 4
uv run --locked python -m eval.summarize eval/results/review.jsonl
```

只复跑一题时可以加 `--case E25`。只跑规则基线时加 `--method rules`。
