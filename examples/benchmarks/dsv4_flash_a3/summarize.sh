#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

RUN_DIR="${1:?Usage: bash summarize.sh RUN_DIR [COUNT]}"
COUNT="${2:-${WINDOW_COUNT}}"
if [[ ! "${COUNT}" =~ ^[1-9][0-9]*$ ]]; then
    echo "COUNT must be a positive integer" >&2
    exit 1
fi
OUTPUT_DIR="${RUN_DIR}/performance/first-${COUNT}"
mkdir -p -- "${OUTPUT_DIR}"
# Loading whole-run metrics also verifies that the run is finalized.
"${PYTHON_BIN}" -m tools.summarize_first_completed "${RUN_DIR}" \
    --format metrics --output "${RUN_DIR}/performance/whole-run.txt"
"${PYTHON_BIN}" -m tools.summarize_first_completed "${RUN_DIR}" \
    --count "${COUNT}" --include-failed --window-throughput \
    --format metrics --output "${OUTPUT_DIR}/metrics.txt"
"${PYTHON_BIN}" -m tools.summarize_first_completed "${RUN_DIR}" \
    --count "${COUNT}" --include-failed --window-throughput \
    --output "${OUTPUT_DIR}/summary.json"
cat -- "${OUTPUT_DIR}/metrics.txt"
printf 'Window artifacts: %s\n' "${OUTPUT_DIR}"
