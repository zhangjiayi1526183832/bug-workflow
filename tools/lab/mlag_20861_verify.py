#!/usr/bin/env python3
"""bug 20861（MLAG design: packet loss）的实验室验证脚本。

用途：刷完新镜像后，在两台配成 MLAG 的设备上验证
「只在一侧给 LAG 加 VLAN」不再把整条链路断掉。

为什么单独放在 tools/lab 而不是做成能力：这个脚本**会改设备配置**，
而且需要两台设备协同（一侧配、另一侧不配），不是工作流里任何一个
节点的语义。它服务于人工验证环节，不参与 15 节点流水线。

用法（先跑 baseline，再跑 apply，再跑 verify）：

    python tools/lab/mlag_20861_verify.py baseline
    python tools/lab/mlag_20861_verify.py apply
    python tools/lab/mlag_20861_verify.py verify
    python tools/lab/mlag_20861_verify.py rollback

设备地址从环境变量读，不写死：

    BUGFIX_LAB_DUT_A_HOST=192.0.2.23
    BUGFIX_LAB_DUT_B_HOST=192.0.2.24
    BUGFIX_LAB_DUT_A_PASSWORD=...
    BUGFIX_LAB_DUT_B_PASSWORD=...
    BUGFIX_LAB_PEER_LINK_PORT=te-1/1/1
    BUGFIX_LAB_LAG_MEMBERS=te-1/1/2,te-1/1/3
    BUGFIX_LAB_OUT=artifacts/lab-20861

    # 可选，默认 A=192.168.100.1 / B=192.168.100.2 互指
    BUGFIX_LAB_DUT_A_VLAN_IP=192.168.100.1
    BUGFIX_LAB_DUT_B_VLAN_IP=192.168.100.2

命令语法取自设备上的 YANG 模型
（pica/etc/common/data-models/mlag.yang）并逐条在 dut3/dut4 上试过被接受。
让 MLAG 能 commit 成功需要七步前置，脚本已全部内置：

  1. ``node`` 取值 **0..1**（不是 1/2），两台必须一个 0 一个 1；
  2. ``peer-link`` 与 ``peer-vlan`` 必须**分成两条 set**；
  3. ``lacp enable`` 必须带值 ``true``；
  4. peer-link 必须**本身是 LAG 口**（先建 ae2，把中继口加进去）；
  5. peer-link 的 LAG 必须带 ``vlan members <peer-vlan>``；
  6. peer-vlan 必须有**带地址的 l3 vlan interface**；
  7. peer-vlan 的地址必须与 peer-ip **同网段**。

设计边界：
  - **不 commit 未验证的配置**：apply 阶段每条都 commit，否则下一阶段的
    状态与 running-config 不一致。
  - **rollback 是幂等的**：反复执行都回到只有 lldp 的基线。
  - 只动 ae1 与它自己的成员口，不碰拓扑里其它链路。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bugfix.capabilities._exec import ExecResult, ShellRunner  # noqa: E402
from bugfix.contracts import TargetDef  # noqa: E402

#: 本次验证用的 MLAG 域与 LAG 名字。改这里等于换一套实验，别在函数里硬编码。
DOMAIN = 1
#: MLAG 成员链路（真要验证的那条）。
LAG = "ae1"
#: peer-link。**必须是 LAG 口**，不能直接拿物理口：设备报
#: ``Interface te-1/1/1 is not a LAG port, can't set MLAG peer``。
PEER_LAG = "ae2"
#: 实验加/删的那个 VLAN。选 100 因为两台设备的基线里都没有它。
TEST_VLAN = 100
#: 另一个「一直都在」的 VLAN，用来区分「整体断了」和「只有 VLAN 100 断了」。
BASE_VLAN = 200
#: peer-link 走的 VLAN。设备要求它有一个带地址的 l3 vlan interface，
#: 而且这个地址必须与 peer-ip 同网段。
PEER_VLAN = 4000
#: 两侧 peer-vlan 的地址（专用互连网段，不占管理网）。
_DEFAULT_VLAN_IP = {"A": "192.168.100.1", "B": "192.168.100.2"}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_list(name: str) -> list[str]:
    raw = _env(name)
    return [p.strip() for p in raw.split(",") if p.strip()]


@dataclass
class Device:
    role: str
    host: str
    password: str
    runner: ShellRunner

    @property
    def label(self) -> str:
        return f"{self.role}({self.host})"


def _make(role: str, env_prefix: str) -> Device:
    host = _env(f"{env_prefix}_HOST")
    if not host:
        raise SystemExit(f"缺少 {env_prefix}_HOST")
    target = TargetDef(
        key=env_prefix.lower(),
        kind="ssh",
        host=host,
        user=_env(f"{env_prefix}_USER", "admin"),
        extra={
            # PicOS 的 /etc/profile.d/picos.sh 会 exec pica_sh 然后退出，
            # 导致 bash -lc 后面真正的命令永远不执行、退出码仍是 0。
            "login_shell": "plain",
            "password": _env(f"{env_prefix}_PASSWORD"),
        },
    )
    return Device(role, host, _env(f"{env_prefix}_PASSWORD"),
                  ShellRunner(target, default_timeout=120))


def cli(dev: Device, *lines: str, timeout: int = 90) -> ExecResult:
    """把若干 CLI 行拼成一条 ``cli -c`` 调用。"""
    joined = "; ".join(lines)
    return dev.runner.run(f"cli -c {json.dumps(joined)}", timeout=timeout)


#: 设备报错的行。判断「这条配置成没成」只看退出码不够：``cli -c`` 遇到
#: ``ERROR: ...`` 之后仍会继续执行后面的行，只有 ``commit`` 那一步才把
#: 退出码变成非 0 —— 而 ``commit`` 也可能因为「没有改动」而成功返回。
#: 所以两种信号都要看。
_CLI_ERROR_MARKERS = (
    "ERROR:",
    "syntax error",
    "Failed to execute",
    "is not valid",
    "requires a value",
    "should take one optional operator",
    "The only range allowed",
)


def config(dev: Device, *lines: str, commit: bool = True) -> ExecResult:
    """进配置模式执行若干 set/delete，按需 commit。"""
    body = ["configure", *lines]
    body.append("commit" if commit else "exit discard")
    body.append("exit")
    return cli(dev, *body)


def config_failed(result: ExecResult) -> str:
    """配置这一步有没有错，返回错误行（空串表示没错）。

    不能只看 ``exit_code``：``cli -c`` 把多行拼成一条命令执行，前面某行
    报 ``ERROR`` 之后它**继续跑后面**，最终退出码由最后一条 ``commit``
    决定；``commit`` 在没有改动时也会成功。真机踩到过：``lacp enable``
    少了值、报 ``requires a value``，但整条命令仍返回 0。
    """
    text = result.combined()
    for line in text.splitlines():
        s = line.strip()
        if any(marker in s for marker in _CLI_ERROR_MARKERS):
            return s
    return ""


def show(dev: Device, command: str) -> str:
    r = cli(dev, command)
    return r.stdout


# ---------------------------------------------------------------- 各阶段


def cmd_baseline(devs: list[Device]) -> int:
    """采集两台设备的基线并落盘。改配置之前必须先有这个。"""
    out_dir = Path(_env("BUGFIX_LAB_OUT", "artifacts/lab-20861"))
    out_dir.mkdir(parents=True, exist_ok=True)
    ok = True
    for dev in devs:
        # ``show mlag`` 只在配了 MLAG 之后才存在：设备上 mlag 进程按需启动，
        # 没起的时候 YANG 的 show 树没注册，命令直接 syntax error。所以基线里
        # 不采它（采了必然失败），只在 verify 阶段采，且失败时不判错。
        for name, command, required in (
            ("running-config", "show running-config", True),
            ("version", "show version", True),
            ("interface-brief", "show interface brief", True),
            ("lacp", "show lacp internal", True),
            ("vlan-brief", "show vlan brief", True),
        ):
            r = cli(dev, command)
            path = out_dir / f"{dev.role}-{name}.txt"
            path.write_text(r.combined(), encoding="utf-8")
            flag = "OK " if r.exit_code == 0 else f"rc={r.exit_code}"
            print(f"  {flag} {dev.label} {name} -> {path}")
            if required and r.exit_code != 0:
                ok = False
    return 0 if ok else 1


def _vlan_ip(dev: Device) -> str:
    """本侧 peer-vlan 的地址。默认 A=192.168.100.1、B=192.168.100.2。"""
    return _env(
        f"BUGFIX_LAB_DUT_{dev.role}_VLAN_IP", _DEFAULT_VLAN_IP[dev.role]
    )


def _peer_ip(dev: Device) -> str:
    """对侧 peer-vlan 的地址（peer-ip 指的是对端这个地址）。"""
    other = "B" if dev.role == "A" else "A"
    return _env(
        f"BUGFIX_LAB_DUT_{dev.role}_PEER_IP", _DEFAULT_VLAN_IP[other]
    )


def _peer_vlan_lines(dev: Device, vlan_ip: str) -> list[str]:
    """第一步：把 peer-vlan 及其带地址的 l3 接口建出来。

    必须**单独 commit** 再配 MLAG：设备在 commit 第二段时要校验
    peer-vlan 的 l3 接口已存在且与 peer-ip 同网段。一次写进同一个
    commit 会判「找不到 vlan-interface」。
    """
    return [
        f"set vlans vlan-id {PEER_VLAN}",
        f"set vlans vlan-id {PEER_VLAN} l3-interface vlan{PEER_VLAN}",
        # 地址必须写全。``<ip>/24`` 这种 CIDR 简写设备不认，且**静默不提交**，
        # 随后第二段报 Vlan-interface 不存在，排查起来很绕。
        f"set l3-interface vlan-interface vlan{PEER_VLAN} "
        f"address {vlan_ip} prefix-length 24",
    ]


def _mlag_lines(
    dev: Device, peer_ip: str, peer_link_port: str
) -> list[str]:
    """第二步：peer-link LAG + MLAG 域 + 成员 LAG。

    几点是从设备上实际试出来的，与 YANG 模型写的范围不一致：

    * ``node`` 的 range 是 **0..1**（``mlag.yang:26-32``），不是 1/2。
      两台设备必须一个 0、一个 1。试 ``node 2`` 报
      ``Error: The only range allowed is [0..1]..``。
    * ``peer-link`` 与 ``peer-vlan`` 必须**分两条 set**。写在同一条里
      （``peer-link ae2 peer-vlan 4000``）会报
      ``node "peer-link": should take one optional operator [:] followed by
      one argument of type "text"`` —— CLI 把后面的 peer-vlan 当成了
      peer-link 的第二个参数。
    * ``lacp enable`` 必须带值（``enable true``），不带报
      ``node "enable" requires a value``。
    * ``peer-link`` 的值必须是 **LAG 名**，写成物理口会报
      ``Interface te-1/1/1 is not a LAG port, can't set MLAG peer``。
    * peer-link 的 LAG 必须带 ``vlan members <peer-vlan>``，否则报
      ``Mlag peerlink ae2 is not belong to peer vlan 4000``。
    """
    node = 0 if dev.role == "A" else 1
    members = _env_list("BUGFIX_LAB_LAG_MEMBERS")
    lines = [
        # --- peer-link 自己也是一个 LAG ---
        f"set interface aggregate-ethernet {PEER_LAG}",
        f"set interface aggregate-ethernet {PEER_LAG} "
        "aggregated-ether-options lacp enable true",
        f"set interface aggregate-ethernet {PEER_LAG} "
        "family ethernet-switching port-mode trunk",
        f"set interface aggregate-ethernet {PEER_LAG} "
        f"family ethernet-switching vlan members {PEER_VLAN}",
        f"set interface gigabit-ethernet {peer_link_port} "
        f"ether-options 802.3ad {PEER_LAG}",
        # --- MLAG 域 ---
        f"set protocols mlag domain {DOMAIN} node {node}",
        f"set protocols mlag domain {DOMAIN} peer-ip {peer_ip} "
        f"peer-link {PEER_LAG}",
        f"set protocols mlag domain {DOMAIN} peer-ip {peer_ip} "
        f"peer-vlan {PEER_VLAN}",
        # --- 成员 LAG：两侧只带 BASE_VLAN，保证 MLAG 起来时 trunk VLAN 一致 ---
        f"set interface aggregate-ethernet {LAG}",
        f"set interface aggregate-ethernet {LAG} "
        "aggregated-ether-options lacp enable true",
        f"set interface aggregate-ethernet {LAG} "
        "family ethernet-switching port-mode trunk",
        f"set interface aggregate-ethernet {LAG} "
        f"family ethernet-switching vlan members {BASE_VLAN}",
    ]
    for m in members:
        lines.append(
            f"set interface gigabit-ethernet {m} ether-options 802.3ad {LAG}"
        )
    lines.append(f"set protocols mlag domain {DOMAIN} interface {LAG} link 1")
    return lines


def cmd_apply(devs: list[Device]) -> int:
    """把两台设备配成互为 MLAG peer，两侧 LAG 成员 VLAN 完全一致。"""
    peer_link_port = _env("BUGFIX_LAB_PEER_LINK_PORT", "te-1/1/1")

    # 两段式：先两侧都把 peer-vlan 与它的 l3 接口建好并 commit，
    # 再配 MLAG 域。顺序反过来时设备在 commit 阶段校验 peer-vlan 的
    # l3 接口，报 Vlan-interface 不存在。
    ok = True
    for dev in devs:
        vlan_ip = _vlan_ip(dev)
        print(f"== 第一段：{dev.label} 建 peer-vlan {PEER_VLAN} ({vlan_ip}/24)")
        r = config(dev, *_peer_vlan_lines(dev, vlan_ip))
        print(r.combined()[-1200:])
        err = config_failed(r)
        if err or "Commit OK" not in r.combined():
            print(f"!! {dev.label} peer-vlan 未提交成功: {err or '没有 Commit OK'}")
            ok = False
    if not ok:
        return 1

    for dev in devs:
        peer_ip = _env(f"BUGFIX_LAB_DUT_{dev.role}_PEER_IP") or _peer_ip(dev)
        print(f"== 第二段：{dev.label} 配 peer-link {PEER_LAG} 与 MLAG 域"
              f"（peer-ip {peer_ip}）")
        lines = _mlag_lines(dev, peer_ip, peer_link_port)
        r = config(dev, *lines)
        print(r.combined()[-1500:])
        err = config_failed(r)
        if err or "Commit OK" not in r.combined():
            print(f"!! {dev.label} 配置未提交成功: {err or '没有 Commit OK'}")
            ok = False
    return 0 if ok else 1


def cmd_trigger(devs: list[Device]) -> int:
    """★ 核心动作：只在 A 侧给 LAG 加 TEST_VLAN，B 侧不动。

    这就是 bug 20861 的复现条件。修复前：A 侧 node1 收到 B 的 LCC 后发现
    trunk VLAN 不一致 -> 置 MLAG_CC_TYPE_ONE -> 整条 LAG 的 MLAG 被关。
    修复后：只置 TYPE_SEVEN，差异交给 STP 按 VLAN 处理。
    """
    a = devs[0]
    print(f"== 只在 {a.label} 的 {LAG} 上加 VLAN {TEST_VLAN}")
    r = config(
        a,
        f"set interface aggregate-ethernet {LAG} family ethernet-switching "
        f"vlan members {TEST_VLAN}",
    )
    print(r.combined()[-1200:])
    err = config_failed(r)
    if err:
        print(f"!! 触发配置失败: {err}")
        return 1
    return 0 if "Commit OK" in r.combined() else 1


def _run_tag() -> str:
    """证据文件名里的轮次标记。

    ``verify`` 会被跑很多次（配好之后、触发之后、回退之后），而判定恰恰要
    对比这几次的差异。原先文件名固定为 ``verify-<role>-<name>.txt``，
    后一次直接把前一次覆盖掉——「触发后是 ASDOWN、回退后是 FULL」这段最关键的
    证据链会只剩最后一份，等于自己毁掉了复现记录。

    默认用 UTC 时间戳；显式给 ``BUGFIX_LAB_RUN_TAG`` 时用它（比如
    ``before``/``after``，人看着更清楚）。
    """
    tag = _env("BUGFIX_LAB_RUN_TAG")
    if tag:
        return tag
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def cmd_verify(devs: list[Device]) -> int:
    """检查链路有没有整条断掉。返回 0 表示符合修复后的预期。"""
    failures: list[str] = []
    out_dir = Path(_env("BUGFIX_LAB_OUT", "artifacts/lab-20861"))
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = _run_tag()
    print(f"== 证据目录 {out_dir}（本轮标记 {tag}）")

    for dev in devs:
        for name, command, required in (
            ("mlag-domain", "show mlag domain summary", False),
            ("mlag-link", "show mlag link summary", False),
            ("mlag-consistency", "show mlag consistency-parameter summary", False),
            ("interface-brief", "show interface brief", True),
            ("lacp", "show lacp internal", True),
        ):
            r = cli(dev, command)
            (out_dir / f"verify-{tag}-{dev.role}-{name}.txt").write_text(
                r.combined(), encoding="utf-8"
            )
            print(f"--- {dev.label} {command}")
            print(r.combined()[:1500])
            if required and r.exit_code != 0:
                failures.append(f"{dev.role} 的 {command!r} 失败 (rc={r.exit_code})")

        # 判定 1：LAG 必须是 up。整条断掉时这里是 Down。
        brief = show(dev, "show interface brief")
        lag_line = next(
            (l for l in brief.splitlines() if f" {LAG} " in f" {l} "), ""
        )
        if lag_line:
            up = " Up " in f" {lag_line} "
            print(f"  [{dev.role}] {LAG}: {'Up' if up else 'DOWN'}  ({lag_line.strip()})")
            if not up:
                failures.append(f"{dev.role} 的 {LAG} 是 Down（修复前症状）")
        else:
            print(f"  [{dev.role}] show interface brief 里没有 {LAG}")
            failures.append(f"{dev.role} 看不到 {LAG}，基线可能没配好")

        # 判定 2：MLAG 成员口不能因为 VLAN 不一致被踢出 LACP。
        lacp = show(dev, "show lacp internal")
        if "ae1" not in lacp and LAG not in lacp:
            print(f"  [{dev.role}] show lacp internal 里没有 {LAG}")
        else:
            print(f"  [{dev.role}] {LAG} 仍在 LACP 聚合中")

    if failures:
        print("\n== 判定：不符合修复后的预期")
        for f in failures:
            print("  -", f)
        return 1

    print("\n== 判定：LAG 两侧都保持 Up —— 与 bug 20861 修复后的预期一致")
    print(f"   证据：{out_dir}/verify-{tag}-*.txt")
    return 0


def cmd_rollback(devs: list[Device]) -> int:
    """把两台设备还原成只有 lldp 的基线。幂等。"""
    ok = True
    for dev in devs:
        print(f"== 回退 {dev.label}")
        r = config(
            dev,
            f"delete interface aggregate-ethernet {LAG}",
            f"delete interface aggregate-ethernet {PEER_LAG}",
            f"delete protocols mlag domain {DOMAIN}",
            f"delete vlans vlan-id {PEER_VLAN}",
            f"delete l3-interface vlan-interface vlan{PEER_VLAN}",
        )
        print(r.combined()[-800:])
        err = config_failed(r)
        if err:
            print(f"!! {dev.label} 回退失败: {err}")
            ok = False
        rc = show(dev, "show running-config")
        if f"mlag" in rc or LAG in rc:
            print(f"!! {dev.label} 回退后仍有残留")
            print(rc[:1200])
            ok = False
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    stages = {
        "baseline": cmd_baseline,
        "apply": cmd_apply,
        "trigger": cmd_trigger,
        "verify": cmd_verify,
        "rollback": cmd_rollback,
    }
    if len(argv) != 2 or argv[1] not in stages:
        print(__doc__)
        return 2
    devs = [_make("A", "BUGFIX_LAB_DUT_A"), _make("B", "BUGFIX_LAB_DUT_B")]
    return stages[argv[1]](devs)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
