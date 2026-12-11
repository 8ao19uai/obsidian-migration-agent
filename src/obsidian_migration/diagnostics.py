"""Agent 报告校验的错误类型，以及可以安全保存的诊断信息。"""

from typing import Literal


type ReportErrorCode = Literal[
    "missing_structured_report",
    "unretrieved_official_citation",
    "missing_worktree",
    "unknown_reference",
    "missing_commit_evidence",
    "missing_official_citation",
]


class ReportValidationError(ValueError):
    """模型输出没有通过本轮证据的校验。"""

    def __init__(self, code: ReportErrorCode, message: str, trace: list[str]):
        super().__init__(message)
        self.code = code
        # 集合里的轨迹名称由应用生成。保存快照，让上层拿到出错前
        # 实际执行的步骤，同时避免记录模型原文、笔记正文或凭证。
        self.tool_trace = tuple(trace)

    def public_diagnostics(self) -> dict[str, str | list[str]]:
        return {
            "stage": "report_validation",
            "code": self.code,
            "tool_trace": list(self.tool_trace),
        }
