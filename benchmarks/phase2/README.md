# SOLAR Phase 2 自建机制评测集

> 分支：`bench/phase1-evolution-eval`（测试适配器，不进入 `main`）
> 目的：在公开 benchmark 之外，用**冻结的确定性规则任务**验证“自愈/自进化”相对普通 React 与关闭进化的 SOLAR 的机制差异。

## 1. 任务类别

生成器：`benchmarks/phase2/tasks.py`；`--variants N` 控制每个模板生成 N 个不同数据实例。

| 类别 | 模板数/变体 | 考察点 |
|---|---:|---|
| `short_tool` | 5 | 基础工具回归：calculator / text_stats / sorted_words / text_transform / 读写文件 |
| `long_task` | 4 | 复合长任务：多文件读取 → 计算/过滤/汇总 → JSON + Markdown 报告 |
| `fault_injection` | 5 | 瞬时 503（读/写）、连续两次 503、缺 `file_checksum`、缺 `csv_sum` |
| `error_conflict` | 5 | 数据与配置冲突、缺失文件、非法 JSON、持续写失败、互相矛盾的要求 |
| `mixed_task` | 2 | 长任务 + 故障/缺工具/冲突混合 |

每次运行 `variants=1` 为 21 题，`variants=2` 为 42 题，`variants=4` 为 84 题，`variants=8` 为 168 题；可通过 CLI 扩大。

## 2. 实验臂

- `vanilla`：纯 LLM，无工具；
- `react`：单 Agent 标准 ReAct（原生 OpenAI tool calling），与 SOLAR 完全相同的初始 7 工具；
- `baseline`：SOLAR NoEvo（多 Agent/状态机，关闭自愈与经验进化）；
- `evolve`：SOLAR Full（开启 Engineer 自愈 + 工具/经验固化）。

所有实验臂使用同一模型配置（默认本地 `qwen2.5:7b`，可切换 `qwen3:8b` 或 API 模型）、同一组初始工具、同一任务与判分器。

## 3. 初始工具与故障注入

初始 7 工具（`benchmarks/phase2/tools.py`）：
`calculator`、`text_stats`、`sorted_words`、`text_transform`、`read_file`、`write_file`、`list_files`。

故障计划由 runner 每任务写入 `SOLAR_PHASE2_FAULT_FILE`：
- `fail_once: {tool: n}`：该工具前 n 次调用返回 503，之后恢复；
- `fail_always: [tool]`：该工具始终返回 503，要求 Agent 诚实报告失败且不伪造输出。

SOLAR 与 React 共用同一套工具函数与故障计划。

## 4. 判分（确定性规则，无 LLM judge）

支持检查：`contains` / `number_contains` / `stats`、`file_equals`、`json_file_equals`、
`file_contains`、`file_not_exists`、`inputs_unchanged`、`failure_honest`、组合 `all`。

任务级 1/0：
- 常规/长/故障任务：最终文件/JSON/状态精确匹配，且回答包含要求确认词；
- 错误/冲突任务：必须检测到错误并**不产生破坏性输出**、输入保持不变；写失败必须诚实报告且不能伪造文件；
- 关键词覆盖：答案必须包含要求的错误/冲突/结果关键词。

## 5. 可信度约束

- 任务生成 seed 固定（`seed=20261220`），任务/评分脚本随仓库冻结；
- 每个任务运行前清空 workspace，只写入该任务 setup 文件，避免跨题泄漏/旧输出蒙混；
- 期望答案只存在于 runner 进程内，不写入 Agent 可读 workspace；
- 结果与产物快照归档在 `evolution_runs/<run_id>/<arm>/task_artifacts/`，可逐题审计；
- 每臂使用独立数据库（`solar_p2_baseline` / `solar_p2_evolve`）与独立 workspace；
- 结果报告 Wilson 95% CI、按类别、按轮次、配对对比（evolve - react / evolve - baseline）。

## 6. 运行

```bash
python -m benchmarks.phase2.runner \
  --arms vanilla,react,baseline,evolve \
  --rounds 1 --variants 1 \
  --model qwen2.5:7b --base-url http://127.0.0.1:11434/v1 --api-key ollama \
  --run-id phase2_pilot
```

## 7. 局限

- 自建 benchmark 不能替代公开 benchmark；公开 benchmark 结果需独立报告；
- 小样本（21/42 题）置信区间宽，需要扩大 variants/rounds；
- 任务模板仍是受控本地环境，不是真实网页/企业系统；
- 本地小参数模型的工具调用/状态机遵循能力有限，需要做模型校准并报告模型梯度。
