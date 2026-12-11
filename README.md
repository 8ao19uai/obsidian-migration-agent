# Obsidian 笔记迁移诊断 Agent

这个本地 Agent 帮你排查 Obsidian 笔记迁到 GitHub 后打不开的图片和笔记链接。报告包含原始引用、目标 Git 提交中的文件证据、官方文档依据和只读修改预览。

## 快速体验 · 无需 API Key

准备 Python 3.12、`uv` 和 Node.js 24 或更高版本。在项目根目录安装依赖，然后检查仓库自带的脱敏笔记。这个演示用只读 Filesystem MCP 检查本地文件，无需 `.env`、模型凭证或 GitHub Token。

```bash
uv sync --locked
npm ci --ignore-scripts --no-audit --no-fund
uv run --locked python -m obsidian_migration audit --repo fixtures/obsidian-vault \
  --note "迁移诊断样例/notes/迁移案例.md"
```

预期共检查 **6 条图片或笔记引用**。第 **11 行**会报告 `wrong_path`。笔记在 `notes/`，`../images/标定图.png` 指向一个不存在的路径，唯一同名附件在 `迁移诊断样例/assets/标定图.png`。 [脱敏笔记第 11 行](fixtures/obsidian-vault/迁移诊断样例/notes/迁移案例.md#L11)

### 第 11 行的修改预览

下面是一行只读修改示例。`audit` 会输出建议地址，完整 Agent 会复验目标并生成 diff。`%E6...` 是中文文件名 `标定图` 的 URL 编码。

```diff
-![错目录标定图](../images/标定图.png)
+![错目录标定图](../assets/%E6%A0%87%E5%AE%9A%E5%9B%BE.png)
```

## 完整 Agent 演示

先完成快速体验的依赖安装。在本机将 `.env.example` 复制为 `.env`，填写 `DEEPSEEK_API_KEY` 和 `DASHSCOPE_API_KEY`。安装独立的 Git MCP 环境并生成脱敏评测仓库。若本地已生成该样例，可以跳过生成命令。

```bash
uv sync --project mcp/git --locked
uv run --locked python fixtures/make_evaluation_demo.py
```

### 场景一 · 查路径并预览

```bash
uv run --locked python -m obsidian_migration agent --rag --repo data/runtime/evaluation-demo \
  --note notes/mixed.md --question "只查路径测试，引用 GitHub 相对链接规则并给个预览。"
```

预期报告第 5 行，说明 `images/published.png` 不存在，引用 GitHub 相对链接小节，并预览 `../assets/published.png`。原文件不会被写入。

### 场景二 · 同一会话切换提交

通过 [第四阶段的 FastAPI 审核步骤](#第四阶段审核) 创建会话。也可以用本评测仓库的 `notes/git.md`，先查 `before-attachment` 中的「待发布标定板」，再用同一会话问「刚才那张图现在进入目标提交了吗？」并选择 `after-attachment`。预期附件状态由缺失变为存在。

### 场景三 · 文件名大小写

```bash
uv run --locked python -m obsidian_migration audit --repo data/runtime/evaluation-demo --note notes/case.md
```

样例第 3 行引用 `calibcase.png`，真实文件名是 `CalibCase.PNG`。程序先核对原路径，再查同名候选。只有大小写不同的唯一候选时，报告路径错误并给出实际拼写。存在多个变体时，报告歧义。

### 评测记录

最新一轮使用原有 30 题，规则基线通过 29 题，完整 Agent 通过 30 题。文件名大小写用例 E18 和此前失败的 E16、E17、E21、E27、E28 都通过。题库使用脱敏仓库的本地 Git 提交。真实 GitHub 样例单独验收。 [评测报告](eval/results/REPORT.md#交付版验收) · [本轮逐题结果](eval/results/delivery-final.jsonl) · [复验命令](eval/README.md)

后续对 E21 做了专项修复。已确认 502 来自报告缺少官方引用，并用真实模型连续复跑三次通过。 [E21 排查与复跑](eval/results/REPORT.md#e21-专项排查)

## 开发路线图

首版交付目标是让用户选一篇笔记和目标 Git 提交，问「为什么图片打不开」，得到原始引用、文件与提交证据、官方资料出处和可复查的修改建议。

| 阶段 | 状态 | 预计新增或修改 | 验收标准 |
| --- | --- | --- | --- |
| 0. 环境与依赖 | 已完成 | `.vscode/`、`pyproject.toml`、依赖锁文件、`mcp/git/` | VS Code 选中项目解释器。Filesystem MCP、Git MCP、Milvus Lite、SQLite 和 FastAPI 通过本地冒烟验证。 |
| 1. 本地链接诊断 | 已完成 | `fixtures/demo/`、`filesystem.py`、`audit.py`、CLI 和测试 | 用 Filesystem MCP 读取真实样例。输出引用原文、行号、候选和诊断状态。测试覆盖路径正确、相对路径错误、文件缺失和同名歧义。 |
| 2. LangChain Agent 与 Git | 已完成 | `agent.py`、`schemas.py`、`git_snapshot.py`、Git 样例和 Agent 测试 | 真实 DeepSeek 通过 Filesystem MCP 与 Git MCP 区分工作区和目标提交中的附件。双图核验与指定单图核验均通过。 |
| 3. 官方文档 RAG 与修改预览 | 核心已完成 | `rag.py`、`preview.py`、官方语料和测试 | 已实测 DashScope、Milvus Lite 和真实 DeepSeek。报告引用适用的官方小节，并生成经过重解析的只读 diff。可选 Tavily MCP 联网补查仍待凭证联调。 |
| 4. 多轮记忆与 FastAPI | 已完成 | `memory.py`、`api.py`、重启与提交切换样例和测试 | 真实 DeepSeek 通过 HTTP 完成两轮。重启 Uvicorn 并更新 HEAD 后，同一会话记得刚才的图片，重新核验得到新 SHA 和附件状态。 |
| 5. 评测和作品交付 | 已验收 | `eval/`、脱敏演示仓库、运行说明 | 自动测试 34 项通过，完整 Agent 30/30。6 条 Obsidian 样例引用已经过真实 GitHub 提交核验。 |

表中的 Python 模块放在 `src/obsidian_migration/`，自动测试放在 `tests/`。每阶段以验收结果更新状态。模拟验证和真实服务调用分别记录。

## 第一阶段审核

样例笔记在 [fixtures/demo/notes/demo.md](fixtures/demo/notes/demo.md)，图片为项目生成的测试资源。打开样例可以直接核对每条引用和仓库里的实际文件。

```bash
uv run --locked python -m obsidian_migration audit --repo fixtures/demo --note notes/demo.md
uv run --locked pytest -q
```

| 行号 | 预期状态 | 要核对的事实 |
| --- | --- | --- |
| 7 | `ok` | `assets/calibration.png` 存在。 |
| 11 | `wrong_path` | 原地址指向 `images/calibration.png`，唯一同名候选在 `assets/`。建议地址为 `../assets/calibration.png`。 |
| 15 | `missing` | 扫描范围内没有 `exposure-missing.png`。 |
| 19 | `ambiguous` | `archive/grid.png` 和 `assets/grid.png` 都存在，报告保留两个候选。 |

CLI 按需启动官方 Filesystem MCP，通过 stdio 使用读取、列目录和文件元数据工具。子进程的访问范围限于 `--repo` 指定的根目录，并以只读模式运行。诊断覆盖 UTF-8 Markdown 图片、Obsidian 图片嵌入、Wiki 笔记链接和指向 `.md` 文件的 Markdown 链接。扫描跳过 `.git`、`.obsidian`、`.venv` 和 `node_modules`。这条命令检查本地文件，目标 Git 提交由下面的 Agent 命令核验。

## 第二阶段审核

下面的命令会在 `data/runtime/git-demo` 生成样例仓库。样例的 HEAD 已提交笔记和 `assets/published.png`，`assets/calibration.png` 只位于工作区。若样例已生成，可以跳过第一条命令。

```bash
uv run --locked python fixtures/make_git_demo.py --output data/runtime/git-demo
uv run --locked pytest -q tests/test_agent.py
```

测试以固定模型消息驱动 `create_agent()`，并调用真实 MCP。它核对提交 SHA、工作区和提交中的不同行号、两张图的提交状态，也验证缺证据的报告会被拒绝。

将 `.env.example` 复制为本机 `.env`，填写 `DEEPSEEK_API_KEY` 和 `DEEPSEEK_MODEL` 后，可在项目根目录用已经准备好的样例运行真实模型。

```bash
uv run --locked python -m obsidian_migration agent --repo data/runtime/git-demo \
  --note notes/demo.md --ref HEAD --question "标定板图片明明在本机，为什么在目标提交里看不到？"
```

预期报告包含目标 SHA、图片所在行号和「图片在工作区存在，但未进入目标提交」。工具轨迹会显示 Filesystem MCP 与 Git MCP。模型选择相关引用编号，程序根据本次工具证据生成报告。文件状态以本地目标提交为准，远端 GitHub 页面在后续阶段核对。

真实 DeepSeek 验收使用样例提交 `a071077a1fb6d9bb06d3fc9c2c48db51158966d6`。双图问题正确报告第 3 行图片仅在工作区、第 5 行图片已在提交中。单图问题只要求查第 5 行，轨迹中只出现该引用的提交核验。另有 7 项自动测试通过。

## 从 GitHub 笔记链接核对迁移

复制 GitHub 上 **Markdown 文件页** 的链接，形如
`https://github.com/OWNER/REPO/blob/main/迁移诊断样例/notes/迁移案例.md`。
项目命令直接读取该提交和文件树，无需克隆仓库。

```bash
uv run --locked python -m obsidian_migration github "你的 GitHub 笔记文件链接"
```

Ubuntu 上能识别唯一打开的 Obsidian 库时，会自动使用它。如果有多个库，可加
`--vault "你的 Obsidian 库根目录"`，或在项目 `.env` 设置 `OBSIDIAN_VAULT`。
GitHub 上的笔记路径需要与本地的库内路径一致，所以迁移样例要保留外层 `迁移诊断样例/`。
公开仓库可直接读取。私有仓库请在项目的 `.env` 配置 `GITHUB_TOKEN`，
并让凭证拥有该仓库的 **Contents: Read** 权限。

如果 GitHub 能验证 Token 身份，但私有仓库返回 404，请核对凭证的仓库访问范围是否明确包含目标仓库。

报告列出远端提交 SHA、笔记永久链接、引用行号和文件结果。图片、Obsidian 嵌入与笔记内链都会检查。本地文件存在、远端笔记仍引用同一个路径、且远端树缺少该文件时，报告才标记为漏传。路径写错时会核对正确候选是否已上传。这个命令核验 GitHub 提交中的文件。标题锚点、外链可用性和页面渲染需要单独验证。

[GitHub 提交接口](https://docs.github.com/en/rest/commits/commits#get-a-commit) ·
[GitHub 文件树接口](https://docs.github.com/en/rest/git/trees#get-a-tree)

## 第三阶段审核

在项目根目录运行下面的命令。使用 `.env` 中已配置的 DeepSeek 和 DashScope 凭证。若 RAG 样例已生成，可以跳过第一条命令。

```bash
uv run --locked python fixtures/make_git_demo.py --with-rag-case --output data/runtime/rag-demo
uv run --locked python -m obsidian_migration agent --rag --repo data/runtime/rag-demo \
  --note notes/demo.md --ref HEAD --question "只检查路径测试那张图，请引用 GitHub 官方相对路径规则并给出修改预览。"
uv run --locked pytest -q
```

- **文档检索。** [官方语料来源清单](data/knowledge/sources.json) 对应 GitHub Docs 和 Obsidian Help 的六个中文摘要。LangChain 按标题切片，DashScope 生成向量，Milvus Lite 保存索引。首次运行建立索引，后续复用同一版本，模型只可引用本轮工具返回的片段。
- **预览结果。** 生成的 `data/runtime/rag-demo/notes/demo.md` 第 7 行从 `../images/published.png` 建议改为 `../assets/published.png`。实际运行已命中 GitHub 相对链接小节，并复验了新地址。预览基于当前工作区，支持可精确定位的普通单行图片或笔记内链，以及没有像素宽度或标题锚点的单行 Wiki 引用转换。
- **联网补查。** 设置可选的 `TAVILY_API_KEY` 后，Agent 可以通过 Tavily MCP 对已检索到的官方页面提取更多内容。本地知识库与预览可独立运行。

## 第四阶段审核

用下面的命令生成 `data/runtime/memory-demo`。`before-attachment` 标签对应的提交缺少标定板图片，`after-attachment` 包含它。两份提交里的样例笔记都引用了标定板。若样例已生成，可以跳过这条命令。

```bash
uv run --locked python fixtures/make_git_demo.py --with-memory-case --output data/runtime/memory-demo
```

在项目目录启动本地服务。

```bash
uv run --locked uvicorn obsidian_migration.api:app --host 127.0.0.1 --port 8000
```

在浏览器打开 [FastAPI 接口文档](http://127.0.0.1:8000/docs)。在每个接口点击 **Try it out** 后填入相应内容。

| 操作 | 接口 | 请求内容与预期 |
| --- | --- | --- |
| 创建会话 | `POST /sessions` | `{"repository":"memory-demo","note":"notes/demo.md"}`。保存返回的 `session_id`。 |
| 第一轮 | `POST /sessions/{session_id}/messages` | `{"question":"只查标定板图片，它已进入目标提交吗？","ref":"before-attachment"}`。报告核验到 `target_entry: missing`。 |
| 重启并查看历史 | `GET /sessions/{session_id}/messages` | 停止服务，用同一启动命令重开。沿用原先的 ID，应看到第一轮报告。 |
| 第二轮 | `POST /sessions/{session_id}/messages` | `{"question":"刚才那张图现在呢？","ref":"after-attachment"}`。报告仍是标定板，SHA 更新，`target_entry` 变为 `file`。 |
| 清除审核会话 | `DELETE /sessions/{session_id}` | 清除这个 ID 下保存的两轮记录。 |

省略 `ref` 时每次重新解析当前 `HEAD`。创建会话时可设置 `"use_rag":true` 启用第三阶段的文档检索和只读预览。默认工作区根目录是 `data/runtime`，默认数据库是 `data/runtime/sessions.sqlite3`。可在终端设置 `OBSIDIAN_WORKSPACE_ROOT` 和 `OBSIDIAN_MEMORY_DB` 来使用独立工作区和数据库。

SQLite 的 `sessions` 表保存仓库与笔记范围，`turns` 表保存问题、目标 ref 和已校验报告。给模型的历史上下文只保留上一轮的图片原文和地址，本轮诊断仍重新调用工具。

真实验收在两次独立 Uvicorn 进程间切换。第 1 轮读取 `19ceb7e6dff8`，附件缺失。服务停止后把图片提交到临时仓库，第 2 轮用同一会话追问，Agent 查证 `dc3faaf4a677` 中附件存在。真实验收所用临时仓库与上面的双标签审核样例各自独立。

## 重建环境

在项目根目录的终端依次运行。

```bash
uv sync --locked
npm ci --ignore-scripts --no-audit --no-fund
uv sync --project mcp/git --locked
```

在 VS Code 中打开项目目录时，可选择 `.venv/bin/python` 作为 Python 解释器。

主环境包含 LangChain、DeepSeek、MCP Adapter、SQLite checkpointer、DashScope、Milvus Lite、FastAPI 和 pytest。本地 Git MCP 作为独立的 stdio 子进程，位于 `mcp/git/.venv/bin/mcp-server-git`。两个 Python 环境分别锁定，以兼容 MCP SDK 1.x 和 2.x。

首次连接外部服务时，在本机项目目录的 `.env` 中填写所用服务的配置。GitHub 核验使用只读 API，Tavily 补查使用远端 MCP。做课内风格的 Notebook 实验时，在 VS Code 的内核选择器中选主环境的 Python。

## 检查环境

```bash
uv run --locked python --version
uv pip check --python .venv/bin/python
npm ls --depth=0
```

## 目录用途

| 目录 | 用途 |
| --- | --- |
| `src/obsidian_migration/` | 诊断、Agent、检索、预览、SQLite 会话与 FastAPI |
| `mcp/git/` | 本地 Git MCP 的依赖与独立虚拟环境 |
| `data/knowledge/` | 官方文档清单和语料快照 |
| `data/runtime/` | 本机的 Milvus 索引和 SQLite 会话数据库 |
| `fixtures/` | 脱敏笔记、附件和迁移故障样例 |
| `tests/` | 单元测试和集成测试 |
| `eval/` | 评测题、对照运行和结果 |
