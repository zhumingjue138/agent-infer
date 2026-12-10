# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

import swebench_window
from agentinfer.agentbench.benchkit.artifacts.task_result import AgentIdentity, TaskResultArtifact
from agentinfer.agentbench.benchkit.common import atomic_write_json
from agentinfer.agentbench.benchkit.metrics.request import derive_session_topology
from agentinfer.agentbench.request_proxy.request_trace import RequestFact
from tests.helpers.marks import test_marks
from tools.summarize_first_completed import main, summarize_first_completed
from tools.summarize_matching_tasks import main as match_main, summarize_matching_tasks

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


def test_accuracy_reports_both_denominators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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
        (tmp_path / "dsv4.first-2-test.json").write_text(
            json.dumps({"resolved_instances": 1, "empty_patch_instances": 0, "error_instances": 0}), encoding="utf-8"
        )

    monkeypatch.setattr(swebench_window.subprocess, "run", harness)
    monkeypatch.setattr(swebench_window.sys, "argv", ["swebench_window.py", "evaluate", str(tmp_path)])
    swebench_window.main()
    output = capsys.readouterr().out
    assert "1/1 = 100.00%" in output
    assert "1/2 = 50.00%" in output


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


def _finalize_match_fixture(run: Path) -> None:
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in (run / "tasks").glob("*/result.json")]
    rows.sort(key=lambda row: row["task_position"])
    atomic_write_json(
        run / "manifest.json",
        {
            "schema_version": "1",
            "run_id": run.name,
            "status": "completed",
            "created_at": _timestamp(0),
            "finished_at": _timestamp(40),
            "config": {"experiment": {"task_num": len(rows)}},
        },
    )
    atomic_write_json(
        run / "task_index.json",
        {
            "schema_version": "1",
            "run_id": run.name,
            "tasks": [
                {key: row[key] for key in ("instance_id", "session_id", "task_position", "outcome")} for row in rows
            ],
        },
    )


def _matched_runs(tmp_path: Path) -> tuple[Path, Path]:
    baseline = tmp_path / "baseline"
    target = tmp_path / "ttl"
    reference_specs = [(0, 18, "completed"), (0, 12, "failed"), (12, 22, "completed"), (18, 29, "failed")]
    for i, (start, end, outcome) in enumerate(reference_specs):
        _write_task(baseline, i, start, end, outcome)
    target_specs = [
        (12, 29, "failed"),
        (12, 18, "completed"),
        (18, 22, "completed"),
        (22, 24, "completed"),
        (0, 11, "completed"),
        (0, 12, "completed"),
    ]
    for i, (start, end, outcome) in enumerate(target_specs):
        _write_task(target, i, start, end, outcome)
        path = target / "tasks" / f"task-{i}" / "result.json"
        row = json.loads(path.read_text(encoding="utf-8"))
        row["task_position"] = [5, 4, 3, 2, 0, 1][i]
        row["session_id"] = f"ttl-session-{i}"
        row["topology"]["session_id"] = row["session_id"]
        atomic_write_json(path, row)
    reference_facts = [_request(i, end - 1) for i, (_, end, _) in enumerate(reference_specs)]
    target_facts = [
        replace(
            _request(i, end),
            session_id=f"ttl-session-{i}",
            started_at=_timestamp(end - latency),
            latency_seconds=float(latency),
            ttft_seconds=ttft,
            input_tokens=10 if i < 4 else 10000,
            output_tokens=4 if i < 4 else 4000,
        )
        for i, (end, latency, ttft) in enumerate(
            [(28, 5, 0.1), (17, 2, 0.2), (21, 2, 0.3), (23, 1, 0.4), (10, 10, 0.9), (11, 11, 0.9)]
        )
    ]
    for run, facts in [(baseline, reference_facts), (target, target_facts)]:
        (run / "requests.jsonl").write_text(
            "".join(json.dumps(asdict(fact)) + "\n" for fact in facts), encoding="utf-8"
        )
        _finalize_match_fixture(run)
    return baseline, target


def test_match_run_selects_baseline_ids_not_earliest_finishes_and_uses_target_sessions(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    old = summarize_first_completed(target, 4, include_failed=True)
    assert {row["instance_id"] for row in old["selected_tasks"]} == {"task-4", "task-5", "task-1", "task-2"}
    output = tmp_path / "matched.json"
    assert match_main([str(target), "--match-run", str(baseline), "--output", str(output)]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert [row["instance_id"] for row in summary["selected_tasks"]] == ["task-0", "task-1", "task-2", "task-3"]
    assert [row["task_position"] for row in summary["selected_tasks"]] == [5, 4, 3, 2]
    assert [row["session_id"] for row in summary["selected_tasks"]] == [f"ttl-session-{i}" for i in range(4)]
    assert summary["tasks"]["completed"] == 3
    assert summary["tasks"]["failed"] == 1
    assert summary["requests"]["requests"] == 4
    assert summary["requests"]["input_tokens"] == 40
    assert summary["requests"]["output_tokens"] == 16
    assert summary["requests"]["latency_seconds"]["mean"] == 2.5
    assert summary["requests"]["ttft_seconds"]["mean"] == pytest.approx(0.25)
    assert summary["run_wall_time_seconds"] == 29
    assert summary["output_token_throughput_per_second"] == pytest.approx(16 / 29)
    assert summary["measurement_window"]["started_at"] == _timestamp(0)
    assert summary["measurement_window"]["finished_at"] == _timestamp(29)
    assert summary["selection"]["reference_task_count"] == summary["selection"]["selected_task_count"] == 4
    assert summary["selection"]["target_task_count"] == 6
    assert summary["selection"]["excluded_task_count"] == 2


def test_match_run_has_the_same_metric_format_and_can_use_baseline_itself(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline, target = _matched_runs(tmp_path)
    source = summarize_matching_tasks(baseline, baseline)
    assert source["tasks"]["completed"] == source["tasks"]["failed"] == 2
    assert source["selection"]["excluded_task_count"] == 0
    assert match_main([str(target), "--match-run", str(baseline), "--format", "metrics"]) == 0
    metrics = dict(line.split(": ", 1) for line in capsys.readouterr().out.splitlines())
    assert metrics["completed_tasks"] == "3"
    assert metrics["failed_tasks"] == "1"
    assert metrics["requests"] == "4"
    assert metrics["output_tokens"] == "16"
    assert metrics["run_wall_time_seconds"] == "29.0"
    assert metrics["vllm_prefix_cache_hit_rate"] == "None"


def test_match_run_reports_missing_ids_without_backfilling(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    (target / "tasks" / "task-0" / "result.json").unlink()
    _finalize_match_fixture(target)
    with pytest.raises(ValueError, match="missing 1 reference task IDs: task-0"):
        summarize_matching_tasks(target, baseline)


@pytest.mark.parametrize("side", ["baseline", "target"])
def test_match_run_requires_both_runs_to_be_finalized(tmp_path: Path, side: str) -> None:
    baseline, target = _matched_runs(tmp_path)
    run = baseline if side == "baseline" else target
    path = run / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(status="running", finished_at=None)
    atomic_write_json(path, manifest)
    with pytest.raises(ValueError, match="must be finalized"):
        summarize_matching_tasks(target, baseline)


def test_match_run_rejects_incomplete_reference_task_set(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = baseline / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["config"]["experiment"]["task_num"] = 5
    atomic_write_json(path, manifest)
    with pytest.raises(ValueError, match="expected configured task_num=5"):
        summarize_matching_tasks(target, baseline)


def test_match_run_rejects_duplicate_reference_ids(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = baseline / "task_index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["tasks"][1]["instance_id"] = index["tasks"][0]["instance_id"]
    atomic_write_json(path, index)
    with pytest.raises(ValueError, match="Duplicate instance_id in task index"):
        summarize_matching_tasks(target, baseline)


def test_match_run_rejects_shared_sessions_that_would_mix_unselected_requests(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = target / "tasks" / "task-4" / "result.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["session_id"] = "ttl-session-0"
    atomic_write_json(path, row)
    _finalize_match_fixture(target)
    with pytest.raises(ValueError, match="sessions must be nonempty and unique"):
        summarize_matching_tasks(target, baseline)


def test_match_run_requires_the_raw_request_trace(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    (target / "requests.jsonl").unlink()
    with pytest.raises(FileNotFoundError, match="Request trace missing"):
        summarize_matching_tasks(target, baseline)


@pytest.mark.parametrize("extra", [["--count", "4"], ["--window-throughput"]])
def test_match_run_rejects_conflicting_selection_or_all_traffic_window(
    tmp_path: Path,
    extra: list[str],
) -> None:
    baseline, target = _matched_runs(tmp_path)
    with pytest.raises(SystemExit) as exc:
        match_main([str(target), "--match-run", str(baseline), *extra])
    assert exc.value.code == 2


def test_match_run_rejects_missing_selected_finish_time(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = target / "tasks" / "task-0" / "result.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["finished_at"] = ""
    atomic_write_json(path, row)
    with pytest.raises(ValueError, match="must be an ISO 8601 timestamp"):
        summarize_matching_tasks(target, baseline)


def test_match_run_rejects_nonterminal_reference_task(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = baseline / "tasks" / "task-0" / "result.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["outcome"] = "running"
    atomic_write_json(path, row)
    _finalize_match_fixture(baseline)
    with pytest.raises(ValueError, match="consistent terminal outcome"):
        summarize_matching_tasks(target, baseline)


def test_match_run_uses_the_baseline_finish_window_not_the_target_finish_window(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    original = summarize_first_completed(baseline, 2, include_failed=True, include_throughput=True)
    source = summarize_matching_tasks(baseline, baseline, reference_count=2)
    summary = summarize_matching_tasks(target, baseline, reference_count=2)
    ids = [task["instance_id"] for task in original["selected_tasks"]]
    assert ids == ["task-1", "task-0"]
    assert [task["instance_id"] for task in source["selected_tasks"]] == ids
    assert [task["instance_id"] for task in summary["selected_tasks"]] == ids
    assert [task["session_id"] for task in summary["selected_tasks"]] == ["ttl-session-1", "ttl-session-0"]
    assert source["requests"] == original["requests"]
    assert source["tasks"] == original["tasks"]
    assert source["run_wall_time_seconds"] == original["run_wall_time_seconds"] == 18
    assert summary["tasks"]["completed"] == summary["tasks"]["failed"] == 1
    assert summary["requests"]["requests"] == 2
    assert summary["requests"]["input_tokens"] == 20
    assert summary["requests"]["output_tokens"] == 8
    assert summary["run_wall_time_seconds"] == 29
    assert summary["output_token_throughput_per_second"] == pytest.approx(8 / 29)
    assert summary["selection"]["reference_total_task_count"] == 4
    assert summary["selection"]["reference_task_count"] == 2
    assert summary["selection"]["reference_selection"] == "first_completed"


def test_match_run_reference_window_cli_writes_matching_ids(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    output = tmp_path / "reference-window.json"
    assert (
        match_main([str(target), "--match-run", str(baseline), "--reference-count", "2", "--output", str(output)]) == 0
    )
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["selection"]["reference_instance_ids"] == ["task-1", "task-0"]
    assert summary["selection"]["selected_task_count"] == 2
    assert summary["selection"]["excluded_task_count"] == 4


def test_match_run_reference_window_breaks_finish_ties_like_the_original_tool(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = baseline / "tasks" / "task-0" / "result.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row.update(finished_at=_timestamp(12), duration_seconds=12.0)
    atomic_write_json(path, row)
    original = summarize_first_completed(baseline, 1, include_failed=True)
    summary = summarize_matching_tasks(target, baseline, reference_count=1)
    assert [task["instance_id"] for task in original["selected_tasks"]] == ["task-0"]
    assert summary["selection"]["reference_instance_ids"] == ["task-0"]


@pytest.mark.parametrize("count", [0, -1, 5])
def test_match_run_rejects_invalid_or_insufficient_reference_count(tmp_path: Path, count: int) -> None:
    baseline, target = _matched_runs(tmp_path)
    with pytest.raises(
        ValueError, match="--reference-count must be at least 1|Requested 5 finished reference tasks, found 4"
    ):
        summarize_matching_tasks(target, baseline, reference_count=count)


def test_match_run_reference_window_does_not_require_unselected_ids_in_target(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    (target / "tasks" / "task-3" / "result.json").unlink()
    _finalize_match_fixture(target)
    summary = summarize_matching_tasks(target, baseline, reference_count=2)
    assert summary["selection"]["reference_instance_ids"] == ["task-1", "task-0"]


def test_match_run_reference_window_still_rejects_missing_selected_ids(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    (target / "tasks" / "task-1" / "result.json").unlink()
    _finalize_match_fixture(target)
    with pytest.raises(ValueError, match="missing 1 reference task IDs: task-1"):
        summarize_matching_tasks(target, baseline, reference_count=2)


def test_match_run_reference_window_rejects_missing_reference_finish_time(tmp_path: Path) -> None:
    baseline, target = _matched_runs(tmp_path)
    path = baseline / "tasks" / "task-0" / "result.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["finished_at"] = ""
    atomic_write_json(path, row)
    with pytest.raises(ValueError, match="must be an ISO 8601 timestamp"):
        summarize_matching_tasks(target, baseline, reference_count=2)
