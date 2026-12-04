"""取消要真停掉后台编译，收结果要确认产物是这次生成的。

两个事故现场：
  1. ``cancel_run`` 只把 run 标成 CANCELLED，编译还在容器里写 ``build/``，
     下一轮又踩着非空目录（ISSUE-ORPHAN-EXEC-1）；
  2. 编译 exit 0 但产物是上一轮留下的旧镜像，门禁只看退出码与日志，
     旧固件一路流到部署（ISSUE-BUILD-LONG-TASK-1）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from bugfix.capabilities import _bgjob
from bugfix.capabilities.build import BuildRunCapability, _stale_artifacts
from bugfix.contracts import CapabilityContext, CapabilityResult, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text

T = "%Y-%m-%dT%H:%M:%SZ"


def _res(command: str, exit_code: int = 0, stdout: str = ""):
    class _R:
        pass

    r = _R()
    r.command = command
    r.exit_code = exit_code
    r.stdout = stdout
    r.stderr = ""
    r.duration_ms = 1
    r.timed_out = False
    r.truncated = False
    r.ok = exit_code == 0
    r.combined = stdout
    r.tail = lambda n=3000: stdout[-n:]
    r.to_dict = lambda: {}
    return r


class _Runner:
    def __init__(self, *, artifacts: list[tuple[str, int]] | None = None) -> None:
        self.commands: list[str] = []
        self.artifacts = artifacts or []

    def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
        self.commands.append(command)
        if "kill -TERM" in command:
            return _res(command, 0, _bgjob._TERMED_MARK + "\n")
        if "compgen -G" in command:
            lines = "".join(
                f"@@ART@@{path}\t42\tabc\t{mtime}\n" for path, mtime in self.artifacts
            )
            return _res(command, 0, lines)
        if "tail -c" in command:
            return _res(command, 0, "build ok\n")
        if "__bugfix_job_done__" in command or "__bugfix_job_alive__" in command:
            return _res(command, 0, _bgjob._DONE_MARK + "\n0\n")
        return _res(command, 0, "")


def _ctx(tmp_path) -> CapabilityContext:
    return CapabilityContext(
        run_id="run_x",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
    )


HANDLE = {
    "log_path": "/home/u/bugfix-logs/b.log",
    "exit_path": "/home/u/bugfix-logs/b.exit",
    "pid_path": "/home/u/bugfix-logs/b.pid",
    "workdir": "/wt",
    "commands": ["bash ./build.sh s5860"],
    "artifact_globs": ["build/*.bin"],
    "timeout_sec": 60,
}


def _ago(sec: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=sec)).timestamp()


# ------------------------------------------------------------------ 终止


def test_stop_action_terminates_the_remote_job(tmp_path):
    runner = _Runner()
    result = BuildRunCapability().run(
        _ctx(tmp_path), {"action": "stop", "handle": HANDLE, "__runner__": runner}
    )

    assert result.ok is True, "停不掉也不该把已经取消的 run 再判一次失败"
    assert result.outputs["stopped"] is True
    assert any("kill -TERM" in c for c in runner.commands)


def test_stop_without_a_pid_path_is_a_clear_error(tmp_path):
    result = BuildRunCapability().run(
        _ctx(tmp_path),
        {"action": "stop", "handle": {"log_path": "l"}, "__runner__": _Runner()},
    )
    assert result.ok is False
    assert result.error.code == "BG_HANDLE_MISSING"


# ------------------------------------------------------------------ 产物时效


def test_stale_detects_artifacts_older_than_the_job():
    started = datetime.now(timezone.utc).strftime(T)
    stale = _stale_artifacts(
        [{"name": "old.bin", "mtime": _ago(7200)}, {"name": "new.bin", "mtime": _ago(5)}],
        started,
    )
    assert [a["name"] for a in stale] == ["old.bin"]


def test_stale_allows_a_minute_of_clock_skew():
    """目标机与平台时钟差几秒是常态，卡太死会天天误报。"""
    started = datetime.now(timezone.utc).strftime(T)
    assert _stale_artifacts([{"name": "x", "mtime": _ago(30)}], started) == []


def test_stale_skips_entries_it_cannot_judge():
    started = datetime.now(timezone.utc).strftime(T)
    entries = [{"name": "no-mtime"}, {"name": "bad", "mtime": "not-a-number"}]
    assert _stale_artifacts(entries, started) == []
    assert _stale_artifacts([{"name": "x", "mtime": _ago(9999)}], "") == [], "没开始时间就不判"


def test_collect_refuses_a_success_built_from_old_artifacts(tmp_path):
    """退出码 0 但产物是旧的：刷上去就是上一版固件。"""
    runner = _Runner(artifacts=[("/wt/build/PicOS-x86.bin", int(_ago(7200)))])
    started = datetime.now(timezone.utc).strftime(T)
    result = BuildRunCapability().run(
        _ctx(tmp_path),
        {
            "action": "collect",
            "handle": {**HANDLE, "started_at": started},
            "__runner__": runner,
        },
    )

    assert result.ok is False
    assert result.error.code == "BUILD_ARTIFACT_STALE"
    assert result.error.details["stale_artifacts"][0]["name"] == "PicOS-x86.bin"


def test_collect_accepts_fresh_artifacts(tmp_path):
    runner = _Runner(artifacts=[("/wt/build/PicOS-x86.bin", int(_ago(1)))])
    started = datetime.now(timezone.utc).strftime(T)
    result = BuildRunCapability().run(
        _ctx(tmp_path),
        {
            "action": "collect",
            "handle": {**HANDLE, "started_at": started},
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.outputs["stale_artifacts"] == []


# ------------------------------------------------------------------ 取消真停


YAML = """
id: cancel_demo
version: 1
targets:
  local: {kind: local}
nodes:
  slow:
    type: capability
    capability: t.cancel_slow
    background: true
order: [slow]
"""


class _CancelSlow:
    name = "t.cancel_slow"

    def __init__(self) -> None:
        self.actions: list[str] = []

    def run(self, ctx, params):
        action = str(params.get("action") or "")
        self.actions.append(action)
        if action == "submit":
            return CapabilityResult(
                ok=True,
                summary="ok",
                outputs={
                    "status": "submitted",
                    "handle": {
                        "log_path": "/h/b.log",
                        "exit_path": "/h/b.exit",
                        "pid_path": "/h/b.pid",
                    },
                },
            )
        if action == "stop":
            return CapabilityResult(
                ok=True, summary="已停止", outputs={"stopped": True, "state": "termed"}
            )
        return CapabilityResult(ok=True, summary="跑着", outputs={"status": "pending"})


def test_cancel_stops_the_background_task(tmp_path):
    """只改状态不杀进程 = 一份两小时的编译继续占着 build/。"""
    from bugfix.capabilities import registry

    cap = _CancelSlow()
    registry.register(cap)
    store = Store(tmp_path / "c.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML, source="<test>")
    eng = Engine(store, wf, tmp_path / "arts", sleep_fn=lambda _s: None)
    run = store.create_run("cancel_demo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])

    stopped = eng.stop_external(run["id"])

    assert "stop" in cap.actions
    assert stopped and stopped[0]["stopped"] is True
    assert store.list_external_node_runs() == [], "停完要把句柄清掉"
