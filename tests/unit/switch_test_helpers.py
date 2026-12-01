"""switch 能力单测共用的测试替身与夹具。

单独放一个模块（名字不以 ``test_`` 开头，pytest 不会收集它），是因为 PicOS 那部分
用例已经多到需要拆文件，而 ``FakeRunner`` / ``_ctx`` 这类替身必须**只有一份**：
两个文件各抄一份的话，改了一处忘了另一处，测试就会以不同的方式解释同一个假设备，
那种不一致比少写几个用例更难发现。

所有替身都不碰网络、不碰 ssh、不写仓库外的任何路径（TEAM_SPEC 硬性规则 8）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bugfix.capabilities._exec import ExecResult
from bugfix.capabilities import switch
from bugfix.contracts import CapabilityContext


class FakeRunner:
    """按命令文本返回预设结果的假执行通道。

    ``responses`` 的值可以是 ``ExecResult``、``Exception``（抛出来模拟
    ExecError）、``bytes``，或**列表**——列表按调用次序依次取用，取完重复最后
    一项。需要列表是因为 ``show running-config`` 在一个能力里要跑两次（变更前 /
    变更后），而这两次的结果必须不同，否则 diff 永远是空的。
    """

    def __init__(self, responses: dict[str, Any] | None = None, *, default: Any = None) -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.calls: list[tuple[str, int | None]] = []
        self.uploads: list[tuple[str, str]] = []
        self._used: dict[str, int] = {}

    def run(self, command: str, *, timeout: int | None = None, **_kwargs: Any) -> ExecResult:
        self.calls.append((command, timeout))
        payload = self.responses.get(command, self.default)
        if isinstance(payload, list):
            index = min(self._used.get(command, 0), len(payload) - 1)
            self._used[command] = self._used.get(command, 0) + 1
            payload = payload[index]
        if isinstance(payload, Exception):
            raise payload
        if payload is None:
            return _exec(command, exit_code=0, stdout="")
        if isinstance(payload, ExecResult):
            return payload
        raise AssertionError(f"FakeRunner 不认识该响应类型: {payload!r}")

    def put_file(self, local_path: Any, remote_path: str, *, timeout: int | None = None) -> None:
        """记录上传动作，不碰网络。"""
        self.uploads.append((str(local_path), remote_path))

    @property
    def commands(self) -> list[str]:
        return [c for c, _ in self.calls]


def _exec(
    command: str,
    *,
    exit_code: int = 0,
    stdout: str = "",
    stderr: str = "",
    timed_out: bool = False,
) -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
        timed_out=timed_out,
        truncated=False,
        target_key="fake",
    )


def _ctx(
    tmp_path: Path,
    *,
    iteration: int = 0,
    node_key: str = "node",
) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)

    def _log(level: str, msg: str) -> None:
        pass

    return CapabilityContext(
        run_id="run1",
        node_run_id="nr1",
        node_key=node_key,
        iteration=iteration,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=_log,
        context={},
    )


def _read(ctx: CapabilityContext, rel_path: str) -> str:
    return (ctx.artifact_dir / rel_path).read_text(encoding="utf-8")


BEFORE = "hostname sw1\nvlan 10\n description old\n"
AFTER = "hostname sw1\nvlan 10\n description new\nvlan 20\n"


def _configure_params(runner: FakeRunner, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "__runner__": runner,
        "device": "lab-sw1",
        "commands": ["set vlan 10 description new"],
        "dry_run": False,
        "confirm": switch.CONFIRM_TOKEN,
    }
    params.update(overrides)
    return params


def _picos_snapshot_script() -> str:
    return switch.build_picos_script(
        "config", [switch.DEFAULT_PICOS_SNAPSHOT_COMMAND]
    )


def _cli_stdout(*config_lines: str) -> str:
    """模拟真机 ``cli -c`` 的整段回显：横幅 + ``Execute command:`` 标记 + 配置行。

    真机实测（S3410-48TS-P / 9.8.7）每次执行都会回显 ``Execute command: <cmd>``，
    所以测试里必须带上它——否则能力会（正确地）判定「CLI 通道没通」。
    """
    body = "\n".join(config_lines)
    return (
        "Synchronizing configuration...OK.\n"
        "Welcome to PICOS\n"
        "admin@PICOS> \n"
        "Execute command: configure.\n"
        "admin@PICOS# \n"
        "Execute command: show | display set.\n"
        f"{body}\n"
        "admin@PICOS# \n"
    )


def _picos_params(runner: FakeRunner, **overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "__runner__": runner,
        "device": "lab-sw1",
        "commands": ["set vlans vlan10 vlan-id 10", "commit"],
        "dry_run": False,
        "confirm": switch.CONFIRM_TOKEN,
    }
    params.update(overrides)
    return params


def _gdb_check_script() -> str:
    # 与实现保持一致：不吞退出码（吞了「没装」就永远是 exit=0）
    return "command -v gdb && gdb --version 2>&1 | head -n 2"


def _ctx_with_locks(
    tmp_path: Path, locks: dict[str, dict[str, Any]], *, run_id: str = "run1"
) -> CapabilityContext:
    """构造带 ``device_locks`` 抄本的上下文（引擎注入的只读快照）。

    抄本是引擎在 ``_acquire_device`` 之后注入的，所以**必然包含本节点自己的锁**；
    测试也要照这个形状造，否则「自己挡自己」那个 bug 测不出来。
    """
    base = _ctx(tmp_path)
    return CapabilityContext(
        run_id=run_id,
        node_run_id=base.node_run_id,
        node_key=base.node_key,
        iteration=base.iteration,
        attempt=base.attempt,
        idempotency_key=base.idempotency_key,
        artifact_dir=base.artifact_dir,
        workdir=None,
        log=base.log,
        context={"device_locks": locks},
    )


def _other_run_lock() -> dict[str, dict[str, Any]]:
    """别人占着设备的抄本。

    ``expires_at`` 必须用**远期时间**：用「当前时间 + 10 分钟」这类真实感的时间
    会让用例在写完之后某一天自己变红（过期条目会被当空闲放行），那种红最难查。
    """
    return {
        "lab-sw1": {
            "run_id": "run_other",
            "node_run_id": "nr_other",
            "acquired_at": "2026-11-26T08:36:14Z",
            "expires_at": "2099-01-01T00:00:00Z",
        }
    }


def _port_check_script(command: str = switch.DEFAULT_PICOS_PORT_CHECK_COMMAND) -> str:
    return switch.build_picos_script("native", [command])


def _iface_stdout(*rows: str) -> str:
    """模拟 ``show interface brief`` 的真实表格式回显（含表头与分隔线）。"""
    header = (
        "Execute command: show interface brief\n"
        ".\n"
        "Interface       Management  Status  Flow Control  Duplex  Speed    Description\n"
        "--------------  ----------  ------  ------------  ------  -------  ------------------------------\n"
    )
    return (
        "Synchronizing configuration...OK.\n"
        "Welcome to PICOS\n"
        "admin@PICOS> \n"
        f"{header}"
        + "\n".join(rows)
        + "\nadmin@PICOS> \n"
    )


def _physical_iface_params(runner: FakeRunner, **overrides: Any) -> dict[str, Any]:
    return _picos_params(
        runner,
        commands=[
            "set interface gigabit-ethernet ge-1/1/1 family ethernet-switching",
            "commit",
        ],
        **overrides,
    )
