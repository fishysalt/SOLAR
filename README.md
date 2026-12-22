# SOLAR
a bunch of  helping cats
持续更新
这个项目有不少尝试性质的冗余设计和个人爱好  使用起来如果不方便 见谅
大概就是一只大猫和一群小猫 小猫干活大猫指挥

## 运行主线

- 默认使用两级计划图运行时（Conductor 子 Agent 粒度 + 子 Agent 工具粒度），说明见 `shared/plan_graph/README.md`。
- 旧状态机保留为对比支线：`SOLAR_PLAN_GRAPH_ENABLED=0` 或 `SOLAR_LEGACY_STATE_MACHINE=1`；benchmark runner 用 `--legacy`。
- 计划图 / 复合错误 / 并行任务 benchmark：`benchmarks/plan_graph_eval/README.md`。
