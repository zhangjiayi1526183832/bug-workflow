"""节点级时间预算与提交幂等（三处阻塞过真实工作流的缺陷）。

三条缺陷都出自 bug 18531 的实跑（run_503825e44d49464d），现象与根因见
``docs/ISSUES.md`` 的 ISSUE-BUILD-NODE-BUDGET-1 / ISSUE-BUILD-TIMEOUT-RETRY-1 /
ISSUE-SUBMIT-IDEMPOTENT-1。这里锁住行为，避免以后被「顺手重构」改回去。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import build as build_cap
from bugfix.capabilities._exec import ExecResult, node_timeout_sec
from bugfix.contracts import (
    CapabilityContext,
    NodeStatus,
    RunStatus,
    TargetDef,
)
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text


# --------------------------------------------------------------------------
# 测试替身
# --------------------------------------------------------------------------


class Runner:
    """假执行通道：可带 ``default_timeout``（模拟引擎注入的节点预算）。"""

    def __init__(self, *, default_timeout: int | None = None,
                 payload: Any = None) -> None:
        if default_timeout is not None:
            self.default_timeout = default_timeout
        self.payload = payload
        self.calls: list[tuple[str, int | None]] = []
        self.reads: list[str] = []

    def run(self, command: str, *, timeout: int | None = None, **kwargs: Any) -> ExecResult:
        self.calls.append((command, timeout))
        if isinstance(self.payload, ExecResult):
            return self.payload
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=1,
            timed_out=False,
            truncated=False,
            target_key="fake",
        )

    def read_file(self, path: str, timeout: int = 120) -> bytes:
        self.reads.append(path)
        return b""


def _exec(command: str, *, exit_code: int = 0, timed_out: bool = False,
          stderr: str = "") -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=exit_code,
        stdout="",
        stderr=stderr,
        duration_ms=1,
        timed_out=timed_out,
        truncated=False,
        target_key="fake",
    )


def _target() -> TargetDef:
    return TargetDef(key="fake", kind="local")


def _ctx(tmp_path: Path) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run1",
        node_run_id="nr1",
        node_key="build",
        iteration=0,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={},
    )


# --------------------------------------------------------------------------
# P2：能力层必须认节点级 timeout
# --------------------------------------------------------------------------


def test_node_timeout_sec_reads_injected_runner() -> None:
    assert node_timeout_sec({"__runner__": Runner(default_timeout=7200)}, 1800) == 7200


def test_node_timeout_sec_falls_back_without_runner_budget() -> None:
    assert node_timeout_sec({}, 3600) == 3600
    # 手写脚本塞进来的假 runner 可能没有这个属性，不能因此炸掉
    assert node_timeout_sec({"__runner__": object()}, 3600) == 3600
    # 0 / 负数 / 布尔不是可用预算
    assert node_timeout_sec({"__runner__": Runner(default_timeout=0)}, 3600) == 3600


def test_build_uses_node_budget_when_timeout_not_given(tmp_path: Path) -> None:
    """workflow 里写 ``timeout_sec: 7200`` 就必须真生效。

    旧实现只读 ``BUGFIX_BUILD_TIMEOUT_SEC``，节点预算完全被忽略：真实 run 里
    build 写 3600、全量编译 90 分钟，节点必然超时。
    """
    runner = Runner(default_timeout=7200)

    build_cap.BuildRunCapability().run(
        _ctx(tmp_path), {"workdir": "/repo", "command": "make", "__runner__": runner}
    )

    compile_timeouts = [t for cmd, t in runner.calls if cmd == "make"]
    assert compile_timeouts == [7200]


def test_explicit_timeout_still_wins_over_node_budget(tmp_path: Path) -> None:
    """显式 ``params.timeout_sec`` 优先于节点预算（人工临时调小时不能被覆盖）。"""
    runner = Runner(default_timeout=7200)

    build_cap.BuildRunCapability().run(
        _ctx(tmp_path),
        {"workdir": "/repo", "command": "make", "timeout_sec": 120, "__runner__": runner},
    )

    assert [t for cmd, t in runner.calls if cmd == "make"] == [120]


# --------------------------------------------------------------------------
# P8：超时不许自动重试
# --------------------------------------------------------------------------


def test_build_timeout_is_not_retryable(tmp_path: Path) -> None:
    """超时后远端编译往往还在写同一棵 build/ 树，自动重试等于两份编译并发。

    真实事故：attempt0 超时后 attempt1 立刻在同一 worktree 重跑，393 秒后
    ``configure: error: could not determine arm-linux-gnueabi-ar interface``。
    """
    runner = Runner(payload=_exec("make", exit_code=124, timed_out=True))

    result = build_cap.BuildRunCapability().run(
        _ctx(tmp_path), {"workdir": "/repo", "command": "make", "__runner__": runner}
    )

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "BUILD_TIMEOUT"
    assert result.error.retryable is False
    assert "残留" in result.error.message


def test_build_plain_failure_stays_retryable(tmp_path: Path) -> None:
    """环境抖动导致的普通失败仍允许重试（§1.10），别把整类失败一起关掉。"""
    runner = Runner(
        payload=_exec("make", exit_code=2, stderr="error: expected ';'\n")
    )

    result = build_cap.BuildRunCapability().run(
        _ctx(tmp_path), {"workdir": "/repo", "command": "make", "__runner__": runner}
    )

    assert result.error is not None
    assert result.error.code == "BUILD_FAILED"
    assert result.error.retryable is True


# --------------------------------------------------------------------------
# P1：同一次提交的重放必须幂等
# --------------------------------------------------------------------------

AGENT_YAML = """
id: replay
version: 1
order: [think]
nodes:
  think:
    type: agent
    task: bug.analyze
    instructions: "给结论。"
    result_schema:
      type: object
      required: [summary]
      properties:
        summary: {type: string}
"""


@pytest.fixture()
def engine_env(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(AGENT_YAML, source="<test>")
    eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        yield store, eng, run["id"]
    finally:
        store.close()


def _claim(store: Store, run_id: str) -> Any:
    store.create_node_run(run_id, "think", 0, 0)
    rows = store.find_node_run(run_id, "think", 0)
    task_id = rows[0]["id"]
    store.dispatch_agent_task(task_id, lease_sec=1800)
    return store.claim_agent_task("worker-1", lease_sec=1800)


def test_replayed_submission_is_accepted_without_re_advancing(engine_env) -> None:
    """MCP 侧超时后重发同一份结果：必须回报已接受，而不是 STALE_CLAIM。

    旧实现只认 ``WAITING_AGENT`` 状态 + ``claim_token``，而成功提交会把两者一起
    清掉，于是「响应丢了」与「服务端没收到」在客户端看来完全一样。
    """
    store, eng, run_id = engine_env
    task = _claim(store, run_id)
    result = {"summary": "ok"}

    first = eng.submit_agent_result(task.task_id, task.claim_token, result)
    node_rows = store.find_node_run(run_id, "think", 0)

    again = eng.submit_agent_result(task.task_id, task.claim_token, result)

    assert again.run_id == first.run_id
    assert again.status == first.status
    assert "已被接受" in again.reason
    # 重放不能凭空多造 node_run 记录
    assert len(store.find_node_run(run_id, "think", 0)) == len(node_rows)


def test_different_result_after_success_is_still_stale(engine_env) -> None:
    """结果不同就不是重放，仍按迟到提交拒绝（§5.3 的语义不能被放宽）。"""
    store, eng, run_id = engine_env
    task = _claim(store, run_id)
    eng.submit_agent_result(task.task_id, task.claim_token, {"summary": "ok"})

    with pytest.raises(Exception, match="STALE_CLAIM"):
        eng.submit_agent_result(task.task_id, task.claim_token, {"summary": "changed"})


def test_replay_detection_requires_sumsuccess_status(engine_env) -> None:
    """只有 SUCCEEDED 才算「已接受」；FAILED 节点不能被重放放行。"""
    store, eng, run_id = engine_env
    task = _claim(store, run_id)
    store.finish_node(
        task.task_id, NodeStatus.FAILED, error={"code": "BOOM", "message": "?"}
    )

    assert store.find_replayed_submission(task.task_id, {"summary": "ok"}) is None
    with pytest.raises(Exception, match="STALE_CLAIM"):
        eng.submit_agent_result(task.task_id, task.claim_token, {"summary": "ok"})


def test_replay_detection_survives_non_json_output(engine_env) -> None:
    """output_json 异常时退回「不是重放」，不能让解码错误冒到调用方。"""
    store, eng, run_id = engine_env
    task = _claim(store, run_id)
    eng.submit_agent_result(task.task_id, task.claim_token, {"summary": "ok"})
    with store.tx() as cur:
        cur.execute(
            "UPDATE node_run SET output_json = ? WHERE id = ?",
            ("{not json", task.task_id),
        )

    assert store.find_replayed_submission(task.task_id, {"summary": "ok"}) is None


def test_replay_payload_is_the_stored_result_itself(engine_env) -> None:
    """落盘形状是 ``{"result": <agent 结果>}``，比对必须针对内层。"""
    store, eng, run_id = engine_env
    task = _claim(store, run_id)
    result = {"summary": "ok"}
    eng.submit_agent_result(task.task_id, task.claim_token, result)

    row = store.get_node_run(task.task_id)
    assert json.loads(row["output_json"]) == {"result": result}
    assert store.find_replayed_submission(task.task_id, result) is not None
    assert store.find_replayed_submission(task.task_id, {"result": result}) is None
