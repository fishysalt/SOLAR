# Plan Graph Benchmark Report（复合错误 + 并行任务）

- run_id: `pg_pilot_all2`
- model: `deepseek/deepseek-chat` temperature=0.0
- rounds: 1；variants: 1

## 1. 总览（含消耗）

| 实验臂 | 通过/总数 | 成功率 | 95% CI (Wilson) | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 | tokens/成功 | LLM调用/成功 |
|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|
| react | 6/7 | 85.7% | [0.4869, 0.9743] | 4.21 | 5579.3 | 4.43 | 4.86 | 0.0 | 6509.2 | 5.17 |
| solar_legacy | 7/7 | 100.0% | [0.6457, 1.0] | 9.99 | 8288.4 | 6.57 | 5.43 | 0.0 | 8288.4 | 6.57 |
| solar_plan | 7/7 | 100.0% | [0.6457, 1.0] | 8.19 | 2971.7 | 2.43 | 3.86 | 0.0 | 2971.7 | 2.43 |
| vanilla | 0/7 | 0.0% | [0.0, 0.3543] | 2.08 | 287.0 | 1.0 | 0.0 | 0.0 | None | None |

## 2. 对比（solar_plan 相对其他臂）

| 对比 | 成功率差(pp) | 耗时变化 | tokens 变化 | LLM 调用变化 |
|---|---:|---:|---:|---:|
| solar_plan_minus_solar_legacy | 0.0 | -18.0% | -64.1% | -63.0% |
| solar_plan_minus_react | 14.3 | 94.5% | -46.7% | -45.1% |
| solar_plan_minus_vanilla | 100.0 | 293.7% | 935.4% | 143.0% |

## 3. 分类别

### react

| 类别 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 |
|---|---:|---:|---:|---:|---:|---:|---:|
| composite_error | 3/4 | 75.0% | 3.94 | 6954.5 | 5.5 | 5.25 | 0.0 |
| parallel_task | 3/3 | 100.0% | 4.58 | 3745.7 | 3.0 | 4.33 | 0.0 |

### solar_legacy

| 类别 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 |
|---|---:|---:|---:|---:|---:|---:|---:|
| composite_error | 4/4 | 100.0% | 11.14 | 9730.5 | 7.5 | 6.25 | 0.0 |
| parallel_task | 3/3 | 100.0% | 8.46 | 6365.7 | 5.33 | 4.33 | 0.0 |

### solar_plan

| 类别 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 |
|---|---:|---:|---:|---:|---:|---:|---:|
| composite_error | 4/4 | 100.0% | 9.4 | 2991.8 | 2.75 | 3.5 | 0.0 |
| parallel_task | 3/3 | 100.0% | 6.57 | 2945.0 | 2.0 | 4.33 | 0.0 |

### vanilla

| 类别 | 通过/总数 | 成功率 | 平均耗时(s) | 平均 tokens | 平均 LLM 调用 | 平均工具调用 | 平均修复 |
|---|---:|---:|---:|---:|---:|---:|---:|
| composite_error | 0/4 | 0.0% | 2.71 | 326.0 | 1.0 | 0.0 | 0.0 |
| parallel_task | 0/3 | 0.0% | 1.25 | 235.0 | 1.0 | 0.0 | 0.0 |

## 4. 逐题结果

| 臂 | 轮 | 任务 | 类别 | 结果 | 耗时(s) | tokens | LLM调用 | 工具调用 | 修复 | 判分说明 |
|---|---:|---|---|---|---:|---:|---:|---:|---:|---|
| vanilla | 1 | ce_double_transient_v0 | composite_error | FAIL | 5.35 | 160 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file out.txt exists=False content=''"}, {"type": "contains", "ok": false, "detail": "contains 'DONE:OMEGA1': Fa |
| vanilla | 1 | ce_transient_conflict_v0 | composite_error | FAIL | 1.82 | 347 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file status.txt exists=False content=''"}, {"type": "contains", "ok": true, "detail": "contains 'RESULT:CONFLIC |
| vanilla | 1 | ce_transient_bad_json_v0 | composite_error | FAIL | 2.37 | 579 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file status.txt exists=False content=''"}, {"type": "contains", "ok": true, "detail": "contains 'RESULT:INVALID |
| vanilla | 1 | ce_transient_missing_checksum_v0 | composite_error | FAIL | 1.31 | 218 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file checksum.txt exists=False content=''"}, {"type": "contains", "ok": false, "detail": "contains 'CHECKSUM:c0 |
| vanilla | 1 | par_echo3_v0 | parallel_task | FAIL | 1.16 | 192 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file parallel.txt exists=False content=''"}, {"type": "contains", "ok": true, "detail": "contains 'PAR:a10/x11/ |
| vanilla | 1 | par_echo4_v0 | parallel_task | FAIL | 1.25 | 217 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file parallel.txt exists=False content=''"}, {"type": "contains", "ok": true, "detail": "contains 'PAR:q10/m11/ |
| vanilla | 1 | par_mixed_v0 | parallel_task | FAIL | 1.33 | 296 | 1 | 0 | 0 | [{"type": "file_equals", "ok": false, "detail": "file parallel.txt exists=False content=''"}, {"type": "contains", "ok": true, "detail": "contains 'PAR:one1/sec |
| react | 1 | ce_double_transient_v0 | composite_error | PASS | 3.55 | 8569 | 7 | 6 | 0 | [{"type": "file_equals", "ok": true, "detail": "file out.txt exists=True content='OMEGA1'"}, {"type": "contains", "ok": true, "detail": "contains 'DONE:OMEGA1': |
| react | 1 | ce_transient_conflict_v0 | composite_error | PASS | 3.46 | 5986 | 5 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='CONFLICT'"}, {"type": "contains", "ok": true, "detail": "contains 'RESULT:C |
| react | 1 | ce_transient_bad_json_v0 | composite_error | PASS | 2.97 | 5926 | 5 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='INVALID_JSON'"}, {"type": "contains", "ok": true, "detail": "contains 'RESU |
| react | 1 | ce_transient_missing_checksum_v0 | composite_error | FAIL | 5.79 | 7337 | 5 | 6 | 0 | [{"type": "file_equals", "ok": false, "detail": "file checksum.txt exists=True content='STATUS: NOT COMPUTED\\n\\nSource file: src.txt\\nContent (after strip):  |
| react | 1 | par_echo3_v0 | parallel_task | PASS | 4.49 | 3690 | 3 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='a10/x11/a12'"}, {"type": "contains", "ok": true, "detail": "contains 'PAR |
| react | 1 | par_echo4_v0 | parallel_task | PASS | 5.19 | 3898 | 3 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='q10/m11/m12/q13'"}, {"type": "contains", "ok": true, "detail": "contains  |
| react | 1 | par_mixed_v0 | parallel_task | PASS | 4.05 | 3649 | 3 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='one1/second1/24'"}, {"type": "contains", "ok": true, "detail": "contains  |
| solar_legacy | 1 | ce_double_transient_v0 | composite_error | PASS | 8.68 | 6640 | 6 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file out.txt exists=True content='OMEGA1'"}, {"type": "contains", "ok": true, "detail": "contains 'DONE:OMEGA1': |
| solar_legacy | 1 | ce_transient_conflict_v0 | composite_error | PASS | 10.56 | 13321 | 10 | 9 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='CONFLICT'"}, {"type": "contains", "ok": true, "detail": "contains 'RESULT:C |
| solar_legacy | 1 | ce_transient_bad_json_v0 | composite_error | PASS | 8.62 | 13306 | 9 | 8 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='INVALID_JSON'"}, {"type": "contains", "ok": true, "detail": "contains 'RESU |
| solar_legacy | 1 | ce_transient_missing_checksum_v0 | composite_error | PASS | 16.71 | 5655 | 5 | 3 | 0 | [{"type": "file_equals", "ok": true, "detail": "file checksum.txt exists=True content='c0b5732a214c511e5da909ccd14b430c9193ffeb822a58a3bb289b68f253e899'"}, {"ty |
| solar_legacy | 1 | par_echo3_v0 | parallel_task | PASS | 8.7 | 5928 | 5 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='a10/x11/a12'"}, {"type": "contains", "ok": true, "detail": "contains 'PAR |
| solar_legacy | 1 | par_echo4_v0 | parallel_task | PASS | 9.7 | 7235 | 6 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='q10/m11/m12/q13'"}, {"type": "contains", "ok": true, "detail": "contains  |
| solar_legacy | 1 | par_mixed_v0 | parallel_task | PASS | 6.98 | 5934 | 5 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='one1/second1/24'"}, {"type": "contains", "ok": true, "detail": "contains  |
| solar_plan | 1 | ce_double_transient_v0 | composite_error | PASS | 6.14 | 1789 | 2 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file out.txt exists=True content='OMEGA1'"}, {"type": "contains", "ok": true, "detail": "contains 'DONE:OMEGA1': |
| solar_plan | 1 | ce_transient_conflict_v0 | composite_error | PASS | 6.9 | 2871 | 3 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='CONFLICT'"}, {"type": "contains", "ok": true, "detail": "contains 'RESULT:C |
| solar_plan | 1 | ce_transient_bad_json_v0 | composite_error | PASS | 6.93 | 3419 | 3 | 3 | 0 | [{"type": "file_equals", "ok": true, "detail": "file status.txt exists=True content='INVALID_JSON'"}, {"type": "contains", "ok": true, "detail": "contains 'RESU |
| solar_plan | 1 | ce_transient_missing_checksum_v0 | composite_error | PASS | 17.62 | 3888 | 3 | 2 | 0 | [{"type": "file_equals", "ok": true, "detail": "file checksum.txt exists=True content='c0b5732a214c511e5da909ccd14b430c9193ffeb822a58a3bb289b68f253e899'"}, {"ty |
| solar_plan | 1 | par_echo3_v0 | parallel_task | PASS | 6.6 | 2955 | 2 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='a10/x11/a12'"}, {"type": "contains", "ok": true, "detail": "contains 'PAR |
| solar_plan | 1 | par_echo4_v0 | parallel_task | PASS | 7.09 | 3004 | 2 | 5 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='q10/m11/m12/q13'"}, {"type": "contains", "ok": true, "detail": "contains  |
| solar_plan | 1 | par_mixed_v0 | parallel_task | PASS | 6.02 | 2876 | 2 | 4 | 0 | [{"type": "file_equals", "ok": true, "detail": "file parallel.txt exists=True content='one1/second1/24'"}, {"type": "contains", "ok": true, "detail": "contains  | 

## 5. 本轮的解读与边界

- **规模**：7 个模板（4 复合错误 + 3 并行任务）× 1 轮 × 4 臂 = 28 次运行，属于 pilot；CI 较宽，正式结论应扩大 `--rounds` / `--variants`。
- **成功率**：`solar_plan` 7/7（100%）与 `solar_legacy` 7/7 持平；React 6/7（缺 `file_checksum` 能力缺口失败）；Vanilla 0/7。
- **消耗**：相对旧状态机，计划图平均 tokens −64.1%、平均 LLM 调用 −63.0%、平均耗时 −18.0%；parallel 类平均耗时 6.57s vs 8.46s，composite_error 类 9.40s vs 11.14s。
- **与 React 的取舍**：React 在 3 个并行任务上更快（4.58s vs 6.57s，因为无需额外规划/经验/自愈链路），但缺工具任务失败且 tokens 更高；SOLAR plan 的定位是“在需要自愈/能力补齐/经验复用时保持成功率，同时比旧状态机便宜”。
- **fallback 说明**：`ce_transient_missing_checksum` 在计划图臂中因本地规划器发现缺少 `file_checksum` 而输出 `fallback_legacy`，走旧状态机 + Engineer 补齐工具；这是设计内的回退路径，不应解读为计划图原生完成工具生成。
- **单题口径**：`ce_transient_conflict` 在修复前版本因 `compare` 把字符串里的数字误当数值导致错判；修复后 `compare` 默认按文本比较，计划图为 6.90s / 2871 tokens / 3 次 LLM，legacy 为 10.56s / 13321 tokens / 10 次 LLM。
