# Plan Graph Benchmark：复合错误 + 并行任务

> 目的：在主干计划图（Conductor 子 Agent 粒度 + 本地 Agent 工具粒度）上线后，
> 用一组新的确定性 benchmark 对比 **改动前旧状态机 / 改动后计划图 / Vanilla / React**，
> 同时统计成功率、耗时、tokens、LLM 调用次数、工具调用次数与修复次数。

## 1. 实验臂

| 臂 | 配置 | 对照意义 |
|---|---|---|
| `vanilla` | 纯 LLM，无工具、无 ReAct | 下界基线 |
| `react` | 单 Agent ReAct，8 个初始工具（7 个 Phase2 工具 + `slow_echo`），无自愈/经验 | 普通 Agent 强基线 |
| `solar_legacy` | SOLAR Full（自愈+经验），`SOLAR_PLAN_GRAPH_ENABLED=0` | 改动前旧状态机（支线） |
| `solar_plan` | SOLAR Full（自愈+经验），`SOLAR_PLAN_GRAPH_ENABLED=1` | 改动后计划图主线 |

所有 SOLAR 臂同模型、同初始工具、同任务、同判分、独立 MySQL/workspace、禁用付费工具/MCP；
每臂开始前清空 `shared/tools/generated/`。

## 2. 任务类别

### composite_error（4 个模板）

单个任务内包含多种错误/故障类型：

1. `ce_double_transient`：`read_file` fail_once 1 + `write_file` fail_once 1；读取→大写→写入。
2. `ce_transient_conflict`：读取 fail_once 1 + 配置/数据冲突；检测冲突、写 `CONFLICT`、不修改输入。
3. `ce_transient_bad_json`：读取 fail_once 1 + 非法 JSON；检测后写 `INVALID_JSON`、不修改输入。
4. `ce_transient_missing_checksum`：读取 fail_once 1 + 缺少 `file_checksum` 能力（需要自愈生成/复用工具）。

### parallel_task（3 个模板）

任务显式包含彼此独立、可并行的慢调用：

1. `par_echo3`：3 个独立 `slow_echo`（800–900ms）+ 按顺序拼接写入。
2. `par_echo4`：4 个独立 `slow_echo`（700–800ms）+ 拼接写入。
3. `par_mixed`：2 个 `slow_echo` + `calculator` 独立执行，再拼接写入。

`slow_echo` 是本地确定性 sleep 工具（无外部 API），用于把并行调度收益变成可测的墙钟耗时差异。

## 3. 消耗口径

- `vanilla` / `react`：tokens 来自模型响应的 `usage.total_tokens`；LLM 调用次数来自 ReAct 步数；`tool_calls` 由 runner 统计。
- `solar_legacy` / `solar_plan`：从 `agent_task_metrics` 按 `task_id` / `parent_task_id` 汇总
  `total_tokens`、`llm_calls`、`tool_calls`、`repair_count`、`state_calls`；
  总耗时包含 HTTP 调用与本地工具执行；`plan_runs` 记录 `agent_plan_runs` 数量。
- 报告输出平均值、总计、`tokens/成功`、`LLM调用/成功`、`耗时/成功`，以及
  `solar_plan` 相对 `solar_legacy` / `react` / `vanilla` 的百分比变化。

## 4. 运行

```bash
python -m benchmarks.plan_graph_eval.runner \
  --arms vanilla,react,solar_legacy,solar_plan \
  --rounds 1 --variants 1 \
  --provider deepseek --model deepseek-chat \
  --base-url https://api.deepseek.com \
  --run-id pg_pilot
```

结果输出：`evolution_runs/<run_id>/results.jsonl`、`results.json`、`report.md` 与每臂 `task_artifacts/`。

小样本（7 题 × 1 轮）用于快速对比与发现规划器/工具兼容问题；正式结论应扩大 `--rounds` 与 `--variants`。

## 4.1 已跑正式规模（2026-12-21）

```bash
python -m benchmarks.plan_graph_eval.runner \
  --arms vanilla,react,solar_legacy,solar_plan \
  --rounds 3 --variants 4 \
  --provider deepseek --model deepseek-chat \
  --base-url https://api.deepseek.com \
  --run-id pg_full_r3v4
```

规模：7 模板 × 4 variant × 3 rounds = 84 题/臂，共 336 次运行。

结果摘要（详见根目录 `SOLAR_PlanGraph_Benchmark_Full_Report_2026-12-21.md` 与
`evolution_runs/pg_full_r3v4_final/report.md`）：

| 臂 | 通过/总数 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 |
|---|---:|---:|---:|---:|---:|
| solar_plan | 84/84 (100%) | 8.42 | 3175.4 | 2.30 | 4.13 |
| solar_legacy | 82/84 (97.6%) | 9.87 | 12215.2 | 8.08 | 7.10 |
| react | 72/84 (85.7%) | 4.22 | 5554.5 | 4.48 | 4.87 |
| vanilla | 0/84 (0%) | 1.28 | 265.5 | 1.00 | 0.00 |

计划图相对旧状态机：tokens −74.0%、LLM 调用 −71.5%、工具调用 −41.8%、耗时 −14.7%，
成功率 +2.4pp（配对 2 题仅 plan 通过、0 题仅 legacy 通过）。

## 5. 当前实现注意点

- 计划图工具节点对 `Error:` / `❌` 工具返回统一视为工具失败，未显式指定 `retry` 时默认做 1 次确定性瞬时重试，避免临时 503 触发额外的 LLM 决策。
- `ce_transient_missing_checksum` 如果本地规划器发现工具缺失并拒绝生成计划，会自动回退旧状态机，让 Engineer 走既有工具生成/验证流程；这属于 fallback，不应被误读为计划图完成该任务。
- `react` 在一次模型响应里可能返回多个 tool_calls，但 Phase2/本 benchmark 的 ReAct 实现按顺序执行每个工具；计划图 runtime 可并行执行无依赖工具节点，因此并行任务上墙钟耗时差异是真实调度差异。
