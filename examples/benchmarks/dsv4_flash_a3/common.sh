#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

# Shared defaults. Override these variables in the shell before running a step.
EXPERIMENT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
AGENTINFER_DIR="$(cd -- "${EXPERIMENT_DIR}/../../.." && pwd)"
cd -- "${AGENTINFER_DIR}"

PYTHON_BIN="${PYTHON_BIN:-python3}"
MODEL_PATH="${MODEL_PATH:-/home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8}"
MODEL_NAME="${MODEL_NAME:-dsv4}"
N="${N:-128}"
if [[ ! "${N}" =~ ^[1-9][0-9]*$ ]]; then
    echo "N must be a positive integer" >&2
    exit 1
fi
TASK_NUM="${TASK_NUM:-$((3 * N))}"
WINDOW_COUNT="${WINDOW_COUNT:-$((2 * N))}"
BENCH_TIMEOUT="${BENCH_TIMEOUT:-7200}"
WORKER_PORT="${WORKER_PORT:-8000}"
ROUTER_PORT="${ROUTER_PORT:-3001}"
ROUTER_METRICS_PORT="${ROUTER_METRICS_PORT:-29000}"
WORKER_URL_0="${WORKER_URL_0:-http://127.0.0.1:${WORKER_PORT}}"
METRICS_URL="${METRICS_URL:-${WORKER_URL_0%/}/metrics}"
CALIBRATION_BACKEND_URL="${CALIBRATION_BACKEND_URL:-${WORKER_URL_0}}"
DP_PER_WORKER="${DP_PER_WORKER:-4}"
STATE_DIR="${AGENTINFER_DIR}/results/dsv4-flash-a3"
LOG_DIR="${LOG_DIR:-${AGENTINFER_DIR}/logs/dsv4-flash-a3}"
