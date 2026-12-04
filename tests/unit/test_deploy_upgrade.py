"""deploy.run 的刷机路径：提交升级 → 定时探测 ssh → 回读版本。

为什么这些用例必须存在（对应 docs/HARNESS_INTEGRATION.md「刷机」一节）：

1. `sudo upgrade <bin>` 在 ssh 会话里**必然断开连接**——设备会重启。若把这件事
   当失败，刷机就永远失败；若把它当成功而不验证，刷失败也报成功。两个方向都错，
   所以必须有「提交 + 等回来 + 回读」三段，且每段的判据都要被用例锁住。
2. 「等 5 分钟 × 最多 6 次」在真实跑一次要 30 分钟。所以 `deploy.run` 接受
   `__sleep__` 注入，用例里只记录「想等多久」，不真的睡。这条通道本身也要锁——
   否则以后有人加了别的 sleep 调用，用例会真的挂 30 分钟。
3. 厂商的 `/usr/sbin/upgrade` 在 ssh 会话里可能**前台 `sleep 1800`**（设备上
   `upgrade-functions:463`），而 deploy 节点超时恰好也是 1800 秒。所以刷机命令
   默认会被包成 `setsid nohup ... &` 提交形式（见 ISSUE-UPGRADE-FOREGROUND-SLEEP-1）。
   用例里的命令路由因此按 **`setsid nohup`** 前缀匹配，而不是用户写的原文——
   这也是「后台化真的生效了」的第一道证据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities.deploy import (
    DEFAULT_RECONNECT_ATTEMPTS,
    DEFAULT_RECONNECT_WAIT_SEC,
    RECONNECT_PROBE_CMD,
    DeployRunCapability,
    budget_conflict,
)
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext, EvidenceType


def _exec(command: str, *, stdout: str = "", stderr: str = "", code: int = 0) -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
        timed_out=False,
        truncated=False,
        target_key="t",
    )


#: 假设备上「准备日志目录」那一步回显的绝对路径。
#:
#: 这一步真实存在：`deploy` 提交刷机前要先把日志目录建好并拿到**绝对路径**
#: （`$HOME` 之类的写法在 shell 重定向里被引号包住就不展开）。替身必须回一个
#: 绝对路径，否则 `prepare()` 判定「cd 没生效」并拒绝提交。
PREPARED_DIR = "/home/tester/bugfix-logs"


def _is_prepare(command: str) -> bool:
    return command.startswith("mkdir -p ")


class _Recorder:
    """按命令前缀挑响应，并记录每条命令与每次 sleep。"""

    def __init__(self, table: dict[str, ExecResult], default: ExecResult) -> None:
        self.table = table
        self.default = default
        self.calls: list[tuple[str, int | None, str | None]] = []
        self.sleeps: list[float] = []
        #: `mkdir -p ... && cd ... && pwd` 的回显。改成 "" 可模拟目录不可用。
        self.prepared_dir = PREPARED_DIR

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        check_ssh: bool = True,
    ) -> ExecResult:
        self.calls.append((command, timeout, workdir))
        if _is_prepare(command):
            # 允许用例通过 self.table 覆盖（例如模拟建目录失败）
            for prefix, result in self.table.items():
                if _is_prepare(prefix) and command.startswith(prefix):
                    return result
            return _exec(command, stdout=self.prepared_dir + "\n")
        for prefix, result in self.table.items():
            if command.startswith(prefix):
                return result
        return self.default

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


class _Decoy:
    """控制机通道的替身：pull 模式下它一次都不该被调用。

    为什么要有这个东西：`method == "pull"` 时 `deploy.py` 会断言
    `verify_runner is runner` 为假（否则报 MISSING_DEVICE_CHANNEL，因为
    「下载命令发给控制机」只会把文件拉到控制机）。用例里如果给两个通道塞同一个
    对象，这条断言必然成立，全部用例一起被拒——第一版就是这么错的。

    所以这里给控制机通道一个独立对象，并且**被调用就报错**：既绕开 `is` 判等，
    又顺手锁住「pull 全程只用设备通道」这件事。
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, command: str, **kwargs: Any) -> ExecResult:
        self.calls.append(command)
        raise AssertionError(
            f"pull 模式不该把命令发给控制机通道，却收到了：{command!r}"
        )


class _SequenceRunner(_Recorder):
    """探测命令按顺序返回不同结果：用来造「第三次才回来」。"""

    def __init__(
        self,
        table: dict[str, ExecResult],
        default: ExecResult,
        probe_results: list[ExecResult],
    ) -> None:
        super().__init__(table, default)
        self.probe_results = list(probe_results)
        self.probe_calls = 0

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        check_ssh: bool = True,
    ) -> ExecResult:
        self.calls.append((command, timeout, workdir))
        if _is_prepare(command):
            return _exec(command, stdout=self.prepared_dir + "\n")
        if command == RECONNECT_PROBE_CMD:
            index = min(self.probe_calls, len(self.probe_results) - 1)
            self.probe_calls += 1
            return self.probe_results[index]
        for prefix, result in self.table.items():
            if command.startswith(prefix):
                return result
        return self.default


class _Ctx(CapabilityContext):
    pass


def _ctx(tmp_path: Path) -> _Ctx:
    captured: list[tuple[str, str]] = []
    return _Ctx(
        run_id="run1",
        node_run_id="nr1",
        node_key="deploy",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=tmp_path,
        workdir=None,
        log=lambda level, message: captured.append((level, message)),
        context={},
    )


def _base_params(recorder: Any) -> dict[str, Any]:
    """刷机场景的公共参数：pull 部署 + 刷机 + 回读版本。

    `__runner__`（控制机通道）与 `__verify_runner__`（设备通道）必须是**两个不同
    对象**：`deploy.py` 在 pull 模式下要靠 `verify_runner is runner` 判「下载命令
    会不会发到控制机」。给同一个对象会被判成 MISSING_DEVICE_CHANNEL。
    """
    return {
        "device": "dut3",
        "method": "pull",
        "source_url": "http://build/vic/PicOS.bin",
        "dest": "/data/PicOS.bin",
        "verify_cmd": "show version",
        "expect_version": "9.8.7",
        "upgrade_cmd": "sudo upgrade /data/PicOS.bin",
        "__runner__": _Decoy(),
        "__verify_runner__": recorder,
        "__sleep__": recorder,
    }


VERSION_OK = _exec(
    "show version", stdout="Software Version : 9.8.7-main-abc\n", code=0
)


# --------------------------------------------------------------------------
# 常量本身就是契约：改了要让用例红
# --------------------------------------------------------------------------


def test_reconnect_defaults_match_the_documented_policy() -> None:
    """5 分钟 × 6 次是写进文档的约定，不能被悄悄改掉。"""
    assert DEFAULT_RECONNECT_WAIT_SEC == 300
    assert DEFAULT_RECONNECT_ATTEMPTS == 6
    assert RECONNECT_PROBE_CMD == "echo __bugfix_ready__"


# --------------------------------------------------------------------------
# 正常路径：刷机 → 断开 → 探测到恢复 → 回读版本
# --------------------------------------------------------------------------


def test_upgrade_disconnect_then_reconnect_then_version_read(tmp_path: Path) -> None:
    """刷机把连接掐断是预期症状；探测到恢复后必须继续回读版本。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", stdout="", code=0),
            "setsid nohup": _exec(
                "sudo upgrade",
                stderr="client_loop: send disconnect: Connection reset",
                code=255,
            ),
            "show version": VERSION_OK,
        },
        default=_exec("echo __bugfix_ready__", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert result.ok, result.error
    out = result.outputs
    assert out["upgrade_command"] == "sudo upgrade /data/PicOS.bin"
    assert out["upgrade_submitted"] is True
    assert out["reconnected"] is True
    # 第一次探测就回来了，所以只等了一次
    assert out["reconnect_attempts_used"] == 1
    assert recorder.sleeps == [DEFAULT_RECONNECT_WAIT_SEC]
    # 版本必须真的回读到了
    assert "9.8.7" in out["verify_output"]
    assert "9.8.7" in out["deployed_version"]


def test_upgrade_clean_exit_is_also_accepted(tmp_path: Path) -> None:
    """有些平台刷机是同步的，命令干净退出也是「已提交」。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            # 后台化提交成功的样子：包装跑完、回显了提交标记
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))
    assert result.ok, result.error
    assert result.outputs["upgrade_submitted"] is True


def test_reconnect_keeps_trying_until_the_device_answers(tmp_path: Path) -> None:
    """设备第 3 次才回来：前两次必须继续探，不能第一次失败就放弃。"""
    down = _exec("probe", stderr="ssh: connect to host x port 22: Connection refused", code=255)
    up = _exec("probe", stdout="__bugfix_ready__\n", code=0)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down, down, up],
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert result.ok, result.error
    assert result.outputs["reconnect_attempts_used"] == 3
    assert recorder.sleeps == [DEFAULT_RECONNECT_WAIT_SEC] * 3
    assert result.outputs["reconnect_waited_sec"] == 3 * DEFAULT_RECONNECT_WAIT_SEC


# --------------------------------------------------------------------------
# 失败路径：每条都要有自己的错误码，不能都报 DEPLOY_FAILED
# --------------------------------------------------------------------------


def test_device_never_comes_back_after_all_attempts(tmp_path: Path) -> None:
    """6 次都探不到 → DEVICE_NOT_BACK，且报出用了几次、等了多少秒。"""
    down = _exec("probe", stderr="ssh: connect to host x port 22: Connection refused", code=255)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down],
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "DEVICE_NOT_BACK"
    assert result.error.retryable is False
    details = result.error.details
    assert details["reconnect_attempts_used"] == DEFAULT_RECONNECT_ATTEMPTS
    assert details["reconnect_waited_sec"] == DEFAULT_RECONNECT_ATTEMPTS * DEFAULT_RECONNECT_WAIT_SEC
    # 6 次就停，不能无限探
    assert len(recorder.sleeps) == DEFAULT_RECONNECT_ATTEMPTS


def test_upgrade_command_error_is_not_treated_as_success(tmp_path: Path) -> None:
    """刷机命令真报错（不是断连）→ UPGRADE_FAILED，且不能进探测循环。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade",
                stdout="The image format is wrong.\nUpgrade aborts.\n",
                code=1,
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert not result.ok
    assert result.error.code == "UPGRADE_FAILED"
    assert result.error.retryable is False
    # 没有进探测循环：一次都没睡
    assert recorder.sleeps == []


def test_probe_without_marker_is_not_counted_as_recovered(tmp_path: Path) -> None:
    """退出码 0 但回显里没有标记 → 不算恢复（设备刚起、shell 还没准备好）。"""
    empty = _exec("probe", stdout="", code=0)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[empty],
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))
    assert not result.ok
    assert result.error.code == "DEVICE_NOT_BACK"


# --------------------------------------------------------------------------
# 没给 upgrade_cmd 时行为必须和以前一模一样（向后兼容）
# --------------------------------------------------------------------------


def test_without_upgrade_cmd_nothing_changes(tmp_path: Path) -> None:
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
    )
    params = _base_params(recorder)
    params.pop("upgrade_cmd")
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert result.ok, result.error
    out = result.outputs
    assert out["upgrade_command"] is None
    assert out["upgrade_submitted"] is None
    assert out["reconnected"] is None
    assert out["reconnect_attempts_used"] == 0
    # 一次都没睡
    assert recorder.sleeps == []
    # 也没有发过探测命令
    assert all("__bugfix_ready__" not in c[0] for c in recorder.calls)


# --------------------------------------------------------------------------
# 间隔与次数可覆盖：真机调试时不想等 5 分钟
# --------------------------------------------------------------------------


def test_wait_and_attempts_can_be_overridden(tmp_path: Path) -> None:
    down = _exec("probe", stderr="Connection refused", code=255)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down],
    )
    params = _base_params(recorder)
    params["reconnect_wait_sec"] = 5
    params["reconnect_attempts"] = 2
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert not result.ok
    assert recorder.sleeps == [5, 5]
    assert result.error.details["reconnect_attempts_used"] == 2


def test_invalid_reconnect_values_fall_back_to_defaults(tmp_path: Path) -> None:
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    params = _base_params(recorder)
    params["reconnect_wait_sec"] = "not-a-number"
    params["reconnect_attempts"] = 0  # 0 次等于不探测，没有意义 → 用默认
    result = DeployRunCapability().run(_ctx(tmp_path), params)
    assert result.ok, result.error
    assert recorder.sleeps == [DEFAULT_RECONNECT_WAIT_SEC]


# --------------------------------------------------------------------------
# 探测窗口 vs 节点超时（ISSUE-BUILD-NODE-BUDGET-1 第②条）
#
# 两个参数各自独立取值时，「等到一半被节点超时砍掉」会被报成 DEVICE_NOT_BACK，
# 于是人跑去查设备。这一节锁住「平台至少要把冲突指出来」。
# --------------------------------------------------------------------------


def test_budget_conflict_is_silent_when_window_fits() -> None:
    """默认 300×6=1800s 与 1800s 预算就是冲突的 —— 这正是那条 ISSUE 说的场景。"""
    assert budget_conflict(1800, 300, 2) == {}
    assert budget_conflict(1800, 60, 10) == {}  # 600s < 1500s


def test_budget_conflict_reports_window_and_budget() -> None:
    conflict = budget_conflict(1800, 300, 6)
    assert conflict["reason"] == "RECONNECT_WINDOW_EXCEEDS_BUDGET"
    assert conflict["reconnect_window_sec"] == 1800
    assert conflict["timeout_sec"] == 1800
    assert "ISSUE-BUILD-NODE-BUDGET-1" in conflict["message"]
    # 边界附近也要报：1500s 已经是 1800 的 83%
    assert budget_conflict(1800, 300, 5)["reconnect_window_sec"] == 1500


def test_budget_conflict_sees_the_problem_before_waiting(tmp_path: Path) -> None:
    """冲突要在**开跑前**进日志，而不是等 30 分钟后落一句「设备没回来」。"""
    messages: list[tuple[str, str]] = []
    ctx = _ctx(tmp_path)
    ctx.log = lambda level, message: messages.append((level, message))  # type: ignore[method-assign]

    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    params = _base_params(recorder)
    params["timeout_sec"] = 600
    params["reconnect_wait_sec"] = 300
    params["reconnect_attempts"] = 6  # 1800s 窗口 > 600s 预算
    DeployRunCapability().run(ctx, params)

    warned = [m for lvl, m in messages if lvl == "warn" and "探测窗口" in m]
    assert warned, f"没有提前告警，实际日志={messages}"


def test_budget_conflict_is_attached_to_device_not_back(tmp_path: Path) -> None:
    """没等到设备回来时，失败详情要带上冲突说明，人不必自己去算。"""
    down = _exec("probe", stderr="Connection refused", code=255)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down],
    )
    params = _base_params(recorder)
    params["timeout_sec"] = 600
    params["reconnect_wait_sec"] = 300
    params["reconnect_attempts"] = 2
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert not result.ok
    assert result.error.code == "DEVICE_NOT_BACK"
    details = result.error.details or {}
    assert details["budget_conflict"]["reason"] == "RECONNECT_WINDOW_EXCEEDS_BUDGET"
    assert "ISSUE-BUILD-NODE-BUDGET-1" in result.error.message


def test_no_budget_notes_when_the_window_fits(tmp_path: Path) -> None:
    """相容时不能到处挂提示：告警一旦成为噪音就再也没人看。"""
    down = _exec("probe", stderr="Connection refused", code=255)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down],
    )
    params = _base_params(recorder)
    params["timeout_sec"] = 1800
    params["reconnect_wait_sec"] = 60
    params["reconnect_attempts"] = 3
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert not result.ok
    assert (result.error.details or {}).get("budget_conflict") is None
    assert "ISSUE-BUILD-NODE-BUDGET-1" not in result.error.message


# --------------------------------------------------------------------------
# 版本对不上时仍要判失败（刷机成功 ≠ 刷对了镜像）
# --------------------------------------------------------------------------


def test_wrong_version_after_upgrade_fails(tmp_path: Path) -> None:
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": _exec("show version", stdout="Software Version : 9.8.6-old\n"),
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert not result.ok
    assert result.error.code == "VERSION_MISMATCH"


# --------------------------------------------------------------------------
# 日志与证据：人要能从 deploy.log 复盘「第几次探到的」
# --------------------------------------------------------------------------


def test_log_records_every_probe_attempt(tmp_path: Path) -> None:
    down = _exec("probe", stderr="Connection refused", code=255)
    up = _exec("probe", stdout="__bugfix_ready__\n", code=0)
    recorder = _SequenceRunner(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec("sudo upgrade", stderr="Connection reset", code=255),
            "show version": VERSION_OK,
        },
        default=_exec("x", code=0),
        probe_results=[down, up],
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))
    assert result.ok, result.error

    log_id = result.outputs["log_artifact_id"]
    log_path = tmp_path / log_id
    text = log_path.read_text(encoding="utf-8")
    assert "(reconnect 1/6)" in text
    assert "(reconnect 2/6)" in text
    assert "设备在第 2 次探测时恢复" in text


# --------------------------------------------------------------------------
# 接线：生产定义必须真的把 inputs 送到 deploy.run 手里
# --------------------------------------------------------------------------


def test_definition_wires_upgrade_inputs_into_deploy() -> None:
    """只写能力不改 YAML，等于给了一个没人调用的开关。

    这条用例锁的是 `definitions/bug_fix.yaml` 与能力之间的接线：三个新参数必须
    出现在 deploy 节点的 params 里，并且能从 `inputs.*` 插值出来。
    """
    from bugfix.engine.expr import interpolate
    from bugfix.engine.loader import load_workflow_def
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parents[2]
    wf, _text = load_workflow_def(root / "definitions" / "bug_fix.yaml")
    params = dict(wf.nodes["deploy"].params)

    for key in ("upgrade_cmd", "reconnect_wait_sec", "reconnect_attempts"):
        assert key in params, f"deploy 节点缺少 {key}"
        assert params[key] == "{{ inputs." + key + " }}"

    filled = interpolate(
        params,
        {
            "inputs": {
                "upgrade_cmd": "sudo upgrade /data/p.bin",
                "reconnect_wait_sec": 60,
                "reconnect_attempts": 3,
            },
            "nodes": {},
            "run": {},
            "loop": {},
            "config": {},
            "env": {},
        },
    )
    assert filled["upgrade_cmd"] == "sudo upgrade /data/p.bin"
    assert filled["reconnect_wait_sec"] == 60
    assert filled["reconnect_attempts"] == 3

    # 调用方没给时必须是 None（而不是字符串 "None"），
    # 否则 `upgrade_cmd` 会被当成一条真命令发出去。
    empty = interpolate(
        params,
        {"inputs": {}, "nodes": {}, "run": {}, "loop": {}, "config": {}, "env": {}},
    )
    assert empty["upgrade_cmd"] is None
    assert empty["reconnect_wait_sec"] is None
    assert empty["reconnect_attempts"] is None


def test_none_upgrade_cmd_means_no_upgrade(tmp_path: Path) -> None:
    """插值成 None 时不能把 "None" 当命令发出去。"""
    recorder = _Recorder(
        {"curl ": _exec("curl", code=0), "show version": VERSION_OK},
        default=_exec("x", code=0),
    )
    params = _base_params(recorder)
    params["upgrade_cmd"] = None
    params["reconnect_wait_sec"] = None
    params["reconnect_attempts"] = None
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert result.ok, result.error
    assert result.outputs["upgrade_submitted"] is None
    assert all("None" not in c[0] for c in recorder.calls)


# --------------------------------------------------------------------------
# 后台化提交：厂商 upgrade 可能前台 sleep 1800，deploy 节点超时也是 1800
# --------------------------------------------------------------------------


def test_upgrade_command_is_detached_by_default(tmp_path: Path) -> None:
    """刷机命令必须被包成后台提交形式，否则前台 sleep 1800 会吃满节点超时。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    upgrade_calls = [c for c in recorder.calls if c[0].startswith("setsid nohup")]
    assert len(upgrade_calls) == 1, recorder.calls
    sent = upgrade_calls[0][0]
    # 用户的原文必须还在里面（只加包装，不改他的话）
    assert "sudo upgrade /data/PicOS.bin" in sent
    # 提交标记证据也要发
    assert "__bugfix_upgrade_started__" in sent
    # stdin 必须断开，否则 sshd 会等后台进程关管道，会话不返回
    assert "</dev/null" in sent


def test_upgrade_log_goes_under_home_not_tmp(tmp_path: Path) -> None:
    """刷机后台日志必须落在登录用户家目录，不能写 /tmp。

    `/tmp` 在开发机上用着没事，问题只在共享服务器上才显形：名字会撞、系统会
    清理、容量算别人的。发生在刷机上尤其糟——刷机失败后真正的错误在设备那份
    日志里，而它可能已经被清掉了。
    """
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert result.ok, result.error
    sent = [c[0] for c in recorder.calls if c[0].startswith("setsid nohup")][0]
    assert "/tmp" not in sent, sent
    # prepare 回传的是绝对路径，重定向必须用**它**
    assert f">{PREPARED_DIR}/bugfix-upgrade.log" in sent
    # 输出里要留一条可追的路径，出问题能直接去看
    assert result.outputs["upgrade_log_path"] == f"{PREPARED_DIR}/bugfix-upgrade.log"


def test_upgrade_is_not_submitted_when_the_log_dir_cannot_be_prepared(
    tmp_path: Path,
) -> None:
    """没有日志落点就不提交刷机：跑起来了却没有日志，等于下次只能靠猜。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "mkdir -p ": _exec(
                "mkdir", code=1, stderr="mkdir: cannot create directory"
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert not result.ok
    assert result.error.code == "UPGRADE_LOG_UNAVAILABLE"
    # 一次都不许把刷机命令发出去
    assert not any(c[0].startswith("setsid nohup") for c in recorder.calls), recorder.calls


def test_detached_upgrade_without_the_mark_is_not_accepted(tmp_path: Path) -> None:
    """exit 0 但没回显提交标记 = 包装根本没跑起来，不能当成「已提交」。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            # 干净退出但没标记：命令没被 shell 接下
            "setsid nohup": _exec("sudo upgrade", stdout="", code=0),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert not result.ok
    assert result.error.code == "UPGRADE_FAILED"


def test_disconnect_still_counts_without_the_mark(tmp_path: Path) -> None:
    """设备重启时连接先断，标记没机会打印——不能因此判刷机失败。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stderr="Connection reset", code=255
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert result.ok, result.error
    assert result.outputs["upgrade_submitted"] is True
    assert result.outputs["reconnected"] is True


def test_detach_can_be_turned_off(tmp_path: Path) -> None:
    """特殊平台（同步刷机且自带幂等）可以关掉后台化，关掉后命令按原文发。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "sudo upgrade": _exec("sudo upgrade", stdout="Upgrading...\n", code=0),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    params = _base_params(recorder)
    params["upgrade_detach"] = False
    result = DeployRunCapability().run(_ctx(tmp_path), params)

    assert result.ok, result.error
    sent = [c[0] for c in recorder.calls if "upgrade" in c[0]]
    assert sent and sent[0] == "sudo upgrade /data/PicOS.bin"
    assert not any(c.startswith("setsid") for c in sent)


def test_upgrade_command_reported_to_callers_is_the_original(tmp_path: Path) -> None:
    """报告里写的必须是用户给的命令，不是我们包装后的那串。"""
    recorder = _Recorder(
        {
            "curl ": _exec("curl", code=0),
            "setsid nohup": _exec(
                "sudo upgrade", stdout="__bugfix_upgrade_started__\n", code=0
            ),
            "show version": VERSION_OK,
        },
        default=_exec("probe", stdout="__bugfix_ready__\n", code=0),
    )
    result = DeployRunCapability().run(_ctx(tmp_path), _base_params(recorder))

    assert result.outputs["upgrade_command"] == "sudo upgrade /data/PicOS.bin"
