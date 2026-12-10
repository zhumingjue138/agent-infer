# A3 上的 DeepSeek-V4-Flash 两场景运行步骤

本目录整理使用相同 worker 启动配置、每组 benchmark 前冷启动的两组 JiuwenSwarm 实验。

逐条复制执行的完整命令见 [两场景手工命令手册](MANUAL_COMMANDS.md)。

基线跑 2N、TTL 跑 3N，且要统计与基线完全相同任务编号的性能时，请使用
[按基线任务 ID 匹配统计](MATCH_BASELINE_TASKS.md) 的独立入口 `tools.summarize_matching_tasks`。
以下 `tools.summarize_first_completed` 的前 K 完成模式保留原语义。

如果基线也是跑 3N、只统计最早结束的 2N 个任务，在匹配命令中加 `--reference-count 256`，
先确定基线窗口再匹配 TTL；具体命令见上述文档第 8 节。

需要按开始时间取前 2N 个任务的性能时，使用
[按开始时间统计](FIRST_STARTED_TASKS.md) 的独立入口 `tools.summarize_first_started --count 256`。

| 场景 | 请求路径 | 后端 metrics |
| --- | --- | --- |
| baseline | AgentBench → worker `8000` | worker `8000/metrics` |
| program | AgentBench → Program Scheduler router `3001` → worker `8000` | worker `8000/metrics` |

两组默认均为 **384 个任务、128 并发，按结束时间选前 256 个终态任务**。
失败、超时任务占窗口名额；精度只评测这个窗口中的 `completed` 任务，不从窗口外补任务。
结束时间相同时，两套脚本均按 `task_position`、`instance_id` 排序。

分支名为 `dsv4-flash-W4A8`，本次提供的实际 worker 命令使用
`DeepSeek-V4-Flash-0731-w8a8`。脚本按这条实际命令保留模型路径，可用 `MODEL_PATH` 覆盖。

## 一键运行完整流程

先完成第 1 节的环境准备。在同一个 Linux 容器内提供模型、JiuwenSwarm、router 二进制、
SWE-bench 4.1.0、数据集和可访问的 Docker daemon。总控脚本会先检查这些依赖。

在仓库根目录执行，`ROUTER_DIR` 改为实际编译 router 的目录。

```bash
export ROUTER_DIR=/path/to/your/vllm-router
export MODEL_PATH=/home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8

nohup bash examples/benchmarks/dsv4_flash_a3/run_all.sh both \
  > workflow-all.log 2>&1 < /dev/null &
echo "workflow PID=$!"
tail -f workflow-all.log
```

默认 N=128、总任务数 384、窗口任务数 256。完整执行顺序如下。

1. 检查依赖，启动 worker 并等待 `/v1/models` 中的 `dsv4` 就绪。
2. 跑完 baseline benchmark，确认 run 已结束。
3. 统计最早结束的 256 个终态任务，冻结相同精度窗口，下载镜像并等待精度评测结束。
4. 按需在空闲旧 worker 上校准并合并配置，然后停止旧 worker、等待端口释放、重启 worker，最后启动 router。
5. 跑完 program benchmark，执行相同的窗口统计、镜像下载和精度评测。
6. 保存状态与产物路径，关闭本脚本启动的 router 和 worker。

各阶段按顺序等待完成；benchmark 期间不会并行运行精度测试。
两个场景之间必须冷启动 worker。重新校准也会预热服务，所以总控在校准后重启，再进行 TTL benchmark。
使用现成 JSON 时，同样在两个场景之间重启；单独运行 program 且跳过校准时，新启动的 worker 可直接用于 benchmark。
精度底层仍调用你确认的官方 harness 命令，默认 16 并发、3600 秒单用例超时。
总控不增加 benchmark 或精度的整体超时；`--startup-timeout` 默认 1800 秒，仅用于等待服务启动。

也可以单独运行一个场景。

```bash
bash examples/benchmarks/dsv4_flash_a3/run_all.sh baseline
bash examples/benchmarks/dsv4_flash_a3/run_all.sh program
```

严格冷启动自动流程由总控自己启动和重启 worker，`both --reuse-worker` 会被拒绝。
只有已手工冷启动的单场景可以显式复用；program 还必须跳过校准。总控不会停止这个已有 worker，
也无法验证它此前是否处理过推理请求。

```bash
bash examples/benchmarks/dsv4_flash_a3/run_all.sh program --skip-calibration --reuse-worker
```

仓库根目录的 [program-scheduling.json](../../../program-scheduling.json) 保存所提供的历史配置，
包含 `binding_only=false`、`global_queue=false`、1457130 容量、TTL、队列和
`decode_throughput_alpha=0.2` 等设置。默认以它为基础重新校准，仅替换六个拟合系数。
容量配置应对应当前 worker 的实际部署；容量发现与覆盖方法见第 4.1 节链接的校准文档。

要直接使用这份历史系数，可以跳过重新校准。

```bash
bash examples/benchmarks/dsv4_flash_a3/run_all.sh both --skip-calibration
# 或显式指定另一份配置
bash examples/benchmarks/dsv4_flash_a3/run_all.sh program \
  --skip-calibration --program-config "$PWD/program-scheduling.json"
```

默认结束后清理自己启动的服务，异常或中断时也会停止自己的服务和当前阶段的子进程组。
某个阶段失败会停止后续阶段，日志和已生成产物会保留。
若希望成功后保留本脚本启动的服务，添加 `--keep-services`；失败时仍会清理。
不要同时启动多个使用同一 worker/router 端口的总控流程。

总控首先打印 `results/dsv4-flash-a3/workflow-<UTC时间>-<PID>/workflow.json` 的实际路径。
该文件记录当前阶段、每一步日志、服务 PID，以及两组 run、性能目录和精度目录。
该目录的 `program-scheduling.used.json` 保存 router 实际收到的配置；`logs/accuracy-*.log`
保存原有精度输出；结果判读只看官方报告的成功解决任务数。各 run 目录仍含原始 benchmark 产物，不覆盖旧 run。
底层 `run_bench.sh`、`start_router.sh` 通过前台模式交给总控等待；单独使用时仍保持原来的后台启动行为。

## 1. 准备环境

下面的命令在 Linux Bash 中执行。在你现有的 vLLM / vLLM-Ascend 镜像内准备此分支、模型和 JiuwenSwarm。
性能统计在装有本分支 AgentInfer 的 Python 环境执行；精度环境还需 SWE-bench、数据集和 Docker daemon。
如果使用另一评测容器，确保其能访问同一 run 目录、数据集，以及预下载镜像所在的 Docker daemon。

```bash
git clone --single-branch --branch dsv4-flash-W4A8 \
  https://github.com/zhumingjue138/agent-infer.git agent-infer-dsv4-flash
cd agent-infer-dsv4-flash
python3 -m pip install -e .

export MODEL_PATH=/home/models/Eco-Tech/DeepSeek-V4-Flash-0731-w8a8
export MODEL_NAME=dsv4
export N=128
export TASK_NUM=384
export WINDOW_COUNT=256

python3 -m pip show vllm vllm-ascend agentinfer
command -v jiuwenswarm
test -f data/swebench/instances.jsonl
```

精度所需依赖在实际执行评测的容器内安装。如果已经安装，可检查版本后复用。

```bash
python3 -m pip install -r examples/benchmarks/dsv4_flash_a3/requirements-evaluation.txt
python3 -c 'from importlib.metadata import version; import docker; print(version("swebench")); print(docker.from_env().ping())'
```

这里的 `128` 是 benchmark 并发 N，`256` 是窗口任务数；SWE-bench 的 `16` 是独立的评测并发。
改变 N 时应同步修改显式设置过的 `TASK_NUM` 和 `WINDOW_COUNT`。脚本未指定这两项时默认计算为 3N、2N。

脚本从自身位置定位仓库根目录。相对 run 路径也相对于仓库根目录解释；推荐复用脚本保存的绝对路径。
默认 `PYTHON_BIN=python3`，可通过环境变量指定容器内的其他解释器。

## 2. 启动基线 worker

两场景使用相同的启动脚本和参数，但应使用冷启动后的不同 worker 进程。默认 DP=4、TP=4。

```bash
mkdir -p logs/dsv4-flash-a3
nohup bash examples/benchmarks/dsv4_flash_a3/start_worker.sh \
  > logs/dsv4-flash-a3/worker.log 2>&1 < /dev/null &
echo "worker PID=$!"
tail -f logs/dsv4-flash-a3/worker.log
```

日志确认服务已启动后，在另一终端检查服务。

```bash
curl -fsS http://127.0.0.1:8000/v1/models
curl -fsS http://127.0.0.1:8000/metrics > /dev/null
```

请顺序运行两个 benchmark，并在空闲 worker 上校准。保留镜像版本、worker 日志、是否重启及缓存状态，
便于解释两组结果。本节手动启动方式不会自动重启或清理 worker；总控方式的清理规则见前文。

## 3. 基线场景

### 3.1 运行 3N / N benchmark

```bash
bash examples/benchmarks/dsv4_flash_a3/run_bench.sh baseline
RUN_BASE="$(cat results/dsv4-flash-a3/latest-baseline.txt)"
echo "$RUN_BASE"
```

脚本以 `nohup` 启动，并打印 PID、结果目录和日志路径。等待 benchmark 结束后再进行以下统计。
可以查看打印的日志，以及 run 中 `manifest.json` 的状态。PID 仅表示进程已启动，实际进度以日志为准。

默认结果名包含 `384x128-baseline`、时间和进程号，避免和另一场景混用。

### 3.2 统计前 2N 个结束任务

```bash
bash examples/benchmarks/dsv4_flash_a3/summarize.sh "$RUN_BASE"
```

核心窗口统计命令为以下内容，失败任务的计数由 `--include-failed` 控制。

```bash
python3 -m tools.summarize_first_completed "$RUN_BASE" \
  --count 256 \
  --include-failed \
  --format metrics
```

此命令在终端直接打印 `指标名: 数值`；没有 `--output` 不会落盘。
请求和 token 按入选任务 session 聚合，吞吐分母为该窗口 wall。包装脚本额外保存整轮指标和清单，
并增加 `window_*` 扩展字段；普通字段与上面的主命令相同。输出位置见后文。
如需其他任务数，可用 `summarize.sh "$RUN_BASE" 200`；精度也要将 `WINDOW_COUNT` 设为相同值。

### 3.3 冻结精度窗口并提前下载镜像

```bash
EVAL_BASE="$RUN_BASE/evaluations/first-256"

python3 ./swebench_window.py prepare 128 "$RUN_BASE" \
  --output-dir "$EVAL_BASE"

python3 ./swebench_window.py pull "$EVAL_BASE"
```

`prepare` 创建冻结清单和 predictions，不运行评测；`pull` 只下载清单内 completed 任务的
`linux/amd64` SWE-bench 实例镜像。Docker daemon 需能执行这些镜像。
同一个输出目录只准备一次；需重新选择时使用新的 `--output-dir`，避免覆盖已有评测。

### 3.4 单独运行精度

在已经安装 SWE-bench 4.1.0、能访问 Docker 和这些文件的评测容器中执行。

```bash
nohup python3 -u ./swebench_window.py evaluate "$EVAL_BASE" \
  --dataset-index "$PWD/data/swebench/instances.jsonl" \
  --max-workers 16 \
  --timeout 3600 \
  > "$EVAL_BASE/accuracy.log" 2>&1 < /dev/null &
echo "evaluation PID=$!"
tail -f "$EVAL_BASE/accuracy.log"
```

并发为 16，单用例超时为 3600 秒；不增加整体超时。

也可使用包装脚本分别执行这三个步骤；默认 N 和窗口数来自环境变量。

```bash
bash examples/benchmarks/dsv4_flash_a3/accuracy.sh prepare "$RUN_BASE"
bash examples/benchmarks/dsv4_flash_a3/accuracy.sh pull "$RUN_BASE"
bash examples/benchmarks/dsv4_flash_a3/accuracy.sh evaluate "$RUN_BASE"
```

两套命令选择一种使用，避免对同一个目录重复 `prepare`。
包装脚本可用 `EVAL_MAX_WORKERS`、`EVAL_TIMEOUT`、`DATASET_INDEX`、`EVAL_DIR` 覆盖评测参数。

### 3.5 已有 predictions 清单的直接运行方式

如果使用的是之前保存的 `evaluations/first-256-<唯一标识>`，且目录内已有筛选好的
`predictions.jsonl`，可以沿用直接调用官方 harness 的方式。
旧目录可能没有本次辅助脚本需要的 `selection.json`；此时无需重新生成或覆盖原清单。

```bash
EVAL_DIR="$RUN_BASE/evaluations/first-256-your-existing-id"
bash examples/benchmarks/dsv4_flash_a3/run_harness.sh \
  "$EVAL_DIR" "$PWD/data/swebench/instances.jsonl"
```

这对应之前的 `mapfile -t IDS` 加 `python3 -m swebench.harness.run_evaluation` 命令：
仅评测 predictions 中的 ID，默认 16 并发、3600 秒单例超时，无额外整体超时。
脚本另生成唯一 harness run ID，避免不同 run 的 `first-256` 同名；实际值保存在 `harness-run-id.txt`。
该方式直接运行 harness；结束后按手工命令手册读取官方报告的 `resolved_instances`，只汇总成功解决任务数。

主仓 `vllm bench serve --agentinfer evaluate --result-path RUN_DIR --config CONFIG` 默认选择
整轮 run 的 completed 任务，未按本目录的前 K 终态窗口筛选。若直接传入整个 3N run，
它与这里的窗口精度集合不同。主仓配置还包含整体超时字段；删掉该字段会使用主仓默认值，
不能据此认为已取消整体超时。这里的窗口流程直接调用官方 harness。

## 4. Program Scheduler 场景

### 4.1 校准并生成调度配置

校准时保持空闲 worker 在 `8000` 运行。prefill 与 decode 均固定到 DP rank 0。
校准完成后、启动 TTL router 和 benchmark 前，完整重启 worker；手工步骤见
[命令手册第 6.3 节](MANUAL_COMMANDS.md)。
采集矩阵保留提供的 prompt lengths、batch sizes、context lengths、repeats 和输出 token 数。

```bash
export CALIBRATION_BACKEND_URL=http://127.0.0.1:8000
export MODEL_NAME=dsv4
bash examples/benchmarks/dsv4_flash_a3/calibrate.sh
```

该步骤前台运行，依次生成以下产物。

```text
results/calibration-<UTC时间>-<PID>/
  prefill.log
  decode.log
  prefill/
  decode/
  calibration.json
  program-scheduling.calibrated.json
```

若仓库根目录存在 `program-scheduling.json`，会保留其中调度设置，只合并六个拟合系数；
否则生成包含两个成本模型的配置，其余行为取决于当前 router 的默认设置。
可用 `BASE_CONFIG` 显式指定基础配置。校准工具的容量发现和稀疏注意力说明见
[校准文档](../../../tools/calibration/README.md)。

采集和合并都使用同一个 `CALIBRATION_DIR`。脚本不再读取另一个固定的
`tools/calibration/results/calibration.json`。最终配置路径保存在
`results/dsv4-flash-a3/latest-program-config.txt`。

如已有本次部署的校准产物，可单独运行合并。

```bash
export CALIBRATION_DIR="$PWD/results/your-calibration-run"
python3 -m tools.calibration.export_program_config \
  --profile "$CALIBRATION_DIR/calibration.json" \
  --base-config "$PWD/program-scheduling.json" \
  --output "$CALIBRATION_DIR/program-scheduling.calibrated.json"
```

若没有基础配置，省略 `--base-config`。手动合并后，启动 router 时显式传入生成文件。

### 4.2 启动 router

使用你已经编译好的、支持 `--enable-program-scheduling` 等参数的 `vllm-router`。
设置实际的 router 仓库目录。

```bash
export ROUTER_DIR=/path/to/your/vllm-router
export WORKER_URL_0=http://127.0.0.1:8000
export DP_PER_WORKER=4

bash examples/benchmarks/dsv4_flash_a3/start_router.sh
curl -fsS http://127.0.0.1:3001/v1/models
```

脚本读取刚才保存的 calibrated 配置，使用 `cache_aware`、Program Scheduling、
服务端口 `3001`、router Prometheus 端口 `29000`。启动时会打印日志、PID 和配置路径，
并在日志旁保存实际使用的配置副本。

使用手动合并的配置或另一个已有配置时，显式传入路径。

```bash
bash examples/benchmarks/dsv4_flash_a3/start_router.sh \
  "$CALIBRATION_DIR/program-scheduling.calibrated.json"
```

这一步实际读取生成的 calibrated 文件，避免合并后仍误用原 `program-scheduling.json`。

### 4.3 运行相同的 benchmark

```bash
bash examples/benchmarks/dsv4_flash_a3/run_bench.sh program
RUN_PROGRAM="$(cat results/dsv4-flash-a3/latest-program.txt)"
echo "$RUN_PROGRAM"
```

与基线相同的 384 个任务、128 并发、7200 秒任务超时、JiuwenSwarm 和 `code.normal`。
请求地址改为 `http://127.0.0.1:3001`，后端指标仍从 `http://127.0.0.1:8000/metrics` 获取。
router 自己的 `29000` 指标与后端 vLLM 指标是不同来源。

### 4.4 性能统计及精度评测

等待本次 benchmark 结束，复用同一流程，只替换 run 目录。

```bash
bash examples/benchmarks/dsv4_flash_a3/summarize.sh "$RUN_PROGRAM"

EVAL_PROGRAM="$RUN_PROGRAM/evaluations/first-256"
python3 ./swebench_window.py prepare 128 "$RUN_PROGRAM" \
  --output-dir "$EVAL_PROGRAM"
python3 ./swebench_window.py pull "$EVAL_PROGRAM"
```

完成预下载后再单独启动精度。

```bash
nohup python3 -u ./swebench_window.py evaluate "$EVAL_PROGRAM" \
  --dataset-index "$PWD/data/swebench/instances.jsonl" \
  --max-workers 16 \
  --timeout 3600 \
  > "$EVAL_PROGRAM/accuracy.log" 2>&1 < /dev/null &
echo "evaluation PID=$!"
```

每个 run 都使用自己的 EVAL 目录和唯一 harness run ID。两组同时评测时总并发为 32，
需确保 CPU、内存和磁盘资源足够；评测错误和超时应核查日志后再比较精度。

## 5. 性能统计口径与输出

`summarize.sh` 保存以下文件。

```text
RUN_DIR/
  performance/
    whole-run.txt
    first-256/
      metrics.txt
      summary.json
  evaluations/
    first-256/
      window.json
      selection.json
      predictions.jsonl
      accuracy.log
```

性能脚本从 `tasks/*/result.json` 读取实际结束时间，按
`(finished_at, task_position, instance_id)` 排序；不用 `task_index.json` 的数组顺序。
`--include-failed` 使失败任务占位，不补入后续成功任务。任务和请求分位数从入选原始记录重算。

### 5.1 wall time 与吞吐

| 输出 | 时间或样本范围 |
| --- | --- |
| `whole-run.txt` 的 `run_wall_time_seconds` | 读取主仓 finalized summary 中的整轮 wall |
| 窗口 `metrics.txt` 的同名字段 | 全部任务最早的 `started_at` 到入选第 K 个任务的 `finished_at` |
| 普通 request / token 指标及吞吐 | 入选 K 个任务的 session 请求；分母为上面的窗口 wall |
| `window_*` 指标 | 在同一时间区间内结束的全部请求，包含尚未结束任务的请求 |

worker 冷启动在提交 benchmark 前完成，模型重载不计入 run wall。
普通 AgentBench 整轮 wall 从 `manifest.created_at` 计时，终点包含任务执行后的代理关闭和部分证据采集。
辅助脚本的窗口 wall 使用任务时间边界，沿用其已有字段名。因此即使取全部任务，也可能与整轮 wall 不同，
不能将两种吞吐直接当成同一口径比较。Terminal-Bench 另有扣除镜像准备时长的规则。

两组对照时使用相同的 K、起止口径和吞吐字段。窗口 `summary.json` 保存入选 instance/session ID 和原始聚合；
其中 `window_throughput.duration_seconds` 给出窗口时长。`window_*` 的分子包含未入选任务的请求，
与只按入选任务 session 统计的分子不同。

### 5.2 缺失指标与精度结果

只有整轮起止快照的 vLLM 累计指标，无法还原第 K 个任务结束时的后端窗口增量。
窗口指标中的 `vllm_*`、无对应原始样本的 TTFT / cache 指标可能为 `None`。
这些值不代表 0；不要将整轮后端数值直接填入窗口报告。

精度完成后，结果对比只看官方报告中的 `resolved_instances`，即成功解决的 task 数。
原有评测脚本、日志和报告输出保持原样；读取这个字段的命令见手工命令手册。
官方原始报告及实例日志保留作为依据。

## 6. 验证范围

本目录配置来自所提供的两场景命令，提供可复核脚本、窗口清单、原始日志路径和校准配置。
CPU 测试覆盖窗口顺序、失败占位、时间相同时两套清单一致，以及校准系数合并。

本次本地执行的 CPU 测试命令及结果如下。

```bash
python -m pytest -q \
  tests/agentbench/test_summarize_first_completed.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-first-2n-pass --tb=short
# 15 passed
```

新增的五个 Python 文件通过 `ruff check` 和 `ruff format --check`；八个 Shell 文件通过 `bash -n`。
仓库的 SPDX header 与 pytest 标签检查脚本均通过。
完整 `pre-commit run --files <本次文件清单>` 在本机安装 hook 隔离环境时阻塞，未完成；
不将以上独立检查等同于完整 pre-commit 通过。

本次整理未在 A3 上执行模型加载、完整校准、384 任务 benchmark 或 Docker 精度评测；
这些操作需要实际模型、现有镜像、JiuwenSwarm、router 二进制和评测 Docker 环境。
本目录不包含实测性能或精度结论。

新增总控流程另执行以下 CPU 测试，结果为 28 passed。

```bash
python -m pytest -q \
  tests/tools/test_dsv4_flash_workflow.py \
  tests/agentbench/test_summarize_first_completed.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-workflow-release --tb=short
```

覆盖阶段顺序、校准配置传递、已有 worker 的所有权、失败后停止后续步骤、服务异常退出、
历史配置中非拟合参数的保留。总控完整流程同样尚未在 A3 和真实 Docker 评测环境上执行。
本地还用假进程验证前台模式：benchmark 的退出码 7、router 的退出码 9 均传回调用方；
九个 Shell 文件通过 `bash -n`。该检查未启动真实模型或 router。
新增文件的 pre-commit Ruff hook 在安装隔离环境时也未完成；独立执行的 Ruff 检查与格式检查通过。

冷启动修正新增验证：两组使用不同 worker PID；重新校准之后仍会重启；端口未释放时禁止启动下一组；
需自动重启的场景禁止复用不属于本流程的 worker。实际冷启动效果仍需在 A3 上验证。

冷启动修正的本地测试命令和结果如下；该测试使用假服务进程验证控制流程，不代替真实 A3 测试。

```bash
python -m pytest -q \
  tests/tools/test_dsv4_flash_workflow.py \
  tests/agentbench/test_summarize_first_completed.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-cold-release --tb=short
# 36 passed
```

独立 Ruff、SPDX 和测试标签检查通过。两份文档共 67 个 Bash 命令块、21 段 Python 代码通过语法检查。

结果判读说明：本次对比只看官方 `resolved_instances` 的成功解决 task 数；脚本行为保持原样。
