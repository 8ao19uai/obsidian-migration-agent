"""使用 SQLite 保存会话范围、用户问题和已校验的 Agent 报告。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field

from .schemas import AgentReport


class SessionNotFound(LookupError):
    """会话不存在或已被清除。"""


class SessionChanged(ValueError):
    """另一个请求先更新了同一会话。"""


class SessionInfo(BaseModel):
    session_id: str
    repository: str
    note: str
    use_rag: bool
    turn_count: int


class SavedTurn(BaseModel):
    number: int
    question: str
    ref: str
    report: AgentReport


class SessionHistory(BaseModel):
    session: SessionInfo
    turns: list[SavedTurn] = Field(default_factory=list)


class SessionStore:
    """将数据库操作集中在一处，HTTP 路由通过这个类读写会话。"""

    def __init__(self, database: Path):
        self.database = database

    def _connect(self) -> sqlite3.Connection:
        # 每次操作使用独立连接。API 可以在线程里执行一次数据库操作，
        # 本轮结束随即关闭连接，服务重启时只需重新打开同一个 SQLite 文件。
        conn = sqlite3.connect(self.database, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def initialize(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    note TEXT NOT NULL,
                    use_rag INTEGER NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS turns (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    number INTEGER NOT NULL,
                    question TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    PRIMARY KEY (session_id, number)
                );
            """)

    def create(self, repository: str, note: str, use_rag: bool) -> SessionInfo:
        # 会话绑定经过 API 校验的仓库和笔记。后续请求只携带 session_id、
        # 问题及 ref。使用绑定范围重新读取，避免指代信息串到另一份笔记。
        session_id = str(uuid4())
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO sessions(session_id, repository, note, use_rag) VALUES (?, ?, ?, ?)",
                (session_id, repository, note, use_rag),
            )
        return SessionInfo(session_id=session_id, repository=repository, note=note, use_rag=use_rag, turn_count=0)

    def get(self, session_id: str, *, history: bool = False) -> SessionHistory:
        with closing(self._connect()) as conn, conn:
            # 两次 SELECT 在同一读取事务中执行。会话轮次和上一份报告
            # 因此出自同一个 SQLite 视图，即使其他请求同时提交新一轮。
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound(session_id)
            session = SessionInfo.model_validate(dict(row))
            if history:
                rows = conn.execute(
                    "SELECT number, question, ref, report_json FROM turns WHERE session_id = ? ORDER BY number",
                    (session_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT number, question, ref, report_json FROM turns WHERE session_id = ? AND number = ?",
                    (session_id, session.turn_count),
                ).fetchall()
        # Pydantic 还原已保存的结构化报告。默认只读上一轮，历史接口才读整段历史。
        return SessionHistory(session=session, turns=[
            SavedTurn(number=item["number"], question=item["question"], ref=item["ref"],
                      report=AgentReport.model_validate_json(item["report_json"]))
            for item in rows
        ])

    def append(self, session: SessionInfo, question: str, ref: str, report: AgentReport) -> SavedTurn:
        number = session.turn_count + 1
        with closing(self._connect()) as conn, conn:
            # Agent 在数据库事务外运行，耗时的模型调用不会持有数据库写锁。
            # 保存时核对原轮次。若另一请求已经写入，当前结果会返回 409，
            # 用户可基于新会话状态再提交。更新计数和插入报告一起提交。
            row = conn.execute(
                "UPDATE sessions SET turn_count = ? WHERE session_id = ? AND turn_count = ?",
                (number, session.session_id, session.turn_count),
            )
            if row.rowcount == 0:
                if conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session.session_id,)).fetchone() is None:
                    raise SessionNotFound(session.session_id)
                raise SessionChanged(session.session_id)
            conn.execute(
                "INSERT INTO turns(session_id, number, question, ref, report_json) VALUES (?, ?, ?, ?, ?)",
                (session.session_id, number, question, ref, report.model_dump_json()),
            )
        return SavedTurn(number=number, question=question, ref=ref, report=report)

    def delete(self, session_id: str) -> None:
        # 外键的 ON DELETE CASCADE 会在同一事务中清除该会话的轮次。
        with closing(self._connect()) as conn, conn:
            removed = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            if removed.rowcount == 0:
                raise SessionNotFound(session_id)
