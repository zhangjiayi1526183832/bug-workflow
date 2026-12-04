"""起编译前先确认这棵树上没有别人在编（ISSUE-ORPHAN-EXEC-1）。

事故里 ``recover_interrupted`` 把上一个 attempt 判成 ``INTERRUPTED``，可它的
``build.sh`` 还在容器里写同一个 ``build/``；新 attempt 照常开跑，最后报的是
``git clone`` 到非空目录——离真实原因隔了一整个节点。进程杀不掉（跨机器、
且不知道哪个 pid 属于谁），所以在「起编译」这一步守。

这里锁四件事：
  1. 看见编译进程就拒绝，且不可自动重试（重试等于再来一份并发编译）；
  2. 拒绝发生在清缓存之前——被占用的树下连带清理本身就是危险的；
  3. 探测不到（ps 失败/目标不可达）只告警放行，不能把编译永久卡死；
  4. ``preflight_busy=off`` 能显式绕过（别的 worktree 在编时由人放行）。
"""

from __future__ import annotations

from bugfix.capabilities.build import BuildRunCapability, _preflight_workspace
from bugfix.contracts import CapabilityContext

ORPHAN_PS = (
    "2815023       0    01:23:59 bash ./build.sh s5860\n"
    "2815024 2815023    01:23:58 tee build/PicOS-x86-build.log\n"
)


def _res(command: str, exit_code: int, stdout: str = ""):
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
    """按内容路由的假 runner；``ps_stdout``/``ps_ok`` 决定占用探测看到什么。"""

    def __init__(self, *, ps_stdout: str = "", ps_ok: bool = True, build_ok: bool = True) -> None:
        self.commands: list[str] = []
        self.ps_stdout = ps_stdout
        self.ps_ok = ps_ok
        self.build_ok = build_ok

    def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
        self.commands.append(command)
        if "ps -eo" in command:
            return _res(command, 0 if self.ps_ok else 1, self.ps_stdout)
        if "sha256sum" in command or "cat " in command or "mkdir -p " in command:
            return _res(command, 0, "@@DONE@@\n")
        if command.startswith("./build.sh") or command.startswith("make"):
            return _res(command, 0 if self.build_ok else 2, "build ok\n")
        return _res(command, 0, "")

    def ps_calls(self) -> int:
        return sum(1 for c in self.commands if "ps -eo" in c)

    def build_calls(self) -> int:
        return sum(1 for c in self.commands if c.startswith("./build.sh"))


def _ctx(tmp_path, logs: list[tuple[str, str]] | None = None) -> CapabilityContext:
    return CapabilityContext(
        run_id="run_busy",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=1,
        idempotency_key="k1",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
        log=(lambda level, msg: logs.append((level, msg))) if logs is not None else lambda level, msg: None,
    )


def _params(**extra):
    p = {
        "command": "./build.sh s5860",
        "workdir": "/wt",
        "artifact_globs": ["build/*.bin"],
        "timeout_sec": 60,
    }
    p.update(extra)
    return p


# ------------------------------------------------------------------ 探测

def test_preflight_reports_busy_when_a_build_is_running():
    busy = _preflight_workspace(_Runner(ps_stdout=ORPHAN_PS), "/wt")
    assert busy["workspace_busy"] is True
    assert any("build.sh" in line for line in busy["workspace_processes"])


def test_preflight_reports_idle_when_nothing_is_running():
    assert _preflight_workspace(_Runner(), "/wt") == {"workspace_busy": False}


def test_preflight_says_unknown_instead_of_idle_when_it_cannot_look():
    """ps 看不见 ≠ 没在跑：None 与 False 必须分开，否则一次探测失败就长期误判。"""
    busy = _preflight_workspace(_Runner(ps_ok=False), "/wt")
    assert busy["workspace_busy"] is None
    assert busy["workspace_probe_error"]


# ------------------------------------------------------------------ 拒绝

def test_busy_workspace_refuses_to_start_a_second_build(tmp_path):
    runner = _Runner(ps_stdout=ORPHAN_PS)
    result = BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.ok is False
    assert result.error.code == "WORKSPACE_BUSY"
    assert result.error.retryable is False
    assert "ISSUE-ORPHAN-EXEC-1" in result.error.message
    assert "build.sh" in result.error.message
    assert result.error.details["workspace_busy"] is True


def test_busy_check_runs_before_the_cache_is_touched(tmp_path):
    """被占用的树下做缓存清理本身就可能踩到别人正在写的文件。"""
    runner = _Runner(ps_stdout=ORPHAN_PS)
    BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert runner.ps_calls() == 1
    assert runner.build_calls() == 0
    assert not [c for c in runner.commands if "@@CLEARED@@" in c], "清缓存不该在占用检查之前跑"


def test_busy_workspace_is_not_auto_retried():
    from bugfix.capabilities import build as build_mod

    assert "WORKSPACE_BUSY" in build_mod._NON_RETRYABLE_BUILD


def test_free_workspace_still_builds(tmp_path):
    runner = _Runner()
    result = BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.ok is True
    assert result.outputs["workspace_busy"] is False
    assert runner.build_calls() == 1


# ------------------------------------------------------------------ 逃生口

def test_unknown_probe_warns_and_keeps_going(tmp_path):
    logs: list[tuple[str, str]] = []
    runner = _Runner(ps_ok=False)
    result = BuildRunCapability().run(_ctx(tmp_path, logs), _params(__runner__=runner))

    assert result.ok is True
    assert runner.build_calls() == 1
    assert any(level == "warn" and "无法确认" in msg for level, msg in logs), logs


def test_preflight_busy_off_skips_the_probe(tmp_path):
    runner = _Runner(ps_stdout=ORPHAN_PS)
    result = BuildRunCapability().run(
        _ctx(tmp_path), _params(__runner__=runner, preflight_busy="off")
    )

    assert result.ok is True
    assert runner.ps_calls() == 0
    assert runner.build_calls() == 1
