# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

import copy
import json
from pathlib import Path

import pytest

from tests.helpers.marks import test_marks
from tools.calibration.export_program_config import export_program_config, main

pytestmark = test_marks(hardware="cpu", ci="ready")


def _profile() -> dict:
    return {
        "calibration": {
            "prefill": {
                "coefficients": {
                    "ttl_prefill_model_intercept_seconds": 0,
                    "ttl_prefill_model_linear_seconds_per_1k_tokens": 0.2,
                    "ttl_prefill_model_quadratic_seconds_per_1k_tokens_squared": 0.03,
                }
            },
            "decode": {
                "coefficients": {
                    "decode_step_fixed_seconds": 0.01,
                    "decode_step_seconds_per_request": 0.002,
                    "decode_step_seconds_per_context_token": 0.000003,
                }
            },
        }
    }


def test_merge_preserves_base_settings_and_replaces_all_fitted_coefficients() -> None:
    base = {"enabled": True, "prefill_cost_model": {"intercept_seconds": 99, "extra_setting": 3}}
    before = copy.deepcopy(base)
    result = export_program_config(_profile(), base)
    assert base == before
    assert result["enabled"] is True
    assert result["prefill_cost_model"] == {
        "intercept_seconds": 0,
        "linear_seconds_per_1k_tokens": 0.2,
        "quadratic_seconds_per_1k_tokens_squared": 0.03,
        "extra_setting": 3,
    }
    assert result["decode_throughput_model"] == {
        "fixed_step_seconds": 0.01,
        "batch_step_seconds_per_request": 0.002,
        "context_step_seconds_per_token": 0.000003,
    }


@pytest.mark.parametrize("value", [None, "0.1", True, -1, float("inf"), float("nan")])
def test_invalid_fit_does_not_overwrite_existing_output(tmp_path: Path, value: object) -> None:
    profile = _profile()
    profile["calibration"]["decode"]["coefficients"]["decode_step_fixed_seconds"] = value
    profile_path = tmp_path / "calibration.json"
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    output = tmp_path / "program-scheduling.calibrated.json"
    output.write_text("original", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["--profile", str(profile_path), "--output", str(output)])
    assert exc.value.code == 1
    assert output.read_text(encoding="utf-8") == "original"


def test_incomplete_profile_is_rejected() -> None:
    with pytest.raises(ValueError, match="Missing decode"):
        export_program_config({"calibration": {"prefill": _profile()["calibration"]["prefill"]}}, {})


def test_cli_can_create_config_without_a_base_file(tmp_path: Path) -> None:
    profile = tmp_path / "calibration.json"
    profile.write_text(json.dumps(_profile()), encoding="utf-8")
    output = tmp_path / "export" / "program-scheduling.calibrated.json"
    assert main(["--profile", str(profile), "--output", str(output)]) == 0
    assert set(json.loads(output.read_text(encoding="utf-8"))) == {"prefill_cost_model", "decode_throughput_model"}
