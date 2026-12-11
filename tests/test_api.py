"""验证 HTTP 接口、SQLite 恢复、固定会话范围及新提交复查。"""

import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from langchain_core.tools import tool

from obsidian_migration.agent import IMAGE_RULE_QUERY
from obsidian_migration.api import create_app
from obsidian_migration.memory import SessionChanged, SessionStore
from obsidian_migration.rag import build_retrieval_tool, load_official_docs
from obsidian_migration.schemas import AgentReport
from test_agent import PROJECT, ScriptedModel, call
from test_rag_preview import SampleEmbeddings


def _model():
    # 每条消息创建自己的模型，工具的返回仍通过真实 LangChain 循环处理。
    return ScriptedModel(messages=iter([
        call("inspect_worktree", {}, "local"),
        call("inspect_commit", {"reference_id": 1}, "git"),
        call("SelectReferences", {"reference_ids": [1]}, "report"),
    ]))


class CheckingFollowup(ScriptedModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        # 检查发给模型的第一条消息。它应提供上一轮的图片地址和原文，
        # 旧的文件存在与否等诊断状态没有交给模型作为当前证据。
        context = messages[0].content
        assert "上一轮报告" in context and "../assets/calibration.png" in context
        assert '"target_entry"' not in context
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _followup_model():
    return CheckingFollowup(messages=_model().messages)


@pytest.fixture
def demo(tmp_path):
    root = tmp_path / "workspaces"
    subprocess.run([
        sys.executable, str(PROJECT / "fixtures/make_git_demo.py"),
        "--output", str(root / "demo"),
    ], check=True, capture_output=True, timeout=20)
    return root, tmp_path / "sessions.sqlite3"


def test_followup_survives_new_app_and_rechecks_moved_head(demo):
    root, database = demo
    with TestClient(create_app(root, database, model_factory=_model)) as client:
        assert client.get("/docs").status_code == 200
        created = client.post("/sessions", json={"repository": "demo", "note": "notes/demo.md"})
        assert created.status_code == 201
        session_id = created.json()["session_id"]
        path = f"/sessions/{session_id}/messages"
        first = client.post(path, json={"question": "标定板图片进入提交了吗？"})
        assert first.status_code == 201
        first_report = first.json()["report"]
        assert first_report["findings"][0]["committed"]["target_entry"] == "missing"

    # 上一个 TestClient 退出，服务状态被释放。此时提交之前只在工作区的图。
    subprocess.run([
        "git", "-C", str(root / "demo"), "add", "assets/calibration.png",
    ], check=True, timeout=10)
    subprocess.run([
        "git", "-C", str(root / "demo"), "-c", "core.hooksPath=/dev/null",
        "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Add calibration image",
    ], check=True, timeout=10)

    # 使用同一个数据库创建全新的 app。第二问仅有指代，没有图片名字。
    with TestClient(create_app(root, database, model_factory=_followup_model)) as client:
        before = client.get(path).json()
        assert before["session"]["turn_count"] == 1
        assert before["turns"][0]["report"]["sha"] == first_report["sha"]
        # 同一份笔记可以开多个会话。新的会话没有刚才保存的历史。
        separate = client.post("/sessions", json={"repository": "demo", "note": "notes/demo.md"}).json()
        assert client.get(f"/sessions/{separate['session_id']}/messages").json()["turns"] == []
        second = client.post(path, json={"question": "刚才那张图现在呢？"})
        assert second.status_code == 201
        current = second.json()["report"]
        assert current["sha"] != first_report["sha"]
        assert current["findings"][0]["worktree"]["checked_path"] == "assets/calibration.png"
        assert current["findings"][0]["committed"]["target_entry"] == "file"
        assert "git_show → Git MCP" in current["trace"]
        history = client.get(path).json()["turns"]
        assert [turn["number"] for turn in history] == [1, 2]
        assert history[0]["report"]["findings"][0]["committed"]["target_entry"] == "missing"


def test_invalid_scope_failed_turn_and_delete(demo):
    root, database = demo
    with TestClient(create_app(root, database, model_factory=_model)) as client:
        assert client.post("/sessions", json={"repository": "../", "note": "example.md"}).status_code == 422
        created = client.post("/sessions", json={"repository": "demo", "note": "notes/demo.md"})
        session_id = created.json()["session_id"]
        path = f"/sessions/{session_id}/messages"
        # 会话创建后，消息只能换 ref，不能借额外字段切换仓库或笔记。
        assert client.post(path, json={"question": "查图", "repository": "../"}).status_code == 422
        assert client.post(path, json={"question": "查图", "ref": "unknown-revision"}).status_code == 502
        assert client.get(path).json()["turns"] == []
        assert client.delete(f"/sessions/{session_id}").status_code == 204
        assert client.get(path).status_code == 404


def test_sqlite_rejects_a_stale_session_revision(tmp_path):
    db = SessionStore(tmp_path / "sessions.sqlite3")
    db.initialize()
    initial = db.create("demo", "notes/demo.md", False)
    report = AgentReport(note=initial.note, sha="fixture", findings=[], trace=[])
    db.append(initial, "较早写入的结果", "HEAD", report)
    with pytest.raises(SessionChanged):
        db.append(initial, "另一个请求拿到的旧轮次", "HEAD", report)
    assert [turn.question for turn in db.get(initial.session_id, history=True).turns] == ["较早写入的结果"]


def test_api_rag_session_saves_the_citation(demo, tmp_path):
    root, database = demo

    def rag_factory():
        return build_retrieval_tool(SampleEmbeddings(), tmp_path / "index", embedding_id="api-test"), None

    def model_factory():
        return ScriptedModel(messages=iter([
            call("inspect_worktree", {}, "local"),
            call("inspect_commit", {"reference_id": 1}, "git"),
            call("retrieve_official_docs", {"query": "GitHub Markdown 相对图片路径"}, "docs"),
            call("SelectReferences", {
                "reference_ids": [1], "citation_ids": ["github-relative-links"],
            }, "report"),
        ]))

    # 验证阶段三的 RAG 结果也能通过 HTTP 返回，并保存为可继续读取的报告。
    with TestClient(create_app(root, database, model_factory=model_factory, rag_factory=rag_factory)) as client:
        created = client.post("/sessions", json={
            "repository": "demo", "note": "notes/demo.md", "use_rag": True,
        })
        path = f"/sessions/{created.json()['session_id']}/messages"
        reply = client.post(path, json={"question": "标定板图片的相对路径有什么规则？"})
        assert reply.status_code == 201
        citation = reply.json()["report"]["citations"][0]
        assert citation["url"].endswith("#relative-links")
        assert client.get(path).json()["turns"][0]["report"]["citations"] == [citation]


@pytest.mark.parametrize("retrieval", ["补检索", "复用", "仅返回无关文档"])
def test_e21_requires_official_evidence_even_when_the_model_omits_citations(tmp_path, retrieval):
    # 直接读取原评测题的数据和样例生成器，避免测试自行简化问题或 Git 状态。
    cases = json.loads((PROJECT / "eval/cases.json").read_text(encoding="utf-8"))
    case = next(item for item in cases if item["id"] == "E21")
    question = case["turns"][0]
    subprocess.run([
        sys.executable, str(PROJECT / "fixtures/make_evaluation_demo.py"),
        "--output", str(tmp_path / "demo"),
    ], check=True, capture_output=True, timeout=20)
    queries = []
    unrelated = next(doc for doc in load_official_docs() if doc.metadata["chunk_id"] == "obsidian-embeds")

    @tool(response_format="content_and_artifact")
    async def retrieve_official_docs(query: str) -> tuple[str, list]:
        """返回一篇与 GitHub 相对图片路径不匹配的文档。"""
        queries.append(query)
        return unrelated.page_content, [unrelated]

    def rag_factory():
        if retrieval == "仅返回无关文档":
            return retrieve_official_docs, None
        return build_retrieval_tool(SampleEmbeddings(), tmp_path / "index", embedding_id="e21-test"), None

    def model_factory():
        messages = [
            call("inspect_worktree", {}, "local"),
            call("inspect_commit", {"reference_id": 1}, "git"),
        ]
        if retrieval == "复用":
            messages.append(call("retrieve_official_docs", {"query": IMAGE_RULE_QUERY}, "docs"))
        # 复制造成真实 502 的模型行为。两项文件证据齐全，提交时没有引用。
        messages.append(call("SelectReferences", {"reference_ids": [1]}, "report"))
        return ScriptedModel(messages=iter(messages))

    with TestClient(create_app(
        tmp_path, tmp_path / "sessions.sqlite3", model_factory=model_factory, rag_factory=rag_factory,
    )) as client:
        session = client.post("/sessions", json={
            "repository": "demo", "note": case["note"], "use_rag": True,
        }).json()
        path = f"/sessions/{session['session_id']}/messages"
        reply = client.post(path, json={"question": question["question"], "ref": question["ref"]})
        if retrieval == "仅返回无关文档":
            # 即使工具有内容，也只能用受支持的具体段落。保留可定位的
            # 失败阶段，且这轮不写入会话历史。
            assert reply.status_code == 502
            detail = reply.json()["detail"]
            assert detail["stage"] == "report_validation"
            assert detail["code"] == "missing_official_citation"
            assert detail["tool_trace"][-1] == "补检索 → retrieve_official_docs"
            assert queries == [IMAGE_RULE_QUERY]
            assert client.get(path).json()["turns"] == []
        else:
            assert reply.status_code == 201
            report = reply.json()["report"]
            assert report["findings"][0]["committed"]["target_entry"] == "file"
            assert report["citations"][0]["chunk_id"] == "github-relative-links"
            assert client.get(path).json()["turns"][0]["report"] == report
            if retrieval == "复用":
                assert report["trace"][-1] == "补齐引用 → 复用本轮已检索的 GitHub 图片规则"
                assert report["trace"].count("retrieve_official_docs → 官方文档") == 1
            else:
                assert report["trace"][-1] == "补检索 → retrieve_official_docs"
