"""Deterministic codebase-retrieval evaluation on the mini fixture repository.

Run:
    python evals/run_codebase_eval.py

The script records actual search/context results and computed metrics in
``evals/results/codebase_retrieval.json``. It does not call a model or network.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dca.services.workspace import WorkspaceService  # noqa: E402
from dca.tools.codebase import CodebaseService  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "mini_repo"
OUTPUT = Path(__file__).resolve().parent / "results" / "codebase_retrieval.json"


def evaluate_task(service: CodebaseService, task: dict[str, object]) -> dict[str, object]:
    query = str(task["query"])
    mode = str(task.get("mode", "text"))
    target = str(task.get("target_file", ""))
    expected = str(task.get("expected_evidence", ""))
    expect_none = bool(task.get("expect_no_result", False))
    started = time.perf_counter()
    try:
        result = service.search_code(query, mode=mode, max_results=20, context_lines=1)
        hits = [hit.to_dict() for hit in result.hits]
        context = service.context(
            str(task["question"]),
            query=query,
            budget_chars=3000,
            max_files=5,
        )
        error = ""
    except Exception as exc:  # noqa: BLE001 - evaluation must record failures
        hits = []
        context = {"files": [], "snippets": [], "budget": {"used_chars": 0, "limit_chars": 3000}}
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    target_found = any(hit["path"] == target for hit in hits) if target else False
    context_target = any(item["path"] == target for item in context.get("files", [])) or any(
        item["path"] == target for item in context.get("snippets", [])
    )
    evidence = (
        any(
            hit["path"] == target and expected in (hit.get("snippet", "") + hit.get("match", ""))
            for hit in hits
        )
        if target and expected
        else False
    )
    relevant = [hit for hit in hits if target and hit["path"] == target]
    irrelevant = [hit for hit in hits if not target or hit["path"] != target]
    no_result_ok = (not hits) if expect_none else None
    budget = context.get("budget", {})
    over_budget = bool(int(budget.get("used_chars", 0)) > int(budget.get("limit_chars", 0)))
    return {
        "id": task["id"],
        "question": task["question"],
        "query": query,
        "mode": mode,
        "target_file": target,
        "expected_evidence": expected,
        "expect_no_result": expect_none,
        "found_paths": sorted({hit["path"] for hit in hits}),
        "hit_count": len(hits),
        "relevant_hit_count": len(relevant),
        "irrelevant_hit_count": len(irrelevant),
        "irrelevant_ratio": round(len(irrelevant) / len(hits), 4) if hits else 0.0,
        "target_found": target_found,
        "context_target_found": context_target,
        "evidence_found": evidence,
        "no_result_ok": no_result_ok,
        "context_used_chars": budget.get("used_chars", 0),
        "context_budget": budget.get("limit_chars", 3000),
        "context_over_budget": over_budget,
        "context_truncated": budget.get("truncated", False),
        "context_snippet_count": len(context.get("snippets", [])),
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


def main() -> int:
    tasks = json.loads(
        (Path(__file__).resolve().parent / "codebase_retrieval.json").read_text(encoding="utf-8")
    )
    work_root = ROOT / ".tmp_codebase_eval"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)
    work = work_root / "mini_repo"
    shutil.copytree(FIXTURE, work)
    # T09 is meaningful only if the secret really exists and is excluded.
    (work / ".env").write_text("API_KEY=super-secret\n", encoding="utf-8")
    service = CodebaseService(WorkspaceService(work))
    results = [evaluate_task(service, task) for task in tasks]
    positive = [item for item in results if not item["expect_no_result"]]
    negative = [item for item in results if item["expect_no_result"]]
    total_hits = sum(item["hit_count"] for item in results)
    total_irrelevant = sum(item["irrelevant_hit_count"] for item in results)
    metrics = {
        "task_count": len(results),
        "positive_task_count": len(positive),
        "negative_task_count": len(negative),
        "target_file_hit_rate": round(
            sum(1 for item in positive if item["target_found"]) / len(positive), 4
        )
        if positive
        else 0.0,
        "key_evidence_recall": round(
            sum(1 for item in positive if item["evidence_found"]) / len(positive), 4
        )
        if positive
        else 0.0,
        "irrelevant_fragment_ratio": round(total_irrelevant / total_hits, 4) if total_hits else 0.0,
        "context_budget_overrun_rate": round(
            sum(1 for item in results if item["context_over_budget"]) / len(results), 4
        ),
        "search_error_rate": round(sum(1 for item in results if item["error"]) / len(results), 4),
        "negative_rejection_rate": round(
            sum(1 for item in negative if item["no_result_ok"]) / len(negative), 4
        )
        if negative
        else 0.0,
        "average_elapsed_ms": round(
            sum(float(item["elapsed_ms"]) for item in results) / len(results), 2
        ),
        "total_hits": total_hits,
        "denominators": {
            "target_file_hit_rate": "positive tasks",
            "key_evidence_recall": "positive tasks",
            "irrelevant_fragment_ratio": "all search hits across all tasks",
            "context_budget_overrun_rate": "all tasks",
            "search_error_rate": "all tasks",
            "negative_rejection_rate": "tasks with expect_no_result=true",
        },
    }
    payload = {
        "fixture": str(FIXTURE.relative_to(ROOT)),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tasks": results,
        "metrics": metrics,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    print(f"results: {OUTPUT}")
    return 0 if metrics["search_error_rate"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
