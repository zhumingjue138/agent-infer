# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from agentinfer.agentbench.benchkit.artifacts.task_index import build_run_task_index
from agentinfer.agentbench.benchkit.artifacts.task_result import AgentIdentity, TaskResultArtifact
from agentinfer.agentbench.benchkit.common import atomic_write_json
from agentinfer.agentbench.benchkit.metrics.request import derive_session_topology
from agentinfer.agentbench.request_proxy.request_trace import RequestFact
from tests.helpers.marks import test_marks
from tools.summarize_first_started import main, summarize_first_started

pytestmark = test_marks(hardware="cpu", ci="ready")


def _timestamp(second: int) -> str:
    return f"2026-01-01T00:00:{second:02d}+00:00"


@pytest.fixture
def run(tmp_path: Path) -> Path:
    # Start order: 3, 1, 5, 4, 2, 0. Finish order: 4, 5, 0, 2, 1, 3.
    rows = [(0, 8, 10, "completed"), (1, 1, 22, "failed"), (2, 6, 12, "completed")]
    rows += [(3, 0, 30, "completed"), (4, 3, 7, "completed"), (5, 1, 9, "failed")]
    facts = []
    for position, start, finish, outcome in rows:
        session = f"session-{position}"
        task = TaskResultArtifact(
            schema_version="1",
            instance_id=f"task-{position}",
            session_id=session,
            agent=AgentIdentity("mock", "mock"),
            outcome=outcome,
            termination_reason="timeout" if outcome == "failed" else None,
            duration_seconds=float(finish - start),
            has_patch=position == 3,
            patch_bytes=int(position == 3),
            topology=derive_session_topology((), session),
            error=None,
            task_position=position,
            started_at=_timestamp(start),
            finished_at=_timestamp(finish),
        )
        atomic_write_json(tmp_path / "tasks" / task.instance_id / "result.json", task.to_dict())
        facts.append(
            RequestFact(
                schema_version="1",
                run_id="run",
                request_id=f"request-{position}",
                session_id=session,
                actor_id="agent",
                actor_role="main",
                started_at=_timestamp(finish - 2),
                finished_at=_timestamp(finish - 1),
                status="success",
                status_code=200,
                latency_seconds=1.0,
                ttft_seconds=0.1,
                input_tokens=10,
                output_tokens=4,
                cache_creation_tokens=None,
                cached_tokens=None,
                upstream="mock",
                error=None,
            )
        )
    atomic_write_json(tmp_path / "task_index.json", build_run_task_index("run", tmp_path).to_dict())
    atomic_write_json(
        tmp_path / "manifest.json",
        {
            "run_id": "run",
            "status": "completed",
            "finished_at": _timestamp(35),
            "config": {"experiment": {"task_num": 6}},
        },
    )
    (tmp_path / "requests.jsonl").write_text(
        "".join(json.dumps(asdict(fact)) + "\n" for fact in facts), encoding="utf-8"
    )
    return tmp_path


def test_selects_by_start_retains_failures_and_excludes_other_sessions(run: Path) -> None:
    summary = summarize_first_started(run, 4)
    assert [task["instance_id"] for task in summary["selected_tasks"]] == ["task-3", "task-1", "task-5", "task-4"]
    assert summary["tasks"]["completed"] == summary["tasks"]["failed"] == 2
    assert summary["tasks"]["with_patch"] == 1
    assert summary["tasks"]["duration_seconds"]["mean"] == pytest.approx((30 + 21 + 8 + 4) / 4)
    assert summary["requests"]["requests"] == 4
    assert summary["requests"]["input_tokens"] == 40
    assert summary["requests"]["output_tokens"] == 16
    assert summary["requests"]["ttft_seconds"]["mean"] == pytest.approx(0.1)
    assert summary["selection"]["mode"] == "first_started"
    assert summary["selection"]["selected_task_count"] == 4
    assert summary["selection"]["excluded_task_count"] == 2


def test_wall_uses_latest_selected_finish_instead_of_last_start_or_whole_run(run: Path) -> None:
    summary = summarize_first_started(run, 4)
    assert summary["run_wall_time_seconds"] == 30
    assert summary["measurement_window"]["started_at"] == _timestamp(0)
    assert summary["measurement_window"]["finished_at"] == _timestamp(30)
    assert summary["request_throughput_per_second"] == pytest.approx(4 / 30)
    assert summary["input_token_throughput_per_second"] == pytest.approx(40 / 30)
    assert summary["output_token_throughput_per_second"] == pytest.approx(16 / 30)


def test_selection_compares_instants_with_different_utc_offsets(run: Path) -> None:
    path = run / "tasks/task-3/result.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    task["started_at"] = "2026-01-01T08:00:00+08:00"
    atomic_write_json(path, task)
    summary = summarize_first_started(run, 1)
    assert summary["selected_tasks"][0]["instance_id"] == "task-3"
    assert summary["run_wall_time_seconds"] == 30


def test_cli_outputs_metrics_and_auditable_json(run: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(run), "--count", "4", "--format", "metrics"]) == 0
    metrics = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines())
    assert metrics["completed_tasks"] == metrics["failed_tasks"] == "2"
    assert metrics["requests"] == "4"
    assert metrics["output_tokens"] == "16"
    assert metrics["run_wall_time_seconds"] == "30.0"
    assert metrics["vllm_prefix_cache_hit_rate"] == "None"
    assert metrics["vllm_decode_time_mean_seconds"] == "None"
    output = run / "performance/first-started/summary.json"
    assert main([str(run), "--count", "4", "--output", str(output)]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["selected_tasks"][0]["started_at"] == _timestamp(0)
    assert summary["selection"]["includes_failed_tasks"] is True
    metrics_path = output.with_suffix(".txt")
    assert main([str(run), "--count", "4", "--format", "metrics", "--output", str(metrics_path)]) == 0
    assert "run_wall_time_seconds: 30.0" in metrics_path.read_text(encoding="utf-8")
    assert main([str(run), "--count", "4"]) == 0
    assert json.loads(capsys.readouterr().out)["selection"]["selected_task_count"] == 4


def test_failed_task_without_requests_keeps_its_place(run: Path) -> None:
    path = run / "requests.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows if row["session_id"] != "session-1"), encoding="utf-8"
    )
    summary = summarize_first_started(run, 2)
    assert [task["instance_id"] for task in summary["selected_tasks"]] == ["task-3", "task-1"]
    assert summary["tasks"]["failed"] == 1
    assert summary["requests"]["requests"] == 1


@pytest.mark.parametrize("count", [0, -1, 7])
def test_rejects_invalid_or_insufficient_count(run: Path, count: int) -> None:
    with pytest.raises(ValueError, match="--count must be at least 1|Requested 7 started tasks, found 6"):
        summarize_first_started(run, count)


def test_requires_finalized_run_instead_of_sorting_only_already_finished_tasks(run: Path) -> None:
    path = run / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(status="running", finished_at=None)
    atomic_write_json(path, manifest)
    with pytest.raises(ValueError, match="must be finalized"):
        summarize_first_started(run, 4)


def test_rejects_missing_results_instead_of_backfilling_later_starts(run: Path) -> None:
    (run / "tasks/task-3/result.json").unlink()
    with pytest.raises(ValueError, match="Task index and result IDs differ"):
        summarize_first_started(run, 4)


def test_rejects_incomplete_index(run: Path) -> None:
    path = run / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["config"]["experiment"]["task_num"] = 7
    atomic_write_json(path, manifest)
    with pytest.raises(ValueError, match="expected configured task_num=7"):
        summarize_first_started(run, 4)


@pytest.mark.parametrize(
    "field,value", [("started_at", ""), ("started_at", "2026-01-01T00:00:00"), ("finished_at", "")]
)
def test_rejects_missing_or_naive_task_timestamps(run: Path, field: str, value: str) -> None:
    path = run / "tasks/task-3/result.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    task[field] = value
    atomic_write_json(path, task)
    with pytest.raises(ValueError, match="must be an ISO 8601 timestamp with a UTC offset"):
        summarize_first_started(run, 4)


def test_rejects_finish_before_start(run: Path) -> None:
    path = run / "tasks/task-1/result.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    task["finished_at"] = _timestamp(0)
    atomic_write_json(path, task)
    with pytest.raises(ValueError, match="finished_at precedes started_at"):
        summarize_first_started(run, 4)


def test_rejects_shared_sessions_that_would_include_unselected_requests(run: Path) -> None:
    path = run / "tasks/task-0/result.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    task["session_id"] = "session-3"
    atomic_write_json(path, task)
    with pytest.raises(ValueError, match="sessions must be nonempty and unique"):
        summarize_first_started(run, 4)


def test_rejects_duplicate_index_ids(run: Path) -> None:
    path = run / "task_index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["tasks"][1]["instance_id"] = index["tasks"][0]["instance_id"]
    atomic_write_json(path, index)
    with pytest.raises(ValueError, match="Duplicate instance_id"):
        summarize_first_started(run, 4)


def test_cli_reports_missing_request_trace_without_creating_output(
    run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (run / "requests.jsonl").unlink()
    output = run / "summary.json"
    with pytest.raises(SystemExit) as exc:
        main([str(run), "--count", "4", "--output", str(output)])
    assert exc.value.code == 1
    assert "Request trace missing" in capsys.readouterr().err
    assert not output.exists()


def test_requires_explicit_count(run: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        main([str(run)])
    assert exc.value.code == 2
