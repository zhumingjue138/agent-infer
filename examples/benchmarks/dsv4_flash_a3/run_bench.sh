#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

SCENARIO="${1:?Usage: bash run_bench.sh baseline|program}"
case "${SCENARIO}" in
    baseline) BASE_URL="${BASE_URL:-${WORKER_URL_0}}" ;;
    program) BASE_URL="${BASE_URL:-http://127.0.0.1:${ROUTER_PORT}}" ;;
    *) echo "Scenario must be baseline or program" >&2; exit 1 ;;
esac
STAMP="$(date +%Y%m%d_%H%M%S)-$$"
RUN_DIR="${RUN_DIR:-${AGENTINFER_DIR}/results/motor-jiuwen-${TASK_NUM}x${N}-${SCENARIO}-${STAMP}}"
if [[ -e "${RUN_DIR}" ]]; then
    echo "Result path already exists: ${RUN_DIR}" >&2
    exit 1
fi
mkdir -p -- "${STATE_DIR}" "${LOG_DIR}"
LOG_FILE="${LOG_DIR}/bench-${SCENARIO}-${STAMP}.log"

COMMAND=(vllm bench serve --agentinfer run \
    --task-num "${TASK_NUM}" \
    --max-concurrency "${N}" \
    --timeout "${BENCH_TIMEOUT}" \
    --result-dir "${RUN_DIR}" \
    --base-url "${BASE_URL}" \
    --metrics-url "${METRICS_URL}" \
    --agent-type jiuwenswarm \
    --agent-executable jiuwenswarm \
    --agent-profile code.normal \
    --endpoint /v1/chat/completions \
    --model "${MODEL_NAME}")
printf '%s\n' "${RUN_DIR}" > "${STATE_DIR}/latest-${SCENARIO}.txt"
if [[ "${FOREGROUND:-0}" == 1 ]]; then
    printf 'Scenario=%s\nRUN_DIR=%s\n' "${SCENARIO}" "${RUN_DIR}"
    exec "${COMMAND[@]}"
fi
nohup "${COMMAND[@]}" > "${LOG_FILE}" 2>&1 < /dev/null &
BENCH_PID=$!
printf '%s\n' "${BENCH_PID}" > "${LOG_FILE}.pid"
printf 'Scenario=%s\nPID=%s\nRUN_DIR=%s\nLog=%s\n' \
    "${SCENARIO}" "${BENCH_PID}" "${RUN_DIR}" "${LOG_FILE}"
