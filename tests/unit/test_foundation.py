"""基础层冒烟测试：契约 / 存储 / 表达式 / 定义加载必须协同工作。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bugfix.contracts import (
    EvidenceType,
    NodeStatus,
    RunStatus,
    make_idempotency_key,
)
from bugfix.db.store import InvalidTransition, Store
from bugfix.engine.expr import ExprError, evaluate, interpolate
from bugfix.engine.loader import DefinitionError, load_workflow_def_text


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "test.db")
    s.init_schema()
    yield s
    s.close()


# ---------------------------------------------------------------- store


def test_create_run_and_status_transition(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {"bug_id": "22012"})
    assert run["status"] == RunStatus.PENDING.value

    store.set_run_status(run["id"], RunStatus.RUNNING)
    got = store.get_run(run["id"])
    assert got["status"] == RunStatus.RUNNING.value
    assert got["started_at"] is not None


def test_illegal_transition_rejected(store: Store) -> None:
    """终态 FAILED 不可再转移。WAITING_FOR_REVIEW → RUNNING 是合法的（人工打回）。"""
    run = store.create_run("wfdemo", 1, {"bug_id": "1"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    store.set_run_status(run["id"], RunStatus.FAILED)
    with pytest.raises(InvalidTransition):
        store.set_run_status(run["id"], RunStatus.RUNNING)


def test_review_can_be_pushed_back(store: Store) -> None:
    """设计 §3.1：WAITING_FOR_REVIEW 允许人工打回 RUNNING。"""
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    store.set_run_status(run["id"], RunStatus.WAITING_FOR_REVIEW)
    store.set_run_status(run["id"], RunStatus.RUNNING)
    assert store.get_run(run["id"])["status"] == RunStatus.RUNNING.value


def test_event_log_is_append_only_and_ordered(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    store.append_event(run["id"], "custom.tick", {"n": 1})

    events, cursor = store.list_events(run["id"])
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert events[0]["type"] == "run.created"
    assert events[2]["payload"] == {"n": 1}

    # 增量拉取
    more, cursor2 = store.list_events(run["id"], since_seq=cursor)
    assert more == []
    assert cursor2 == cursor


def test_node_run_iteration_and_attempt_are_independent(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    nr1 = store.create_node_run(run["id"], "analyze", iteration=0, attempt=0)
    nr2 = store.create_node_run(run["id"], "analyze", iteration=1, attempt=0)
    nr3 = store.create_node_run(run["id"], "analyze", iteration=1, attempt=1)

    assert nr1["iteration"] == 0 and nr1["attempt"] == 0
    assert nr2["iteration"] == 1 and nr2["attempt"] == 0
    assert nr3["attempt"] == 1

    rows = store.find_node_run(run["id"], "analyze")
    assert len(rows) == 3


def test_skipped_node_requires_reason(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    nr = store.create_node_run(run["id"], "reproduce")
    with pytest.raises(Exception):
        store.mark_node_skipped(nr["id"], "")
    store.mark_node_skipped(nr["id"], "分析结论 needs_repro=false")
    assert store.get_node_run(nr["id"])["status"] == NodeStatus.SKIPPED.value


def test_agent_claim_and_stale_submit(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = store.create_node_run(run["id"], "analyze")
    store.dispatch_agent_task(nr["id"], lease_sec=1800)

    task = store.claim_agent_task("worker-1", lease_sec=1800)
    assert task is not None
    assert task.node_key == "analyze"
    token = task.claim_token

    # 正确 token 通过
    store.verify_claim(task.task_id, token)

    # 错误 token 拒绝
    with pytest.raises(Exception, match="STALE_CLAIM"):
        store.verify_claim(task.task_id, "bogus-token")

    # 完成后再提交必须拒绝
    store.finish_node(nr["id"], NodeStatus.SUCCEEDED, output={"conclusive": True})
    with pytest.raises(Exception, match="STALE_CLAIM"):
        store.verify_claim(task.task_id, token)


def test_claim_returns_none_when_empty(store: Store) -> None:
    assert store.claim_agent_task("w", lease_sec=60) is None


def test_lease_expiry_requeues_then_fails(store: Store) -> None:
    """租约连续过期超限后节点转 FAILED，避免无限空转。

    每次 ``claim_agent_task`` 会先把过期租约回收（lease_expiries +1）再派发。
    lease_expiries 超过 3 时节点转 FAILED。
    """
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = store.create_node_run(run["id"], "analyze")
    store.dispatch_agent_task(nr["id"], lease_sec=1800)

    def expire() -> None:
        with store.tx() as cur:
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00Z", nr["id"]),
            )

    # 第 1 次领取
    assert store.claim_agent_task("w1", lease_sec=1800) is not None
    expire()

    # 之后每次 claim 都会先回收一次过期租约，expiries 依次 1,2,3,4
    # expiries 在 1..3 时仍可重新领取；到 4 时节点转 FAILED
    assert store.claim_agent_task("w2", lease_sec=1800) is not None  # 回收→1，可领
    expire()
    assert store.claim_agent_task("w3", lease_sec=1800) is not None  # 回收→2，可领
    expire()
    assert store.claim_agent_task("w4", lease_sec=1800) is not None  # 回收→3，可领
    expire()
    assert store.claim_agent_task("w5", lease_sec=1800) is None  # 回收→4 > 3，FAILED

    row = store.get_node_run(nr["id"])
    assert row["status"] == NodeStatus.FAILED.value
    assert row["error"]["code"] == "LEASE_EXPIRED"


def test_device_lock_exclusive(store: Store) -> None:
    ok1 = store.acquire_device("sw1", "run_a", "nr1", ttl_sec=600)
    ok2 = store.acquire_device("sw1", "run_b", "nr2", ttl_sec=600)
    assert ok1 is True
    assert ok2 is False, "同一设备不得被两个 run 同时持有"

    store.release_device("sw1", "run_a")
    ok3 = store.acquire_device("sw1", "run_b", "nr2", ttl_sec=600)
    assert ok3 is True


def test_recover_interrupted(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = store.create_node_run(run["id"], "build")
    store.start_node(nr["id"])

    stats = store.recover_interrupted()
    assert stats["failed_nodes"] == 1
    assert store.get_node_run(nr["id"])["status"] == NodeStatus.FAILED.value


def test_artifact_sha_and_listing(store: Store) -> None:
    run = store.create_run("wfdemo", 1, {})
    aid = store.add_artifact(run["id"], None, "build.log", "a/b.log", "deadbeef", 123)
    art = store.get_artifact(aid)
    assert art["sha256"] == "deadbeef"
    assert len(store.list_artifacts(run["id"])) == 1


def test_idempotency_key_stable() -> None:
    k1 = make_idempotency_key("run1", "build", 0, 0)
    k2 = make_idempotency_key("run1", "build", 0, 0)
    k3 = make_idempotency_key("run1", "build", 1, 0)
    assert k1 == k2
    assert k1 != k3


# ---------------------------------------------------------------- expr


def test_expr_basic() -> None:
    scope = {"nodes": {"analysis": {"output": {"needs_repro": True, "confidence": 0.8}}}}
    assert evaluate("nodes.analysis.output.needs_repro == true", scope) is True
    assert evaluate("nodes.analysis.output.confidence > 0.5", scope) is True
    assert evaluate("not (nodes.analysis.output.confidence > 0.9)", scope) is True


def test_expr_rejects_unknown_root() -> None:
    with pytest.raises(ExprError):
        evaluate("__import__('os').system('ls')", {})
    with pytest.raises(ExprError):
        evaluate("foo.bar == 1", {})


def test_expr_missing_path_yields_none() -> None:
    assert evaluate("nodes.nope.output.x == null", {"nodes": {}}) is True


def test_interpolate_whole_string_keeps_type() -> None:
    scope = {"inputs": {"ports": [1, 2, 3], "n": 5}}
    assert interpolate("{{ inputs.ports }}", scope) == [1, 2, 3]
    assert interpolate("{{ inputs.n }}", scope) == 5


def test_interpolate_inline_string() -> None:
    scope = {"nodes": {"git": {"output": {"path": "/repo/wt"}}}}
    out = interpolate("cd {{ nodes.git.output.path }} && make", scope)
    assert out == "cd /repo/wt && make"


def test_interpolate_recursive() -> None:
    scope = {"inputs": {"host": "192.0.2.1"}}
    out = interpolate({"a": ["{{ inputs.host }}"], "b": {"c": "ping {{ inputs.host }}"}}, scope)
    assert out == {"a": ["192.0.2.1"], "b": {"c": "ping 192.0.2.1"}}


# ---------------------------------------------------------------- loader


MINIMAL_YAML = """
id: bugfix_demo
version: 1
nodes:
  receive:
    type: noop
  analyze:
    type: agent
    task: analyze_bug
    loops: null
  build:
    type: capability
    capability: build.run
order: [receive, analyze, build]
defaults:
  node_timeout_sec: 1800
"""


def test_load_minimal() -> None:
    wf = load_workflow_def_text(MINIMAL_YAML)
    assert wf.id == "bugfix_demo"
    assert wf.node_order == ["receive", "analyze", "build"]
    assert wf.nodes["build"].capability == "build.run"
    assert wf.defaults["node_timeout_sec"] == 1800
    assert len(wf.yaml_sha256) == 64


def test_load_rejects_unknown_capability_node_without_capability() -> None:
    bad = """
id: x
version: 1
nodes:
  a:
    type: capability
"""
    with pytest.raises(DefinitionError, match="必须指定 capability"):
        load_workflow_def_text(bad)


def test_load_rejects_order_mismatch() -> None:
    bad = """
id: x
version: 1
nodes:
  a: {type: noop}
  b: {type: noop}
order: [a]
"""
    with pytest.raises(DefinitionError, match="未出现在 order"):
        load_workflow_def_text(bad)


def test_load_loop_and_gate() -> None:
    y = """
id: x
version: 1
nodes:
  analyze:
    type: agent
    task: analyze_bug
    loop: analysis_repro
  reproduce:
    type: capability
    capability: repro.run
    loop: analysis_repro
  validate:
    type: gate
    gate: fix_validation
loops:
  analysis_repro:
    entry: analyze
    max_rounds: 3
    on_exhausted: pause_for_human
gates:
  fix_validation:
    required: true
    accept_when: ["nodes.validation.output.verdict == 'pass'"]
    required_evidence_types: [log, test_report]
"""
    wf = load_workflow_def_text(y)
    assert wf.loops["analysis_repro"].max_rounds == 3
    assert wf.gates["fix_validation"].required is True
    assert "log" in wf.gates["fix_validation"].required_evidence_types


def test_load_rejects_loop_with_unknown_entry() -> None:
    bad = """
id: x
version: 1
nodes:
  a: {type: noop}
loops:
  L: {entry: nope, max_rounds: 3}
"""
    with pytest.raises(DefinitionError, match="不是已知节点"):
        load_workflow_def_text(bad)
