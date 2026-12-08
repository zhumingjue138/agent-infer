#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the AgentInfer project

# Compatibility path for an existing frozen predictions.jsonl, without selection.json.
set -euo pipefail
# shellcheck source=examples/benchmarks/dsv4_flash_a3/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

EVAL_DIR="${1:?Usage: bash run_harness.sh EVAL_DIR [DATASET_INDEX]}"
EVAL_DIR="$(cd -- "${EVAL_DIR}" && pwd)"
DATASET_INDEX="${2:-${DATASET_INDEX:-${AGENTINFER_DIR}/data/swebench/instances.jsonl}}"
DATASET_INDEX="$("${PYTHON_BIN}" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "${DATASET_INDEX}")"
test -f "${DATASET_INDEX}"
"${PYTHON_BIN}" -c 'import swebench, docker; assert docker.from_env().ping(); print("Evaluation environment ready")'
mapfile -t IDS < <("${PYTHON_BIN}" -c \
    'import json,sys; print("\n".join(json.loads(line)["instance_id"] for line in open(sys.argv[1], encoding="utf-8") if line.strip()))' \
    "${EVAL_DIR}/predictions.jsonl")
(( ${#IDS[@]} > 0 ))
RUN_ID="${RUN_ID:-$("${PYTHON_BIN}" -c 'import uuid; print("first-window-" + uuid.uuid4().hex[:12])')}"
cd -- "${EVAL_DIR}"
nohup "${PYTHON_BIN}" -u -m swebench.harness.run_evaluation \
    --dataset_name "${DATASET_INDEX}" \
    --split test \
    --predictions_path predictions.jsonl \
    --instance_ids "${IDS[@]}" \
    --namespace swebench \
    --cache_level instance \
    --max_workers "${EVAL_MAX_WORKERS:-16}" \
    --timeout "${EVAL_TIMEOUT:-3600}" \
    --run_id "${RUN_ID}" \
    > accuracy.log 2>&1 < /dev/null &
EVAL_PID=$!
printf '%s\n' "${EVAL_PID}" > accuracy.pid
printf '%s\n' "${RUN_ID}" > harness-run-id.txt
printf 'PID=%s\nRun ID=%s\nInstances=%s\nLog=%s/accuracy.log\n' \
    "${EVAL_PID}" "${RUN_ID}" "${#IDS[@]}" "${EVAL_DIR}"
