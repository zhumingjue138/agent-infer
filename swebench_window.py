# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Prepare, download images, and evaluate a frozen SWE-bench completion window."""

import argparse
import json
import subprocess
import sys
import uuid
from datetime import datetime
from importlib.metadata import version
from pathlib import Path


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_predictions(output):
    rows = [
        json.loads(line)
        for line in (output / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ids = [row["instance_id"] for row in rows]
    if not ids or len(ids) != len(set(ids)):
        raise SystemExit("predictions.jsonl 需要包含非空、无重复的任务清单")
    return rows


def prepare(args):
    if args.n <= 0:
        raise SystemExit("N 必须是正整数")
    run = args.run_dir.resolve()
    config = read_json(run / "manifest.json")["config"]
    limit = args.count if args.count is not None else 2 * args.n
    if limit <= 0:
        raise SystemExit("窗口任务数必须是正整数")
    tasks_dir = run / "tasks"
    if not tasks_dir.is_dir():
        raise SystemExit(f"找不到任务目录 {tasks_dir}")

    finished = []
    for path in tasks_dir.glob("*/result.json"):
        task = read_json(path)
        if task["outcome"] not in {"completed", "failed"}:
            continue
        timestamp = task.get("finished_at")
        if not timestamp:
            raise SystemExit(f"{path} 缺少 finished_at")
        end = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if end.utcoffset() is None:
            raise SystemExit(f"{path} 的 finished_at 缺少时区")
        position = task.get("task_position", -1)
        if not isinstance(position, int):
            raise SystemExit(f"{path} 的 task_position 必须是整数")
        finished.append((end, position, task["instance_id"], task, path))

    if len(finished) < limit:
        raise SystemExit(f"目前只有 {len(finished)} 个任务结束，需要 {limit} 个")
    window = sorted(finished, key=lambda item: item[:3])[:limit]
    if len({item[2] for item in window}) != limit:
        raise SystemExit("窗口内存在重复的 instance_id")

    predictions = []
    for _, _, instance_id, task, path in window:
        if task["outcome"] != "completed":
            continue
        patch_path = path.with_name("model.patch")
        patch = patch_path.read_bytes() if patch_path.is_file() else b""
        if len(patch) != task.get("patch_bytes", len(patch)):
            raise SystemExit(f"{patch_path} 与 result.json 的 patch_bytes 不符")
        if bool(patch) != task.get("has_patch", bool(patch)):
            raise SystemExit(f"{patch_path} 与 result.json 的 has_patch 不符")
        predictions.append(
            {
                "instance_id": instance_id,
                "model_name_or_path": config["backend"]["model"],
                "model_patch": patch.decode("utf-8"),
            }
        )
    if not predictions:
        raise SystemExit("窗口内没有 completed 任务")

    output = (args.output_dir or run / "evaluations" / f"first-{limit}").resolve()
    output.mkdir(parents=True, exist_ok=False)
    write_json(
        output / "window.json",
        [
            {
                "instance_id": iid,
                "task_position": pos,
                "session_id": task["session_id"],
                "finished_at": end.isoformat(),
                "outcome": task["outcome"],
            }
            for end, pos, iid, task, _ in window
        ],
    )
    (output / "predictions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in predictions), encoding="utf-8")
    write_json(
        output / "selection.json",
        {
            "source_run": str(run),
            "window_size": limit,
            "sort_order": ["finished_at", "task_position", "instance_id"],
            "cutoff": window[-1][0].isoformat(),
            "dataset_index": config["dataset"]["index_path"],
            "model_name": config["backend"]["model"],
            "evaluation_id": f"first-{limit}-{uuid.uuid4().hex[:12]}",
        },
    )
    print(f"窗口 {limit} 个，其中 completed {len(predictions)} 个", flush=True)
    print(f"评测目录 {output}", flush=True)


def pull_images(args):
    import docker

    predictions = read_predictions(args.eval_dir)
    images = list(
        dict.fromkeys(
            "swebench/sweb.eval.x86_64." + row["instance_id"].lower().replace("__", "_1776_") + ":latest"
            for row in predictions
        )
    )
    client = docker.from_env()
    client.ping()
    failed = []
    try:
        for number, image in enumerate(images, 1):
            print(f"[{number}/{len(images)}] {image}", flush=True)
            try:
                client.images.pull(image, platform="linux/amd64")
            except docker.errors.DockerException as exc:
                print(f"拉取失败 {exc}", file=sys.stderr, flush=True)
                failed.append(image)
    finally:
        client.close()
    if failed:
        raise SystemExit("这些镜像拉取失败\n" + "\n".join(failed))


def evaluate(args):
    if args.max_workers <= 0 or args.timeout <= 0:
        raise SystemExit("并发数和单用例超时必须大于零")
    installed = version("swebench")
    if installed != "4.1.0":
        raise SystemExit(f"需要 swebench==4.1.0，当前为 {installed}")
    output = args.eval_dir.resolve()
    selection = read_json(output / "selection.json")
    predictions = read_predictions(output)
    dataset = (args.dataset_index or Path(selection["dataset_index"])).resolve()
    if not dataset.is_file():
        raise SystemExit(f"找不到数据集 {dataset}，可用 --dataset-index 指定本地副本")

    subprocess.run(
        [
            sys.executable,
            "-u",
            "-m",
            "swebench.harness.run_evaluation",
            "--dataset_name",
            str(dataset),
            "--split",
            "test",
            "--predictions_path",
            "predictions.jsonl",
            "--instance_ids",
            *(row["instance_id"] for row in predictions),
            "--namespace",
            "swebench",
            "--cache_level",
            "instance",
            "--max_workers",
            str(args.max_workers),
            "--timeout",
            str(args.timeout),
            "--run_id",
            selection["evaluation_id"],
        ],
        cwd=output,
        check=True,
    )

    report_path = output / (selection["model_name"].replace("/", "__") + "." + selection["evaluation_id"] + ".json")
    report = read_json(report_path)
    resolved = report["resolved_instances"]
    window_size = selection["window_size"]
    print(f"completed 子集精度 {resolved}/{len(predictions)} = {resolved / len(predictions):.2%}")
    print(f"整个窗口解决率 {resolved}/{window_size} = {resolved / window_size:.2%}")
    print(f"空补丁 {report['empty_patch_instances']}，评测错误 {report['error_instances']}")
    print(f"报告 {report_path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    prepare_parser = commands.add_parser("prepare", help="冻结最早结束的任务及其中 completed 的补丁，默认取 2N 个")
    prepare_parser.add_argument("n", type=int)
    prepare_parser.add_argument("run_dir", type=Path)
    prepare_parser.add_argument("--output-dir", type=Path)
    prepare_parser.add_argument("--count", type=int, help="窗口任务数，默认 2N")
    prepare_parser.set_defaults(action=prepare)

    pull_parser = commands.add_parser("pull", help="只下载清单对应的任务镜像")
    pull_parser.add_argument("eval_dir", type=Path)
    pull_parser.set_defaults(action=pull_images)

    eval_parser = commands.add_parser("evaluate", help="只评测已冻结的任务清单")
    eval_parser.add_argument("eval_dir", type=Path)
    eval_parser.add_argument("--dataset-index", type=Path)
    eval_parser.add_argument("--max-workers", type=int, default=16)
    eval_parser.add_argument("--timeout", type=int, default=3600)
    eval_parser.set_defaults(action=evaluate)

    args = parser.parse_args()
    args.action(args)


if __name__ == "__main__":
    main()
