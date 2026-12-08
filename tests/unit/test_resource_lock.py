"""资源锁（编译目录独占，设计 V2 §4.4）测试。

设备锁管的是「同一台交换机不能被两个 run 同时下发配置」；这里管的是另一类
独占资源：``<arch>/pica8/build``。两个 run 同时往它里面写 ``.o`` 会互相踩，
而且 ``build.sh`` 一上来就 ``rm -rf artifacts``——后起的会把先起的产物删掉，
最后谁的镜像算数说不清。

要点：
1. 锁 id 必须带 arch 与目录（``build-dir:{arch}:{path}``），不同架构要能并行；
2. arch 从 ``prepare_repo`` 的输出取，不能靠节点参数再填一遍（填错就两把锁变一把）；
3. 后台节点在**提交前**抢锁，锁要活到编译结束——续租与释放都归回探链路，
   因为引擎对象每个操作都重建，进程内的心跳线程靠不住；
4. 提交失败要立刻把锁还回去，否则目录被一个没起来的任务永久占住。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import DefinitionError, load_workflow_def, load_workflow_def_text

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_YAML = REPO_ROOT / "definitions" / "bug_fix.yaml"

LOCK_YAML = """
id: res_lock
version: 1
defaults:
  backoff_sec: [0, 0]
  external_poll_initial_sec: 0
  external_poll_max_sec: 0
targets:
  local: {kind: local}
nodes:
  work:
    type: capability
    capability: t.res
    params:
      workdir: "/repo/build-a"
      resource_lock: build-dir
order: [work]
"""

BG_YAML = """
id: res_lock_bg
version: 1
defaults:
  backoff_sec: [0, 0]
  external_poll_initial_sec: 0
  external_poll_max_sec: 0
targets:
  local: {kind: local}
nodes:
  build:
    type: capability
    capability: t.res_bg
    background: true
    params:
      workdir: "/repo/build-a"
      resource_lock: build-dir
order: [build]
"""

HANDLE = {
    "log_path": "$HOME/bugfix-logs/build.log",
    "exit_path": "$HOME/bugfix-logs/build.exit",
    "pid_path": "$HOME/bugfix-logs/build.pid",
    "workdir": "/repo/build-a",
    "commands": ["bash ./build.sh s5860"],
}


class _Probe:
    """同步桩：记录执行时锁表内容。"""

    name = "t.res"

    def __init__(self) -> None:
        self.store: Store | None = None
        self.locks_seen: list[list[str]] = []
        self.result = CapabilityResult(ok=True, summary="ok", outputs={})

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        assert self.store is not None
        with self.store.read() as cur:
            cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
            self.locks_seen.append([r["device_id"] for r in cur.fetchall()])
        return self.result


class _BgProbe:
    name = "t.res_bg"

    def __init__(self) -> None:
        self.store: Store | None = None
        self.submits = 0
        self.polls = 0
        self.pending = True
        self.locks_at_submit: list[list[str]] = []
        self.locks_at_poll: list[list[str]] = []

    def _locks(self) -> list[str]:
        assert self.store is not None
        with self.store.read() as cur:
            cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
            return [r["device_id"] for r in cur.fetchall()]

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        action = params.get("action")
        if action == "submit":
            self.submits += 1
            self.locks_at_submit.append(self._locks())
            return CapabilityResult(
                ok=True,
                summary="已提交后台",
                outputs={"status": "submitted", "handle": dict(HANDLE)},
            )
        if action == "collect":
            self.polls += 1
            self.locks_at_poll.append(self._locks())
            if self.pending:
                return CapabilityResult(ok=True, summary="还在跑", outputs={"status": "pending"})
            return CapabilityResult(
                ok=True, summary="编完了", outputs={"status": "success"}, exit_code=0
            )
        if action == "stop":
            return CapabilityResult(ok=True, summary="已停止", outputs={"stopped": True})
        raise AssertionError(f"非预期 action={action!r}")


@pytest.fixture()
def probe() -> _Probe:
    p = _Probe()
    registry.register(p)
    return p


@pytest.fixture()
def bg_probe() -> _BgProbe:
    p = _BgProbe()
    registry.register(p)
    return p


def _env(tmp_path: Path, yaml_text: str, *, arch: str | None = "arm", sleep_fn=None):
    store = Store(tmp_path / "db.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    root = tmp_path / "artifacts"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=sleep_fn or (lambda s: None))
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    ctx = dict(run["context"] or {})
    ctx["prepare_repo"] = {"output": {"arch": arch} if arch else {}}
    store.update_run_context(run["id"], context=ctx)
    store.set_run_status(run["id"], RunStatus.RUNNING)
    return store, eng, run["id"]


def _locks(store: Store) -> list[str]:
    with store.read() as cur:
        cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
        return [r["device_id"] for r in cur.fetchall()]


# ---------------------------------------------------------------- 同步节点


def test_sync_node_holds_build_dir_lock_during_run(tmp_path: Path, probe: _Probe) -> None:
    store, eng, run_id = _env(tmp_path, LOCK_YAML)
    probe.store = store

    eng.start(run_id)

    assert probe.locks_seen == [["build-dir:arm:/repo/build-a"]], probe.locks_seen
    assert _locks(store) == [], "节点结束后必须还锁"


def test_build_dir_lock_id_carries_arch_so_architectures_run_in_parallel(
    tmp_path: Path, probe: _Probe
) -> None:
    """不同架构是不同目录，锁 id 必须不同——否则四个 arch 会排成一队。"""
    store, eng, run_id = _env(tmp_path, LOCK_YAML, arch="mips")
    probe.store = store
    # 别的架构那份目录正被占着，与我无关
    assert store.acquire_device("build-dir:arm:/repo/build-a", "run_other", "nr_other", 600)

    eng.start(run_id)

    assert probe.locks_seen == [["build-dir:arm:/repo/build-a", "build-dir:mips:/repo/build-a"]]
    assert store.get_run(run_id)["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_same_build_dir_is_mutually_exclusive(tmp_path: Path, probe: _Probe) -> None:
    store, eng, run_id = _env(tmp_path, LOCK_YAML)
    probe.store = store
    assert store.acquire_device("build-dir:arm:/repo/build-a", "run_other", "nr_other", 600)

    eng.start(run_id)

    assert probe.locks_seen == [], "拿不到编译目录时不该执行能力"
    node = [n for n in store.list_node_runs(run_id) if n["node_key"] == "work"][-1]
    assert node["status"] == NodeStatus.FAILED.value
    assert node["error"]["code"] == "DEVICE_BUSY", node["error"]
    assert "build-dir:arm:/repo/build-a" in node["error"]["message"]
    assert "run_other" in node["error"]["message"], "失败信息要说清是谁占着"
    # 别人的锁不能被我们删掉
    assert _locks(store) == ["build-dir:arm:/repo/build-a"]


def test_unknown_resource_lock_kind_is_rejected(tmp_path: Path) -> None:
    """写了不认识的 resource_lock 不能静默放过——那等于以为有锁其实没有。"""
    bad = LOCK_YAML.replace("resource_lock: build-dir", "resource_lock: gpu")
    store, eng, run_id = _env(tmp_path, bad)

    eng.start(run_id)

    node = [n for n in store.list_node_runs(run_id) if n["node_key"] == "work"][-1]
    assert node["status"] == NodeStatus.FAILED.value
    assert node["error"]["code"] == "BAD_RESOURCE_LOCK", node["error"]


def test_resource_lock_without_workdir_is_rejected(tmp_path: Path) -> None:
    bad = LOCK_YAML.replace('      workdir: "/repo/build-a"\n', "")
    store, eng, run_id = _env(tmp_path, bad)

    eng.start(run_id)

    node = [n for n in store.list_node_runs(run_id) if n["node_key"] == "work"][-1]
    assert node["status"] == NodeStatus.FAILED.value
    assert node["error"]["code"] == "BAD_RESOURCE_LOCK", node["error"]
    assert "workdir" in node["error"]["message"]


# ---------------------------------------------------------------- 后台节点


def test_background_node_takes_the_lock_before_submitting(tmp_path: Path, bg_probe: _BgProbe) -> None:
    store, eng, run_id = _env(tmp_path, BG_YAML, sleep_fn=lambda s: None)
    bg_probe.store = store

    outcome = eng.start(run_id)

    assert outcome.status == RunStatus.WAITING_FOR_EXTERNAL.value
    assert bg_probe.submits == 1
    # 提交那一下锁已经在了：先起编译再发现目录被占，两个 build.sh 已经在动手
    assert bg_probe.locks_at_submit == [["build-dir:arm:/repo/build-a"]]
    row = store.get_node_run(outcome.waiting_task_id)
    assert row["external"]["lock_id"] == "build-dir:arm:/repo/build-a", (
        "锁 id 必须落进句柄，否则重启/回探那条链路不知道续哪把锁"
    )


def test_background_lock_is_renewed_on_every_poll_and_released_at_the_end(
    tmp_path: Path, bg_probe: _BgProbe
) -> None:
    store, eng, run_id = _env(tmp_path, BG_YAML)
    bg_probe.store = store
    outcome = eng.start(run_id)
    nr_id = outcome.waiting_task_id

    # 回探期间锁必须一直活着，且被续租（ttl 从 1800 往后推）
    with store.read() as cur:
        cur.execute("SELECT expires_at FROM device_lock WHERE device_id LIKE 'build-dir:%'")
        first = [r["expires_at"] for r in cur.fetchall()]
    assert first, "提交后锁必须还在"
    store.acquire_device("build-dir:arm:/repo/build-a", run_id, nr_id, 1)  # 故意压短
    eng.poll_external(run_id)
    with store.read() as cur:
        cur.execute("SELECT expires_at FROM device_lock WHERE device_id LIKE 'build-dir:%'")
        renewed = [r["expires_at"] for r in cur.fetchall()]
    assert renewed and renewed[0] > "2025", f"回探没续租: {renewed}"

    bg_probe.pending = False
    eng.poll_external(run_id)

    assert _locks(store) == [], "编译结束必须还锁，否则目录被永久占住"