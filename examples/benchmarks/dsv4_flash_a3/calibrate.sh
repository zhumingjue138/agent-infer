#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

CALIBRATION_DIR="${CALIBRATION_DIR:-${AGENTINFER_DIR}/results/calibration-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
mkdir -p -- "${CALIBRATION_DIR}" "${STATE_DIR}"
"${PYTHON_BIN}" -u -m tools.calibration.calibrate_prefill \
    --base-url "${CALIBRATION_BACKEND_URL}" \
    --model "${MODEL_NAME}" \
    --output-dir "${CALIBRATION_DIR}" \
    --data-parallel-rank 0 \
    --prompt-lengths 1024,2048,4096,8192,16384,32768,65536 \
    --repeats 2 \
    2>&1 | tee "${CALIBRATION_DIR}/prefill.log"
"${PYTHON_BIN}" -u -m tools.calibration.calibrate_decode \
    --base-url "${CALIBRATION_BACKEND_URL}" \
    --model "${MODEL_NAME}" \
    --output-dir "${CALIBRATION_DIR}" \
    --data-parallel-rank 0 \
    --batch-sizes 1,2,4,8,16,32 \
    --context-lengths 1024,8192,16384,32768 \
    --output-tokens 128 \
    --repeats 1 \
    2>&1 | tee "${CALIBRATION_DIR}/decode.log"

BASE_CONFIG="${BASE_CONFIG:-${AGENTINFER_DIR}/program-scheduling.json}"
EXPORT_ARGS=()
if [[ -f "${BASE_CONFIG}" ]]; then
    EXPORT_ARGS+=(--base-config "${BASE_CONFIG}")
fi
PROGRAM_CONFIG="${CALIBRATION_DIR}/program-scheduling.calibrated.json"
"${PYTHON_BIN}" -m tools.calibration.export_program_config \
    --profile "${CALIBRATION_DIR}/calibration.json" \
    --output "${PROGRAM_CONFIG}" "${EXPORT_ARGS[@]}"
printf '%s\n' "${PROGRAM_CONFIG}" > "${STATE_DIR}/latest-program-config.txt"
printf 'Calibration: %s\nRouter config: %s\n' "${CALIBRATION_DIR}" "${PROGRAM_CONFIG}"
