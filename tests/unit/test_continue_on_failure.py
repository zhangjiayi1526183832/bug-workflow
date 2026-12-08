"""on_exhausted=continue：节点彻底失败后按线性顺序放行，不拦整条 run。

场景（用户 m01529 第 9 条）：部署完要先抓一份设备基线进报告。抓不到是遗憾
不是缺陷——为它卡住整条链，代价远大于收益。所以该节点声明
``on_exhausted: continue``。

三条必须同时成立，否则「继续」会变成另一个坑：

1. 节点状态仍是 FAILED。报告要能区分「取不到」与「取到了但为空」，
   把失败改写成 SKIPPED 正好把这两件事混成一件。
2. 指针按**线性顺序**前进（``_set_current``），不走 ``_advance_pc``：
   该节点若落在循环体末尾，伪造成「循环体走完」会回跳入口。
3. 后台节点（``background: true``）失败后同样的放行要能生效，否则
   ``_poll_external`` 会因为「current_node 没变」反复重投同一个任务。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text
from bugfix.runtime import Runtime


class _Boom:
    """能力桩：被调用就失败，并记录调用次数。"""

    def __init__(self) -> None:
        self.name = "t.boom"
        self.calls: list[str] = []

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.calls.append(ctx.node_key)
        return CapabilityResult.failure("NO_DEVICE", "连不上设备", retryable=False)


class _Ok:
    def __init__(self) -> None:
        self.name = "t.ok"
        self.calls: list[str] = []

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.calls.append(ctx.node_key)
        return CapabilityResult(ok=True, summary="ok", outputs={"done": True})


YAML = """
id: continue_flow
version: 1
order: [before, grab, after]
targets:
  local: {kind: local}
nodes:
  before:
    type: capability
    capability: t.ok
  grab:
    type: capability
    capability: t.boom
    max_attempts: 1
    on_exhausted: continue
  after:
    type: capability
    capability: t.ok
"""


@pytest.fixture()
def env(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML, source="<test>")
    root = tmp_path / "artifacts"
    root.mkdir()
    boom = _Boom()
    ok = _Ok()
    registry.register(boom)
    registry.register(ok)
    eng = Engine(store, wf, root, sleep_fn=lambda s: None)
    yield store, wf, eng, boom, ok
    store.close()


def _start(store, wf, eng) -> str:
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1"})
    run_id = run["id"]
    store.set_run_status(run_id, RunStatus.RUNNING)
    eng.start(run_id)
    return run_id


def _rows(store, run_id, key):
    return [r for r in store.list_node_runs(run_id) if r["node_key"] == key]


def test_failed_node_does_not_stop_the_run(env):
    store, wf, eng, boom, ok = env
    run_id = _start(store, wf, eng)

    run = store.get_run(run_id)
    assert run["status"] == RunStatus.WAITING_FOR_REVIEW.value, run["status"]
    assert run["current_node"] == "after", run["current_node"]
    assert ("grab" in boom.calls) and ("after" in ok.calls)


def test_failed_node_keeps_failed_status(env):
    """不能为了「继续」把失败改写成 SKIPPED——报告要靠它区分两种空值。"""
    store, wf, eng, boom, ok = env
    run_id = _start(store, wf, eng)

    rows = _rows(store, run_id, "grab")
    assert [r["status"] for r in rows] == [NodeStatus.FAILED.value], rows
    assert not [
        r for r in store.list_node_runs(run_id) if r["status"] == NodeStatus.SKIPPED.value
    ]


def test_continue_is_recorded_as_an_event(env):
    """放行要留痕，否则事后看日志只会以为「这个节点没跑过」。"""
    store, wf, eng, boom, ok = env
    run_id = _start(store, wf, eng)

    events, _ = store.list_events(run_id, limit=2000)
    assert any(e["type"] == "node.continued_on_failure" for e in events), [
        e["type"] for e in events
    ]


def test_when_false_still_skips_without_calling(env, tmp_path: Path):
    """``continue`` 不能顺手绕过 ``when``：条件为假时仍然不调用能力。"""
    store = Store(tmp_path / "db2.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(
        YAML.replace("    on_exhausted: continue\n", "    on_exhausted: continue\n    when: \"inputs.want == true\"\n"),
        source="<test>",
    )
    root = tmp_path / "artifacts2"
    root.mkdir()
    boom = _Boom()
    ok = _Ok()
    registry.register(boom)
    registry.register(ok)
    eng = Engine(store, wf, root, sleep_fn=lambda s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1"})
    run_id = run["id"]
    store.set_run_status(run_id, RunStatus.RUNNING)
    eng.start(run_id)
    try:
        assert "grab" not in boom.calls
        rows = _rows(store, run_id, "grab")
        assert [r["status"] for r in rows] == [NodeStatus.SKIPPED.value], rows
    finally:
        store.close()


# --------------------------------------------------------------------------
# 后台节点 + continue
# --------------------------------------------------------------------------

BG_YAML = """
id: bg_continue
version: 1
order: [slow, after]
targets:
  local: {kind: local}
nodes:
  slow:
    type: capability
    capability: t.bg_fail
    background: true
    max_attempts: 2
    on_exhausted: continue
  after:
    type: capability
    capability: t.ok
"""

BG_HANDLE = {
    "log_path": "$HOME/l/b.log",
    "exit_path": "$HOME/l/b.exit",
    "pid_path": "$HOME/l/b.pid",
    "workdir": "/wt",
    "commands": ["bash ./build.sh"],
}


class _BgFail:
    """后台任务桩：submit 成功，collect 一律报不可重试的失败。"""

    name = "t.bg_fail"

    def __init__(self) -> None:
        self.submits = 0
        self.polls = 0

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        action = params.get("action")
        if action == "submit":
            self.submits += 1
            return CapabilityResult(
                ok=True, summary="已提交", outputs={"status": "submitted", "handle": dict(BG_HANDLE)}
            )
        if action == "collect":
            self.polls += 1
            return CapabilityResult.failure("BROKEN", "后台任务挂了", retryable=False)
        raise AssertionError(f"非后台路径不该被调用: action={action!r}")


def test_background_failure_does_not_resubmit_forever(tmp_path: Path):
    """后台节点失败放行后不能回头再提一份——那是同一个任务写两遍。

    旧行为：``_on_failure`` 返回 None 只在「可重试」时才被当成「继续」，
    于是 continue 的分支会让下面继续走「新建 attempt 重投」，直到撞上限。
    """
    bg = _BgFail()
    registry.register(bg)
    registry.register(_Ok())
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "bg.yaml").write_text(BG_YAML, encoding="utf-8")
    rt = Runtime(
        db_path=tmp_path / "bg.db",
        definitions_dir=defs,
        artifact_root=tmp_path / "arts",
        targets_overlay={},
    )
    try:
        run = rt.create_run({}, def_id="bg_continue")
        rt.start_run(run["id"])
        rt.tick()

        view = rt.get_run(run["id"])
        assert view["status"] == RunStatus.WAITING_FOR_REVIEW.value, view["status"]
        assert view["node_runs"][-1]["node_key"] == "after"
        assert bg.submits == 1, f"放行后不该再提交，实际提交 {bg.submits} 次"
        rows = [r for r in view["node_runs"] if r["node_key"] == "slow"]
        assert [r["status"] for r in rows] == [NodeStatus.FAILED.value], rows
    finally:
        rt.close()
