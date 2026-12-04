"""编译超时预算必须能覆盖真实编译时长（用户要求：解决编译节点「假失败」）。

事故现场（run_832e628a8d07443b，bug 18599）：s5860 从零全量编译实测 2~5 小时，
而 build 节点的 ``timeout_sec`` 是 3600。于是节点在一个小时整点被判
``BUILD_TIMEOUT``——**编译并没有出错**，日志里 ``grep -c " error: "`` 是 0，
过一会儿镜像还能正常产出。这就是「假失败」：界面红着，活其实在正常干。

更糟的是当时服务器跑的是旧代码，``BUILD_TIMEOUT`` 不在不可重试名单里，
引擎自动又起了第二个 attempt，两棵编译树写同一个 ``build/``。

这里锁住三件事：
  1. 默认预算足够长（不能再是 1 小时）；
  2. 定义里 build 节点的预算跟默认值一致（否则改一处不生效）；
  3. ``BUILD_TIMEOUT`` 不可自动重试（重试只会变成并发编译）。
"""

from __future__ import annotations

from pathlib import Path

from bugfix.capabilities import build as build_mod
from bugfix.engine.loader import load_workflow_def

REPO = Path(__file__).resolve().parents[2]


def test_default_budget_covers_a_real_full_build() -> None:
    """实测上界 5 小时，默认值必须留出余量（这里按 ≥5h 卡，允许更保守）。"""
    assert build_mod.DEFAULT_TIMEOUT_SEC >= 5 * 3600


def test_definition_build_node_matches_the_default() -> None:
    """定义里写死的小预算会盖掉默认值 —— 两处必须一致。"""
    wf, _ = load_workflow_def(str(REPO / "definitions" / "bug_fix.yaml"))
    assert wf.node("build").timeout_sec == build_mod.DEFAULT_TIMEOUT_SEC


def test_timeout_is_not_auto_retried() -> None:
    """超时重试会在脏现场再起一棵编译树，必须交给人工。"""
    assert "BUILD_TIMEOUT" in build_mod._NON_RETRYABLE_BUILD


def test_timeout_message_tells_the_human_not_to_retry() -> None:
    """超时提示必须写清「别 retry」，否则人工照做正好踩并发编译。"""
    msg = build_mod._timeout_hint(3600)
    assert "retry" in msg.lower() or "重试" in msg
    assert "skip_node" in msg


def test_timeout_hint_keeps_the_elapsed_seconds() -> None:
    assert "7200" in build_mod._timeout_hint(7200)


# ---------------------------------------------------------------------------
# 超时后回探孤儿编译（ISSUE-BUILD-TIMEOUT-RETRY-1 的残留缺口）
#
# 事故现场：dut 那次 build 超时后，容器里 `bash ./build.sh s5860` 的 PPID 变成 0
# 继续跑了 20 多分钟并产出了镜像。平台只知道「本地超时」，人只能自己 ps 才知道
# 该等还是该清。下面锁住：回探要把事实带回提示，且观测不到时不能说成「没在跑」。
# ---------------------------------------------------------------------------


class _ProbeRunner:
    def __init__(self, ps_output: str, *, ok: bool = True) -> None:
        self.ps_output = ps_output
        self.ok = ok
        self.commands: list[str] = []

    def run(self, command, *, timeout=None, workdir=None, env=None):
        self.commands.append(command)

        class _R:
            pass

        r = _R()
        r.command = command
        r.exit_code = 0 if self.ok else 1
        r.stdout = self.ps_output
        r.stderr = "" if self.ok else "ps: not found"
        r.duration_ms = 1
        r.timed_out = False
        r.truncated = False
        r.ok = self.ok
        r.combined = lambda: self.ps_output if self.ok else "ps: not found"
        r.tail = lambda n=3000: self.ps_output[-n:]
        return r


_ORPHAN_PS = (
    "2815023       0    01:23:59 bash ./build.sh s5860\n"
    "2815024 2815023    01:23:58 tee build/PicOS-x86-build.log\n"
)


def test_probe_detects_the_orphan_build_script():
    runner = _ProbeRunner(_ORPHAN_PS)
    probe = build_mod._probe_orphan_build(runner, "/wt")

    assert probe["orphan_running"] is True
    assert probe["orphan_unknown"] is False
    assert any("build.sh" in p for p in probe["orphan_processes"])
    assert "ps -eo" in runner.commands[0]


def test_probe_reports_nothing_running():
    probe = build_mod._probe_orphan_build(_ProbeRunner(""), "/wt")
    assert probe["orphan_running"] is False
    assert probe["orphan_unknown"] is False


def test_probe_does_not_claim_absence_when_it_cannot_see():
    """ps 都跑不了时必须 unknown —— 把「看不到」说成「没在跑」会让人去 retry。"""
    probe = build_mod._probe_orphan_build(_ProbeRunner("", ok=False), "/wt")
    assert probe["orphan_unknown"] is True
    assert "orphan_running" not in probe


def test_probe_survives_a_dead_target():
    class _Boom:
        def run(self, *a, **k):
            raise OSError("connection reset")

    probe = build_mod._probe_orphan_build(_Boom(), "/wt")
    assert probe["orphan_unknown"] is True


def test_hint_says_wait_when_the_orphan_is_alive():
    msg = build_mod._timeout_hint(3600, {"orphan_running": True,
                                         "orphan_processes": ["2815023 0 bash ./build.sh s5860"]})
    assert "仍在跑" in msg
    assert "skip_node" in msg
    assert "不要 retry" in msg


def test_hint_says_clean_up_when_nothing_is_running():
    msg = build_mod._timeout_hint(3600, {"orphan_running": False, "orphan_unknown": False})
    assert "已无编译进程" in msg
    assert "人工 retry" in msg


def test_hint_falls_back_to_manual_ps_when_unknown():
    msg = build_mod._timeout_hint(3600, {"orphan_unknown": True, "orphan_error": "boom"})
    assert "ps -ef | grep build.sh" in msg
    assert "仍在跑" not in msg.split("若**还在跑**")[0][-10:]


def test_timeout_build_exposes_the_probe_result(tmp_path):
    """回探结果要进 outputs，报告与看板才有东西可显示。"""
    from bugfix.contracts import CapabilityContext

    class _Runner:
        def __init__(self):
            self.ps_calls = 0

        def run(self, command, *, timeout=None, workdir=None, env=None):
            class _R:
                pass

            r = _R()
            r.command = command
            r.duration_ms = 1
            r.truncated = False
            r.stderr = ""
            if "build.sh" in command and "ps -eo" not in command:
                r.exit_code = 124
                r.timed_out = True
                r.stdout = ""
                r.ok = False
                r.combined = lambda: ""
                r.tail = lambda n=3000: "[命令超时]"
                return r
            if "ps -eo" in command:
                # 第一次是起编译前的占用探测：此刻还没人编，得放行；
                # 超时后的回探才看见孤儿——这条用例要走的正是这条完整路径。
                self.ps_calls += 1
                text = "" if self.ps_calls == 1 else _ORPHAN_PS
                r.exit_code = 0
                r.timed_out = False
                r.stdout = text
                r.ok = True
                r.combined = lambda: text
                r.tail = lambda n=3000: text
                return r
            r.exit_code = 0
            r.timed_out = False
            r.stdout = ""
            r.ok = True
            r.combined = lambda: ""
            r.tail = lambda n=3000: ""
            return r

    ctx = CapabilityContext(
        run_id="run_probe",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=0,
        idempotency_key="k1",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
    )
    result = build_mod.BuildRunCapability().run(
        ctx,
        {
            "command": "./build.sh s5860",
            "workdir": str(tmp_path),
            "artifact_globs": ["build/*.bin"],
            "__runner__": _Runner(),
            "timeout_sec": 60,
        },
    )

    assert result.ok is False
    assert result.error.code == "BUILD_TIMEOUT"
    # failure() 把 outputs 折进 error.details（store 里 error_json.details 就存这些）
    assert result.error.details["orphan_running"] is True
    assert "仍在跑" in result.error.message
