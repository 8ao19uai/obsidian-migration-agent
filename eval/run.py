"""运行固定题库，保存规则基线和真实 Agent 的逐轮 JSONL 证据。"""

import argparse
import asyncio
import json
import os
import tempfile
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from fixtures.make_evaluation_demo import build_demo
from obsidian_migration.agent import deepseek_model
from obsidian_migration.api import create_app
from obsidian_migration.git_snapshot import pin_commit
from obsidian_migration.rag import PROJECT
from obsidian_migration.schemas import AgentReport

from .rules import run_rules


CASES = PROJECT / "eval/cases.json"
DIMENSIONS = ("selection", "diagnosis", "git", "citation", "preview")
TRANSIENT_PROVIDER_STATUS = {429, 500, 502, 503, 504}


def score(case_turn: dict, report: AgentReport, expected_sha: str) -> dict[str, bool | None]:
    # 标签保存在独立 JSON 中，实际结果从 Agent 报告提取。逐维度判分
    # 可以区分选错图片、诊断错误、Git 证据错误和引用错误。
    expected = sorted(case_turn["images"])
    rows = sorted([
        [item.worktree.reference.line, item.worktree.status,
         item.committed.target_entry if item.committed else None,
         item.preview.target if item.preview else None]
        for item in report.findings
    ])
    docs = case_turn.get("cite", [])
    return {
        "selection": [r[0] for r in rows] == [r[0] for r in expected],
        "diagnosis": [r[:2] for r in rows] == [r[:2] for r in expected],
        "git": report.sha == expected_sha and [r[::2] for r in rows] == [r[::2] for r in expected],
        "citation": bool(set(docs) & {citation.chunk_id for citation in report.citations}) if docs else None,
        "preview": [[r[0], r[3]] for r in rows] == [[r[0], r[3]] for r in expected],
    }


async def evaluate(case: dict, method: str, repo: Path, client: httpx.AsyncClient | None) -> dict:
    turns = []
    previous = None
    api_path = None
    if client is not None:
        # 每个题目开启独立的会话，多轮题在同一 ID 下依次发送。
        created = await client.post("/sessions", json={
            "repository": repo.name, "note": case["note"], "use_rag": True,
        })
        created.raise_for_status()
        api_path = f"/sessions/{created.json()['session_id']}/messages"
    for index, item in enumerate(case["turns"], start=1):
        ref = item.get("ref", "after-attachment")
        started = perf_counter()
        result = {"number": index, "question": item["question"], "ref": ref, "expected": item["images"],
                  "expected_citations": item["cite"]}
        try:
            if client is not None:
                assert api_path is not None
                attempts = []
                for attempt in range(2):
                    response = await client.post(api_path, json={"question": item["question"], "ref": ref})
                    if not response.is_error:
                        break
                    failure = response.json()
                    attempts.append({"http": response.status_code, **failure})
                    # 失败轮次未保存。只有明确的上游暂时性失败才重跑一次，
                    # 原来的错误仍写入结果，便于分清工具判断与服务可用性。
                    if (
                        attempt == 1
                        or (failure.get("upstream_status") not in TRANSIENT_PROVIDER_STATUS
                            and failure.get("cause") != "APITimeoutError")
                    ):
                        break
                    await asyncio.sleep(3)
                if attempts:
                    result["failed_attempts"] = attempts
                response.raise_for_status()
                report = AgentReport.model_validate(response.json()["report"])
            else:
                report = await run_rules(repo, case["note"], ref, item["question"], previous)
        except (httpx.HTTPStatusError, RuntimeError, ValueError, OSError, ExceptionGroup) as exc:
            # 逐题保留失败状态。HTTP 错误只保存状态码，避免日志带进
            # 模型供应商的异常正文或凭证。
            result["error"] = (
                f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError)
                else type(exc).__name__
            )
            result["checks"] = {key: False for key in DIMENSIONS}
            if not item["cite"]:
                result["checks"]["citation"] = None
        else:
            checks = score(item, report, pin_commit(repo, ref))
            result.update(checks=checks, report=report.model_dump(mode="json"))
            previous = report
        result["seconds"] = round(perf_counter() - started, 3)
        result["passed"] = all(value is not False for value in result["checks"].values())
        turns.append(result)
    return {"case_id": case["id"], "group": case["group"], "note": case["note"],
            "method": method, "passed": all(t["passed"] for t in turns), "turns": turns}


async def run(cases: list[dict], output: Path, method: str, concurrency: int) -> None:
    # 用临时仓库与 SQLite，测试和真实工作区互不影响。调用真实服务时
    # 明确关掉可选 SDK 跟踪，脱敏题目只传给本项目配置的模型服务。
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    with tempfile.TemporaryDirectory(prefix="obsidian-evaluation-") as tmp:
        temporary = Path(tmp)
        repo = build_demo(temporary / "demo")
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            async with AsyncExitStack() as stack:
                client = None
                model_id = None
                if method in ("both", "agent"):
                    model = deepseek_model()
                    model_id = model.model_name
                    app = create_app(temporary, temporary / "sessions.sqlite3", model_factory=lambda: model)

                    @app.exception_handler(HTTPException)
                    async def record_http_failure(_request, exc):
                        # 这个 ASGI 应用只用于本地评测。它附带异常类别与数字
                        # 状态码，不返回供应商正文、请求地址或凭证。
                        cause = exc.__cause__
                        upstream_status = getattr(cause, "status_code", None)
                        detail = exc.detail if isinstance(exc.detail, dict) else {}
                        return JSONResponse(
                            status_code=exc.status_code,
                            content={
                                "cause": type(cause).__name__ if cause is not None else None,
                                "upstream_status": upstream_status if isinstance(upstream_status, int) else None,
                                **{key: detail[key] for key in ("stage", "code", "tool_trace") if key in detail},
                            },
                        )

                    await stack.enter_async_context(app.router.lifespan_context(app))
                    client = await stack.enter_async_context(httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://evaluation.local",
                    ))
                methods = ["rules", "agent"] if method == "both" else [method]
                semaphore = asyncio.Semaphore(concurrency)
                data_hash = sha256(CASES.read_bytes()).hexdigest()
                code_hash = sha256(b"\0".join(
                    path.read_bytes() for path in sorted((PROJECT / "src/obsidian_migration").glob("*.py"))
                )).hexdigest()
                evaluation_hash = sha256(b"\0".join(
                    path.read_bytes() for path in (
                        Path(__file__), Path(__file__).with_name("rules.py"),
                        PROJECT / "fixtures/make_evaluation_demo.py",
                    )
                )).hexdigest()

                async def run_limited(case: dict, mode: str) -> dict:
                    async with semaphore:
                        return await evaluate(case, mode, repo, client if mode == "agent" else None)

                jobs = [run_limited(case, mode) for mode in methods for case in cases]
                for job in asyncio.as_completed(jobs):
                    result = await job
                    result.update(dataset_sha256=data_hash, app_code_sha256=code_hash,
                                  evaluation_code_sha256=evaluation_hash,
                                  model=model_id if result["method"] == "agent" else None)
                    stream.write(json.dumps(result, ensure_ascii=False) + "\n")
                    stream.flush()
                    outcome = "PASS" if result["passed"] else "FAIL"
                    print(f'{result["method"]} {result["case_id"]} {outcome}', flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="结果 JSONL 路径，须为新文件")
    parser.add_argument("--method", choices=["rules", "agent", "both"], default="both")
    parser.add_argument("--case", action="append", help="指定题号，可传多次，省略则跑全量")
    parser.add_argument("--concurrency", type=int, choices=range(1, 7), default=3)
    args = parser.parse_args()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    if args.case:
        if set(args.case) - {case["id"] for case in cases}:
            parser.error("存在未知题号。")
        cases = [case for case in cases if case["id"] in args.case]
    asyncio.run(run(cases, args.output, args.method, args.concurrency))
