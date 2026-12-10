# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Show run metrics, earliest task results, or tasks matched to a baseline run."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from agentinfer.agentbench.agents.contracts import AgentRunOutcome
from agentinfer.agentbench.benchkit.artifacts.task_index import load_task_results
from agentinfer.agentbench.benchkit.artifacts.task_result import TaskResultArtifact
from agentinfer.agentbench.benchkit.common import atomic_write_json, write_text
from agentinfer.agentbench.benchkit.compare import _METRIC_SPECS, _VLLM_COMPONENTS, _extract, load_summary
from agentinfer.agentbench.benchkit.metrics.request import RequestMetrics, aggregate_request_metrics, latency_stats
from agentinfer.agentbench.request_proxy.request_trace import RequestFact, load_request_facts


def _timestamp(value: str, field: str) -> datetime:
    message = f"{field} must be an ISO 8601 timestamp with a UTC offset, got {value!r}"
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(message) from exc
    if timestamp.utcoffset() is None:
        raise ValueError(message)
    return timestamp


def _throughput(requests: RequestMetrics, seconds: float) -> dict[str, float]:
    return {
        "request_throughput_per_second": requests.requests / seconds,
        "input_token_throughput_per_second": requests.input_tokens / seconds,
        "output_token_throughput_per_second": requests.output_tokens / seconds,
    }


def _window_throughput(
    facts: list[RequestFact], start: datetime, cutoff: datetime, seconds: float
) -> dict[str, object]:
    requests = aggregate_request_metrics(
        fact for fact in facts if start <= _timestamp(fact.finished_at, f"{fact.request_id}.finished_at") <= cutoff
    )
    return {
        "started_at": start.isoformat(),
        "finished_at": cutoff.isoformat(),
        "duration_seconds": seconds,
        "requests": requests.requests,
        "input_tokens": requests.input_tokens,
        "output_tokens": requests.output_tokens,
        **_throughput(requests, seconds),
    }


def summarize_first_completed(
    run_dir: Path,
    count: int,
    *,
    include_failed: bool = False,
    window_throughput: bool = False,
    include_throughput: bool = False,
) -> dict[str, object]:
    """Aggregate task and request metrics by task finish time."""
    if count < 1:
        raise ValueError("--count must be at least 1")

    tasks = load_task_results(run_dir)
    completed = [task for task in tasks if task.outcome == AgentRunOutcome.COMPLETED]
    eligible = tasks if include_failed else completed
    if len(eligible) < count:
        task_type = "finished" if include_failed else "completed"
        raise ValueError(f"Requested {count} {task_type} tasks, found {len(eligible)} in {run_dir}")

    finished_tasks = [(_timestamp(task.finished_at, f"{task.instance_id}.finished_at"), task) for task in eligible]
    finished_tasks.sort(key=lambda row: (row[0], row[1].task_position, row[1].instance_id))
    selected = finished_tasks[:count]
    return _summarize_selected(
        run_dir, tasks, selected, window_throughput=window_throughput, include_throughput=include_throughput
    )


def _summarize_selected(
    run_dir: Path,
    tasks: list[TaskResultArtifact],
    selected: list[tuple[datetime, TaskResultArtifact]],
    *,
    window_throughput: bool = False,
    include_throughput: bool = False,
    timing_metadata: bool = False,
) -> dict[str, object]:
    completed = [task for task in tasks if task.outcome == AgentRunOutcome.COMPLETED]
    selected_completed = sum(task.outcome == AgentRunOutcome.COMPLETED for _, task in selected)
    session_ids = {task.session_id for _, task in selected}

    trace_path = run_dir / "requests.jsonl"
    if not trace_path.is_file():
        raise FileNotFoundError(f"Request trace missing: {trace_path}")
    facts = load_request_facts(trace_path)
    requests = aggregate_request_metrics(fact for fact in facts if fact.session_id in session_ids)
    summary: dict[str, object] = {
        "run_dir": str(run_dir),
        "completed_tasks_available": len(completed),
        "tasks": {
            "completed": selected_completed,
            "failed": len(selected) - selected_completed,
            "with_patch": sum(task.has_patch for _, task in selected),
            "duration_seconds": asdict(latency_stats([task.duration_seconds for _, task in selected])),
        },
        "selected_tasks": [
            {
                "instance_id": task.instance_id,
                "task_position": task.task_position,
                "session_id": task.session_id,
                "outcome": task.outcome,
                "termination_reason": task.termination_reason,
                "finished_at": finished_at.isoformat(),
                "duration_seconds": task.duration_seconds,
            }
            for finished_at, task in selected
        ],
        "requests": asdict(requests),
    }
    if include_throughput or window_throughput:
        start = min(_timestamp(task.started_at, f"{task.instance_id}.started_at") for task in tasks)
        cutoff = max(finished_at for finished_at, _ in selected)
        seconds = (cutoff - start).total_seconds()
        if seconds <= 0:
            raise ValueError("The request window must have a positive duration")
        if include_throughput:
            summary.update(run_wall_time_seconds=seconds, **_throughput(requests, seconds))
        if timing_metadata:
            summary["measurement_window"] = {
                "started_at": start.isoformat(),
                "finished_at": cutoff.isoformat(),
                "duration_seconds": seconds,
                "origin": "earliest_task_started_at_in_target_run",
                "cutoff": "latest_selected_task_finished_at",
                "request_scope": "selected_task_sessions",
            }
        if window_throughput:
            summary["window_throughput"] = _window_throughput(facts, start, cutoff, seconds)
    return summary


def _load_finalized_tasks(run_dir: Path) -> list[TaskResultArtifact]:
    """Require a complete task index, including failed tasks, for offline matching."""
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("status") != "completed" or not manifest.get("finished_at"):
        raise ValueError(f"Run must be finalized with status=completed before task matching: {run_dir}")
    index = json.loads((run_dir / "task_index.json").read_text(encoding="utf-8"))
    if not isinstance(index, dict) or index.get("schema_version") != "1":
        raise ValueError(f"Unsupported task index: {run_dir}")
    if index.get("run_id") != manifest.get("run_id"):
        raise ValueError(f"Task index and manifest identify different runs: {run_dir}")
    rows = index.get("tasks")
    if (
        not isinstance(rows, list)
        or not rows
        or any(
            not isinstance(row, dict) or not isinstance(row.get("instance_id"), str) or not row["instance_id"]
            for row in rows
        )
    ):
        raise ValueError(f"Task index must contain nonempty instance IDs: {run_dir}")
    ids = [row["instance_id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError(f"Duplicate instance_id in task index: {run_dir}")
    planned = manifest.get("config", {}).get("experiment", {}).get("task_num")
    if planned is not None and (type(planned) is not int or planned < 1 or planned != len(ids)):
        raise ValueError(f"Task index has {len(ids)} tasks, expected configured task_num={planned}: {run_dir}")
    tasks = load_task_results(run_dir)
    by_id = {task.instance_id: task for task in tasks}
    if len(by_id) != len(tasks):
        raise ValueError(f"Duplicate instance_id in task results: {run_dir}")
    if set(by_id) != set(ids):
        raise ValueError(f"Task index and result IDs differ: {run_dir}")
    if len({task.session_id for task in tasks}) != len(tasks) or any(not task.session_id for task in tasks):
        raise ValueError(f"Task sessions must be nonempty and unique for request attribution: {run_dir}")
    for row in rows:
        task = by_id[row["instance_id"]]
        if task.outcome not in {"completed", "failed"} or row.get("outcome") != task.outcome:
            raise ValueError(f"Task index/result status is not a consistent terminal outcome: {task.instance_id}")
    return [by_id[instance_id] for instance_id in ids]


def summarize_matching_tasks(run_dir: Path, reference_run: Path) -> dict[str, object]:
    """Match the reference's entire task set by instance ID, irrespective of outcomes."""
    reference = _load_finalized_tasks(reference_run)
    tasks = _load_finalized_tasks(run_dir)
    by_id = {task.instance_id: task for task in tasks}
    requested = [task.instance_id for task in reference]
    missing = [instance_id for instance_id in requested if instance_id not in by_id]
    if missing:
        raise ValueError(f"Target run is missing {len(missing)} reference task IDs: {', '.join(missing)}")
    # Preserve baseline order for auditing. The cutoff is the latest selected finish.
    selected = [
        (_timestamp(by_id[instance_id].finished_at, f"{instance_id}.finished_at"), by_id[instance_id])
        for instance_id in requested
    ]
    summary = _summarize_selected(run_dir, tasks, selected, include_throughput=True, timing_metadata=True)
    summary["selection"] = {
        "mode": "match_run",
        "reference_run": str(reference_run.resolve()),
        "reference_task_count": len(requested),
        "selected_task_count": len(selected),
        "target_task_count": len(tasks),
        "excluded_task_count": len(tasks) - len(selected),
        "reference_instance_ids": requested,
        "includes_failed_tasks": True,
    }
    return summary


def _render_metrics(summary: dict[str, object]) -> str:
    # Reuse this branch's compare metric definitions, including unavailable fields.
    values = {label: _extract(summary, path) for label, path in _METRIC_SPECS}
    vllm = summary.get("vllm")
    if not isinstance(vllm, dict) or vllm.get("available"):
        values.update(
            {
                f"vllm_{name}_mean_seconds": _extract(summary, ("vllm", "latency_breakdown_seconds", name, "mean"))
                for name in _VLLM_COMPONENTS
            }
        )
    lines = [f"{name}: {value}" for name, value in values.items()]
    window = summary.get("window_throughput")
    if isinstance(window, dict):
        lines.extend(f"window_{name}: {value}" for name, value in window.items())
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="AgentBench run directory")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--count", type=int, help="Number of tasks to select by finish time (omit for whole-run metrics)"
    )
    selection.add_argument(
        "--match-run",
        type=Path,
        help="Select all instance IDs from this finalized baseline run, including failed tasks",
    )
    parser.add_argument("--include-failed", action="store_true", help="Count failed and timed-out tasks toward --count")
    parser.add_argument("--format", choices=("json", "metrics"), default="json", help="Output JSON or compare metrics")
    parser.add_argument("--output", type=Path, help="Write to this path instead of stdout")
    parser.add_argument(
        "--window-throughput",
        action="store_true",
        help="Include all requests that finish between the first task start and the selected cutoff",
    )
    args = parser.parse_args(argv)
    if args.match_run is not None and args.window_throughput:
        parser.error("--window-throughput includes other tasks and cannot be combined with --match-run")
    if (
        args.count is None
        and args.match_run is None
        and (args.format != "metrics" or args.window_throughput or args.include_failed)
    ):
        parser.error("--count or --match-run is required unless displaying whole-run metrics")
    try:
        if args.match_run is not None:
            summary = summarize_matching_tasks(args.run_dir, args.match_run)
        elif args.count is None:
            summary = load_summary(args.run_dir)
        else:
            summary = summarize_first_completed(
                args.run_dir,
                args.count,
                include_failed=args.include_failed,
                window_throughput=args.window_throughput,
                include_throughput=args.format == "metrics",
            )
        if args.format == "metrics":
            output = _render_metrics(summary)
            if args.output is None:
                print(output, end="")
            else:
                write_text(args.output, output)
        elif args.output is None:
            print(json.dumps(summary, indent=2))
        else:
            atomic_write_json(args.output, summary)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
