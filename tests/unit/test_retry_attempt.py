"""人工 retry 重入节点时 attempt 必须单调递增（ISSUE-RETRY-ATTEMPT-1）。

真实事故（run_37d58bbb9c544605，bug 21746）：同一节点先有一个成功记录，又有
一个被人工 retry 置成 ``SKIPPED`` 的失败记录。旧实现按「非 SUCCEEDED 的记录
条数」算 attempt，于是数出 1，又去建 attempt=1 的记录，撞

    UNIQUE constraint failed: node_run.run_id, node_run.node_key,
                              node_run.iteration, node_run.attempt

``Runtime.tick()`` 对异常只记日志、下一轮继续重试，于是 run 永久停在 RUNNING，
日志每 5 秒刷同一条栈，界面上只看到「运行中」，用户既等不到结果也看不到错。

两种形状会让「数条数」数错，本文件分别锁住：

* 记录全 SUCCEEDED（循环体再次进入同一节点）：``existing`` 被过滤成空，
  ``len=0`` ⇒ 又建 attempt=0，与既有 att0 撞；
* 有 SKIPPED 但编号不连续（并发 attempt + 人工 retry）：``len`` 小于最大值，
  建出来的号已经用过。

修复后的规则是「已有记录的最大 attempt + 1」，两种情况都自然成立。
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


class _Probe:
    """能力桩：只记「被跑过几次」。"""

    def __init__(self) -> None:
        self.name = "t.attempt"
        self.calls: list[str] = []

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.calls.append(ctx.node_run_id)
        return CapabilityResult(ok=True, summary="ok", outputs={})


YAML = """
id: attempt_growth
version: 1
order: [work]
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.attempt
"""


@pytest.fixture()
def cap() -> _Probe:
    probe = _Probe()
    registry.register(probe)
    return probe


@pytest.fixture()
def env(tmp_path: Path):
    """返回 (store, engine, run_id)，run 已置 RUNNING、指针在起点。"""
    stores: list[Store] = []

    def _build() -> tuple[Store, Engine, str]:
        store = Store(tmp_path / "db.sqlite3")
        store.init_schema()
        stores.append(store)
        wf = load_workflow_def_text(YAML, source="<test>")
        eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda s: None)
        run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
        store.set_run_status(run["id"], RunStatus.RUNNING)
        return store, eng, run["id"]

    yield _build
    for s in stores:
        s.close()


def _attempts(store: Store, run_id: str) -> list[int]:
    return [int(r["attempt"]) for r in store.find_node_run(run_id, "work", 0)]


def _seed(store: Store, run_id: str, attempt: int, status: str) -> str:
    nr = store.create_node_run(run_id, "work", 0, attempt, {"seed": True})
    store.start_node(nr["id"])
    if status == NodeStatus.SUCCEEDED.value:
        store.finish_node(nr["id"], NodeStatus.SUCCEEDED, output={"ok": True})
    else:
        store.finish_node(
            nr["id"], NodeStatus.FAILED, error={"code": "BOOM", "message": "?"}
        )
    return nr["id"]


def test_reentry_after_succeeded_plus_skipped_does_not_collide(env, cap: _Probe) -> None:
    """att0 SUCCEEDED + att1 SKIPPED（事故现场）时重入必须拿到 attempt=2。"""
    store, eng, run_id = env()
    _seed(store, run_id, 0, NodeStatus.SUCCEEDED.value)
    _seed(store, run_id, 1, NodeStatus.FAILED.value)
    store.reset_failed_node_run(run_id, reason="人工重试")
    assert store.find_node_run(run_id, "work", 0)[1]["status"] == NodeStatus.SKIPPED.value

    eng.advance(run_id)  # 旧实现：sqlite3.IntegrityError: UNIQUE ...

    assert _attempts(store, run_id) == [0, 1, 2]
    assert len(cap.calls) == 1


def test_reentry_after_only_succeeded_history_does_not_collide(env, cap: _Probe) -> None:
    """只有 SUCCEEDED 历史（循环体再次进入）时也不能复用 att0。

    这条针对旧实现的另一条错路：``existing`` 只排掉 SUCCEEDED ⇒ 列表为空
    ⇒ ``len=0`` ⇒ 建 attempt=0 ⇒ 与既有 att0 撞。修复后是 max+1=1。
    """
    store, eng, run_id = env()
    _seed(store, run_id, 0, NodeStatus.SUCCEEDED.value)

    eng.advance(run_id)

    assert _attempts(store, run_id) == [0, 1]


def test_first_execution_still_starts_at_zero(env, cap: _Probe) -> None:
    """没有历史记录时 attempt 必须还是 0（修复不能把首跑挤到 1）。"""
    store, eng, run_id = env()
    eng.advance(run_id)
    assert _attempts(store, run_id) == [0]


def test_attempt_follows_the_maximum_not_a_sparse_count(env, cap: _Probe) -> None:
    """编号稀疏时也必须取最大值+1（条数会小于最大值，撞已用过的号）。

    现场：att0 成功、att1 与 att2 先后失败，人工 retry 只把最近一条
    （att2）置成 SKIPPED。此时「非 SUCCEEDED 的条数」是 2，而 2 号已经被
    占着 —— 旧实现建 attempt=2 必撞 UNIQUE。修复后取 max+1=3。
    """
    store, eng, run_id = env()
    _seed(store, run_id, 0, NodeStatus.SUCCEEDED.value)
    _seed(store, run_id, 1, NodeStatus.FAILED.value)
    _seed(store, run_id, 2, NodeStatus.FAILED.value)
    store.reset_failed_node_run(run_id, reason="人工重试")

    eng.advance(run_id)

    assert _attempts(store, run_id) == [0, 1, 2, 3]
