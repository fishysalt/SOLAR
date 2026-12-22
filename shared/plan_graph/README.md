# SOLAR_MA 两级计划图运行时（Plan Graph）

> 目标：把原来的“每步调用 LLM 决定下一个状态”升级为“两级规划 + 节点级执行器”：
> - **Conductor** 以子 Agent/能力为颗粒度生成全局计划图；
> - **执行 Agent**（Creator / Scavenger / Analyst / 普通 Engineer 任务）以工具为颗粒度生成自己的本地计划图；Engineer 自愈任务保留专用状态机；
> - 正常路径按计划自动推进，只有需要语义判断的节点才调用 LLM；
> - 失败时在分支线内交给 Engineer 修复计划；旧状态机保留为 fallback。

当前**计划图为主线**：默认启用；设 `SOLAR_PLAN_GRAPH_ENABLED=0`（或 `SOLAR_LEGACY_STATE_MACHINE=1`）可切回旧状态机支线做对比。规划失败仍自动回退旧状态机，不破坏现有自愈/经验/防线/Judge。

## 1. 开关与配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `SOLAR_PLAN_GRAPH_ENABLED` | `1` | 计划图主线；设 `0` 切回旧状态机支线 |
| `SOLAR_PLAN_GRAPH_AGENTS` | 空 | 仅对指定 Agent 启用（如 `conductor,creator`）；`SOLAR_PLAN_GRAPH_ENABLED=0` 时生效 |
| `SOLAR_PLAN_GRAPH_PERSIST` | `1` | 尝试写 MySQL 计划表；不可用时自动降级内存 |
| `SOLAR_PLAN_MAX_CONCURRENCY` | `4` | 单计划图最大并发节点数 |
| `SOLAR_PLAN_RESOURCE_TIMEOUT` | `0` | 等待资源的超时秒数；`0`=不超时（等待不是失败，不触发 Engineer） |
| `SOLAR_PLAN_REPAIR_ENABLED` | `1` | 计划节点结构性错误/`on_failure=repair` 时调用 Engineer `/api/heal` 的 `plan_repair` 模式 |
| `SOLAR_PLAN_MAX_REPAIRS` | `2` | 单次运行最大计划修复次数 |
| `SOLAR_PLAN_REPAIR_TIMEOUT` | `90` | Engineer 计划修复 HTTP 超时 |

切回旧状态机支线（对比用）：

```powershell
$env:SOLAR_PLAN_GRAPH_ENABLED = "0"
# 或
$env:SOLAR_LEGACY_STATE_MACHINE = "1"
```

评测命令（Phase2 / Phase1 runner 已默认走计划图主线）：

```bash
python -m benchmarks.phase2.runner --arms vanilla,react,baseline,evolve \
  --rounds 2 --variants 2 ...
# 旧状态机支线对比：追加 --legacy
```

Phase1 runner 也支持 `--legacy`。

新基准（复合错误 + 并行任务，含消耗对比）：

```bash
python -m benchmarks.plan_graph_eval.runner \
  --arms vanilla,react,solar_legacy,solar_plan \
  --rounds 1 --variants 1 --provider deepseek --model deepseek-chat \
  --base-url https://api.deepseek.com --run-id pg_pilot
```

说明见 `benchmarks/plan_graph_eval/README.md`；最新 pilot 报告在
`evolution_runs/pg_pilot_all2/report.md`（副本：根目录 `SOLAR_PlanGraph_Benchmark_Pilot_Report.md`）。
正式规模（84 题/臂）报告：根目录 `SOLAR_PlanGraph_Benchmark_Full_Report_2026-12-21.md`
与 `evolution_runs/pg_full_r3v4_final/report.md`。

## 2. 计划图 IR

`PlanGraph` → `PlanNode` 列表（`shared/plan_graph/models.py`）：

- 节点类型：
  - `subagent`：仅 Conductor 可用；`agent` + `instruction`，不窥探子 Agent 内部工具。
  - `tool`：仅本地 Agent 可用；`tool` + `args`。
  - `llm`：显式语义节点；`instruction`，只有确实需要推理/生成/合并决策时安排。
  - `rule` / `merge`：确定性操作：`collect` / `all_success` / `any_success` / `concat` / `compare` / `compare_numbers` / `text` / `final`；合并节点也是普通节点，只是有依赖屏障。
- 依赖：`depends_on` 是屏障；所有依赖进入终态（`success/failed/skipped/cancelled`）才触发后继。
- 引用：`args` 中可写 `{"$ref": "node_id"}`、`{"$ref":"node_id","path":"a.b"}`，或字符串 `{{node_id}}`；工具输出/LLM 输出在运行时绑定，不靠 LLM 重新决策。
- 失败策略：`run_on_failure`（依赖失败时仍运行）、`on_failure`（`fail/repair/retry/skip`）、`retry`、`timeout_s`。
- 资源：`resources` 列表（如 `workspace_file:out.txt`、`workspace`、`external:工具名`）；未声明时对写类工具保守推断 `workspace`。
- 必须指定 `final_node`，且图必须无环、节点 ID 唯一。

## 3. 运行时行为

`PlanRuntime`（`shared/plan_graph/runtime.py`）：

1. **确定性完成/屏障**：节点有独立状态 `pending → ready → running / waiting → success / failed / skipped / cancelled`；完成由执行器登记状态并发出 `node_completed` 事件，不靠 LLM 判断。
2. **并行与合并**：无依赖分支并发执行；合并节点等所有依赖进入终态；分支失败后合并节点若要运行需 `run_on_failure: true`，并拿到结构化状态与错误摘要。
3. **FIFO 资源等待**：同一资源的并发节点按“先来后到”等待，不失败、不触发 Engineer、不占 LLM；资源按排序后顺序加锁，等待超时才转终态失败。
4. **跨 Agent 分支**：Conductor 的 `subagent` 节点使用现有异步 HTTP 提交/回调/结果表等待子任务；每个节点使用递归子任务号 `<task_id>-<node_id>`（如 `abcd-n1`），父目录/根任务语义通过 `root_task_id` 保留；最终合并结果仍归主任务号。
5. **持久化**：`shared/plan_graph/store.py` 创建 `agent_plan_runs`、`agent_plan_nodes`、`agent_plan_events`；每步节点状态/错误/子任务号/事件落库，不可用时自动降级内存存储。
6. **计划修复**：节点因计划本身错误（`error_type=plan_error`）或 `on_failure=repair` 失败时，调用 Engineer 的计划修复模式；补丁只能修改失败节点所在分支线内的可编辑节点/新增分支内节点，不能改 `final_node`、合并契约或其他并行分支（`repair.py` 校验）。
7. **回退**：未启用、规划失败/不合法时返回 `None`，Agent 回到旧状态机循环；不会重复执行已经开始的计划。
8. **Engineer 修复任务本身**仍保留专用自愈状态机；计划图只通过 `plan_repair` 模式扩展其能力。

## 4. 经验线与模板

- 本地规划器与 Conductor 规划器在 prompt 中收到：
  - 精简工具说明书（工具名、参数、必需项、说明）；
  - 当前任务上下文中已有的 **useful_hint / 正面经验 / 反面提示（千万不要照搬）/ 防线 / 任务链提示**；
  - 最相关的成功链路模板（`shared/plan_graph/templates.py`，薄层使用现有类别匹配、关键词/token overlap、历史 success 计数；不新增 Judge/评分机制）。
- 任务成功结束后把验证过的计划存为模板（`agent_plan_templates` 表），按 Agent 隔离；失败/修复失败的链路不作为成功模板。
- 经验线本体（`shared/experience/store.py`、`shared/evolution/*`、Judge/RAG 生命周期压缩）保持原有逻辑；反面提示文本增加“千万不要照搬”便于规划阶段识别。

## 5. 代码入口

- Conductor：`conductor/agent.py::_execute_task` → `shared.plan_graph.integration.maybe_execute_conductor_plan`
- Creator / Scavenger / Analyst：各自 `_execute_task` → `shared.plan_graph.integration.maybe_execute_local_plan`
- Engineer：`engineer/agent.py::handle_heal` 识别 `mode=plan_repair` → `_repair_plan_graph`
- 持久化：`shared/plan_graph/store.py`；恢复检查点额外字段：`shared/selfheal/recovery.py`
- 测试：`tests/test_plan_graph.py`

## 6. 测试

```bash
python -m unittest tests.test_plan_graph -v
```

覆盖：DAG 校验、并行屏障与失败分支汇聚、FIFO 资源等待、计划修复边界（不得改 final/其他分支）、`$ref` 参数绑定与 tool_events、子任务递归编号、两级集成（Conductor 并行子 Agent + 合并、本地工具计划）、Engineer 计划修复模式与边界校验、关闭时回退。

## 7. 当前边界与后续

- 计划图为主线；旧状态机保留为 `SOLAR_PLAN_GRAPH_ENABLED=0` / `--legacy` 支线用于对比。
- 计划图中途崩溃后的**计划级恢复**尚未完全实现：检查点会保存 `plan_graph/plan_state`，恢复任务会继续旧状态机；后续可基于 `agent_plan_nodes` 从 pending 节点续跑。
- 规划器质量依赖模型对 JSON 计划 schema 的遵循；失败自动回退，不影响现有路径。
- 异步 `wait` 类任务目前可作为计划节点/后续查询节点表达，尚未将 `wait_estimates` 自动轮询内建进 runtime；后续可在 tool executor 中统一接入。
- 本地并行分支的写冲突目前通过 `resources` + 保守写工具资源推断控制；更细的文件/外部资源声明可继续由 planner 输出。
