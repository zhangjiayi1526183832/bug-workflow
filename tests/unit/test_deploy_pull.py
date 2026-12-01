r"""`deploy.run` 的 pull 方式：设备自己去源站拉包（ISSUE-DEPLOY-PULL-1）。

背景：`build.run` 只在**编译机**上算 sha256 并记编译机绝对路径（产物几百 MB，
不搬回控制机）。而 `deploy` 的 target 是 `control_local`（Windows），于是
旧实现拼出的 `curl -T /home/dev/.../PicOS.bin` 在控制机上必然失败：

    curl: cannot open 'C:/Users\dev\repos\your-repo\build\PicOS-x86h.bin'

修法不是「把 327 MB 拉回控制机再推过去」，而是让**设备自己**去编译机拿——
编译机的 http（docroot `/srv`）与 tftp（`/home/tftp -> /srv`）指向同一个目录，
设备上的 curl 同时支持 http/https/ftp/tftp（真机实测过）。

这里锁的是那些「看起来能跑、其实把命令发错了机器」的错法。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bugfix.capabilities import deploy as deploy_mod
from bugfix.capabilities.deploy import _build_command
from bugfix.contracts import CapabilityContext


class _ChannelSpy:
    """记录「哪条通道收到了哪条命令」。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[str, str | None]] = []

    def run(self, command: str, *, timeout: int | None = None, workdir=None, env=None):  # noqa: ANN001, ANN401
        self.calls.append((command, workdir))
        from bugfix.capabilities._exec import ExecResult

        # verify_cmd 要回读到期望版本，否则节点会因版本不符判失败
        out = "PicOS 9.8.7-main" if "show version" in command else "ok"
        return ExecResult(command=command, exit_code=0, stdout=out, stderr="", duration_ms=1)


def _ctx(tmp_path: Path) -> CapabilityContext:
    return CapabilityContext(
        run_id="r1",
        node_run_id="nr1",
        node_key="deploy",
        iteration=0,
        attempt=0,
        idempotency_key="k1",
        artifact_dir=tmp_path / "art",
        workdir=None,
        log=lambda level, msg: None,
        context={},
    )


BASE = {
    "device": "dut2",
    "method": "pull",
    "source_url": "http://build.example.internal/vic/PicOS-x86h.bin",
    "dest": "/data/PicOS-x86h.bin",
    "verify_cmd": "show version",
    "expect_version": "9.8.7",
}


# ------------------------------------------------------------------ 命令拼接


def test_pull_builds_a_download_not_an_upload() -> None:
    """pull 是 `curl -o <dest> <url>`（下载），不是 `-T`（上传）。"""
    cmd, note = _build_command(dict(BASE), "pull", "")
    assert cmd is not None
    assert " -o " in cmd
    assert " -T " not in cmd
    assert BASE["dest"] in cmd
    assert BASE["source_url"] in cmd
    assert "下载" in note


def test_pull_requires_a_source_url() -> None:
    """没有下载地址就必须报错——不能拿编译机上的本地路径去下载。"""
    params = dict(BASE)
    params.pop("source_url")
    cmd, note = _build_command(params, "pull", "/build/PicOS.bin")
    assert cmd is None
    assert "source_url" in note


def test_pull_requires_a_destination() -> None:
    params = dict(BASE)
    params.pop("dest")
    cmd, note = _build_command(params, "pull", "")
    assert cmd is None
    assert "dest" in note


def test_pull_accepts_url_alias() -> None:
    """`url` 是 `source_url` 的别名。"""
    params = dict(BASE)
    params.pop("source_url")
    params["url"] = "tftp://build.example.internal/vic/PicOS.bin"
    cmd, _ = _build_command(params, "pull", "")
    assert cmd is not None
    assert "tftp://build.example.internal/vic/PicOS.bin" in cmd


# ------------------------------------------------------------- 通道选择（核心）


def test_pull_runs_download_on_the_device_channel(tmp_path: Path) -> None:
    """下载命令必须发给**设备**通道，而不是控制机。

    这是本 issue 的核心：把 `curl -o ... <url>` 发到控制机上，只是把文件拉到了
    控制机，设备上的固件一个字都没变，而 verify_cmd 会把「设备还是老版本」
    判成部署失败——甚至更糟：同版本时不报错，看起来像部署成功了。
    """
    control = _ChannelSpy("control")
    device = _ChannelSpy("device")
    result = deploy_mod.DeployRunCapability().run(
        _ctx(tmp_path),
        dict(BASE, __runner__=control, __verify_runner__=device),
    )

    assert result.ok is True
    assert len(control.calls) == 0, f"控制机不该收到任何命令：{control.calls}"
    assert len(device.calls) == 2
    assert "curl" in device.calls[0][0]
    assert device.calls[1][0] == "show version"


def test_pull_without_a_device_channel_is_refused(tmp_path: Path) -> None:
    """只给一个通道时必须报错，不能「就地」在控制机上执行。"""
    control = _ChannelSpy("control")
    result = deploy_mod.DeployRunCapability().run(
        _ctx(tmp_path), dict(BASE, __runner__=control)
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "MISSING_DEVICE_CHANNEL"
    assert result.error.retryable is False
    # 一条命令都没发出去才是对的
    assert control.calls == []


def test_pull_does_not_pass_the_control_machine_workdir(tmp_path: Path) -> None:
    """workdir 属于控制机，设备上没有这个目录，带过去会撞 exit 97。"""
    control = _ChannelSpy("control")
    device = _ChannelSpy("device")
    deploy_mod.DeployRunCapability().run(
        _ctx(tmp_path),
        dict(BASE, __runner__=control, __verify_runner__=device, workdir="/build/dir"),
    )

    assert [wd for _, wd in device.calls] == [None, None]


# ------------------------------------------------------- 与既有方式互不影响


def test_non_pull_method_still_uses_the_deploy_channel(tmp_path: Path) -> None:
    """tftp 等推送方式行为不变：命令仍发到部署通道（控制机/编译机）。"""
    control = _ChannelSpy("control")
    device = _ChannelSpy("device")
    params = {
        "device": "dut2",
        "method": "tftp",
        "device_host": "192.0.2.22",
        "artifact": [{"path": "/build/PicOS.bin"}],
        "verify_cmd": "show version",
        "__runner__": control,
        "__verify_runner__": device,
    }
    result = deploy_mod.DeployRunCapability().run(_ctx(tmp_path), params)

    assert result.ok is True
    assert len(control.calls) == 1
    assert "curl -sS --fail --tftp-blksize 512 -T" in control.calls[0][0]
    assert [c for c, _ in device.calls] == ["show version"]


def test_pull_is_in_the_supported_method_list() -> None:
    assert "pull" in deploy_mod._METHODS


def test_unknown_method_still_fails_loudly(tmp_path: Path) -> None:
    result = deploy_mod.DeployRunCapability().run(
        _ctx(tmp_path), {"device": "dut2", "method": "carrier-pigeon"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "UNSUPPORTED_METHOD"
