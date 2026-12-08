# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

"""Merge measured calibration coefficients into a router Program Scheduler config."""

import argparse
import json
import math
from pathlib import Path

from agentinfer.agentbench.benchkit.common import atomic_write_json

_COEFFICIENTS = {
    "prefill_cost_model": (
        "prefill",
        {
            "intercept_seconds": "ttl_prefill_model_intercept_seconds",
            "linear_seconds_per_1k_tokens": "ttl_prefill_model_linear_seconds_per_1k_tokens",
            "quadratic_seconds_per_1k_tokens_squared": "ttl_prefill_model_quadratic_seconds_per_1k_tokens_squared",
        },
    ),
    "decode_throughput_model": (
        "decode",
        {
            "fixed_step_seconds": "decode_step_fixed_seconds",
            "batch_step_seconds_per_request": "decode_step_seconds_per_request",
            "context_step_seconds_per_token": "decode_step_seconds_per_context_token",
        },
    ),
}


def export_program_config(profile: dict, base: dict) -> dict:
    """Preserve scheduling settings and replace only the six fitted coefficients."""
    if not isinstance(base, dict):
        raise ValueError("Base Program config must be a JSON object")
    result = dict(base)
    for model, (stage, fields) in _COEFFICIENTS.items():
        try:
            coefficients = profile["calibration"][stage]["coefficients"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Missing {stage} calibration coefficients") from exc
        if not isinstance(coefficients, dict):
            raise ValueError(f"{stage} calibration coefficients must be a JSON object")
        previous = result.get(model, {})
        if not isinstance(previous, dict):
            raise ValueError(f"{model} must be a JSON object")
        updated = dict(previous)
        for target, source in fields.items():
            value = coefficients.get(source)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid or missing {stage} coefficient: {source}")
            updated[target] = value
        result[model] = updated
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--base-config", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        base = json.loads(args.base_config.read_text(encoding="utf-8")) if args.base_config else {}
        result = export_program_config(profile, base)
        atomic_write_json(args.output, result)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(f"Program Scheduler config: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
