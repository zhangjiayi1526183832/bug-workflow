"""`deploy.run` 的 verify_cmd 也要等设备起来（ISSUE-DEPLOY-RTRMGR-1）。

真刷机 dut3 时踩到的：`echo __bugfix_ready__` 第 1 次探测就通了，但
`cli -c 'show version'` 报 `Rtrmgr is not ready`——PICOS 的 ssh 早就恢复，
而 CLI 要等 rtrmgr 把配置加载完（实测约 4 分钟）。

只等 shell 的话，**每次真刷机都必然判「部署失败」**，而失败原因是「设备在
正常启动」。这比「没等到」更糟：它给出一个看起来像排查起点的错误码
（`DEPLOY_VERIFY_FAILED`），让人去查刷机是不是坏了。

这些用例锁住三件事：
1. 设备报「还在起」时继续等，而不是立刻失败；
2. 等到次数上限仍不就绪，才判失败（且失败信息里能看出「等过」）；
3. 真失败（如刷坏了、命令不存在）不许被当成「慢启动」无限等下去。
"""

from __future__ import annotations

from typing import Any

import pytest

from bugfix.capabilities import deploy as deploy_mod
from bugfix.capabilities.deploy import DeployRunCapability, _verify_pending
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext, CapabilityResult


def _res(exit_code: int, stdout: str = "", stderr: str = "") -> ExecResult:
    return ExecResult(
        command="x",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
        timed_out=False,
        truncated=False,
        target_key="t",
    )


# ---------------------------------------------------------------- 纯函数


@pytest.mark.parametrize(
    "stdout,stderr",
    [
        ("Rtrmgr is not ready", ""),
        ("", "Command failed: rtrmgr is loading configuration, shell can't login now"),
        ("Failed to register with router manager", ""),
        ("The PICOS CLI can only be launched in L2/L3 Mode.", ""),
        ("ssh: connect to host x port 22: Connection refused", ""),
        # 刷机重启窗口实测：不是「拒绝」而是干脆不回（dut3 第二次刷机，
        # verify exit=255）。这条不认，就等于把「正在重启」判成「刷坏了」。
        ("", "ssh: connect to host x port 22: Connection timed out"),
        ("", ""),
    ],
)
def test_pending_outputs_are_recognised(stdout: str, stderr: str) -> None:
    """设备「在起」的几种回显都要认出来。

    实测原文有两种写法（`Rtrmgr` / `rtrmgr`），所以按小写比较；
    空输出也算在起——ssh 层刚通、命令还没真正执行。
    """
    assert _verify_pending(_res(1, stdout, stderr)) is True


@pytest.mark.parametrize(
    "stdout",
    [
        "bash: nosuchtool: command not found",
        "Permission denied (publickey,password)",
        "syntax error: Element 'protcols' does not exist",
    ],
)
def test_real_failures_are_not_treated_as_starting_up(stdout: str) -> None:
    """真失败不许被当成慢启动。

    判错方向的代价不对称：把真失败当慢启动，会白等 N 轮再报同一个错误
    （只是晚几分钟）；把慢启动当真失败，是每次刷机都误报。所以这里宁可
    只认几个明确的「在起」字样，其余一律当失败。
    """
    assert _verify_pending(_res(1, stdout)) is False


def test_success_is_never_pending() -> None:
    """退出码 0 不进「等不等」的判断——那是版本比对的事。"""
    assert _verify_pending(_res(0, "Rtrmgr is not ready")) is False


# ---------------------------------------------------------------- 端到端


class _Decoy:
    """控制机通道的替身：pull 模式下它一次都不该被调用。

    `deploy.py` 在 `method == "pull"` 时会断言 `verify_runner is runner` 为假
    （否则报 `MISSING_DEVICE_CHANNEL`——「下载命令发给控制机」只会把文件拉到
    控制机，而不是设备）。所以两个通道必须是不同对象，且这个对象被调用就报错，
    顺手锁住「pull 全程只走设备通道」。
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, command: str, **kwargs: Any) -> ExecResult:
        self.calls.append(command)
        raise AssertionError(f"pull 模式不该用控制机通道，却收到：{command!r}")


class _Recorder:
    """设备通道替身：按命令前缀给固定回显，`verify_cmd` 按顺序消耗。"""

    def __init__(self, verify_results: list[ExecResult]) -> None:
        self.verify_results = list(verify_results)
        self.verify_calls = 0
        self.calls: list[str] = []
        self.sleeps: list[float] = []

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,  # noqa: ARG002
        workdir: str | None = None,  # noqa: ARG002
        env: dict[str, str] | None = None,  # noqa: ARG002
        check_ssh: bool = True,  # noqa: ARG002
    ) -> ExecResult:
        self.calls.append(command)
        if command.startswith("curl "):
            return _res(0)                                     # 拉包
        if command.startswith("setsid nohup"):                 # 后台化的刷机命令
            return _res(0, "__bugfix_upgrade_started__\n")
        if command.startswith("echo __bugfix_ready__"):        # ssh/shell 恢复探测
            return _res(0, "__bugfix_ready__\n")
        if "show version" in command:                          # 业务层就绪探测
            index = min(self.verify_calls, len(self.verify_results) - 1)
            self.verify_calls += 1
            return self.verify_results[index]
        return _res(0)

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _ctx(tmp_path: Any) -> CapabilityContext:
    return CapabilityContext(
        run_id="r1",
        node_run_id="n1",
        node_key="deploy",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=tmp_path,
        workdir=None,
        log=lambda *a, **k: None,
        context={},
    )


VERSION_OUT = (
    "Model                         : S5860-48XMG-U\n"
    "Software Version              : 9.8.7-bugfix-run_x-EC1/e170686def\n"
)


def _run(tmp_path: Any, recorder: _Recorder, **overrides: Any) -> CapabilityResult:
    params: dict[str, Any] = {
        "device": "dut3",
        "device_host": "192.0.2.23",
        "artifact": "PicOS.bin",
        "source_url": "http://192.0.2.16/vic/PicOS.bin",
        "dest": "/data/PicOS.bin",
        "method": "pull",
        "verify_cmd": "cli -c 'show version'",
        "expect_version": "9.8.7-bugfix-run_x-EC1/e170686def",
        "reconnect_wait_sec": 1,
        "reconnect_attempts": 3,
        "__runner__": _Decoy(),
        "__verify_runner__": recorder,
        "__sleep__": recorder,
        **overrides,
    }
    return DeployRunCapability().run(_ctx(tmp_path), params)


def test_device_that_is_still_booting_gets_waited_for(tmp_path: Any) -> None:
    """先报 Rtrmgr not ready、再正常：应判成功，而不是失败。

    这是 dut3 真刷机的实际序列。修前这里立刻返回 `DEPLOY_VERIFY_FAILED`，
    让「刷机成功 + 设备正在启动」看起来像刷坏了。
    """
    recorder = _Recorder([
        _res(1, "Rtrmgr is not ready"),
        _res(1, "Failed to register with router manager process"),
        _res(0, VERSION_OUT),
    ])
    result = _run(tmp_path, recorder)

    assert result.ok is True, result.error
    assert result.outputs["verify_attempts_used"] == 3
    assert "e170686def" in str(result.outputs["verify_output"])
    assert recorder.sleeps, "等设备起来时必须真的睡过，不能忙等"


def test_giving_up_says_how_many_times_it_tried(tmp_path: Any) -> None:
    """等到上限仍不就绪 -> 失败，且信息里能看出「等过几轮」。

    没有这个数字，「设备起来要 5 分钟，你只等 3 分钟」和「刷坏了」在报告里
    长得一模一样。
    """
    recorder = _Recorder([_res(1, "Rtrmgr is not ready")] * 10)
    result = _run(tmp_path, recorder, reconnect_attempts=3)

    assert result.ok is False
    assert result.error.code == "DEPLOY_VERIFY_FAILED"
    assert result.error.details["verify_attempts_used"] == 3
    assert "Rtrmgr" in (result.error.message if result.error else "")


def test_a_real_failure_fails_on_the_first_verify(tmp_path: Any) -> None:
    """不是「在起」的错误必须立刻失败，不许白等。"""
    recorder = _Recorder([_res(1, "bash: cli: command not found")])
    result = _run(tmp_path, recorder, reconnect_attempts=5)

    assert result.ok is False
    assert result.error.details["verify_attempts_used"] == 1
    assert recorder.verify_calls == 1, "真失败不该再消耗第二次探测"


def test_waiting_is_bounded_by_reconnect_attempts(tmp_path: Any) -> None:
    """等待次数用 `reconnect_attempts`，不另立没人配的参数。

    刷机等待与就绪等待是同一件事的两个阶段，各配一个参数必然出现
    「一个调了另一个没调」的半配置状态。
    """
    recorder = _Recorder([_res(1, "Rtrmgr is not ready")] * 10)
    result = _run(tmp_path, recorder, reconnect_attempts=2)
    assert result.ok is False
    assert result.error.details["verify_attempts_used"] == 2
