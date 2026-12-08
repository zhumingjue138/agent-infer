# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Exercise ordered experiment stages and ownership without launching inference services."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers.marks import test_marks
from tools.calibration.export_program_config import export_program_config
from tools.dsv4_flash_workflow import ROOT, Workflow, arguments

pytestmark = test_marks(hardware="cpu", ci="ready")


def make_workflow(tmp_path: Path, *, scenario: str = "both", flags: tuple[str, ...] = ()) -> Workflow:
    config = tmp_path / "program-scheduling.json"
    config.write_text((ROOT / "program-scheduling.json").read_text(encoding="utf-8"), encoding="utf-8")
    args = arguments([scenario, "--program-config", str(config), *flags])
    return Workflow(args, root=tmp_path, env={"N": "2", "TASK_NUM": "6", "WINDOW_COUNT": "4"})


def fake_execution(workflow: Workflow, monkeypatch: pytest.MonkeyPatch, *, failure: str = "") -> list[str]:
    events = []

    def service(name, command, url, extra=None):
        events.append("start-" + name)
        assert workflow.env["FOREGROUND"] == "1"
        process = SimpleNamespace(name=name, pid=999 + len(events))
        workflow.services.append((name, process))
        if name == "router":
            config = Path(command[-1])
            assert config == workflow.output / "program-scheduling.used.json"
            assert config.is_file()
        return process

    def run_step(name, command, extra=None):
        events.append(name)
        if name == failure:
            raise RuntimeError("injected failure")
        if name.startswith("bench-"):
            run = Path(extra["RUN_DIR"])
            run.mkdir(parents=True)
            (run / "manifest.json").write_text(
                json.dumps({"status": "completed", "finished_at": "2026-01-01T00:00:01Z"}), encoding="utf-8"
            )
            assert extra["BASE_URL"] == (workflow.worker if name == "bench-baseline" else workflow.router)
        if name == "calibrate":
            target = Path(extra["CALIBRATION_DIR"])
            target.mkdir()
            config = json.loads(Path(extra["BASE_CONFIG"]).read_text(encoding="utf-8"))
            config["prefill_cost_model"]["intercept_seconds"] = 999
            (target / "program-scheduling.calibrated.json").write_text(json.dumps(config), encoding="utf-8")
        if name.startswith("accuracy-"):
            evaluation = Path(command[command.index("evaluate") + 1])
            evaluation.mkdir(parents=True, exist_ok=True)
            count = 1 if name == "accuracy-baseline" else 0
            (evaluation / "resolved-count.json").write_text(json.dumps({"resolved_instances": count}), encoding="utf-8")

    monkeypatch.setattr(workflow, "preflight", lambda: events.append("preflight"))
    monkeypatch.setattr(workflow, "start_service", service)
    monkeypatch.setattr(workflow, "run_step", run_step)
    monkeypatch.setattr(workflow, "wait_ready", lambda *a: events.append("reuse-worker"))
    monkeypatch.setattr(workflow, "stop", lambda process: events.append("stop-" + process.name))
    monkeypatch.setattr(workflow, "wait_worker_down", lambda: events.append("worker-port-closed"))
    return events


def test_both_runs_every_stage_in_order_and_uses_fresh_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = make_workflow(tmp_path)
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert events == [
        "preflight",
        "start-worker",
        "bench-baseline",
        "summarize-baseline",
        "prepare-baseline",
        "pull-baseline",
        "accuracy-baseline",
        "calibrate",
        "stop-worker",
        "worker-port-closed",
        "start-worker-program",
        "start-router",
        "bench-program",
        "summarize-program",
        "prepare-program",
        "pull-program",
        "accuracy-program",
        "stop-router",
        "stop-worker-program",
    ]
    config = json.loads((workflow.output / "program-scheduling.used.json").read_text(encoding="utf-8"))
    assert config["prefill_cost_model"]["intercept_seconds"] == 999
    assert config["prefill_cost_model"]["decode_throughput_alpha"] == 0.2
    assert config["binding_only"] is False
    assert config["token_capacity_per_dp_rank"] == 1457130
    state = json.loads((workflow.output / "workflow.json").read_text(encoding="utf-8"))
    assert state["status"] == "completed"
    assert set(state["runs"]) == {"baseline", "program"}
    assert all(run["status"] == "completed" for run in state["runs"].values())
    assert state["runs"]["baseline"]["resolved_instances"] == 1
    assert state["runs"]["program"]["resolved_instances"] == 0
    assert state["services_kept"] is False


def test_existing_worker_is_not_stopped_and_skip_calibration_uses_exact_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = make_workflow(tmp_path, scenario="program", flags=("--reuse-worker", "--skip-calibration"))
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert "start-worker" not in events
    assert "stop-worker" not in events
    assert "calibrate" not in events
    assert "reuse-worker" in events
    assert events[-1] == "stop-router"
    assert (workflow.output / "program-scheduling.used.json").read_bytes() == workflow.config.read_bytes()


@pytest.mark.parametrize("failure", ["bench-baseline", "pull-baseline", "accuracy-baseline", "calibrate"])
def test_stage_failure_stops_owned_services_and_prevents_later_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    workflow = make_workflow(tmp_path, flags=("--keep-services",))
    events = fake_execution(workflow, monkeypatch, failure=failure)
    with pytest.raises(RuntimeError, match="injected"):
        workflow.run()
    assert events[-1] == "stop-worker"
    assert "bench-program" not in events
    if failure == "bench-baseline":
        assert "prepare-baseline" not in events
    if failure == "pull-baseline":
        assert "accuracy-baseline" not in events
    assert workflow.state["status"] == "failed"
    assert workflow.state["services_kept"] is False


def test_keep_services_only_applies_after_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = make_workflow(tmp_path, scenario="baseline", flags=("--keep-services",))
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert "stop-worker" not in events
    assert workflow.state["services_kept"] is True


def test_nonfinalized_benchmark_cannot_proceed_to_statistics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = make_workflow(tmp_path, scenario="baseline")
    events = fake_execution(workflow, monkeypatch)
    original = workflow.run_step

    def incomplete(name, command, extra=None):
        original(name, command, extra)
        if name == "bench-baseline":
            (Path(extra["RUN_DIR"]) / "manifest.json").write_text('{"status":"running"}', encoding="utf-8")

    monkeypatch.setattr(workflow, "run_step", incomplete)
    with pytest.raises(RuntimeError, match="not finalized"):
        workflow.run()
    assert "summarize-baseline" not in events
    assert events[-1] == "stop-worker"


def test_failed_service_startup_is_cleaned_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = make_workflow(tmp_path, scenario="baseline")
    events = fake_execution(workflow, monkeypatch)
    service = workflow.start_service

    def failed_start(*args, **kwargs):
        service(*args, **kwargs)
        raise RuntimeError("startup failed")

    monkeypatch.setattr(workflow, "start_service", failed_start)
    with pytest.raises(RuntimeError, match="startup failed"):
        workflow.run()
    assert events[-1] == "stop-worker"


def test_historical_config_keeps_all_nonfitted_settings_during_export() -> None:
    base = json.loads((ROOT / "program-scheduling.json").read_text(encoding="utf-8"))
    profile = {
        "calibration": {
            "prefill": {
                "coefficients": {
                    "ttl_prefill_model_intercept_seconds": 1,
                    "ttl_prefill_model_linear_seconds_per_1k_tokens": 2,
                    "ttl_prefill_model_quadratic_seconds_per_1k_tokens_squared": 3,
                }
            },
            "decode": {
                "coefficients": {
                    "decode_step_fixed_seconds": 4,
                    "decode_step_seconds_per_request": 5,
                    "decode_step_seconds_per_context_token": 6,
                }
            },
        }
    }
    result = export_program_config(profile, base)
    for key in base.keys() - {"prefill_cost_model", "decode_throughput_model"}:
        assert result[key] == base[key]
    assert result["prefill_cost_model"]["decode_throughput_alpha"] == 0.2
    assert result["prefill_cost_model"]["intercept_seconds"] == 1


def test_service_exit_aborts_the_active_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    import tools.dsv4_flash_workflow as module

    workflow = make_workflow(tmp_path, scenario="baseline")
    workflow.services.append(("worker", SimpleNamespace(poll=lambda: 9)))

    class ActiveStep:
        pid = 123

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("fake-step", timeout)

    active = ActiveStep()
    stopped = []
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: active)
    monkeypatch.setattr(workflow, "stop", stopped.append)
    with pytest.raises(RuntimeError, match="worker exited"):
        workflow.run_step("bench-baseline", ["fake-step"])
    assert stopped == [active]
    assert workflow.state["steps"][-1]["status"] == "failed"


def test_service_startup_exit_is_reported_immediately(tmp_path: Path) -> None:
    workflow = make_workflow(tmp_path)
    process = SimpleNamespace(poll=lambda: 3)
    with pytest.raises(RuntimeError, match="exited during startup"):
        workflow.wait_ready("worker", workflow.worker, process)


def test_window_larger_than_benchmark_is_rejected_before_launch(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must not exceed"):
        Workflow(arguments(["baseline"]), root=tmp_path, env={"N": "1", "TASK_NUM": "3", "WINDOW_COUNT": "4"})


def test_skip_calibration_still_cold_restarts_between_scenarios(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = make_workflow(tmp_path, flags=("--skip-calibration",))
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert "calibrate" not in events
    assert events.index("accuracy-baseline") < events.index("stop-worker")
    assert events.index("stop-worker") < events.index("worker-port-closed") < events.index("start-worker-program")
    assert events.index("start-worker-program") < events.index("start-router") < events.index("bench-program")
    assert workflow.state["worker_restarts"][0]["reason"] == "between measured scenarios"
    assert workflow.state["worker_restarts"][0]["previous_pid"] != workflow.state["worker_restarts"][0]["new_pid"]
    assert workflow.state["runs"]["baseline"]["worker_pid"] != workflow.state["runs"]["program"]["worker_pid"]


def test_program_only_calibration_is_followed_by_a_cold_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = make_workflow(tmp_path, scenario="program")
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert events.index("calibrate") < events.index("stop-worker") < events.index("start-worker-program")
    assert events.index("start-worker-program") < events.index("start-router") < events.index("bench-program")
    assert workflow.state["worker_restarts"][0]["reason"] == "after calibration"


def test_program_only_with_existing_config_needs_only_one_fresh_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = make_workflow(tmp_path, scenario="program", flags=("--skip-calibration",))
    events = fake_execution(workflow, monkeypatch)
    workflow.run()
    assert events.count("start-worker") == 1
    assert "start-worker-program" not in events
    assert workflow.state["worker_restarts"] == []


@pytest.mark.parametrize(
    "scenario,flags",
    [
        ("both", ("--reuse-worker", "--skip-calibration")),
        ("program", ("--reuse-worker",)),
    ],
)
def test_unowned_workers_are_rejected_when_an_automatic_restart_is_needed(tmp_path: Path, scenario, flags) -> None:
    with pytest.raises(ValueError, match="Cold-start workflow"):
        make_workflow(tmp_path, scenario=scenario, flags=flags)


def test_port_still_occupied_prevents_starting_the_next_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = make_workflow(tmp_path, flags=("--skip-calibration",))
    events = fake_execution(workflow, monkeypatch)

    def occupied():
        raise RuntimeError("Worker port is still occupied")

    monkeypatch.setattr(workflow, "wait_worker_down", occupied)
    with pytest.raises(RuntimeError, match="still occupied"):
        workflow.run()
    assert "start-worker-program" not in events
    assert "start-router" not in events
    assert "bench-program" not in events
    assert workflow.state["status"] == "failed"


def test_shutdown_wait_accepts_a_closed_worker_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tools.dsv4_flash_workflow as module

    workflow = make_workflow(tmp_path)

    def refused(*args, **kwargs):
        raise ConnectionRefusedError()

    monkeypatch.setattr(module.socket, "create_connection", refused)
    workflow.wait_worker_down()


def test_shutdown_wait_rejects_a_port_that_remains_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    import tools.dsv4_flash_workflow as module

    workflow = make_workflow(tmp_path)
    clock = iter([0, 0, 61])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    monkeypatch.setattr(module.socket, "create_connection", lambda *a, **k: nullcontext())
    with pytest.raises(RuntimeError, match="still occupied"):
        workflow.wait_worker_down()
