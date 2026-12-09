"""集中定义平台内所有状态字符串与迁移规则。

此前状态值散落在各模块硬编码比较（运行状态、工具/技能/凭证状态等），
新增或拼错状态无编译期检查。这里统一为常量，并提供运行状态迁移校验。
"""
from __future__ import annotations


# ---------------- 运行状态 ----------------
class RunStatus:
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    INTERRUPTED = "INTERRUPTED"
    CANCELLED = "CANCELLED"

    ALL = (CREATED, RUNNING, COMPLETED, WAITING_APPROVAL, FAILED,
           REJECTED, INTERRUPTED, CANCELLED)
    TERMINAL = (COMPLETED, FAILED, REJECTED, INTERRUPTED, CANCELLED)
    ACTIVE = (CREATED, RUNNING, WAITING_APPROVAL)
    # 幂等键可复用的状态（进行中或已成功）
    IDEMPOTENT_REUSE = (CREATED, RUNNING, WAITING_APPROVAL, COMPLETED)


# ---------------- 资产状态 ----------------
class ToolStatus:
    ENABLED = "启用"
    DISABLED = "停用"


class SkillStatus:
    DRAFT = "draft"
    PUBLISHED = "published"


class AgentStatus:
    DRAFT = "draft"
    PUBLISHED = "published"
    CANARY = "canary"


class KeyStatus:
    ENABLED = "启用"
    DISABLED = "停用"


class ProviderStatus:
    HEALTHY = "healthy"
    ABNORMAL = "异常"
    STOPPED = "stopped"


class KeyRole:
    """凭证角色：admin 可管理管理面，call 仅对外调用。"""

    ADMIN = "admin"
    CALL = "call"


# ---------------- 运行状态迁移规则 ----------------
# 键为当前状态，值为允许迁移到的状态集合；None 表示终态不可再迁移。
RUN_TRANSITIONS: dict[str, tuple[str, ...] | None] = {
    RunStatus.CREATED: (RunStatus.RUNNING, RunStatus.FAILED, RunStatus.REJECTED,
                        RunStatus.INTERRUPTED, RunStatus.WAITING_APPROVAL),
    RunStatus.RUNNING: (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.WAITING_APPROVAL,
                        RunStatus.INTERRUPTED),
    RunStatus.WAITING_APPROVAL: (RunStatus.RUNNING, RunStatus.REJECTED, RunStatus.FAILED,
                                 RunStatus.INTERRUPTED),
    RunStatus.COMPLETED: None,
    RunStatus.FAILED: None,
    RunStatus.REJECTED: None,
    RunStatus.INTERRUPTED: None,
    RunStatus.CANCELLED: None,
}


def can_transition(from_status: str, to_status: str) -> bool:
    allowed = RUN_TRANSITIONS.get(from_status)
    if allowed is None:
        return False
    return to_status in allowed


def is_terminal(status: str) -> bool:
    return status in RunStatus.TERMINAL
