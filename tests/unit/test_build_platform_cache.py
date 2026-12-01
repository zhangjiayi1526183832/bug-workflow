"""``build.run`` 的跨平台缓存处理（ISSUE-BUILD-STALE-CACHE-1）。

背景：pica8 的 ``build/`` 是跨平台共用目录，生成的 ``.d`` 依赖里写着 sysroot
的绝对路径。s3410 用 buildroot 的 sysroot，s5860 用 debian 的
``arm-linux-gnueabi-``。换平台后不清缓存，``make`` 会去找上一份 sysroot 里的
头文件，在编了几十分钟后报 ``No rule to make target '.../stdc-predef.h'``。

这里锁三件事：
  1. 换了命令（=换了平台）才清，同一命令重跑不清；
  2. 首次在新 worktree 编译（没有戳）不清，只记戳；
  3. 报错像「残留缓存」时，错误码与文案要指向真正的原因，而不是让人去读
     make 的输出猜。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities import build as build_mod
from bugfix.capabilities.build import (
    BuildRunCapability,
    _looks_like_stale_cache,
    _platform_signature,
)
from bugfix.contracts import CapabilityContext

STAMP = ".bugfix-platform"
BUILD_DIR = "/wt/build"

#: s5860 踩到的原始报错（节选自真机日志）。
STALE_LOG = (
    "make[2]: *** No rule to make target "
    "'/opt/host/arm-buildroot-linux-gnueabi/sysroot/usr/include/stdc-predef.h', "
    "needed by 'build/sdk/arm_epdm/blackfin/libs/phymod/phymod.o'.  Stop."
)


class _Runner:
    """记录命令；按内容路由，并维护一个假想的 build/ 目录状态。"""

    def __init__(self, *, stamp: str = "", build_ok: bool = True, tail: str = "") -> None:
        self.commands: list[str] = []
        self.stamp = stamp
        self.build_ok = build_ok
        self.tail = tail
        self.cleared = False
        #: 假想的 build/ 下存在哪些可清理子目录
        self.present: set[str] = {"sdk", "arm"}

    def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
        self.commands.append(command)

        if "cat " in command and STAMP in command:
            # 能力只认 "@@STAMP@@<值>" 前缀行，没有戳时脚本什么都不打印
            return _res(command, 0, f"@@STAMP@@{self.stamp}\n" if self.stamp else "")

        if command.startswith("mkdir -p ") and "@@CLEARED@@" in command:
            self.cleared = True
            # 清理脚本现在逐个目录回显 "@@CLEARED@@ <路径>"，只报真正删掉的。
            # 夹具默认让这两个目录「存在」；需要「都清了」的用例自己改 present。
            out = "".join(
                f"@@CLEARED@@ {BUILD_DIR}/{name}\n"
                for name in ("sdk", "arm")
                if name in self.present
            )
            return _res(command, 0, out + "@@DONE@@\n")

        if "sha256sum" in command:
            return _res(command, 0, "")

        if command.startswith("./build.sh") or command.startswith("make"):
            if self.build_ok:
                return _res(command, 0, "build ok\n")
            return _res(command, 2, self.tail + "\n")

        return _res(command, 0, "")

    def commands_matching(self, needle: str) -> list[str]:
        return [c for c in self.commands if needle in c]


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


def _ctx(tmp_path) -> CapabilityContext:
    return CapabilityContext(
        run_id="run_platform_cache",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=0,
        idempotency_key="k1",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
    )


def _params(command: str = "./build.sh s5860", **extra):
    p = {
        "command": command,
        "workdir": "/wt",
        "artifact_globs": ["build/*.bin"],
        "__runner__": None,
        "timeout_sec": 60,
    }
    p.update(extra)
    return p


# ------------------------------------------------------------------ 签名

def test_signature_changes_when_the_platform_changes():
    a = _platform_signature(["./build.sh s3410"], ["build/*.bin"])
    b = _platform_signature(["./build.sh s5860"], ["build/*.bin"])
    assert a != b


def test_signature_is_stable_for_the_same_command():
    a = _platform_signature(["./build.sh s5860"], ["build/*.bin"])
    b = _platform_signature(["./build.sh s5860"], ["build/*.bin"])
    assert a == b


def test_signature_notices_a_glob_change_too():
    """产物名跟着平台走（-S3410.bin / -S5860.bin），glob 变也是换平台。"""
    a = _platform_signature(["./build.sh s5860"], ["build/*S3410.bin"])
    b = _platform_signature(["./build.sh s5860"], ["build/*S5860.bin"])
    assert a != b


# ------------------------------------------------------- 缓存清理行为

def test_changing_platform_clears_the_shared_cache(tmp_path):
    """上次是 s3410，这次是 s5860 —— 必须清。"""
    old = _platform_signature(["./build.sh s3410"], ["build/*.bin"])
    runner = _Runner(stamp=old)
    cap = BuildRunCapability()

    result = cap.run(_ctx(tmp_path), _params("./build.sh s5860", __runner__=runner))

    assert result.ok, result.summary
    assert runner.cleared, "换平台却没有清理缓存"
    clear_cmd = runner.commands_matching("@@CLEARED@@")[0]
    for sub in ("sdk", "arm", "linux"):
        assert f"{BUILD_DIR}/{sub}" in clear_cmd
    assert result.outputs["platform_cleared"], "报告里没有说明清了什么"


def test_same_platform_does_not_clear(tmp_path):
    """同一命令重跑，缓存是好的，清了等于白跑几十分钟。"""
    sig = _platform_signature(["./build.sh s5860"], ["build/*.bin"])
    runner = _Runner(stamp=sig)
    cap = BuildRunCapability()
    cap.run(_ctx(tmp_path), _params("./build.sh s5860", __runner__=runner))

    assert not runner.cleared
    assert runner.commands_matching("@@CLEARED@@") == []


def test_first_build_without_a_stamp_does_not_clear(tmp_path):
    """没有戳 = 不知道缓存是谁的。首次编译清缓存纯属浪费；
    如果缓存真来自别的平台，make 会报错，那时按报错处理。"""
    runner = _Runner(stamp="")
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner))

    assert not runner.cleared
    assert result.outputs["platform_stamp"]
    # 但戳要写下去，供下一次判断
    stamp_writes = [c for c in runner.commands if STAMP in c and "printf" in c]
    assert stamp_writes, "首次编译没有写平台戳，下次还是不知道缓存归属"


def test_policy_always_clears_even_without_a_stamp(tmp_path):
    runner = _Runner(stamp="")
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner, platform_cache="always"))

    assert runner.cleared
    assert result.outputs["platform_policy"] == "always"


def test_policy_never_keeps_the_cache(tmp_path):
    """有人明确知道缓存是共享的、同平台复用，就别动它。"""
    old = _platform_signature(["./build.sh s3410"], ["build/*.bin"])
    runner = _Runner(stamp=old)
    cap = BuildRunCapability()
    cap.run(_ctx(tmp_path), _params(__runner__=runner, platform_cache="never"))

    assert not runner.cleared


def test_clear_failure_does_not_abort_the_build(tmp_path):
    """清不掉就继续编，但要在日志里说——静默继续等于让人以为是清了。"""
    old = _platform_signature(["./build.sh s3410"], ["build/*.bin"])

    class _Broken(_Runner):
        def run(self, command, **kw):
            if "@@CLEARED@@" in command:
                self.commands.append(command)
                return _res(command, 1, "")
            return super().run(command, **kw)

    runner = _Broken(stamp=old)
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.ok
    assert result.outputs["platform_cleared"] == []


# ------------------------------------------------------- 失败分类

def test_stale_cache_signature_is_recognised():
    assert _looks_like_stale_cache(STALE_LOG)


def test_ordinary_compile_error_is_not_stale_cache():
    assert not _looks_like_stale_cache("error: 'foo' was not declared in this scope")
    assert not _looks_like_stale_cache("No rule to make target 'clean'")


def test_stale_cache_failure_names_the_real_cause_and_is_not_retried(tmp_path):
    """重试同一条件还会失败——这条不是「环境抖动」，不该自动重试。"""
    runner = _Runner(build_ok=False, tail=STALE_LOG)
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner))

    assert not result.ok
    assert result.error.code == "BUILD_STALE_CACHE"
    assert result.error.retryable is False
    assert "platform_cache=always" in result.error.message


def test_plain_build_failure_still_says_build_failed(tmp_path):
    runner = _Runner(build_ok=False, tail="error: 'foo' was not declared")
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.error.code == "BUILD_FAILED"
    assert result.error.retryable is True


# ------------------------------------------------ 工作流接线

def test_workflow_exposes_the_policy_and_defaults_to_auto():
    """策略要能从 bug_input 传进来，否则出问题时只能改代码。

    默认 auto：换平台自动清，同平台重跑不动缓存——这是两种错里代价小的那个
    （漏清 = 白编几十分钟；多清 = 白编几十分钟，但漏清还会让人以为缓存好的）。
    """
    from bugfix.engine.loader import load_workflow_def

    wf, _raw = load_workflow_def("definitions/bug_fix.yaml")
    node = wf.node("build")
    expr = node.params["platform_cache"]
    assert "inputs.platform_cache" in expr
    assert "auto" in expr, "没有默认值时表达式算出 None，能力那边会当成空串"


def test_schema_documents_the_three_policies():
    import json

    data = json.loads(
        __import__("pathlib").Path("schemas/bug_fix_input.json").read_text(encoding="utf-8")
    )
    spec = data["properties"]["platform_cache"]
    assert set(spec["enum"]) == {"auto", "always", "never", None}
    for word in ("sdk", "always", "never"):
        assert word in spec["description"]


# ------------------------------------------------ 上报的是「真删了什么」

def _logs(cap_ctx):
    return cap_ctx


def test_cleared_names_only_the_directories_that_existed(tmp_path):
    """报「已清理」必须对应真的删过的目录。

    真机踩到过一次：policy=always 且没有戳时，目录确实删了，但上报走的是
    「首次编译不清缓存」那条分支 —— ``platform_cleared`` 回 ``[]``、日志说没清。
    照着那句日志去处理，会以为缓存还在、再手工清一遍。
    """
    runner = _Runner(stamp="")
    runner.present = {"sdk"}  # 只有 sdk 存在，arm 已经没了
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner, platform_cache="always"))

    assert runner.cleared
    assert result.outputs["platform_cleared"] == ["sdk"]


def test_nothing_to_clear_is_reported_as_nothing_not_as_cleared(tmp_path):
    """目录本来就不存在时别说「已清理」。"""
    runner = _Runner(stamp="")
    runner.present = set()
    cap = BuildRunCapability()
    result = cap.run(_ctx(tmp_path), _params(__runner__=runner, platform_cache="always"))

    assert result.outputs["platform_cleared"] == []


def test_always_without_a_stamp_does_not_claim_first_build(tmp_path):
    """policy=always 明明清了，日志不能说「首次编译不清缓存」。"""
    seen: list[tuple[str, str]] = []
    ctx = _ctx(tmp_path)
    ctx.log = lambda level, msg: seen.append((level, msg))

    runner = _Runner(stamp="")
    cap = BuildRunCapability()
    cap.run(ctx, _params(__runner__=runner, platform_cache="always"))

    infos = [m for lvl, m in seen if lvl == "info" and "平台戳" in m]
    assert infos, "没有任何关于平台戳的日志"
    assert not any("不清缓存" in m for m in infos), f"日志自相矛盾: {infos}"
    assert any("强制清理" in m for m in infos), f"没有说明 why: {infos}"


def test_platform_change_log_names_the_actual_directories(tmp_path):
    old = _platform_signature(["./build.sh s3410"], ["build/*.bin"])
    seen: list[tuple[str, str]] = []
    ctx = _ctx(tmp_path)
    ctx.log = lambda level, msg: seen.append((level, msg))

    runner = _Runner(stamp=old)
    cap = BuildRunCapability()
    cap.run(ctx, _params(__runner__=runner))

    change = [m for lvl, m in seen if "平台变更" in m]
    assert change
    assert "sdk" in change[0] and "arm" in change[0]
