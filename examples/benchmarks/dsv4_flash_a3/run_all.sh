#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
export N TASK_NUM WINDOW_COUNT MODEL_PATH MODEL_NAME WORKER_PORT ROUTER_PORT ROUTER_METRICS_PORT
export WORKER_URL_0 METRICS_URL CALIBRATION_BACKEND_URL DP_PER_WORKER
exec "${PYTHON_BIN}" -u -m tools.dsv4_flash_workflow "$@"
