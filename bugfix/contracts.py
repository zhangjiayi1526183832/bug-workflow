"""核心契约：所有模块、能力、测试都依赖本文件。

本文件是并行开发的唯一接口基准。任何模块都不得修改此文件，
需要新增字段时通过 `extra: dict` 携带，由调用方自行解释。
"""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

# --------------------------------------------------------------------------
# 状态枚举
# --------------------------------------------------------------------------


class RunStatus(str, enum.Enum):
    """运行实例状态，见设计文档 §3.1。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    WAITING_FOR_AGENT = "WAITING_FOR_AGENT"
    #: 节点在本进程后台线程里跑（``NodeDef.background``），run 不占推进租约。
    WAITING_FOR_EXTERNAL = "WAITING_FOR_EXTERNAL"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


#: 终态集合。终态不可再转移（WAITING_FOR_REVIEW 可由人工打回，见 ALLOWED_RUN_TRANSITIONS）。
TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.WAITING_FOR_REVIEW, RunStatus.FAILED, RunStatus.CANCELLED}
)

#: 允许的状态转移。键为源状态，值为可到达的目标状态集合。
ALLOWED_RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.PAUSED,
            RunStatus.WAITING_FOR_AGENT,
            RunStatus.WAITING_FOR_EXTERNAL,
            RunStatus.WAITING_FOR_HUMAN,
            RunStatus.WAITING_FOR_REVIEW,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
    ),
    RunStatus.PAUSED: frozenset(
        {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    RunStatus.WAITING_FOR_AGENT: frozenset(
        {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    # 后台节点跑完由它自己把 run 拉回 RUNNING；**不给 PAUSED**：
    # 暂停后恢复会让同一个节点再起一份，正好撞回 ISSUE-ORPHAN-EXEC-1。
    # 失败/门禁不通过时后台线程要能把 run 推到 WAITING_FOR_HUMAN 或 FAILED。
    RunStatus.WAITING_FOR_EXTERNAL: frozenset(
        {
            RunStatus.RUNNING,
            RunStatus.WAITING_FOR_HUMAN,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
    ),
    RunStatus.WAITING_FOR_HUMAN: frozenset(
        {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    # 人工审查后打回重跑，或走完流程
    RunStatus.WAITING_FOR_REVIEW: frozenset({RunStatus.RUNNING}),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}


class NodeStatus(str, enum.Enum):
    """节点执行状态，见设计文档 §3.3。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_AGENT = "WAITING_AGENT"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


NODE_TERMINAL_STATUSES: frozenset[NodeStatus] = frozenset(
    {NodeStatus.SUCCEEDED, NodeStatus.FAILED, NodeStatus.SKIPPED}
)


class Verdict(str, enum.Enum):
    """测试/验证结论。三值，不可退化为 bool。"""

    PASS = "pass"
    FAIL = "fail"
    UNDETERMINED = "undetermined"


# --------------------------------------------------------------------------
# 能力层契约
# --------------------------------------------------------------------------


class EvidenceType(str, enum.Enum):
    """证据类型。门禁按类型检查齐全性。"""

    LOG = "log"
    PACKET = "packet"
    CLI_OUTPUT = "cli_output"
    SCREENSHOT = "screenshot"
    DIFF = "diff"
    BUILD_ARTIFACT = "build_artifact"
    TEST_REPORT = "test_report"
    REPORT = "report"


@dataclass(frozen=True)
class EvidenceRef:
    """一条证据的引用。artifact_id 指向 artifact 表。"""

    type: EvidenceType
    artifact_id: str
    summary: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "artifact_id": self.artifact_id,
            "summary": self.summary,
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EvidenceRef:
        return cls(
            type=EvidenceType(d["type"]),
            artifact_id=d["artifact_id"],
            summary=d.get("summary", ""),
            meta=dict(d.get("meta") or {}),
        )


@dataclass
class CapabilityError:
    """能力失败的结构化描述。retryable 决定调度器是否重试。"""

    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": dict(self.details),
        }


@dataclass
class CapabilityContext:
    """能力执行上下文。由调度器构造并传入。

    能力实现**不得**写数据库、不得改 run 状态；所有副作用通过返回值表达。
    """

    run_id: str
    node_run_id: str
    node_key: str
    iteration: int
    attempt: int
    idempotency_key: str
    artifact_dir: Path
    workdir: str | None = None
    log: Callable[[str, str], None] = field(default=lambda level, msg: None)
    #: 只读的工作流上下文快照，用于能力读取上游输出（能力不得修改它）
    context: dict[str, Any] = field(default_factory=dict)

    def log_info(self, msg: str) -> None:
        self.log("info", msg)

    def log_warn(self, msg: str) -> None:
        self.log("warn", msg)

    def log_error(self, msg: str) -> None:
        self.log("error", msg)


@dataclass
class CapabilityResult:
    """能力执行结果。

    约定：
      - ok=True 且 exit_code in (None, 0) 才视为成功；
      - evidence 是门禁的判定依据，成功路径必须至少有一条；
      - outputs 供下游节点以 {{ nodes.<key>.output.<field> }} 引用。
    """

    ok: bool
    summary: str
    outputs: dict[str, Any] = field(default_factory=dict)
    evidence: list[EvidenceRef] = field(default_factory=list)
    exit_code: int | None = None
    error: CapabilityError | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "outputs": dict(self.outputs),
            "evidence": [e.to_dict() for e in self.evidence],
            "exit_code": self.exit_code,
            "error": self.error.to_dict() if self.error else None,
        }

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        retryable: bool = False,
        exit_code: int | None = None,
        **details: Any,
    ) -> CapabilityResult:
        return cls(
            ok=False,
            summary=message,
            exit_code=exit_code,
            error=CapabilityError(
                code=code, message=message, retryable=retryable, details=details
            ),
        )


class Capability(Protocol):
    """所有能力实现此协议。见设计文档 §8。"""

    #: 能力的完全限定名，如 "git.prepare_workspace"
    name: str

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        ...


# --------------------------------------------------------------------------
# Agent 节点契约，见设计文档 §5
# --------------------------------------------------------------------------


@dataclass
class AgentTask:
    """派发给 Harness 的任务。通过 MCP 的 claim 工具返回。"""

    task_id: str
    claim_token: str
    node_key: str
    iteration: int
    inputs: dict[str, Any]
    instructions: str
    result_schema: dict[str, Any]
    lease_expires_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "claim_token": self.claim_token,
            "node_key": self.node_key,
            "iteration": self.iteration,
            "inputs": dict(self.inputs),
            "instructions": self.instructions,
            "result_schema": dict(self.result_schema),
            "lease_expires_at": self.lease_expires_at,
        }


# --------------------------------------------------------------------------
# 工作流定义契约，见设计文档 §6
# --------------------------------------------------------------------------

NodeType = Literal["capability", "agent", "gate", "noop"]


@dataclass
class LoopDef:
    """循环定义。第一版只支持「分析↔复现」这一种形态。"""

    key: str
    entry: str
    max_rounds: int = 3
    on_exhausted: Literal["pause_for_human", "continue", "fail"] = "pause_for_human"


@dataclass
class GateDef:
    """门禁定义。required=True 时未通过不得进入 WAITING_FOR_REVIEW。"""

    key: str
    required: bool = True
    accept_when: list[str] = field(default_factory=list)
    required_evidence_types: list[str] = field(default_factory=list)
    on_fail: Literal["pause_for_human", "fail", "retry"] = "pause_for_human"
    max_fail_attempts: int = 1
    #: 是否要求被测节点给出三值 verdict 且为 pass。
    #:
    #: 默认 True，适用于 test/validation 这类「用用例判定对错」的节点。
    #: 对 build/deploy 这类节点必须设为 False：它们的成败由 exit_code/status
    #: 表达，根本没有 verdict 概念，硬要求 verdict==pass 会让门禁恒为
    #: undetermined（判不了），等于把「编译器退出码为 0」这件明确的事写成
    #: 「证据不足」。设 False 时改用 accept_when 表达式判定成败。
    require_verdict: bool = True
    #: 是否要求被跳过的用例写明原因（设计 §9.3：regression 门禁的附加条件）。
    #:
    #: 只对 regression 这类「全量回归」有意义：跳过一条用例等于少验证一块功能，
    #: 不写原因事后无法判断是「本来就不适用」还是「跑挂了被藏起来」。
    #: 跳过了却给不出原因属于「证据不足」而非「明确违规」，按 undetermined 处理。
    require_skip_reason: bool = False


@dataclass
class NodeDef:
    key: str
    type: NodeType
    #: capability 节点的能力名
    capability: str | None = None
    #: agent 节点的任务类型标识
    task: str | None = None
    #: agent 节点的结果 JSON Schema（内联或文件名）
    result_schema: dict[str, Any] | str | None = None
    #: 所属循环
    loop: str | None = None
    #: 条件表达式，求值为假则跳过
    when: str | None = None
    #: 门禁引用
    gate: str | None = None
    #: 原始参数（含 {{ }} 表达式）
    params: dict[str, Any] = field(default_factory=dict)
    inputs: dict[str, Any] = field(default_factory=dict)
    #: 节点级策略覆盖
    timeout_sec: int | None = None
    max_attempts: int | None = None
    on_exhausted: str | None = None
    #: capability 节点丢到后台线程跑，run 转 ``WAITING_FOR_EXTERNAL`` 让出推进权。
    #:
    #: 为「编译要 2~5 小时、MCP 单次调用只有 30 分钟」而加（ISSUE-BUILD-LONG-TASK-1）：
    #: 同步跑的话引擎会把整条链（build→deploy→verify）压在一次工具调用里。
    background: bool = False
    #: agent 节点的提示词
    instructions: str = ""
    #: 成功后把 ``outputs`` 里的哪个键写回 ``run["bug_input"]``（见 ISSUE-INTAKE-DEAD-1）。
    #:
    #: 为什么需要这个字段：``{{ inputs.x }}`` 读的是一份在 ``create_run`` 之后
    #: 就固定了的快照，而 ``intake.normalize`` 补的默认值、做的类型归一都写在
    #: 它自己的节点输出里。全仓没有任何节点读 ``nodes.intake.output``，
    #: 于是那份归一结果等于写进了死信箱——``inputs`` 里还是调用方给的原样。
    #:
    #: 用声明式字段而不是在引擎里判断 ``capability == "intake.normalize"``：
    #: 引擎不该知道具体能力的名字，否则换个归一能力就要改引擎。
    input_from: str | None = None
    #: 给人看的中文名（Web UI / 报告用）。
    #:
    #: 空串表示没起名，展示时回落到 ``key``。定义文件里写不出中文名不影响执行，
    #: 只是界面又变回英文键名 —— 所以这是可选字段，不是必填。
    title: str = ""


@dataclass
class TargetDef:
    """执行目标。kind 只有 local / ssh 两种。"""

    key: str
    kind: Literal["local", "ssh"]
    host: str | None = None
    user: str | None = None
    port: int = 22
    workdir: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowDef:
    id: str
    version: int
    nodes: dict[str, NodeDef]
    node_order: list[str]
    targets: dict[str, TargetDef]
    loops: dict[str, LoopDef]
    gates: dict[str, GateDef]
    defaults: dict[str, Any]
    agent_defaults: dict[str, Any]
    inputs_schema: dict[str, Any] | None = None
    final_status: str = "WAITING_FOR_REVIEW"
    #: 定义文件原文的 sha256，用于版本追踪
    yaml_sha256: str = ""

    def node(self, key: str) -> NodeDef:
        if key not in self.nodes:
            raise KeyError(f"节点不存在: {key}")
        return self.nodes[key]


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------


def make_idempotency_key(
    run_id: str, node_key: str, iteration: int, attempt: int
) -> str:
    """幂等键：同一 (run, node, iteration, attempt) 恒定。用于避免重复副作用。"""
    raw = f"{run_id}|{node_key}|{iteration}|{attempt}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


__all__ = [
    "ALLOWED_RUN_TRANSITIONS",
    "AgentTask",
    "Capability",
    "CapabilityContext",
    "CapabilityError",
    "CapabilityResult",
    "EvidenceRef",
    "EvidenceType",
    "GateDef",
    "LoopDef",
    "NODE_TERMINAL_STATUSES",
    "NodeDef",
    "NodeStatus",
    "NodeType",
    "RunStatus",
    "TERMINAL_RUN_STATUSES",
    "TargetDef",
    "Verdict",
    "WorkflowDef",
    "make_idempotency_key",
]
