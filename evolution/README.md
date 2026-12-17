# SOLAR 自进化与量化评测

## 模块

- `evolution/recorder.py`：错误捕获与自动派单入口（写入 `shared.error_logger`，异步 HTTP 通知 Engineer）。
- `evolution/experience.py`：自进化经验表（`solar_evolution_lessons`）、修复审计表（`solar_evolution_repairs`）、Agent RAG 跨分类检索。
- `evolution/seed.py`：初始化/隔离数据库（状态表、工具表、默认确定性工具、RAG 类型表）。
- `evolution/tasks.py`：量化评测任务集（基础工具、能力缺口、held-out）。
- `evolution/runner.py`：自动启动 4 个 Agent 服务、按「实验臂 × 轮次 × 任务」跑批、自动判分并输出报告。
- `engineer/repair.py`：Engineer 自动修复控制器（LLM 诊断 + 确定性兜底 → 工具生成/经验/MCP → 冒烟与重放验证 → 固化/回滚）。
- `shared/tools/factory.py`：本地工具落盘、子进程冒烟测试、注册 `builtin_agent_tools`、通知目标 Agent 热重载、失败回滚。

## 快速验证

```bash
# 隔离数据库初始化（默认使用 SOLAR_MYSQL_DB 指定库；可独立实验）
SOLAR_MYSQL_DB=solar_evo python -m evolution.seed

# 离线单测（不调用 LLM、不起服务）
SOLAR_TEST_DB=solar_evo_unit python tests/test_evolution.py

# 小样本冒烟（通过 HTTP 启动 4 个 Agent，执行真实状态机）
python -m evolution.runner --arms evolve --rounds 1 --only basic_calc,gap_read_train

# 完整两臂两轮量化
python -m evolution.runner --arms baseline,evolve --rounds 2 --run-id full_v1
```

## 环境变量

| 变量 | 作用 |
|---|---|
| `SOLAR_MYSQL_DB` | 覆盖数据库名（实验隔离） |
| `SOLAR_ERROR_DIR` | 错误日志目录（实验隔离） |
| `SOLAR_TOOL_WORKSPACE` | 生成/文件工具的 workspace 根目录 |
| `SOLAR_EVOLUTION_ENABLED` | 是否开启自进化（0/1） |
| `SOLAR_DISABLE_AUTO_REPAIR` | 是否关闭自动派单（1 开启错误记录但不修复） |
| `SOLAR_DISABLE_ENGINEER_MCP` | 跳过 Engineer 外部 MCP 配置（评测隔离） |
| `SOLAR_DISABLE_REDIS` | 跳过 Redis 连接（无 Redis 环境快速退化） |
| `ENGINEER_API_URL` | Engineer 服务地址（默认 `http://localhost:7863`） |
