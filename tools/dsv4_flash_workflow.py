# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Run baseline and Program Scheduler experiments with ordered stages and owned processes."""

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = Path("examples/benchmarks/dsv4_flash_a3")


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=("both", "baseline", "program"), default="both")
    parser.add_argument(
        "--reuse-worker",
        action="store_true",
        help="Single scenario only: use a manually cold-started worker; program also requires --skip-calibration",
    )
    parser.add_argument("--skip-calibration", action="store_true", help="Use the supplied Program config unchanged")
    parser.add_argument("--program-config", type=Path, default=ROOT / "program-scheduling.json")
    parser.add_argument("--keep-services", action="store_true", help="Leave owned services running after success")
    parser.add_argument("--startup-timeout", type=float, default=1800, help="Service readiness timeout in seconds")
    args = parser.parse_args(argv)
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be positive")
    return args


class Workflow:
    def __init__(self, args: argparse.Namespace, *, root: Path = ROOT, env: dict[str, str] | None = None):
        self.args = args
        if args.reuse_worker and (
            args.scenario == "both" or (args.scenario == "program" and not args.skip_calibration)
        ):
            raise ValueError(
                "Cold-start workflow requires an owned worker; --reuse-worker supports only a single "
                "baseline or program --skip-calibration after a manual cold start"
            )
        self.root = root.resolve()
        self.env = dict(os.environ if env is None else env)
        self.python = sys.executable
        self.n = int(self.env.get("N", "128"))
        self.task_num = int(self.env.get("TASK_NUM", str(3 * self.n)))
        self.count = int(self.env.get("WINDOW_COUNT", str(2 * self.n)))
        if min(self.n, self.task_num, self.count) < 1 or self.count > self.task_num:
            raise ValueError("N, TASK_NUM and WINDOW_COUNT must be positive; WINDOW_COUNT must not exceed TASK_NUM")
        self.model = self.env.get("MODEL_NAME", "dsv4")
        self.worker = self.env.get("WORKER_URL_0", "http://127.0.0.1:" + self.env.get("WORKER_PORT", "8000"))
        self.router = "http://127.0.0.1:" + self.env.get("ROUTER_PORT", "3001")
        self.dataset = Path(self.env.get("DATASET_INDEX", str(self.root / "data/swebench/instances.jsonl"))).resolve()
        self.config = args.program_config.resolve()
        self.stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + str(os.getpid())
        self.output = self.root / "results/dsv4-flash-a3" / ("workflow-" + self.stamp)
        self.output.mkdir(parents=True, exist_ok=False)
        self.logs = self.output / "logs"
        self.logs.mkdir()
        self.env.update(
            N=str(self.n),
            TASK_NUM=str(self.task_num),
            WINDOW_COUNT=str(self.count),
            PYTHON_BIN=self.python,
            MODEL_NAME=self.model,
            WORKER_URL_0=self.worker,
            LOG_DIR=str(self.logs),
            FOREGROUND="1",
        )
        self.services: list[tuple[str, subprocess.Popen]] = []
        self.worker_process: subprocess.Popen | None = None
        self.state = {
            "status": "running",
            "scenario": args.scenario,
            "window_count": self.count,
            "worker_reused": args.reuse_worker,
            "worker_restarts": [],
            "steps": [],
            "services": [],
            "runs": {},
        }
        self.save()

    def save(self) -> None:
        path = self.output / "workflow.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)

    def command(self, script: str, *args: str) -> list[str]:
        return ["bash", str(self.root / EXPERIMENT / script), *args]

    def record(self, name: str, command: list[str]) -> dict:
        entry = {"name": name, "command": command, "status": "running", "log": str(self.logs / (name + ".log"))}
        self.state["steps"].append(entry)
        self.save()
        print(f"[{name}] log={entry['log']}", flush=True)
        return entry

    @staticmethod
    def stop(process: subprocess.Popen) -> None:
        # All owned children are launched in their own session. Include descendants.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        # Reap descendants that outlive their process-group leader.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

    def run_step(self, name: str, command: list[str], extra: dict[str, str] | None = None) -> None:
        entry = self.record(name, command)
        with Path(entry["log"]).open("wb") as log:
            process = subprocess.Popen(
                command,
                cwd=self.root,
                env={**self.env, **(extra or {})},
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                while True:
                    try:
                        code = process.wait(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        for service_name, service in self.services:
                            if service.poll() is not None:
                                raise RuntimeError(
                                    f"{service_name} exited while running {name}; see {self.logs}"
                                ) from None
            except BaseException as exc:
                self.stop(process)
                entry["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
                self.save()
                raise
        entry.update(status="completed" if code == 0 else "failed", returncode=code)
        self.save()
        if code:
            self.stop(process)
            raise RuntimeError(f"{name} failed with exit {code}; see {entry['log']}")

    def ready(self, base_url: str) -> bool:
        try:
            with urllib.request.urlopen(base_url.rstrip("/") + "/v1/models", timeout=5) as response:
                data = json.load(response)
            return any(model.get("id") == self.model for model in data.get("data", []))
        except (OSError, ValueError, urllib.error.URLError):
            return False

    def wait_ready(self, name: str, base_url: str, process: subprocess.Popen | None = None) -> None:
        deadline = time.monotonic() + self.args.startup_timeout
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                raise RuntimeError(f"{name} exited during startup; see {self.logs}")
            if self.ready(base_url):
                print(f"[{name}] ready at {base_url}", flush=True)
                return
            time.sleep(2)
        raise RuntimeError(f"{name} was not ready within {self.args.startup_timeout}s; see {self.logs}")

    def start_service(
        self, name: str, command: list[str], base_url: str, extra: dict[str, str] | None = None
    ) -> subprocess.Popen:
        if self.ready(base_url):
            raise RuntimeError(
                f"{name} endpoint already serves {self.model}: {base_url}; stop the existing service before a cold start"
            )
        entry = self.record(name, command)
        with Path(entry["log"]).open("wb") as log:
            process = subprocess.Popen(
                command,
                cwd=self.root,
                env={**self.env, **(extra or {})},
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self.services.append((name, process))
        self.state["services"].append({"name": name, "pid": process.pid, "url": base_url, "owned": True})
        self.save()
        self.wait_ready(name, base_url, process)
        entry["status"] = "ready"
        self.save()
        return process

    def wait_worker_down(self) -> None:
        address = urlsplit(self.worker)
        port = address.port or (443 if address.scheme == "https" else 80)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((address.hostname, port), timeout=2):
                    pass
            except ConnectionRefusedError:
                return
            time.sleep(1)
        raise RuntimeError(f"Worker port is still occupied after shutdown: {self.worker}")

    def restart_worker(self, reason: str) -> None:
        old = self.worker_process
        if old is None:
            raise RuntimeError("Cannot cold-restart a worker that this workflow did not start")
        print(f"Cold-starting worker: {reason}", flush=True)
        self.stop(old)
        self.services = [(name, process) for name, process in self.services if process is not old]
        self.worker_process = None
        for service in self.state["services"]:
            if service["pid"] == old.pid:
                service["status"] = "stopped"
        self.save()
        self.wait_worker_down()
        # A different service name keeps the original worker log intact.
        self.worker_process = self.start_service("worker-program", self.command("start_worker.sh"), self.worker)
        self.state["worker_restarts"].append(
            {"reason": reason, "previous_pid": old.pid, "new_pid": self.worker_process.pid}
        )
        self.save()

    def preflight(self) -> None:
        for command in ("vllm", "jiuwenswarm", "bash"):
            if shutil.which(command) is None:
                raise ValueError(f"Required executable is missing: {command}")
        if not self.dataset.is_file():
            raise ValueError(f"Dataset index is missing: {self.dataset}")
        if not self.args.reuse_worker:
            model_path = Path(self.env.get("MODEL_PATH", "/home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8"))
            if not model_path.is_dir():
                raise ValueError(f"Model directory is missing: {model_path}")
        if self.args.scenario in ("program", "both"):
            binary = Path(self.env.get("ROUTER_DIR", "")) / "target/release/vllm-router"
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise ValueError("Set ROUTER_DIR to a compiled vllm-router repository")
            if not self.config.is_file() or not isinstance(json.loads(self.config.read_text(encoding="utf-8")), dict):
                raise ValueError(f"Program config must be an existing JSON object: {self.config}")
        self.run_step(
            "preflight",
            [
                self.python,
                "-c",
                "from importlib.metadata import version; import docker; "
                'assert version("swebench") == "4.1.0", "SWE-bench 4.1.0 required"; '
                'assert docker.from_env().ping(); print("Evaluation environment ready")',
            ],
        )

    def run_scenario(self, scenario: str) -> None:
        if scenario == "program":
            config = self.config
            if not self.args.skip_calibration:
                calibration = self.output / "calibration"
                self.run_step(
                    "calibrate",
                    self.command("calibrate.sh"),
                    {"CALIBRATION_DIR": str(calibration), "BASE_CONFIG": str(self.config)},
                )
                config = calibration / "program-scheduling.calibrated.json"
                if not config.is_file():
                    raise RuntimeError(f"Calibration did not produce router config: {config}")
            if self.args.scenario == "both" or not self.args.skip_calibration:
                reason = "after calibration" if not self.args.skip_calibration else "between measured scenarios"
                self.restart_worker(reason)
            # Preserve exactly what this router receives, including non-fitted settings.
            snapshot = self.output / "program-scheduling.used.json"
            shutil.copyfile(config, snapshot)
            self.state["program_config"] = str(snapshot)
            self.save()
            self.start_service("router", self.command("start_router.sh", str(snapshot)), self.router)

        run = self.root / "results" / f"motor-jiuwen-{self.task_num}x{self.n}-{scenario}-{self.stamp}"
        self.state["runs"][scenario] = {
            "run_dir": str(run),
            "worker_pid": self.worker_process.pid if self.worker_process is not None else None,
            "worker_reused": self.args.reuse_worker,
        }
        self.save()
        self.run_step(
            "bench-" + scenario,
            self.command("run_bench.sh", scenario),
            {"RUN_DIR": str(run), "BASE_URL": self.worker if scenario == "baseline" else self.router},
        )
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("status") != "completed" or not manifest.get("finished_at"):
            raise RuntimeError(f"Benchmark run is not finalized successfully: {run}")
        self.run_step("summarize-" + scenario, self.command("summarize.sh", str(run), str(self.count)))
        evaluation = run / "evaluations" / f"first-{self.count}"
        self.run_step(
            "prepare-" + scenario,
            [
                self.python,
                str(self.root / "swebench_window.py"),
                "prepare",
                str(self.n),
                str(run),
                "--count",
                str(self.count),
                "--output-dir",
                str(evaluation),
            ],
        )
        self.run_step("pull-" + scenario, [self.python, str(self.root / "swebench_window.py"), "pull", str(evaluation)])
        self.run_step(
            "accuracy-" + scenario,
            [
                self.python,
                "-u",
                str(self.root / "swebench_window.py"),
                "evaluate",
                str(evaluation),
                "--dataset-index",
                str(self.dataset),
                "--max-workers",
                self.env.get("EVAL_MAX_WORKERS", "16"),
                "--timeout",
                self.env.get("EVAL_TIMEOUT", "3600"),
            ],
        )
        resolved = json.loads((evaluation / "resolved-count.json").read_text(encoding="utf-8"))["resolved_instances"]
        self.state["runs"][scenario].update(
            performance_dir=str(run / "performance" / f"first-{self.count}"),
            evaluation_dir=str(evaluation),
            accuracy_log=str(self.logs / ("accuracy-" + scenario + ".log")),
            resolved_instances=resolved,
            status="completed",
        )
        self.save()
        print(f"[{scenario}] resolved_instances: {resolved}", flush=True)

    def run(self) -> Path:
        print(f"Workflow state: {self.output / 'workflow.json'}", flush=True)
        succeeded = False
        try:
            self.preflight()
            if self.args.reuse_worker:
                self.wait_ready("worker", self.worker)
            else:
                self.worker_process = self.start_service("worker", self.command("start_worker.sh"), self.worker)
            scenarios = ("baseline", "program") if self.args.scenario == "both" else (self.args.scenario,)
            for scenario in scenarios:
                self.run_scenario(scenario)
            self.state["status"] = "completed"
            succeeded = True
        except BaseException as exc:
            self.state.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=str(exc))
            raise
        finally:
            if not (succeeded and self.args.keep_services):
                for name, process in reversed(self.services):
                    print(f"Stopping owned service: {name}", flush=True)
                    self.stop(process)
            self.state["services_kept"] = succeeded and self.args.keep_services
            self.save()
        print(f"Completed. Workflow state: {self.output / 'workflow.json'}", flush=True)
        return self.output


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    if os.name != "posix":
        print("Run this workflow in the Linux inference/evaluation container.", file=sys.stderr)
        return 2

    def interrupt(signum, frame):
        raise KeyboardInterrupt(f"received signal {signum}")

    signal.signal(signal.SIGTERM, interrupt)
    try:
        Workflow(args).run()
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Workflow interrupted; owned processes were stopped.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
