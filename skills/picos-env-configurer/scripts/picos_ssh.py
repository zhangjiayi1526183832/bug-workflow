#!/usr/bin/env python3
"""
PicOS SSH 配置下发工具

PicOS CLI 模式规则：
  原生模式 (admin@PICOS>):
    - show/clear 命令直接执行，无需任何前缀
    - start shell sh  进入 Linux shell

  配置模式 (admin@PICOS#)，通过 configure 进入：
    - set/delete 命令下发配置
    - commit 提交配置
    - show | display set  查看所有生效配置（唯一不需要 run 的 show）
    - run show xxx / run clear xxx  其他查看/清除命令需加 run 前缀
    - exit          仅在无未提交配置时可退出
    - exit discard  丢弃未提交配置并退出（有未提交内容时使用）
    - rollback <N>  回退 N 次 commit（rollback default 清空所有配置），之后必须 commit 生效

  Linux shell (admin@PICOS:~$)，通过 start shell sh 进入（原生模式）或 run start shell sh（配置模式）：
    - 标准 Linux 命令环境
    - sudo tcpdump  抓包（需要 sudo）
    - timeout N tail -f /var/log/messages  采集日志
    - sudo vtysh  进入 FRRouting 路由管理（提示符 PICOS#）
    - exit  返回原生 CLI

  vtysh 模式 (PICOS#)，通过 sudo vtysh 进入：
    - show ip route / show bgp / show ospf neighbor 等查看路由状态
    - configure terminal  进入配置模式下发路由配置
    - exit  返回 Linux shell
"""

import argparse
import re
import sys
import time

import paramiko


DEFAULT_TIMEOUT = 30
RECV_BUF = 65535

# PicOS 原生/配置模式提示符
PROMPT_RE = re.compile(r"@PICOS[>#]\s*$")
CONFIG_MODE_RE = re.compile(r"@PICOS#\s*$")
# Linux shell 提示符
LINUX_PROMPT_RE = re.compile(r"@PICOS:.*\$\s*$")
# vtysh 提示符（PICOS# 或 PICOS(config)#）
VTYSH_PROMPT_RE = re.compile(r"PICOS[^:\n]*#\s*$")


def wait_for_prompt(shell, timeout=DEFAULT_TIMEOUT):
    """持续读取直到出现 PicOS 提示符，返回全部输出"""
    output = ""
    start = time.time()
    while time.time() - start < timeout:
        if shell.recv_ready():
            output += shell.recv(RECV_BUF).decode("utf-8", errors="ignore")
        if PROMPT_RE.search(output):
            return output
        time.sleep(0.1)
    return output


def wait_for_any_prompt(shell, prompt_re, timeout=DEFAULT_TIMEOUT):
    """等待指定提示符正则匹配，返回全部输出"""
    output = ""
    start = time.time()
    while time.time() - start < timeout:
        if shell.recv_ready():
            output += shell.recv(RECV_BUF).decode("utf-8", errors="ignore")
        if prompt_re.search(output):
            return output
        time.sleep(0.1)
    return output


def send_cmd(shell, cmd, timeout=DEFAULT_TIMEOUT):
    """发送一条命令并等待 PicOS 提示符，返回输出"""
    shell.send(cmd + "\n")
    return wait_for_prompt(shell, timeout)


def is_config_mode(output):
    return bool(CONFIG_MODE_RE.search(output))


def connect(host, user, password, port=22):
    """建立 SSH 连接，返回 (client, shell)，等待至出现提示符"""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=user, password=password, timeout=10)
    shell = client.invoke_shell(width=220, height=60)
    wait_for_prompt(shell, timeout=8)
    return client, shell


# ──────────────────────────────────────────────
# Show / 查询类
# ──────────────────────────────────────────────

def run_show(host, user, password, show_cmd, port=22):
    """
    在原生模式下执行 show/clear 命令（无需任何前缀）。
    若 show_cmd 包含 'display set'，则自动在配置模式下执行（该命令不需要 run）。
    """
    client, shell = connect(host, user, password, port)
    try:
        if "display set" in show_cmd:
            send_cmd(shell, "configure")
            out = send_cmd(shell, show_cmd)
            send_cmd(shell, "exit discard")
        else:
            out = send_cmd(shell, show_cmd)
        print(out)
        return out
    finally:
        client.close()


def run_show_in_config(host, user, password, show_cmd, port=22):
    """
    在配置模式下执行 show/clear 命令（自动加 run 前缀）。
    例如：show_cmd='show vlans' → 实际执行 'run show vlans'
    """
    client, shell = connect(host, user, password, port)
    try:
        send_cmd(shell, "configure")
        cmd = show_cmd if show_cmd.startswith("run ") else "run " + show_cmd
        out = send_cmd(shell, cmd)
        send_cmd(shell, "exit discard")
        print(out)
        return out
    finally:
        client.close()


# ──────────────────────────────────────────────
# Linux shell 操作
# ──────────────────────────────────────────────

def enter_linux_shell(shell):
    """从原生模式进入 Linux shell，返回进入后的输出"""
    shell.send("start shell sh\n")
    return wait_for_any_prompt(shell, LINUX_PROMPT_RE, timeout=10)


def exit_linux_shell(shell):
    """从 Linux shell 退出回原生模式"""
    shell.send("exit\n")
    return wait_for_prompt(shell, timeout=10)


def collect_logs(host, user, password, duration=10, grep=None, port=22):
    """
    进入 Linux shell，用 timeout + tail -f 采集 /var/log/messages 日志。

    duration: 采集秒数（默认 10 秒）
    grep:     可选过滤关键字，如 'ERROR' / 'ospf' 等
    返回日志文本内容
    """
    client, shell = connect(host, user, password, port)
    try:
        enter_linux_shell(shell)
        if grep:
            cmd = "timeout {} tail -f /var/log/messages 2>&1 | grep -i '{}'".format(duration, grep)
        else:
            cmd = "timeout {} tail -f /var/log/messages 2>&1".format(duration)
        print("[{}] 采集日志 {}s ...".format(host, duration))
        shell.send(cmd + "\n")
        out = wait_for_any_prompt(shell, LINUX_PROMPT_RE, timeout=duration + 10)
        print(out)
        exit_linux_shell(shell)
        return out
    finally:
        client.close()


def run_tcpdump(host, user, password, interface="any", count=20, extra_filter="", port=22):
    """
    进入 Linux shell，用 sudo tcpdump 抓包。

    interface:    抓包接口，默认 any；可指定 eth0 / xe-1/1/1 等
    count:        抓包数量（-c 参数），默认 20
    extra_filter: 额外的 tcpdump 过滤表达式，如 'port 80' / 'host 1.1.1.1'
    返回抓包输出文本
    """
    client, shell = connect(host, user, password, port)
    try:
        enter_linux_shell(shell)
        cmd = "sudo tcpdump -c {} -i {} -n {}".format(count, interface, extra_filter).strip()
        print("[{}] tcpdump: {}".format(host, cmd))
        shell.send(cmd + "\n")
        # 等待 tcpdump 完成（抓满 count 包后自动退出）
        out = wait_for_any_prompt(shell, LINUX_PROMPT_RE, timeout=60)
        print(out)
        exit_linux_shell(shell)
        return out
    finally:
        client.close()


def run_vtysh(host, user, password, commands, port=22):
    """
    进入 Linux shell → sudo vtysh，执行一批 FRR 命令。

    commands: list[str]，vtysh 命令列表
              支持 show 命令和 configure terminal 配置命令
              不需要手动加 exit（自动退出）
    返回所有命令的输出文本
    """
    client, shell = connect(host, user, password, port)
    try:
        enter_linux_shell(shell)

        # 进入 vtysh
        shell.send("sudo vtysh\n")
        out = wait_for_any_prompt(shell, VTYSH_PROMPT_RE, timeout=10)
        print("[{}] 进入 vtysh: FRRouting {}".format(
            host, re.search(r"version [\d\w\.\-]+", out).group() if re.search(r"version [\d\w\.\-]+", out) else ""))

        all_output = out
        for cmd in commands:
            cmd = cmd.strip()
            if not cmd or cmd.startswith("#"):
                continue
            shell.send(cmd + "\n")
            # configure terminal 后提示符会变为 PICOS(config)#
            out = wait_for_any_prompt(shell, VTYSH_PROMPT_RE, timeout=15)
            all_output += out
            print("[{}][vtysh] {}".format(host, cmd))
            # 打印命令输出（去掉提示符行）
            lines = [l for l in out.splitlines() if not VTYSH_PROMPT_RE.search(l) and l.strip()]
            if lines:
                print("\n".join(lines))

        # 退出 vtysh
        shell.send("exit\n")
        wait_for_any_prompt(shell, LINUX_PROMPT_RE, timeout=5)

        # 退出 Linux shell
        exit_linux_shell(shell)
        return all_output

    finally:
        client.close()


# ──────────────────────────────────────────────
# 配置下发
# ──────────────────────────────────────────────

def push_config(host, user, password, commands, port=22, dry_run=False):
    """
    进入配置模式，逐条下发 set/delete 命令，最后 commit。

    commands: list[str]，每条一个命令字符串
              - 以 # 开头的行视为注释跳过
              - 不需要手动加 commit（自动追加）
    dry_run:  True 时只打印命令不实际下发
    返回：True 表示成功，False 表示失败（失败时自动 rollback 1 恢复环境）
    """
    if dry_run:
        print("[DRY RUN] 以下命令将被下发到 {}:".format(host))
        for cmd in commands:
            if cmd.strip() and not cmd.strip().startswith("#"):
                print("  " + cmd.strip())
        print("  commit")
        return True

    client, shell = connect(host, user, password, port)
    success = False
    try:
        out = send_cmd(shell, "configure")
        print("[{}] 进入配置模式".format(host))

        cmd_error = False
        for cmd in commands:
            cmd = cmd.strip()
            if not cmd or cmd.startswith("#"):
                continue
            out = send_cmd(shell, cmd)
            if ("error" in out.lower() or
                    "syntax error" in out.lower() or
                    "unknown command" in out.lower()):
                last_line = out.strip().splitlines()[-1] if out.strip() else ""
                print("[{}] ⚠ 命令报错 [{}]: {}".format(host, cmd, last_line))
                cmd_error = True
            else:
                print("[{}] ✓ {}".format(host, cmd))

        out = send_cmd(shell, "commit", timeout=30)
        if "commit ok" in out.lower():
            print("[{}] ✓ COMMIT 成功".format(host))
            success = True
        else:
            print("[{}] ✗ COMMIT 失败:\n{}".format(host, out.strip()))
            success = False

        # 失败时自动 rollback 1 恢复到上一次干净状态
        if not success or cmd_error:
            print("[{}] 正在执行 rollback 1 恢复环境...".format(host))
            send_cmd(shell, "rollback 1")
            rb_out = send_cmd(shell, "commit", timeout=30)
            if "commit ok" in rb_out.lower():
                print("[{}] ✓ rollback 1 已生效，环境已恢复".format(host))
            else:
                print("[{}] ✗ rollback commit 失败，请手动检查设备状态".format(host))
            success = False

        send_cmd(shell, "exit discard")

    except Exception as e:
        print("[{}] ✗ 错误: {}".format(host, e))
        success = False
    finally:
        client.close()

    return success


def rollback(host, user, password, steps=1, port=22):
    """
    在配置模式下执行 rollback 并 commit 使其生效。
    steps: 整数则执行 rollback <steps>；'default' 则执行 rollback default（清空所有配置）
    """
    client, shell = connect(host, user, password, port)
    try:
        send_cmd(shell, "configure")
        rb_cmd = "rollback default" if str(steps) == "default" else "rollback {}".format(steps)
        out = send_cmd(shell, rb_cmd)
        print("[{}] {}".format(host, rb_cmd))
        print(out.strip())
        out = send_cmd(shell, "commit", timeout=30)
        if "commit ok" in out.lower():
            print("[{}] ✓ COMMIT 成功（rollback 已生效）".format(host))
            return True
        else:
            print("[{}] ✗ COMMIT 失败:\n{}".format(host, out.strip()))
            return False
    except Exception as e:
        print("[{}] ✗ 错误: {}".format(host, e))
        return False
    finally:
        client.close()


def push_config_to_devices(devices, commands_per_device, dry_run=False):
    """
    批量向多台设备下发配置。

    devices: list of dict，每个 dict 包含 host / user / password / port(可选)
    commands_per_device: dict {host: [cmds]} 或 list（所有设备相同命令）
    返回: dict {host: bool}
    """
    results = {}
    for dev in devices:
        host = dev["host"]
        cmds = (commands_per_device
                if isinstance(commands_per_device, list)
                else commands_per_device.get(host, []))
        print("\n" + "=" * 55)
        print("目标设备: {}".format(host))
        print("=" * 55)
        results[host] = push_config(
            host=host,
            user=dev["user"],
            password=dev["password"],
            port=dev.get("port", 22),
            commands=cmds,
            dry_run=dry_run,
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PicOS SSH 配置下发工具")
    parser.add_argument("--host", required=True, help="交换机 IP 地址")
    parser.add_argument("--user", default="admin", help="用户名 (默认: admin)")
    parser.add_argument("--password", default="admin", help="密码")
    parser.add_argument("--port", type=int, default=22, help="SSH 端口 (默认: 22)")
    parser.add_argument("--show", help="在原生模式执行 show 命令")
    parser.add_argument("--config-file", help="包含 set/delete 命令的配置文件，每行一条")
    parser.add_argument("--rollback", help="回滚：传入数字（步数）或 default（清空）")
    parser.add_argument("--dry-run", action="store_true", help="仅打印命令，不实际下发")
    parser.add_argument("--logs", type=int, metavar="SECONDS", help="采集日志 N 秒")
    parser.add_argument("--log-grep", help="日志过滤关键字（配合 --logs 使用）")
    parser.add_argument("--tcpdump", metavar="INTERFACE", help="tcpdump 抓包，指定接口（如 any / eth0）")
    parser.add_argument("--tcpdump-count", type=int, default=20, help="tcpdump 抓包数量（默认 20）")
    parser.add_argument("--tcpdump-filter", default="", help="tcpdump 过滤表达式（如 'port 80'）")
    parser.add_argument("--vtysh", nargs="+", metavar="CMD", help="在 vtysh 中执行命令列表")

    args = parser.parse_args()

    if args.show:
        run_show(args.host, args.user, args.password, args.show, args.port)
    elif args.logs:
        collect_logs(args.host, args.user, args.password, args.logs, args.log_grep, args.port)
    elif args.tcpdump:
        run_tcpdump(args.host, args.user, args.password,
                    args.tcpdump, args.tcpdump_count, args.tcpdump_filter, args.port)
    elif args.vtysh:
        run_vtysh(args.host, args.user, args.password, args.vtysh, args.port)
    elif args.rollback:
        steps = args.rollback if args.rollback == "default" else int(args.rollback)
        ok = rollback(args.host, args.user, args.password, steps, args.port)
        sys.exit(0 if ok else 1)
    elif args.config_file:
        with open(args.config_file, "r", encoding="utf-8") as f:
            cmds = [line.rstrip() for line in f]
        ok = push_config(args.host, args.user, args.password, cmds, args.port, args.dry_run)
        sys.exit(0 if ok else 1)
    else:
        parser.print_help()


import argparse
import re
import sys
import time

import paramiko


DEFAULT_TIMEOUT = 30
RECV_BUF = 65535

# 匹配 PicOS 提示符：admin@PICOS> 或 admin@PICOS#（末尾可有空格）
PROMPT_RE = re.compile(r"@PICOS[>#]\s*$")
# 判断当前是否处于配置模式
CONFIG_MODE_RE = re.compile(r"@PICOS#\s*$")


def wait_for_prompt(shell, timeout=DEFAULT_TIMEOUT):
    """持续读取直到出现 PicOS 提示符，返回全部输出"""
    output = ""
    start = time.time()
    while time.time() - start < timeout:
        if shell.recv_ready():
            output += shell.recv(RECV_BUF).decode("utf-8", errors="ignore")
        if PROMPT_RE.search(output):
            return output
        time.sleep(0.1)
    return output


def send_cmd(shell, cmd, timeout=DEFAULT_TIMEOUT):
    """发送一条命令并等待提示符，返回输出"""
    shell.send(cmd + "\n")
    return wait_for_prompt(shell, timeout)


def is_config_mode(output):
    return bool(CONFIG_MODE_RE.search(output))


def connect(host, user, password, port=22):
    """建立 SSH 连接，返回 (client, shell)，等待至出现提示符"""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=user, password=password, timeout=10)
    shell = client.invoke_shell(width=220, height=60)
    wait_for_prompt(shell, timeout=8)
    return client, shell


def run_show(host, user, password, show_cmd, port=22):
    """
    在原生模式下执行 show/clear 命令（无需任何前缀）。
    若 show_cmd 是 'show | display set'，则自动在配置模式下执行（该命令不需要 run）。
    """
    client, shell = connect(host, user, password, port)
    try:
        if "display set" in show_cmd:
            # show | display set 只能在配置模式下执行，且不需要 run
            send_cmd(shell, "configure")
            out = send_cmd(shell, show_cmd)
            send_cmd(shell, "exit discard")
        else:
            # 原生模式直接执行
            out = send_cmd(shell, show_cmd)
        print(out)
        return out
    finally:
        client.close()


def run_show_in_config(host, user, password, show_cmd, port=22):
    """
    在配置模式下执行 show/clear 命令（自动加 run 前缀）。
    例如：show_cmd='show vlans' → 实际执行 'run show vlans'
    """
    client, shell = connect(host, user, password, port)
    try:
        send_cmd(shell, "configure")
        cmd = show_cmd if show_cmd.startswith("run ") else "run " + show_cmd
        out = send_cmd(shell, cmd)
        send_cmd(shell, "exit discard")
        print(out)
        return out
    finally:
        client.close()


def push_config(host, user, password, commands, port=22, dry_run=False):
    """
    进入配置模式，逐条下发 set/delete 命令，最后 commit。

    commands: list[str]，每条一个命令字符串
              - 以 # 开头的行视为注释跳过
              - 不需要手动加 commit（自动追加）
    dry_run:  True 时只打印命令不实际下发
    返回：True 表示成功，False 表示失败（失败时自动 rollback 1 恢复环境）
    """
    if dry_run:
        print("[DRY RUN] 以下命令将被下发到 {}:".format(host))
        for cmd in commands:
            if cmd.strip() and not cmd.strip().startswith("#"):
                print("  " + cmd.strip())
        print("  commit")
        return True

    client, shell = connect(host, user, password, port)
    success = False
    try:
        # 进入配置模式
        out = send_cmd(shell, "configure")
        print("[{}] 进入配置模式".format(host))

        cmd_error = False
        for cmd in commands:
            cmd = cmd.strip()
            if not cmd or cmd.startswith("#"):
                continue
            out = send_cmd(shell, cmd)
            if ("error" in out.lower() or
                    "syntax error" in out.lower() or
                    "unknown command" in out.lower()):
                last_line = out.strip().splitlines()[-1] if out.strip() else ""
                print("[{}] ⚠ 命令报错 [{}]: {}".format(host, cmd, last_line))
                cmd_error = True
            else:
                print("[{}] ✓ {}".format(host, cmd))

        # commit
        out = send_cmd(shell, "commit", timeout=30)
        if "commit ok" in out.lower():
            print("[{}] ✓ COMMIT 成功".format(host))
            success = True
        else:
            print("[{}] ✗ COMMIT 失败:\n{}".format(host, out.strip()))
            success = False

        # 失败时自动 rollback 1 恢复到上一次干净状态
        if not success or cmd_error:
            print("[{}] 正在执行 rollback 1 恢复环境...".format(host))
            send_cmd(shell, "rollback 1")
            rb_out = send_cmd(shell, "commit", timeout=30)
            if "commit ok" in rb_out.lower():
                print("[{}] ✓ rollback 1 已生效，环境已恢复".format(host))
            else:
                print("[{}] ✗ rollback commit 失败，请手动检查设备状态".format(host))
            success = False

        # 退出配置模式
        send_cmd(shell, "exit discard")

    except Exception as e:
        print("[{}] ✗ 错误: {}".format(host, e))
        success = False
    finally:
        client.close()

    return success


def rollback(host, user, password, steps=1, port=22):
    """
    在配置模式下执行 rollback 并 commit 使其生效。
    steps: 整数则执行 rollback <steps>；'default' 则执行 rollback default（清空所有配置）
    """
    client, shell = connect(host, user, password, port)
    try:
        send_cmd(shell, "configure")
        rb_cmd = "rollback default" if str(steps) == "default" else "rollback {}".format(steps)
        out = send_cmd(shell, rb_cmd)
        print("[{}] {}".format(host, rb_cmd))
        print(out.strip())
        # rollback 后必须 commit 才生效
        out = send_cmd(shell, "commit", timeout=30)
        if "commit ok" in out.lower():
            print("[{}] ✓ COMMIT 成功（rollback 已生效）".format(host))
            return True
        else:
            print("[{}] ✗ COMMIT 失败:\n{}".format(host, out.strip()))
            return False
    except Exception as e:
        print("[{}] ✗ 错误: {}".format(host, e))
        return False
    finally:
        client.close()


def push_config_to_devices(devices, commands_per_device, dry_run=False):
    """
    批量向多台设备下发配置。

    devices: list of dict，每个 dict 包含 host / user / password / port(可选)
    commands_per_device: dict {host: [cmds]} 或 list（所有设备相同命令）
    返回: dict {host: bool}
    """
    results = {}
    for dev in devices:
        host = dev["host"]
        cmds = (commands_per_device
                if isinstance(commands_per_device, list)
                else commands_per_device.get(host, []))
        print("\n" + "=" * 55)
        print("目标设备: {}".format(host))
        print("=" * 55)
        results[host] = push_config(
            host=host,
            user=dev["user"],
            password=dev["password"],
            port=dev.get("port", 22),
            commands=cmds,
            dry_run=dry_run,
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PicOS SSH 配置下发工具")
    parser.add_argument("--host", required=True, help="交换机 IP 地址")
    parser.add_argument("--user", default="admin", help="用户名 (默认: admin)")
    parser.add_argument("--password", default="admin", help="密码")
    parser.add_argument("--port", type=int, default=22, help="SSH 端口 (默认: 22)")
    parser.add_argument("--show", help="在原生模式执行 show 命令")
    parser.add_argument("--config-file", help="包含 set/delete 命令的配置文件，每行一条")
    parser.add_argument("--rollback", help="回滚：传入数字（步数）或 default（清空）")
    parser.add_argument("--dry-run", action="store_true", help="仅打印命令，不实际下发")

    args = parser.parse_args()

    if args.show:
        run_show(args.host, args.user, args.password, args.show, args.port)
    elif args.rollback:
        steps = args.rollback if args.rollback == "default" else int(args.rollback)
        ok = rollback(args.host, args.user, args.password, steps, args.port)
        sys.exit(0 if ok else 1)
    elif args.config_file:
        with open(args.config_file, "r", encoding="utf-8") as f:
            cmds = [line.rstrip() for line in f]
        ok = push_config(args.host, args.user, args.password, cmds, args.port, args.dry_run)
        sys.exit(0 if ok else 1)
    else:
        parser.print_help()
