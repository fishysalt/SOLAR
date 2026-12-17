"""错误自愈线常量。"""

ERROR_TRANSIENT = "transient"
ERROR_CAPABILITY = "capability_gap"
ERROR_USAGE = "usage_error"
ERROR_CONFIG = "config_env"
ERROR_CODE = "code_defect"
ERROR_UNKNOWN = "unknown"

ERROR_TYPES = (
    ERROR_TRANSIENT,
    ERROR_CAPABILITY,
    ERROR_USAGE,
    ERROR_CONFIG,
    ERROR_CODE,
)

# 同一 task_id 最多 3 次执行机会（原任务 + 2 次修复后重试）
MAX_ATTEMPTS = 3

TERMINAL_FAILED = "terminal_failed"
CASE_OPEN = "open"
CASE_REPAIRING = "repairing"
CASE_SUCCESS = "success"

# 错误类型 → Engineer 状态（也用于确定性预匹配后跳过 LLM triage）
STATE_FOR_ERROR = {
    ERROR_TRANSIENT: "heal_transient",
    ERROR_CAPABILITY: "heal_capability",
    ERROR_USAGE: "heal_usage",
    ERROR_CONFIG: "heal_config",
    ERROR_CODE: "heal_code",
}

SELFHEAL_GUIDE = """【错误类型与处理方向】
1. transient（瞬时错误：超时、429/限流、连接失败、MCP 暂时不可用）：等待后重试原任务，不改结构；重试上限内仍失败再按新错误处理。
2. capability_gap（能力缺口：工具不存在/缺少某能力）：优先本地生成工具并验证注册；已有可用 MCP 工具可直接复用。本阶段不自动安装外部 MCP。
3. usage_error（用法错误：参数错、选错工具/状态、任务编排错）：结合当时工具输入输出、子任务指令和注入过的参考经验，修正任务指令或工具 schema/描述后重试；不要修改其他子 Agent 的经验库。
4. config_env（配置/环境问题）：在工作区/允许配置位置查找所需配置；找不到就直接彻底失败并把缺失配置与错因返回，不再内部消化。
5. code_defect（框架代码缺陷）：只有验证闸门通过且可回滚的代码补丁才允许应用；否则记录待人工处理并判定失败。Engineer 自身错误不递归自愈。
【硬规则】
- 同一任务 task_id 保持一致；最多 3 次执行机会（原任务 + 2 次重试）；第 3 次仍失败直接彻底失败，不再回 Engineer 判断。
- 每次失败都必须进入错误经验记录（由各自 Agent 按经验线自动记录；Engineer 的错误经验按来源 Agent + 错误类型记录，仅作后续评估参考，不注入辅助工作）。
- 其他子 Agent 的失败在内部由 Engineer 尝试消化；未彻底失败前不把错误回传 Conductor；Engineer 回传要么是修复后任务成功结果，要么是带完整错因链的彻底失败。
"""


class TaskTerminalFailed(Exception):
    """用于在流程内部标记该任务已彻底失败（跟随任务本身）。"""

    def __init__(self, task_id: str, reason: str = ""):
        super().__init__(reason or f"task {task_id} terminal failed")
        self.task_id = task_id
        self.reason = reason
