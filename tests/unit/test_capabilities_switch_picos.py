"""switch.picos 能力单测：模式路由、分批、失败分类、物理口 up 前置校验。

全部用 ``tmp_path`` + 假 ShellRunner，**不连真机**（TEAM_SPEC 硬性规则 8）。
PicOS 的真机行为（``cli -c`` 只认分号、``show | display set`` 只在配置模式有效、
40G/100G 口名带括号别名）都固化在下面的夹具里，任何一处被改坏都会有用例变红。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bugfix.capabilities._exec import ExecError
from bugfix.capabilities import switch

from tests.unit.switch_test_helpers import (  # noqa: F401  （夹具重导出）
    FakeRunner,
    _cli_stdout,
    _ctx,
    _exec,
    _iface_stdout,
    _physical_iface_params,
    _picos_params,
    _picos_snapshot_script,
    _port_check_script,
    _read,
)


def test_picos_output_rejected_strict_mode_ignores_generic_error_text() -> None:
    """只读输出不可控：泛化的 ``error:`` 不能当拒绝证据，语法错误才作数。"""
    noisy = "Nov 26 07:01:29 PICOS local0.crit : error: something happened\n"
    assert switch._picos_output_rejected(noisy) == "error:"
    assert switch._picos_output_rejected(noisy, strict=True) is None

    syntax = "Execute command: show bogus.\nsyntax error, expecting 'vlans'\n"
    assert switch._picos_output_rejected(syntax, strict=True) == "syntax error"

# --------------------------------------------------------------------------
# PicOS 驱动：纯函数（模式判定 / 分页清洗 / 脚本拼装）
# --------------------------------------------------------------------------
#
# 这一层的每个函数都是「猜错就改坏设备」的类型：模式判错会让 set 落到只读模式
# （白跑）或让 linux 命令落到 CLI（报错），脚本拼错会少一条 exit discard 把未提交
# 改动留在设备上。所以逐条钉死，而不是只测一条 happy path。


def test_classify_picos_mode_routes_each_kind_of_command() -> None:
    """模式判定按命令语义走，不是按「以什么开头」粗判。"""
    # 配置模式：set/delete/commit/rollback，以及需要 run 前缀的 show
    assert switch.classify_picos_mode("set vlans vlan10 vlan-id 10") == "config"
    assert switch.classify_picos_mode("delete vlans vlan10") == "config"
    assert switch.classify_picos_mode("commit") == "config"
    assert switch.classify_picos_mode("rollback 1") == "config"
    assert switch.classify_picos_mode("run show vlans") == "config"
    # 唯一例外：show | display set 留在配置模式，但不能加 run
    assert switch.classify_picos_mode("show | display set") == "config"
    assert switch.classify_picos_mode("show | display set | match vlan") == "config"
    # 原生模式：show/clear 直接可用
    assert switch.classify_picos_mode("show interface brief") == "native"
    assert switch.classify_picos_mode("clear counters") == "native"
    # Linux shell
    assert switch.classify_picos_mode("sudo tcpdump -c 5 -i swp1 -n") == "linux"
    assert switch.classify_picos_mode("tail -f /var/log/messages") == "linux"
    assert switch.classify_picos_mode("cat /etc/version") == "linux"


def test_classify_picos_mode_falls_back_to_native_not_config() -> None:
    """没见过的命令归到原生模式：猜错时报「非法命令」，不会静默改配置。"""
    assert switch.classify_picos_mode("frobnicate the widget") == "native"
    assert switch.classify_picos_mode("") == "native"


def test_check_picos_command_allows_pipe_and_redirect_but_blocks_splitting() -> None:
    """Linux 模式的 | 和 > 是正常用法；真正要挡的是把一条命令拆成多条。"""
    assert switch.check_picos_command("tail -f /var/log/messages | grep -i bgp") is None
    assert switch.check_picos_command("sudo tcpdump -c 5 -i swp1 -n -w /tmp/cap.pcap") is None
    assert switch.check_picos_command("set vlans vlan10 vlan-id 10") is None
    # 这些会把一条命令拆成多条，绕过逐条审计
    assert switch.check_picos_command("set a 1 ; reboot") is not None
    assert switch.check_picos_command("set a 1 && reboot") is not None
    assert switch.check_picos_command("set a 1 || reboot") is not None
    assert switch.check_picos_command("set a $(reboot)") is not None
    assert switch.check_picos_command("set a `reboot`") is not None
    assert switch.check_picos_command("set a 1\nreboot") is not None
    assert switch.check_picos_command("   ") is not None


def test_strip_pager_noise_removes_more_prompts_and_ansi() -> None:
    """分页噪声混进快照，前后 diff 会把同一份配置算成一堆改动。"""
    raw = "vlan 10\r\n--More--\nvlan 20\n\x1b[31mred\x1b[0m\n(More 50%)\nvlan 30\n"
    cleaned = switch.strip_pager_noise(raw)
    assert "--More--" not in cleaned
    assert "(More 50%)" not in cleaned
    assert "\x1b[" not in cleaned
    assert "\r" not in cleaned
    assert "vlan 10" in cleaned and "vlan 20" in cleaned and "vlan 30" in cleaned
    assert "red" in cleaned
    assert switch.strip_pager_noise("") == ""


def test_build_picos_script_frames_each_mode_and_discards_uncommitted() -> None:
    """没 commit 的配置块必须用 exit discard 收尾，不能把改动留在设备上。

    真机实测：``cli -c`` 只认**分号串联**的单行命令串，内嵌换行会报
    ``syntax error, expecting 'exclusive'.``；``printf | cli`` 只回显提示符、
    不执行命令。所以配置块被压成 ``cli -c 'configure; ...; exit discard'``。
    """
    plain = switch.build_picos_script("config", ["set vlans vlan-id 10"])
    assert plain == "cli -c 'configure; set vlans vlan-id 10; exit discard'"

    committed = switch.build_picos_script("config", ["set a 1", "commit"])
    # 有 commit 就不能再 discard，否则把刚提交的东西又丢一半
    assert committed == "cli -c 'configure; set a 1; commit; exit'"

    # Linux 模式：ssh 本来就落在 bash，不需要 start shell sh（真机上 ``cli -c``
    # 里塞 start shell sh 也不会切换 shell）
    linux = switch.build_picos_script("linux", ["sudo tcpdump -c 5"])
    assert linux == "sudo tcpdump -c 5"

    native = switch.build_picos_script("native", ["show interface brief"])
    # 原生模式也只是「在 PicOS CLI 解析器里执行」，同样要经 cli -c，
    # 否则这条命令会被送进 bash（真机上 `show` 就是 bash 的 not found）
    assert native == "cli -c 'show interface brief'"


def test_build_picos_script_honours_cli_entry_and_quotes_commands() -> None:
    """cli_entry 可覆盖（路径属环境信息）；含引号的命令必须被 shlex 正确转义。"""
    script = switch.build_picos_script(
        "config",
        ['set vlans vlan-id 10 description "my test vlan"'],
        cli_entry="vtysh",
    )
    assert script.startswith("vtysh -c ")
    assert "configure;" in script and "exit discard" in script
    # 单引号命令被 shlex 包进双引号体系，整体仍是一条 -c 参数
    assert '"my test vlan"' in script or "'\"my test vlan\"'" in script


def test_build_picos_script_strips_mode_switch_lines_from_linux_body() -> None:
    """调用方顺手写了 start shell sh / exit 时要剔除，否则它们会被当 Linux 命令跑。"""
    script = switch.build_picos_script(
        "linux", ["start shell sh", "tail -n 5 /var/log/messages", "exit"]
    )
    assert script == "tail -n 5 /var/log/messages"


def test_build_picos_script_raises_on_empty_effective_body() -> None:
    """只剩模式切换命令时不能拼出一条空脚本静默成功。"""
    with pytest.raises(ValueError):
        switch.build_picos_script("linux", ["start shell sh", "exit"])
    with pytest.raises(ValueError):
        switch.build_picos_script("native", [""])


def test_extract_picos_config_lines_keeps_only_config_and_drops_banner() -> None:
    """整段 cli 回显里有横幅和提示符，拿去 diff 会把「没变」算成「改了一堆」。"""
    raw = (
        "Synchronizing configuration...OK.\r\n"
        "Welcome to PICOS\r\n"
        "admin@PICOS> \r\n"
        "Execute command: configure.\r\n"
        "admin@PICOS# \r\n"
        "Execute command: show | display set.\r\n"
        "    set vlans vlan-id 95\r\n"
        ">   set vlans vlan-id 96\r\n"
        "\r\n"
        "admin@PICOS# \r\n"
    )
    assert switch.extract_picos_config_lines(raw) == (
        "set vlans vlan-id 95\nset vlans vlan-id 96"
    )
    # 空配置 = 合法空串（不是失败）
    assert switch.extract_picos_config_lines("admin@PICOS> \n") == ""


def test_build_picos_script_rejects_unknown_mode() -> None:
    """未知模式必须报错，不能猜一个默认模式把命令下发出去。"""
    with pytest.raises(ValueError):
        switch.build_picos_script("telepathy", ["set a 1"])


def test_build_picos_script_skips_cli_wrapper_when_login_is_already_cli() -> None:
    """登录后已在 PicOS CLI 时，绝不能再套一层 ``cli -c``。

    真机踩过：``/etc/passwd`` 里 shell 是 ``/pica/bin/pica_sh`` 的账号（guest）
    登录后**直接**在原生 CLI 里，那时 ``cli`` 这个命令根本不存在，拼出来的
    ``cli -c '...'`` 会被当成一条未知命令——用户看到的是「设备不认这条配置」，
    实际是平台多套了一层启动器。
    """
    script = switch.build_picos_script(
        switch.PICOS_MODE_CONFIG,
        ["set vlans vlan-id 95", "commit"],
        login_shell=switch.PICOS_LOGIN_SHELL_CLI,
    )

    assert "cli -c" not in script
    assert "configure" in script and "set vlans vlan-id 95" in script
    # 逐行喂给交互式 CLI：模式边界仍要框住（configure ... exit）。
    assert script.split("\n")[0] == "configure"
    assert script.split("\n")[-1] == "exit"


def test_build_picos_script_keeps_mode_switch_for_linux_when_login_is_cli() -> None:
    """CLI 登录下跑 Linux 命令，``start shell sh`` 是**必需**的，不能剔掉。

    与 bash 登录的规则刚好相反：bash 登录下 ``start shell sh`` 是多余的
    （会变成 start: not found），CLI 登录下没有它就进不了 Linux shell。
    """
    script = switch.build_picos_script(
        switch.PICOS_MODE_LINUX,
        ["uname -a"],
        login_shell=switch.PICOS_LOGIN_SHELL_CLI,
    )

    assert script.split("\n")[0] == "start shell sh"
    assert "uname -a" in script
    assert script.split("\n")[-1] == "exit"


def test_build_picos_script_rejects_unknown_login_shell() -> None:
    """未知登录语境必须报错：猜错的代价是整套命令都下发不了。"""
    with pytest.raises(ValueError):
        switch.build_picos_script(
            switch.PICOS_MODE_NATIVE, ["show version"], login_shell="zsh"
        )


def test_picos_rejects_unknown_login_shell_param(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner()
    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "commands": ["show version"],
            "login_shell": "powershell",
        },
    )
    assert result.error.code == "INVALID_PARAMS"
    assert "login_shell" in result.error.message
    assert runner.calls == []


def test_picos_login_shell_cli_builds_unwrapped_config_script(tmp_path: Path) -> None:
    """端到端确认：``login_shell: cli`` 真的走到下发的脚本里，且不带 cli 包装。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("x", stdout="Commit OK.\nSave done.\n"))

    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlans vlan-id 95", "commit"],
            "dry_run": False,
            "confirm": switch.CONFIRM_TOKEN,
            "snapshot": False,
            "login_shell": switch.PICOS_LOGIN_SHELL_CLI,
        },
    )

    assert result.ok is True, result.summary
    assert result.outputs["login_shell"] == switch.PICOS_LOGIN_SHELL_CLI
    assert runner.calls, "必须真的下发"
    for command, _timeout in runner.calls:
        assert "cli -c" not in command, f"CLI 登录下不该出现 cli -c 包装：{command}"


def test_picos_login_shell_defaults_to_bash(tmp_path: Path) -> None:
    """不传 ``login_shell`` 时按 bash 处理（真机 admin 的实际情况）。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("x", stdout="Commit OK.\nSave done.\n"))

    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlans vlan-id 95", "commit"],
            "dry_run": False,
            "confirm": switch.CONFIRM_TOKEN,
            "snapshot": False,
        },
    )

    assert result.ok is True, result.summary
    assert result.outputs["login_shell"] == switch.PICOS_LOGIN_SHELL_BASH
    assert any("cli -c" in command for command, _ in runner.calls)


def test_plan_picos_blocks_merges_same_mode_and_autocommits_rollback() -> None:
    """同模式合块（一次 configure 全覆盖），rollback 没带 commit 时补一条并标注。"""
    blocks = switch._plan_picos_blocks(
        [
            "set vlans vlan10 vlan-id 10",
            "set vlans vlan10 vlan-id 20",
            "show interface brief",
            "rollback 1",
        ]
    )
    assert [b["mode"] for b in blocks] == ["config", "native", "config"]
    assert blocks[0]["commands"] == [
        "set vlans vlan10 vlan-id 10",
        "set vlans vlan10 vlan-id 20",
    ]
    # rollback 不 commit 等于什么都没做，这里补的 commit 必须可见
    assert blocks[2]["commands"] == ["rollback 1", "commit"]
    assert blocks[2]["auto_commit"] is True

    # 关掉自动补 commit 时不许偷偷加
    raw = switch._plan_picos_blocks(["rollback 1"], auto_commit_rollback=False)
    assert raw[0]["commands"] == ["rollback 1"]
    assert raw[0]["auto_commit"] is False


def test_picos_command_is_write_distinguishes_read_from_write() -> None:
    """写/读判定决定要不要 device 锁与 confirm，判错就是绕过门禁。"""
    for write in ("set vlans vlan10 vlan-id 10", "delete vlans vlan10", "commit", "rollback 1"):
        assert switch._picos_command_is_write(write) is True, write
    for read in ("show interface brief", "show | display set", "run show vlans", "ping 192.0.2.1"):
        assert switch._picos_command_is_write(read) is False, read


def test_module_all_names_are_actually_defined() -> None:
    """__all__ 里写了但没定义的名字会让 from ... import 直接 AttributeError。"""
    for name in switch.__all__:
        assert hasattr(switch, name), f"__all__ 声明了 {name} 但模块里没有"


# --------------------------------------------------------------------------
# switch.picos：门禁（dry-run / device / confirm / 非法命令）
# --------------------------------------------------------------------------


def test_picos_defaults_to_dry_run_and_never_touches_device(tmp_path: Path) -> None:
    """默认 dry_run：只交付「会怎么下发」，一条命令都不许跑。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlans vlan10 vlan-id 10"],
        },
    )

    assert result.ok is True
    assert result.outputs["dry_run"] is True
    assert result.outputs["applied"] is False
    assert result.outputs["applied_blocks"] == 0
    assert runner.calls == [], "dry-run 不许碰设备"
    assert "set vlans vlan10 vlan-id 10" in _read(ctx, result.outputs["plan_artifact"])
    assert "confirm: APPLY" in result.summary


def test_picos_requires_device_for_write_commands(tmp_path: Path) -> None:
    """写命令没有 device 就没有互斥锁，必须在执行前拒绝。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchPicosCap().run(
        ctx, {"__runner__": runner, "commands": ["set vlans vlan10 vlan-id 10"]}
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert runner.calls == []


def test_picos_readonly_command_runs_without_device_lock(tmp_path: Path) -> None:
    """纯查看不需要锁：不给 device 也应该能跑（否则每次看配置都要抢锁）。"""
    ctx = _ctx(tmp_path)
    script = switch.build_picos_script("config", ["show | display set"])
    runner = FakeRunner({script: _exec(script, stdout="set vlans vlan10 vlan-id 10\n")})

    result = switch.SwitchPicosCap().run(
        ctx, {"__runner__": runner, "commands": ["show | display set"]}
    )

    assert result.ok is True
    assert result.outputs["state"] == "observed"
    assert result.outputs["applied_blocks"] == 1
    assert runner.calls == [(script, 60)]


def test_picos_rejects_unsafe_command_before_running_anything(tmp_path: Path) -> None:
    """一条非法命令就要整体拒绝，不能「先跑合法的那几条」。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlans vlan10 vlan-id 10", "set a 1 ; reboot"],
        },
    )

    assert result.ok is False
    assert result.error.code == "UNSAFE_COMMAND"
    assert result.error.details["rejected_command"] == "set a 1 ; reboot"
    assert runner.calls == []


def test_picos_requires_confirm_token_when_dry_run_disabled(tmp_path: Path) -> None:
    """关掉 dry_run 就必须有 confirm 令牌，否则一次手滑就改了设备。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": runner,
            "device": "lab-sw1",
            "commands": ["set vlans vlan10 vlan-id 10"],
            "dry_run": False,
        },
    )

    assert result.ok is False
    assert result.error.code == "CONFIRM_REQUIRED"
    assert result.error.details["plan_digest"]
    assert runner.calls == []


def test_picos_rejects_unknown_bool_param_instead_of_guessing(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = switch.SwitchPicosCap().run(
        ctx,
        {
            "__runner__": FakeRunner(),
            "device": "lab-sw1",
            "commands": ["set a 1"],
            "dry_run": "maybe",
        },
    )
    assert result.error.code == "INVALID_PARAMS"


def test_picos_requires_commands_param(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = switch.SwitchPicosCap().run(ctx, {"__runner__": FakeRunner()})
    assert result.error.code == "INVALID_PARAMS"


# --------------------------------------------------------------------------
# switch.picos：下发成功与失败分类
# --------------------------------------------------------------------------


def test_picos_happy_path_commits_snapshots_and_diffs(tmp_path: Path) -> None:
    """成功路径：前快照→下发→后快照→diff→审计，一条不少都要落盘。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script(
        "config", ["set vlans vlan10 vlan-id 10", "commit"]
    )
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 10")),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, _picos_params(runner, timeout_sec=7)
    )

    assert result.ok is True
    assert result.outputs["state"] == "applied"
    assert result.outputs["committed"] is True
    assert result.outputs["applied_blocks"] == 1
    assert result.outputs["applied_commands"] == 2
    assert "+set vlans vlan10 vlan-id 10" in result.outputs["diff"]
    assert result.outputs["changed"] is True
    # 超时必须真的传下去，不能悄悄用默认值
    assert all(t == 7 for _, t in runner.calls)

    audit = json.loads(_read(ctx, result.outputs["audit_artifact"]))
    assert audit["state"] == "applied"
    assert audit["committed"] is True
    assert audit["before_sha256"] != audit["after_sha256"]
    assert audit["total_commands"] == 2
    # 每条命令的脚本与输出都必须是可复查的独立 artifact
    assert _read(ctx, result.outputs["evidence"][1]).startswith("$ [config]")


def test_picos_rollback_gets_auto_commit_and_is_audited(tmp_path: Path) -> None:
    """rollback 不 commit 等于没做；补的 commit 必须出现在审计里让人看得见。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["rollback 1", "commit"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout()),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, _picos_params(runner, commands=["rollback 1"])
    )

    assert result.ok is True
    assert result.outputs["blocks"][0]["commands"] == ["rollback 1", "commit"]
    assert result.outputs["blocks"][0]["auto_commit"] is True
    assert result.outputs["committed"] is True
    assert block in runner.commands


def test_picos_dry_run_plan_warns_about_auto_commit(tmp_path: Path) -> None:
    """dry-run 就要告诉人「这条 commit 是我补的」，别让人以为是自己写的。"""
    ctx = _ctx(tmp_path)
    result = switch.SwitchPicosCap().run(
        ctx,
        {"__runner__": FakeRunner(), "device": "lab-sw1", "commands": ["rollback default"]},
    )
    plan = _read(ctx, result.outputs["plan_artifact"])
    assert "已自动补一条 commit" in plan
    assert "rollback default" in plan


def test_picos_uncommitted_apply_is_success_but_says_not_effective(tmp_path: Path) -> None:
    """下发成功但没 commit：设备上没变化，summary 必须说清楚，不能让人误读。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, _picos_params(runner, commands=["set vlans vlan10 vlan-id 10"])
    )

    assert result.ok is True
    assert result.outputs["state"] == "applied_uncommitted"
    assert result.outputs["committed"] is False
    assert "没有 commit" in result.summary
    assert result.outputs["changed"] is False


def test_picos_rejected_command_is_command_rejected_not_partial(tmp_path: Path) -> None:
    """一块都没成功时错误码要说「命令被拒」，不能说「部分应用」。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10", "commit"])
    runner = FakeRunner(
        {
            snap: [_exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20"))],
            block: _exec(block, stdout="syntax error: unknown token\n"),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "COMMAND_REJECTED"
    assert result.error.retryable is False
    assert result.outputs["applied_blocks"] == 0
    assert result.outputs["state"] == "rejected"


def test_picos_partial_apply_never_retries(tmp_path: Path) -> None:
    """已经下发成功一块就绝不能重试，否则那部分配置会被重复下发。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block1 = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10"])
    block2 = switch.build_picos_script("linux", ["sudo tcpdump -c 5 -i swp1 -n"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 10")),
            ],
            block1: _exec(block1),
            block2: _exec(block2, exit_code=1, stderr="tcpdump: swp1: No such device"),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx,
        _picos_params(
            runner,
            commands=["set vlans vlan10 vlan-id 10", "sudo tcpdump -c 5 -i swp1 -n"],
        ),
    )

    assert result.ok is False
    assert result.error.code == "PARTIAL_APPLY"
    assert result.error.retryable is False
    assert result.outputs["applied_blocks"] == 1
    assert result.outputs["total_blocks"] == 2
    assert result.outputs["state"] == "partial"
    assert "1/2 块完成" in result.summary
    # 默认 stop_on_error=true：说停就真的停了。
    assert result.outputs["stop_on_error"] is True
    assert result.outputs["failed_blocks"] == 1
    assert "失败即停" in result.summary
    # 失败块之后没有任何后续块被下发（块数本来就到此为止，这里确认没重试）。
    assert runner.commands.count(block2) == 1


def test_picos_stop_on_error_true_skips_remaining_blocks(tmp_path: Path) -> None:
    """``stop_on_error=true`` 时第 2 块失败后，第 3 块一次都不许发。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block1 = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10"])
    block2 = switch.build_picos_script("linux", ["cat /nonexistent/two"])
    block3 = switch.build_picos_script("native", ["show version"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
            ],
            block1: _exec(block1),
            block2: _exec(block2, exit_code=1, stderr="cat: /nonexistent/two: No such file"),
            block3: _exec(block3),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx,
        _picos_params(
            runner,
            commands=[
                "set vlans vlan10 vlan-id 10",
                "cat /nonexistent/two",
                "show version",
            ],
        ),
    )

    assert result.ok is False
    assert result.outputs["total_blocks"] == 3
    assert result.outputs["applied_blocks"] == 1
    assert result.outputs["failed_blocks"] == 1
    assert block3 not in runner.commands, "stop_on_error=true 时后续块必须一次都不发"
    assert "失败即停" in result.summary
    # 没跑的第 3 块不该被算成「失败」
    assert "1 块失败" not in result.summary


def test_picos_stop_on_error_false_continues_and_says_so(tmp_path: Path) -> None:
    """``stop_on_error=false`` 时确实继续下发，就绝不能说「失败即停」。

    真机语义要人看懂：一块失败后设备可能停在「进了 configure 但没 commit」
    的状态，后续块的 commit 会把前面失败的半截配置一起提交。文案说「失败即停」
    等于掩盖了一次部分提交。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block1 = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10"])
    block2 = switch.build_picos_script("linux", ["sudo tcpdump -c 5 -i swp1 -n"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
            ],
            block1: _exec(block1, stdout="syntax error: unknown token\n"),
            block2: _exec(block2),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx,
        _picos_params(
            runner,
            commands=["set vlans vlan10 vlan-id 10", "sudo tcpdump -c 5 -i swp1 -n"],
            stop_on_error=False,
        ),
    )

    assert result.ok is False
    assert result.outputs["stop_on_error"] is False
    assert result.outputs["failed_blocks"] == 1
    # 一块失败、另一块继续跑成功
    assert result.outputs["applied_blocks"] == 1
    assert result.outputs["total_blocks"] == 2
    assert block2 in runner.commands, "stop_on_error=false 必须继续下发后续块"
    # 文案必须与行为一致
    assert "失败即停" not in result.summary
    assert "stop_on_error=false" in result.summary
    assert "1 块失败" in result.summary


def test_picos_stop_on_error_false_reports_first_failure_not_last(
    tmp_path: Path,
) -> None:
    """多块失败时摘要只留第一处原因。

    后续块失败往往是前一块把设备留在半截状态导致的连带结果，把最后一条
    当根因会把人往错误方向带。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block1 = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10"])
    block2 = switch.build_picos_script("linux", ["cat /nonexistent/one"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
            ],
            block1: _exec(block1, stdout="syntax error: first boom\n"),
            block2: _exec(block2, exit_code=1, stderr="cat: /nonexistent/one: No such file"),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx,
        _picos_params(
            runner,
            commands=["set vlans vlan10 vlan-id 10", "cat /nonexistent/one"],
            stop_on_error=False,
        ),
    )

    assert result.ok is False
    assert result.outputs["failed_blocks"] == 2
    # 摘要只留第 1 块的原因，不能留第 2 块（那是连带结果）
    assert "第 1 块" in result.summary
    assert "第 2 块" not in result.summary
    # 审计里两处原因都要留全：摘要挑一条是为了好看，不是为了毁灭证据
    audit = json.loads(_read(ctx, result.outputs["audit_artifact"]))
    assert len(audit["failed_notes"]) == 2
    assert audit["failed_notes"][0].startswith("第 1 块")
    assert audit["failed_notes"][1].startswith("第 2 块")


def test_picos_linux_output_containing_error_words_is_not_a_rejection(
    tmp_path: Path,
) -> None:
    """Linux 模式的输出是任意命令的自然输出，里面的 ``error:`` 不能当拒绝证据。

    真机踩过：``tail /var/log/messages`` 的输出正文里就有
    ``error: PAM: Authentication failure for admin from ...``。若对这个模式也做
    文本拒绝判定，「看日志」这个最常用的只读操作就会自己把自己判成失败。
    """
    ctx = _ctx(tmp_path)
    script = switch.build_picos_script("linux", ["tail -n 2 /var/log/messages"])
    runner = FakeRunner(
        {
            script: _exec(
                script,
                stdout=(
                    "Nov 26 07:01:29 PICOS auth.err sshd[9665]: "
                    "error: PAM: Authentication failure for admin from 192.0.2.10\n"
                ),
            )
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, {"__runner__": runner, "commands": ["tail -n 2 /var/log/messages"]}
    )

    assert result.ok is True
    assert result.outputs["state"] == "observed"
    assert result.error is None


def test_picos_linux_nonzero_exit_still_fails(tmp_path: Path) -> None:
    """不做文本判定 ≠ 放过失败：退出码非 0 的 linux 命令仍然要报错。"""
    ctx = _ctx(tmp_path)
    script = switch.build_picos_script("linux", ["cat /nonexistent/file"])
    runner = FakeRunner(
        {
            script: _exec(
                script, exit_code=1, stderr="cat: /nonexistent/file: No such file"
            )
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, {"__runner__": runner, "commands": ["cat /nonexistent/file"]}
    )

    assert result.ok is False
    assert result.error.code == "COMMAND_REJECTED"
    assert result.outputs["state"] == "rejected"


def test_picos_unreachable_on_first_block_is_retryable(tmp_path: Path) -> None:
    """一条都没下发成功时的设备不可达可以重试：现场没被改过。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10", "commit"])
    runner = FakeRunner(
        {
            snap: [_exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20"))],
            block: _exec(
                block,
                exit_code=255,
                stderr="ssh: connect to host lab-sw1 port 22: Connection timed out\n",
            ),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True
    assert result.outputs["applied_blocks"] == 0


def test_picos_auth_failure_stops_before_touching_config(tmp_path: Path) -> None:
    """认证失败永远不可重试，而且必须停在前快照，一条配置都不许下发。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    runner = FakeRunner(
        {snap: _exec(snap, exit_code=255, stderr="Permission denied (publickey).\n")}
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "AUTH_FAILED"
    assert result.error.retryable is False
    assert runner.calls == [(snap, 60)], "认证失败后不许再下发任何命令"


def test_picos_snapshot_without_cli_marker_is_failure(tmp_path: Path) -> None:
    """空输出有两种含义，必须靠 ``Execute command:`` 标记区分。

    一种是真的空配置（出厂 / 刚 rollback default），那是合法基线；另一种是
    PicOS CLI 通道压根没通（调用了不存在的启动器），这时把空串当基线会让后续
    diff 得出「配置被删光」。只有缺标记才算失败。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    runner = FakeRunner({snap: _exec(snap, stdout="   \n")})

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "SNAPSHOT_FAILED"
    assert "Execute command" in result.error.message
    assert runner.calls == [(snap, 60)]


def test_picos_empty_config_is_valid_baseline_not_failure(tmp_path: Path) -> None:
    """设备是空配置时必须能刷进去——否则干净设备永远配不上（真机踩过）。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["set vlans vlan-id 95", "commit"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout()),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan-id 95")),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, _picos_params(runner, commands=["set vlans vlan-id 95", "commit"])
    )

    assert result.ok is True
    assert result.outputs["state"] == "applied"
    assert "+set vlans vlan-id 95" in result.outputs["diff"]


def test_picos_snapshot_disabled_still_applies_but_says_no_diff(tmp_path: Path) -> None:
    """关快照也要明说「本次不提供差异」，否则下游把空 diff 当「没变化」。"""
    ctx = _ctx(tmp_path)
    block = switch.build_picos_script(
        "config", ["set vlans vlan10 vlan-id 10", "commit"]
    )
    runner = FakeRunner({block: _exec(block)})

    result = switch.SwitchPicosCap().run(
        ctx, _picos_params(runner, snapshot=False)
    )

    assert result.ok is True
    assert result.outputs["state"] == "applied"
    assert result.outputs["diff"] == ""
    assert "未采集前后快照" in result.outputs["diff_note"]
    assert result.outputs["diff_artifact"] == ""


def test_picos_reruns_same_plan_instead_of_pretending_to_be_idempotent(
    tmp_path: Path,
) -> None:
    """同一份 PicOS 计划重跑**会**再下发——刻意如此，理由同 switch.configure。

    原来按本节点审计文件跳过下发的那层去重已于 2026-11-26 按用户要求摘掉。
    这条用例固定住「重跑就真跑」这个语义：谁再悄悄加回跳过，它会红。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script(
        "config", ["set vlans vlan10 vlan-id 10", "commit"]
    )

    def _fresh_runner() -> FakeRunner:
        return FakeRunner(
            {
                snap: [
                    _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                    _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 10")),
                ],
                block: _exec(block),
            }
        )

    first = switch.SwitchPicosCap().run(ctx, _picos_params(_fresh_runner()))
    assert first.ok is True

    second_runner = _fresh_runner()
    second = switch.SwitchPicosCap().run(ctx, _picos_params(second_runner))

    assert second.ok is True
    assert second.outputs["applied"] is True, "重跑就是真下发，不能谎报成跳过"
    assert "reused" not in second.outputs
    assert "idempotent_skip" not in second.outputs
    assert second_runner.commands, "第二次同样要真的下发"


def test_picos_exec_error_is_reported_without_crashing(tmp_path: Path) -> None:
    """runner 起不来（ExecError）要变成可重试的 EXEC_ERROR，不能冒泡崩掉节点。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script(
        "config", ["set vlans vlan10 vlan-id 10", "commit"]
    )
    runner = FakeRunner(
        {
            snap: [_exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20"))],
            block: ExecError("bash 不存在"),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "EXEC_ERROR"
    assert result.error.retryable is True
    assert result.outputs["applied_blocks"] == 0


def test_picos_splits_long_plan_into_batches_that_each_commit(tmp_path: Path) -> None:
    """超过一批上限不再拒绝，改成自动分批，且每批都要自己 commit。

    为什么不能只是「切两段发下去」：每批的脚本收尾是 ``exit discard``，
    第 1 批不 commit，那批改动会随连接一起消失，第 2 批再 commit 也补不回来。
    """
    ctx = _ctx(tmp_path)
    commands = [f"set vlans vlan{n} vlan-id {n}" for n in range(switch.MAX_PICOS_COMMANDS + 1)]
    result = switch.SwitchPicosCap().run(
        ctx,
        {"__runner__": FakeRunner(), "device": "lab-sw1", "commands": commands},
    )

    assert result.ok is True
    assert result.outputs["batches"] == 2
    blocks = result.outputs["blocks"]
    assert [b["batch"] for b in blocks] == [1, 2]
    for block in blocks:
        # 每块末尾都补了 commit，且标明「这是分批补的」而不是 rollback 补的
        assert block["commands"][-1] == "commit"
        assert block["auto_commit"] is True
        assert block["auto_commit_reason"] == "batch"


def test_plan_picos_batches_commits_every_write_block_not_just_the_last() -> None:
    """一个 batch 内部可能切出多个 config 块，每块都必须有 commit。

    中间插一条 native 命令就会把一个 batch 切成 config / native / config。
    若只给最后一块补 commit，前面那块收尾是 exit discard —— 里面几十条
    set 一条都不会留在设备上，而 outputs 却会报它们全部 applied。
    """
    commands = (
        [f"set vlans vlan{n} vlan-id {n}" for n in range(100)]
        + ["show version"]
        + [f"set vlans vlan{n} vlan-id {n}" for n in range(100, 200)]
        + ["set vlans vlan999 vlan-id 999"]
    )
    blocks, count = switch._plan_picos_batches(commands)

    assert count == 2
    config_blocks = [b for b in blocks if b["mode"] == switch.PICOS_MODE_CONFIG]
    assert len(config_blocks) == 3  # 第 1 批被 native 切成两块
    for block in config_blocks:
        assert block["commands"][-1] == "commit"
        assert block["auto_commit_reason"] == "batch"


def test_plan_picos_batches_leaves_readonly_blocks_uncommitted() -> None:
    """纯读的 config 块不能补 commit：那会把「看一眼」变成「提交一次」。"""
    blocks, count = switch._plan_picos_batches(["show | display set"] * 250)

    assert count == 2
    for block in blocks:
        assert "commit" not in block["commands"]
        assert block.get("auto_commit") is not True


def test_plan_picos_batches_commits_again_when_commit_is_not_at_tail() -> None:
    """commit 在块中间时，它后面的写命令仍然没有提交，必须再补一条。

    反例：`set A; commit; set B` —— 块里出现过 commit，但只覆盖了 A；
    B 仍是未提交状态，块收尾 exit discard 一样会丢掉它。
    """
    commands = ["set vlans vlan1 vlan-id 1", "commit", "set vlans vlan2 vlan-id 2"] + [
        f"set vlans vlan{n} vlan-id {n}" for n in range(3, 250)
    ]
    blocks, _ = switch._plan_picos_batches(commands)

    for block in blocks:
        assert block["commands"][-1] == "commit"


def test_plan_picos_batches_does_not_append_duplicate_commit() -> None:
    """块末尾已经是 commit 的，不要再追加一条（否则会提交两次）。

    构造方式：第 1 批正好 200 条，最后一条就是 commit —— 这时末尾已经有
    commit 兜住全批，再加一条纯属重复提交。
    """
    first_batch = [f"set vlans vlan{n} vlan-id {n}" for n in range(1, 200)] + ["commit"]
    commands = first_batch + [f"set vlans vlan{n} vlan-id {n}" for n in range(200, 260)]
    blocks, count = switch._plan_picos_batches(commands)

    assert count == 2
    for block in blocks:
        assert block["commands"][-1] == "commit"
        assert block["commands"].count("commit") == 1

# ---------------------------------------------------------------------------
# 物理口 up 前置校验（用户要求：配物理口之前必须确认物理口是 up 的）
#
# 背景：物理层没通时，任何「配了没生效」都会长得像软件 bug。用户要的是在源头
# 挡掉这种噪声，而不是事后靠人分辨。所以这些用例的核心断言不是「有没有报错」，
# 而是「有没有在口 down 的情况下真的下发过配置」。
# ---------------------------------------------------------------------------


def test_extract_physical_ports_finds_ports_wherever_they_appear() -> None:
    """端口名在不同命令里的位置不同，按位置取会漏。

    ``set interface gigabit-ethernet ge-1/1/1 ...`` 里端口在第 4 个词，
    ``set protocols spanning-tree pvst vlan 10 interface ge-1/1/2 ...`` 里在第 7 个词。
    所以只能按「长得像物理口」来识别。
    """
    assert switch.extract_physical_ports(
        "set interface gigabit-ethernet ge-1/1/1 family ethernet-switching"
    ) == ["ge-1/1/1"]
    assert switch.extract_physical_ports(
        "set protocols spanning-tree pvst vlan 10 interface xe-1/1/2 path-cost 100"
    ) == ["xe-1/1/2"]
    # 同一条命令里出现两次只算一个
    assert switch.extract_physical_ports(
        "set interface te-1/1/1 description te-1/1/1"
    ) == ["te-1/1/1"]


def test_extract_physical_ports_ignores_non_physical_objects() -> None:
    """VLAN / 聚合口 / 回环口没有物理链路状态，不能被当成物理口去要求 up。"""
    assert switch.extract_physical_ports("set vlans vlan10 vlan-id 10") == []
    assert switch.extract_physical_ports("set interface bonding ae1 mode 802.3ad") == []
    assert switch.extract_physical_ports("set interface loopback lo mtu 1500") == []


def test_extract_physical_ports_does_not_expand_range_notation() -> None:
    """区间写法 ``ge-1/1/1-4`` 不展开，也不算抽出端口。

    PicOS 自己就不认区间（``set`` 回 ``argument ... is not valid``、``delete`` 回
    ``syntax error``）。替设备把它拆成 4 个单口，改变不了「设备不认」这件事，
    只会让一条注定失败的命令看起来被认真处理过。正确做法是认出来、明确拒绝。
    """
    command = "set interface gigabit-ethernet ge-1/1/1-4 family ethernet-switching"

    assert switch.extract_physical_ports(command) == []
    # 但它必须被认成「像端口」，否则会被当成「与物理口无关」而跳过整道闸
    assert switch.unsupported_port_tokens(command) == ["ge-1/1/1-4"]


def test_extract_physical_ports_does_not_expand_comma_list() -> None:
    """逗号列表 ``ge-1/1/1,ge-1/1/2`` 同样不展开。"""
    command = "set interface gigabit-ethernet ge-1/1/1,ge-1/1/2 mtu 9000"

    assert switch.extract_physical_ports(command) == []
    assert switch.unsupported_port_tokens(command) == ["ge-1/1/1,ge-1/1/2"]


def test_unsupported_port_tokens_flags_unparsable_port_like_arguments() -> None:
    """像端口但写法不认识时要能挑出来，而不是当成「这条命令不涉及端口」。"""
    assert switch.unsupported_port_tokens(
        "set interface gigabit-ethernet Gi1/1/1 family ethernet-switching"
    ) == ["Gi1/1/1"]
    # 正常的不会被挑出来
    assert switch.unsupported_port_tokens(
        "set interface gigabit-ethernet ge-1/1/1 family ethernet-switching"
    ) == []
    # PicOS 不认的区间写法要被挑出来（不是静默忽略）
    assert switch.unsupported_port_tokens(
        "set interface gigabit-ethernet ge-1/1/1-4 mtu 9000"
    ) == ["ge-1/1/1-4"]
    # 逗号列表（含被截断的末尾逗号）同样算「像端口」，不能当成没提到端口
    assert switch.unsupported_port_tokens(
        "set interface gigabit-ethernet ge-1/1/1,ge-1/1/2 mtu 9000"
    ) == ["ge-1/1/1,ge-1/1/2"]
    assert switch.unsupported_port_tokens(
        "set interface gigabit-ethernet ge-1/1/1, mtu 9000"
    ) == ["ge-1/1/1,"]
    # 纯逻辑配置不该被误判
    assert switch.unsupported_port_tokens("set vlans vlan10 vlan-id 10") == []
    assert switch.unsupported_port_tokens("set interface bonding ae1 mode 802.3ad") == []


def test_picos_rejects_unrecognised_port_notation_instead_of_silently_skipping(
    tmp_path: Path,
) -> None:
    """写命令里有认不出的端口写法：拒绝，而不是静默跳过端口校验。

    静默跳过等于让这道闸在一个子集上失效，而调用方以为它在生效——那比没有这道
    闸更危险，因为人不会再去看端口。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("x"))
    params = _picos_params(
        runner,
        commands=[
            "set interface gigabit-ethernet Gi1/1/1 family ethernet-switching",
            "commit",
        ],
        dry_run=False,
        confirm="APPLY",
        device="SW1",
    )

    result = switch.SwitchPicosCap().run(ctx, params)

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "Gi1/1/1" in result.error.message
    # failure() 的 kwargs 落在 error.details，不在 outputs（没有产出可言）
    assert result.error.details["unsupported"] == ["Gi1/1/1"]
    # 一条命令都没发出去：连端口检查都没跑（不知道是哪个口，查了也没意义）
    assert runner.calls == []


def test_picos_rejects_range_notation_instead_of_expanding_it(tmp_path: Path) -> None:
    """区间写法在真机上注定失败，能力应当直接拒绝，而不是拆成 4 个口去查。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("x"))
    params = _picos_params(
        runner,
        commands=[
            "set interface gigabit-ethernet ge-1/1/1-4 family ethernet-switching",
            "commit",
        ],
        dry_run=False,
        confirm="APPLY",
        device="SW1",
    )

    result = switch.SwitchPicosCap().run(ctx, params)

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "ge-1/1/1-4" in result.error.message
    assert result.error.details["unsupported"] == ["ge-1/1/1-4"]
    # 连端口检查都没跑：不知道要查哪个口，查了也没意义
    assert runner.calls == []


def test_parse_interface_status_reads_status_column_not_description() -> None:
    """必须读 ``Status`` 列：Description 里也可能出现 "Down" 字样。"""
    text = _iface_stdout(
        "ge-1/1/1        Enabled     Up      Disabled      Full    1Gb/s    uplink-Down-Stairs",
        "ge-1/1/2        Enabled     Down    Disabled      Full    Auto     spare",
    )

    statuses = switch.parse_interface_status(text)

    assert statuses == {"ge-1/1/1": "up", "ge-1/1/2": "down"}


def test_parse_interface_status_strips_bracketed_port_alias() -> None:
    """真机上 40G/100G 口带括号别名（``te-1/1/1(49)``），必须能认出来。

    这条是实测缺陷：旧实现直接拿 ``words[0]`` 去匹配端口正则，``te-1/1/1(49)``
    匹配不上 → 整行被跳过 → 调用方查不到状态 → 明明 up 的口被判「未知」而拒绝
    下发。少解析一行不是「少一条信息」，是让这类口永远配不上去。
    """
    text = _iface_stdout(
        "ge-1/1/1        Enabled     Up      Disabled      Full    1Gb/s",
        "te-1/1/1(49)    Enabled     Up      Disabled      Full    40Gb/s",
        "te-1/1/2(50)    Enabled     Down    Disabled      Full    Auto",
    )

    statuses = switch.parse_interface_status(text)

    assert statuses == {"ge-1/1/1": "up", "te-1/1/1": "up", "te-1/1/2": "down"}


def test_picos_allows_config_on_bracketed_te_port_that_is_up(tmp_path: Path) -> None:
    """带括号别名的 te 口是 up 时必须放行——回归实测缺陷。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    check = _port_check_script()
    block = switch.build_picos_script(
        "config", ["set interface gigabit-ethernet te-1/1/1 mtu 9000", "commit"]
    )
    runner = FakeRunner(
        {
            check: _exec(
                check,
                stdout=_iface_stdout(
                    "te-1/1/1(49)    Enabled     Up      Disabled      Full    40Gb/s"
                ),
            ),
            snap: [
                _exec(snap, stdout=_cli_stdout()),
                _exec(
                    snap,
                    stdout=_cli_stdout(
                        "    set interface gigabit-ethernet te-1/1/1 mtu 9000"
                    ),
                ),
            ],
            block: _exec(block),
        }
    )
    params = _picos_params(
        runner,
        commands=["set interface gigabit-ethernet te-1/1/1 mtu 9000", "commit"],
    )

    result = switch.SwitchPicosCap().run(ctx, params)

    assert result.ok is True, result.error
    assert result.outputs["ports"] == ["te-1/1/1"]
    # 端口状态在审计里（成功路径的 outputs 不带它，避免和 plan 字段重复）
    audit = json.loads(
        (ctx.artifact_dir / "artifacts/run1/nr1/picos_audit.json").read_text("utf-8")
    )
    assert audit["port_status"] == {"te-1/1/1": "up"}


def test_parse_interface_status_returns_empty_when_table_missing() -> None:
    """认不出表就返回空 dict——调用方必须把它当失败，不能当「全部 up」。"""
    assert switch.parse_interface_status("") == {}
    assert switch.parse_interface_status("syntax error, expecting 'vlans'.\n") == {}


def test_picos_refuses_config_when_any_target_port_is_down(tmp_path: Path) -> None:
    """有关口 down：一条配置都不许下发（这是本条需求的核心）。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            _port_check_script(): _exec(
                _port_check_script(),
                stdout=_iface_stdout(
                    "ge-1/1/1        Enabled     Down    Disabled      Full    Auto"
                ),
            )
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _physical_iface_params(runner))

    assert result.ok is False
    assert result.error.code == "PORT_NOT_UP"
    # 不可重试：口没通是环境问题，自动重试只会一遍遍撞同一堵墙
    assert result.error.retryable is False
    assert result.outputs["down_ports"] == ["ge-1/1/1"]
    # 关键：只跑过端口检查这一条，配置一条都没发
    assert len(runner.calls) == 1
    assert "show interface brief" in runner.calls[0][0]


def test_picos_allows_config_when_target_port_is_up(tmp_path: Path) -> None:
    """口是 up 的：正常放行，端口检查证据也要进证据链。"""
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    check = _port_check_script()
    block = switch.build_picos_script(
        "config",
        ["set interface gigabit-ethernet ge-1/1/1 family ethernet-switching", "commit"],
    )
    runner = FakeRunner(
        {
            check: _exec(
                check,
                stdout=_iface_stdout(
                    "ge-1/1/1        Enabled     Up      Disabled      Full    1Gb/s"
                ),
            ),
            snap: [
                _exec(snap, stdout=_cli_stdout()),
                _exec(
                    snap,
                    stdout=_cli_stdout(
                        "    set interface gigabit-ethernet ge-1/1/1 family ethernet-switching"
                    ),
                ),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _physical_iface_params(runner))

    assert result.ok is True, result.error
    assert result.outputs["ports"] == ["ge-1/1/1"]
    # 端口检查的 artifact 必须在证据里，且物理口状态落进了审计
    assert any(
        ev.meta.get("kind") == "switch.picos.port_check" for ev in result.evidence
    )
    audit = json.loads(
        (ctx.artifact_dir / "artifacts/run1/nr1/picos_audit.json").read_text("utf-8")
    )
    assert audit["port_status"] == {"ge-1/1/1": "up"}


def test_picos_port_check_unparsable_output_blocks_config(tmp_path: Path) -> None:
    """拿不到端口状态 = 不知道能不能下发，按失败处理（不能默认乐观）。"""
    ctx = _ctx(tmp_path)
    check = _port_check_script()
    runner = FakeRunner({check: _exec(check, stdout=_iface_stdout())})

    result = switch.SwitchPicosCap().run(ctx, _physical_iface_params(runner))

    assert result.ok is False
    assert result.error.code == "PORT_CHECK_FAILED"
    assert len(runner.calls) == 1


def test_picos_port_check_without_cli_marker_is_failure(tmp_path: Path) -> None:
    """没有 ``Execute command:`` 标记说明 CLI 通道没通，不能据此认定端口 up。"""
    ctx = _ctx(tmp_path)
    check = _port_check_script()
    runner = FakeRunner({check: _exec(check, stdout="ge-1/1/1 Enabled Up\n")})

    result = switch.SwitchPicosCap().run(ctx, _physical_iface_params(runner))

    assert result.ok is False
    assert result.error.code == "PORT_CHECK_FAILED"


def test_picos_port_check_nonzero_exit_is_rejected(tmp_path: Path) -> None:
    """端口检查命令本身失败（例如拼错），也绝不下发配置。"""
    ctx = _ctx(tmp_path)
    check = _port_check_script()
    runner = FakeRunner(
        {check: _exec(check, exit_code=1, stderr="unknown command.\n")}
    )

    result = switch.SwitchPicosCap().run(ctx, _physical_iface_params(runner))

    assert result.ok is False
    assert result.error.code == "PORT_CHECK_FAILED"
    assert len(runner.calls) == 1


def test_picos_skips_port_check_when_no_physical_port_involved(tmp_path: Path) -> None:
    """配 VLAN 不涉及物理口，就不该多跑一条 ``show interface brief``。

    否则每个纯逻辑操作都要为一次无意义的设备交互付时间，还会因为「某个不相关的
    口正好 down」而误伤。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script(
        "config", ["set vlans vlan10 vlan-id 10", "commit"]
    )
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout()),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 10")),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is True, result.error
    assert result.outputs["ports"] == []
    assert not any("show interface brief" in cmd for cmd, _ in runner.calls)


def test_picos_require_ports_up_false_skips_check(tmp_path: Path) -> None:
    """显式关掉时跳过检查——留着这个开关是为了「口确实 down 但我要先做别的」。

    默认是开的：默认关等于让最需要这道闸的场景刚好没有保护。
    """
    ctx = _ctx(tmp_path)
    snap = _picos_snapshot_script()
    block = switch.build_picos_script(
        "config",
        ["set interface gigabit-ethernet ge-1/1/1 family ethernet-switching", "commit"],
    )
    runner = FakeRunner(
        {
            snap: [_exec(snap, stdout=_cli_stdout()), _exec(snap, stdout=_cli_stdout())],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(
        ctx, _physical_iface_params(runner, require_ports_up=False)
    )

    assert result.ok is True, result.error
    assert not any("show interface brief" in cmd for cmd, _ in runner.calls)


def test_picos_rejects_illegal_port_check_command(tmp_path: Path) -> None:
    """port_check_command 也是外部输入，必须过同一条安全校验。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchPicosCap().run(
        ctx, _physical_iface_params(runner, port_check_command="show x; reboot")
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert runner.calls == []


def test_picos_readonly_command_naming_a_port_does_not_trigger_check(
    tmp_path: Path,
) -> None:
    """只读命令里带端口名不该触发检查：看一眼不需要口是 up 的。

    这里必须同时断言 ``outputs["ports"] == []``。只断言「没发 show interface brief」
    是不够的：只读命令本来就 ``has_write=False``，端口检查那一段整块进不去，所以那半句
    在「从所有命令抽端口」与「只从写命令抽端口」两种实现下**都**成立，区分不出来。
    真正区分两者的是 ``ports``——它记录「本次认为需要校验哪些口」。
    """
    ctx = _ctx(tmp_path)
    check_never = _port_check_script()
    runner = FakeRunner(
        {check_never: AssertionError("只读命令不该触发端口检查")},
        default=_exec("x", stdout=_iface_stdout()),
    )

    result = switch.SwitchPicosCap().run(
        ctx,
        _picos_params(
            runner,
            commands=["show interface ge-1/1/1"],
            dry_run=True,
        ),
    )

    assert result.ok is True, result.error
    assert result.outputs["ports"] == []
    assert not any("show interface brief" in cmd for cmd, _ in runner.calls)
