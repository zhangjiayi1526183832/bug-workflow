"""网络能力：``net.exec`` / ``net.show`` / ``net.capture``。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §8.5（接口定义）、§1.6（执行通道）、
V1 §7（能力分工）、V1 §14（开发边界）。

三条约束决定了本模块的写法：

1. **不自己建连**。所有命令都交给引擎注入的 ``ShellRunner``（§1.6 决策：用
   系统 ssh 复用 ``~/.ssh/config`` 与跳板机，平台不存凭据）。交换机在实验室
   网段，从哪台机器跳由 YAML 里的 target 决定，代码里不出现 IP、用户名或
   路径——TEAM_SPEC 硬性规则 4「不硬编码环境」。设备标识 ``device`` 只用于
   证据标注，不参与连接。

2. **net.exec 只读**。V1 §14 划定平台边界：只交付待审查的修改，不代替人改
   环境。写操作（commit/save/reload/reboot 等）一旦下发，复现现场就被破坏，
   之后采集的证据全部不可信；实验室设备还是共享资源。所以检测到写意图直接
   failure，不做「先跑再看」。校验必须在执行**任何**命令之前完成——第一条
   命令把设备改了就没有回滚点了。

3. **抓包产物必须落 artifact**。pcap 存成 ``EvidenceType.PACKET``，报文数从
   pcap/pcapng 的记录结构里数出来；解析不了就返回 ``None``，不猜、不估算
   （TEAM_SPEC 硬性规则 1：结论必须有出处）。
"""

from __future__ import annotations

import re
import shlex
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityError,
    CapabilityResult,
    EvidenceRef,
    EvidenceType,
)
from ..envfile import env_int
from ..remotepaths import prepare as prepare_remote_dir
from ..remotepaths import remote_dir as remote_dir_of
from ._exec import ExecError, ExecResult, ShellRunner
from .registry import BaseCapability, register

__all__ = [
    "DEFAULT_TIMEOUT_SEC",
    "MAX_CAPTURE_SEC",
    "NetCaptureCap",
    "NetExecCap",
    "NetShowCap",
    "check_readonly_command",
    "count_pcap_packets",
    "failure_result",
    "looks_like_infra_failure",
    "normalise_steps",
    "resolve_runner",
    "resolve_timeout",
]

#: 设备命令的默认超时。必须显式传 ``timeout=``，这里只是缺省值。
DEFAULT_TIMEOUT_SEC = 60

#: 抓包会让交换机 CPU 和磁盘承压，超过这个时长一律拒绝（要更长就调这个常量）。
MAX_CAPTURE_SEC = 1800

def default_timeout_sec() -> int:
    """单条命令的默认超时（秒），可由 ``BUGFIX_NET_TIMEOUT_SEC`` 覆盖。

    写成函数而不是模块级 ``X = env_int(...)``：模块级只在 import 时
    求值一次，之后 ``load_env_files()`` 再改环境就不生效，测试也没法
    逐例覆盖。
    """
    return env_int("BUGFIX_NET_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)


def max_capture_sec() -> int:
    """抓包时长上限（秒），可由 ``BUGFIX_MAX_CAPTURE_SEC`` 覆盖。"""
    return env_int("BUGFIX_MAX_CAPTURE_SEC", MAX_CAPTURE_SEC)

#: 抓包结束后等待 ssh 回传的余量。
CAPTURE_TIMEOUT_MARGIN_SEC = 60

#: 默认抓包模板。用 ``timeout --signal=INT`` 而不是直接 kill：SIGINT 让 tcpdump
#: 正常收尾并 flush 缓冲区，否则读回来的 pcap 可能只有文件头。
DEFAULT_CAPTURE_TEMPLATE = "timeout --signal=INT {duration} tcpdump -i {iface} -w {out} {filter}"

#: 设备侧临时文件默认位置（可被 params.pcap_path 覆盖）。
#:
#: 逻辑写法，含 ``$HOME``；运行时由 :func:`bugfix.remotepaths.prepare` 换成
#: **绝对路径**再交给 shell。原因见 ``bugfix/remotepaths.py`` 的模块说明：
#: 后面的读文件/清理都用 ``shlex.quote``，而单引号会抑制 ``$HOME`` 展开。
#:
#: 落点是登录用户家目录而不是 ``/tmp``：这是共享实验服，``/tmp`` 是所有人的
#: 垃圾堆，名字会撞、会被系统清理、还会占用别人的临时空间。
#: 抓包文件名。名字固定，目录由 ``BUGFIX_REMOTE_DIR`` 决定。
DEFAULT_CAPTURE_NAME = "bugfix_capture.pcap"

DEFAULT_CAPTURE_PATH = remote_dir_of().rstrip("/") + "/" + DEFAULT_CAPTURE_NAME

#: 只读命令的前缀。net.show 的语义就是「看」，比 net.exec 更窄。
_SHOW_PREFIXES = frozenset({"show", "display", "get"})

#: 新命令片段（首段、``;``、``&&``、``||`` 之后）里出现即拒绝的动词。
#: 宁可误拒不可误放：被挡住时调用方可以改用 net.show 或已落盘的 artifact。
_WRITE_DENY = frozenset(
    {
        # PicOS / 通用配置下发与保存
        "set",
        "commit",
        "save",
        "write",
        "copy",
        "delete",
        "edit",
        "configure",
        "conf",
        "reload",
        "reboot",
        "shutdown",
        "reset",
        "clear",
        "erase",
        "format",
        "mkfs",
        "fdisk",
        "parted",
        "upgrade",
        "install",
        "enable",
        "disable",
        "undo",
        "no",
        "factory-reset",
        "restore",
        "rollback",
        "remove",
        "service-password",
        # 文件写入（抓包写文件由 net.capture 自己做，不经 net.exec）
        "rm",
        "rmdir",
        "mv",
        "cp",
        "touch",
        "truncate",
        "dd",
        "chmod",
        "chown",
        "chgrp",
        "ln",
        "mkdir",
        "tee",
        "vi",
        "vim",
        "nano",
        "emacs",
        "tar",
        "unzip",
        "gzip",
        "gunzip",
        "sed",
        "awk",
        "tr",
        # 进程 / 服务 / 内核
        "kill",
        "pkill",
        "killall",
        "systemctl",
        "service",
        "insmod",
        "rmmod",
        "modprobe",
        "sysctl",
        "mount",
        "umount",
        # 包管理 / 远程拉取 / 交互式登录
        "apt",
        "apt-get",
        "yum",
        "dnf",
        "pip",
        "pip3",
        "curl",
        "wget",
        "scp",
        "rsync",
        "ftp",
        "telnet",
        "nc",
        "ncat",
        "ssh",
        "ssh-keygen",
        # shell 解释器与间接执行：能绕开上面的动词校验
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "eval",
        "exec",
        "xargs",
        "env",
        "nohup",
        "setsid",
        "timeout",
        "watch",
        "screen",
        "tmux",
    }
)

#: 管道消费者（``... | xxx``）里出现即拒绝的动词。管道里的 sed/awk/tee 都能
#: 写文件（``awk '{print > "/tmp/x"}'``），所以一并拒；需要切片就在本地对
#: artifact 处理，完整输出已经落盘了。
_PIPE_DENY = frozenset(
    {
        "tee",
        "xargs",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "eval",
        "exec",
        "curl",
        "wget",
        "nc",
        "ncat",
        "ssh",
        "scp",
        "rsync",
        "sed",
        "awk",
        "tar",
        "dd",
    }
)

#: 严格模式下允许作为首段的命令族。
_READ_ALLOW = frozenset(
    {
        "show",
        "display",
        "get",
        "ping",
        "ping6",
        "traceroute",
        "traceroute6",
        "netstat",
        "ss",
        "ip",
        "ifconfig",
        "ethtool",
        "cat",
        "ls",
        "head",
        "tail",
        "grep",
        "wc",
        "stat",
        "free",
        "uptime",
        "uname",
        "hostname",
        "whoami",
        "id",
        "date",
        "dmesg",
        "journalctl",
        "ps",
        "top",
        "vmstat",
        "lsof",
        "df",
        "du",
        "printenv",
        "which",
        "type",
        "tcpdump",
        "tshark",
        "bridge",
        "brctl",
        "lspci",
        "route",
        "arp",
        "echo",
        "true",
        "test",
    }
)

_SPLIT_RE = re.compile(r"(\|\||&&|;|\|)")
_REDIRECT_RE = re.compile(r"(?<!\d)>>?")
_SUBST_RE = re.compile(r"\$\(|`")

#: ssh 连不上时的典型 stderr。用来区分「命令执行失败」和「设备根本没连上」：
#: 前者是证据，后者该重试。
_SSH_FAIL_PATTERNS = (
    "ssh: connect",
    "connection refused",
    "connection timed out",
    "could not resolve",
    "no route to host",
    "permission denied (publickey",
    "host key verification failed",
)

#: 退出码 127 / 126 的 stderr 特征：命令根本不存在或不可执行。
#:
#: 为什么这算基础设施问题而不是「命令失败了」：复现步骤里的命令是给人看的
#: 设备 CLI（`show interface brief`）。如果这条命令在**执行通道**上不存在，
#: 那么它压根没到设备上——把它当成「跑了、但输出是空」会回传给 analyze 一条
#: 假观察值（见 ISSUE-REPRO-EXIT127-1）。实测 Windows 控制机上跑
#: `show interface brief` 就是 exit=127 + `bash: line 1: show: command not found`。
_NOT_FOUND_PATTERNS = (
    "command not found",
    ": not found",
    "no such file or directory",
    "is not recognized as",
)


# --------------------------------------------------------------------------
# 通用小工具（diag / repro 复用）
# --------------------------------------------------------------------------


def failure_result(
    summary: str,
    code: str,
    *,
    retryable: bool = False,
    exit_code: int | None = None,
    evidence: list[EvidenceRef] | None = None,
    outputs: dict[str, Any] | None = None,
) -> CapabilityResult:
    """构造失败结果，**保留证据**。

    ``CapabilityResult.failure`` 不接受 evidence，但「设备连不上」这类失败同样
    需要把已经抓到的输出留下来，否则排障时只剩一句错误信息。所以这里显式
    构造 ``CapabilityError``。
    """
    return CapabilityResult(
        ok=False,
        summary=summary,
        outputs=outputs or {},
        evidence=list(evidence or []),
        exit_code=exit_code,
        error=CapabilityError(code=code, message=summary, retryable=retryable),
    )


def resolve_timeout(params: dict[str, Any], default: int | None = None) -> int:
    """读取并校验超时参数。非法值必须报错，不能悄悄退回默认值。

    ``default=None`` 表示「按本模块的默认值」，此时读
    ``BUGFIX_NET_TIMEOUT_SEC``。调用方显式给值时以显式值为准。
    """
    if default is None:
        default = default_timeout_sec()
    raw = params.get("timeout_sec", params.get("timeout"))
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(f"timeout_sec 必须是正整数，实际为 {raw!r}") from e
    if value <= 0:
        raise ValueError(f"timeout_sec 必须为正整数，实际为 {value}")
    return value


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def normalise_steps(raw: Any, *, default_timeout: int) -> list[dict[str, Any]]:
    """把命令参数归一化为 ``[{"command": str, "timeout_sec": int}]``。

    容忍三种写法：单条字符串（YAML 手写最省事）、单条映射（要单独设超时）、
    列表（多条）。能力层不该强迫调用方记住唯一一种形态。
    """
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []

    steps: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            command = item.strip()
            if command:
                steps.append({"command": command, "timeout_sec": default_timeout})
            continue
        if isinstance(item, dict):
            command = str(item.get("command") or item.get("cmd") or "").strip()
            if not command:
                continue
            steps.append(
                {
                    "command": command,
                    "timeout_sec": _positive_int(item.get("timeout_sec"), default_timeout),
                }
            )
    return steps


def resolve_runner(
    ctx: CapabilityContext,
    params: dict[str, Any],
    *,
    default_timeout: int | None = None,
) -> tuple[Any | None, str | None]:
    """拿到执行通道，返回 ``(runner, 错误说明)``。

    引擎会把 ``ShellRunner`` 放进 ``params["__runner__"]``（TEAM_SPEC §2.3）。
    单独调用能力（测试、脚本）时没有这个键，就按 ``context.target`` 新建——
    target 只来自工作流定义，能力不自己编造连接参数。
    """
    runner = params.get("__runner__")
    if runner is not None:
        return runner, None

    target = (ctx.context or {}).get("target")
    if target is None:
        return (
            None,
            "没有可用的执行通道：params['__runner__'] 缺失且 context.target 为空"
            "（target 必须由工作流定义声明，见设计 §1.6）",
        )
    return ShellRunner(target, default_timeout=default_timeout), None


def infra_failure_kind(result: ExecResult) -> str | None:
    """把「命令没跑成」细分成可运维的几类，返回 ``None`` 表示命令自己失败。

    分类的意义在报错文案：``unreachable`` 要人去看网络/凭据，``not_found``
    要人去看「这条命令该在哪台机器上跑」（target 配错了，或设备上没有这个
    命令）。两者处置完全不同，混成一句「设备不可达」会把人带偏。

    **故意不复用 ``looks_like_infra_failure`` 的结论**：那个函数是给「设备类
    能力」用的，``switch.gdb`` 依赖它把 127 留在业务层判 ``GDB_MISSING``。
    复现步骤面对的是设备 CLI 命令（`show interface brief`），127 只可能是
    「命令没到这个机器上」，所以在复现场景里必须单独判。
    """
    if result.timed_out:
        return None
    if result.exit_code == 97:
        return "unreachable"
    if result.exit_code in (126, 127):
        stderr = (result.stderr or "").lower()
        if any(pattern in stderr for pattern in _NOT_FOUND_PATTERNS) or not stderr.strip():
            return "not_found"
        return None
    if result.exit_code == 255:
        stderr = (result.stderr or "").lower()
        if any(pattern in stderr for pattern in _SSH_FAIL_PATTERNS) or not stderr.strip():
            return "unreachable"
    return None


def looks_like_infra_failure(result: ExecResult) -> bool:
    """判断失败是「设备不可达」还是「命令自己失败」。

    97 是 ShellRunner 的 ``cd <workdir>`` 失败约定，255 是 ssh 自己的错误码。
    区分这两类很重要：命令失败是证据（该交给 analyze），设备不可达是运维
    问题（该让引擎重试）。
    """
    if result.timed_out:
        return False
    if result.exit_code == 97:
        return True
    if result.exit_code == 255:
        stderr = (result.stderr or "").lower()
        # 255 也用于「远程命令退出码是 255」的透传，所以再看 stderr 是否像 ssh 报错
        return any(pattern in stderr for pattern in _SSH_FAIL_PATTERNS) or not stderr.strip()
    return False


def _split_segments(command: str) -> list[tuple[str, str]]:
    """拆成 ``(分隔符, 片段)``。分隔符用于区分「管道消费者」和「新命令」。"""
    parts = _SPLIT_RE.split(command)
    segments: list[tuple[str, str]] = []
    separator = ""
    for index, part in enumerate(parts):
        if index % 2 == 1:
            separator = part.strip()
            continue
        text = part.strip()
        if text:
            segments.append((separator, text))
        separator = ""
    return segments


def check_readonly_command(
    command: str,
    *,
    require_show_prefix: bool = False,
    strict_allowlist: bool = False,
) -> str | None:
    """校验命令是只读的。返回拒绝理由（None 表示放行）。

    策略是「黑名单 + 可选白名单」，而不是全白名单：全白名单会挡住大量合法
    只读命令（各版本 PicOS 的 show 子命令太多），黑名单能覆盖 V1 §14 关心的
    写操作。解析失败（引号不闭合）时按拒绝处理——fail closed。
    """
    text = (command or "").strip()
    if not text:
        return "命令为空"

    if _SUBST_RE.search(text):
        return "包含 $() 或反引号（命令替换），无法保证只读"
    if _REDIRECT_RE.search(text):
        return "包含输出重定向（> / >>），会写设备文件"

    segments = _split_segments(text)
    if not segments:
        return "命令为空"

    for index, (separator, segment) in enumerate(segments):
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            return f"片段 {segment!r} 引号不闭合，无法安全校验"
        if not tokens:
            continue
        head = tokens[0].lower().lstrip("!") or tokens[0].lower()

        deny = _PIPE_DENY if separator == "|" else _WRITE_DENY
        if head in deny:
            return f"片段 {segment!r} 的动词 {head!r} 不是只读操作"

        if head == "sed" and any(
            token.startswith("-i") or token.startswith("--in-place")
            for token in tokens[1:]
        ):
            return "sed -i 会改写设备文件"

        if index == 0 and require_show_prefix and head not in _SHOW_PREFIXES:
            allowed = "/".join(sorted(_SHOW_PREFIXES))
            return f"net.show 只接受 {allowed} 开头的只读命令，实际首词为 {head!r}"

        if index == 0 and strict_allowlist and head not in _READ_ALLOW:
            return f"严格只读模式下 {head!r} 不在允许清单内"

    return None


def count_pcap_packets(data: bytes) -> int | None:
    """从 pcap/pcapng 字节里数报文数。结构不完整或格式不认识时返回 None。

    为什么自己数：设备上 ``tcpdump`` 的输出常被 ssh 缓冲吃掉一半，只有文件
    本身可信。宁可返回 None（"不知道"），也不给一个凑出来的数字。
    """
    if len(data) < 24:
        return None

    magic = data[:4]
    # (字节序, 时间戳精度) —— 精度不影响计数，只用于认格式
    classic = {
        b"\xa1\xb2\xc3\xd4": "big",
        b"\xd4\xc3\xb2\xa1": "little",
        b"\xa1\xb2\x3c\x4d": "big",
        b"\x4d\x3c\xb2\xa1": "little",
    }
    if magic in classic:
        endian = classic[magic]
        offset = 24  # 全局头 24 字节
        count = 0
        while offset < len(data):
            if offset + 16 > len(data):
                return None  # 记录头被截断
            incl_len = int.from_bytes(
                data[offset + 8 : offset + 12], "big" if endian == "big" else "little"
            )
            offset += 16 + incl_len
            if offset > len(data):
                return None  # 记录体被截断
            count += 1
        return count

    if magic == b"\x0a\x0d\x0d\x0a":
        return _count_pcapng(data)
    return None


def _count_pcapng(data: bytes) -> int | None:
    """pcapng：区块头长度随字节序变化，先按 SHB 的 BOM 定字节序再数 EPB/SPB。"""
    if len(data) < 12:
        return None
    bom = data[8:12]
    if bom == b"\x4d\x3c\x2b\x1a":  # 0x1A2B3C4D 小端存放
        endian = "little"
    elif bom == b"\x1a\x2b\x3c\x4d":
        endian = "big"
    else:
        return None

    offset = 0
    count = 0
    while offset + 12 <= len(data):
        block_type = int.from_bytes(data[offset : offset + 4], endian)
        block_len = int.from_bytes(data[offset + 4 : offset + 8], endian)
        if block_len < 12:
            return None
        end = offset + block_len
        if end > len(data):
            return None  # 未写完的区块
        if block_type in (6, 3):  # Enhanced Packet Block / Simple Packet Block
            count += 1
        offset = end
    return count


def _render_template(template: str, mapping: dict[str, str]) -> str:
    """占位符替换，故意不用 str.format：命令里常有 ``{}``（如 awk 脚本）。"""
    rendered = template
    for key, value in mapping.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _save_exec_evidence(
    cap: BaseCapability,
    ctx: CapabilityContext,
    name: str,
    result: ExecResult,
    *,
    summary: str,
    meta: dict[str, Any] | None = None,
) -> EvidenceRef:
    """把一条命令的完整输出存成 artifact，并保留退出码等判据。"""
    body = (
        f"$ {result.command}\n"
        f"[exit={result.exit_code} timed_out={result.timed_out} "
        f"duration_ms={result.duration_ms} truncated={result.truncated}]\n"
        f"{result.combined()}"
    )
    return cap.save_text(
        ctx,
        name,
        body,
        EvidenceType.CLI_OUTPUT,
        summary=summary,
        meta={
            "command": result.command,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            **(meta or {}),
        },
    )


def _normalise_commands(params: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    raw = params.get("commands")
    if raw is None:
        raw = params.get("command")
    if raw is None:
        raw = params.get("cmd")
    return normalise_steps(raw, default_timeout=timeout)


# --------------------------------------------------------------------------
# net.show
# --------------------------------------------------------------------------


class NetShowCap(BaseCapability):
    """跑一条 ``show`` 类只读命令，把输出存成 CLI 证据。

    设计 §8.5：``net.show in: {device, cmd} out: {text}``。
    ``device`` 只写进证据标注；真正连哪台机器由 target 决定。
    """

    name = "net.show"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            timeout = resolve_timeout(params)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        steps = _normalise_commands(params, timeout)
        if not steps:
            return CapabilityResult.failure(
                "INVALID_PARAMS", "net.show 需要 cmd/command 参数（一条只读命令）"
            )
        command = steps[0]["command"]

        reason = check_readonly_command(command, require_show_prefix=True)
        if reason:
            return CapabilityResult.failure(
                "READONLY_ONLY",
                f"net.show 拒绝执行非只读命令 {command!r}：{reason}"
                "（V1 §14：平台不改设备配置）",
                rejected_command=command,
            )

        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        device = str(params.get("device") or "")
        result = runner.run(command, timeout=timeout)
        evidence = [
            _save_exec_evidence(
                self,
                ctx,
                "show_output.txt",
                result,
                summary=f"show 输出: {command}",
                meta={"device": device, "kind": "net.show"},
            )
        ]
        outputs = {
            "text": result.combined(),
            "command": command,
            "device": device,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "evidence": evidence[0].meta["rel_path"],
        }

        if looks_like_infra_failure(result):
            return failure_result(
                f"设备不可达，show 命令未执行成功：{result.tail(500)}",
                "DEVICE_UNREACHABLE",
                retryable=True,
                exit_code=result.exit_code,
                evidence=evidence,
                outputs=outputs,
            )

        return CapabilityResult(
            ok=True,
            summary=f"执行 {command!r}：exit={result.exit_code}，输出已存为证据",
            outputs=outputs,
            evidence=evidence,
            exit_code=0,  # 能力本身跑完了；命令的退出码在 outputs.exit_code
        )


# --------------------------------------------------------------------------
# net.exec
# --------------------------------------------------------------------------


class NetExecCap(BaseCapability):
    """在设备上批量执行**只读**命令。

    设计 §8.5：``net.exec in: {device, commands, timeout_sec} out: {outputs, exit_code}``。

    为什么 exit_code 固定 0：net.exec 的职责是「执行并把每条命令的输出记下来」，
    某条诊断命令返回非 0 本身就是要传给 analyze 的信息，不该让整个节点失败
    （否则一条 ``show xxx`` 语法不对就把流程打断了）。每条命令的退出码在
    ``outputs.commands[].exit_code`` 里，调用方自己判断。
    """

    name = "net.exec"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            timeout = resolve_timeout(params)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        steps = _normalise_commands(params, timeout)
        if not steps:
            return CapabilityResult.failure(
                "INVALID_PARAMS", "net.exec 需要 commands 参数（只读命令，可多条）"
            )

        strict = bool(params.get("strict_allowlist", False))
        # 先校验全部命令再执行：第一条命令若改了设备配置，现场就回不去了。
        for step in steps:
            reason = check_readonly_command(
                step["command"], strict_allowlist=strict
            )
            if reason:
                return CapabilityResult.failure(
                    "READONLY_ONLY",
                    f"net.exec 拒绝执行非只读命令 {step['command']!r}：{reason}"
                    "（V1 §14：平台不改设备配置）",
                    rejected_command=step["command"],
                )

        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        device = str(params.get("device") or "")
        evidence: list[EvidenceRef] = []
        records: list[dict[str, Any]] = []
        exec_results: list[ExecResult] = []

        for index, step in enumerate(steps, start=1):
            command = step["command"]
            try:
                result = runner.run(command, timeout=step["timeout_sec"])
            except ExecError as e:
                # 连 subprocess 都起不来（找不到 bash/ssh），属于基础设施问题
                return failure_result(
                    f"无法启动命令 {command!r}: {e}",
                    "EXEC_ERROR",
                    retryable=True,
                    evidence=evidence,
                    outputs={"commands": records, "device": device},
                )
            exec_results.append(result)
            ev = _save_exec_evidence(
                self,
                ctx,
                f"exec_{index:02d}_output.txt",
                result,
                summary=f"命令输出: {command}",
                meta={"device": device, "kind": "net.exec", "index": index},
            )
            evidence.append(ev)
            records.append(
                {
                    "index": index,
                    "command": command,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "truncated": result.truncated,
                    "evidence": ev.meta["rel_path"],
                    "tail": result.tail(2000),
                }
            )

        failed = [r["command"] for r in records if r["exit_code"] != 0 or r["timed_out"]]
        outputs = {
            "commands": records,
            "device": device,
            "exit_code": next(
                (r["exit_code"] for r in records if r["exit_code"] != 0), 0
            ),
            "failed_commands": failed,
        }

        # 全部命令都连不上设备 → 运维问题，交给引擎重试；只要有一条跑通就继续
        if exec_results and all(looks_like_infra_failure(r) for r in exec_results):
            return failure_result(
                "所有命令都因设备不可达而失败，未采集到任何现场信息"
                f"：{exec_results[-1].tail(500)}",
                "DEVICE_UNREACHABLE",
                retryable=True,
                exit_code=exec_results[-1].exit_code,
                evidence=evidence,
                outputs=outputs,
            )

        summary = (
            f"执行 {len(records)} 条只读命令，{len(records) - len(failed)} 条成功"
        )
        if failed:
            summary += f"；失败: {', '.join(failed)}"
        return CapabilityResult(
            ok=True,
            summary=summary,
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )


# --------------------------------------------------------------------------
# net.capture
# --------------------------------------------------------------------------


class NetCaptureCap(BaseCapability):
    """在设备上抓包，把 pcap 存成 ``EvidenceType.PACKET`` 证据。

    设计 §8.5：``net.capture in: {device, iface, filter, duration_sec}``，
    出参本来写的是 ``{pcap_artifact_id, packet_count}``；能力层不写数据库，
    所以返回 artifact 路径 + 报文数，``artifact_id`` 由引擎回填。

    抓包命令默认「跑满时长被 SIGINT 停掉」，所以 ``timeout`` 包装器的 124 是
    正常结局——只要 pcap 读得回来就继续，不把 124 当失败。
    """

    name = "net.capture"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        iface = str(params.get("iface") or params.get("interface") or "").strip()
        if not iface:
            return CapabilityResult.failure(
                "INVALID_PARAMS", "net.capture 需要 iface 参数（如 eth0 / ge-1/1/1）"
            )

        try:
            duration = int(params.get("duration_sec", 10))
        except (TypeError, ValueError):
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"duration_sec 必须是整数，实际为 {params.get('duration_sec')!r}",
            )
        cap = max_capture_sec()
        if duration <= 0 or duration > cap:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"duration_sec 必须在 1..{cap} 秒之间，实际为 {duration}",
            )

        try:
            # 整体超时 = 抓包时长 + 回传余量，避免 ssh 卡住把节点挂死
            overall_timeout = resolve_timeout(
                params, duration + CAPTURE_TIMEOUT_MARGIN_SEC
            )
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        runner, error = resolve_runner(ctx, params, default_timeout=overall_timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        device = str(params.get("device") or "")
        explicit_path = str(params.get("pcap_path") or "").strip()
        if explicit_path:
            # 调用方给了绝对路径就照用，不强加家目录：有人可能故意要放到
            # /data 或 U 盘上，平台不该替他决定。
            pcap_path = explicit_path
        else:
            remote_dir_abs, dir_error = prepare_remote_dir(runner)
            if dir_error:
                return failure_result(
                    dir_error,
                    "CAPTURE_DIR_UNAVAILABLE",
                    retryable=False,
                    outputs={"device": device, "remote_dir": remote_dir_of()},
                )
            pcap_path = f"{remote_dir_abs}/{DEFAULT_CAPTURE_NAME}"

        filter_text = str(params.get("filter") or "").strip()
        template = str(params.get("capture_command") or DEFAULT_CAPTURE_TEMPLATE)
        command = _render_template(
            template,
            {
                "iface": shlex.quote(iface),
                "filter": filter_text,
                "duration": str(duration),
                "out": shlex.quote(pcap_path),
                "device": shlex.quote(device),
            },
        )

        exec_result = runner.run(command, timeout=overall_timeout)
        capture_log = _save_exec_evidence(
            self,
            ctx,
            "capture_command.txt",
            exec_result,
            summary=f"抓包命令执行记录: {command}",
            meta={"device": device, "kind": "net.capture"},
        )
        evidence: list[EvidenceRef] = [capture_log]

        try:
            payload = runner.read_file(pcap_path, timeout=overall_timeout)
        except ExecError as e:
            return failure_result(
                f"抓包命令执行了，但读不回 pcap 文件 {pcap_path!r}：{e}",
                "CAPTURE_READ_FAILED",
                # 可能只是路径写错或文件还没落盘，重试通常没用，但值得再看一眼
                retryable=True,
                exit_code=exec_result.exit_code,
                evidence=evidence,
                outputs={"command": command, "device": device, "pcap_path": pcap_path},
            )

        if not payload:
            return failure_result(
                f"抓包文件 {pcap_path!r} 是空的（0 字节），没有可用的报文证据",
                "CAPTURE_EMPTY",
                retryable=True,
                exit_code=exec_result.exit_code,
                evidence=evidence,
                outputs={"command": command, "device": device, "pcap_path": pcap_path},
            )

        packet_count = count_pcap_packets(payload)
        pcap_ev = self.save_bytes(
            ctx,
            "capture.pcap",
            payload,
            EvidenceType.PACKET,
            summary=(
                f"抓包 {iface} {duration}s"
                + (f"，filter={filter_text}" if filter_text else "")
                + (f"，{packet_count} 个报文" if packet_count is not None else "，报文数未知")
            ),
            meta={
                "device": device,
                "iface": iface,
                "filter": filter_text,
                "duration_sec": duration,
                "packet_count": packet_count,
                "source_path": pcap_path,
                "command": command,
            },
        )
        evidence.append(pcap_ev)

        if bool(params.get("cleanup", False)):
            # 设备侧临时文件默认保留：它既是证据来源，也便于人工复查
            cleanup = runner.run(f"rm -f {shlex.quote(pcap_path)}", timeout=30)
            ctx.log_info(
                f"清理设备临时抓包文件 {pcap_path!r}: exit={cleanup.exit_code}"
            )

        outputs = {
            "pcap": pcap_ev.meta["rel_path"],
            # 设备上那份原始文件的位置。留给人去看：证据已经读回来了，
            # 但要复查（比如用 wireshark 打开）得知道它在设备哪儿。
            "pcap_path": pcap_path,
            "bytes": pcap_ev.meta["bytes"],
            "packet_count": packet_count,
            "iface": iface,
            "filter": filter_text,
            "duration_sec": duration,
            "device": device,
            "command": command,
            "capture_exit_code": exec_result.exit_code,
            "evidence": [ev.meta["rel_path"] for ev in evidence],
        }
        count_text = f"{packet_count} 个报文" if packet_count is not None else "报文数未能解析"
        return CapabilityResult(
            ok=True,
            summary=f"在 {iface} 抓包 {duration}s，{count_text}，pcap 已存为证据",
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )


register(NetExecCap())
register(NetShowCap())
register(NetCaptureCap())
