"""Agent 的模型输出与经过工具证据校验的报告结构。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .audit import Finding
from .preview import PatchPreview


# TreeEntry 描述「在 Git 提交的目录清单里是什么」。例如符号链接可以
# 已被提交，但不是普通文件，因此单独记作 other。
type TreeEntry = Literal["file", "missing", "other"]


class SelectReferences(BaseModel):
    """模型选择报告里的引用。每项结论由程序根据工具证据填写。"""

    # Pydantic 根据字段生成结构化输出的说明，并校验收到的值。
    # forbid 拒绝模型自己加的字段，这里只接收引用编号与文档编号。
    model_config = ConfigDict(extra="forbid")

    reference_ids: list[int] = Field(description="本轮已检查且与问题相关的引用编号。")
    citation_ids: list[str] = Field(default_factory=list, description="本轮工具确实返回且支持结论的文档片段编号。")


class CommitEvidence(BaseModel):
    # 三个字段分别记录目标提交中的笔记、同地址引用行号和图片目标。
    # default_factory 每次创建一个新列表，给每份证据各存各的数据。
    note_entry: TreeEntry
    matching_lines: list[int] = Field(default_factory=list)
    target_entry: TreeEntry


class AgentFinding(BaseModel):
    # 一条结果将工作区和提交证据放在一起。像外链这样的跳过项没有提交证据。
    reference_id: int
    worktree: Finding
    committed: CommitEvidence | None
    preview: PatchPreview | None = None


class OfficialCitation(BaseModel):
    # 模型只选 ID。标题、URL 和证据文本都来自实际工具返回的 Document。
    chunk_id: str
    title: str
    url: str
    excerpt: str


class AgentReport(BaseModel):
    # 最终报告包含笔记、固定的提交 SHA、用户关心的引用和实际工具轨迹。
    note: str
    sha: str
    findings: list[AgentFinding]
    trace: list[str]
    citations: list[OfficialCitation] = Field(default_factory=list)
