"""`ShellRunner` 的密码登录通道（ISSUE-EXEC-PASSWORD-1）。

背景：平台的 ssh 原来写死 `-o BatchMode=yes`，这会把**一切交互认证**关掉，
包括 `SSH_ASKPASS`。于是「只给密码的设备」永远连不上，而实验室里的机器
（编译机、交换机）恰恰常常只有密码、且不方便改 `authorized_keys`。

这里锁四件事：
  1. 不配密码时 argv 与旧行为**逐字一致**（不能为了新功能改掉默认路径）；
  2. 配了密码才关 BatchMode，并限定认证方式（否则 ssh 可能先去试公钥再失败）；
  3. 密码**不进 argv、不进 ExecResult**，只进子进程环境变量；
  4. askpass 脚本本身不含明文（否则密码会随临时文件泄露到磁盘）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from bugfix.capabilities import _exec
from bugfix.capabilities._exec import (
    _ASKPASS_ENV,
    _ASKPASS_BAT,
    _ASKPASS_SH,
    ExecError,
    ShellRunner,
)
from bugfix.contracts import TargetDef

SECRET = "sup3r-secret-pw"


def _ssh_target(**extra: object) -> TargetDef:
    return TargetDef(key="lab", kind="ssh", host="192.0.2.50", user="admin", extra=dict(extra))


def _argv(runner: ShellRunner, command: str = "echo MARK") -> list[str]:
    return runner._wrap(command, None)


# --------------------------------------------------------------- 默认路径


def test_without_password_keeps_batch_mode_and_ignores_askpass() -> None:
    """没有密码时行为必须与修复前逐字一致：仍然 BatchMode=yes。"""
    argv = _argv(ShellRunner(_ssh_target()))
    assert "-o" in argv and "BatchMode=yes" in argv
    assert "BatchMode=no" not in argv
    assert "PreferredAuthentications=password,keyboard-interactive" not in argv


def test_without_password_injects_no_askpass_env() -> None:
    runner = ShellRunner(_ssh_target())
    assert runner._password_env() == {}


# --------------------------------------------------------------- 密码通道


def test_password_switches_off_batch_mode() -> None:
    runner = ShellRunner(_ssh_target(password=SECRET))
    argv = _argv(runner)
    assert "BatchMode=no" in argv
    assert "BatchMode=yes" not in argv


def test_password_limits_auth_methods_so_ssh_does_not_try_publickey_first() -> None:
    argv = _argv(ShellRunner(_ssh_target(password=SECRET)))
    assert "PreferredAuthentications=password,keyboard-interactive" in argv
    assert "PubkeyAuthentication=no" in argv
    assert "NumberOfPasswordPrompts=1" in argv
    assert "StrictHostKeyChecking=accept-new" in argv


def test_password_never_appears_in_argv() -> None:
    """密码不能进 argv —— 进程列表对同机其他用户可见。"""
    argv = _argv(ShellRunner(_ssh_target(password=SECRET)))
    assert not any(SECRET in str(a) for a in argv)


def test_password_goes_through_a_dedicated_env_var() -> None:
    env = ShellRunner(_ssh_target(password=SECRET))._password_env()
    assert env[_ASKPASS_ENV] == SECRET
    assert env["SSH_ASKPASS_REQUIRE"] == "force"
    assert env["SSH_ASKPASS"]


def test_ssh_password_alias_is_accepted() -> None:
    """``ssh_password`` 是 ``password`` 的别名（targets.local.yaml 更易读）。"""
    runner = ShellRunner(_ssh_target(ssh_password=SECRET))
    assert runner.password == SECRET


def test_empty_password_falls_back_to_batch_mode() -> None:
    """空串等于没配：不能变成「关掉 BatchMode 但没密码」。"""
    for blank in ("", None):
        argv = _argv(ShellRunner(_ssh_target(password=blank)))
        assert "BatchMode=yes" in argv


# --------------------------------------------------------------- askpass 文件


def test_askpass_script_does_not_contain_the_password() -> None:
    """脚本只 echo 环境变量；明文留在内存与子进程环境里。"""
    runner = ShellRunner(_ssh_target(password=SECRET))
    path = runner._ensure_askpass()
    text = path.read_text(encoding="utf-8", errors="replace")
    assert SECRET not in text
    assert _ASKPASS_ENV in text


def test_askpass_uses_the_right_flavour_per_platform() -> None:
    runner = ShellRunner(_ssh_target(password=SECRET))
    name = runner._ensure_askpass().name
    if os.name == "nt":
        assert name.endswith(".bat")
    else:
        assert name.endswith(".sh")


def test_askpass_template_matches_platform_expectations() -> None:
    assert "%" in _ASKPASS_BAT and _ASKPASS_ENV in _ASKPASS_BAT
    assert _ASKPASS_SH.startswith("#!/bin/sh") and _ASKPASS_ENV in _ASKPASS_SH


def test_askpass_is_reused_within_one_runner() -> None:
    runner = ShellRunner(_ssh_target(password=SECRET))
    assert runner._ensure_askpass() == runner._ensure_askpass()


# --------------------------------------------------------------- 误用防护


def test_password_on_local_target_is_rejected() -> None:
    """local target 不存在登录，配密码说明配置错了，要早报错。"""
    with pytest.raises(ExecError, match="不需要 extra.password"):
        ShellRunner(TargetDef(key="ctl", kind="local", extra={"password": SECRET}))


def test_password_does_not_leak_into_exec_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """即便远端把密码回显出来，run() 也不该主动把它写进结果。"""
    runner = ShellRunner(_ssh_target(password=SECRET))

    class _Proc:
        stdout = "armv7l\n"
        stderr = ""
        returncode = 0

    captured: dict[str, object] = {}

    def fake_run(argv, **kwargs):  # noqa: ANN001, ANN401
        captured["argv"] = argv
        captured["env"] = kwargs.get("env") or {}
        return _Proc()

    monkeypatch.setattr(_exec.subprocess, "run", fake_run)
    res = runner.run("uname -m")
    assert res.exit_code == 0
    assert SECRET not in res.combined()
    assert SECRET not in " ".join(str(a) for a in captured["argv"])  # type: ignore[union-attr]
    assert captured["env"][_ASKPASS_ENV] == SECRET  # type: ignore[index]
