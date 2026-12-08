#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

: "${ROUTER_DIR:?Set ROUTER_DIR to your compiled vllm-router repository}"
if [[ -z "${PROGRAM_CONFIG_PATH:-}" && -f "${STATE_DIR}/latest-program-config.txt" ]]; then
    PROGRAM_CONFIG_PATH="$(cat -- "${STATE_DIR}/latest-program-config.txt")"
fi
PROGRAM_CONFIG_PATH="${1:-${PROGRAM_CONFIG_PATH:-}}"
if [[ ! -f "${PROGRAM_CONFIG_PATH}" ]]; then
    echo "Run calibrate.sh or provide a calibrated config path" >&2
    exit 1
fi
ROUTER_BIN="${ROUTER_DIR}/target/release/vllm-router"
if [[ ! -x "${ROUTER_BIN}" ]]; then
    echo "Router binary not found or not executable: ${ROUTER_BIN}" >&2
    exit 1
fi
PROGRAM_CONFIG_JSON="$("${PYTHON_BIN}" -c \
    'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":")))' \
    "${PROGRAM_CONFIG_PATH}")"
mkdir -p -- "${LOG_DIR}"
STAMP="$(date +%Y%m%d_%H%M%S)-$$"
LOG_FILE="${LOG_DIR}/router-program-${STAMP}.log"
cp -- "${PROGRAM_CONFIG_PATH}" "${LOG_FILE}.config.json"

COMMAND=(env RUST_LOG=info "${ROUTER_BIN}" \
    --host 0.0.0.0 \
    --port "${ROUTER_PORT}" \
    --worker-urls "${WORKER_URL_0}" \
    --intra-node-data-parallel-size "${DP_PER_WORKER}" \
    --policy cache_aware \
    --prometheus-host 0.0.0.0 \
    --prometheus-port "${ROUTER_METRICS_PORT}" \
    --enable-program-scheduling \
    --program-scheduling-config-json "${PROGRAM_CONFIG_JSON}")
if [[ "${FOREGROUND:-0}" == 1 ]]; then
    exec "${COMMAND[@]}"
fi
nohup "${COMMAND[@]}" > "${LOG_FILE}" 2>&1 < /dev/null &
ROUTER_PID=$!
printf '%s\n' "${ROUTER_PID}" > "${LOG_FILE}.pid"
printf 'PID=%s\nConfig=%s\nLog=%s\n' "${ROUTER_PID}" "${PROGRAM_CONFIG_PATH}" "${LOG_FILE}"
