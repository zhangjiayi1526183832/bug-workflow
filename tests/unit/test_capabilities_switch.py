"""switch 配置器能力单测：门禁、snapshot、configure。

全部用 ``tmp_path`` + 假 ShellRunner，**不连真机、不要求 ssh、不依赖
~/.ssh/config**（TEAM_SPEC 硬性规则 8）。配置下发没有「跑一半再回滚」的余地，
所以这里逐条覆盖门禁与失败分类：任何一条门禁写错，代价都是真设备被改坏，而
单测是唯一能在合入前发现这点的关口。

PicOS / gdb / 设备锁三部分用例量已大到必须拆开，见同目录
``test_capabilities_switch_picos.py``、``..._gdb.py``、``..._locks.py``；
共享替身在 ``switch_test_helpers.py``（名字不以 ``test_`` 开头，不被收集）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bugfix.capabilities._exec import ExecError
from bugfix.capabilities import switch
from bugfix.contracts import EvidenceType

from tests.unit.switch_test_helpers import (  # noqa: F401  （夹具重导出）
    AFTER,
    BEFORE,
    FakeRunner,
    _configure_params,
    _ctx,
    _exec,
    _read,
)


# --------------------------------------------------------------------------
# 纯函数：门禁与判定
# --------------------------------------------------------------------------


def test_as_bool_rejects_unknown_value_instead_of_defaulting() -> None:
    """``dry_run: "no"`` 这种拼写错误必须报错。

    把它当成默认的 True 只是白跑一次；但反过来的默认（False）会直接改设备。
    所以「不认识就报错」是唯一安全的选择，不能让参数解析替人做决定。
    """
    assert switch._as_bool(None, default=True) is True
    assert switch._as_bool("NO", default=True) is False
    assert switch._as_bool(0, default=True) is False
    with pytest.raises(ValueError):
        switch._as_bool("nope", default=True)


def test_check_writable_command_blocks_shell_metacharacters() -> None:
    """配置命令最终经 ``bash -lc`` 下行，分号/替换符都能跳出交换机 CLI。"""
    assert switch.check_writable_command("set vlan 10") is None
    for bad in ("set vlan 10; reboot", "set vlan 10 && rm -rf /", "set vlan $(id)", "set `id`"):
        assert switch.check_writable_command(bad) is not None
    assert switch.check_writable_command("   ") is not None
    assert switch.check_writable_command("| grep vlan") is not None


def test_plan_digest_binds_exact_command_text() -> None:
    """指纹只绑定命令文本：改一个字符就换指纹，人的审阅对象才不会被偷换。"""
    a = switch.plan_digest_of(["set vlan 10", "save"])
    b = switch.plan_digest_of(["set vlan 10", "save"])
    c = switch.plan_digest_of(["set vlan 11", "save"])
    assert a == b and a != c
    assert len(a) == 64


def test_classify_device_failure_puts_auth_before_infra() -> None:
    """``Permission denied`` 兼有「连不上」的外观，但处置上只属于凭据问题。"""
    auth = _exec("show x", exit_code=255, stderr="Permission denied (publickey).")
    assert switch.classify_device_failure(auth) == "AUTH_FAILED"

    down = _exec("show x", exit_code=255, stderr="ssh: connect to host: Connection refused")
    assert switch.classify_device_failure(down) == "DEVICE_UNREACHABLE"

    timeout = _exec("show x", exit_code=124, timed_out=True)
    assert switch.classify_device_failure(timeout) == "DEVICE_UNREACHABLE"

    rejected = _exec("set vlan 10", exit_code=1, stderr="% Invalid input")
    assert switch.classify_device_failure(rejected) is None


def test_classify_device_failure_ignores_auth_words_inside_command_output() -> None:
    """命令自己的输出里出现 "Authentication failure" 不算本次连接认证失败。

    真机踩过：读 /var/log/messages 时日志正文里就有
    ``error: PAM: Authentication failure for admin from ...``，早期版本把 stdout
    也纳入判定，于是「看一眼日志」被判成 AUTH_FAILED 且不可重试——最常用的
    只读操作被自己的日志内容判成故障。
    """
    logs = _exec(
        "tail -n 2 /var/log/messages",
        stdout=(
            "Nov 26 07:01:29 PICOS auth.err sshd[9665]: "
            "error: PAM: Authentication failure for admin from 192.0.2.10\n"
        ),
    )
    assert switch.classify_device_failure(logs) is None

    # 但 ssh 层用自己的退出码 255 作证时，stdout 里的认证提示仍要认
    noisy_255 = _exec("show version", exit_code=255, stdout="Permission denied")
    assert switch.classify_device_failure(noisy_255) == "AUTH_FAILED"

# --------------------------------------------------------------------------
# switch.snapshot
# --------------------------------------------------------------------------


def test_snapshot_saves_cli_evidence_and_sha256(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout=BEFORE)})

    result = switch.SwitchSnapshotCap().run(ctx, {"__runner__": runner, "device": "lab-sw1"})

    assert result.ok is True
    assert result.outputs["lines"] == 3
    assert len(result.outputs["sha256"]) == 64
    assert result.evidence[0].type == EvidenceType.CLI_OUTPUT
    assert _read(ctx, result.evidence[0].meta["rel_path"]).count("hostname sw1") == 1


def test_snapshot_rejects_non_show_command_without_executing(tmp_path: Path) -> None:
    """快照只读：非 show 命令在碰设备之前就被挡住，一条命令都不发。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchSnapshotCap().run(
        ctx, {"__runner__": runner, "command": "set vlan 10"}
    )

    assert result.ok is False
    assert result.error.code == "READONLY_ONLY"
    assert runner.calls == []


def test_snapshot_empty_output_is_failure_not_empty_baseline(tmp_path: Path) -> None:
    """空快照当基线会让 diff 得出「配置被删光」，必须拒绝。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout="  \n")})

    result = switch.SwitchSnapshotCap().run(ctx, {"__runner__": runner})

    assert result.ok is False
    assert result.error.code == "EMPTY_SNAPSHOT"
    assert result.evidence, "失败也要留下原始输出，否则没法证明为什么判定为空"


def test_snapshot_auth_failure_is_not_retryable(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: _exec(
                "show running-config", exit_code=255, stderr="Permission denied (publickey)."
            )
        }
    )

    result = switch.SwitchSnapshotCap().run(ctx, {"__runner__": runner})

    assert result.error.code == "AUTH_FAILED"
    assert result.error.retryable is False, "凭据不对，重试一万次也一样"


def test_snapshot_unreachable_is_retryable(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: _exec(
                "show running-config", exit_code=255, stderr="ssh: connect to host: Connection refused"
            )
        }
    )

    result = switch.SwitchSnapshotCap().run(ctx, {"__runner__": runner})

    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True


def test_snapshot_nonzero_exit_is_not_a_usable_baseline(tmp_path: Path) -> None:
    """退出码非 0 时 combined() 里混着 stderr，拿它当配置行会污染 diff。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: _exec(
                "show running-config", exit_code=1, stderr="% Invalid input detected"
            )
        }
    )

    result = switch.SwitchSnapshotCap().run(ctx, {"__runner__": runner})

    assert result.ok is False
    assert result.error.code == "SNAPSHOT_FAILED"


def test_snapshot_baseline_produces_diff_evidence(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout=AFTER)})

    result = switch.SwitchSnapshotCap().run(
        ctx, {"__runner__": runner, "baseline": BEFORE}
    )

    assert result.ok is True
    assert result.outputs["changed"] is True
    assert result.outputs["added_lines"] >= 2
    assert result.outputs["removed_lines"] >= 1
    diff_ev = [e for e in result.evidence if e.type == EvidenceType.DIFF]
    assert diff_ev and diff_ev[0].meta["changed"] is True
    assert "description new" in _read(ctx, diff_ev[0].meta["rel_path"])


# --------------------------------------------------------------------------
# switch.configure：默认安全
# --------------------------------------------------------------------------


def test_configure_defaults_to_dry_run_and_never_applies(tmp_path: Path) -> None:
    """不提 dry_run 就只出计划；设备配置一个字都不改。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout=BEFORE)})

    result = switch.SwitchConfigureCap().run(
        ctx, {"__runner__": runner, "device": "lab-sw1", "commands": ["set vlan 20"]}
    )

    assert result.ok is True
    assert result.outputs["dry_run"] is True
    assert result.outputs["applied"] is False
    assert result.outputs["applied_count"] == 0
    assert runner.commands == [switch.DEFAULT_SNAPSHOT_COMMAND], "dry-run 下只允许跑只读快照"
    plan = _read(ctx, result.outputs["plan_artifact"])
    assert "set vlan 20" in plan
    assert result.outputs["plan_digest"][:16] in plan


def test_configure_requires_device_before_touching_runner(tmp_path: Path) -> None:
    """没有 device 就没有独占锁，等于允许并发改设备，必须拒绝。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchConfigureCap().run(ctx, {"__runner__": runner, "commands": ["set vlan 20"]})

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "device" in result.summary
    assert runner.calls == []


def test_configure_rejects_unsafe_command_without_running_anything(tmp_path: Path) -> None:
    """全部命令先校验再执行：第一条改了设备就回不去了。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchConfigureCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlan 20", "save; reboot"],
            "dry_run": False,
            "confirm": switch.CONFIRM_TOKEN,
        },
    )

    assert result.error.code == "UNSAFE_COMMAND"
    assert result.error.details["rejected_command"] == "save; reboot"
    assert runner.calls == []


def test_configure_requires_confirm_token_when_dry_run_disabled(tmp_path: Path) -> None:
    """``dry_run: false`` 还不够，必须有人明确授权。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout=BEFORE)})

    result = switch.SwitchConfigureCap().run(
        ctx,
        {"__runner__": runner, "device": "lab-sw1", "commands": ["set vlan 20"], "dry_run": False},
    )

    assert result.ok is False
    assert result.error.code == "CONFIRM_REQUIRED"
    assert runner.calls == [], "门禁不过就不该有任何命令下行，连快照都不必跑"
    assert result.error.details["plan_digest"] == switch.plan_digest_of(["set vlan 20"])


def test_configure_accepts_plan_digest_prefix_as_confirm(tmp_path: Path) -> None:
    """传指纹前 16 位也放行：它证明人看过的就是将要跑的这份命令。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 20": _exec("set vlan 20"),
        }
    )
    digest = switch.plan_digest_of(["set vlan 20"])

    result = switch.SwitchConfigureCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlan 20"],
            "dry_run": False,
            "confirm": digest[:16].upper(),
        },
    )

    assert result.ok is True
    assert result.outputs["applied_count"] == 1


def test_configure_invalid_bool_param_is_invalid_params(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchConfigureCap().run(
        ctx,
        {"__runner__": runner, "device": "lab-sw1", "commands": ["set vlan 20"], "dry_run": "maybe"},
    )

    assert result.error.code == "INVALID_PARAMS"
    assert runner.calls == []


def test_configure_rejects_oversized_plan(tmp_path: Path) -> None:
    """防御 YAML 模板渲染失控把上千条命令砸到实验设备上。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()
    commands = [f"set vlan {i}" for i in range(switch.MAX_CONFIG_COMMANDS + 1)]

    result = switch.SwitchConfigureCap().run(
        ctx, {"__runner__": runner, "device": "lab-sw1", "commands": commands, "dry_run": False}
    )

    assert result.error.code == "INVALID_PARAMS"
    assert result.error.details["command_count"] == len(commands)
    assert runner.calls == []


# --------------------------------------------------------------------------
# switch.configure：下发成功与失败分类
# --------------------------------------------------------------------------


def test_configure_happy_path_records_audit_diff_and_verify(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
            "show vlan 10": _exec("show vlan 10", stdout="vlan 10 description new"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx,
        _configure_params(
            runner,
            commands=["set vlan 10 description new"],
            verify=[{"command": "show vlan 10", "expect": "description new"}],
            timeout_sec=7,
        ),
    )

    assert result.ok is True
    assert result.outputs["applied_count"] == 1
    assert result.outputs["state"] == "applied"
    assert result.outputs["changed"] is True
    assert result.outputs["verify"][0]["passed"] is True
    # 每条下发都用上了传入的超时，不能悄悄退回默认值
    assert all(t == 7 for _, t in runner.calls)

    audit = json.loads(_read(ctx, result.outputs["audit_artifact"]))
    assert audit["state"] == "applied"
    assert audit["applied_count"] == 1
    assert audit["before_sha256"] != audit["after_sha256"]
    assert [c["status"] for c in audit["commands"]] == ["applied"]

    # 前后快照与差异都必须是可复查的独立 artifact
    assert _read(ctx, result.outputs["before_artifact"]).endswith("description old\n")
    assert _read(ctx, result.outputs["after_artifact"]).endswith("vlan 20\n")
    assert "+vlan 20" in _read(ctx, result.outputs["diff_artifact"])


def test_configure_first_command_rejected_is_command_rejected(tmp_path: Path) -> None:
    """一条都没下发成功时，错误码要说「命令被拒」，而不是「部分应用」。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=BEFORE),
            ],
            "set vlan 999": _exec("set vlan 999", exit_code=1, stderr="% Invalid input"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx, _configure_params(runner, commands=["set vlan 999"])
    )

    assert result.ok is False
    assert result.error.code == "COMMAND_REJECTED"
    assert result.error.retryable is False
    assert result.outputs["applied_count"] == 0
    assert result.outputs["state"] == "rejected"


def test_configure_partial_apply_reports_applied_count(tmp_path: Path) -> None:
    """第二条失败就停：已下发条数必须如实报出来，且不继续跑第三条。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=BEFORE + "vlan 20\n"),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
            "set vlan 20": _exec("set vlan 20", exit_code=1, stderr="% Duplicate vlan"),
            "set vlan 30": _exec("set vlan 30"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx,
        _configure_params(
            runner, commands=["set vlan 10 description new", "set vlan 20", "set vlan 30"]
        ),
    )

    assert result.ok is False
    assert result.error.code == "PARTIAL_APPLY"
    assert result.outputs["applied_count"] == 1
    assert result.outputs["state"] == "partial"
    assert "set vlan 30" not in runner.commands, "失败即停，不许继续下发后面的命令"
    assert "1/3 条已下发" in result.summary
    # 已经下发过就绝不能重试，否则会重复下发同一批配置
    assert result.error.retryable is False


def test_configure_unreachable_midway_is_partial_not_retryable(tmp_path: Path) -> None:
    """第二条下发时设备掉线：已经改了 1 条，就绝不能交给引擎自动重试。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=BEFORE),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
            "save": _exec("save", exit_code=255, stderr="ssh: connect to host: Connection timed out"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx, _configure_params(runner, commands=["set vlan 10 description new", "save"])
    )

    assert result.error.code == "PARTIAL_APPLY"
    assert result.outputs["applied_count"] == 1
    assert result.error.retryable is False


def test_configure_unreachable_on_first_command_is_retryable(tmp_path: Path) -> None:
    """一条都没下发 + 设备不可达，才值得让引擎重试。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show running-config", stdout=BEFORE),
            "save": _exec("save", exit_code=255, stderr="ssh: connect to host: Connection refused"),
        }
    )

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner, commands=["save"]))

    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True
    assert result.outputs["applied_count"] == 0


def test_configure_auth_failure_on_before_snapshot_stops_before_applying(tmp_path: Path) -> None:
    """拿不到前置快照就一条配置都不发——没基线就没法证明改了什么。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: _exec(
                "show running-config", exit_code=255, stderr="login incorrect"
            )
        }
    )

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner, commands=["set vlan 20"]))

    assert result.error.code == "AUTH_FAILED"
    assert result.error.retryable is False
    assert "set vlan 20" not in runner.commands
    assert runner.commands == [switch.DEFAULT_SNAPSHOT_COMMAND]


def test_configure_verify_failure_is_verify_failed_not_success(tmp_path: Path) -> None:
    """配置下去了、命令也没报错，但效果没出现 —— 不能算成功。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
            "show vlan 10": _exec("show vlan 10", stdout="vlan 10 description old"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx,
        _configure_params(
            runner,
            commands=["set vlan 10 description new"],
            verify=[{"command": "show vlan 10", "expect": "description new"}],
        ),
    )

    assert result.ok is False
    assert result.error.code == "VERIFY_FAILED"
    assert result.error.retryable is False
    assert result.outputs["applied_count"] == 1
    assert result.outputs["state"] == "applied_unverified"
    assert result.outputs["verify"][0]["passed"] is False
    assert "description new" in result.outputs["verify"][0]["note"]


def test_configure_snapshot_disabled_still_applies_but_warns_in_outputs(tmp_path: Path) -> None:
    """关掉快照是允许的（有人只想要执行），但必须如实说「本次不提供差异」。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"save": _exec("save")})

    result = switch.SwitchConfigureCap().run(
        ctx, _configure_params(runner, commands=["save"], snapshot=False)
    )

    assert result.ok is True
    assert result.outputs["applied_count"] == 1
    assert result.outputs["diff"] == ""
    assert "不提供配置差异" in result.outputs["diff_note"]
    assert runner.commands == ["save"]


def test_configure_reruns_same_plan_instead_of_pretending_to_be_idempotent(
    tmp_path: Path,
) -> None:
    """同一份计划重跑**会**再下发一次——这是刻意的，不是漏了幂等。

    曾有一版按「本节点审计文件里已有同指纹的成功记录」跳过下发，2026-11-26 按
    用户要求摘掉。摘掉的理由不是「先不做」，而是那层保护只覆盖同一个 run 的同一个
    节点：换个节点、换个 run 都看不见，却会让人以为整条链路幂等。一个只在窄条件下
    成立的保护比明确没有保护更容易被误信。

    所以这里断言的是反向行为：第二次照样跑快照、照样下发。如果哪天有人重新加回
    静默跳过，这个用例会红。
    """
    ctx = _ctx(tmp_path)
    cap = switch.SwitchConfigureCap()

    first_runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
        }
    )
    first = cap.run(ctx, _configure_params(first_runner, commands=["set vlan 10 description new"]))
    assert first.ok is True

    second_runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
        }
    )
    second = cap.run(ctx, _configure_params(second_runner, commands=["set vlan 10 description new"]))

    assert second.ok is True
    assert second.outputs["applied"] is True, "重跑就是真下发，不能谎报成跳过"
    assert "reused" not in second.outputs, "已经不做幂等，就不该再吐 reused 字段"
    assert second_runner.commands, "第二次同样要真的下发"
    assert "set vlan 10 description new" in second_runner.commands


def test_configure_runs_snapshot_twice_when_enabled(tmp_path: Path) -> None:
    """前后各一次快照是这个能力的核心承诺：diff 必须来自真实设备状态。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "save": _exec("save"),
        }
    )

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner, commands=["save"]))

    assert result.ok is True
    assert runner.commands.count(switch.DEFAULT_SNAPSHOT_COMMAND) == 2
    assert result.outputs["before_artifact"] != result.outputs["after_artifact"]


def test_configure_exec_error_is_reported_without_crashing(tmp_path: Path) -> None:
    """连 bash/ssh 都起不来（ExecError）也要变成结果，不能把异常抛给引擎。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: ExecError("找不到系统 ssh 命令")})

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner, commands=["save"]))

    assert result.ok is False
    assert result.error.code == "EXEC_ERROR"
    assert result.error.retryable is True
    assert "save" not in runner.commands


def test_configure_after_snapshot_failure_is_snapshot_failed(tmp_path: Path) -> None:
    """配置已经下去了，但变更后快照没拿到 —— 无法举证设备现状，不能报成功。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", exit_code=1, stderr="% Busy, retry later"),
            ],
            "set vlan 20": _exec("set vlan 20"),
        }
    )

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner, commands=["set vlan 20"]))

    assert result.ok is False
    assert result.error.code == "SNAPSHOT_FAILED"
    assert result.error.retryable is False
    # 已经下发的事实必须留在审计里，不能因为后快照失败就假装什么都没发生
    assert result.outputs["applied_count"] == 1
    assert result.outputs["diff"] == ""
    audit = json.loads(_read(ctx, result.outputs["audit_artifact"]))
    assert audit["after_sha256"] == ""
    assert audit["applied"] is True


def test_configure_verify_without_expect_only_requires_exit_zero(tmp_path: Path) -> None:
    """没给 expect 时只校验命令本身跑通，绝不能把「exit 0」说成「配置生效」。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show running-config", stdout=BEFORE),
                _exec("show running-config", stdout=AFTER),
            ],
            "set vlan 20": _exec("set vlan 20"),
            "show vlan": _exec("show vlan", stdout="任意输出"),
        }
    )

    result = switch.SwitchConfigureCap().run(
        ctx,
        _configure_params(
            runner,
            commands=["set vlan 20"],
            verify=[{"command": "show vlan"}],
        ),
    )

    assert result.ok is True
    assert result.outputs["verify"][0]["passed"] is True
    assert result.outputs["verify"][0]["expect"] == ""
