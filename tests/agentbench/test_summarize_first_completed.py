# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

import json
from dataclasses import asdict
from pathlib import Path

import pytest

import swebench_window
from agentinfer.agentbench.benchkit.artifacts.task_result import AgentIdentity, TaskResultArtifact
from agentinfer.agentbench.benchkit.common import atomic_write_json
from agentinfer.agentbench.benchkit.metrics.request import derive_session_topology
from agentinfer.agentbench.request_proxy.request_trace import RequestFact
from tests.helpers.marks import test_marks
from tools.summarize_first_completed import main, summarize_first_completed

pytestmark = test_marks(hardware="cpu", ci="ready")


def _timestamp(second: int) -> str:
    return f"2026-01-01T00:00:{second:02d}+00:00"


def _write_task(
    run_dir: Path, position: int, start: int, finish: int, outcome: str = "completed", *, has_patch: bool = False
) -> None:
    instance = f"task-{position}"
    session = f"session-{position}"
    result = TaskResultArtifact(
        schema_version="1",
        instance_id=instance,
        session_id=session,
        agent=AgentIdentity("mock", "mock"),
        outcome=outcome,
        termination_reason="timeout" if outcome == "failed" else None,
        duration_seconds=float(finish - start),
        has_patch=has_patch,
        patch_bytes=int(has_patch),
        topology=derive_session_topology((), session),
        error=None,
        task_position=position,
        started_at=_timestamp(start),
        finished_at=_timestamp(finish),
    )
    output_dir = run_dir / "tasks" / instance
    output_dir.mkdir(parents=True)
    atomic_write_json(output_dir / "result.json", result.to_dict())


def _request(position: int, finished_at: int) -> RequestFact:
    return RequestFact(
        schema_version="1",
        run_id="run",
        request_id=f"request-{finished_at}",
        session_id=f"session-{position}",
        actor_id="agent",
        actor_role="main",
        started_at=_timestamp(finished_at - 1),
        finished_at=_timestamp(finished_at),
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


def test_cli_selects_by_completion_and_counts_all_requests_in_the_window(tmp_path: Path) -> None:
    _write_task(tmp_path, 0, 10, 25, has_patch=True)
    _write_task(tmp_path, 1, 10, 12, outcome="failed")
    _write_task(tmp_path, 2, 12, 15)
    _write_task(tmp_path, 3, 15, 18)
    _write_task(tmp_path, 4, 18, 20, has_patch=True)
    _write_task(tmp_path, 5, 20, 22)
    request_times = [(0, 13), (0, 24), (1, 11), (2, 15), (3, 18), (4, 20), (5, 22)]
    trace = tmp_path / "requests.jsonl"
    trace.write_text(
        "".join(json.dumps(asdict(_request(position, second))) + "\n" for position, second in request_times),
        encoding="utf-8",
    )
    output = tmp_path / "first-four.json"

    assert main([str(tmp_path), "--count", "4", "--window-throughput", "--output", str(output)]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert [task["instance_id"] for task in summary["selected_tasks"]] == ["task-2", "task-3", "task-4", "task-5"]
    assert summary["completed_tasks_available"] == 5
    assert summary["tasks"]["duration_seconds"]["mean"] == 2.5
    assert summary["requests"]["requests"] == 4
    assert summary["requests"]["output_tokens"] == 16
    window = summary["window_throughput"]
    assert window["finished_at"] == _timestamp(22)
    assert window["duration_seconds"] == 12
    assert window["requests"] == 6
    assert window["request_throughput_per_second"] == 0.5

    metrics_output = tmp_path / "first-four.txt"
    assert main([str(tmp_path), "--count", "4", "--format", "metrics", "--output", str(metrics_output)]) == 0
    metrics = dict(line.split(": ", 1) for line in metrics_output.read_text(encoding="utf-8").splitlines())
    assert metrics["completed_tasks"] == "4"
    assert metrics["failed_tasks"] == "0"
    assert metrics["tasks_with_patch"] == "1"
    assert metrics["run_wall_time_seconds"] == "12.0"
    assert metrics["requests"] == "4"
    assert float(metrics["request_throughput_per_second"]) == pytest.approx(4 / 12)
    assert metrics["vllm_prefix_cache_hit_rate"] == "None"
    assert metrics["vllm_decode_time_mean_seconds"] == "None"


@pytest.mark.parametrize("count_args", [[], ["--count", "2"]])
def test_accuracy_uses_the_same_window_with_failure_and_finish_time_ties(tmp_path: Path, count_args: list[str]) -> None:
    _write_task(tmp_path, 0, 10, 20)
    _write_task(tmp_path, 1, 10, 11, outcome="failed")
    _write_task(tmp_path, 2, 11, 13, has_patch=True)
    _write_task(tmp_path, 10, 11, 13, outcome="failed")
    (tmp_path / "tasks" / "task-2" / "model.patch").write_bytes(b"x")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"config": {"dataset": {"index_path": "instances.jsonl"}, "backend": {"model": "dsv4"}}}),
        encoding="utf-8",
    )
    (tmp_path / "requests.jsonl").write_text(
        "".join(json.dumps(asdict(_request(i, end))) + "\n" for i, end in [(0, 19), (1, 11), (2, 12), (10, 12)]),
        encoding="utf-8",
    )
    summary = summarize_first_completed(tmp_path, 2, include_failed=True, include_throughput=True)
    output = tmp_path / "evaluations" / "first-2"
    original_argv = swebench_window.sys.argv
    try:
        swebench_window.sys.argv = [
            "swebench_window.py",
            "prepare",
            "1",
            str(tmp_path),
            "--output-dir",
            str(output),
            *count_args,
        ]
        swebench_window.main()
    finally:
        swebench_window.sys.argv = original_argv
    selected = [task["instance_id"] for task in summary["selected_tasks"]]
    window = json.loads((output / "window.json").read_text(encoding="utf-8"))
    assert selected == ["task-1", "task-2"]
    assert [row["instance_id"] for row in window] == selected
    predictions = [json.loads(line) for line in (output / "predictions.jsonl").read_text().splitlines()]
    assert [(row["instance_id"], row["model_patch"]) for row in predictions] == [("task-2", "x")]
    assert summary["tasks"]["failed"] == 1
    assert summary["run_wall_time_seconds"] == 3
    selection = json.loads((output / "selection.json").read_text(encoding="utf-8"))
    assert selection["cutoff"] == _timestamp(13)
    assert selection["window_size"] == 2


@pytest.mark.parametrize("resolved", [0, 1])
def test_accuracy_reports_only_resolved_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], resolved: int
) -> None:
    dataset = tmp_path / "instances.jsonl"
    dataset.write_text("", encoding="utf-8")
    (tmp_path / "selection.json").write_text(
        json.dumps(
            {"dataset_index": str(dataset), "model_name": "dsv4", "evaluation_id": "first-2-test", "window_size": 2}
        ),
        encoding="utf-8",
    )
    (tmp_path / "predictions.jsonl").write_text(
        json.dumps({"instance_id": "task-2", "model_name_or_path": "dsv4", "model_patch": "x"}) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(swebench_window, "version", lambda _: "4.1.0")

    def harness(*args, **kwargs):
        (tmp_path / "dsv4.first-2-test.json").write_text(json.dumps({"resolved_instances": resolved}), encoding="utf-8")

    monkeypatch.setattr(swebench_window.subprocess, "run", harness)
    monkeypatch.setattr(swebench_window.sys, "argv", ["swebench_window.py", "evaluate", str(tmp_path)])
    swebench_window.main()
    output = capsys.readouterr().out
    assert output.splitlines() == [
        f"resolved_instances: {resolved}",
        f"报告 {tmp_path / 'dsv4.first-2-test.json'}",
    ]
    assert json.loads((tmp_path / "resolved-count.json").read_text(encoding="utf-8")) == {
        "resolved_instances": resolved
    }


def test_summary_reports_insufficient_completed_tasks(tmp_path: Path) -> None:
    _write_task(tmp_path, 0, 0, 2)
    _write_task(tmp_path, 1, 0, 1, outcome="failed")
    with pytest.raises(ValueError, match="Requested 2 completed tasks, found 1"):
        summarize_first_completed(tmp_path, 2)


def test_include_failed_selects_earliest_finishes_across_outcomes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_task(tmp_path, 0, 10, 19)
    _write_task(tmp_path, 1, 10, 11, outcome="failed")
    _write_task(tmp_path, 2, 11, 13)
    _write_task(tmp_path, 3, 13, 14, outcome="failed")
    _write_task(tmp_path, 4, 14, 16)
    _write_task(tmp_path, 5, 16, 20, outcome="failed")
    request_times = [(0, 12), (0, 19), (1, 11), (2, 13), (3, 14), (4, 16), (5, 20)]
    (tmp_path / "requests.jsonl").write_text(
        "".join(json.dumps(asdict(_request(position, second))) + "\n" for position, second in request_times),
        encoding="utf-8",
    )

    args = [str(tmp_path), "--count", "4", "--include-failed"]
    assert main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert [task["instance_id"] for task in summary["selected_tasks"]] == ["task-1", "task-2", "task-3", "task-4"]
    assert summary["selected_tasks"][0]["termination_reason"] == "timeout"
    assert summary["tasks"]["duration_seconds"]["mean"] == 1.5

    assert main([*args, "--format", "metrics"]) == 0
    metrics = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines())
    assert metrics["completed_tasks"] == "2"
    assert metrics["failed_tasks"] == "2"
    assert metrics["run_wall_time_seconds"] == "6.0"
    assert metrics["requests"] == "4"
