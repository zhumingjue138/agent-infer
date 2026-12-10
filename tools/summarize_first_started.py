# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Summarize performance for the first K tasks ordered by actual start time."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from agentinfer.agentbench.agents.contracts import AgentRunOutcome
from agentinfer.agentbench.benchkit.artifacts.task_index import load_task_results
from agentinfer.agentbench.benchkit.artifacts.task_result import TaskResultArtifact
from agentinfer.agentbench.benchkit.common import atomic_write_json, write_text
from agentinfer.agentbench.benchkit.compare import _METRIC_SPECS, _VLLM_COMPONENTS, _extract
from agentinfer.agentbench.benchkit.metrics.request import aggregate_request_metrics, latency_stats
from agentinfer.agentbench.request_proxy.request_trace import load_request_facts


def _timestamp(value: str, field: str) -> datetime:
    message = f"{field} must be an ISO 8601 timestamp with a UTC offset, got {value!r}"
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(message) from exc
    if timestamp.utcoffset() is None:
        raise ValueError(message)
    return timestamp


def _load_finalized_tasks(run_dir: Path) -> list[TaskResultArtifact]:
    """Reject partial runs that could omit an earlier-started, still-running task."""
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("status") != "completed" or not manifest.get("finished_at"):
        raise ValueError(f"Run must be finalized with status=completed before start-time selection: {run_dir}")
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
    return tasks


def summarize_first_started(run_dir: Path, count: int) -> dict[str, object]:
    """Select by started_at before aggregating, retaining failed and timed-out tasks."""
    if count < 1:
        raise ValueError("--count must be at least 1")
    tasks = _load_finalized_tasks(run_dir)
    if len(tasks) < count:
        raise ValueError(f"Requested {count} started tasks, found {len(tasks)} in {run_dir}")

    boundaries = []
    for task in tasks:
        started_at = _timestamp(task.started_at, f"{task.instance_id}.started_at")
        finished_at = _timestamp(task.finished_at, f"{task.instance_id}.finished_at")
        if finished_at < started_at:
            raise ValueError(f"{task.instance_id}.finished_at precedes started_at")
        boundaries.append((started_at, finished_at, task))
    boundaries.sort(key=lambda row: (row[0], row[2].task_position, row[2].instance_id))
    selected = boundaries[:count]
    start = selected[0][0]
    cutoff = max(finished_at for _, finished_at, _ in selected)
    seconds = (cutoff - start).total_seconds()
    if seconds <= 0:
        raise ValueError("The request window must have a positive duration")

    trace_path = run_dir / "requests.jsonl"
    if not trace_path.is_file():
        raise FileNotFoundError(f"Request trace missing: {trace_path}")
    session_ids = {task.session_id for _, _, task in selected}
    facts = load_request_facts(trace_path)
    requests = aggregate_request_metrics(fact for fact in facts if fact.session_id in session_ids)
    completed = sum(task.outcome == AgentRunOutcome.COMPLETED for _, _, task in selected)
    return {
        "run_dir": str(run_dir),
        "completed_tasks_available": sum(task.outcome == AgentRunOutcome.COMPLETED for task in tasks),
        "tasks": {
            "completed": completed,
            "failed": len(selected) - completed,
            "with_patch": sum(task.has_patch for _, _, task in selected),
            "duration_seconds": asdict(latency_stats([task.duration_seconds for _, _, task in selected])),
        },
        "selected_tasks": [
            {
                "instance_id": task.instance_id,
                "task_position": task.task_position,
                "session_id": task.session_id,
                "outcome": task.outcome,
                "termination_reason": task.termination_reason,
                "started_at": started_at.isoformat(),
                "finished_at": finished_at.isoformat(),
                "duration_seconds": task.duration_seconds,
            }
            for started_at, finished_at, task in selected
        ],
        "requests": asdict(requests),
        "run_wall_time_seconds": seconds,
        "request_throughput_per_second": requests.requests / seconds,
        "input_token_throughput_per_second": requests.input_tokens / seconds,
        "output_token_throughput_per_second": requests.output_tokens / seconds,
        "selection": {
            "mode": "first_started",
            "sort_keys": ["started_at", "task_position", "instance_id"],
            "selected_task_count": len(selected),
            "target_task_count": len(tasks),
            "excluded_task_count": len(tasks) - len(selected),
            "includes_failed_tasks": True,
        },
        "measurement_window": {
            "started_at": start.isoformat(),
            "finished_at": cutoff.isoformat(),
            "duration_seconds": seconds,
            "origin": "earliest_task_started_at_in_target_run",
            "cutoff": "latest_selected_task_finished_at",
            "request_scope": "selected_task_sessions",
        },
    }


def _render_metrics(summary: dict[str, object]) -> str:
    # Keep the existing compare format; whole-run-only backend metrics stay unavailable.
    values = {label: _extract(summary, path) for label, path in _METRIC_SPECS}
    values.update(
        {
            f"vllm_{name}_mean_seconds": _extract(summary, ("vllm", "latency_breakdown_seconds", name, "mean"))
            for name in _VLLM_COMPONENTS
        }
    )
    return "\n".join(f"{name}: {value}" for name, value in values.items()) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Finalized AgentBench run directory")
    parser.add_argument("--count", type=int, required=True, help="Number of tasks to select by started_at, e.g. 256")
    parser.add_argument("--format", choices=("json", "metrics"), default="json", help="Output JSON or compare metrics")
    parser.add_argument("--output", type=Path, help="Write to this path instead of stdout")
    args = parser.parse_args(argv)
    try:
        summary = summarize_first_started(args.run_dir, args.count)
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
