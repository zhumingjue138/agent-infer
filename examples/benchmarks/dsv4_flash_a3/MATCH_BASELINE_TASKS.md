# 按基线任务编号匹配 TTL 性能统计

独立入口是 `tools/summarize_matching_tasks.py`，调用方式为 `python3 -m tools.summarize_matching_tasks`。
原来的 `tools/summarize_first_completed.py` 保留前 K 完成任务统计用途。

适用于这组实验：基线运行 2N 个任务、并发 N，TTL 运行 3N 个任务、并发 N。
例如基线 256 个、TTL 384 个、并发均为 128。两份 run 已经完成，直接读取原始产物重新统计即可。

默认统计集合由基线整轮的 `instance_id` 决定。TTL 中结束最早的 256 个任务可能是另一批 ID，
本模式会从 TTL 结果中逐个匹配基线的全部 ID，包含两边各自的 completed 和 failed 任务。

若基线也运行了 3N 个任务、只统计最早结束的 2N 个，可加 `--reference-count 256`，
先选出基线窗口，再从 TTL 匹配相同 ID；完整命令见第 8 节。

## 1. 设置已有 run 路径

在更新后的 `dsv4-flash-W4A8` 分支仓库根目录执行，将下面两条路径替换为实际目录。

```bash
RUN_BASE="$PWD/results/your-baseline-256x128-run"
RUN_TTL="$PWD/results/your-ttl-384x128-run"

test -f "$RUN_BASE/manifest.json"
test -f "$RUN_BASE/task_index.json"
test -f "$RUN_TTL/manifest.json"
test -f "$RUN_TTL/task_index.json"
```

两份 run 均须完整结束：manifest 的 status 为 completed，finished_at 非空。
这表示整轮执行结束，允许其中的任务 outcome 为 failed。
工具会核对 task_index 与 result.json 的任务集合、状态、重复 ID、session 归属及已配置的 task_num 数量。

## 2. 查看基线同一批任务的性能

基线也用这个入口，以保持和 TTL 相同的统计口径。基线匹配自己时会选入全部 2N 个任务。

```bash
python3 -m tools.summarize_matching_tasks "$RUN_BASE" \
  --match-run "$RUN_BASE" \
  --format metrics
```

## 3. 查看 TTL 中基线同编号任务的性能

这里读 TTL 的耗时、请求和 token 数据，用基线提供需要匹配的 ID。

```bash
python3 -m tools.summarize_matching_tasks "$RUN_TTL" \
  --match-run "$RUN_BASE" \
  --format metrics
```

输出仍是 `指标名: 数值`，包括任务成功/失败数、任务耗时分位数、请求数、token 数、吞吐、延迟和 TTFT。
仅通过 instance_id 匹配，不能按 task_position 或两个目录中的数组下标对应。
请求归属使用 TTL 自己的 session_id，不能直接拿基线 session_id 过滤 TTL 请求。

- 基线有 256 个任务时，TTL 选入的 completed_tasks 与 failed_tasks 之和必须为 256。
- 基线中 failed 的 ID 也保留；该任务在 TTL 中可以是 completed，也可以是 failed。
- TTL 中没有对应 ID 时会报出缺失编号，不会用其他更早结束或成功的任务补齐。
- 未指定 `--reference-count` 时，基线目录中的全部任务都是参考集合；384 任务基线会匹配 384 个 ID，不会猜测 256。
- 不要同时写 `--count`；限制基线窗口使用 `--reference-count`。无需 `--include-failed`，失败和超时任务始终保留名额。
- 匹配模式不接受 `--window-throughput`，该扩展会统计其他在途任务的请求，与当前同编号任务集合的口径不同。

## 4. 保存文本指标和带清单的 JSON

没有 --output 时仅打印到终端。可分别保存两组的指标与 JSON 审计清单。

```bash
mkdir -p "$RUN_BASE/performance/baseline-matched"
mkdir -p "$RUN_TTL/performance/baseline-matched"

python3 -m tools.summarize_matching_tasks "$RUN_BASE" \
  --match-run "$RUN_BASE" \
  --format metrics \
  --output "$RUN_BASE/performance/baseline-matched/metrics.txt"

python3 -m tools.summarize_matching_tasks "$RUN_TTL" \
  --match-run "$RUN_BASE" \
  --format metrics \
  --output "$RUN_TTL/performance/baseline-matched/metrics.txt"

python3 -m tools.summarize_matching_tasks "$RUN_BASE" \
  --match-run "$RUN_BASE" \
  --output "$RUN_BASE/performance/baseline-matched/summary.json"

python3 -m tools.summarize_matching_tasks "$RUN_TTL" \
  --match-run "$RUN_BASE" \
  --output "$RUN_TTL/performance/baseline-matched/summary.json"
```

JSON 包含以下核对信息。

| 字段 | 含义 |
| --- | --- |
| selection.reference_run | 用作参考的基线目录 |
| selection.reference_instance_ids | 基线全部任务 ID，保留其清单顺序 |
| selection.reference_task_count / selected_task_count | 基线任务数与实际匹配数，成功时二者相等 |
| selection.target_task_count / excluded_task_count | 本次目标 run 全部任务数与未参与统计的任务数 |
| selected_tasks | 目标 run 中匹配到的 instance_id、session_id、outcome 和结束时间等 |
| measurement_window | 实际计算 wall 的起止时间、时长、起点定义和请求归属范围 |

可以直接检查两组输出的入选 ID 是否完全一致。

```bash
python3 - "$RUN_BASE/performance/baseline-matched/summary.json" \
  "$RUN_TTL/performance/baseline-matched/summary.json" <<'PY'
import json
import sys
from pathlib import Path

baseline = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
ttl = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
baseline_ids = [task["instance_id"] for task in baseline["selected_tasks"]]
ttl_ids = [task["instance_id"] for task in ttl["selected_tasks"]]
assert baseline_ids == ttl_ids, "两边的任务 ID 不一致"
assert ttl_ids == ttl["selection"]["reference_instance_ids"]
print("两组任务 ID 一致，数量", len(ttl_ids))
print("TTL 未纳入统计的任务数", ttl["selection"]["excluded_task_count"])
print("TTL 统计时间范围", ttl["measurement_window"])
PY
```

## 5. wall、吞吐与样本范围

沿用已有辅助统计的起点定义：每个 run 自己最早任务的 started_at。
终点改为这批匹配任务中最晚的 finished_at。即使输出清单按基线顺序排列，也取最大结束时间计算终点。

| 指标 | 匹配模式使用的范围 |
| --- | --- |
| 任务数与任务耗时分布 | 匹配到的基线同编号任务 |
| 请求数、输入/输出 token、延迟和 TTFT | 这些目标任务自身 session 的原始请求 |
| run_wall_time_seconds | 目标 run 全部任务中最早 started_at，到匹配任务中最晚 finished_at |
| request/token throughput | 上述匹配任务的请求或 token 总量，除以上述 wall |
| vLLM 后端累计指标 | 仅有整轮快照时无法拆出这一批任务，保持不可用，不套用整轮值 |

两边都用第 2、3 节的匹配入口，可避免基线使用主仓整轮 wall、TTL 使用辅助窗口 wall 的混用。
TTL 额外的 N 个任务仍在原实验中参与调度和资源竞争；本功能只对齐统计对象，不改变已运行的负载。

## 6. 与原有前 K 完成模式的关系

原来的命令仍可使用：

```bash
python3 -m tools.summarize_first_completed "$RUN_TTL" \
  --count 256 \
  --include-failed \
  --format metrics
```

它按 TTL 的结束顺序选择前 256 个，不能保证与基线 ID 一致。
本次新需求应使用 `tools.summarize_matching_tasks --match-run`。
原手工手册、summarize.sh 和总控原有的前 K 模式仍保留原语义。
此次新增的是离线性能匹配入口，没有自动改动 benchmark 的任务数量或精度评测对象。
如另行比较精度，仍需独立核对评测清单，不能把旧的前 K 精度清单当成这批匹配 ID。

## 7. 验证范围

本地 CPU 测试覆盖：基线失败任务保留、TTL 任务位置与 session 改变、结束顺序不同、
额外任务请求排除、按匹配任务最大结束时间计算 wall、缺失/重复 ID、未完成 run、数据不完整、
原始请求缺失，以及与旧选择参数冲突的情况。

```bash
python -m pytest -q \
  tests/agentbench/test_summarize_first_completed.py \
  tests/tools/test_dsv4_flash_workflow.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-matching-rename --tb=short
# 49 passed
```

上述测试使用合成原始产物验证选择和重算逻辑。尚未对实际 A3 run 执行本次匹配统计，本文不包含实测性能结论。

## 8. 基线也只统计最早结束的 2N 个任务

例如基线和 TTL 各跑 384 个任务、并发 128，但基线性能只统计最早结束的 256 个任务。
此时匹配基线整轮 384 个 ID 不符合要求，需使用新增的 `--reference-count 256`。

以下选择口径与旧命令 `tools.summarize_first_completed --count 256 --include-failed` 一致：
按基线的 finished_at 排序，结束时间并列时按 task_position、instance_id 排序，失败和超时任务也占名额。
先固定这 256 个基线 ID，再匹配 TTL 的同编号任务；不再按 TTL 的开始或结束时间重新选择。
“最早结束”包含 completed 和 failed，不表示只取 outcome=completed。

两份 run 均完整结束后，在仓库根目录执行：

```bash
RUN_BASE="$PWD/results/your-baseline-384x128-run"
RUN_TTL="$PWD/results/your-ttl-384x128-run"
COUNT=256

# 基线：取基线最早结束的 256 个任务。
python3 -m tools.summarize_matching_tasks "$RUN_BASE" \
  --match-run "$RUN_BASE" \
  --reference-count "$COUNT" \
  --format metrics

# TTL：匹配上述基线窗口的相同 task ID，统计 TTL 自身的数据。
python3 -m tools.summarize_matching_tasks "$RUN_TTL" \
  --match-run "$RUN_BASE" \
  --reference-count "$COUNT" \
  --format metrics
```

基线沿用原性能命令也可；上面同时列出新入口，便于两边使用一致的 wall 和吞吐口径。
若基线整轮本来只有 256 个任务，指定 256 仍会选入全部任务。

可以保存两边 JSON 来核对所选 ID，并与原来的基线窗口对照：

```bash
BASE_PERF="$RUN_BASE/performance/first-finished-$COUNT-matched"
TTL_PERF="$RUN_TTL/performance/baseline-first-finished-$COUNT-matched"
mkdir -p "$BASE_PERF" "$TTL_PERF"

python3 -m tools.summarize_first_completed "$RUN_BASE" \
  --count "$COUNT" \
  --include-failed \
  --output "$BASE_PERF/original-window.json"

python3 -m tools.summarize_matching_tasks "$RUN_BASE" \
  --match-run "$RUN_BASE" \
  --reference-count "$COUNT" \
  --output "$BASE_PERF/summary.json"

python3 -m tools.summarize_matching_tasks "$RUN_TTL" \
  --match-run "$RUN_BASE" \
  --reference-count "$COUNT" \
  --output "$TTL_PERF/summary.json"

python3 - "$BASE_PERF/original-window.json" "$BASE_PERF/summary.json" \
  "$TTL_PERF/summary.json" <<'PY'
import json
import sys
from pathlib import Path

reports = [json.loads(Path(path).read_text(encoding="utf-8")) for path in sys.argv[1:]]
ids = [[task["instance_id"] for task in report["selected_tasks"]] for report in reports]
assert ids[0] == ids[1] == ids[2], "原基线窗口、匹配基线窗口与 TTL 的任务 ID 不一致"
print("三份任务 ID 一致，数量", len(ids[0]))
print("TTL 时间范围", reports[2]["measurement_window"])
PY
```

JSON 的 selection.reference_selection 为 first_completed；reference_total_task_count 是基线整轮任务数，
reference_task_count 是从中选取的窗口任务数，reference_instance_ids 是实际用于匹配的 ID。
TTL 缺少窗口内任一 ID 时会报错；基线任务不足指定数量也会报错，不会补其他任务。
wall 仍按各 run 最早任务开始到其匹配任务中最晚结束计算，不能直接使用基线的截止时间作为 TTL 的截止时间。
本参数仅用于性能统计，不自动更改精度评测清单。

扩展后的本地 CPU 验证命令如下，包含旧模式、开始时间模式和本次基线窗口匹配的回归测试：

```bash
python -m pytest -q \
  tests/agentbench/test_summarize_first_completed.py \
  tests/agentbench/test_summarize_first_started.py \
  tests/tools/test_dsv4_flash_workflow.py \
  tests/tools/test_export_program_config.py \
  --basetemp .test-tmp-reference-window --tb=short
# 77 passed
```

本次验证使用合成产物，尚未对真实 A3 run 执行统计。
