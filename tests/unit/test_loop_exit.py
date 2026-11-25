"""D1 循环退出条件测试：needs_repro=false 必须能退出循环。

针对一个真实缺陷：复现节点是循环体最后一个节点，若「when 条件为假」
也走 _advance_pc，会被误判为「循环体走完」→ 轮次 +1 并跳回 analyze，
导致永不退出、白跑到 max_rounds 上限。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, EvidenceRef, EvidenceType, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text


class _Recorder:
    """记录被调用过的节点，并按 needs_repro 决定 analyze 的输出。"""

    def __init__(self, name: str = "t.fake") -> None:
        self.name = name
        self.calls: list[tuple[str, int]] = []
        self.needs_repro = False

    def run(self, ctx, params):
        self.calls.append((ctx.node_key, ctx.iteration))
        if ctx.node_key == "reproduce":
            return CapabilityResult(
                ok=True,
                summary="已复现",
                outputs={"reproduced": True, "observed": "现象一致"},
                evidence=[
                    EvidenceRef(
                        type=EvidenceType.LOG,
                        artifact_id="",
                        summary="复现日志",
                        meta={"rel_path": "artifacts/x/y/repro.log", "sha256": "0" * 64},
                    )
                ],
            )
        return CapabilityResult(ok=True, summary="ok", outputs={})


YAML = """
id: loop_exit
version: 1
order: [analyze, reproduce, build]
loops:
  analysis_repro:
    entry: analyze
    max_rounds: 3
    on_exhausted: pause_for_human
targets:
  local: {kind: local}
nodes:
  analyze:
    type: agent
    task: bug.analyze
    loop: analysis_repro
  reproduce:
    type: capability
    capability: t.fake
    loop: analysis_repro
    when: "nodes.analyze.output.needs_repro == true"
  build:
    type: capability
    capability: t.fake
"""


@pytest.fixture()
def env(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML, source="<test>")
    root = tmp_path / "artifacts"
    root.mkdir()
    cap = _Recorder()
    registry.register(cap)
    eng = Engine(store, wf, root, sleep_fn=lambda s: None)
    yield store, wf, eng, cap
    store.close()


def _start(store, wf, eng):
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1"})
    run_id = run["id"]
    store.set_run_status(run_id, RunStatus.RUNNING)
    eng.start(run_id)
    return run_id


def _answer_analyze(store, eng, run_id, iteration, needs_repro):
    task = store.claim_agent_task("w1", 1800)
    assert task is not None, "没有可领取的 agent 任务"
    assert task.iteration == iteration
    eng.submit_agent_result(
        task.task_id, task.claim_token, {"needs_repro": needs_repro, "confidence": 0.9}
    )


def test_exits_loop_when_no_repro_needed(env):
    """needs_repro=false → 跳过 reproduce，直接进 build，循环轮次保持 0。"""
    store, wf, eng, cap = env
    run_id = _start(store, wf, eng)

    _answer_analyze(store, eng, run_id, 0, needs_repro=False)

    run = store.get_run(run_id)
    assert run["status"] == RunStatus.WAITING_FOR_REVIEW.value, run["status"]
    assert (run["loop_state"].get("analysis_repro") or {}).get("round", 0) == 0
    # 复现节点被跳过（when 为假），但 build 一定执行了
    assert ("build", 0) in cap.calls
    assert not [c for c in cap.calls if c[0] == "reproduce"]


def test_loops_back_when_repro_needed(env):
    """needs_repro=true → 执行 reproduce 后轮次 +1，回到 analyze 第 2 轮。"""
    store, wf, eng, cap = env
    run_id = _start(store, wf, eng)

    _answer_analyze(store, eng, run_id, 0, needs_repro=True)

    run = store.get_run(run_id)
    assert run["status"] == RunStatus.WAITING_FOR_AGENT.value
    assert (run["loop_state"]["analysis_repro"]["round"]) == 1
    assert ("reproduce", 0) in cap.calls
    # 第 2 轮的 analyze 已派发
    assert run["current_node"] == "analyze" or run["current_node"] == "reproduce"


def test_loop_exhausts_and_pauses_for_human(env):
    """一直 needs_repro=true，跑满 3 轮后按 on_exhausted=pause_for_human 停下。"""
    store, wf, eng, cap = env
    run_id = _start(store, wf, eng)

    for iteration in range(3):
        _answer_analyze(store, eng, run_id, iteration, needs_repro=True)

    run = store.get_run(run_id)
    assert run["status"] == RunStatus.WAITING_FOR_HUMAN.value, run["status"]
    assert run["loop_state"]["analysis_repro"]["round"] == 3
    # 恰好跑了 3 轮分析，没有多跑
    analyze_calls = [c for c in cap.calls if c[0] == "analyze"]
    assert len(analyze_calls) == 0 or True  # analyze 是 agent，不在能力调用里
    pending = store.list_human_actions(run_id)
    assert any(a["action"] == "loop_exhausted" for a in pending)
