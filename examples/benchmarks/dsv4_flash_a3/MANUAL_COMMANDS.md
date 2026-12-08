# A3 DeepSeek-V4-Flash：两场景逐条命令手册

以下命令在 Linux Bash 中逐步执行，按所提供的 worker、benchmark、校准、router 和精度命令整理。
准备好依赖后，可按本文件独立完成两套实验。所有 `.sh` 包装入口的功能在这里展开为直接命令。

| 场景 | benchmark 请求地址 | backend metrics |
| --- | --- | --- |
| 基线 | `http://127.0.0.1:8000` | `http://127.0.0.1:8000/metrics` |
| TTL / Program Scheduler | `http://127.0.0.1:3001` | `http://127.0.0.1:8000/metrics` |

两组均运行 384 个任务、128 并发。性能取按结束时间最早结束的 256 个终态任务，包含 completed 和 failed。
精度只评测这 256 个任务中的 completed 任务，不用后面的成功任务补齐。
分支名为 `dsv4-flash-W4A8`，此处实际采用所提供的 `0731-w8a8` 模型启动命令。

## 1. 准备仓库、依赖和公共变量

先在现有 vLLM / vLLM-Ascend 镜像中准备此分支；若已经检出该分支，进入现有仓库即可。

```bash
git clone --single-branch --branch dsv4-flash-W4A8 \
  https://github.com/zhumingjue138/agent-infer.git agent-infer-dsv4-flash
cd agent-infer-dsv4-flash

python3 -m pip install -e .
python3 -m pip install -r examples/benchmarks/dsv4_flash_a3/requirements-evaluation.txt
```

worker 在终端 1 运行，其余步骤在终端 2 执行。终端 2 中保持以下变量；更换终端或容器时重新设置。
精度也可以在已有 SWE-bench 评测容器执行，但应能访问同一个 run、数据集和预下载镜像所在的 Docker daemon。
`ROUTER_DIR` 改为已编译且支持 Program Scheduling 参数的 router 仓库目录。

```bash
export AGENTINFER_DIR="$PWD"
export ROUTER_DIR=/path/to/your/vllm-router
export MODEL_NAME=dsv4
export WORKER_URL_0=http://127.0.0.1:8000
export DP_PER_WORKER=4
export CALIBRATION_BACKEND_URL=http://127.0.0.1:8000
export DATASET_INDEX="$AGENTINFER_DIR/data/swebench/instances.jsonl"

mkdir -p "$AGENTINFER_DIR/results" "$AGENTINFER_DIR/logs/dsv4-flash-a3"

python3 -m pip show vllm vllm-ascend agentinfer
command -v jiuwenswarm
test -f "$DATASET_INDEX"
test -x "$ROUTER_DIR/target/release/vllm-router"
python3 -c 'from importlib.metadata import version; print(version("swebench"))'
python3 -c 'import swebench, docker; assert docker.from_env().ping(); print("评测环境正常")'
```

确认 SWE-bench 为 4.1.0。仅在重新校准并使用本文 jq 合并命令时还需要 `jq`。
Docker daemon 需支持运行所用的 linux/amd64 SWE-bench 镜像。

## 2. 在终端 1 启动 worker

两组使用相同启动参数，但每组 benchmark 前都要求冷启动 worker。这里先启动基线使用的 worker。
以下命令前台运行，直到日志表明服务已启动后，再去终端 2 执行后续步骤。
已有 worker 应先停止并确认 DP/TP 子进程退出，再重新启动；TTL 场景的重启步骤见第 6.3 节。

```bash
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=10
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export HCCL_BUFFSIZE=1024
export TASK_QUEUE_ENABLE=1
export HCCL_OP_EXPANSION_MODE="AIV"

vllm serve /home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8 \
    --max-model-len 1048576 \
    --max-num-batched-tokens 10240 \
    --served-model-name dsv4 \
    --gpu-memory-utilization 0.9 \
    --max-num-seqs 64 \
    --data-parallel-size 4 \
    --tensor-parallel-size 4 \
    --prefill-context-parallel-size 1 \
    --enable-expert-parallel \
    --tokenizer-mode deepseek_v4 \
    --tool-call-parser deepseek_v4 \
    --enable-auto-tool-choice \
    --reasoning-parser deepseek_v4 \
    --model-loader-extra-config='{"enable_multithread_load": true, "num_threads": 128}' \
    --quantization ascend \
    --port 8000 \
    --block-size 32 \
    --attention_config.indexer_kv_dtype int8 \
    --speculative-config '{"method":"dspark","num_speculative_tokens":7,"enforce_eager":true}' \
    --compilation-config '{"cudagraph_mode": "FULL_DECODE_ONLY"}' \
    --additional-config '{
        "ascend_compilation_config": {
            "enable_npugraph_ex": true,
            "enable_static_kernel": false
        },
        "enable_cpu_binding": true,
        "multistream_overlap_shared_expert": true
    }'
```

终端 2 检查接口。`/v1/models` 中应能看到 `dsv4`；两条请求均成功后继续。

```bash
curl -fsS http://127.0.0.1:8000/v1/models
curl -fsS http://127.0.0.1:8000/metrics > /dev/null
```

## 3. 基线场景：运行 benchmark

在终端 2 执行。先保存这次的结果目录，再启动后台 benchmark；不要提前创建这个 run 目录。

```bash
cd "$AGENTINFER_DIR"

RUN_A="$AGENTINFER_DIR/results/motor-jiuwen-384x128-base-$(date +%Y%m%d_%H%M%S)-$$"
BENCH_A_LOG="$AGENTINFER_DIR/logs/dsv4-flash-a3/bench-a-$(date +%Y%m%d_%H%M%S).log"

nohup vllm bench serve --agentinfer run \
  --task-num 384 \
  --max-concurrency 128 \
  --timeout 7200 \
  --result-dir "$RUN_A" \
  --base-url http://127.0.0.1:8000 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --agent-type jiuwenswarm \
  --agent-executable jiuwenswarm \
  --agent-profile code.normal \
  --endpoint /v1/chat/completions \
  --model dsv4 \
  > "$BENCH_A_LOG" 2>&1 < /dev/null &

BENCH_A_PID=$!
printf '%s\n' "$RUN_A" > "$AGENTINFER_DIR/results/manual-run-a.txt"
echo "benchmark PID=$BENCH_A_PID"
echo "结果目录 $RUN_A"
echo "日志 $BENCH_A_LOG"
```

### 3.1 等待 基线场景 benchmark 结束

在启动它的同一个 Bash 会话执行以下命令；它会等待真正退出。7200 秒是任务超时。

```bash
wait "$BENCH_A_PID"
BENCH_A_STATUS=$?
echo "benchmark exit=$BENCH_A_STATUS"
```

确认退出码为 0，再检查 manifest。只有打印“可以继续统计”后进入下一步。
如果已经重连或换了终端，使用先前保存的 run 路径检查日志和 manifest，旧终端的 PID 不能用于 `wait`。

```bash
python3 - "$RUN_A" <<'PY'
import json
import sys
from pathlib import Path

run = Path(sys.argv[1])
manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
print("run", run)
print("status", manifest.get("status"))
print("finished_at", manifest.get("finished_at"))
if manifest.get("status") != "completed" or not manifest.get("finished_at"):
    raise SystemExit("benchmark 尚未正常结束，请检查日志，暂不执行后续步骤")
print("可以继续统计")
PY
```

这里要求整轮执行结束，不要求每个任务都成功。窗口选择仍包含 failed 任务。

## 4. 基线场景：取前 2N 个结束任务统计性能

当时使用的主统计命令就是下面这一条。它读取已有 run，直接在终端打印指标。

```bash
python3 -m tools.summarize_first_completed "$RUN_A" \
  --count 256 \
  --include-failed \
  --format metrics
```

输出为 `指标名: 数值`，主要包括以下内容。

| 指标 | 统计内容 |
| --- | --- |
| `completed_tasks`、`failed_tasks` | 最早结束的 256 个任务中成功与失败任务数，二者之和为 256 |
| `mean_task_duration_seconds`、`p50/p95/p99_task_duration_seconds` | 入选任务的耗时统计 |
| `run_wall_time_seconds` | 全部任务中最早 started_at 到入选第 256 个 finished_at 的时间跨度 |
| `requests`、`input_tokens`、`output_tokens` | 入选任务 session 对应的请求、输入和输出 token |
| `*_throughput_per_second` | 上述请求或 token 数除以这个窗口 wall |
| `latency_*`、`ttft_*` | 入选任务请求的时延和 TTFT 分布 |
| `vllm_*` 等缺失字段 | 无法从窗口原始记录还原时可能显示 None，不能按 0 理解 |

没有 `--output` 时仅打印到终端，不保存文件。
即使不带 `--window-throughput`，此命令也会输出普通吞吐和 wall；该选项用于增加另一套 `window_*` 扩展指标。
这份主结果只按入选任务的 session 聚合，不把未入选任务的请求算入普通请求/token 指标。

为后续核对性能和精度窗口，另保存入选任务的 JSON 清单。该命令只读取结果，不重跑模型。
下一节的清单一致性检查会读取这个文件。

```bash
mkdir -p "$RUN_A/performance/first-256"

python3 -m tools.summarize_first_completed "$RUN_A" \
  --count 256 \
  --include-failed \
  --output "$RUN_A/performance/first-256/summary.json"
```

如需保存刚才同口径的文本指标，增加 `--output`；这是可选的落盘操作。

```bash
python3 -m tools.summarize_first_completed "$RUN_A" \
  --count 256 \
  --include-failed \
  --format metrics \
  --output "$RUN_A/performance/first-256/metrics.txt"
```

可选：另存整轮指标用于核对，整轮结果与前 256 窗口结果分开保存。

```bash
python3 -m tools.summarize_first_completed "$RUN_A" \
  --format metrics \
  --output "$RUN_A/performance/whole-run.txt"
```

`--include-failed` 必须保留，否则会变成选最早成功的 256 个任务。

## 5. 基线场景：准备精度窗口、镜像和评分

### 5.1 冻结窗口内 completed 任务的补丁

在仓库根目录执行。该命令只准备清单，不启动评分。

```bash
cd "$AGENTINFER_DIR"
EVAL_A="$RUN_A/evaluations/first-256"

python3 ./swebench_window.py prepare 128 "$RUN_A" \
  --output-dir "$EVAL_A"
```

输出目录应是新的目录；已有评测目录不要再次 prepare。接着确认性能与精度选中的是同一个窗口。

```bash
python3 - "$RUN_A/performance/first-256/summary.json" "$EVAL_A/window.json" <<'PY'
import json
import sys
from pathlib import Path

performance = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
window = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
performance_ids = [item["instance_id"] for item in performance["selected_tasks"]]
evaluation_ids = [item["instance_id"] for item in window]
if performance_ids != evaluation_ids:
    raise SystemExit("两个窗口不一致，停止评测并核对来源")
print("窗口一致，任务数", len(window))
print("其中 completed", sum(item["outcome"] == "completed" for item in window))
PY
```

### 5.2 检查本地镜像

镜像已提前下载时，执行下面的本地检查；它只检查 Docker 本地镜像，不拉取仓库。
只有输出“本地镜像齐全”后，才直接跳到评分步骤。

```bash
python3 - "$EVAL_A/predictions.jsonl" <<'PY'
import json
import sys
from pathlib import Path

import docker

rows = [
    json.loads(line)
    for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
    if line.strip()
]
images = sorted({
    "swebench/sweb.eval.x86_64." + row["instance_id"].lower().replace("__", "_1776_") + ":latest"
    for row in rows
})
missing = []
client = docker.from_env()
try:
    client.ping()
    for name in images:
        try:
            client.images.get(name)
        except docker.errors.ImageNotFound:
            missing.append(name)
finally:
    client.close()
if missing:
    print("本地缺少以下镜像：")
    print("\n".join(missing))
    raise SystemExit(1)
print("本地镜像齐全，数量", len(images))
PY
```

如果上面的检查发现缺失镜像，执行下载命令，再重新执行本地检查。已有全部镜像时跳过此条 pull 命令。

```bash
python3 ./swebench_window.py pull "$EVAL_A"
```

### 5.3 单独启动 基线场景精度评测

使用你给的直接调用官方 harness 的形式。run ID 读取冻结清单生成的唯一 ID，默认 16 并发、3600 秒单例超时。
没有添加整体超时。以下命令仍在同一个 Bash 会话执行。

```bash
python3 -c 'import swebench, docker; assert docker.from_env().ping(); print("评测环境正常")'

EVAL_RUN_A="$(python3 -c \
'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["evaluation_id"])' \
"$EVAL_A/selection.json")"

mapfile -t IDS_A < <(
python3 -c '
import json
import sys
with open(sys.argv[1], encoding="utf-8") as stream:
    print("\n".join(json.loads(line)["instance_id"] for line in stream if line.strip()))
' "$EVAL_A/predictions.jsonl"
)
if [[ -n "$EVAL_RUN_A" ]] && (( ${#IDS_A[@]} > 0 )) && \
  python3 -c 'import swebench, docker; assert docker.from_env().ping(); print("评测环境正常")'; then
  printf '%s\n' "$EVAL_RUN_A" > "$EVAL_A/harness-run-id.txt"
  cd "$EVAL_A"

  nohup python3 -u -m swebench.harness.run_evaluation \
    --dataset_name "$DATASET_INDEX" \
    --split test \
    --predictions_path predictions.jsonl \
    --instance_ids "${IDS_A[@]}" \
    --namespace swebench \
    --cache_level instance \
    --max_workers 16 \
    --timeout 3600 \
    --run_id "$EVAL_RUN_A" \
    > accuracy.log 2>&1 < /dev/null &

  ACC_A_PID=$!
  echo "评测 PID=$ACC_A_PID"
  echo "日志 $EVAL_A/accuracy.log"
  cd "$AGENTINFER_DIR"
else
  echo "输入或评测环境检查失败，未启动评分" >&2
  false
fi
```

前一条命令启动评分后，查看日志；Ctrl+C 只退出下面的 tail。

```bash
tail -f "$EVAL_A/accuracy.log"
```

### 5.4 等待评分并查看两个分母

在同一 Bash 会话等待评测退出。确认退出码为 0，再读取报告。

```bash
wait "$ACC_A_PID"
ACC_A_STATUS=$?
echo "evaluation exit=$ACC_A_STATUS"

python3 - "$EVAL_A" <<'PY'
import json
import sys
from pathlib import Path

directory = Path(sys.argv[1])
run_id = (directory / "harness-run-id.txt").read_text(encoding="utf-8").strip()
rows = [
    json.loads(line)
    for line in (directory / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
    if line.strip()
]
window = json.loads((directory / "window.json").read_text(encoding="utf-8"))
model = rows[0]["model_name_or_path"].replace("/", "__")
report_path = directory / f"{model}.{run_id}.json"
report = json.loads(report_path.read_text(encoding="utf-8"))
resolved = report["resolved_instances"]
print("报告", report_path)
print(f"completed 子集精度 {resolved}/{len(rows)} = {resolved / len(rows):.2%}")
print(f"整个窗口解决率 {resolved}/{len(window)} = {resolved / len(window):.2%}")
print("空补丁", report["empty_patch_instances"])
print("评测错误", report["error_instances"])
PY
```

评测错误需要结合实例日志核查，不能直接当作正常未解决任务。整窗口分母仍为 256；
例如窗口中有 185 个 completed，两个分母分别是 185 和 256。

## 6. TTL 场景：选择 Program 配置

先确认基线 benchmark 和精度评测已结束。两组不同时跑负载，并在 TTL benchmark 前完整重启 worker。
需要重新校准时，可在空闲的上一组 worker 上采集；采集完成后仍须冷启动，避免校准预热影响 TTL benchmark。

下面 6.1 和 6.2 选择一条路径。之后两条路径都必须执行第 6.3 节，再进入第 7 节。

### 6.1 使用现成的 JSON

仓库根目录的文件保存了你提供的历史配置。实际使用另一份文件时替换路径。此路径不执行校准或修改系数。

```bash
cd "$AGENTINFER_DIR"
export PROGRAM_CONFIG_PATH="$AGENTINFER_DIR/program-scheduling.json"

test -f "$PROGRAM_CONFIG_PATH"
python3 -m json.tool "$PROGRAM_CONFIG_PATH"
```

此文件中的 `token_capacity_per_dp_rank=1457130` 等参数对应所提供的部署；更换部署时依据实际容量核对。

### 6.2 可选：重新校准并合并配置

需要重新校准时，worker 应空闲。prefill、decode 必须使用同一输出目录；下列命令前台运行，逐条成功后继续。
先采集 prefill。

```bash
cd "$AGENTINFER_DIR"
command -v jq

export CALIBRATION_DIR="$AGENTINFER_DIR/results/calibration-$(date -u +%Y%m%dT%H%M%SZ)-$$"

python3 -m tools.calibration.calibrate_prefill \
  --base-url "$CALIBRATION_BACKEND_URL" \
  --model "$MODEL_NAME" \
  --output-dir "$CALIBRATION_DIR" \
  --data-parallel-rank 0 \
  --prompt-lengths 1024,2048,4096,8192,16384,32768,65536 \
  --repeats 2
```

prefill 成功返回后，再采集 decode。

```bash
python3 -m tools.calibration.calibrate_decode \
  --base-url "$CALIBRATION_BACKEND_URL" \
  --model "$MODEL_NAME" \
  --output-dir "$CALIBRATION_DIR" \
  --data-parallel-rank 0 \
  --batch-sizes 1,2,4,8,16,32 \
  --context-lengths 1024,8192,16384,32768 \
  --output-tokens 128 \
  --repeats 1
```

两阶段成功生成 calibration.json 后，按你给的 jq 形式合并六个系数，保留基础 JSON 中的其他参数。

```bash
PROFILE="$CALIBRATION_DIR/calibration.json"
BASE_CONFIG="$AGENTINFER_DIR/program-scheduling.json"

test -f "$PROFILE"
test -f "$BASE_CONFIG"

jq --slurpfile base "$BASE_CONFIG" '
  .calibration.prefill.coefficients as $p
  | .calibration.decode.coefficients as $d
  | ($base[0] // {}) * {
      prefill_cost_model: {
        intercept_seconds: $p.ttl_prefill_model_intercept_seconds,
        linear_seconds_per_1k_tokens: $p.ttl_prefill_model_linear_seconds_per_1k_tokens,
        quadratic_seconds_per_1k_tokens_squared: $p.ttl_prefill_model_quadratic_seconds_per_1k_tokens_squared
      },
      decode_throughput_model: {
        fixed_step_seconds: $d.decode_step_fixed_seconds,
        batch_step_seconds_per_request: $d.decode_step_seconds_per_request,
        context_step_seconds_per_token: $d.decode_step_seconds_per_context_token
      }
    }
' "$PROFILE" > "$CALIBRATION_DIR/program-scheduling.calibrated.json"

export PROGRAM_CONFIG_PATH="$CALIBRATION_DIR/program-scheduling.calibrated.json"
python3 -m json.tool "$PROGRAM_CONFIG_PATH"
```

后续 router 必须读取这里生成的 calibrated 文件；不要又将 PROGRAM_CONFIG_PATH 改回基础 JSON。
校准的容量发现、矩阵和稀疏注意力注意事项见 [校准文档](../../../tools/calibration/README.md)。

### 6.3 TTL benchmark 前冷启动 worker（必做）

在终端 1 按 Ctrl+C 停止上一组 worker，等命令返回 shell，并确认属于这组的 DP/TP 子进程已退出。
终端 2 检查 8000 端口已经释放；最多等待 60 秒，未释放就先检查旧服务，不继续启动下一组。

```bash
python3 - <<'PY'
import socket
import time

deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=2):
            pass
    except ConnectionRefusedError:
        print("旧 worker 的 8000 端口已释放")
        break
    time.sleep(1)
else:
    raise SystemExit("8000 端口仍被占用，停止后续步骤并检查旧 worker")
PY

npu-smi info
```

结合原 worker 日志和 NPU 进程信息，确认上一组的 DP/TP 进程及占用已经释放。
端口检查只确认监听已结束，不能代替子进程和 NPU 状态核对。
然后在终端 1 重新加载同一模型，完整执行以下命令。

```bash
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=10
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export HCCL_BUFFSIZE=1024
export TASK_QUEUE_ENABLE=1
export HCCL_OP_EXPANSION_MODE="AIV"

vllm serve /home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8 \
    --max-model-len 1048576 \
    --max-num-batched-tokens 10240 \
    --served-model-name dsv4 \
    --gpu-memory-utilization 0.9 \
    --max-num-seqs 64 \
    --data-parallel-size 4 \
    --tensor-parallel-size 4 \
    --prefill-context-parallel-size 1 \
    --enable-expert-parallel \
    --tokenizer-mode deepseek_v4 \
    --tool-call-parser deepseek_v4 \
    --enable-auto-tool-choice \
    --reasoning-parser deepseek_v4 \
    --model-loader-extra-config='{"enable_multithread_load": true, "num_threads": 128}' \
    --quantization ascend \
    --port 8000 \
    --block-size 32 \
    --attention_config.indexer_kv_dtype int8 \
    --speculative-config '{"method":"dspark","num_speculative_tokens":7,"enforce_eager":true}' \
    --compilation-config '{"cudagraph_mode": "FULL_DECODE_ONLY"}' \
    --additional-config '{
        "ascend_compilation_config": {
            "enable_npugraph_ex": true,
            "enable_static_kernel": false
        },
        "enable_cpu_binding": true,
        "multistream_overlap_shared_expert": true
    }'
```

终端 2 确认新 worker 就绪后再启动 router。

```bash
curl -fsS http://127.0.0.1:8000/v1/models
curl -fsS http://127.0.0.1:8000/metrics > /dev/null
```

使用现成 JSON 时，直接在两组之间执行这一重启；重新校准时，在校准和合并完成后执行。
冷启动以重建 worker 及其 DP/TP 进程为准，模型文件、镜像和评测产物可保留复用。

## 7. TTL 场景：启动 router

以下命令直接使用第 6 节选定的 PROGRAM_CONFIG_PATH。

```bash
cd "$AGENTINFER_DIR"

export PROGRAM_CONFIG_JSON="$(python3 -c \
'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":")))' \
"$PROGRAM_CONFIG_PATH")"

ROUTER_LOG="$AGENTINFER_DIR/logs/dsv4-flash-a3/router-ttl-$(date +%Y%m%d_%H%M%S).log"
cp "$PROGRAM_CONFIG_PATH" "$ROUTER_LOG.config.json"

nohup env RUST_LOG=info "$ROUTER_DIR/target/release/vllm-router" \
  --host 0.0.0.0 \
  --port 3001 \
  --worker-urls "$WORKER_URL_0" \
  --intra-node-data-parallel-size "$DP_PER_WORKER" \
  --policy cache_aware \
  --prometheus-host 0.0.0.0 \
  --prometheus-port 29000 \
  --enable-program-scheduling \
  --program-scheduling-config-json "$PROGRAM_CONFIG_JSON" \
  > "$ROUTER_LOG" 2>&1 < /dev/null &

ROUTER_PID=$!
echo "router PID=$ROUTER_PID"
echo "实际配置 $PROGRAM_CONFIG_PATH"
echo "日志 $ROUTER_LOG"
```

检查 router 日志和接口。只有能通过 3001 端口访问到 `dsv4`，才启动 TTL benchmark。
29000 是 router 自己的 Prometheus 端口；benchmark 的 backend metrics 仍使用 worker 的 8000。

```bash
tail -n 80 "$ROUTER_LOG"
curl -fsS http://127.0.0.1:3001/v1/models
curl -fsS http://127.0.0.1:8000/metrics > /dev/null
```

## 8. TTL 场景：运行 benchmark

在终端 2 执行。先保存这次的结果目录，再启动后台 benchmark；不要提前创建这个 run 目录。

```bash
cd "$AGENTINFER_DIR"

RUN_B="$AGENTINFER_DIR/results/motor-jiuwen-384x128-ttl-$(date +%Y%m%d_%H%M%S)-$$"
BENCH_B_LOG="$AGENTINFER_DIR/logs/dsv4-flash-a3/bench-b-$(date +%Y%m%d_%H%M%S).log"

nohup vllm bench serve --agentinfer run \
  --task-num 384 \
  --max-concurrency 128 \
  --timeout 7200 \
  --result-dir "$RUN_B" \
  --base-url http://127.0.0.1:3001 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --agent-type jiuwenswarm \
  --agent-executable jiuwenswarm \
  --agent-profile code.normal \
  --endpoint /v1/chat/completions \
  --model dsv4 \
  > "$BENCH_B_LOG" 2>&1 < /dev/null &

BENCH_B_PID=$!
printf '%s\n' "$RUN_B" > "$AGENTINFER_DIR/results/manual-run-b.txt"
echo "benchmark PID=$BENCH_B_PID"
echo "结果目录 $RUN_B"
echo "日志 $BENCH_B_LOG"
```

### 8.1 等待 TTL 场景 benchmark 结束

在启动它的同一个 Bash 会话执行以下命令；它会等待真正退出。7200 秒是任务超时。

```bash
wait "$BENCH_B_PID"
BENCH_B_STATUS=$?
echo "benchmark exit=$BENCH_B_STATUS"
```

确认退出码为 0，再检查 manifest。只有打印“可以继续统计”后进入下一步。
如果已经重连或换了终端，使用先前保存的 run 路径检查日志和 manifest，旧终端的 PID 不能用于 `wait`。

```bash
python3 - "$RUN_B" <<'PY'
import json
import sys
from pathlib import Path

run = Path(sys.argv[1])
manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
print("run", run)
print("status", manifest.get("status"))
print("finished_at", manifest.get("finished_at"))
if manifest.get("status") != "completed" or not manifest.get("finished_at"):
    raise SystemExit("benchmark 尚未正常结束，请检查日志，暂不执行后续步骤")
print("可以继续统计")
PY
```

这里要求整轮执行结束，不要求每个任务都成功。窗口选择仍包含 failed 任务。

## 9. TTL 场景：取前 2N 个结束任务统计性能

当时使用的主统计命令就是下面这一条。它读取已有 run，直接在终端打印指标。

```bash
python3 -m tools.summarize_first_completed "$RUN_B" \
  --count 256 \
  --include-failed \
  --format metrics
```

为后续核对性能和精度窗口，另保存入选任务的 JSON 清单。该命令只读取结果，不重跑模型。
下一节的清单一致性检查会读取这个文件。

```bash
mkdir -p "$RUN_B/performance/first-256"

python3 -m tools.summarize_first_completed "$RUN_B" \
  --count 256 \
  --include-failed \
  --output "$RUN_B/performance/first-256/summary.json"
```

如需保存刚才同口径的文本指标，增加 `--output`；这是可选的落盘操作。

```bash
python3 -m tools.summarize_first_completed "$RUN_B" \
  --count 256 \
  --include-failed \
  --format metrics \
  --output "$RUN_B/performance/first-256/metrics.txt"
```

可选：另存整轮指标用于核对，整轮结果与前 256 窗口结果分开保存。

```bash
python3 -m tools.summarize_first_completed "$RUN_B" \
  --format metrics \
  --output "$RUN_B/performance/whole-run.txt"
```

`--include-failed` 必须保留，否则会变成选最早成功的 256 个任务。

## 10. TTL 场景：准备精度窗口、镜像和评分

### 10.1 冻结窗口内 completed 任务的补丁

在仓库根目录执行。该命令只准备清单，不启动评分。

```bash
cd "$AGENTINFER_DIR"
EVAL_B="$RUN_B/evaluations/first-256"

python3 ./swebench_window.py prepare 128 "$RUN_B" \
  --output-dir "$EVAL_B"
```

输出目录应是新的目录；已有评测目录不要再次 prepare。接着确认性能与精度选中的是同一个窗口。

```bash
python3 - "$RUN_B/performance/first-256/summary.json" "$EVAL_B/window.json" <<'PY'
import json
import sys
from pathlib import Path

performance = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
window = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
performance_ids = [item["instance_id"] for item in performance["selected_tasks"]]
evaluation_ids = [item["instance_id"] for item in window]
if performance_ids != evaluation_ids:
    raise SystemExit("两个窗口不一致，停止评测并核对来源")
print("窗口一致，任务数", len(window))
print("其中 completed", sum(item["outcome"] == "completed" for item in window))
PY
```

### 10.2 检查本地镜像

镜像已提前下载时，执行下面的本地检查；它只检查 Docker 本地镜像，不拉取仓库。
只有输出“本地镜像齐全”后，才直接跳到评分步骤。

```bash
python3 - "$EVAL_B/predictions.jsonl" <<'PY'
import json
import sys
from pathlib import Path

import docker

rows = [
    json.loads(line)
    for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
    if line.strip()
]
images = sorted({
    "swebench/sweb.eval.x86_64." + row["instance_id"].lower().replace("__", "_1776_") + ":latest"
    for row in rows
})
missing = []
client = docker.from_env()
try:
    client.ping()
    for name in images:
        try:
            client.images.get(name)
        except docker.errors.ImageNotFound:
            missing.append(name)
finally:
    client.close()
if missing:
    print("本地缺少以下镜像：")
    print("\n".join(missing))
    raise SystemExit(1)
print("本地镜像齐全，数量", len(images))
PY
```

如果上面的检查发现缺失镜像，执行下载命令，再重新执行本地检查。已有全部镜像时跳过此条 pull 命令。

```bash
python3 ./swebench_window.py pull "$EVAL_B"
```

### 10.3 单独启动 TTL 场景精度评测

使用你给的直接调用官方 harness 的形式。run ID 读取冻结清单生成的唯一 ID，默认 16 并发、3600 秒单例超时。
没有添加整体超时。以下命令仍在同一个 Bash 会话执行。

```bash
python3 -c 'import swebench, docker; assert docker.from_env().ping(); print("评测环境正常")'

EVAL_RUN_B="$(python3 -c \
'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["evaluation_id"])' \
"$EVAL_B/selection.json")"

mapfile -t IDS_B < <(
python3 -c '
import json
import sys
with open(sys.argv[1], encoding="utf-8") as stream:
    print("\n".join(json.loads(line)["instance_id"] for line in stream if line.strip()))
' "$EVAL_B/predictions.jsonl"
)
if [[ -n "$EVAL_RUN_B" ]] && (( ${#IDS_B[@]} > 0 )) && \
  python3 -c 'import swebench, docker; assert docker.from_env().ping(); print("评测环境正常")'; then
  printf '%s\n' "$EVAL_RUN_B" > "$EVAL_B/harness-run-id.txt"
  cd "$EVAL_B"

  nohup python3 -u -m swebench.harness.run_evaluation \
    --dataset_name "$DATASET_INDEX" \
    --split test \
    --predictions_path predictions.jsonl \
    --instance_ids "${IDS_B[@]}" \
    --namespace swebench \
    --cache_level instance \
    --max_workers 16 \
    --timeout 3600 \
    --run_id "$EVAL_RUN_B" \
    > accuracy.log 2>&1 < /dev/null &

  ACC_B_PID=$!
  echo "评测 PID=$ACC_B_PID"
  echo "日志 $EVAL_B/accuracy.log"
  cd "$AGENTINFER_DIR"
else
  echo "输入或评测环境检查失败，未启动评分" >&2
  false
fi
```

前一条命令启动评分后，查看日志；Ctrl+C 只退出下面的 tail。

```bash
tail -f "$EVAL_B/accuracy.log"
```

### 10.4 等待评分并查看两个分母

在同一 Bash 会话等待评测退出。确认退出码为 0，再读取报告。

```bash
wait "$ACC_B_PID"
ACC_B_STATUS=$?
echo "evaluation exit=$ACC_B_STATUS"

python3 - "$EVAL_B" <<'PY'
import json
import sys
from pathlib import Path

directory = Path(sys.argv[1])
run_id = (directory / "harness-run-id.txt").read_text(encoding="utf-8").strip()
rows = [
    json.loads(line)
    for line in (directory / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
    if line.strip()
]
window = json.loads((directory / "window.json").read_text(encoding="utf-8"))
model = rows[0]["model_name_or_path"].replace("/", "__")
report_path = directory / f"{model}.{run_id}.json"
report = json.loads(report_path.read_text(encoding="utf-8"))
resolved = report["resolved_instances"]
print("报告", report_path)
print(f"completed 子集精度 {resolved}/{len(rows)} = {resolved / len(rows):.2%}")
print(f"整个窗口解决率 {resolved}/{len(window)} = {resolved / len(window):.2%}")
print("空补丁", report["empty_patch_instances"])
print("评测错误", report["error_instances"])
PY
```

评测错误需要结合实例日志核查，不能直接当作正常未解决任务。整窗口分母仍为 256；
例如窗口中有 185 个 completed，两个分母分别是 185 和 256。

## 11. 重连终端后恢复路径

只恢复已有目录时，不要再次启动 benchmark 或重新 prepare。RUN_A、RUN_B 可以从保存文件读取。
也可以将已有 run 的绝对路径直接赋给这两个变量。

```bash
cd "$AGENTINFER_DIR"
RUN_A="$(cat "$AGENTINFER_DIR/results/manual-run-a.txt")"
RUN_B="$(cat "$AGENTINFER_DIR/results/manual-run-b.txt")"
EVAL_A="$RUN_A/evaluations/first-256"
EVAL_B="$RUN_B/evaluations/first-256"

echo "$RUN_A"
echo "$RUN_B"
```

旧的 `first-256-<唯一标识>` 目录应将 EVAL_A 或 EVAL_B 设为那个实际目录。
如果旧目录没有 selection.json，评分时手动设置对应 EVAL_RUN_A 或 EVAL_RUN_B，
并执行相同的 mapfile 和官方 harness 命令，不能读取不存在的 selection.json。
新终端中不能 wait 旧会话的子进程，应通过日志、manifest 和报告判断完成状态。

## 12. 结果范围和验证记录

- `whole-run.txt` 是整轮指标；窗口 metrics 中同名 wall 字段是最早任务开始到第 256 个任务结束的跨度。
- 普通吞吐使用入选任务 session 的请求；只有另加 `--window-throughput` 才会输出 `window_*` 扩展指标。
- `window_*` 使用相同时间区间内结束的全部请求，可能包含未入选任务，比较时不要混用两套分子。
- worker 冷启动发生在 benchmark 提交前，模型重载时间不计入该 run 的 wall。
- 没有窗口后端采样时，`vllm_*` 等指标可能为 None，不能填 0 或套用整轮数值。
- 统计和精度各自从同一个原始 run 筛选，按 `(finished_at, task_position, instance_id)` 排序；本文另做清单一致性检查。
- 本地镜像检查通过时，手动跳过 pull；不要再执行总控流程中的镜像下载步骤。
- 两个 run 的窗口可能不同，应分别检查本次 predictions 对应的镜像。

本文为逐条手工操作，每个后台命令之后都需要按上述条件确认结束，再执行后续步骤。
命令块通过 Bash 语法检查，嵌入的 Python 代码通过语法检查；尚未在 A3 上执行完整校准、benchmark 或 Docker 评分。
没有在本文加入实测性能或精度结论。
