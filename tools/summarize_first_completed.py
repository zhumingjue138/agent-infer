# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Show one AgentBench run's metrics or summarize its earliest task results."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from agentinfer.agentbench.agents.contracts import AgentRunOutcome
from agentinfer.agentbench.benchkit.artifacts.task_index import load_task_results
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
        cutoff = selected[-1][0]
        seconds = (cutoff - start).total_seconds()
        if seconds <= 0:
            raise ValueError("The request window must have a positive duration")
        if include_throughput:
            summary.update(run_wall_time_seconds=seconds, **_throughput(requests, seconds))
        if window_throughput:
            summary["window_throughput"] = _window_throughput(facts, start, cutoff, seconds)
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
    parser.add_argument(
        "--count", type=int, help="Number of tasks to select by finish time (omit for whole-run metrics)"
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
    if args.count is None and (args.format != "metrics" or args.window_throughput or args.include_failed):
        parser.error("--count is required unless displaying whole-run metrics")
    try:
        if args.count is None:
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
