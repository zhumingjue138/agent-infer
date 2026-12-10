# 按开始时间取前 2N 个任务统计性能

独立入口为 `tools/summarize_first_started.py`，在仓库根目录通过
`python3 -m tools.summarize_first_started` 调用。既有 run 无需重新跑模型。

本工具按每个任务 `tasks/<instance_id>/result.json` 的 `started_at` 排序，选最早开始的 K 个任务。
N=128 时指定 `--count 256`，即前 2N 个。开始时间相同则依次按 `task_position`、`instance_id` 排序。
这里的开始时间是任务结果记录的开始时间；不是任务编号顺序、首次模型请求时间或结束时间。

失败和超时任务也占名额，不按 outcome 过滤，不用后面的成功任务补齐，因此无需 `--include-failed`。

## 1. 设置 run 和数量

在更新后的 `dsv4-flash-W4A8` 分支仓库根目录执行，将 run 路径替换为实际目录。

```bash
RUN_TTL="$PWD/results/your-ttl-384x128-run"
N=128
COUNT=$((2 * N))

test -f "$RUN_TTL/manifest.json"
test -f "$RUN_TTL/task_index.json"
test -f "$RUN_TTL/requests.jsonl"
```

请等整轮 benchmark 结束后执行。工具要求 manifest 的 status 为 completed、finished_at 非空，
并核对任务索引与所有 result.json 的 ID、状态、session 唯一性，以及已配置的 task_num。
未结束的 run 会报错，不会自动等待，也不会只对“当前已经结束的任务”按开始时间排序。
否则一个先开始、仍在运行的慢任务可能被错误排除。

## 2. 直接查看性能指标

```bash
python3 -m tools.summarize_first_started "$RUN_TTL" \
  --count "$COUNT" \
  --format metrics
```

输出为与现有工具一致的 `指标名: 数值` 格式，包含入选任务成功/失败数、任务耗时分布、
请求数、输入/输出 token、请求延迟、TTFT、wall 和吞吐。
completed_tasks 与 failed_tasks 之和应为 256；completed 代表 agent 执行完成，并非精度评测已解决。

## 3. 保存指标和任务清单

```bash
PERF_DIR="$RUN_TTL/performance/first-started-$COUNT"
mkdir -p "$PERF_DIR"

python3 -m tools.summarize_first_started "$RUN_TTL" \
  --count "$COUNT" \
  --format metrics \
  --output "$PERF_DIR/metrics.txt"

python3 -m tools.summarize_first_started "$RUN_TTL" \
  --count "$COUNT" \
  --format json \
  --output "$PERF_DIR/summary.json"
```

JSON 的 selected_tasks 按开始时间排列，包含任务 ID、session、outcome、开始/结束时间和耗时。
selection 记录选取方式和入选/排除数量；measurement_window 记录实际统计的起止时间。
可以查看并核对本次入选任务：

```bash
python3 - "$PERF_DIR/summary.json" <<'PY'
import json
import sys
from pathlib import Path

summary = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print("入选任务数", summary["selection"]["selected_task_count"])
print("统计时间范围", summary["measurement_window"])
for task in summary["selected_tasks"]:
    print(task["instance_id"], task["started_at"], task["finished_at"], task["outcome"])
PY
```

## 4. wall 与请求范围

| 指标 | 范围 |
| --- | --- |
| 任务数、任务耗时分布 | 按 started_at 选中的前 K 个任务，包含失败/超时 |
| 请求数、token、请求延迟和 TTFT | 仅入选任务自身 session 的原始请求，复用项目的请求聚合逻辑 |
| run_wall_time_seconds | run 中最早任务的 started_at，到入选任务中最晚的 finished_at |
| 请求/token 吞吐 | 入选任务对应的请求或 token 总量，除以上述 wall |
| vLLM 整轮累计指标 | 无法从整轮快照分出这批任务，保持 None，不套用整轮数值 |

wall 的终点不是“第 K 个开始任务的开始时间”，也不是排序后最后一项的结束时间。
例如先开始的慢任务在 100 秒结束，最后入选的任务在 60 秒结束，统计仍需覆盖到 100 秒。
额外的 N 个任务在原实验中仍参与调度和资源竞争，但其请求和 token 不计入本次汇总。

## 5. 与其他两种方式的区别

| 工具 | 选择依据 |
| --- | --- |
| tools.summarize_first_completed | 按结束时间取前 K 个；包含失败时需加 --include-failed |
| tools.summarize_first_started | 按开始时间取前 K 个，始终包含失败/超时 |
| tools.summarize_matching_tasks | 匹配基线全部 ID，或通过 --reference-count 取基线最早结束窗口再匹配相同 ID |

按开始时间取前 2N，仍不保证与基线的 2N 个任务 ID 一致。
如需严格对齐任务编号，使用 [按基线任务 ID 匹配统计](MATCH_BASELINE_TASKS.md)。
本入口只增加离线性能统计，不改 benchmark 任务数、已有总控或精度评测的任务集合。
旧 swebench_window.py prepare 仍按结束时间选任务，不能将其现成精度清单视为本工具的入选清单。

## 6. 验证范围

本地使用合成产物覆盖了开始/结束顺序不同、开始时间并列、时区、失败任务占名额、慢任务决定 wall、
其余任务请求排除、JSON/文本输出，以及未结束 run、缺失结果/时间戳、重复 ID/session 等错误。

```bash
python -m pytest -q \
  tests/agentbench/test_summarize_first_started.py \
  tests/agentbench/test_summarize_first_completed.py \
  tests/tools/test_dsv4_flash_workflow.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-first-started-release --tb=short
# 68 passed
```

尚未对实际 A3 run 执行本次统计；此文档不包含实测性能结论。
