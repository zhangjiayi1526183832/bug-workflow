"""后台任务的提交与回探（``bugfix/capabilities/_bgjob.py``）。

这一层的价值全在「进程重启后还能接回来」，所以用例盯的不是「命令跑通了」，
而是：提交真要落一个能回探的句柄、回探的四种结论不能互相混淆、读日志失败
不能顺带丢掉退出码。

``gone`` 与 ``unknown`` 的区别是这里最容易写错的一处：进程没了又没写退出码
= 被 SIGKILL 或机器重启掐掉，结果**不可知**；而 ``unknown`` 只是这次没探到
（连不上、命令失败），调用方必须继续等——把后者当结束就会白丢一份还在跑的
编译。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities import _bgjob
from bugfix.remotepaths import validate_name


class _R:
    def __init__(self, command: str, exit_code: int, stdout: str = "", stderr: str = "") -> None:
        self.command = command
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.duration_ms = 1
        self.timed_out = False
        self.truncated = False
        self.ok = exit_code == 0 and not self.timed_out

    def combined(self) -> str:
        return (self.stdout or "") + (self.stderr or "")

    def tail(self, n: int = 4000) -> str:
        return self.combined()[-n:]


class _Runner:
    """按内容路由：submit / probe / tail 各一条。"""

    def __init__(
        self,
        *,
        submit_stdout: str = _bgjob.JOB_MARK + "\n",
        submit_ok: bool = True,
        probe_stdout: str = "",
        probe_ok: bool = True,
        tail_stdout: str = "build ok\n",
        tail_ok: bool = True,
        stop_stdout: str = _bgjob._TERMED_MARK + "\n",
        raise_on: str = "",
    ) -> None:
        self.commands: list[str] = []
        self.submit_stdout = submit_stdout
        self.submit_ok = submit_ok
        self.probe_stdout = probe_stdout
        self.probe_ok = probe_ok
        self.tail_stdout = tail_stdout
        self.tail_ok = tail_ok
        self.stop_stdout = stop_stdout
        self.raise_on = raise_on

    def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
        self.commands.append(command)
        if self.raise_on and self.raise_on in command:
            raise RuntimeError("连接被重置")
        if "setsid nohup" in command:
            return _R(command, 0 if self.submit_ok else 1, self.submit_stdout, "" if self.submit_ok else "boom")
        if "kill -TERM" in command:
            return _R(command, 0, self.stop_stdout)
        if "__bugfix_job_done__" in command or "__bugfix_job_alive__" in command:
            return _R(command, 0 if self.probe_ok else 1, self.probe_stdout)
        if "tail -c" in command:
            return _R(command, 0 if self.tail_ok else 1, self.tail_stdout)
        return _R(command, 0, "")


HANDLE = {
    "log_path": "/home/u/bugfix-logs/b.log",
    "exit_path": "/home/u/bugfix-logs/b.exit",
    "pid_path": "/home/u/bugfix-logs/b.pid",
    "workdir": "/wt",
    "commands": ["bash ./build.sh s5860"],
}


# ------------------------------------------------------------------ 路径与脚本


def test_job_paths_are_absolute_and_share_one_prefix():
    paths = _bgjob.job_paths("/home/u/bugfix-logs/", "build-run1-nr1")
    assert paths == {
        "log": "/home/u/bugfix-logs/build-run1-nr1.log",
        "exit": "/home/u/bugfix-logs/build-run1-nr1.exit",
        "pid": "/home/u/bugfix-logs/build-run1-nr1.pid",
    }


def test_job_name_is_validated():
    with pytest.raises(ValueError):
        _bgjob.job_paths("/home/u", "../../etc/passwd")
    assert validate_name("build-run_1.nr") == "build-run_1.nr"


def test_submit_script_writes_pid_exit_and_stops_on_first_failure():
    """多步命令必须「任一步失败就落退出码并退出」，否则会拿后面的成功掩盖失败。"""
    script = _bgjob._script(
        ["make a", "make b"],
        workdir="/wt",
        paths={"log": "l", "exit": "/x/exit", "pid": "/x/pid"},
    )
    assert script.index("$$ > /x/pid") < script.index("cd /wt")
    assert script.count("__bugfix_rc=$?") == 2, "每条命令各一个退出码判断"
    assert script.rstrip().endswith("printf '%s\\n' 0 > /x/exit"), "全成功才写 0"


# ------------------------------------------------------------------ 提交


def test_start_job_returns_a_handle_that_can_be_probed():
    runner = _Runner()
    handle, err = _bgjob.start_job(
        runner,
        commands=["bash ./build.sh s5860"],
        workdir="/wt",
        base_dir="/home/u/bugfix-logs",
        job_name="build-run1-nr1",
    )
    assert err == ""
    assert handle["exit_path"].endswith(".exit")
    assert handle["commands"] == ["bash ./build.sh s5860"]
    submitted = runner.commands[0]
    assert "setsid nohup" in submitted and "</dev/null" in submitted
    assert _bgjob.JOB_MARK in submitted


def test_start_job_without_the_echo_mark_is_a_failure():
    """没回显标记 = 没确认接住。宁可报错，也别静默等一个可能没起来的任务。"""
    handle, err = _bgjob.start_job(
        _Runner(submit_stdout=""),
        commands=["x"],
        workdir=None,
        base_dir="/home/u/bugfix-logs",
        job_name="j",
    )
    assert handle == {}
    assert "回显标记" in err


def test_start_job_turns_a_dead_channel_into_a_readable_reason():
    handle, err = _bgjob.start_job(
        _Runner(raise_on="setsid"),
        commands=["x"],
        workdir=None,
        base_dir="/home/u/bugfix-logs",
        job_name="j",
    )
    assert handle == {}
    assert "连接被重置" in err


# ------------------------------------------------------------------ 回探


def test_probe_reports_done_with_the_real_exit_code():
    probe = _bgjob.probe_job(
        _Runner(probe_stdout=f"{_bgjob._DONE_MARK}\n2\n"), HANDLE
    )
    assert probe == {"state": "done", "exit_code": 2}


def test_probe_reports_running_while_the_pid_is_alive():
    probe = _bgjob.probe_job(_Runner(probe_stdout=f"{_bgjob._ALIVE_MARK}\n"), HANDLE)
    assert probe == {"state": "running"}


def test_probe_reports_gone_when_the_process_died_without_an_exit_code():
    """不可知的一种：不能算成功，也不能算普通失败，得单独报出来。"""
    probe = _bgjob.probe_job(_Runner(probe_stdout=f"{_bgjob._GONE_MARK}\n"), HANDLE)
    assert probe == {"state": "gone"}


def test_probe_says_unknown_instead_of_gone_when_the_channel_fails():
    """连不上 ≠ 任务结束。把 unknown 当 gone 会白丢一份还在跑的编译。"""
    assert _bgjob.probe_job(_Runner(raise_on="__bugfix_job"), HANDLE) == {"state": "unknown"}
    assert _bgjob.probe_job(_Runner(probe_ok=False), HANDLE) == {"state": "unknown"}
    assert _bgjob.probe_job(_Runner(probe_stdout="just noise\n"), HANDLE) == {"state": "unknown"}


def test_probe_without_paths_stays_unknown():
    assert _bgjob.probe_job(_Runner(), {"log_path": "l"}) == {"state": "unknown"}


# ------------------------------------------------------------------ 读日志


def test_read_log_tail_returns_the_text():
    runner = _Runner(tail_stdout="last 200 lines\n")
    assert _bgjob.read_log_tail(runner, "/home/u/bugfix-logs/b.log") == "last 200 lines\n"


def test_read_log_tail_is_empty_when_it_fails_but_does_not_raise():
    """收结果不能因为读不到日志就丢掉已经拿到的退出码。"""
    assert _bgjob.read_log_tail(_Runner(tail_ok=False), "/x/b.log") == ""
    assert _bgjob.read_log_tail(_Runner(raise_on="tail -c"), "/x/b.log") == ""
    assert _bgjob.read_log_tail(_Runner(), "") == ""


# ------------------------------------------------------------------ 终止


def test_stop_job_kills_the_whole_process_group():
    """只杀 bash 会留下 docker exec / make 继续写 build/。"""
    runner = _Runner()
    outcome = _bgjob.stop_job(runner, HANDLE)

    assert outcome["stopped"] is True
    assert outcome["state"] == "termed"
    script = runner.commands[0]
    assert 'kill -TERM -"$pid"' in script, "必须打进程组（-pid），不是单个 pid"
    assert "kill -KILL" in script, "TERM 不走就要 KILL 兜底"


def test_stop_job_escalates_to_kill_when_the_grace_period_expires():
    runner = _Runner(stop_stdout=_bgjob._KILLED_MARK + "\n")
    outcome = _bgjob.stop_job(runner, HANDLE, grace_sec=0)
    assert outcome == {"stopped": True, "state": "killed", "message": "已停止后台任务（killed）"}


def test_stop_job_says_already_when_the_task_finished_first():
    """跑完了没必要再杀，也不能报成失败。"""
    outcome = _bgjob.stop_job(_Runner(stop_stdout=_bgjob._ALREADY_MARK + "\n"), HANDLE)
    assert outcome["stopped"] is False
    assert outcome["state"] == "already"


def test_stop_job_copes_with_a_missing_or_bogus_pid_file():
    """pid 文件没写下来（提交后立刻崩）也要给个明确结论，不能卡住取消。"""
    assert _bgjob.stop_job(_Runner(stop_stdout=_bgjob._NO_PID_MARK + "\n"), HANDLE)["state"] == "nopid"
    assert _bgjob.stop_job(_Runner(), {"log_path": "l"})["state"] == "nopid"
    unreadable = _bgjob.stop_job(_Runner(stop_stdout="just noise\n"), HANDLE)
    assert unreadable["state"] == "unknown"
    assert unreadable["stopped"] is False


def test_stop_job_turns_a_dead_channel_into_a_readable_reason():
    outcome = _bgjob.stop_job(_Runner(raise_on="kill -TERM"), HANDLE)
    assert outcome["state"] == "unknown"
    assert "连接被重置" in outcome["message"]
