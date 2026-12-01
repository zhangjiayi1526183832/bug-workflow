"""远端落盘位置：不许落 ``/tmp``，必须落登录用户家目录。

为什么这件事值得单独一组用例
----------------------------
`/tmp` 在开发机上用着没问题，问题只在**共享服务器**上才显形：名字会撞、系统
会清理、容量算别人的。这类缺陷在单机上永远测不出来，而它造成的损失是证据
在审查前就没了——所以要用用例把「路径长什么样」直接钉住，而不是等部署到
实验服上再发现。

另有一部分用例守的是**展开**：目录默认写成 ``$HOME/...``，而后续读文件、删除
、重定向都要经过 ``shlex.quote``，单引号会抑制展开。所以真正的做法是先用
``prepare()`` 把目录建出来并回传绝对路径。这一层如果退化成「直接把含 $HOME
的串塞给 shell」，日志会落到一个名字就叫 ``$HOME`` 的目录里，而报错是
「文件不存在」——极难排查，因此每一步都要有断言。
"""

from __future__ import annotations

from typing import Any

import pytest

from bugfix import remotepaths
from bugfix.capabilities._exec import ExecResult


def _exec(
    command: str,
    *,
    exit_code: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
        timed_out=False,
        truncated=False,
        target_key="t",
    )


class _Runner:
    """记录命令、按需返回结果。"""

    def __init__(self, result: ExecResult | None = None) -> None:
        self.result = result
        self.commands: list[str] = []

    def run(self, command: str, **_kwargs: Any) -> ExecResult:
        self.commands.append(command)
        if self.result is not None:
            return self.result
        return _exec(command, stdout="/home/tester/bugfix-logs\n")


@pytest.fixture(autouse=True)
def _default_remote_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """每例都从默认值开始，不受开发机 ``.env`` 影响。"""
    monkeypatch.delenv(remotepaths.REMOTE_DIR_ENV, raising=False)


# --------------------------------------------------------------------------
# 默认值本身
# --------------------------------------------------------------------------


def test_default_dir_lives_under_the_login_users_home() -> None:
    assert remotepaths.remote_dir() == "$HOME/bugfix-logs"


def test_no_default_path_ever_points_at_tmp() -> None:
    """默认路径里不许出现 /tmp —— 这是本组用例存在的理由。"""
    assert "/tmp" not in remotepaths.remote_dir()
    assert "/tmp" not in remotepaths.remote_file("bugfix_capture.pcap")
    assert "/tmp" not in remotepaths.remote_file("bugfix-upgrade.log")


def test_remote_file_joins_dir_and_name() -> None:
    assert remotepaths.remote_file("cap.pcap") == "$HOME/bugfix-logs/cap.pcap"


def test_env_var_overrides_the_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(remotepaths.REMOTE_DIR_ENV, "$HOME/runs/bugfix")
    assert remotepaths.remote_dir() == "$HOME/runs/bugfix"
    assert remotepaths.remote_file("x.log") == "$HOME/runs/bugfix/x.log"


def test_tilde_is_translated_because_quotes_stop_its_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``~`` 被引号包住就是字面量；统一换成 ``$HOME`` 才能安全加引号。"""
    monkeypatch.setenv(remotepaths.REMOTE_DIR_ENV, "~/bugfix-logs")
    assert remotepaths.remote_dir() == "$HOME/bugfix-logs"
    monkeypatch.setenv(remotepaths.REMOTE_DIR_ENV, "~")
    assert remotepaths.remote_dir() == "$HOME"


def test_trailing_slash_does_not_produce_a_double_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(remotepaths.REMOTE_DIR_ENV, "$HOME/logs/")
    assert remotepaths.remote_file("a.pcap") == "$HOME/logs/a.pcap"


def test_empty_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(remotepaths.REMOTE_DIR_ENV, "   ")
    assert remotepaths.remote_dir() == "$HOME/bugfix-logs"


# --------------------------------------------------------------------------
# 文件名校验
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["cap.pcap", "a-b_c.log", "run1.txt"])
def test_valid_names_are_accepted(name: str) -> None:
    assert remotepaths.validate_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        " with space.pcap",
        "a/b.pcap",          # 换目录，等于绕过 BUGFIX_REMOTE_DIR
        "../escape.pcap",    # 同上
        "a;rm -rf x.pcap",   # shell 元字符
        "a'b.pcap",
        'a"b.pcap',
        ".hidden",           # 以符号开头
    ],
)
def test_dangerous_names_are_rejected(name: str) -> None:
    """路径要交给 shell，转义规则依赖上下文 —— 直接拒比事后排查便宜。"""
    with pytest.raises(ValueError):
        remotepaths.validate_name(name)


# --------------------------------------------------------------------------
# prepare：建目录 + 回传绝对路径
# --------------------------------------------------------------------------


def test_prepare_creates_the_dir_and_returns_the_absolute_path() -> None:
    runner = _Runner(_exec("", stdout="/home/tester/bugfix-logs\n"))
    path, error = remotepaths.prepare(runner)
    assert error == ""
    assert path == "/home/tester/bugfix-logs"
    sent = runner.commands[0]
    assert sent.startswith("mkdir -p ")
    # $HOME 必须在**双引号**里：单引号会抑制展开
    assert '"$HOME/bugfix-logs"' in sent
    assert " && cd " in sent and sent.endswith("pwd")


def test_prepare_takes_the_last_line_because_motd_may_precede_it() -> None:
    """远端登录脚本会往 stdout 打 MOTD，路径不是第一行。"""
    runner = _Runner(_exec("", stdout="System load: 2.29\n/home/tester/bugfix-logs\n"))
    path, error = remotepaths.prepare(runner)
    assert error == "" and path == "/home/tester/bugfix-logs"


def test_prepare_failure_is_reported_not_raised() -> None:
    """调用方要按自己的语义决定整体失败还是仅跳过，所以这里不抛。"""
    runner = _Runner(_exec("", exit_code=1, stderr="Permission denied"))
    path, error = remotepaths.prepare(runner)
    assert path == ""
    assert "Permission denied" in error


def test_prepare_rejects_a_relative_path_because_cd_did_not_take_effect() -> None:
    runner = _Runner(_exec("", stdout="bugfix-logs\n"))
    path, error = remotepaths.prepare(runner)
    assert path == ""
    assert "不是绝对路径" in error


def test_prepare_rejects_empty_output() -> None:
    runner = _Runner(_exec("", stdout="\n"))
    path, error = remotepaths.prepare(runner)
    assert path == ""
    assert "没有回显路径" in error
