"""后台节点（``background: true``）：把长任务从 MCP 单次调用里摘出去。

为什么要这一层
--------------
编译要 2~5 小时，而 MCP 工具调用上限只有 30 分钟（``toolCallTimeoutMs``）。
同步跑的话引擎会把 build→deploy→verify 整条链压在一次工具调用里，调用方
等到一半就被断掉（ISSUE-BUILD-LONG-TASK-1）。

后台节点的语义是「让出推进权」而不是「换个线程慢慢跑」，所以每条断言都
盯着**状态**：run 必须立刻变成 ``WAITING_FOR_EXTERNAL``、调度器不能再提交
第二份、回探到结束必须自己把 run 拉回 ``RUNNING`` 接着往下走。

任务本身跑在目标机的 shell 里，平台只留句柄（日志/退出码/pid 路径）。因此
还有两条必须钉住的失败模式：①句柄丢了就没有任何东西会回来救那个 run，
只能拉回重跑；②句柄还在就**不能**判死，否则白丢一份已经在跑的编译。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, NodeStatus, RunStatus
from bugfix.engine.loader import DefinitionError, load_workflow_def, load_workflow_def_text
from bugfix.runtime import Runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_YAML = REPO_ROOT / "definitions" / "bug_fix.yaml"

BANNER_YAML = """
id: bg_demo
version: 1
defaults:
  # 重试之间不真等：这里验的是「重试会重新提交」，不是退避策略。
  backoff_sec: [0, 0]
  # 回探退避也关掉：这些用例要「每 tick 都真去问一次」，
  # 退避本身单独在 tests/unit/test_external_poll_backoff.py 里验。
  external_poll_initial_sec: 0
  external_poll_max_sec: 0
targets:
  local: {kind: local}
nodes:
  before:
    type: capability
    capability: t.bg_echo
  slow:
    type: capability
    capability: t.bg_slow
    background: true
    max_attempts: 2
  after:
    type: capability
    capability: t.bg_echo
order: [before, slow, after]
"""

HANDLE = {
    "log_path": "$HOME/bugfix-logs/build.log",
    "exit_path": "$HOME/bugfix-logs/build.exit",
    "pid_path": "$HOME/bugfix-logs/build.pid",
    "workdir": "/repo/work",
    "commands": ["bash ./build.sh s5860"],
}


class _Echo:
    name = "t.bg_echo"

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        return CapabilityResult(ok=True, summary="echo", outputs={"echoed": True})


class _Slow:
    """可控长任务：submit 记一次提交，collect 按 ``pending`` 决定还在跑还是给结果。"""

    name = "t.bg_slow"

    def __init__(self) -> None:
        self.submits = 0
        self.polls = 0
        self.stops = 0
        self.pending = True
        #: collect 依次返回的结果；用完之后一律成功。
        self.results: list[CapabilityResult] = []
        self.result = CapabilityResult(
            ok=True, summary="slow", outputs={"status": "success"}, exit_code=0
        )

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        action = params.get("action")
        if action == "submit":
            self.submits += 1
            self.pending = True
            return CapabilityResult(
                ok=True,
                summary="已提交后台",
                outputs={"status": "submitted", "handle": dict(HANDLE)},
            )
        if action == "collect":
            self.polls += 1
            assert params.get("handle"), "回探必须带上句柄，否则不知道去看哪份日志"
            if self.pending:
                return CapabilityResult(
                    ok=True, summary="还在跑", outputs={"status": "pending"}
                )
            if self.results:
                return self.results.pop(0)
            return self.result
        if action == "stop":
            self.stops += 1
            return CapabilityResult(
                ok=True, summary="已停止", outputs={"stopped": True, "state": "termed"}
            )
        raise AssertionError(f"非后台路径不该被调用: action={action!r}")


def _wait_for(predicate, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture()
def slow() -> _Slow:
    cap = _Slow()
    registry.register(cap)
    registry.register(_Echo())
    yield cap


@pytest.fixture()
def runtime(tmp_path: Path, slow: _Slow):
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "bg.yaml").write_text(BANNER_YAML, encoding="utf-8")
    rt = Runtime(
        db_path=tmp_path / "bugfix.db",
        definitions_dir=defs,
        artifact_root=tmp_path / "arts",
        targets_overlay={},
    )
    yield rt
    rt.close()


# ------------------------------------------------------------------ 定义装载


def test_background_flag_is_parsed():
    wf = load_workflow_def_text(BANNER_YAML, source="<inline>")
    assert wf.nodes["slow"].background is True
    assert wf.nodes["before"].background is False, "没写的节点必须默认 False"


def test_background_on_a_non_capability_node_is_rejected():
    """只有能力节点能后台跑：agent 节点本来就异步，gate/noop 快得没必要。"""
    bad = BANNER_YAML.replace(
        "    capability: t.bg_slow\n    background: true",
        "    type: noop\n    background: true",
    )
    with pytest.raises(DefinitionError, match="background"):
        load_workflow_def_text(bad, source="<inline>")


def test_non_bool_background_is_a_definition_error():
    bad = BANNER_YAML.replace("background: true", 'background: "yes"')
    with pytest.raises(DefinitionError, match="background"):
        load_workflow_def_text(bad, source="<inline>")


def test_production_build_node_runs_in_the_background():
    """真编译必须后台跑——这是这个状态存在的唯一理由。"""
    wf = load_workflow_def(PRODUCTION_YAML)[0]
    assert wf.nodes["build"].background is True


# ------------------------------------------------------------------ 让出推进权


def test_start_returns_immediately_with_waiting_for_external(runtime: Runtime, slow: _Slow):
    run = runtime.create_run({}, def_id="bg_demo")
    outcome = runtime.start_run(run["id"])

    assert outcome.status == RunStatus.WAITING_FOR_EXTERNAL.value
    assert outcome.waiting_task_id, "要给出 node_run id，调用方才知道等的是哪一步"
    assert slow.submits == 1
    assert slow.polls == 0, "提交那一下不该顺手回探一次"

    row = runtime.store.get_node_run(outcome.waiting_task_id)
    assert row["status"] == NodeStatus.RUNNING.value
    assert row["external"]["exit_path"] == HANDLE["exit_path"], "句柄必须落库，否则重启后续不上"


def test_tick_polls_but_never_submits_a_second_copy(runtime: Runtime, slow: _Slow):
    """还在跑就只回探：重复提交等于两份编译写同一棵树（ISSUE-ORPHAN-EXEC-1）。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    for _ in range(3):
        runtime.tick()

    assert slow.submits == 1, "同一节点被重复提交了几次"
    assert slow.polls == 3, "每轮 tick 都该去看一眼"
    assert runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_EXTERNAL.value


def test_pause_is_refused_while_the_node_is_in_flight(runtime: Runtime, slow: _Slow):
    """暂停后恢复会把同一节点再提交一份，正好撞回 ISSUE-ORPHAN-EXEC-1。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    with pytest.raises(Exception, match="后台执行"):
        runtime.pause_run(run["id"], reason="试一下")


# ------------------------------------------------------------------ 收尾


def test_finishing_the_job_resumes_the_run(runtime: Runtime, slow: _Slow):
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    slow.pending = False
    runtime.tick()

    view = runtime.get_run(run["id"])
    assert view["status"] == RunStatus.WAITING_FOR_REVIEW.value, view["status"]
    assert view["node_runs"][-1]["node_key"] == "after"
    assert view["node_runs"][-1]["status"] == NodeStatus.SUCCEEDED.value
    assert slow.submits == 1


def test_a_failed_background_node_parks_the_run_for_a_human(runtime: Runtime, slow: _Slow):
    slow.results = [CapabilityResult.failure("BUILD_FAILED", "编不过", retryable=False)]
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    slow.pending = False
    runtime.tick()

    assert runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_HUMAN.value
    actions = runtime.pending_human(run["id"])
    assert [a["action"] for a in actions] == ["node_failed"]


def test_a_retryable_failure_resubmits_a_new_attempt(runtime: Runtime, slow: _Slow):
    """可重试的失败必须重新提交一份，而不是把 run 停在那儿等人。"""
    slow.results = [CapabilityResult.failure("FLAKY", "偶发", retryable=True)]
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    slow.pending = False
    runtime.tick()
    assert slow.submits == 2, "可重试失败要再提交一次"

    slow.pending = False
    runtime.tick()

    rows = [r for r in runtime.get_run(run["id"])["node_runs"] if r["node_key"] == "slow"]
    assert [r["attempt"] for r in rows] == [0, 1]
    assert [r["status"] for r in rows] == ["FAILED", "SUCCEEDED"]
    assert runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_a_probe_error_is_not_a_task_failure(runtime: Runtime, slow: _Slow, monkeypatch):
    """回探连不上目标机时继续等：判失败会白丢一份还在跑的编译。"""

    original = slow.run

    def boom(*a, **k):
        if (a[1] if len(a) > 1 else k.get("params") or {}).get("action") == "collect":
            raise RuntimeError("ssh 断开")
        return original(*a, **k)

    monkeypatch.setattr(slow, "run", boom)
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    runtime.tick()

    assert runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_EXTERNAL.value
    assert runtime.store.get_node_run(
        runtime.get_run(run["id"])["node_runs"][-1]["id"]
    )["status"] == NodeStatus.RUNNING.value


# ------------------------------------------------------------------ 崩溃恢复


def test_restart_keeps_a_job_with_a_handle_waiting(runtime: Runtime, slow: _Slow):
    """句柄还在：任务在目标机上照样跑，拉回 RUNNING 重跑等于再编一遍。"""
    run = runtime.create_run({}, def_id="bg_demo")
    outcome = runtime.start_run(run["id"])

    stats = runtime.store.recover_interrupted()

    assert stats["resumed_external"] == 0
    assert stats["failed_nodes"] == 0, "带句柄的节点不能判死"
    assert runtime.store.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_EXTERNAL.value
    assert runtime.store.get_node_run(outcome.waiting_task_id)["status"] == NodeStatus.RUNNING.value


def test_restart_rescues_a_run_whose_handle_was_lost(runtime: Runtime):
    """没有句柄：没有任何线程会回来改它，留在原地就永远不动了。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = runtime.store.create_node_run(run["id"], "slow")
    runtime.store.start_node(nr["id"])
    runtime.store.set_run_status(run["id"], RunStatus.WAITING_FOR_EXTERNAL)

    stats = runtime.store.recover_interrupted()

    assert stats["resumed_external"] == 1
    assert runtime.store.get_run(run["id"])["status"] == RunStatus.RUNNING.value
    assert runtime.store.get_node_run(nr["id"])["status"] == NodeStatus.FAILED.value


def test_cancel_stops_the_job_from_resuming(runtime: Runtime, slow: _Slow):
    """取消后 run 是终态，回探不能再把它拉起来。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])

    runtime.cancel_run(run["id"], reason="不修了")
    slow.pending = False
    runtime.tick()

    assert runtime.get_run(run["id"])["status"] == "CANCELLED"
    assert slow.stops == 1, "取消要真去停目标机上那份任务，不能只改状态"
