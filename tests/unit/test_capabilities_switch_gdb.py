"""switch.gdb 能力单测：check / install / run 三条路径与证据脱敏。

全部用 ``tmp_path`` + 假 ShellRunner，**不连真机**（TEAM_SPEC 硬性规则 8）。
gdb 的两个真机坑固化在这里：``|| true`` 会吞掉退出码让 ``GDB_MISSING`` 永不触发；
core 属 root 时 gdb 打 ``No stack.`` 却以 0 退出。
"""

from __future__ import annotations

from pathlib import Path

from bugfix.capabilities import switch

from tests.unit.switch_test_helpers import (  # noqa: F401  （夹具重导出）
    FakeRunner,
    _ctx,
    _exec,
    _gdb_check_script,
    _read,
)


# --------------------------------------------------------------------------
# switch.gdb：检查 / 安装 / 运行
# --------------------------------------------------------------------------


def test_gdb_check_missing_binary_is_gdb_missing(tmp_path: Path) -> None:
    """设备没装 gdb 不是平台故障，要给「没装」这个专门错误码。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {_gdb_check_script(): _exec(_gdb_check_script(), exit_code=127, stderr="gdb: not found")}
    )

    result = switch.SwitchGdbCap().run(ctx, {"__runner__": runner, "action": "check"})

    assert result.ok is False
    assert result.error.code == "GDB_MISSING"
    assert result.error.retryable is False


def test_gdb_check_reports_version_when_present(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    script = _gdb_check_script()
    runner = FakeRunner(
        {script: _exec(script, stdout="/usr/bin/gdb\ngdb (GDB) 12.1\n")}
    )

    result = switch.SwitchGdbCap().run(ctx, {"__runner__": runner, "action": "check"})

    assert result.ok is True
    assert "GDB" in result.outputs["text"]
    assert _read(ctx, result.outputs["evidence"]).startswith("$ command -v gdb")


def test_gdb_check_prepends_library_path_when_given(tmp_path: Path) -> None:
    """自包含 gdb 的 .so 在私有目录里，必须能把库路径带进来。

    不写成 ``binary="env LD_LIBRARY_PATH=/x /data/gdb"``——binary 会被
    shlex.quote 包成一整词，shell 只会去找一个名字带空格的程序（真机实测
    exit=127、输出为空）。库路径必须是独立参数。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        default=_exec("check", stdout="/data/gdb\ngdb (GDB) 8.2.1\n")
    )

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "check",
            "binary": "/data/gdb",
            "library_path": "data/lib",
        },
    )

    assert result.ok is True
    script = runner.commands[0]
    assert script.startswith("export LD_LIBRARY_PATH=data/lib:$LD_LIBRARY_PATH; ")
    assert "command -v /data/gdb" in script


def test_gdb_run_prepends_library_path_when_given(tmp_path: Path) -> None:
    """check 能过、run 也必须能过：库路径对两个分支一致生效。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("run", stdout="Reading symbols...\n"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "run",
            "binary": "/data/gdb",
            "library_path": "data/lib",
            "core": "pica/core/core.x",
        },
    )

    assert result.ok is True
    assert runner.commands[0].startswith(
        "export LD_LIBRARY_PATH=data/lib:$LD_LIBRARY_PATH; "
    )


def test_gdb_rejects_library_path_with_shell_metachars(tmp_path: Path) -> None:
    """库路径同样是外部输入，含命令分隔符要拒绝而不是拼进 shell。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "check",
            "library_path": "data/lib; id",
        },
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "library_path" in result.error.message
    assert runner.commands == [], "参数非法时不该连设备"


def test_gdb_install_requires_dir_and_a_source(tmp_path: Path) -> None:
    """安装目录与包来源属于环境信息，平台不内置、也不替你猜。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    # 什么参数都不给
    result = switch.SwitchGdbCap().run(
        ctx, {"__runner__": runner, "action": "install"}
    )
    assert result.error.code == "INVALID_PARAMS"
    assert "install_dir" in result.error.message

    # 只给目录、不给来源
    result = switch.SwitchGdbCap().run(
        ctx,
        {"__runner__": runner, "action": "install", "install_dir": "data/tools"},
    )
    assert result.error.code == "INVALID_PARAMS"
    assert "scp_source" in result.error.message
    assert runner.calls == [], "参数不全时一条命令都不许跑"


def test_gdb_install_no_longer_accepts_local_archive(tmp_path: Path) -> None:
    """平台侧推包那条路已删除，local_archive 必须不被接受。

    早先还有「平台侧 put_file 推包」分支，但它从未在真机跑通（平台 put_file
    走 base64-in-argv，Windows 上撞 WinError 206），留着只会让调用方多一个
    需要试错的分支。这里钉住「删干净了」：光给 local_archive 必须报缺少来源，
    且一条命令都不许跑。
    """
    ctx = _ctx(tmp_path)
    local = tmp_path / "gdb.tar.gz"
    local.write_bytes(b"fake-archive")
    runner = FakeRunner()

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "local_archive": str(local),
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "scp_source" in result.error.message
    assert runner.calls == [] and runner.uploads == []


def test_gdb_install_scp_source_requires_password(tmp_path: Path) -> None:
    """设备上没有任何已授权密钥，不给密码的 scp 必然 Permission denied。

    真机实测：`scp -o BatchMode=yes` → `Permission denied (publickey,password)`，
    设备 `~/.ssh` 下只有 known_hosts。与其让它跑到设备上再失败，不如在参数
    校验阶段就拦住，并说明为什么必须要密码。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "scp_source": "builder@files.example.internal:/pkgs/gdb.tar.gz",
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert "scp_password" in result.error.message
    assert runner.calls == []


def test_gdb_install_scp_source_redacts_password_from_evidence(tmp_path: Path) -> None:
    """scp 密码会被写进命令，落证据前必须抹掉。

    证据是给人看、给机器读的长期文件；把凭据留在 artifact 目录下等于泄露。
    这里同时钉住三处：命令里确实用了密码（功能有效）、artifact 里查不到明文、
    outputs["text"] 里也查不到。
    """
    ctx = _ctx(tmp_path)
    secret = "s3cr3t-Passw0rd"
    runner = FakeRunner(default=_exec("install", stdout="gdb (GDB) 12.1\n"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "scp_source": "builder@files.example.internal:/pkgs/gdb-armel.tar.gz",
            "scp_password": secret,
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is True
    script = runner.commands[0]
    # 功能真的用上了密码（通过环境变量喂给 askpass，不直接写进 scp 命令行）
    assert "BUGFIX_SCP_PASS=" in script
    assert "SSH_ASKPASS" in script and "setsid scp" in script
    assert "gdb-armel.tar.gz" in script
    # 但证据与输出里都不能出现明文
    artifact = ctx.artifact_dir / result.outputs["evidence"]
    assert secret not in artifact.read_text(encoding="utf-8")
    assert secret not in result.outputs["text"]
    assert "***" in artifact.read_text(encoding="utf-8")


def test_gdb_install_rejects_both_sources_at_once(tmp_path: Path) -> None:
    """两条取包通道同时给，等于「到底从哪拿的包」无法从证据判断。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "scp_source": "builder@files.example.internal:/pkgs/gdb.tar.gz",
            "scp_password": "x",
            "download_url": "https://example.internal/tools/gdb.tar.gz",
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is False
    assert result.error.code == "INVALID_PARAMS"
    assert runner.calls == []


def test_gdb_install_downloads_and_unpacks(tmp_path: Path) -> None:
    """走设备侧 curl 时：先建目录、再下载、再按后缀解包。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("install", stdout="gdb (GDB) 12.1\n"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "download_url": "https://example.internal/tools/gdb.tar.gz",
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is True
    script = runner.commands[0]
    assert "curl -fL" in script
    assert "mkdir -p data/bugfix-tools" in script
    # archive_name 缺省从 URL 推出来，后缀分支才对得上
    assert "gdb.tar.gz" in script
    # 真机是 BusyBox 1.33.1，`tar -z` 不支持（实测 invalid option -- 'z'），
    # 所以必须走「外部解压器 + 裸 tar -xf -」
    assert "gzip -dc" in script and "tar -xf -" in script
    assert "tar -xzf" not in script
    # 真机没有 dpkg（Buildroot），.deb 分支保留但必须明确失败，不能假装装上
    assert "该设备没有 dpkg" in script


def test_gdb_install_derives_archive_name_from_url(tmp_path: Path) -> None:
    """archive_name 缺省时从 URL 末段推，别让调用方再记一个参数。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("install", stdout="gdb (GDB) 12.1\n"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "download_url": "http://file-host.internal/pkgs/gdb-armel-8.2.1.tar.gz",
            "install_dir": "data/bugfix-tools",
        },
    )

    assert result.ok is True
    script = runner.commands[0]
    assert "gdb-armel-8.2.1.tar.gz" in script
    assert "data/bugfix-tools/gdb-armel-8.2.1.tar.gz" in script
    # 只有一条取包路径：设备自己 curl，平台不再推包
    assert runner.uploads == []
    assert "curl -fL" in script


def test_gdb_install_failure_is_reported(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("install", exit_code=1, stderr="curl: (6) resolve failed"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "download_url": "https://example.internal/tools/gdb.pkg",
            "install_dir": "opt/bugfix-tools",
        },
    )

    assert result.ok is False
    assert result.error.code == "GDB_INSTALL_FAILED"


def test_gdb_run_requires_a_debuggee(tmp_path: Path) -> None:
    """没有可执行文件也没有 core，gdb 无从下手，必须提前拒绝。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()
    result = switch.SwitchGdbCap().run(ctx, {"__runner__": runner, "action": "run"})
    assert result.error.code == "INVALID_PARAMS"
    assert runner.calls == []


def test_gdb_run_builds_batch_command_with_ex_flags(tmp_path: Path) -> None:
    """必须用 -batch -nx 且先关分页/确认，否则会挂在交互提示上直到超时。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(default=_exec("gdb", stdout="#0  main () at app.c:1\n"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "run",
            "executable": "bin/app",
            "commands": ["thread apply all bt"],
        },
    )

    assert result.ok is True
    script = runner.commands[0]
    assert "-batch" in script and "-nx" in script
    assert "set pagination off" in script
    assert "thread apply all bt" in script
    assert "bin/app" in script


def test_gdb_run_reports_failure_when_only_no_stack(tmp_path: Path) -> None:
    """退出码 0 但 gdb 只吐 ``No stack.`` —— 没拿到结果，不能报成功。

    真机踩过：core 文件属 root，admin 读不了，gdb 打印
    ``/pica/core/...: Permission denied.`` + ``No stack.`` 然后**以 0 退出**。
    只看退出码就会把「崩溃现场什么都没看到」报成成功，调用方会误以为
    崩溃时本来就没有栈帧。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        default=_exec(
            "gdb",
            exit_code=0,
            stdout="No stack.\n",
            stderr="/var/core/core.app.pid_1.uid_0.sig_11: Permission denied.\n",
        )
    )

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "run",
            "executable": "/usr/bin/app",
            "core": "/var/core/core.app.pid_1.uid_0.sig_11",
        },
    )

    assert result.ok is False
    assert result.error.code == "GDB_RUN_FAILED"
    # 证据必须还在：失败也要能看到 gdb 的原话，否则无从判断是权限还是真没栈。
    assert result.evidence, "失败路径同样要给证据"
    body = (ctx.artifact_dir / result.evidence[0].meta["rel_path"]).read_text("utf-8")
    assert "No stack." in body and "Permission denied." in body


def test_gdb_run_succeeds_when_backtrace_present(tmp_path: Path) -> None:
    """有真正的栈帧时不许被 ``No stack.`` 之类的宽松判定误伤。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        default=_exec("gdb", stdout="#0  0x0000 in crash () at app.c:42\n#1  0x0000 in main ()\n")
    )

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "run",
            "executable": "/usr/bin/app",
            "core": "/var/core/core.app.pid_1.uid_0.sig_11",
        },
    )

    assert result.ok is True
    assert "crash ()" in result.outputs["text"]


def test_gdb_run_permission_denied_on_core_is_not_auth_failed(tmp_path: Path) -> None:
    """gdb 读不了 core 时打的 ``Permission denied`` 是命令输出，不是 ssh 认证失败。

    真机踩过：core 属 root，命令以 0 退出、stderr 里有 ``Permission denied.``，
    早期的 ``classify_device_failure`` 只看 stderr 关键词，把这次只读的 core
    解析判成 ``AUTH_FAILED`` 且 ``retryable=False``——一个纯本地权限问题被
    报成了「凭据不对」，永远不该重试，用户会去改密码。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        default=_exec(
            "gdb",
            exit_code=0,
            stdout="No stack.\n",
            stderr="/var/core/core.app.pid_1.uid_0.sig_11: Permission denied.\n",
        )
    )

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "run",
            "executable": "/usr/bin/app",
            "core": "/var/core/core.app.pid_1.uid_0.sig_11",
        },
    )

    assert result.error.code == "GDB_RUN_FAILED", "本地权限问题不是凭据问题"
    assert result.error.code != "AUTH_FAILED"


def test_classify_device_failure_requires_255_for_auth(tmp_path: Path) -> None:
    """认证判定必须同时满足「255 退出码」+「认证字样」。

    只用字样判会把命令自己的输出当连接层故障（真机两次误伤：读日志、读 core）。
    反过来只有 255、没有任何认证字样时，说明连上了但连接被断，属于
    ``DEVICE_UNREACHABLE``（可重试），不能笼统报成凭据错误。
    """
    # 255 + 认证字样 → 凭据问题
    assert (
        switch.classify_device_failure(
            _exec("x", exit_code=255, stderr="Permission denied (publickey).")
        )
        == "AUTH_FAILED"
    )
    # 255 + 无认证字样 → 连接层问题，可重试
    assert (
        switch.classify_device_failure(
            _exec("x", exit_code=255, stderr="Connection closed by remote host.")
        )
        == "DEVICE_UNREACHABLE"
    )
    # 非 255 + 认证字样（命令自己的输出）→ 不是凭据问题
    assert (
        switch.classify_device_failure(
            _exec("x", exit_code=0, stderr="Permission denied.")
        )
        is None
    )


def test_gdb_rejects_unknown_action(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = switch.SwitchGdbCap().run(
        ctx, {"__runner__": FakeRunner(), "action": "explode"}
    )
    assert result.error.code == "INVALID_PARAMS"


def test_gdb_unreachable_is_retryable(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        default=_exec(
            "check", exit_code=255, stderr="ssh: connect to host: Connection refused\n"
        )
    )
    result = switch.SwitchGdbCap().run(ctx, {"__runner__": runner, "action": "check"})
    assert result.error.code == "DEVICE_UNREACHABLE"
    assert result.error.retryable is True
