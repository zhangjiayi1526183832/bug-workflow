"""后台节点（``background: true``）：把长任务从 MCP 单次调用里摘出去。

为什么要这一层
--------------
编译要 2~5 小时，而 MCP 工具调用上限只有 30 分钟（``toolCallTimeoutMs``）。
同步跑的话引擎会把 build→deploy→verify 整条链压在一次工具调用里，调用方
等到一半就被断掉（ISSUE-BUILD-LONG-TASK-1）。

后台节点的语义是「让出推进权」而不是「换个线程慢慢跑」，所以每条断言都
盯着**状态**：run 必须立刻变成 ``WAITING_FOR_EXTERNAL``、调度器不能再扫到它
（否则同一节点会被重复起）、跑完必须自己把 run 拉回 ``RUNNING`` 接着往下走。

还有一种必须钉住的失败模式：进程重启后后台线程没了，如果 run 还停在
``WAITING_FOR_EXTERNAL``，``tick()`` 只扫 ``RUNNING``，那个 run 就永远不动了。
"""

from __future__ import annotations

import threading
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
  # 重试之间不真等：这里验的是「重试发生在同一个后台线程里」，不是退避策略。
  backoff_sec: [0, 0]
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


class _Echo:
    name = "t.bg_echo"

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        return CapabilityResult(ok=True, summary="echo", outputs={"echoed": True})


class _Slow:
    """可控长任务：卡在 ``gate`` 上，由用例决定什么时候结束、以什么结果结束。"""

    name = "t.bg_slow"

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Event()
        self.calls = 0
        #: 依次返回的结果；用完之后一律成功。
        self.results: list[CapabilityResult] = []
        self.result = CapabilityResult(ok=True, summary="slow", outputs={"done": True})

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.calls += 1
        self.started.set()
        assert self.gate.wait(10), "用例没有放行后台任务"
        if self.results:
            return self.results.pop(0)
        return self.result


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
    cap.gate.set()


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
    # 关键：start_run **没有**等慢任务跑完就返回了
    assert slow.gate.is_set() is False


def test_the_node_run_is_running_while_the_thread_works(runtime: Runtime, slow: _Slow):
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5), "后台线程必须真的跑起来"

    rows = runtime.get_run(run["id"])["node_runs"]
    slow_rows = [r for r in rows if r["node_key"] == "slow"]
    assert [r["status"] for r in slow_rows] == ["RUNNING"]


def test_tick_does_not_start_a_second_copy(runtime: Runtime, slow: _Slow):
    """``tick()`` 只扫 RUNNING；停在 WAITING_FOR_EXTERNAL 的 run 不该被再推一次。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    for _ in range(3):
        runtime.tick()
    assert slow.calls == 1, "同一节点被重复起了几次，等于两份编译写同一棵树"


def test_pause_is_refused_while_the_node_is_in_flight(runtime: Runtime, slow: _Slow):
    """暂停后恢复会让同一个节点再起一份，正好撞回 ISSUE-ORPHAN-EXEC-1。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    with pytest.raises(Exception, match="后台执行"):
        runtime.pause_run(run["id"], reason="试一下")


# ------------------------------------------------------------------ 收尾


def test_finishing_the_node_resumes_the_run(runtime: Runtime, slow: _Slow):
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    slow.gate.set()
    assert _wait_for(
        lambda: runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_REVIEW.value
    ), runtime.get_run(run["id"])["status"]

    view = runtime.get_run(run["id"])
    assert view["node_runs"][-1]["node_key"] == "after"
    assert view["node_runs"][-1]["status"] == NodeStatus.SUCCEEDED.value


def test_a_failed_background_node_parks_the_run_for_a_human(runtime: Runtime, slow: _Slow):
    slow.result = CapabilityResult.failure("BUILD_FAILED", "编不过", retryable=False)
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    slow.gate.set()
    assert _wait_for(
        lambda: runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_HUMAN.value
    ), runtime.get_run(run["id"])["status"]

    actions = runtime.pending_human(run["id"])
    assert [a["action"] for a in actions] == ["node_failed"]


def test_a_retryable_failure_opens_a_new_attempt_in_the_same_thread(
    runtime: Runtime, slow: _Slow
):
    """重试必须真的再跑一次，而不是把 run 停在那儿等人。"""
    slow.results = [CapabilityResult.failure("FLAKY", "偶发", retryable=True)]
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    slow.gate.set()
    assert _wait_for(lambda: slow.calls >= 2), f"只跑了 {slow.calls} 次"

    rows = [r for r in runtime.get_run(run["id"])["node_runs"] if r["node_key"] == "slow"]
    assert [r["attempt"] for r in rows] == [0, 1]
    assert [r["status"] for r in rows] == ["FAILED", "SUCCEEDED"]
    assert _wait_for(
        lambda: runtime.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_REVIEW.value
    ), runtime.get_run(run["id"])["status"]


# ------------------------------------------------------------------ 崩溃恢复


def test_restart_turns_a_stranded_external_run_back_to_running(runtime: Runtime):
    """进程重启后没有任何线程会回来改状态，必须由恢复逻辑自己拉回 RUNNING。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = runtime.store.create_node_run(run["id"], "slow")
    runtime.store.start_node(nr["id"])
    runtime.store.set_run_status(run["id"], RunStatus.WAITING_FOR_EXTERNAL)

    stats = runtime.store.recover_interrupted()

    assert stats["resumed_external"] == 1
    assert runtime.store.get_run(run["id"])["status"] == RunStatus.RUNNING.value
    assert runtime.store.get_node_run(nr["id"])["status"] == NodeStatus.FAILED.value
    events = runtime.store.list_events(run["id"])[0]
    assert any("后台节点随进程重启丢失" in str(e.get("payload")) for e in events)


def test_cancel_while_the_node_runs_stops_it_from_resuming(runtime: Runtime, slow: _Slow):
    """取消后 run 是终态，后台线程收尾时不能再把它拉回 RUNNING。"""
    run = runtime.create_run({}, def_id="bg_demo")
    runtime.start_run(run["id"])
    assert slow.started.wait(5)

    runtime.cancel_run(run["id"], reason="不修了")
    slow.gate.set()

    assert _wait_for(lambda: runtime.store.get_run(run["id"])["status"] == "CANCELLED")
    time.sleep(0.3)
    assert runtime.store.get_run(run["id"])["status"] == "CANCELLED"
