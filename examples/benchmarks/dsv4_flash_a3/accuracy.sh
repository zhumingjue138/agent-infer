#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

ACTION="${1:?Usage: bash accuracy.sh prepare|pull|evaluate RUN_DIR}"
RUN_DIR="${2:?Missing RUN_DIR}"
EVAL_DIR="${EVAL_DIR:-${RUN_DIR}/evaluations/first-${WINDOW_COUNT}}"
case "${ACTION}" in
    prepare)
        "${PYTHON_BIN}" ./swebench_window.py prepare "${N}" "${RUN_DIR}" \
            --count "${WINDOW_COUNT}" --output-dir "${EVAL_DIR}"
        ;;
    pull)
        "${PYTHON_BIN}" ./swebench_window.py pull "${EVAL_DIR}"
        ;;
    evaluate)
        if [[ ! -f "${EVAL_DIR}/selection.json" ]]; then
            echo "Run prepare and pull first: ${EVAL_DIR}" >&2
            exit 1
        fi
        nohup "${PYTHON_BIN}" -u ./swebench_window.py evaluate "${EVAL_DIR}" \
            --dataset-index "${DATASET_INDEX:-${AGENTINFER_DIR}/data/swebench/instances.jsonl}" \
            --max-workers "${EVAL_MAX_WORKERS:-16}" \
            --timeout "${EVAL_TIMEOUT:-3600}" \
            > "${EVAL_DIR}/accuracy.log" 2>&1 < /dev/null &
        EVAL_PID=$!
        printf '%s\n' "${EVAL_PID}" > "${EVAL_DIR}/accuracy.pid"
        printf 'PID=%s\nLog=%s\n' "${EVAL_PID}" "${EVAL_DIR}/accuracy.log"
        ;;
    *) echo "Action must be prepare, pull or evaluate" >&2; exit 1 ;;
esac
