"""MCP 工具层的 14 个纯函数实现。

设计依据：``Bug_Fix工作流_V1.1_设计补全.md`` §7（MCP 工具接口）与 §5（Agent 交接协议）。

分层约定
--------
本模块**只**依赖 ``Runtime`` 的公开方法（``bugfix/runtime.py``，冻结），
不直接碰 Store / Engine，也不写数据库。这样 MCP 与 HTTP API 共享同一份状态机。

参数与返回字段严格照 §7 抄写；Runtime 能力不足的地方在函数内做最小映射，
并把「做不到的事」写进返回值（``note`` 字段）和 ``docs/ISSUES.md``，不静默吞掉。

错误约定
--------
两类失败，刻意用两种表达方式：

1. **结构性失败**（结果不符合 ``result_schema``）：按 §5.4 返回
   ``{"accepted": false, "errors": [...]}``，**不抛异常**——Harness 需要拿到字段级
   错误立即修正重提，而且这次失败不消耗租约。
2. **调用失败**（租约过期、run 不存在、状态不允许…）：抛 ``MCPToolError``，
   由 ``server.py`` 转成 MCP 的 ``isError`` 响应。其中租约类失败统一带
   ``STALE_CLAIM`` 前缀（§5.3 表格最后一行的硬要求）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from ..contracts import RunStatus
from ..db.store import InvalidTransition, StoreError
from ..engine.engine import EngineError, RunOutcome
from ..engine.redact import redact_params
from ..runtime import InputValidationError, RuntimeError_
from ..webconsole import ConsoleStatus, ensure_web_console

__all__ = [
    "ACTION_MAP",
    "MCPToolError",
    "TOOL_FUNCTIONS",
    "bugfix_cancel_run",
    "bugfix_claim_agent_task",
    "bugfix_create_run",
    "bugfix_get_logs",
    "bugfix_get_pending_human",
    "bugfix_get_run",
    "bugfix_heartbeat",
    "bugfix_list_artifacts",
    "bugfix_list_runs",
    "bugfix_pause_run",
    "bugfix_read_artifact",
    "bugfix_reload_definitions",
    "bugfix_resume_run",
    "bugfix_submit_agent_result",
    "bugfix_submit_human_action",
]

log = logging.getLogger("bugfix.mcp.tools")

#: §7.3 的人工动作枚举 → ``Runtime.submit_human_action`` 实际认的 action。
#:
#: 依据：``bugfix/runtime.py:226-249``（冻结）的 ``submit_human_action`` 只区分三种：
#:   - ``"abort"`` → 释放设备锁 + run 置 CANCELLED；
#:   - ``"retry"`` → 把最近一个 FAILED 节点置 SKIPPED，执行指针回退到它的前驱；
#:   - **其它任意值** → 直接走 ``resume_run``（从 PAUSED / WAITING_FOR_HUMAN 恢复并推进）。
#:
#: 因此设计 §7.3 的五个枚举按下面方式落地：
#:   approve      → resume    人工放行，继续跑
#:   reject       → abort     人工否决，终止该 run（V1 没有「已驳回」状态）
#:   provide_info → amend     改输入（payload.inputs 浅合并）后重跑失败节点
#:   skip_node    → skip      把失败节点置 SKIPPED，指针留在该节点，下一次从后继开始
#:   retry_node   → retry     重跑当前失败节点
ACTION_MAP: dict[str, str] = {
    "approve": "resume",
    "reject": "abort",
    "provide_info": "amend",
    "skip_node": "skip",
    "retry_node": "retry",
}

#: ``skip_node`` 的说明，随返回值一起给出：节点真被标记为 SKIPPED，但它的
#: 产出（例如没跑成的测试）不会被后续节点补上，需要人工确认能否接受。
SKIP_NODE_NOTE = "失败节点已标记为 SKIPPED，流程从它的后继继续；该节点没有产出证据"

#: 读取产物时的上限，防止一次 MCP 调用把几百 MB 灌进 Harness 上下文。
MAX_READ_BYTES = 4 * 1024 * 1024


class MCPToolError(Exception):
    """工具层统一异常：带机器可读的 ``code`` 与人类可读的 ``message``。

    MCP 协议的错误只传文本，所以 ``server.py`` 会把它序列化成
    ``"<CODE>: <message>"`` 放进 ``isError`` 响应；同时保留 ``details``
    供进程内调用方（HTTP API / 测试）直接读结构化字段。
    """

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, "details": dict(self.details)}


# --------------------------------------------------------------------------
# 内部小工具
# --------------------------------------------------------------------------


def _translate(exc: Exception) -> MCPToolError:
    """把 Runtime / Store / Engine 的异常翻译成带错误码的工具异常。

    只做「分类 + 加码」，不改写原始消息——原始消息里有 task_id、节点状态等
    排障必需的信息，重写会丢证据。
    """
    msg = str(exc)
    if "STALE_CLAIM" in msg:
        # §5.3：租约过期/凭据失效的迟到提交必须明确拒绝
        return MCPToolError("STALE_CLAIM", msg.replace("STALE_CLAIM:", "").strip() or msg)
    if isinstance(exc, InputValidationError):
        # 输入不符合 inputs_schema 属于调用方传错了参数，改请求就能好。
        # 必须先于 RuntimeError_ 判断（它是子类），否则会被归成 RUNTIME_ERROR，
        # Harness 侧会误以为是平台内部故障而去重试。依据：ISSUE-INPUT-SCHEMA-1。
        return MCPToolError("INVALID_ARGUMENT", msg)
    if isinstance(exc, InvalidTransition):
        return MCPToolError("STATE_CONFLICT", msg)
    if isinstance(exc, StoreError):
        if "不存在" in msg:
            return MCPToolError("NOT_FOUND", msg)
        return MCPToolError("STORE_ERROR", msg)
    if isinstance(exc, EngineError):
        return MCPToolError("ENGINE_ERROR", msg)
    if isinstance(exc, RuntimeError_):
        # 「运行实例不存在」「未找到定义」等都属于调用方传错了参数
        code = "NOT_FOUND" if "不存在" in msg or "未找到" in msg else "RUNTIME_ERROR"
        return MCPToolError(code, msg)
    return MCPToolError("INTERNAL_ERROR", f"{type(exc).__name__}: {msg}")


def _outcome(outcome: RunOutcome) -> dict[str, Any]:
    """``RunOutcome`` → JSON 可序列化 dict（dataclass 本身不能直接进 JSON）。"""
    return {
        "run_id": outcome.run_id,
        "status": outcome.status,
        "stopped_at": outcome.stopped_at,
        "reason": outcome.reason,
        "waiting_task_id": outcome.waiting_task_id,
    }


def _require_run(runtime: RuntimeLike, run_id: str) -> dict[str, Any]:
    """取 run 详情，不存在时抛 ``RUN_NOT_FOUND``（而不是返回 None 让调用方猜）。"""
    run = runtime.get_run(run_id)
    if not run:
        raise MCPToolError("RUN_NOT_FOUND", f"运行实例不存在: {run_id}")
    return run


def _run_brief(run: dict[str, Any], titles: dict[str, str] | None = None) -> dict[str, Any]:
    """run 的摘要字段，用于 list / pause / cancel 的返回体。"""
    key = run.get("current_node")
    return {
        "run_id": run["id"],
        "def_id": run.get("def_id"),
        "def_version": run.get("def_version"),
        "status": run.get("status"),
        "current_node": key,
        # 当前节点的中文名，顺手给出来 —— 调用方拿到 current_node 还得再查一次
        # 才知道它是哪一步，这条信息本来就是展示用的，没理由让每个调用方各查一遍。
        "current_node_title": (titles or {}).get(key or "", ""),
        "created_at": run.get("created_at"),
        "started_at": run.get("started_at"),
        "ended_at": run.get("ended_at"),
    }


def _node_view(node_run: dict[str, Any], titles: dict[str, str] | None = None) -> dict[str, Any]:
    """node_run 行 → 对外的节点视图（SQLite 行里有 input_json 等原始列，剔掉）。"""
    # ``output`` 里会带能力回显的 URL
    # （如 ``switch.snapshot`` 的 ``source_url``），所以这里也要过一遍脱敏：
    # 不脱的话只抹``bug_input`` 是没用的。
    key = node_run.get("node_key")
    return redact_params({
        "node_run_id": node_run.get("id"),
        "node_key": key,
        "title": (titles or {}).get(key or "", ""),
        "iteration": node_run.get("iteration"),
        "attempt": node_run.get("attempt"),
        "status": node_run.get("status"),
        "started_at": node_run.get("started_at"),
        "ended_at": node_run.get("ended_at"),
        "output": node_run.get("output"),
        "error": node_run.get("error"),
        "duration_ms": node_run.get("duration_ms"),
    })


def _decode_payload(raw: Any) -> Any:
    """human_action.payload 在库里是 JSON 字符串（store 直接返回原始列），解回对象。"""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw
    return raw


def _check_artifact_path(root: Path, rel_path: str) -> Path:
    """把 ``rel_path`` 解析成绝对路径，并阻止目录穿越（产物路径来自数据库，但不能无条件信）。"""
    if not rel_path:
        raise MCPToolError("ARTIFACT_UNREADABLE", "产物记录缺少 rel_path")
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise MCPToolError("ARTIFACT_UNREADABLE", f"产物路径越界: {rel_path}") from exc
    return target


# 仅用于类型标注，避免在本模块 import Runtime 造成循环依赖；
# 运行时只要求对象具备 Runtime 的公开方法。
RuntimeLike = Any


# --------------------------------------------------------------------------
# §7.1 运行管理
# --------------------------------------------------------------------------


def bugfix_create_run(
    runtime: RuntimeLike,
    bug_input: dict[str, Any],
    workflow_id: str = "bug_fix",
    version: str = "latest",
) -> dict[str, Any]:
    """创建并**立即启动**一个工作流运行实例。

    设计 §7.1 没有单独的 start 工具，而 V1 §13 验收第 1 条要求「MCP 创建并启动工作流」，
    所以这里创建后直接 ``start_run``：引擎会一跑到需要外部事件的地方
    （Agent 节点 / 门禁失败 / 终态）就停下。

    Args:
        bug_input: 规范化后的 Bug 输入（结构见 ``schemas/bug_fix_input.json``）。
        workflow_id: 工作流定义 id，默认 ``bug_fix``。
        version: 目前只支持 ``"latest"``——Runtime 每个 id 只保留最新版定义。

    Returns:
        ``{run_id, status, current_node, def_id, def_version, outcome}``
    """
    if not isinstance(bug_input, dict):
        raise MCPToolError("INVALID_ARGUMENT", "bug_input 必须是对象（dict）")
    try:
        wf = runtime.get_definition(workflow_id)
    except Exception as exc:  # noqa: BLE001 - 统一转成工具错误
        raise _translate(exc) from exc

    ver_text = str(version or "latest")
    if ver_text not in ("latest", "any", "*") and ver_text != str(wf.version):
        raise MCPToolError(
            "UNSUPPORTED_VERSION",
            f"Runtime 只加载了 {workflow_id!r} 的最新版本 v{wf.version}，"
            f"无法指定 version={version!r}",
        )

    try:
        run = runtime.create_run(bug_input, def_id=workflow_id)
        outcome = runtime.start_run(run["id"])
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    # 顺手把 Web 控制台拉起来：MCP 桥是 stdio 子进程、不监听端口，
    # 用户没有别的入口看进度。失败不影响建运行，只体现在 console.reason。
    #
    # 这里再包一层 try 是**故意的冗余**：``ensure_web_console`` 自己也承诺不抛，
    # 但那条承诺一旦被谁改坏（它前半段有 env_str / env_int / int() / Path() 这些
    # 天然会炸的调用），坏掉的后果是「run 已经建好、节点已经在跑，调用方却只收到
    # 一个工具错误」——调用方据此会以为没建成，转头去修输入再建一次，于是同一
    # 个 bug 在库里堆两个 run。宁可多一层，也不要让收官步骤有能力吞掉成果。
    try:
        console = ensure_web_console(runtime)
    except Exception as exc:  # noqa: BLE001 - 见上：这一步不许有能力失败
        log.warning("拉起 Web 控制台时出错（不影响建运行）: %s", exc, exc_info=True)
        console = ConsoleStatus(
            url="", started=False, already_running=False, reason=f"内部错误: {type(exc).__name__}: {exc}"
        )

    return {
        "run_id": run["id"],
        "status": outcome.status,
        "current_node": _require_run(runtime, run["id"]).get("current_node"),
        "def_id": run.get("def_id"),
        "def_version": run.get("def_version"),
        "outcome": _outcome(outcome),
        "console": console.as_dict(),
    }


def bugfix_get_run(runtime: RuntimeLike, run_id: str) -> dict[str, Any]:
    """读取运行实例的完整状态（含节点执行记录与产物列表）。

    Args:
        run_id: ``bugfix_create_run`` 返回的 run_id。

    Returns:
        ``{run_id, status, current_node, loop_state, nodes, artifacts,
        bug_input, context, created_at, ended_at}``
    """
    run = _require_run(runtime, run_id)
    return {
        "run_id": run["id"],
        "def_id": run.get("def_id"),
        "def_version": run.get("def_version"),
        "status": run.get("status"),
        "current_node": run.get("current_node"),
        "loop_state": run.get("loop_state") or {},
        "nodes": [_node_view(n, run.get("node_titles")) for n in run.get("node_runs") or []],
        "artifacts": run.get("artifacts") or [],
        "bug_input": redact_params(run.get("bug_input") or {}),
        # ``context`` 里有 ``intake`` 节点的整份输出，
        # 那份里同样复制了 ``source_url``
        # —— 只抹 ``bug_input`` 是不够的（ISSUE-CRED-IN-URL-1）。
        "context": redact_params(run.get("context") or {}),
        "error": run.get("error"),
        "finish_reason": run.get("finish_reason"),
        "created_at": run.get("created_at"),
        "started_at": run.get("started_at"),
        "ended_at": run.get("ended_at"),
    }


def bugfix_get_logs(
    runtime: RuntimeLike,
    run_id: str,
    node_run_id: str | None = None,
    since_seq: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    """增量拉取事件日志。

    Args:
        run_id: 运行实例 id。
        node_run_id: 只看某个节点执行记录产生的事件。**注意**：Runtime 的
            ``get_logs`` 不支持按节点过滤，这里是在分页之后按 node_key/iteration
            过滤的，所以一页返回的条数可能少于 ``limit``；用返回的 ``next_seq``
            继续拉即可（不会重复也不会丢事件）。
        since_seq: 从哪个序号之后开始（默认 0，即从头）。
        limit: 单页最多条数（默认 200）。

    Returns:
        ``{events: [...], next_seq: int, filtered_by_node: str | None}``
    """
    _require_run(runtime, run_id)
    if limit <= 0:
        raise MCPToolError("INVALID_ARGUMENT", "limit 必须是正整数")

    node_key: str | None = None
    iteration: int | None = None
    if node_run_id:
        node = runtime.store.get_node_run(node_run_id)
        if not node:
            raise MCPToolError("NODE_RUN_NOT_FOUND", f"节点执行记录不存在: {node_run_id}")
        if node["run_id"] != run_id:
            raise MCPToolError(
                "INVALID_ARGUMENT",
                f"节点执行记录 {node_run_id} 不属于运行实例 {run_id}",
            )
        node_key = node["node_key"]
        iteration = node["iteration"]

    try:
        page = runtime.get_logs(run_id, since_seq=since_seq, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    events = page.get("events") or []
    if node_key is not None:
        events = [
            e
            for e in events
            if e.get("node_key") == node_key
            and (e.get("iteration") is None or e.get("iteration") == iteration)
        ]

    # 和 HTTP 那条同理：历史事件是写入时定格的，
    # 只在写入端脱敏救不了已经落库的那些。
    return {
        "events": redact_params(events),
        "next_seq": page.get("cursor", since_seq),
        "filtered_by_node": node_run_id,
    }


def bugfix_pause_run(runtime: RuntimeLike, run_id: str, reason: str = "") -> dict[str, Any]:
    """暂停运行实例。

    **限制**：Runtime 的状态机只允许 ``RUNNING → PAUSED``（见 ``contracts.py``
    的 ``ALLOWED_RUN_TRANSITIONS``）。引擎跑到「需要外部事件」才返回，所以从
    MCP 侧看到的 run 通常已经是 ``WAITING_FOR_AGENT`` 或 ``WAITING_FOR_EXTERNAL``
    —— 这时暂停会返回 ``STATE_CONFLICT``。后者（后台节点在跑）是硬拒绝：暂停
    后再恢复会把同一个节点重新提交一份，等于两份编译写同一棵树。

    Returns:
        ``{run_id, status, current_node, reason}``
    """
    _require_run(runtime, run_id)
    try:
        run = runtime.pause_run(run_id, reason=reason)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    return {**_run_brief(run), "reason": reason}


def bugfix_resume_run(runtime: RuntimeLike, run_id: str, reason: str = "") -> dict[str, Any]:
    """恢复运行实例（PAUSED / WAITING_FOR_HUMAN → 继续推进）。

    对 ``WAITING_FOR_AGENT`` / ``WAITING_FOR_EXTERNAL`` 的 run 调用不会报错，
    但也不会推进——前者在等 Harness 领任务，后者在等目标机上的后台任务跑完
    （调度心跳会去回探，编完自动往下走），各自会带 reason 说明。
    """
    _require_run(runtime, run_id)
    try:
        outcome = runtime.resume_run(run_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    run = _require_run(runtime, run_id)
    return {**_run_brief(run), "outcome": _outcome(outcome), "reason": reason}


def bugfix_cancel_run(runtime: RuntimeLike, run_id: str, reason: str = "") -> dict[str, Any]:
    """取消运行实例（释放设备锁，进入终态 CANCELLED，不可再恢复）。

    若该 run 正有节点在目标机上后台执行（``WAITING_FOR_EXTERNAL``），会先尽力
    终止那个任务：只改库状态的话，一份两小时的编译会继续占着 ``build/``。
    """
    _require_run(runtime, run_id)
    try:
        run = runtime.cancel_run(run_id, reason=reason)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    return {**_run_brief(run), "reason": reason}


def bugfix_list_runs(
    runtime: RuntimeLike, status: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """按创建时间倒序列出运行实例。

    Args:
        status: 可选的状态过滤（``PENDING`` / ``RUNNING`` / ``PAUSED`` /
            ``WAITING_FOR_AGENT`` / ``WAITING_FOR_EXTERNAL`` / ``WAITING_FOR_HUMAN`` /
            ``WAITING_FOR_REVIEW`` / ``FAILED`` / ``CANCELLED``）。
        limit: 最多返回条数（默认 20）。

    Returns:
        ``{runs: [...], count: int}``
    """
    if limit <= 0:
        raise MCPToolError("INVALID_ARGUMENT", "limit 必须是正整数")
    st: RunStatus | None = None
    if status:
        try:
            st = RunStatus(str(status).upper())
        except ValueError as exc:
            raise MCPToolError(
                "INVALID_ARGUMENT",
                f"未知状态: {status!r}，可选 {[s.value for s in RunStatus]}",
            ) from exc
    try:
        rows = runtime.store.list_runs(status=st, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    titles_of = getattr(runtime, "_node_titles", None)
    return {
        "runs": [
            _run_brief(r, titles_of(r.get("def_id")) if callable(titles_of) else {})
            for r in rows
        ],
        "count": len(rows),
    }


# --------------------------------------------------------------------------
# §7.2 Agent 任务
# --------------------------------------------------------------------------


def bugfix_claim_agent_task(
    runtime: RuntimeLike, worker_id: str, run_id: str | None = None
) -> dict[str, Any] | None:
    """领取一个待办的 Agent 任务；没有待办返回 ``null``。

    ``instructions`` 是本工具的核心：引擎把该 Agent 节点的完整提示一并给出，
    Harness 不需要理解工作流结构，只按指令干活（§7.2）。

    Args:
        worker_id: Harness 的稳定标识，写进租约与事件日志。
        run_id: 只领这个 run 的任务（默认跨 run 领最早可领的）。

    Returns:
        ``{task_id, claim_token, lease_expires_at, node_key, iteration, inputs,
        instructions, result_schema, run_id}`` 或 ``None``
    """
    if not worker_id:
        raise MCPToolError("INVALID_ARGUMENT", "worker_id 不能为空")
    try:
        task = runtime.claim_agent_task(worker_id, run_id=run_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    if task is None:
        return None
    # 只保留 §7.2 约定的字段（+ run_id / node_type，便于 Harness 定位）
    return {
        "task_id": task["task_id"],
        "claim_token": task["claim_token"],
        "lease_expires_at": task["lease_expires_at"],
        "node_key": task["node_key"],
        "node_type": task.get("node_type"),
        "iteration": task["iteration"],
        "inputs": task.get("inputs") or {},
        "instructions": task.get("instructions") or "",
        "result_schema": task.get("result_schema"),
        "run_id": task.get("run_id"),
    }


def bugfix_heartbeat(
    runtime: RuntimeLike, task_id: str, claim_token: str
) -> dict[str, Any]:
    """续租一个已领取的 Agent 任务（长分析超过 30 分钟时用）。

    返回 ``{lease_expires_at}``。租约失效或凭据不匹配时抛 ``STALE_CLAIM``。

    实现注记：``Runtime.heartbeat``（冻结文件 ``bugfix/runtime.py:188-192``）
    把 ``store.heartbeat_agent_task`` 已经返回的 dict 又包了一层，实际形状是
    ``{"task_id":..., "lease_expires_at": {"lease_expires_at": "..."}}``。
    这里负责解嵌套，对外只暴露字符串时间戳。
    """
    try:
        raw = runtime.heartbeat(task_id, claim_token)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    expires = raw.get("lease_expires_at") if isinstance(raw, dict) else raw
    if isinstance(expires, dict):  # 解 Runtime 的嵌套包装
        expires = expires.get("lease_expires_at")
    if not isinstance(expires, str):
        raise MCPToolError(
            "INTERNAL_ERROR",
            f"心跳返回结构异常，无法解出租约时间: {raw!r}",
        )
    return {"task_id": task_id, "lease_expires_at": expires}


def bugfix_submit_agent_result(
    runtime: RuntimeLike, task_id: str, claim_token: str, result: dict[str, Any]
) -> dict[str, Any]:
    """回传 Agent 任务结果。

    成功返回 ``{accepted: true, next: {...}}``；结果不符合 ``result_schema`` 时返回
    ``{accepted: false, errors: [...]}``——按 §5.4 这种失败**不消耗租约**，
    Harness 可以立即修正重提。

    租约过期 / 凭据不匹配时抛 ``STALE_CLAIM``（§5.3：迟到提交必须拒绝）。
    """
    if not isinstance(result, dict):
        raise MCPToolError("INVALID_ARGUMENT", "result 必须是对象（dict）")
    try:
        outcome = runtime.submit_agent_result(task_id, claim_token, result)
    except EngineError as exc:
        # 字段级 schema 校验失败：按设计用返回值表达，不抛异常
        return {
            "accepted": False,
            "errors": [{"code": "INVALID_RESULT", "message": str(exc)}],
            "lease_consumed": False,
            "task_id": task_id,
        }
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    run = runtime.get_run(outcome.run_id) or {}
    return {
        "accepted": True,
        "task_id": task_id,
        "next": {
            "run_id": outcome.run_id,
            "status": outcome.status,
            "current_node": run.get("current_node"),
            "stopped_at": outcome.stopped_at,
            "reason": outcome.reason,
            "waiting_task_id": outcome.waiting_task_id,
        },
    }


# --------------------------------------------------------------------------
# §7.3 人工介入
# --------------------------------------------------------------------------


def bugfix_get_pending_human(
    runtime: RuntimeLike, run_id: str | None = None
) -> list[dict[str, Any]]:
    """列出等待人工处理的事项（门禁失败 / 节点失败 / 循环耗尽）。

    Args:
        run_id: 只看某个 run（默认扫描所有 ``WAITING_FOR_HUMAN`` 的 run）。

    Returns:
        列表，每项 ``{id, run_id, node_run_id, node_key, action, reason,
        payload, actor, created_at}``。``payload`` 已从库里的 JSON 字符串解码成对象。
    """
    try:
        rows = runtime.pending_human(run_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["payload"] = _decode_payload(row.get("payload"))
        nr_id = row.get("node_run_id")
        item["node_key"] = None
        if nr_id:
            node = runtime.store.get_node_run(nr_id)
            if node:
                item["node_key"] = node.get("node_key")
        out.append(item)
    return out


def bugfix_submit_human_action(
    runtime: RuntimeLike,
    run_id: str,
    node_run_id: str | None,
    action: str,
    reason: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """提交人工动作（§7.3 的五个枚举）。

    ``action`` 到 Runtime 的映射见模块级 ``ACTION_MAP``（依据 ``runtime.py:226-249``）：

    =============  ==============  ==========================================
    设计枚举        Runtime action  语义
    =============  ==============  ==========================================
    approve        resume          人工放行，继续跑
    reject         abort           人工否决，run 置 CANCELLED
    provide_info   amend           改输入（payload.inputs 浅合并）后重跑失败节点
    skip_node      skip            失败节点置 SKIPPED，从后继继续（见 note）
    retry_node     retry           重跑最近失败节点
    =============  ==============  ==========================================

    ``node_run_id`` 只为接口兼容而保留：``Runtime.submit_human_action`` 不收这个参数，
    它总是把 human_action 的 node_run_id 记成 NULL。为了不丢追溯信息，这里把它并入
    ``payload["node_run_id"]``（仅当调用方给了值）。

    Returns:
        ``{run_id, action, runtime_action, status, current_node, stopped_at,
        reason, note}``
    """
    if not isinstance(action, str) or action not in ACTION_MAP:
        raise MCPToolError(
            "INVALID_ACTION",
            f"未知的人工动作: {action!r}，可选 {sorted(ACTION_MAP)}",
        )
    _require_run(runtime, run_id)

    runtime_action = ACTION_MAP[action]
    body: dict[str, Any] = dict(payload or {})
    if node_run_id:
        body.setdefault("node_run_id", node_run_id)

    try:
        outcome = runtime.submit_human_action(
            run_id, runtime_action, reason=reason, payload=body, actor="human"
        )
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc

    run = _require_run(runtime, run_id)
    if action == "skip_node":
        note = SKIP_NODE_NOTE
    elif action == "provide_info":
        note = (
            "payload.inputs 是浅合并补丁：只改给出的键，其余不动；"
            "改完会重跑最近一个失败节点"
        )
    else:
        note = ""
    return {
        "run_id": run_id,
        "action": action,
        "runtime_action": runtime_action,
        "status": run.get("status"),
        "current_node": run.get("current_node"),
        "stopped_at": outcome.stopped_at,
        "reason": reason or outcome.reason,
        "note": note,
    }


# --------------------------------------------------------------------------
# §7.4 产物
# --------------------------------------------------------------------------


def _artifact_view(runtime: RuntimeLike, art: dict[str, Any]) -> dict[str, Any]:
    """产物记录 → 对外视图。大文件不传内容，只给路径 + 摘要（§7.4）。"""
    path = _check_artifact_path(Path(runtime.artifact_root), art.get("rel_path") or "")
    return {
        "artifact_id": art.get("id"),
        "run_id": art.get("run_id"),
        "node_run_id": art.get("node_run_id"),
        "name": art.get("name"),
        "rel_path": art.get("rel_path"),
        "path": str(path),
        "sha256": art.get("sha256"),
        "bytes": art.get("bytes"),
        "mime": art.get("mime"),
        "created_at": art.get("created_at"),
    }


def bugfix_list_artifacts(
    runtime: RuntimeLike, run_id: str, node_run_id: str | None = None
) -> dict[str, Any]:
    """列出某个运行实例产出的产物（证据文件）。

    Args:
        run_id: 运行实例 id。
        node_run_id: 只看某个节点执行记录产出的产物。

    Returns:
        ``{artifacts: [...], count: int}``，每项含 ``artifact_id`` / ``rel_path`` /
        ``path``（绝对路径）/ ``sha256`` / ``bytes`` / ``mime``。
    """
    _require_run(runtime, run_id)
    try:
        arts = runtime.store.list_artifacts(run_id, node_run_id=node_run_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    views = [_artifact_view(runtime, a) for a in arts]
    return {"artifacts": views, "count": len(views)}


def bugfix_read_artifact(
    runtime: RuntimeLike, artifact_id: str, max_bytes: int = 65536
) -> dict[str, Any]:
    """按需读取产物内容（带截断），避免大文件灌爆 Harness 上下文。

    Args:
        artifact_id: ``bugfix_list_artifacts`` 返回的 artifact_id。
        max_bytes: 最多读多少字节（默认 64 KiB，上限 ``MAX_READ_BYTES``）。

    Returns:
        ``{artifact_id, name, content, encoding, truncated, sha256, sha256_content,
        bytes, returned_bytes, path}``

        - ``sha256``：全文件的摘要（数据库记录值，用于确认读的是哪一版）；
        - ``sha256_content``：本次实际返回字节的摘要（截断时可用于校验分片）；
        - ``encoding``：``utf-8`` 或 ``base64``（二进制产物走 base64）。
    """
    if max_bytes <= 0:
        raise MCPToolError("INVALID_ARGUMENT", "max_bytes 必须是正整数")
    if max_bytes > MAX_READ_BYTES:
        raise MCPToolError(
            "INVALID_ARGUMENT",
            f"max_bytes 上限 {MAX_READ_BYTES}（大文件请分批读，或用返回的 path 直接读盘）",
        )

    art = runtime.store.get_artifact(artifact_id)
    if not art:
        raise MCPToolError("ARTIFACT_NOT_FOUND", f"产物不存在: {artifact_id}")

    path = _check_artifact_path(Path(runtime.artifact_root), art.get("rel_path") or "")
    if not path.is_file():
        raise MCPToolError("ARTIFACT_UNREADABLE", f"产物文件不存在: {path}")

    try:
        with path.open("rb") as fh:
            # 多读 1 字节：能区分「刚好读完」和「还有剩余」
            chunk = fh.read(max_bytes + 1)
    except OSError as exc:
        raise MCPToolError("ARTIFACT_UNREADABLE", f"读取产物失败: {exc}") from exc

    truncated = len(chunk) > max_bytes
    data = chunk[:max_bytes]
    try:
        content: str = data.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        content = base64.b64encode(data).decode("ascii")
        encoding = "base64"

    return {
        "artifact_id": artifact_id,
        "name": art.get("name"),
        "content": content,
        "encoding": encoding,
        "truncated": truncated,
        "sha256": art.get("sha256"),
        "sha256_content": hashlib.sha256(data).hexdigest(),
        "bytes": art.get("bytes"),
        "returned_bytes": len(data),
        "path": str(path),
    }


def bugfix_reload_definitions(runtime: RuntimeLike) -> dict[str, Any]:
    """重新读取 ``definitions/`` 下的 YAML，替换进程内的定义缓存。

    改 ``bindings`` / ``timeout_sec`` 不必重启进程（ISSUE-DEF-RELOAD-1）。已在跑
    的 run 下一轮推进就按新定义走，但 ``workflow_run.def_version`` 不跟着变。

    Returns:
        ``{definitions: int, added: [...], changed: [...], removed: [...],
        errors: [{file, error}], definitions_detail: [...]}``

        ``errors`` 非空表示有 YAML 写坏了：坏掉的那个文件被跳过，其余照常
        重载——「重载成功但行为没变」比直接报错更难查。
    """
    reload = getattr(runtime, "reload_definitions", None)
    if not callable(reload):
        raise MCPToolError(
            "UNSUPPORTED", "当前 Runtime 没有 reload_definitions，无法重载定义"
        )
    try:
        report = dict(reload())
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
    report["definitions_detail"] = runtime.list_definitions()
    return report


#: 供 ``server.py`` 与测试遍历用的注册表（顺序与设计 §7 一致）。
TOOL_FUNCTIONS: tuple[Any, ...] = (
    bugfix_create_run,
    bugfix_get_run,
    bugfix_get_logs,
    bugfix_pause_run,
    bugfix_resume_run,
    bugfix_cancel_run,
    bugfix_list_runs,
    bugfix_claim_agent_task,
    bugfix_heartbeat,
    bugfix_submit_agent_result,
    bugfix_get_pending_human,
    bugfix_submit_human_action,
    bugfix_list_artifacts,
    bugfix_read_artifact,
    bugfix_reload_definitions,
)
