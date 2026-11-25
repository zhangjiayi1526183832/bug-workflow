"""引擎层设备独占（设计 §1.8）测试。

store 层的 `acquire_device` 早有单测（`tests/unit/test_foundation.py`），
但引擎从不调用它——也就是说「两个 bug 同时上同一台交换机」根本不会互斥。
本文件锁住引擎侧的四个行为：

1. 节点声明 `device` 时，执行期间必须持有锁，执行完必须还回去；
2. 锁被别的 run 占住且 `wait_sec=0` 时，节点以 `DEVICE_BUSY` 失败，不重试；
3. 配了 `wait_sec` 就轮询，等到对方释放后继续执行；
4. run 进入 FAILED 时强制释放该 run 的所有设备锁（设计 §1.8 规则 3）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import DeviceLease, Engine
from bugfix.engine.loader import load_workflow_def_text


class _DeviceProbe:
    """能力桩：记录执行时 device_lock 表里的内容，供断言「执行期间持锁」。"""

    def __init__(self, name: str = "t.device") -> None:
        self.name = name
        self.calls: list[tuple[str, int]] = []
        self.locks_seen: list[list[str]] = []
        self.store: Store | None = None
        self.fail_with: str | None = None

    def _snapshot(self) -> list[str]:
        assert self.store is not None
        with self.store.read() as cur:
            cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
            return [r["device_id"] for r in cur.fetchall()]

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.calls.append((ctx.node_key, ctx.iteration))
        self.locks_seen.append(self._snapshot())
        if self.fail_with:
            return CapabilityResult.failure("BOOM", self.fail_with, retryable=False)
        return CapabilityResult(ok=True, summary="ok", outputs={})


YAML = """
id: device_lock
version: 1
order: [work]
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.device
    params:
      device: "SW1"
      wait_sec: 0
"""

YAML_WAIT = """
id: device_lock_wait
version: 1
order: [work]
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.device
    params:
      device: "SW1"
      wait_sec: 30
"""

YAML_FAIL = """
id: device_lock_fail
version: 1
order: [work]
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.device
    on_exhausted: fail
    params:
      device: "SW1"
"""

YAML_NO_DEVICE = """
id: no_device
version: 1
order: [work]
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.device
"""


@pytest.fixture()
def cap() -> _DeviceProbe:
    probe = _DeviceProbe()
    registry.register(probe)
    return probe


@pytest.fixture()
def make_env(tmp_path: Path, cap: _DeviceProbe):
    """构造 (store, engine, run_id)，store 交给探针以便查询锁表。"""
    stores: list[Store] = []

    def _build(yaml_text: str, *, sleep_fn=None, run_id_suffix: str = "") -> tuple:
        store = Store(tmp_path / f"db{run_id_suffix}.sqlite3")
        store.init_schema()
        cap.store = store
        stores.append(store)
        wf = load_workflow_def_text(yaml_text, source="<test>")
        root = tmp_path / "artifacts"
        root.mkdir(exist_ok=True)
        eng = Engine(store, wf, root, sleep_fn=sleep_fn or (lambda s: None))
        run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
        run_id = run["id"]
        store.set_run_status(run_id, RunStatus.RUNNING)
        return store, eng, run_id, wf

    yield _build
    for s in stores:
        s.close()


def _locks(store: Store) -> list[str]:
    with store.read() as cur:
        cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
        return [r["device_id"] for r in cur.fetchall()]


# ---------------------------------------------------------------- 1. 持锁/还锁


def test_capability_holds_lock_during_run_and_releases_after(make_env, cap):
    store, eng, run_id, _wf = make_env(YAML)

    eng.start(run_id)

    # 执行期间能力看到的锁表必须有 SW1（说明锁是在能力运行前拿到的）
    assert cap.locks_seen == [["SW1"]], cap.locks_seen
    assert _locks(store) == [], "节点执行完必须还锁"
    assert store.get_run(run_id)["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_node_without_device_never_touches_lock(make_env, cap):
    store, eng, run_id, _wf = make_env(YAML_NO_DEVICE)

    eng.start(run_id)

    assert cap.locks_seen == [[]], "未声明 device 的节点不应拿锁"
    assert _locks(store) == []


# ---------------------------------------------------------------- 2. DEVICE_BUSY


def test_device_busy_fails_node_without_retry(make_env, cap):
    store, eng, run_id, _wf = make_env(YAML)
    # 另一个 run 先占住 SW1
    assert store.acquire_device("SW1", "run_other", "nr_other", 600) is True

    eng.start(run_id)

    run = store.get_run(run_id)
    assert run["status"] == RunStatus.WAITING_FOR_HUMAN.value, run["status"]
    assert cap.calls == [], "拿不到设备时不该执行能力"

    node = [n for n in store.list_node_runs(run_id) if n["node_key"] == "work"][-1]
    assert node["status"] == "FAILED", node["status"]
    assert node["error"]["code"] == "DEVICE_BUSY", node["error"]
    assert "SW1" in node["error"]["message"]

    actions = store.list_human_actions(run_id)
    assert [a["action"] for a in actions] == ["node_failed"]
    # 失败的那个 run 不该把别人的锁删掉
    assert _locks(store) == ["SW1"]


# ---------------------------------------------------------------- 3. wait_sec


def test_wait_sec_polls_until_lock_released(make_env, cap):
    waits: list[float] = []
    holder: list[Store] = []

    def sleep_fn(seconds: float) -> None:
        waits.append(seconds)
        # 第一次等待时对方释放设备，模拟「等到了」
        holder[0].release_device("SW1", "run_other")

    store, eng, run_id, _wf = make_env(YAML_WAIT, sleep_fn=sleep_fn)
    holder.append(store)
    # 另一个 run 先占住 SW1
    assert store.acquire_device("SW1", "run_other", "nr_other", 600) is True

    eng.start(run_id)

    assert waits, "wait_sec>0 时必须轮询"
    assert cap.calls == [("work", 0)], cap.calls
    assert _locks(store) == []
    assert store.get_run(run_id)["status"] == RunStatus.WAITING_FOR_REVIEW.value


# ---------------------------------------------------------------- 4. FAILED 释放


def test_run_failure_releases_device_locks(make_env, cap):
    store, eng, run_id, _wf = make_env(YAML_FAIL)
    cap.fail_with = "构建炸了"

    # 先让引擎在能力失败前就持锁：能力失败路径本身也会释放，
    # 这里额外验证 _fail 兜底（模拟门禁/表达式等不经过 finally 的路径）。
    store.acquire_device("SW1", run_id, "nr_stale", 600)

    eng.start(run_id)

    assert store.get_run(run_id)["status"] == RunStatus.FAILED.value
    assert _locks(store) == [], "run 进入 FAILED 必须强制释放全部设备锁"


# ---------------------------------------------------------------- 5. 心跳


class _FakeStop:
    """让心跳循环跑固定次数后退出，避免测试里真等 ttl/3 秒。"""

    def __init__(self, allow: int) -> None:
        self.allow = allow
        self.calls = 0

    def wait(self, _timeout: float) -> bool:
        self.calls += 1
        return self.calls > self.allow

    def set(self) -> None:  # pragma: no cover - release() 走真实路径
        self.calls = 10 ** 6


def test_heartbeat_renews_expiry(tmp_path: Path):
    store = Store(tmp_path / "hb.sqlite3")
    store.init_schema()
    try:
        assert store.acquire_device("SW1", "run_a", "nr_a", 600) is True
        lease = DeviceLease(store, "SW1", "run_a", "nr_a", 600, lambda lv, m: None)
        lease._stop = _FakeStop(allow=2)  # type: ignore[assignment]

        with store.read() as cur:
            cur.execute("SELECT expires_at FROM device_lock")
            before = cur.fetchone()["expires_at"]

        lease._heartbeat()

        with store.read() as cur:
            cur.execute("SELECT expires_at FROM device_lock")
            after = cur.fetchone()["expires_at"]

        assert lease.lost is False
        assert lease._stop.calls == 3, "两次续租后第三次 wait 返回 True 退出"
        assert after >= before, (before, after)
        assert store.renew_device("SW1", "run_a", 600) is True, "锁应仍在 run_a 名下"
    finally:
        store.close()


def test_release_is_idempotent(make_env):
    store, _eng, run_id, _wf = make_env(YAML)
    assert store.acquire_device("SW1", run_id, "nr_x", 600) is True

    lease = DeviceLease(store, "SW1", run_id, "nr_x", 600, lambda lv, m: None)
    lease.release()
    lease.release()

    assert _locks(store) == []
