"""编译并行度与额外环境要真的进到容器里（ISSUE-BUILD-PARALLEL-1）。

现场：容器内 ``nproc`` 是 40，但编译按 ``-j8`` 跑了一晚上。两个原因叠在一起——
``os-dev/Makefile`` 在 kernel/SDK/EPDM 三处子 make 里硬编码了 ``-j8``；而平台
这边即使 ``export MAKEFLAGS=-j40``，``docker exec`` 也不继承宿主机环境，容器里
``$MAKEFLAGS`` 是空的。后者是平台能修的：给 ``docker exec`` 补不带值的 ``-e``。

这里锁住：
  1. ``jobs`` 要合成 ``MAKEFLAGS=-jN``，但人显式给的 ``MAKEFLAGS`` 优先；
  2. 只往 ``docker exec``/``docker run`` 里插，普通命令不动；已经有 ``-e`` 时不重复插；
  3. ``docker_env=off`` 时不改命令，但要说清「这样配了不生效」；
  4. 定义把三个输入接到 build 节点上，缺一个就等于功能没上线。
"""

from __future__ import annotations

from pathlib import Path

from bugfix.capabilities import _bgjob
from bugfix.capabilities import build as build_mod
from bugfix.capabilities.build import BuildRunCapability
from bugfix.contracts import CapabilityContext
from bugfix.engine.loader import load_workflow_def

REPO = Path(__file__).resolve().parents[2]

DOCKER_BUILD = (
    'docker exec -u 1064:1067 -e BOX=s5860 -w "$PWD" c1 bash -lc \'./build.sh s5860\''
)


class _Ctx:
    def __init__(self) -> None:
        self.logs: list[tuple[str, str]] = []

    def log_info(self, msg: str) -> None:
        self.logs.append(("info", msg))

    def log_warn(self, msg: str) -> None:
        self.logs.append(("warn", msg))


# ------------------------------------------------------------------ jobs -> env


def test_no_jobs_no_env():
    assert build_mod._resolve_env({}) == {}


def test_jobs_becomes_makeflags():
    assert build_mod._resolve_env({"jobs": 40}) == {"MAKEFLAGS": "-j40"}
    assert build_mod._resolve_env({"jobs": "16"}) == {"MAKEFLAGS": "-j16"}


def test_explicit_makeflags_wins():
    """人要写 ``--output-sync=target`` 这类组合时，jobs 不能把它盖掉。"""
    env = build_mod._resolve_env(
        {"jobs": 40, "env": {"MAKEFLAGS": "-j40 --output-sync=target"}}
    )
    assert env["MAKEFLAGS"] == "-j40 --output-sync=target"


def test_bad_jobs_is_ignored_not_guessed():
    """``-jabc`` 会让 make 直接报错，宁可当作没给；但也不能变成 -j0。"""
    for bad in ("", None, 0, -3, "abc", "4x"):
        assert build_mod._as_jobs(bad) is None


def test_other_env_passes_through():
    env = build_mod._resolve_env({"jobs": 8, "env": {"CCACHE_DIR": "/cache/cc"}})
    assert env == {"MAKEFLAGS": "-j8", "CCACHE_DIR": "/cache/cc"}


# ------------------------------------------------------------------ docker -e 注入


def test_injects_env_into_docker_exec():
    got = build_mod._inject_docker_env(DOCKER_BUILD, ["MAKEFLAGS"])
    assert "-e MAKEFLAGS" in got
    assert got.index("-e MAKEFLAGS") < got.index("c1 bash")


def test_does_not_touch_a_plain_make():
    assert build_mod._inject_docker_env("make -j8", ["MAKEFLAGS"]) == "make -j8"


def test_does_not_duplicate_an_existing_flag():
    already = 'docker exec -e MAKEFLAGS -u 1064:1067 c1 bash -lc "./build.sh s5860"'
    assert build_mod._inject_docker_env(already, ["MAKEFLAGS"]) == already


def test_recognises_the_assignment_form():
    already = 'docker exec --env=MAKEFLAGS c1 bash -lc "./build.sh s5860"'
    assert build_mod._inject_docker_env(already, ["MAKEFLAGS"]) == already


def test_docker_run_is_covered_too():
    got = build_mod._inject_docker_env("docker run --rm img make", ["CCACHE_DIR"])
    assert "-e CCACHE_DIR" in got


def test_apply_rewrites_and_logs():
    ctx = _Ctx()
    got = build_mod._apply_docker_env(ctx, [DOCKER_BUILD], {"MAKEFLAGS": "-j40"}, "auto")
    assert "-e MAKEFLAGS" in got[0]
    assert any("MAKEFLAGS" in msg for _, msg in ctx.logs)


def test_off_mode_keeps_command_but_warns():
    """``off`` 是显式表态「我自己在命令里写了」，但没写就得说清楚后果。"""
    ctx = _Ctx()
    got = build_mod._apply_docker_env(ctx, [DOCKER_BUILD], {"MAKEFLAGS": "-j40"}, "off")
    assert got == [DOCKER_BUILD]
    assert any(level == "warn" and "容器" in msg for level, msg in ctx.logs)


def test_off_mode_is_quiet_when_the_flag_is_already_there():
    ctx = _Ctx()
    cmd = 'docker exec -e MAKEFLAGS c1 bash -lc "./build.sh s5860"'
    build_mod._apply_docker_env(ctx, [cmd], {"MAKEFLAGS": "-j40"}, "off")
    assert ctx.logs == []


def test_empty_env_is_a_no_op():
    ctx = _Ctx()
    assert build_mod._apply_docker_env(ctx, [DOCKER_BUILD], {}, "auto") == [DOCKER_BUILD]
    assert ctx.logs == []


def test_invalid_env_name_is_not_injected():
    """``FOO-BAR`` 不是合法 shell 变量名，导不出去，别往命令里塞。"""
    ctx = _Ctx()
    got = build_mod._apply_docker_env(ctx, [DOCKER_BUILD], {"FOO-BAR": "x"}, "auto")
    assert got == [DOCKER_BUILD]


# ------------------------------------------------------------------ 导出链路


def test_bgjob_script_exports_the_env():
    """真正的传递靠后台脚本里的 ``export``——这是整条链路唯一落地的一步。"""
    script = _bgjob._script(
        ["./build.sh s5860"],
        workdir="/wt",
        paths={"log": "l", "exit": "/x/exit", "pid": "/x/pid"},
        env={"MAKEFLAGS": "-j40"},
    )
    assert "export MAKEFLAGS=-j40" in script
    assert script.index("export MAKEFLAGS") < script.index("cd /wt")


def test_platform_stamp_ignores_the_injected_flags(tmp_path):
    """改并行度不是换平台：戳要按原始命令算，否则每次都白清 build/ 缓存。"""
    sig = build_mod._platform_signature([DOCKER_BUILD], ["build/*.bin"])

    class _R:
        def __init__(self, command: str) -> None:
            self.command = command
            self.exit_code = 0
            self.stdout = ""
            self.stderr = ""
            self.duration_ms = 1
            self.timed_out = False
            self.truncated = False
            self.ok = True

        def combined(self) -> str:
            return ""

        def tail(self, n: int = 4000) -> str:
            return ""

    class _Runner:
        def __init__(self) -> None:
            self.commands: list[str] = []
            self.cleared = False

        def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
            self.commands.append(command)
            if "cat " in command and build_mod._PLATFORM_STAMP_NAME in command:
                return _R(command)
            r = _R(command)
            r.stdout = f"@@STAMP@@{sig}\n" if "cat " in command else ""
            if "@@CLEARED@@" in command:
                self.cleared = True
            if command.startswith("mkdir -p ") and "printf" in command:
                r.stdout = "@@DONE@@\n"
            return r

    runner = _Runner()
    ctx = CapabilityContext(
        run_id="run_jobs",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=1,
        idempotency_key="k1",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
        log=lambda level, msg: None,
    )
    result = BuildRunCapability().run(
        ctx,
        {
            "command": DOCKER_BUILD,
            "workdir": "/wt",
            "artifact_globs": ["build/*.bin"],
            "timeout_sec": 30,
            "__runner__": runner,
            "jobs": 40,
        },
    )
    assert result.ok, result.summary
    assert not runner.cleared, "只改了并行度就清缓存，等于每轮重编"
    assert result.outputs["platform_stamp"] == sig


# ------------------------------------------------------------------ 定义与 schema


def test_definition_wires_the_three_inputs():
    wf, _ = load_workflow_def(str(REPO / "definitions" / "bug_fix.yaml"))
    params = wf.node("build").params
    assert "inputs.build_jobs" in str(params["jobs"])
    assert "inputs.build_env" in str(params["env"])
    assert "inputs.docker_env" in str(params["docker_env"])


def test_schema_declares_the_three_inputs():
    import json

    schema = json.loads((REPO / "schemas" / "bug_fix_input.json").read_text("utf-8"))
    props = schema["properties"]
    assert props["build_jobs"]["minimum"] == 1
    assert props["build_env"]["type"] == ["object", "null"]
    assert props["docker_env"]["enum"] == ["auto", "off", None]
