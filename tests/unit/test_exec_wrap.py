"""``ShellRunner._wrap`` 的 argv 形状，重点是 ``extra["login_shell"]`` 三种模式。

背景见 ``docs/ISSUES.md`` 的 ISSUE-EXEC-LOGIN-1：PicOS 交换机的
``/etc/profile.d/picos.sh`` 会在登录 shell 里直接 exec ``pica_sh`` 然后退出，
导致 ``bash -lc`` 包装下真正的命令永远不执行、而 ssh 仍返回 0。

这里只断言 argv 形状（不联网、不起进程），所以每个用例都是纯函数级别。
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

import pytest

from bugfix.capabilities import _exec
from bugfix.capabilities._exec import (
    LOGIN_SHELL_LOGIN,
    LOGIN_SHELL_NONE,
    LOGIN_SHELL_PLAIN,
    ExecError,
    ShellRunner,
    _is_wsl_launcher,
    _resolve_local_shell,
    _sanitized_env,
    _strip_marks,
    _wrap_with_marks,
)
from bugfix.contracts import TargetDef


def _ssh_target(**extra: object) -> TargetDef:
    return TargetDef(
        key="switch1",
        kind="ssh",
        host="192.0.2.21",
        user="admin",
        extra=dict(extra),
    )


def _local_target(**extra: object) -> TargetDef:
    return TargetDef(key="here", kind="local", extra=dict(extra))


def _remote_command(runner: ShellRunner, command: str = "echo MARK") -> str:
    """取 argv 的最后一项（ssh 的远端命令字符串）。"""
    return runner._wrap(command, None)[-1]


def _inner(command: str) -> str:
    """包装后的内层脚本文本：``set -o pipefail`` + 带标记的命令。

    命令被夹在起止标记之间，见 ISSUE-GIT-MOTD-1——这样登录 shell 打印的
    MOTD/banner 不会混进命令的 stdout。
    """
    return "set -o pipefail; " + _wrap_with_marks(command)


# --------------------------------------------------------------------------
# 默认行为：必须与修复前逐字相同
# --------------------------------------------------------------------------


def test_default_ssh_still_uses_bash_login_shell() -> None:
    """不配 ``login_shell`` 时，远端命令与本次修复前完全一致（向后兼容）。"""
    runner = ShellRunner(_ssh_target())
    assert runner.login_shell == LOGIN_SHELL_LOGIN
    argv = runner._wrap("echo MARK", None)
    assert argv[-1] == "bash -lc " + shlex.quote(_inner("echo MARK"))
    assert "@@BUGFIX-OUTPUT-BEGIN@@" in argv[-1]


def test_default_local_still_uses_bash_login_shell() -> None:
    """``local`` 的默认模式仍是 ``-lc``；但 argv[0] 必须是解析出的绝对路径。

    见 ISSUE-EXEC-ARGV-1：裸 ``"bash"`` 会被 ``CreateProcess`` 的搜索顺序解析到
    ``C:\\Windows\\System32\\bash.exe``（WSL 启动器），那个启动器会把 argv 里的
    ``$NAME`` 按父进程环境预先展开，导致脚本里的变量/循环全部失真而退出码仍是 0。
    """
    runner = ShellRunner(_local_target())
    argv = runner._wrap("echo MARK", None)
    assert argv[0] == _resolve_local_shell()
    assert argv[1:] == ["-lc", _inner("echo MARK")]


# --------------------------------------------------------------------------
# plain：不读 profile，但保留 pipefail
# --------------------------------------------------------------------------


def test_plain_ssh_drops_login_profile_but_keeps_pipefail() -> None:
    """``plain`` 用 ``bash -c``：这正是真机上能让命令真正执行的那一种。"""
    runner = ShellRunner(_ssh_target(login_shell=LOGIN_SHELL_PLAIN))
    assert runner.login_shell == LOGIN_SHELL_PLAIN
    assert _remote_command(runner) == "bash -c " + shlex.quote(_inner("echo MARK"))


def test_plain_local_uses_non_login_bash() -> None:
    runner = ShellRunner(_local_target(login_shell=LOGIN_SHELL_PLAIN))
    argv = runner._wrap("echo MARK", None)
    assert argv[0] == _resolve_local_shell()
    assert argv[1:] == ["-c", _inner("echo MARK")]


# --------------------------------------------------------------------------
# none：命令原样下发，不加任何 bash 包装
# --------------------------------------------------------------------------


def test_none_ssh_sends_command_verbatim() -> None:
    """登录 shell 本身就是 ``pica_sh`` 时，连 ``bash -c`` 都不该加。"""
    runner = ShellRunner(_ssh_target(login_shell=LOGIN_SHELL_NONE))
    assert _remote_command(runner, "show version") == "show version"


def test_none_ssh_does_not_add_pipefail() -> None:
    """``none`` 模式没有 shell 可用，``set -o pipefail`` 会被 CLI 当非法输入。"""
    runner = ShellRunner(_ssh_target(login_shell=LOGIN_SHELL_NONE))
    assert "pipefail" not in _remote_command(runner)


def test_none_local_is_rejected_at_construction() -> None:
    """本地执行必须经过一个 shell，``none`` 在 local target 上没有意义。"""
    with pytest.raises(ExecError) as excinfo:
        ShellRunner(_local_target(login_shell=LOGIN_SHELL_NONE))
    assert "local" in str(excinfo.value)


# --------------------------------------------------------------------------
# 非法值与大小写
# --------------------------------------------------------------------------


def test_unknown_login_shell_is_rejected_with_allowed_values() -> None:
    """非法值必须构造时就报错，不能运行时静默回落（喂错解析器比报错危险）。"""
    with pytest.raises(ExecError) as excinfo:
        ShellRunner(_ssh_target(login_shell="bash"))
    message = str(excinfo.value)
    assert "login_shell" in message
    assert "login" in message and "plain" in message and "none" in message


def test_login_shell_is_case_and_space_insensitive() -> None:
    runner = ShellRunner(_ssh_target(login_shell="  PLAIN  "))
    assert runner.login_shell == LOGIN_SHELL_PLAIN
    assert _remote_command(runner).startswith("bash -c ")


# --------------------------------------------------------------------------
# workdir 前缀：only added when a shell is actually present
# --------------------------------------------------------------------------


class _WrapCalled(Exception):
    """截断用：``run()`` 走到 ``_wrap`` 就停下，不真的起进程。"""


def _capture_effective_command(
    runner: ShellRunner, command: str, *, workdir: str | None
) -> str:
    captured: dict[str, str] = {}

    def fake_wrap(cmd: str, wd: str | None) -> list[str]:
        captured["command"] = cmd
        raise _WrapCalled

    runner._wrap = fake_wrap  # type: ignore[method-assign]
    with pytest.raises(_WrapCalled):
        runner.run(command, workdir=workdir, timeout=1)
    return captured["command"]


def test_workdir_prefix_present_in_default_mode() -> None:
    """默认模式下 ``cd <wd> || exit 97`` 的约定不变（97 是 infra 失败码）。"""
    runner = ShellRunner(_ssh_target())
    command = _capture_effective_command(runner, "echo MARK", workdir="/tmp/x")
    assert "cd /tmp/x 2>/dev/null || exit 97" in command


def test_workdir_prefix_skipped_when_no_shell() -> None:
    """``none`` 模式下 ``cd .. || exit 97`` 会被对端 CLI 当非法输入，必须不加。"""
    runner = ShellRunner(_ssh_target(login_shell=LOGIN_SHELL_NONE))
    command = _capture_effective_command(runner, "show version", workdir="/tmp/x")
    assert command == "show version"


# --------------------------------------------------------------------------
# 真正锁住 ISSUE-EXEC-ARGV-1：起真进程跑真脚本
#
# 上面那些用例断言的是 argv 形状，形状对了也可能选错了可执行文件——本缺陷正是
# 「argv 形状看起来完全正常（就是 bash -lc <脚本>），但那个 bash 不是你以为的
# bash」。所以这几条必须真跑，断言的是脚本内部赋值/循环/环境变量是否真的生效。
# --------------------------------------------------------------------------


def test_local_runner_keeps_shell_variables() -> None:
    """脚本里自己赋的变量必须还在。

    修复前（argv[0] 是 System32 的 WSL 启动器）这条会拿到 ``'MARK:'``——
    变量被外层按父进程环境展开成空串，而 **exit code 仍是 0**，命令「成功」了但
    什么都没做。
    """
    runner = ShellRunner(_local_target())
    result = runner.run('X=HELLO; echo "MARK:$X"', timeout=60)
    assert result.exit_code == 0
    assert "MARK:HELLO" in result.stdout


def test_local_runner_keeps_loops_intact() -> None:
    """循环体必须真的跑三轮。

    修复前 ``for i in 1 2 3`` 里的 ``$i`` 被展开成空，输出是 ``n=`` / ``n=`` /
    ``n=``（而且只跑一次），看起来「有输出」所以更难发现。
    """
    runner = ShellRunner(_local_target())
    result = runner.run('for i in 1 2 3; do echo "n=$i"; done', timeout=60)
    assert result.exit_code == 0
    assert result.stdout.split() == ["n=1", "n=2", "n=3"]


def test_local_runner_honours_env_argument() -> None:
    """``run(env=...)`` 传进去的变量必须在脚本里可见。

    修复前 ``env=`` 完全失效：外层展开时看不到它，脚本里读到的是空串。
    """
    runner = ShellRunner(_local_target())
    result = runner.run('echo "E=$BUGFIX_PROBE_T"', env={"BUGFIX_PROBE_T": "XYZ"}, timeout=60)
    assert result.exit_code == 0
    assert "E=XYZ" in result.stdout


def test_local_runner_propagates_exit_code() -> None:
    """退出码要透传（同时证明脚本不是被外层拆散的）。"""
    runner = ShellRunner(_local_target())
    result = runner.run('X=1; echo hi; exit 42', timeout=60)
    assert result.exit_code == 42
    assert "hi" in result.stdout


# --------------------------------------------------------------------------
# 锁住 ISSUE-EXEC-WSL-EXITCODE-1：127 不能再被静默抹成 0
#
# 上面几条证明「选对了 bash」时脚本是对的；这几条证明「选错了」时**不会**
# 悄悄成功。两者缺一不可：本缺陷的危害正是失败被报成成功。
# --------------------------------------------------------------------------


def test_wsl_launcher_is_recognised_and_rejected_as_local_shell() -> None:
    """System32 的 bash.exe 必须被认出来，且绝不能被选作本地 shell。"""
    wsl = str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "bash.exe")
    if not Path(wsl).is_file():
        pytest.skip("这台机器没有 WSL 启动器")
    assert _is_wsl_launcher(wsl) is True
    # 解析结果不能是启动器
    assert _is_wsl_launcher(_resolve_local_shell()) is False


def test_forced_wsl_launcher_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式指定 WSL 启动器时必须报错，而不是退回一个会把退出码抹平的模式。"""
    wsl = str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "bash.exe")
    if not Path(wsl).is_file():
        pytest.skip("这台机器没有 WSL 启动器")
    monkeypatch.setenv("BUGFIX_LOCAL_SHELL", wsl)
    monkeypatch.setattr(_exec, "_LOCAL_SHELL", None)
    with pytest.raises(ExecError) as exc:
        _resolve_local_shell()
    assert "ISSUE-EXEC-WSL-EXITCODE-1" in str(exc.value)


def test_missing_bash_never_falls_back_to_bare_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """一个 bash 都找不到时必须报错 —— 裸 ``"bash"`` 会命中 System32 的启动器。"""
    monkeypatch.setattr(_exec, "_LOCAL_SHELL", None)
    monkeypatch.setattr(_exec.shutil, "which", lambda _name: None)
    monkeypatch.setattr(_exec, "_COMMON_BASH_PATHS", ())
    monkeypatch.delenv("BUGFIX_LOCAL_SHELL", raising=False)
    with pytest.raises(ExecError) as exc:
        _resolve_local_shell()
    assert "退出码" in str(exc.value)


def test_local_runner_reports_nonzero_exit_for_unknown_command() -> None:
    """defect 的直接复现：命令不存在时退出码必须是 127，不能是 0。

    run_37d58bbb9c544605 的 reproduce 节点 8 步全部 ``exit_code=0`` 而 stderr
    是 ``run: command not found``，判据据此认为「执行过」，于是 8 步一步没到设备
    却报了 8/8。
    """
    runner = ShellRunner(_local_target())
    result = runner.run("nosuchcmd_bugfix_probe", timeout=60)
    assert result.exit_code == 127, f"stderr={result.stderr!r}"
    assert "command not found" in result.stderr or "not found" in result.stderr


# --------------------------------------------------------------------------
# 锁住 ISSUE-EXEC-PYTHONHOME-1：平台自己的解释器环境不能带进用户脚本
# --------------------------------------------------------------------------


def test_child_env_drops_interpreter_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """父进程带进来的 PYTHONHOME 一族必须被子进程环境剔除。"""
    monkeypatch.setenv("PYTHONHOME", r"C:\uv\python\cpython-3.12")
    monkeypatch.setenv("PYTHONPATH", r"C:\uv\python\cpython-3.12\Lib")
    monkeypatch.setenv("PYTHONSTARTUP", r"C:\startup.py")
    monkeypatch.setenv("UV_INTERNAL__PYTHONHOME", r"C:\uv\python\cpython-3.12")
    monkeypatch.setenv("BUGFIX_KEEP_ME", "yes")

    env = _sanitized_env()
    for gone in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "UV_INTERNAL__PYTHONHOME"):
        assert gone not in env, f"{gone} 不该被继承"
    assert env["BUGFIX_KEEP_ME"] == "yes", "无关变量必须原样保留"


def test_local_runner_does_not_inherit_pythonhome(monkeypatch: pytest.MonkeyPatch) -> None:
    """真跑一次：脚本里读到的 ``$PYTHONHOME`` 必须是空。"""
    monkeypatch.setenv("PYTHONHOME", r"C:\uv\python\cpython-3.12")
    runner = ShellRunner(_local_target())
    result = runner.run('echo "PH=[$PYTHONHOME]"', timeout=60)
    assert result.exit_code == 0
    assert "PH=[]" in result.stdout


# --------------------------------------------------------------------------
# 输出边界标记：登录 shell 打 MOTD 也不能污染 stdout（ISSUE-GIT-MOTD-1）
# --------------------------------------------------------------------------


def test_strip_marks_keeps_only_command_output() -> None:
    """MOTD 与提示符都在标记之外，只有标记之间的内容算命令输出。"""
    banner = (
        "System information as of time: Sat Nov 28 01:31:26 PM CST 2026\n"
        "System load: 2.29\n"
    )
    raw = (
        banner
        + "@@BUGFIX-OUTPUT-BEGIN@@\n"
        + "04385b26910bf3b36760706463127409876df2eb\n"
        + "@@BUGFIX-OUTPUT-END@@\n"
        + "logout\n"
    )
    # 命令自己输出的尾换行必须保留（否则 `echo out` 与 `printf out` 无法区分）
    assert _strip_marks(raw) == "04385b26910bf3b36760706463127409876df2eb\n"


def test_strip_marks_without_marks_returns_input_unchanged() -> None:
    """没有标记时不能吞内容：``login_shell="none"`` 和旧对端都没有标记。"""
    assert _strip_marks("plain output\n") == "plain output\n"


def test_strip_marks_without_end_mark_keeps_everything_after_begin() -> None:
    """命令把对端打断（无结束标记）时，仍应给出标记之后的内容而不是空串。"""
    raw = "banner\n@@BUGFIX-OUTPUT-BEGIN@@\npartial\n"
    assert _strip_marks(raw) == "partial\n"


def test_marks_flow_preserves_exit_code_and_pipefail() -> None:
    """带标记后退出码与 ``pipefail`` 语义必须一字不差地保住。"""
    runner = ShellRunner(_local_target())
    assert runner.run("true").exit_code == 0
    assert runner.run("false").exit_code == 1
    assert runner.run("exit 42").exit_code == 42
    # pipefail 生效：左端失败时整条管道失败
    assert runner.run("false | true").exit_code == 1


def test_marks_flow_keeps_stdout_and_stderr_apart() -> None:
    runner = ShellRunner(_local_target())
    r = runner.run("echo out; echo err >&2")
    assert r.stdout == "out\n"
    assert r.stderr == "err\n"


def test_marks_flow_still_returns_97_for_missing_workdir() -> None:
    """``cd <wd> || exit 97`` 的 infra 失败码必须穿过标记层。"""
    runner = ShellRunner(_local_target())
    assert runner.run("pwd", workdir="/no/such/dir/for/sure").exit_code == 97


def test_marks_are_not_added_in_none_mode() -> None:
    """``none`` 模式下没有 shell 执行 ``printf``，不能加标记。"""
    runner = ShellRunner(_ssh_target(login_shell=LOGIN_SHELL_NONE))
    assert _remote_command(runner, "show version") == "show version"
    assert "@@BUGFIX-OUTPUT-BEGIN@@" not in _remote_command(runner, "show version")


def test_run_strips_login_banner_from_real_output(monkeypatch) -> None:
    """端到端：对端先打 MOTD 再给命令输出时，``run()`` 只留下命令自己的输出。

    这是 ISSUE-GIT-MOTD-1 的真实场景——编译机 ``/etc/profile`` 会打印
    ``System information as of time: ...``，而 ``_rev_parse`` 取首行当 commit。
    这里用假进程直接返回「MOTD + 标记内输出」，锁死 ``run()`` 必须剥掉标记外内容。
    """
    import subprocess as _sp

    banner = (
        "System information as of time: Sat Nov 28 01:31:26 PM CST 2026\n"
        "System load: 2.29\n"
        "* Code Repo: http://build-host.example.internal\n"
    )
    payload = banner + "@@BUGFIX-OUTPUT-BEGIN@@\n" + "a" * 40 + "\n@@BUGFIX-OUTPUT-END@@\nbye\n"

    class _FakeProc:
        stdout = payload
        stderr = ""
        returncode = 0

    monkeypatch.setattr(_sp, "run", lambda *a, **k: _FakeProc())
    r = ShellRunner(_local_target()).run("git rev-parse HEAD")
    assert r.stdout.strip() == "a" * 40
    assert "System information" not in r.stdout
    assert "@@BUGFIX-OUTPUT" not in r.stdout


# --------------------------------------------------------------------------
# 多行脚本：尾换行必须被吞掉（ISSUE-EXEC-WRAP-NEWLINE-1）
#
# 包装是 ``printf ...; {command}; __bugfix_rc=$?; ...``。命令本身以换行结尾时，
# 拼出来就是 ``... echo done\n; __bugfix_rc=$?``，``;`` 落在行首是 bash 语法
# 错误（rc=2，报错文本只有 bash 那一行，看不出是被包装器改坏的）。
# 多行脚本恰恰是最常见形态——能力里用三引号拼的 shell 片段天然以换行结尾。
# --------------------------------------------------------------------------


def test_multiline_script_ending_with_newline_runs() -> None:
    """三引号拼出来的脚本（末尾带换行）必须能跑通，而不是 rc=2。"""
    runner = ShellRunner(_local_target())
    script = (
        "for i in 1 2 3; do\n"
        "  echo \"m=$i\"\n"
        "done\n"
    )
    result = runner.run(script, timeout=60)
    assert result.exit_code == 0, result.combined
    assert result.stdout.split() == ["m=1", "m=2", "m=3"]


def test_trailing_newline_never_produces_a_stray_semicolon() -> None:
    """包装结果里不能出现行首的 ``;``（那正是语法错误的样子）。"""
    wrapped = _wrap_with_marks("echo done\n")
    assert "\n; " not in wrapped
    assert wrapped.endswith("exit $__bugfix_rc")


def test_multiline_script_exit_code_still_propagates() -> None:
    """尾换行去掉之后，退出码语义不能被顺手改掉。"""
    runner = ShellRunner(_local_target())
    result = runner.run("echo one\necho two\nexit 43\n", timeout=60)
    assert result.exit_code == 43
    assert result.stdout == "one\ntwo\n"


def test_multiline_script_stderr_is_still_separate() -> None:
    runner = ShellRunner(_local_target())
    result = runner.run("echo out\necho err >&2\n", timeout=60)
    assert result.exit_code == 0
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"


def test_run_output_never_contains_marks() -> None:
    """真跑一次：标记不能泄漏给调用方（否则解析器仍会看到垃圾行）。"""
    r = ShellRunner(_local_target()).run("echo hello")
    assert r.stdout.strip() == "hello"
    assert "@@BUGFIX-OUTPUT" not in r.stdout
