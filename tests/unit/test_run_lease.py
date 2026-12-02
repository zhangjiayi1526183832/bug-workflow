"""两个进程推进同一个 run 的互斥（ISSUE-DUAL-DRIVER-1）。

单实例部署是设计前提（§1.3），但现实里同一个 ``bugfix.db`` 会被两个进程打开：
MCP server（由 Harness 拉起）与 Web 控制台（``ensure_web_console`` 拉起）。
两边都有后台心跳，都会推进同一个 run。

**实测证据**（修复前）：两个 Runtime 指向同一个库、同一个 run，同时
``start_run``，能力被执行 **2 次**，``node_run`` 里留下 att0 与 att1 两条
SUCCEEDED 记录。对 ``build`` 是编两遍包，对 ``deploy`` 是刷两次机、把同一台
交换机连刷两轮。

本文件锁住四件事：

1. 两个 Runtime 抢同一个 run 时，能力只被执行一次；
2. 没抢到的那个**如实返回「被跳过」**，不能假装跑过、也不能抛异常
   （心跳里抛异常会让失败计数把健康的 run 判死，见 ISSUE-TICK-SILENT-1）；
3. 推进结束后锁要还回去，否则这个 run 再也推不动；
4. 同一次调用链里的重入（create_run → start_run → advance_run）不能被自己
   的上一把锁挡在门外。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, RunStatus
from bugfix.runtime import Runtime

DEF_TEXT = """
id: dual_driver
version: 1
order: [work]
nodes:
  work:
    type: capability
    capability: t.dual
"""


class _Slow:
    """能力桩：进入时记一笔，停一会儿再返回，好让两个进程真的撞上。"""

    def __init__(self, delay: float = 1.0) -> None:
        self.name = "t.dual"
        self.delay = delay
        self.entered: list[str] = []
        self._guard = threading.Lock()

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        with self._guard:
            self.entered.append(ctx.node_run_id)
        time.sleep(self.delay)
        return CapabilityResult(ok=True, summary="ok", outputs={})


@pytest.fixture()
def cap() -> _Slow:
    probe = _Slow()
    registry.register(probe)
    return probe


@pytest.fixture()
def two_runtimes(tmp_path: Path):
    """两个 Runtime 指向**同一个** db / definitions / artifacts。"""
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "dual_driver.yaml").write_text(DEF_TEXT, encoding="utf-8")
    db = tmp_path / "shared.db"
    arts = tmp_path / "artifacts"
    made: list[Runtime] = []

    def _build() -> tuple[Runtime, Runtime]:
        a = Runtime(db, defs, arts)
        b = Runtime(db, defs, arts)
        made.extend([a, b])
        return a, b

    yield _build
    for rt in made:
        rt.close()


def _run(rt: Runtime) -> str:
    return rt.create_run({"bug_id": "B-DUAL", "title": "t"}, def_id="dual_driver")["id"]


def test_only_one_process_actually_runs_the_node(two_runtimes, cap: _Slow) -> None:
    """两个 Runtime 同时 start_run 同一个 run：能力只执行一次。"""
    rt_a, rt_b = two_runtimes()
    run_id = _run(rt_a)
    outcomes: dict[str, Any] = {}

    def drive(rt: Runtime, tag: str) -> None:
        outcomes[tag] = rt.start_run(run_id)

    ta = threading.Thread(target=drive, args=(rt_a, "a"))
    tb = threading.Thread(target=drive, args=(rt_b, "b"))
    ta.start()
    time.sleep(0.2)   # 让 a 先拿到锁，b 才可能撞上
    tb.start()
    ta.join()
    tb.join()

    # 这是本用例的核心：修复前这里是 2
    assert len(cap.entered) == 1
    node_runs = rt_a.store.list_node_runs(run_id)
    assert [n["attempt"] for n in node_runs] == [0]


def test_the_loser_says_it_was_skipped(two_runtimes, cap: _Slow) -> None:
    """没抢到的那个必须如实说「被跳过」，且带上谁在推。"""
    rt_a, rt_b = two_runtimes()
    run_id = _run(rt_a)

    assert rt_a.store.acquire_run_lock(run_id, "someone-else", 600) is True
    outcome = rt_b.start_run(run_id)

    assert "跳过" in outcome.reason
    assert "someone-else" in outcome.reason
    # 不能假装跑过：状态原样返回
    assert outcome.status == RunStatus.PENDING.value
    assert cap.entered == []


def test_the_lease_is_released_afterwards(two_runtimes, cap: _Slow) -> None:
    """推进完必须还锁，否则这个 run 再也推不动。"""
    rt_a, _ = two_runtimes()
    run_id = _run(rt_a)

    rt_a.start_run(run_id)

    assert rt_a.store.list_run_locks() == {}


def test_a_released_lease_can_be_taken_again(two_runtimes, cap: _Slow) -> None:
    """还回去之后另一个进程必须能拿到（锁不能变成一次性）。"""
    rt_a, rt_b = two_runtimes()
    run_id = _run(rt_a)
    rt_a.start_run(run_id)

    assert rt_b.store.acquire_run_lock(run_id, "b-after-a", 600) is True
    rt_b.store.release_run_lock(run_id, "b-after-a")


def test_reentrancy_within_one_call_chain_is_allowed(two_runtimes, cap: _Slow) -> None:
    """create_run → start_run → advance_run 同线程内不能被自己挡住。

    这三步是同一次调用链：``create_run`` 里建完 run 就会 start，HTTP 层再
    推进一次。若每次重抢锁，第二次会被上一次持有的行挡住，表现成「自己把
    自己锁在门外」，run 停在 PENDING 不动。
    """
    rt_a, _ = two_runtimes()
    run_id = _run(rt_a)

    with rt_a._run_lease_ctx(run_id) as outer:
        assert outer is True
        with rt_a._run_lease_ctx(run_id) as inner:
            assert inner is True   # 重入放行，没有再去抢行
        # 内层退出不能把外层的锁还掉
        assert run_id in rt_a.store.list_run_locks()
    # 外层退出才真还
    assert rt_a.store.list_run_locks() == {}


def test_owner_is_unique_per_runtime(two_runtimes) -> None:
    """同机两个进程（甚至同 pid 的两个 Runtime）的 owner 必须可区分。"""
    rt_a, rt_b = two_runtimes()
    assert rt_a._owner != rt_b._owner


AGENT_DEF_TEXT = """
id: dual_agent
version: 1
order: [think]
nodes:
  think:
    type: agent
    task: "分析一下"
"""


def _agent_run(rt: Runtime, defs: Path) -> tuple[str, str, str]:
    """建一个等 agent 的 run，返回 (run_id, task_id, claim_token)。"""
    (defs / "dual_agent.yaml").write_text(AGENT_DEF_TEXT, encoding="utf-8")
    rt._load_definitions()
    run_id = rt.create_run({"bug_id": "B-AGENT", "title": "t"}, def_id="dual_agent")["id"]
    rt.start_run(run_id)          # 建完不会自动跑，要 start 才派发 agent 任务
    task = rt.claim_agent_task("worker-x", run_id=run_id)
    assert task is not None, "刚建的 run 应该能领到 analyze 类任务"
    return run_id, task["task_id"], task["claim_token"]


def test_submit_agent_result_is_not_silently_dropped(
    tmp_path: Path, monkeypatch
) -> None:
    """交付成果不允许「跳过」：锁被占满后必须报错，不能被吞掉。

    与推进不同——推进下一轮还会再来，agent 交上来的结果丢了就没了。
    """
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "dual_agent.yaml").write_text(AGENT_DEF_TEXT, encoding="utf-8")
    db = tmp_path / "shared.db"
    arts = tmp_path / "artifacts"
    # 等待时长归零：本用例测的是「等不到就报错」，不是等多久。
    # 不设的话真等 30 秒，整个文件从 4 秒变 34 秒。
    monkeypatch.setenv("BUGFIX_RUN_LOCK_WAIT_SEC", "0")
    rt_a = Runtime(db, defs, arts)
    rt_b = Runtime(db, defs, arts)
    try:
        run_id, task_id, token = _agent_run(rt_a, defs)
        rt_a.store.release_run_lock(run_id, rt_a._owner)
        rt_a.store.acquire_run_lock(run_id, "phantom", 600)

        from bugfix.runtime import RuntimeError_ as RTErr

        with pytest.raises(RTErr) as excinfo:
            rt_b.submit_agent_result(task_id, token, {"root_cause": "x"})

        # 报错必须说清「正由谁推进」且「结果没被接受、可以重试」
        assert "phantom" in str(excinfo.value)
        assert "重试" in str(excinfo.value)
    finally:
        rt_a.close()
        rt_b.close()
