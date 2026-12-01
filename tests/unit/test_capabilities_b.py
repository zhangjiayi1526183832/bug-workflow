"""能力层 B 单测：net / diag / repro / validation。

全部用 ``tmp_path`` + 假 ShellRunner（或 local target 上的真实 echo），
**不连真机、不要求 ssh、不依赖 ~/.ssh/config**（TEAM_SPEC 硬性规则 8）。

假 runner 的必要性：net.capture 要读回二进制 pcap，真实链路会引入
WSL/bash/base64 的平台差异；用假 runner 才能稳定断言「报文数是从 pcap 结构
数出来的」这类逻辑，而不是在测平台。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import (
    CapabilityContext,
    EvidenceType,
    TargetDef,
    Verdict,
)

# 直接导入被测模块：不经过 load_all()，避免并行开发时其它能力模块的导入
# 错误影响本文件的测试结果（各模块的注册副作用与这里无关）。
from bugfix.capabilities import diag, net, repro, validation


# --------------------------------------------------------------------------
# 测试替身
# --------------------------------------------------------------------------


class FakeRunner:
    """按命令文本返回预设结果的假执行通道。

    ``responses`` 键是命令的**精确**匹配（找不到就用 ``default``）；值可以是
    ``ExecResult``、``Exception``（抛出来模拟 ExecError）或 ``bytes``（读取文件）。
    """

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        *,
        default: Any = None,
        files: dict[str, bytes] | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.files = dict(files or {})
        self.read_error = read_error
        self.calls: list[tuple[str, int | None]] = []
        self.reads: list[str] = []

    # 与 ShellRunner.run 的调用形状保持一致
    #: 假设备上「准备落盘目录」那一步回显的绝对路径。
    prepared_dir: str = "/home/tester/bugfix-logs"

    def run(self, command: str, *, timeout: int | None = None, **_kwargs: Any) -> ExecResult:
        self.calls.append((command, timeout))
        if command.startswith("mkdir -p "):
            # `net.capture` / `deploy` 提交前要先把目录建好并拿到绝对路径：
            # 带 $HOME 的写法在 shell 里被引号包住就不展开，所以真实流程是
            # 「建目录 → pwd 回显 → 之后一律用绝对路径」。
            return _exec(command, exit_code=0, stdout=self.prepared_dir + "\n")
        payload = self.responses.get(command, self.default)
        if isinstance(payload, Exception):
            raise payload
        if payload is None:
            return _exec(command, exit_code=0, stdout="")
        if isinstance(payload, ExecResult):
            return payload
        raise AssertionError(f"FakeRunner 不认识该响应类型: {payload!r}")

    def read_file(self, path: str, timeout: int = 120) -> bytes:
        self.reads.append(path)
        if self.read_error is not None:
            raise self.read_error
        if path not in self.files:
            raise AssertionError(f"FakeRunner 没有准备文件 {path!r} 的内容")
        return self.files[path]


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


def _ctx(tmp_path: Path, *, iteration: int = 0, node_key: str = "node") -> CapabilityContext:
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


def _target() -> TargetDef:
    return TargetDef(key="fake", kind="local")


def _pcap_bytes(packet_count: int) -> bytes:
    """构造一个 classic pcap：全局头 + N 条记录，每条 4 字节载荷。"""
    header = (
        b"\xd4\xc3\xb2\xa1"  # magic，小端微秒精度
        + (2).to_bytes(2, "little")
        + (4).to_bytes(2, "little")
        + (0).to_bytes(4, "little")
        + (0).to_bytes(4, "little")
        + (65535).to_bytes(4, "little")
        + (1).to_bytes(4, "little")
    )
    records = b""
    for i in range(packet_count):
        payload = bytes([i, i, i, i])
        records += (
            (1).to_bytes(4, "little")
            + (0).to_bytes(4, "little")
            + len(payload).to_bytes(4, "little")
            + len(payload).to_bytes(4, "little")
            + payload
        )
    return header + records


def _write_artifact(root: Path, rel: str, data: bytes) -> str:
    """在 artifact 根目录下写一个证据文件，返回它的 sha256。"""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# net.show
# --------------------------------------------------------------------------


def test_net_show_rejects_write_intent_without_executing(tmp_path: Path) -> None:
    """写操作必须在执行前拦下，理由要写 V1 §14。"""
    runner = FakeRunner(default=_exec("show version", stdout="v1"))
    ctx = _ctx(tmp_path)

    result = net.NetShowCap().run(
        ctx,
        {"cmd": "set interface ge-1/1/1 disable", "timeout_sec": 10, "__runner__": runner},
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "READONLY_ONLY"
    assert "V1 §14" in result.summary
    # 关键断言：一条命令都没跑
    assert runner.calls == []


def test_net_show_saves_cli_output_evidence(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("show version", stdout="PicOS 4.x"))
    ctx = _ctx(tmp_path)

    result = net.NetShowCap().run(
        ctx, {"cmd": "show version", "device": "sw1", "__runner__": runner}
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert "PicOS 4.x" in result.outputs["text"]
    assert result.outputs["device"] == "sw1"
    assert len(result.evidence) == 1
    assert result.evidence[0].type == EvidenceType.CLI_OUTPUT
    # artifact 真的落盘了（引擎靠 meta.rel_path 入库）
    rel = result.evidence[0].meta["rel_path"]
    assert (ctx.artifact_dir / rel).is_file()
    assert "PicOS 4.x" in (ctx.artifact_dir / rel).read_text(encoding="utf-8")


def test_net_show_requires_show_prefix(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("cat /etc/passwd", stdout="root"))
    result = net.NetShowCap().run(
        _ctx(tmp_path), {"cmd": "cat /etc/passwd", "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None and result.error.code == "READONLY_ONLY"
    assert runner.calls == []


# --------------------------------------------------------------------------
# net.exec
# --------------------------------------------------------------------------


def test_net_exec_validates_all_commands_before_running_any(tmp_path: Path) -> None:
    """第二条是写操作时，第一条也不许先跑（否则设备已被改动）。"""
    runner = FakeRunner(default=_exec("show version", stdout="ok"))
    result = net.NetExecCap().run(
        _ctx(tmp_path),
        {"commands": ["show version", "commit"], "timeout_sec": 10, "__runner__": runner},
    )

    assert result.ok is False
    assert result.error is not None and result.error.code == "READONLY_ONLY"
    assert runner.calls == []


def test_net_exec_records_each_command_and_keeps_going(tmp_path: Path) -> None:
    """单条命令失败不中断，能力本身仍算完成（exit_code=0）。"""
    runner = FakeRunner(
        responses={
            "show version": _exec("show version", stdout="v1"),
            "show bogus": _exec("show bogus", exit_code=1, stderr="invalid command"),
        },
        default=_exec("show x", exit_code=0),
    )
    result = net.NetExecCap().run(
        _ctx(tmp_path),
        {"commands": ["show version", "show bogus"], "timeout_sec": 10, "__runner__": runner},
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert len(result.outputs["commands"]) == 2
    assert result.outputs["commands"][1]["exit_code"] == 1
    assert len(result.outputs["failed_commands"]) == 1
    # 两条命令各一条证据
    assert len(result.evidence) == 2
    assert all(ev.type == EvidenceType.CLI_OUTPUT for ev in result.evidence)


def test_net_exec_all_infra_failure_is_retryable(tmp_path: Path) -> None:
    unreachable = _exec(
        "show version",
        exit_code=255,
        stderr="ssh: connect to host 192.0.2.1 port 22: Connection refused",
    )
    runner = FakeRunner(default=unreachable)
    result = net.NetExecCap().run(
        _ctx(tmp_path), {"commands": ["show version"], "__runner__": runner}
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True
    # 失败也要保留证据（排障要用）
    assert len(result.evidence) >= 1


def test_net_exec_requires_timeout_param_resolution(tmp_path: Path) -> None:
    """非法 timeout 必须报错，不能悄悄用默认值。"""
    runner = FakeRunner(default=_exec("show version", stdout="v"))
    result = net.NetExecCap().run(
        _ctx(tmp_path), {"commands": ["show version"], "timeout_sec": 0, "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None and result.error.code == "INVALID_PARAMS"


# --------------------------------------------------------------------------
# net.capture
# --------------------------------------------------------------------------


def test_net_capture_saves_packet_evidence_and_counts_packets(tmp_path: Path) -> None:
    runner = FakeRunner(
        default=_exec("tcpdump", exit_code=124, stderr="[超时]"),
        files={"/home/tester/bugfix-logs/bugfix_capture.pcap": _pcap_bytes(3)},
    )
    ctx = _ctx(tmp_path)
    result = net.NetCaptureCap().run(
        ctx,
        {
            "device": "sw1",
            "iface": "ge-1/1/1",
            "duration_sec": 5,
            "timeout_sec": 30,
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.outputs["packet_count"] == 3
    assert result.outputs["iface"] == "ge-1/1/1"
    pcap_ev = [ev for ev in result.evidence if ev.type == EvidenceType.PACKET]
    assert len(pcap_ev) == 1
    # 抓包命令自己被 SIGINT/超时结束是正常结局，不该让节点失败
    assert result.outputs["capture_exit_code"] == 124
    assert (ctx.artifact_dir / pcap_ev[0].meta["rel_path"]).is_file()


def test_net_capture_writes_the_pcap_under_home_not_tmp(tmp_path: Path) -> None:
    """抓包落点必须在登录用户家目录：共享实验服上 /tmp 是所有人的垃圾堆。

    名字会撞、会被系统清理、容量算别人的——而 pcap 是要留作证据的，
    审查前就没了等于这次复现白做。
    """
    runner = FakeRunner(
        default=_exec("tcpdump", exit_code=124, stderr="[超时]"),
        files={"/home/tester/bugfix-logs/bugfix_capture.pcap": _pcap_bytes(2)},
    )
    result = net.NetCaptureCap().run(
        _ctx(tmp_path),
        {"device": "sw1", "iface": "ge-1/1/1", "duration_sec": 5, "__runner__": runner},
    )

    assert result.ok, result.error
    command = result.outputs["command"]
    assert "/tmp" not in command, command
    assert "/home/tester/bugfix-logs/bugfix_capture.pcap" in command
    assert result.outputs["pcap_path"] == "/home/tester/bugfix-logs/bugfix_capture.pcap"


def test_net_capture_fails_when_the_landing_dir_is_unavailable(tmp_path: Path) -> None:
    """目录建不出来就别抓了：抓完读不回来，只剩一条「文件不存在」。"""

    class _NoDirRunner(FakeRunner):
        def run(self, command: str, *, timeout: int | None = None, **kwargs: Any):
            if command.startswith("mkdir -p "):
                return _exec(command, exit_code=1, stderr="Read-only file system")
            return super().run(command, timeout=timeout, **kwargs)

    runner = _NoDirRunner(default=_exec("tcpdump"))
    result = net.NetCaptureCap().run(
        _ctx(tmp_path), {"device": "sw1", "iface": "ge-1/1/1", "__runner__": runner}
    )

    assert result.ok is False
    assert result.error is not None and result.error.code == "CAPTURE_DIR_UNAVAILABLE"
    # 一次抓包命令都不该发出去
    assert not any(c[0].startswith("timeout ") for c in runner.calls), runner.calls


def test_net_capture_requires_iface(tmp_path: Path) -> None:
    result = net.NetCaptureCap().run(_ctx(tmp_path), {"duration_sec": 5})
    assert result.ok is False
    assert result.error is not None and result.error.code == "INVALID_PARAMS"


def test_net_capture_empty_pcap_is_failure(tmp_path: Path) -> None:
    runner = FakeRunner(
        default=_exec("tcpdump"), files={"/home/tester/bugfix-logs/bugfix_capture.pcap": b""}
    )
    result = net.NetCaptureCap().run(
        _ctx(tmp_path), {"iface": "ge-1/1/1", "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None and result.error.code == "CAPTURE_EMPTY"


def test_count_pcap_packets_returns_none_on_truncated(tmp_path: Path) -> None:
    """截断的 pcap 只能返回 None，不许猜一个数字。"""
    data = _pcap_bytes(3)[:-2]
    assert net.count_pcap_packets(data) is None


# --------------------------------------------------------------------------
# diag.collect
# --------------------------------------------------------------------------


def test_diag_collect_partial_failure_still_succeeds(tmp_path: Path) -> None:
    """一条诊断命令失败不中断，汇总里要能看出哪些失败。"""
    runner = FakeRunner(
        responses={
            "show tech-support": _exec("show tech-support", stdout="tech dump"),
            "cat /var/log/messages": _exec(
                "cat /var/log/messages", exit_code=1, stderr="No such file"
            ),
        },
        default=_exec("show x", stdout="ok"),
    )
    result = diag.DiagCollectCap().run(
        _ctx(tmp_path),
        {
            "device": "sw1",
            "items": ["show_tech", "logs"],
            "timeout_sec": 10,
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert result.outputs["summary"]["item_total"] == 2
    assert result.outputs["summary"]["item_collected"] == 2
    assert len(result.outputs["failed_items"]) == 1
    assert result.outputs["failed_items"][0]["category"] == "command_failed"

    # 汇总 artifact 必须存在且可解析
    summary_rel = result.outputs["summary_artifact"]
    payload = json.loads((_ctx(tmp_path).artifact_dir / summary_rel).read_text(encoding="utf-8"))
    assert payload["item_total"] == 2
    assert payload["items"][0]["evidence"]
    # 每条 item 一条证据 + 汇总一条
    assert len(result.evidence) == 3


def test_diag_collect_all_unreachable_is_failure(tmp_path: Path) -> None:
    unreachable = _exec(
        "show tech-support",
        exit_code=255,
        stderr="ssh: connect to host 192.0.2.1 port 22: Connection timed out",
    )
    runner = FakeRunner(default=unreachable)
    result = diag.DiagCollectCap().run(
        _ctx(tmp_path), {"items": ["show_tech"], "__runner__": runner}
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True


def test_diag_collect_empty_items_is_invalid(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("x"))
    result = diag.DiagCollectCap().run(
        _ctx(tmp_path), {"items": [], "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None and result.error.code == "INVALID_PARAMS"


# --------------------------------------------------------------------------
# repro.run
# --------------------------------------------------------------------------


def test_repro_run_reproduced_true_when_expectation_matches(tmp_path: Path) -> None:
    runner = FakeRunner(
        responses={
            "ping 192.0.2.1 -c 2 ": _exec("ping", stdout="100% packet loss"),
        },
        default=_exec("show interfaces", stdout="ge-1/1/1 is DOWN"),
    )
    result = repro.ReproRunCap().run(
        _ctx(tmp_path, iteration=1),
        {
            "device": "sw1",
            "steps": [
                {"command": "show interfaces", "expect_contains": "is DOWN"},
            ],
            "timeout_sec": 10,
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert result.outputs["reproduced"] is True
    assert result.outputs["decidable"] is True
    assert result.outputs["round"] == 1
    assert "is DOWN" in result.outputs["observed"]
    assert result.outputs["matched_expected_symptom"] is True
    assert result.outputs["steps_done"] == 1


def test_repro_run_not_reproduced_is_a_normal_result(tmp_path: Path) -> None:
    """没复现不是失败：ok=True，reproduced=False，交给下一轮 analyze。"""
    runner = FakeRunner(default=_exec("show interfaces", stdout="ge-1/1/1 is UP"))
    result = repro.ReproRunCap().run(
        _ctx(tmp_path, iteration=2),
        {
            "steps": [{"command": "show interfaces", "expect_contains": "is DOWN"}],
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert result.outputs["reproduced"] is False
    assert result.outputs["round"] == 2
    # 观察值照样要回传
    assert "is UP" in result.outputs["observed"]


def test_repro_run_without_criteria_is_undecidable_not_false_claim(tmp_path: Path) -> None:
    """没有判据时必须标 decidable=False，不能凭输出内容声称已复现。"""
    runner = FakeRunner(default=_exec("show version", stdout="PicOS"))
    result = repro.ReproRunCap().run(
        _ctx(tmp_path), {"steps": ["show version"], "__runner__": runner}
    )

    assert result.ok is True
    assert result.outputs["reproduced"] is False
    assert result.outputs["decidable"] is False
    assert "判据" in result.outputs["match_basis"]
    assert "PicOS" in result.outputs["observed"]


def test_repro_run_expected_symptom_text(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("show stp", stdout="Blocking -> Forwarding 抖动"))
    result = repro.ReproRunCap().run(
        _ctx(tmp_path),
        {
            "steps": ["show stp"],
            "expected_symptom": "抖动",
            "__runner__": runner,
        },
    )
    assert result.outputs["reproduced"] is True
    assert result.outputs["decidable"] is True


def test_repro_run_command_not_found_is_not_a_success(tmp_path: Path) -> None:
    """ISSUE-REPRO-EXIT127-1：命令在执行通道上不存在时不能算「跑通了」。

    实测（Windows 控制机 + `control_local` target）跑 `show interface brief`
    得到 exit=127 + `bash: line 1: show: command not found`，而旧实现判
    `ok=True`，回传给 analyze 的是「命令跑了但没输出」——一条假观察值。
    """
    missing = _exec(
        "show interface brief", exit_code=127, stderr="bash: line 1: show: command not found"
    )
    runner = FakeRunner(default=missing)
    result = repro.ReproRunCap().run(
        _ctx(tmp_path), {"steps": ["show interface brief"], "__runner__": runner}
    )

    assert result.ok is False
    assert result.error is not None
    # 分类必须与「连不上」区分：前者改 target，后者看网络
    assert result.error.code == "COMMAND_NOT_FOUND"
    # 改 target 是人的动作，重试同样配置不会变
    assert result.error.retryable is False
    assert result.outputs["executed"] == 0


def test_repro_run_partial_not_found_keeps_going(tmp_path: Path) -> None:
    """一步命令不存在、另一步真的跑起来：节点成功，但计数只算真跑的。"""
    runner = FakeRunner(
        responses={
            "show bogus": _exec(
                "show bogus", exit_code=127, stderr="bash: line 1: show: command not found"
            ),
            "uname -m": _exec("uname -m", stdout="armv7l"),
        },
        default=_exec("uname -m", stdout="armv7l"),
    )
    result = repro.ReproRunCap().run(
        _ctx(tmp_path), {"steps": ["show bogus", "uname -m"], "__runner__": runner}
    )

    assert result.ok is True
    assert result.outputs["executed"] == 1
    assert result.outputs["steps_done"] == 1
    failed = result.outputs["failed_steps"]
    assert len(failed) == 1
    assert failed[0]["category"] == "not_found"


def test_repro_run_all_steps_unreachable_is_failure(tmp_path: Path) -> None:
    """一条命令都没真正执行 → failure（此时没有任何观察值可回传）。"""
    unreachable = _exec(
        "show version", exit_code=255, stderr="ssh: connect to host x: Connection refused"
    )
    runner = FakeRunner(default=unreachable)
    result = repro.ReproRunCap().run(
        _ctx(tmp_path), {"steps": ["show version"], "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True


def test_repro_run_partial_unreachable_keeps_going_and_counts_executed(tmp_path: Path) -> None:
    """第一条连不上、第二条跑通：节点仍成功，但 steps_done 只数真正执行的。"""
    runner = FakeRunner(
        responses={
            "show a": _exec(
                "show a", exit_code=255, stderr="ssh: connect to host x: Connection refused"
            ),
            "show b": _exec("show b", stdout="ge-1/1/1 is DOWN"),
        },
        default=_exec("show b", stdout="ge-1/1/1 is DOWN"),
    )
    result = repro.ReproRunCap().run(
        _ctx(tmp_path),
        {"steps": ["show a", "show b"], "expected_symptom": "is DOWN", "__runner__": runner},
    )

    assert result.ok is True
    assert result.outputs["executed"] == 1
    assert result.outputs["steps_done"] == 1
    assert result.outputs["steps_total"] == 2
    assert len(result.outputs["failed_steps"]) == 1
    assert result.outputs["reproduced"] is True


def test_repro_run_round_zero_is_valid(tmp_path: Path) -> None:
    """第 0 轮是合法轮次（设计 §2.2 轮次从 0 开始），不能被当成非法值替换。"""
    runner = FakeRunner(default=_exec("show version", stdout="PicOS"))
    result = repro.ReproRunCap().run(
        _ctx(tmp_path, iteration=7),
        {"steps": ["show version"], "round": 0, "__runner__": runner},
    )
    assert result.ok is True
    assert result.outputs["round"] == 0


def test_repro_run_negative_round_is_invalid(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("show version", stdout="PicOS"))
    result = repro.ReproRunCap().run(
        _ctx(tmp_path), {"steps": ["show version"], "round": -1, "__runner__": runner}
    )
    assert result.ok is False
    assert result.error is not None and result.error.code == "INVALID_PARAMS"


def test_repro_run_empty_steps_is_invalid(tmp_path: Path) -> None:
    runner = FakeRunner(default=_exec("x"))
    result = repro.ReproRunCap().run(_ctx(tmp_path), {"steps": [], "__runner__": runner})
    assert result.ok is False
    assert result.error is not None and result.error.code == "INVALID_PARAMS"


# --------------------------------------------------------------------------
# validation.evaluate
# --------------------------------------------------------------------------


def _validation_params(
    ctx: CapabilityContext,
    *,
    verdict: str = "pass",
    with_evidence: bool = True,
    required: list[str] | None = None,
    rules: list[dict[str, Any]] | None = None,
    tamper: bool = False,
    extra_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rel = "artifacts/run1/nr1/test_report.txt"
    sha = _write_artifact(ctx.artifact_dir, rel, b"tests: 12 passed")
    if tamper:
        # 写完再改内容：文件存在但 sha 对不上
        (ctx.artifact_dir / rel).write_bytes(b"tampered content")
    evidence = (
        [{"type": "test_report", "rel_path": rel, "sha256": sha}] if with_evidence else []
    )
    return {
        "gate_key": "fix_verification",
        "result": {
            "verdict": verdict,
            "failed": 0,
            "total": 12,
            **(extra_result or {}),
        },
        "evidence": evidence,
        "required_evidence_types": required if required is not None else ["test_report"],
        "rules": rules or [],
    }


def test_validation_pass_requires_verdict_evidence_and_rules(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    params = _validation_params(
        ctx,
        verdict="pass",
        rules=[
            {"rule": "no_failed_tests", "path": "failed", "op": "eq", "value": 0},
            {"rule": "has_cases", "path": "total", "op": "gte", "value": 1},
        ],
    )
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.PASS.value
    assert result.outputs["passed"] is True
    assert result.outputs["failed_rules"] == []
    assert result.outputs["checked_evidence"] == 1


def test_validation_missing_evidence_is_undetermined_not_pass(tmp_path: Path) -> None:
    """没有证据 → undetermined，绝不可退化成 pass。"""
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, with_evidence=False)
    params["required_evidence_types"] = []
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False
    assert result.outputs["decidable"] is False
    assert any("没有任何证据" in r for r in result.outputs["reasons"])


def test_validation_sha_mismatch_is_undetermined(tmp_path: Path) -> None:
    """证据被改过 → 不可信 → undetermined（不是 fail，也不是 pass）。"""
    ctx = _ctx(tmp_path)
    result = validation.ValidationEvaluateCap().run(
        ctx, _validation_params(ctx, tamper=True)
    )
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False
    assert result.outputs["integrity_failures"]


def test_validation_rule_violation_is_fail(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    params = _validation_params(
        ctx,
        verdict="pass",
        rules=[{"rule": "no_failed_tests", "path": "failed", "op": "eq", "value": 0}],
        extra_result={"failed": 2},
    )
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.FAIL.value
    assert result.outputs["passed"] is False
    assert len(result.outputs["failed_rules"]) == 1
    assert result.outputs["failed_rules"][0]["rule"] == "no_failed_tests"
    assert result.outputs["failed_rules"][0]["actual"] == 2


def test_validation_upstream_undetermined_stays_undetermined(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = validation.ValidationEvaluateCap().run(
        ctx, _validation_params(ctx, verdict="undetermined")
    )
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False


def test_validation_missing_required_evidence_type_is_undetermined(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, required=["test_report", "packet"])
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["missing_evidence_types"] == ["packet"]


def test_validation_rule_with_missing_field_is_undetermined(tmp_path: Path) -> None:
    """规则引用了上游没给的字段 → 判不了，不能当成「违反」。"""
    ctx = _ctx(tmp_path)
    params = _validation_params(
        ctx,
        rules=[{"rule": "skip_has_reason", "path": "skipped[0].reason", "op": "exists"}],
    )
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["undetermined_rules"]
    assert result.outputs["failed_rules"] == []


def test_validation_missing_result_and_verdict_is_undetermined(tmp_path: Path) -> None:
    """连 result/verdict 都没给 → undetermined（同时也暴露为 missing_inputs）。"""
    ctx = _ctx(tmp_path)
    rel = "artifacts/run1/nr1/log.txt"
    sha = _write_artifact(ctx.artifact_dir, rel, b"log")
    result = validation.ValidationEvaluateCap().run(
        ctx,
        {
            "gate_key": "regression",
            "evidence": [{"type": "log", "rel_path": rel, "sha256": sha}],
            "required_evidence_types": ["log"],
        },
    )
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert "result/verdict" in result.outputs["missing_inputs"]


def test_validation_evidence_can_be_inherited_from_result(tmp_path: Path) -> None:
    """不传 evidence 时可以从 result.evidence 继承，方便 YAML 里直接引用上游输出。"""
    ctx = _ctx(tmp_path)
    rel = "artifacts/run1/nr1/inherited.txt"
    sha = _write_artifact(ctx.artifact_dir, rel, b"inherited evidence")
    result = validation.ValidationEvaluateCap().run(
        ctx,
        {
            "gate_key": "regression",
            "result": {
                "verdict": "pass",
                "evidence": [{"type": "log", "rel_path": rel, "sha256": sha}],
            },
            "required_evidence_types": ["log"],
        },
    )
    assert result.outputs["verdict"] == Verdict.PASS.value
    assert result.outputs["checked_evidence"] == 1
    assert result.outputs["missing_inputs"] == []


def test_validation_accepts_path_alias_for_rel_path(tmp_path: Path) -> None:
    """证据路径字段叫 path（artifact.get 形状）时也要能校验，但 sha 仍必须给。"""
    ctx = _ctx(tmp_path)
    rel = "artifacts/run1/nr1/alias.txt"
    sha = _write_artifact(ctx.artifact_dir, rel, b"alias")
    result = validation.ValidationEvaluateCap().run(
        ctx,
        {
            "result": {"verdict": "pass"},
            "evidence": [{"type": "log", "path": rel, "sha256": sha}],
            "required_evidence_types": ["log"],
        },
    )
    assert result.outputs["verdict"] == Verdict.PASS.value


def test_validation_bad_verdict_value_is_undetermined(tmp_path: Path) -> None:
    """verdict 不是三值之一（例如 True/ok）时不能当 pass。"""
    ctx = _ctx(tmp_path)
    result = validation.ValidationEvaluateCap().run(
        ctx, _validation_params(ctx, verdict="ok")
    )
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False


def test_validation_verdict_never_degrades_to_pass_across_paths(tmp_path: Path) -> None:
    """所有「缺东西」的路径都必须落在 undetermined，一个都不许是 pass。"""
    ctx = _ctx(tmp_path)
    cases: list[dict[str, Any]] = []

    base = _validation_params(ctx)
    # 1) 少了 evidence 键
    no_evidence_key = dict(base)
    no_evidence_key.pop("evidence")
    cases.append(no_evidence_key)
    # 2) 少了 required_evidence_types 键
    no_required_key = dict(base)
    no_required_key.pop("required_evidence_types")
    cases.append(no_required_key)
    # 3) result 为 None
    cases.append({**base, "result": None})
    # 4) 证据路径不存在
    cases.append(
        {
            **base,
            "evidence": [
                {"type": "test_report", "rel_path": "artifacts/run1/nr1/nope.txt", "sha256": "0" * 64}
            ],
        }
    )
    # 5) 证据缺 sha256
    cases.append(
        {
            **base,
            "evidence": [{"type": "test_report", "rel_path": "artifacts/run1/nr1/test_report.txt"}],
        }
    )

    for index, params in enumerate(cases):
        result = validation.ValidationEvaluateCap().run(ctx, params)
        assert result.outputs["verdict"] == Verdict.UNDETERMINED.value, (
            f"case {index} 竟然是 {result.outputs['verdict']}"
        )
        assert result.outputs["passed"] is False, f"case {index} passed 被置真"


def test_net_exec_real_local_runner_end_to_end(tmp_path: Path) -> None:
    """不打桩：用真 ``ShellRunner`` 在 local target 上跑 echo，走完整真实链路。

    teardown 不依赖 ssh/真机，只在没有 bash 的平台上跳过（Windows 上 ShellRunner
    用 bash 启动命令）。
    """
    import shutil

    if shutil.which("bash") is None:
        pytest.skip("本机没有 bash，ShellRunner 无法在 local target 上执行")

    from bugfix.capabilities._exec import ShellRunner

    runner = ShellRunner(_target(), default_timeout=30)
    ctx = _ctx(tmp_path)
    result = net.NetExecCap().run(
        ctx,
        {
            "commands": ["echo bugfix_local_ok"],
            "timeout_sec": 30,
            "__runner__": runner,
        },
    )

    assert result.ok is True
    assert result.outputs["commands"][0]["exit_code"] == 0
    assert "bugfix_local_ok" in result.outputs["commands"][0]["tail"] or result.evidence
    rel = result.evidence[0].meta["rel_path"]
    assert "bugfix_local_ok" in (ctx.artifact_dir / rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 与 engine/gates.py 的语义对齐
# --------------------------------------------------------------------------
#
# 生产门禁走 engine/gates.py，validation.evaluate 目前没有调用方（见
# validation.py 模块 docstring 的「与 engine/gates.py 的关系」一节）。两套实现
# 可以有不同的输入契约，但**凡是「证据够不够」的判断必须一致**——依据 V1 §13-9
# 「未通过 / 未执行 / 证据不足不能判定成功」。ISSUE-GATE-SHA-1 就是两边分叉
# 踩出来的：gate 曾在缺 sha256 时放过，validation 判 undetermined。
#
# 下面每条都把同一份 evidence + 同一个 verdict 同时喂给两边，断言结论一致。
# 谁单方面改松/改严都会红。


def _both_sides(
    tmp_path: Path,
    evidence: list[dict[str, Any]],
    *,
    verdict: str = "pass",
    required: list[str] | None = None,
) -> tuple[Any, Any]:
    """同一份 evidence/verdict 分别喂给 gate 与 validation，返回两边结果。

    gate 侧返回 ``GateDecision``；validation 侧返回 ``CapabilityResult``
    （判定看 ``result.outputs["verdict"]`` / ``["passed"]``）。
    """
    from bugfix.contracts import GateDef
    from bugfix.engine.gates import evaluate_gate

    required_types = ["log"] if required is None else required
    gate = GateDef(key="g", required=True, required_evidence_types=required_types)
    decision = evaluate_gate(
        gate,
        scope={},
        evidence=evidence,
        artifact_root=tmp_path,
        verdict_value=verdict,
    )
    result = validation.ValidationEvaluateCap().run(
        _ctx(tmp_path),
        {
            "gate_key": "g",
            "result": {"verdict": verdict},
            "evidence": evidence,
            # 显式对齐到同一个根：_ctx() 的 artifact_dir 是 tmp_path/artifacts_root，
            # 而 gate 侧读 tmp_path；不显式给就会两边看不同的目录，测的就不是
            # 「同一份 evidence 的结论是否一致」了。
            "artifact_root": str(tmp_path),
            "required_evidence_types": required_types,
            "rules": [],
        },
    )
    return decision, result


def _log_evidence(tmp_path: Path, **overrides: Any) -> list[dict[str, Any]]:
    """造一条真实存在的 log 证据，默认带正确 sha256；用 overrides 改字段。"""
    rel = "artifacts/run1/nr1/align.log"
    sha = _write_artifact(tmp_path, rel, b"1 passed")
    ev = {"type": "log", "rel_path": rel, "sha256": sha}
    ev.update(overrides)
    return [ev]


def _assert_both_undetermined(
    tmp_path: Path,
    evidence: list[dict[str, Any]],
    *,
    verdict: str = "pass",
    required: list[str] | None = None,
) -> None:
    from bugfix.contracts import Verdict

    decision, result = _both_sides(
        tmp_path, evidence, verdict=verdict, required=required
    )
    assert decision.passed is False, decision.reasons
    assert decision.verdict is Verdict.UNDETERMINED, decision.reasons
    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value, result.outputs
    assert result.outputs["passed"] is False


def test_alignment_all_good_passes_on_both_sides(tmp_path: Path) -> None:
    """全部合规（rel_path + 正确 sha256 + 类型齐）→ 两边都通过。"""
    from bugfix.contracts import Verdict

    decision, result = _both_sides(tmp_path, _log_evidence(tmp_path))

    assert decision.passed is True, decision.reasons
    assert decision.verdict is Verdict.PASS
    assert result.outputs["verdict"] == Verdict.PASS.value, result.outputs
    assert result.outputs["passed"] is True


def test_alignment_missing_file_is_undetermined_on_both_sides(tmp_path: Path) -> None:
    """证据文件不存在 → 两边都 undetermined（不是 fail）。"""
    evidence = [
        {"type": "log", "rel_path": "artifacts/run1/nr1/gone.log", "sha256": "0" * 64}
    ]
    _assert_both_undetermined(tmp_path, evidence)


def test_alignment_sha_mismatch_is_undetermined_on_both_sides(tmp_path: Path) -> None:
    """sha256 与文件内容不符 → 两边都 undetermined。"""
    evidence = _log_evidence(tmp_path, sha256="f" * 64)
    _assert_both_undetermined(tmp_path, evidence)


def test_alignment_missing_sha256_field_is_undetermined_on_both_sides(
    tmp_path: Path,
) -> None:
    """ISSUE-GATE-SHA-1 回归：证据缺 sha256 字段 → 两边都 undetermined。

    这是本组里最重要的一条。gate 原实现
    ``if expected_sha256 and actual != expected_sha256`` 在缺摘要时跳过比对而
    放过；能力层一直判 undetermined。生产链路真会出现这种证据
    （build.py 在没有 sha256sum 时把摘要降级成 ""），两边必须一致地拦住。
    """
    rel = "artifacts/run1/nr1/align.log"
    _write_artifact(tmp_path, rel, b"1 passed")
    evidence = [{"type": "log", "rel_path": rel, "artifact_id": "a1"}]
    _assert_both_undetermined(tmp_path, evidence)


def test_alignment_empty_sha256_is_undetermined_on_both_sides(tmp_path: Path) -> None:
    """sha256 是空串（能力层降级路径真实会产出）→ 两边都 undetermined。"""
    evidence = _log_evidence(tmp_path, sha256="")
    _assert_both_undetermined(tmp_path, evidence)


def test_alignment_missing_required_type_is_undetermined_on_both_sides(
    tmp_path: Path,
) -> None:
    """必需证据类型缺失 → 两边都 undetermined。"""
    # 证据是 log，但门禁要求 test_report
    _assert_both_undetermined(tmp_path, _log_evidence(tmp_path), required=["test_report"])


def test_alignment_upstream_fail_is_fail_on_both_sides(tmp_path: Path) -> None:
    """upstream verdict 明确 fail → 两边都 fail（不是 undetermined）。"""
    from bugfix.contracts import Verdict

    decision, result = _both_sides(
        tmp_path, _log_evidence(tmp_path), verdict="fail"
    )

    assert decision.passed is False
    assert decision.verdict is Verdict.FAIL, decision.reasons
    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.FAIL.value, result.outputs
    assert result.outputs["passed"] is False


def test_alignment_upstream_undetermined_stays_undetermined_on_both_sides(
    tmp_path: Path,
) -> None:
    """upstream verdict 是 undetermined → 两边都 undetermined（不退化成 fail）。"""
    _assert_both_undetermined(tmp_path, _log_evidence(tmp_path), verdict="undetermined")


# --------------------------------------------------------------------------
# 委托给 engine/gates.py 之后的语义（accept_when / 完整性 / 规则层）
# --------------------------------------------------------------------------
#
# validation.evaluate 已改为 evaluate_gate 的委托实现，门禁语义只有一处。下面
# 这几条看的是「委托真的发生了」以及「委托之后旧语义没丢」：accept_when 生效
# （委托前被完全忽略）、完整性校验走 gate、规则层仍然在 gate 之后收紧结论。


def test_validation_now_honours_accept_when(tmp_path: Path) -> None:
    """核心价值：同一个 GateDef 的 accept_when 喂给两边必须同结论。

    委托前 validation 完全忽略 ``accept_when``——上游 verdict=pass、证据合规
    就报 pass，哪怕门禁定义的附加条件根本不成立。这里 failed=3 违反
    ``nodes.validation.output.failed == 0``，必须 FAIL；failed=0 才对。
    """
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")
    params["accept_when"] = ["nodes.validation.output.failed == 0"]

    # result.failed 默认是 0 → 条件成立 → PASS
    ok = validation.ValidationEvaluateCap().run(ctx, params)
    assert ok.outputs["verdict"] == Verdict.PASS.value, ok.outputs["reasons"]
    assert ok.outputs["gate_decision"]["passed"] is True

    # failed=3 → 条件不成立 → FAIL（委托前这里会是 PASS）
    bad_ctx = _ctx(tmp_path, node_key="node_bad")
    bad = _validation_params(bad_ctx, verdict="pass", extra_result={"failed": 3})
    bad["accept_when"] = ["nodes.validation.output.failed == 0"]
    result = validation.ValidationEvaluateCap().run(bad_ctx, bad)

    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.FAIL.value, result.outputs["reasons"]
    assert result.outputs["passed"] is False
    assert result.outputs["delegated_to"] == "engine.gates.evaluate_gate"


def test_validation_delegates_integrity_to_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整性校验必须真的走 gate：把 gate 的完整性函数打桩，结论要跟着变。

    证据本身是完好的（文件在、sha 对），只要 validation 自己另有一套校验就会
    仍报 pass；这里假函数说失败，结论必须变 undetermined 且理由带过来。
    """
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")

    def fake_integrity(artifact_root: Path, rel_path: str, expected_sha256: str):
        return False, "人造失败"

    monkeypatch.setattr(
        "bugfix.engine.gates.verify_artifact_integrity", fake_integrity
    )
    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False
    assert "人造失败" in result.outputs["integrity_failures"], result.outputs
    assert result.outputs["gate_decision"]["integrity_failures"] == ["人造失败"]


def test_validation_accept_when_syntax_error_is_undetermined(tmp_path: Path) -> None:
    """accept_when 语法错 → undetermined（不是 fail：条件判不了，不能当违规）。"""
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")
    params["accept_when"] = ["nodes.validation.output.failed =="]

    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["passed"] is False
    assert any("条件求值失败" in r for r in result.outputs["reasons"]), result.outputs[
        "reasons"
    ]


def test_validation_rules_layer_still_applies_after_gate_passes(tmp_path: Path) -> None:
    """gate 通过后 rules 附加层仍能收紧：明确违反→FAIL，缺字段→UNDETERMINED。

    GateDef 没有 rules 概念，这是 validation 独有的附加值，委托之后不能丢。
    """
    ctx = _ctx(tmp_path)
    violated = _validation_params(
        ctx,
        verdict="pass",
        extra_result={"failed": 2},
        rules=[{"rule": "no_failed_tests", "path": "failed", "op": "eq", "value": 0}],
    )
    fail_result = validation.ValidationEvaluateCap().run(ctx, violated)

    # 门禁自己是通过的（没有 accept_when、证据合规），是规则把它收紧成 FAIL
    assert fail_result.outputs["gate_decision"]["passed"] is True
    assert fail_result.outputs["verdict"] == Verdict.FAIL.value
    assert fail_result.outputs["failed_rules"][0]["actual"] == 2

    missing_field = _validation_params(
        ctx,
        verdict="pass",
        rules=[{"rule": "has_coverage", "path": "coverage.percent", "op": "gte",
                "value": 80}],
    )
    undetermined = validation.ValidationEvaluateCap().run(ctx, missing_field)

    assert undetermined.outputs["gate_decision"]["passed"] is True
    assert undetermined.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert undetermined.outputs["failed_rules"] == []
    assert len(undetermined.outputs["undetermined_rules"]) == 1


def test_validation_alias_evidence_is_normalised_before_gate(tmp_path: Path) -> None:
    """``path`` / ``sha`` 别名在进 gate 前被归一化成 ``rel_path`` / ``sha256``。

    别名宽容是本能力对外部调用方的既有承诺（旧实现 ``_evidence_field`` 就有），
    委托后由归一化层承担；归一化正确的话 gate 侧的完整性失败列表必须是空的。
    """
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")
    rel, sha = params["evidence"][0]["rel_path"], params["evidence"][0]["sha256"]
    aliased = {"type": "test_report", "path": rel, "sha": sha.upper()}
    params["evidence"] = [aliased]

    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.PASS.value, result.outputs["reasons"]
    assert result.outputs["gate_decision"]["integrity_failures"] == []
    assert result.outputs["checked_evidence"] == 1
    # 归一化只能造新对象，绝不改调用方传进来的那份
    assert params["evidence"] == [aliased]


@pytest.mark.parametrize("junk", [None, "artifacts/run1/nr1/x.log", 42, {}], ids=[
    "none", "string", "int", "empty-dict",
])
def test_validation_non_mapping_evidence_never_passes(tmp_path: Path, junk: object) -> None:
    """非映射证据（None/字符串/数字/空 dict）一律判不了，绝不能 pass。

    委托后这类输入由归一化层兜住：它产不出 rel_path，gate 就判「证据缺少
    rel_path」→ undetermined。这里把每条路都钉住，避免将来归一化层为了
    「宽容」把脏数据洗成一条空证据、反而让 gate 数出 checked_evidence=1。
    """
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")
    params["evidence"] = [junk]

    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value, result.outputs
    assert result.outputs["passed"] is False
    assert result.outputs["integrity_failures"], "至少要报出为什么证据不可信"
    assert result.outputs["gate_decision"]["passed"] is False


def test_validation_one_bad_evidence_poisons_the_whole_gate(tmp_path: Path) -> None:
    """一条好证据 + 一条脏证据，仍然是 undetermined：不能「有几条好的就算过」。"""
    ctx = _ctx(tmp_path)
    params = _validation_params(ctx, verdict="pass")  # 一条完好的 test_report
    params["evidence"] = list(params["evidence"]) + [None]

    result = validation.ValidationEvaluateCap().run(ctx, params)

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value, result.outputs
    assert result.outputs["passed"] is False


# --------------------------------------------------------------------------
# 注册情况
# --------------------------------------------------------------------------


def test_capability_modules_are_registered() -> None:
    from bugfix.capabilities import get_capability

    for name in ("net.show", "net.exec", "net.capture", "diag.collect", "repro.run",
                 "validation.evaluate"):
        assert get_capability(name) is not None
