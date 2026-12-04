"""部署能力：``deploy.run``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.10（部署 0 次重试）、§8.3。

为什么部署失败 ``retryable=False``：
  §1.10 的重试矩阵给编译留了重试，但部署是 0 次。原因是风险不对称——
  编译重试最坏是多花几分钟 CPU；部署重试最坏是对一台真机重复刷镜像/重启协议进程，
  可能把设备留在半刷状态。所以失败一律交回人工，由人判断设备当前状态。

为什么部署完必须跑 verify_cmd：
  「scp 成功」只证明文件拷过去了，不证明设备在跑新版本。§8.3 因此要求
  ``verify_cmd`` + 版本比对：只有从设备自己读回来的版本字符串对得上，
  才算部署成功。没有 verify_cmd 的部署不被认为是成功的部署。
"""

from __future__ import annotations

import json
import re
import shlex
import time
from typing import Any, Callable

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from ..envfile import env_int
from ..remotepaths import prepare as prepare_remote_dir
from ..remotepaths import remote_dir as remote_dir_of
from ._exec import ExecResult, ShellRunner, node_timeout_sec
from .registry import BaseCapability, register

__all__ = ["DeployRunCapability"]

DEFAULT_TIMEOUT_SEC = 1800

#: 支持的部署方式。§8.3 原文：tftp|scp|usb。
#: ``manual`` 来自 schemas/bug_fix_input.json 的 deploy_method 枚举——那种情况下
#: 平台不执行任何命令，只把节点停在「需要人工部署」，并显式报失败（见 run()）。
_METHODS = ("scp", "tftp", "usb", "local", "pull", "manual")

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py）。
_EXIT_WORKDIR_MISSING = 97

#: 刷机命令提交后，等多久再探一次 ssh。默认 5 分钟。
#:
#: 实测（dut3 / PicOS 9.8.7 / S5860 / armv7l）：`sudo upgrade <bin>` 在 ssh 会话里
#: 会立刻断开——`upgrade_by_inband_serial` 把真升级丢到后台，前台留 `sleep 1800`，
#: 而设备约 1 秒后就 `reboot -f`。设备约 3 分钟回来，5 分钟这个间隔是「已经回来
#: 且启动已经稳了」，不会把还在启动的设备探成「没回来」。
DEFAULT_RECONNECT_WAIT_SEC = 300

#: 最多探几次。6 次 × 5 分钟 = 30 分钟上限。
#:
#: 依据：arm 平台刷 60MB 镜像通常 5–10 分钟，30 分钟留了 3 倍余量；再久基本是
#: 刷失败了（或卡在启动），继续等只是把反馈拖长——而 deploy 的下游是人。
DEFAULT_RECONNECT_ATTEMPTS = 6

#: `upgrade_cmd` 默认是否改写为「后台提交」形式。默认开。
#:
#: 为什么必须后台化：厂商的 `/usr/sbin/upgrade` 在 ssh 会话里会走
#: `upgrade_by_inband_serial()`，把真刷机丢进 `nohup ... &` 之后**自己在
#: 前台 `sleep 1800`**（源码注释「wait reboot, avoid entering shell during ZTP
#: update process」，设备上 `upgrade-functions:463`）。而 deploy 节点
#: `timeout_sec` 恰好也是 1800 —— 同步等一条要睡满 1800 秒的命令，结局是
#: 卡在边界上被判 `UPGRADE_FAILED`，而设备其实正在重启。
#:
#: 后台化之后 behavior 与「设备立刻断开」那种情形完全一致：命令立即返回，
#: 平台按 `reconnect_wait_sec` 间隔探测 ssh 回来，再回读版本。两种厂商行为
#: 都能过，不需要平台去猜。见 ISSUE-UPGRADE-FOREGROUND-SLEEP-1。
DEFAULT_UPGRADE_DETACH = True

#: 后台化时追加的标记。平台据此确认「这条命令确实被 shell 接下了」。
_UPGRADE_DETACH_MARK = "__bugfix_upgrade_started__"

#: 后台化用的包装。原文照抄用户的 `upgrade_cmd`，只在外层加 nohup/重定向。
#:
#: `</dev/null` 必不可少：后台进程若继承 ssh 的 stdin，sshd 会一直等着它
#: 关闭管道，`ssh` 会话不返回——那就等于没后台化。
#: `setsid` 让刷机进程脱离当前会话，sshd 断开时不会连带把它 SIGHUP 掉。
#:
#: 日志落在**登录用户家目录**（`BUGFIX_REMOTE_DIR`，默认 `$HOME/bugfix-logs`），
#: 不从 `/tmp` 走：这是共享实验服，`/tmp` 是所有人的垃圾堆。见
#: ``bugfix/remotepaths.py``。`{log_dir}` 是已回传的绝对路径，可以安全地被
#: 双引号包住——不能放含 `$HOME` 的写法，重定向里的引号会抑制展开。
_UPGRADE_LOG_NAME = "bugfix-upgrade.log"

_UPGRADE_DETACH_TEMPLATE = (
    "setsid nohup bash -c {quoted} </dev/null >{log_path} 2>&1 & "
    "echo " + _UPGRADE_DETACH_MARK
)

#: ``show version`` 里版本行的标签。arm/x86 的 PicOS 都打这一行：
#:
#:   Software Version : 9.8.7-fixbug-18897-EC1/bdc7bfe9b1
#:
#: 有标签时**只认标签后面的那个串**：这一行才是「设备在跑哪个镜像」的权威值。
#: 早先的实现是拿期望值在整个输出里做子串查找，于是一个写成 ``9.8.7`` 的期望值
#: 既匹配 ``9.8.7-...-EC1`` 也匹配 ``9.8.7-...-EC2``——刷错了平台的包照样判
#: 部署成功（ISSUE-DEPLOY-EXPECT-VERSION-1）。
_VERSION_LABEL_RE = re.compile(r"Software\s+Version\s*[:=]\s*(\S+)", re.IGNORECASE)

#: 没有版本标签时的兜底：形如 ``4.6.1`` / ``9.8.7-main-abc`` 的版本串。
#:
#: 只在整份输出都没有 ``Software Version`` 标签时才用（有些平台的 ``show version``
#: 首行是 ``PicOS 4.6.1 build 20260101``）。有标签却去猜别的数字，等于把判定建立
#: 在不知来源的串上。
_VERSION_TOKEN_RE = re.compile(
    r"\b\d+\.\d+(?:\.\d+)?(?:[-/][0-9A-Za-z][0-9A-Za-z._-]*)*"
)

#: 版本串的段分隔符：``9.8.7-fixbug-18897-EC1/bdc7bfe9b1`` → 7 段。
#:
#: 按段比而不是按字符比，是为了让「产品码不同」这件事可判定：``-EC1`` 与 ``-EC2``
#: 差 1 个字符，子串判定会把 ``9.8.7-fixbug-18897-EC1`` 判成匹配
#: ``9.8.7-fixbug-18897-EC2/...`` 吗？不会——但反过来，期望值写成 ``EC1`` 时
#: 子串判定会匹配 ``EC12``。分段的代价只是多一点代码，收益是「半截版本号」也能
#: 明确说出匹配到什么程度。
_VERSION_SEGMENT_RE = re.compile(r"[.\-/]")


def _version_candidates(text: str) -> list[str]:
    """从 ``show version`` 输出里取出可比较的版本串，按可信度排序。"""
    labeled = [
        m.group(1).strip() for m in _VERSION_LABEL_RE.finditer(text or "") if m.group(1)
    ]
    if labeled:
        return labeled
    return [m.group(0) for m in _VERSION_TOKEN_RE.finditer(text or "") if m.group(0)]


def _version_segments(token: str) -> list[str]:
    """把版本串切成段（小写化：``EC1`` 与 ``ec1`` 是同一个产品码）。"""
    return [part for part in _VERSION_SEGMENT_RE.split((token or "").lower()) if part]


#: 只写 commit 的期望值必须长得像 git 缩写：全十六进制、7 位以上。
#:
#: 只在「包含」这一档用。包含匹配本质上不可靠——期望值 ``8.7`` 在
#: ``9.8.7-fixbug-...`` 里也「包含」得进去，那样刷错大版本照样判通过。放宽到
#: 只有 commit 这种高熵串才允许包含匹配，就把这条路封掉，同时保住「我只记得
#: 那个 commit」这个真实用法。
_COMMIT_SEGMENT_RE = re.compile(r"[0-9a-f]{7,}")


def _version_match(expect: str, candidate: str) -> str:
    """判断期望值与候选版本的关系，返回 ``exact`` / ``prefix`` / ``contained`` / ``""``。

    为什么要分三档而不是布尔值：期望值写成 ``9.8.7`` 时它确实匹配
    ``9.8.7-fixbug-18897-EC1/bdc7bfe9b1``，但**没有验证到产品码和 commit**——
    这正是「刷错平台的包仍算部署成功」的入口。分档之后调用方能如实告诉人
    「只核到了版本号」，而不是让人以为整串都比对过。

    三段语义：
      ``exact``     段数相同且逐段相等——这才是「跑的就是这个镜像」。
      ``prefix``    候选以期望值开头但更长——版本号核到了，产品码/commit 没核。
      ``contained`` 期望值是个 commit 缩写且出现在候选里——核到了 commit。

    ``contained`` 刻意只对 commit 开放。按段包含会把 ``8.7`` 判进 ``9.8.7``，
    那时「部署成功」的含义就退化成旧的子串匹配了。
    """
    want = _version_segments(expect)
    got = _version_segments(candidate)
    if not want or not got or len(want) > len(got):
        return ""
    if got[: len(want)] == want:
        return "exact" if len(want) == len(got) else "prefix"
    if len(want) == 1 and _COMMIT_SEGMENT_RE.fullmatch(want[0]) and want[0] in got:
        return "contained"
    return ""


#: 探测 ssh 是否恢复用的命令。
#:
#: 必须极轻：设备刚启动时 CPU 很紧，用 `show version` 这类要拉起 CLI 的命令会把
#: 「设备还在启动」误判成「设备没回来」，白白耗掉一次探测机会。
RECONNECT_PROBE_CMD = "echo __bugfix_ready__"

#: 刷机命令的失败信息里出现这些片段，说明是「设备重启把连接掐了」而非命令报错。
#:
#: 这是刷机的**预期症状**：真刷机一定会断连。把它当失败就等于刷机永远失败。
_DISCONNECT_PATTERNS = (
    "connection reset",
    "connection to unknown port",
    "broken pipe",
    "client_loop",
    "connection refused",
    "connection closed by remote host",
    "banner exchange",
    "kex_exchange_identification",
    "connection timed out",
)


def _sleep(
    seconds: float, override: Callable[[float], None] | None = None
) -> None:
    """等待。测试用 ``params["__sleep__"]`` 注入，生产走 ``time.sleep``。

    单独抽出来是因为「等 5 分钟 × 最多 6 次」在用例里必须变成「记下想等多久」，
    否则一条刷机用例要跑 30 分钟，没人会去跑它。
    """
    if override is not None:
        override(seconds)
        return
    if seconds > 0:
        time.sleep(seconds)


def _looks_like_disconnect(result: ExecResult) -> bool:
    """这次失败是不是「设备重启把连接掐了」。

    同时看 stdout 与 stderr：Windows 上的 OpenSSH 有时把
    ``client_loop: send disconnect: Connection reset`` 打在 stderr，也见过打在
    stdout 的情形（`bash -c` 包装把两层输出混在一起之后）。
    """
    if result.exit_code == 0:
        return False
    text = f"{result.stderr or ''}\n{result.stdout or ''}".lower()
    return any(pattern in text for pattern in _DISCONNECT_PATTERNS)


def _probe_ok(result: ExecResult) -> bool:
    """探测命令是否真的在设备上跑完了。

    只认「退出码 0 且回显里有标记」：设备刚启动时 sshd 可能已经接受连接，但
    shell 还没准备好，命令会以空输出 + 非零退出收场——那不算恢复。

    **这只是「传输层」的判据，不证明业务层可用。** PICOS 的 `echo` 早就通了，
    而 `cli` 还要等 rtrmgr 加载完配置才肯接活儿（实测刷完机到 `show version`
    能答要 4 分钟，期间报 `Rtrmgr is not ready` / `rtrmgr is loading
    configuration`）。所以本函数判的是「可以开始问业务问题了」，不是
    「业务问题已经有答案了」——真正的就绪由 `_await_verify_ready()` 判。
    依据：ISSUE-DEPLOY-RTRMGR-1（真刷机 dut3 实测）。
    """
    return result.exit_code == 0 and "__bugfix_ready__" in (result.stdout or "")


#: 设备 shell 通了但业务层还没起来时的典型回显（小写比较）。
_RECONNECT_PENDING_PATTERNS = (
    "rtrmgr is not ready",
    "rtrmgr is loading",
    "failed to register with router manager",
    "shell can't login now",
    "cannot login now",
    "the picos cli can only be launched",
    "connection refused",
    "connection reset",
    "connection closed",
    "connection timed out",
    "operation timed out",
    "no route to host",
    "network is unreachable",
    "not ready",
)


def _verify_pending(result: ExecResult) -> bool:
    """verify_cmd 这次是「设备还在起」还是「真失败」。True 表示值得再等一轮。"""
    if result.exit_code == 0:
        return False
    text = f"{result.stderr or ''}\n{result.stdout or ''}".strip()
    if not text:
        return True
    low = text.lower()
    return any(pat in low for pat in _RECONNECT_PENDING_PATTERNS)


def _resolve_wait_sec(params: dict[str, Any]) -> int:
    raw = params.get("reconnect_wait_sec")
    if raw in (None, ""):
        return DEFAULT_RECONNECT_WAIT_SEC
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_RECONNECT_WAIT_SEC
    return value if value >= 0 else DEFAULT_RECONNECT_WAIT_SEC


def _resolve_attempts(params: dict[str, Any]) -> int:
    raw = params.get("reconnect_attempts")
    if raw in (None, ""):
        return DEFAULT_RECONNECT_ATTEMPTS
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_RECONNECT_ATTEMPTS
    return value if value > 0 else DEFAULT_RECONNECT_ATTEMPTS


def _as_bool(raw: Any, default: bool) -> bool:
    """把参数里的真假值归一。空值走默认，认不出的字符串也走默认。"""
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _detach_upgrade(command: str, *, log_path: str) -> str:
    """把刷机命令包成「立刻返回、真活干在后台」的形式。

    见 ``DEFAULT_UPGRADE_DETACH`` 的注释：厂商 `upgrade` 可能在前台睡 1800 秒，
    而 deploy 节点超时也是 1800 秒。包一层之后上层拿到的永远是「已提交」。

    ``log_path`` 必须是**绝对路径**：它被塞进 shell 重定向，任何引号都会抑制
    ``$HOME`` 之类的展开。调用方先用 :func:`bugfix.remotepaths.prepare` 拿到
    展开后的目录再拼过来。
    """
    return _UPGRADE_DETACH_TEMPLATE.format(
        quoted=shlex.quote(command), log_path=shlex.quote(log_path)
    )


def _upgrade_was_accepted(result: ExecResult, *, detached: bool) -> bool:
    """刷机命令是否**已被设备接受**（不代表升级成功）。

    三种都算接受：
      1. 连接断开（设备重启把 ssh 掐了，这是预期症状）；
      2. 干净退出（同步刷机的平台，或后台化包装跑完了）；
      3. 后台化时回显了提交标记。

    为什么断连不看标记：设备重启时连接先断，包装末尾那句 ``echo <mark>``
    根本没机会执行——用「断连但没标记」判失败，等于把所有真刷机判成失败。
    所以断连优先放行，标记只用来区分「exit 0 到底是后台提交成功，还是
    命令根本没跑起来」。
    """
    if _looks_like_disconnect(result):
        return True
    if result.exit_code != 0:
        return False
    if not detached:
        return True
    return _UPGRADE_DETACH_MARK in (result.stdout or "")


class _NoTarget(RuntimeError):
    """既没有注入 runner，也没有 target——无法执行外部命令。"""


def _resolve_runner(
    ctx: CapabilityContext, params: dict[str, Any], default_timeout: int
) -> ShellRunner:
    injected = params.get("__runner__")
    if injected is not None:
        return injected  # type: ignore[return-value]
    target = ctx.context.get("target")
    if target is None:
        raise _NoTarget()
    return ShellRunner(target, default_timeout=default_timeout)


def _resolve_verify_runner(
    ctx: CapabilityContext, params: dict[str, Any], fallback: Any, default_timeout: int
) -> tuple[Any, str | None]:
    """取「在设备上执行 verify_cmd」的那条通道。返回 ``(runner, 说明)``。

    背景见 ISSUE-DEPLOY-VERIFY-TARGET-1：``scp``/``curl`` 必须从控制机发起
    （产物在编译机上，控制机才有到设备的通路），而 ``verify_cmd``（如
    ``show version``）必须由设备自己回答。这两条命令跑在两台不同的机器上，
    但旧实现把它们都交给同一个 runner——于是 ``show version`` 被发到控制机的
    bash 上执行，结果要嘛 ``command not found``，要嘛（更糟）控制机上碰巧有
    同名命令、返回一个看起来正常却与设备无关的输出，再被当成「部署后版本校验
    通过」。

    优先级：``__verify_runner__``（引擎按 ``params.verify_target`` 注入）→
    回落 ``fallback``（= 部署通道本身，保持旧行为并显式在说明里点出来）。
    """
    injected = params.get("__verify_runner__")
    if injected is not None:
        return injected, None
    return fallback, (
        "没有独立的 verify_target，verify_cmd 将走部署通道（"
        f"{getattr(getattr(fallback, 'target', None), 'key', '?')}）执行；"
        "若该通道不是设备自身，回读到的版本与设备实际版本无关"
    )


def _resolve_timeout(params: dict[str, Any], default: int | None = None) -> int:
    if default is None:
        default = node_timeout_sec(
            params, env_int("BUGFIX_DEPLOY_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
        )
    raw = params.get("timeout_sec")
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def budget_conflict(
    timeout: int, wait_sec: int, attempts: int, *, margin: float = 1.2
) -> dict[str, Any]:
    """探测窗口与节点超时是否相容；不相容时返回说明，相容返回 ``{}``。

    只报警不改行为：把窗口压进预算等于替人决定「等多久算够」，设备重启时间随
    镜像/型号变，猜错了就是「明明会回来却判失败」（ISSUE-BUILD-NODE-BUDGET-1 ②）。
    """
    window = max(0, int(wait_sec)) * max(0, int(attempts))
    if window <= 0 or timeout <= 0:
        return {}
    if window < timeout / margin:
        return {}
    return {
        "reason": "RECONNECT_WINDOW_EXCEEDS_BUDGET",
        "timeout_sec": timeout,
        "reconnect_wait_sec": int(wait_sec),
        "reconnect_attempts": int(attempts),
        "reconnect_window_sec": window,
        "message": (
            f"重连探测窗口 {int(wait_sec)}s × {int(attempts)} 次 = {window}s，"
            f"已接近/超过节点超时 timeout_sec={timeout}s。"
            "刷机命令返回后必然在探测阶段被节点超时打断，"
            "落成 UPGRADE_FAILED / DEVICE_NOT_BACK，与真实原因不符"
            "（ISSUE-BUILD-NODE-BUDGET-1）。请把 reconnect_wait_sec × "
            "reconnect_attempts 压到 timeout_sec 的 80% 以内，或调大 timeout_sec"
        ),
    }


def _first_source(params: dict[str, Any]) -> str | None:
    """从 build 节点的 artifacts 里取要部署的产物路径。

    build 输出的 artifacts 是 ``[{path,size,sha256}, ...]``（见 build.py）。
    这里按出现顺序取第一个真实文件路径；也接受直接把路径字符串传进来。
    """
    for key in ("source", "artifact_path", "image"):
        raw = params.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()

    raw_art = params.get("artifact")
    if raw_art is None:
        raw_art = params.get("artifacts")
    if isinstance(raw_art, str) and raw_art.strip():
        return raw_art.strip()
    if isinstance(raw_art, (list, tuple)):
        for item in raw_art:
            if isinstance(item, dict):
                path = item.get("path")
                if isinstance(path, str) and path.strip():
                    return path.strip()
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _build_command(params: dict[str, Any], method: str, source: str) -> tuple[str | None, str]:
    """按部署方式拼出命令。返回 (command, 说明)。

    命令里的每段都可被 params 覆盖——能力不硬编码环境（TEAM_SPEC §3 规则 4）。
    ``command`` 给了就直接用，完全跳过拼接，给特殊设备留出口。
    """
    explicit = params.get("command")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip(), "使用 params.command（调用方自定义部署命令）"

    dest = str(params.get("dest") or params.get("remote_path") or "").strip()
    host = str(params.get("device_host") or params.get("host") or "").strip()
    user = str(params.get("device_user") or params.get("user") or "").strip()

    if method == "scp":
        if not host:
            return None, "scp 部署需要 params.device_host（或 params.host）"
        if not dest:
            return None, "scp 部署需要 params.dest（设备上的目标路径）"
        target = f"{user}@{host}:{dest}" if user else f"{host}:{dest}"
        opts = "-o BatchMode=yes -o StrictHostKeyChecking=no"
        port = params.get("device_port") or params.get("port")
        if port:
            opts += f" -P {int(port)}"
        return f"scp {opts} {shlex.quote(source)} {shlex.quote(target)}", "scp 拷贝到设备"

    if method == "tftp":
        if not host:
            return None, "tftp 部署需要 params.device_host（TFTP 服务器地址）"
        remote_name = str(params.get("dest") or params.get("remote_path") or "").strip("/")
        url = f"tftp://{host}/{remote_name}" if remote_name else f"tftp://{host}/"
        # curl 的 tftp 上传比手写 tftp 客户端更可控（超时/退出码明确）
        return (
            f"curl -sS --fail --tftp-blksize 512 -T {shlex.quote(source)} {shlex.quote(url)}",
            "tftp 上传到设备",
        )

    if method == "usb":
        if not dest:
            return None, "usb 部署需要 params.dest（U 盘挂载点或目标目录）"
        return f"cp -f {shlex.quote(source)} {shlex.quote(dest)}", "拷贝到 U 盘挂载点"

    if method == "local":
        if not dest:
            return None, "local 部署需要 params.dest（本地目标路径）"
        return f"cp -f {shlex.quote(source)} {shlex.quote(dest)}", "本地拷贝"

    if method == "pull":
        # 命令跑在设备上，源站是编译机。见 ISSUE-DEPLOY-PULL-1。
        url = str(params.get("source_url") or params.get("url") or "").strip()
        if not url:
            return None, (
                "pull 部署需要 params.source_url（设备能访问到的下载地址，"
                "如 sftp://user@build-host/home/user/pkgs/PicOS.bin）"
            )
        if not dest:
            return None, "pull 部署需要 params.dest（设备上的落地路径，如 /data/PicOS.bin）"
        extra = str(params.get("pull_curl_opts") or "").strip()
        opts = "-sS -fL" + (" " + extra if extra else "")
        return (
            f"curl {opts} -o {shlex.quote(dest)} {shlex.quote(url)}",
            f"设备从 {url} 自行下载到 {dest}",
        )

    if method == "manual":
        # 手工部署：平台不执行命令。走到这里说明没人给 command，
        # 属于「配置上声明了要人工，但流程却指望能力把事做完」——
        # 明确报错，而不是伪造一次成功。
        return None, (
            "method=manual 表示该设备必须人工刷机；平台不执行部署命令。"
            "请在人工完成部署后，用 params.command + params.verify_cmd 重新驱动本节点，"
            "或直接带 verify_cmd 走校验"
        )

    return None, f"未知部署方式 {method!r}，支持 {', '.join(_METHODS)}"


class DeployRunCapability(BaseCapability):
    """``deploy.run``：把构建产物部署到设备，并用 verify_cmd 回读版本。

    in:
        device        str  设备标识（必填，进报告与证据）
        artifact      list|str  build 输出的产物（取第一个为部署源）
        source        str  直接指定部署源文件路径（覆盖 artifact）
        method        str  scp|tftp|usb|local（默认 scp）
        device_host / device_user / device_port / dest  连接与目标路径
        command       str  完全自定义部署命令（最高优先级）
        verify_cmd    str  部署后回读版本的命令（必填，否则判定为无法确认）
        expect_version str 期望版本子串；给出则必须出现在 verify 输出里
        timeout_sec   int  单步超时（默认 1800）
        upgrade_cmd   str  真刷机命令（如 ``sudo upgrade /data/PicOS.bin``）；
                           给出则部署完先刷机、等设备重启回来，再回读版本
        reconnect_wait_sec int 刷机后每隔多久探一次 ssh（默认 300）
        reconnect_attempts int 最多探几次（默认 6）
        reconnect_probe_cmd str 探测命令（默认 ``echo __bugfix_ready__``）

    out:
        status            "success" | "failed"
        device            str
        deployed_version  str  从 verify_cmd 输出里提取的版本行
        expected_version  str | None
        verify_output     str
        verify_exit_code  int
        log_artifact_id   str
        log_sha256        str
        deploy_command    str
        duration_sec      float
        method            str
        upgrade_command   str | None     本次执行的刷机命令（没给就是 None）
        upgrade_submitted bool           刷机命令是否已被接受（不代表升级成功）
        reconnect_attempts_used int      实际用掉几次探测
        reconnect_wait_sec int           每次探测前的等待秒数
        reconnect_waited_sec float       累计等待秒数
        reconnected       bool | None    设备是否重新连上（没刷机就是 None）
    """

    name = "deploy.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        device = str(params.get("device") or "").strip()
        if not device:
            return CapabilityResult.failure(
                "MISSING_DEVICE", "deploy.run 需要 params.device（设备标识）", retryable=False
            )

        method = str(params.get("method") or "scp").strip().lower()
        if method not in _METHODS:
            return CapabilityResult.failure(
                "UNSUPPORTED_METHOD",
                f"不支持的部署方式 {method!r}；支持 {', '.join(_METHODS)}",
                retryable=False,
            )

        source = _first_source(params)
        command, note = _build_command(params, method, source or "")
        if command is None:
            return CapabilityResult.failure(
                "MISSING_DEPLOY_PARAM",
                f"{note}；部署参数必须由节点参数提供，不能在能力里硬编码",
                retryable=False,
                device=device,
                method=method,
            )
        # pull 方式不用本地产物：包在源站上，设备自己去拉。其余方式都要产物路径。
        if source is None and method != "pull" and "params.command" not in note:
            return CapabilityResult.failure(
                "MISSING_ARTIFACT",
                "deploy.run 没有可部署的产物：请传入 build 节点的 artifacts 或 params.source",
                retryable=False,
                device=device,
            )

        timeout = _resolve_timeout(params)
        # ISSUE-BUILD-NODE-BUDGET-1 ②：探测窗口超过节点超时就在开头喊一声，
        # 别等 30 分钟之后落一句「设备没回来」让人去查设备。
        budget = budget_conflict(
            timeout, _resolve_wait_sec(params), _resolve_attempts(params)
        )
        if budget:
            ctx.log_warn(f"[deploy] {budget['message']}")
        workdir = params.get("workdir") or ctx.workdir
        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        # verify_cmd 走另一条通道（见 ISSUE-DEPLOY-VERIFY-TARGET-1）
        verify_runner, verify_note = _resolve_verify_runner(ctx, params, runner, timeout)
        if verify_note:
            ctx.log_warn(f"[deploy] {verify_note}")

        # pull 方式的部署命令本身也要在**设备**上跑：`curl` 是设备发的，
        # 控制机上跑等于去拉给自己。这里显式换通道，并且要求必须有设备通道
        # ——没有就报错，而不是悄悄在控制机上执行一条「看起来成功」的命令
        # （ISSUE-DEPLOY-PULL-1）。
        if method == "pull":
            if verify_runner is runner:
                return CapabilityResult.failure(
                    "MISSING_DEVICE_CHANNEL",
                    "pull 部署要求节点声明 verify_target（设备通道）：下载命令必须"
                    "由设备自己执行，否则只是把文件拉到了控制机。",
                    retryable=False,
                    device=device,
                    method=method,
                )
            deploy_runner = verify_runner
        else:
            deploy_runner = runner

        logs: list[str] = [f"# deploy.run device={device} method={method}", f"# {note}"]
        if verify_note:
            logs.append(f"# 注意：{verify_note}")

        # ---- 1) 执行部署
        ctx.log_info(f"[deploy] $ {command}")
        # pull 不带 workdir：那条命令在设备上跑，workdir 属于部署通道（控制机），
        # 带过去会撞 exit 97（同 verify_cmd 的理由）。
        dep_workdir = None if method == "pull" else (str(workdir) if workdir else None)
        try:
            dep = deploy_runner.run(command, timeout=timeout, workdir=dep_workdir)
        except FileNotFoundError as exc:
            return CapabilityResult.failure(
                "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
            )
        logs.append(f"$ {command}")
        logs.append(dep.combined().strip())
        logs.append(f"[deploy exit {dep.exit_code}]")

        if dep.exit_code == _EXIT_WORKDIR_MISSING:
            return CapabilityResult.failure(
                "WORKDIR_MISSING",
                f"部署工作目录不存在: {workdir}",
                retryable=False,
                device=device,
            )
        if not dep.ok:
            # §1.10：部署 0 次重试，直接交人工。
            log_ev = self._save_log(ctx, logs, device, "failed", dep.exit_code)
            return CapabilityResult.failure(
                "DEPLOY_FAILED",
                f"部署到 {device} 失败（exit={dep.exit_code}）：{dep.tail(3000)}",
                retryable=False,
                exit_code=dep.exit_code,
                status="failed",
                device=device,
                deployed_version="",
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
                duration_sec=round(dep.duration_ms / 1000.0, 3),
            )

        # ---- 2) 真刷机（可选）：提交 → 等设备重启回来 → 再回读
        #
        # 为什么必须和 verify 分成两段：刷机会让设备重启，连接立刻断开。
        # 把 verify_cmd 紧跟在刷机命令后面，读到的只能是断连错误——那样刷机
        # 永远判失败。所以刷机是「提交」，不是「完成」；完成由「ssh 回来 +
        # 版本对上」两件事共同定义（详见 docs/HARNESS_INTEGRATION.md 刷机一节）。
        upgrade_cmd = params.get("upgrade_cmd")
        upgrade_cmd_s = (
            str(upgrade_cmd).strip()
            if isinstance(upgrade_cmd, str) and upgrade_cmd.strip()
            else None
        )
        upgrade_submitted: bool | None = None
        #: 设备侧后台日志的绝对路径（空串表示没有刷机或没走后台化）。
        upgrade_log_path = ""
        reconnect_attempts_used = 0
        reconnect_wait_sec = _resolve_wait_sec(params)
        reconnect_waited_sec = 0.0
        reconnected: bool | None = None
        sleep_override = params.get("__sleep__")

        if upgrade_cmd_s:
            # 默认后台化：厂商 upgrade 会前台 sleep 1800，正面撞 deploy 节点超时。
            # 见 DEFAULT_UPGRADE_DETACH 与 ISSUE-UPGRADE-FOREGROUND-SLEEP-1。
            detached = _as_bool(params.get("upgrade_detach"), DEFAULT_UPGRADE_DETACH)
            if detached:
                # 日志落家目录（不是 /tmp）。这里必须先把目录**建好并拿到绝对
                # 路径**：重定向里带 $HOME 的写法会被引号抑制展开，落到一个
                # 名字就叫 $HOME 的目录。没有落点就不提交——刷机跑起来了却没有
                # 日志，等于下一次出问题只能靠猜。
                upgrade_dir, dir_error = prepare_remote_dir(deploy_runner)
                if dir_error:
                    log_ev = self._save_log(ctx, logs + [dir_error], device, "preupgrade", None)
                    return CapabilityResult.failure(
                        "UPGRADE_LOG_UNAVAILABLE",
                        f"{dir_error}；刷机没有日志落点，不提交",
                        retryable=False,
                        status="preupgrade_failed",
                        device=device,
                        log_artifact_id=log_ev.meta["rel_path"],
                        log_sha256=log_ev.meta["sha256"],
                        remote_dir=remote_dir_of(),
                    )
                upgrade_log_path = f"{upgrade_dir}/{_UPGRADE_LOG_NAME}"
            executed = (
                _detach_upgrade(upgrade_cmd_s, log_path=upgrade_log_path)
                if detached
                else upgrade_cmd_s
            )
            ctx.log_info(f"[deploy] $ {upgrade_cmd_s}" + ("（后台化提交）" if detached else ""))
            if upgrade_log_path:
                logs.append(f"# 设备侧日志：{upgrade_log_path}")
            # 不带 workdir：这条命令在设备上跑，workdir 属于部署通道。
            try:
                up = deploy_runner.run(executed, timeout=timeout)
            except FileNotFoundError as exc:
                return CapabilityResult.failure(
                    "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
                )
            logs.append(f"$ {upgrade_cmd_s}")
            if detached:
                logs.append(f"# 已后台化执行：{executed}")
            logs.append(up.combined().strip())
            logs.append(f"[upgrade exit {up.exit_code}]")

            if _upgrade_was_accepted(up, detached=detached):
                upgrade_submitted = True
                if up.exit_code == 0 and not detached:
                    logs.append("# 刷机命令干净退出（该平台同步刷机）")
                elif _looks_like_disconnect(up):
                    # 预期症状：设备重启把连接掐了。不是失败。
                    logs.append("# 刷机命令以「连接断开」结束，这是设备重启的预期症状")
                else:
                    logs.append(
                        f"# 后台提交已确认（回显 {_UPGRADE_DETACH_MARK}），"
                        "真升级在设备后台进行"
                    )
            else:
                log_ev = self._save_log(ctx, logs, device, "upgrade_failed", up.exit_code)
                return CapabilityResult.failure(
                    "UPGRADE_FAILED",
                    f"刷机命令在 {device} 上失败（exit={up.exit_code}）："
                    f"{up.tail(3000)}",
                    retryable=False,
                    status="upgrade_failed",
                    device=device,
                    upgrade_command=upgrade_cmd_s,
                    upgrade_exit_code=up.exit_code,
                    log_artifact_id=log_ev.meta["rel_path"],
                    log_sha256=log_ev.meta["sha256"],
                    deploy_command=command,
                    method=method,
                )

            # ---- 2b) 定时探测 ssh 是否回来：每 reconnect_wait_sec 一次，最多 N 次
            probe_cmd = str(
                params.get("reconnect_probe_cmd") or RECONNECT_PROBE_CMD
            ).strip()
            attempts = _resolve_attempts(params)
            for index in range(1, attempts + 1):
                ctx.log_info(
                    f"[deploy] 等待 {reconnect_wait_sec}s 后探测第 {index}/{attempts} 次"
                )
                _sleep(reconnect_wait_sec, sleep_override)
                reconnect_waited_sec += float(reconnect_wait_sec)
                reconnect_attempts_used = index
                try:
                    probe = verify_runner.run(probe_cmd, timeout=60)
                except FileNotFoundError as exc:
                    return CapabilityResult.failure(
                        "SHELL_UNAVAILABLE",
                        f"目标机无法启动 shell: {exc}",
                        retryable=False,
                    )
                logs.append(
                    f"$ (reconnect {index}/{attempts}) {probe_cmd}"
                    f" -> exit={probe.exit_code}"
                )
                if _probe_ok(probe):
                    reconnected = True
                    logs.append(f"# 设备在第 {index} 次探测时恢复")
                    break
                # 记录失败原因，便于人判断是「还没起完」还是「刷坏了」
                tail = (probe.stderr or probe.stdout or "").strip()
                if tail:
                    logs.append(f"#   {tail[:300]}")
            else:
                reconnected = False

            if not reconnected:
                log_ev = self._save_log(ctx, logs, device, "not_reconnected", 0)
                budget_note = f"；{budget['message']}" if budget else ""
                return CapabilityResult.failure(
                    "DEVICE_NOT_BACK",
                    f"刷机后 {attempts} 次探测（每次间隔 {reconnect_wait_sec}s，"
                    f"累计 {int(reconnect_waited_sec)}s）都没等到 {device} 的 ssh 恢复。"
                    f"设备可能仍在启动、刷机失败，或需要用串口介入{budget_note}",
                    retryable=False,
                    status="device_not_back",
                    device=device,
                    upgrade_command=upgrade_cmd_s,
                    reconnect_attempts_used=reconnect_attempts_used,
                    reconnect_wait_sec=reconnect_wait_sec,
                    reconnect_waited_sec=round(reconnect_waited_sec, 3),
                    budget_conflict=budget or None,
                    log_artifact_id=log_ev.meta["rel_path"],
                    log_sha256=log_ev.meta["sha256"],
                    deploy_command=command,
                    method=method,
                )

        # ---- 3) 部署后回读版本（没有这一步就不算部署成功）
        verify_cmd = params.get("verify_cmd")
        if not (isinstance(verify_cmd, str) and verify_cmd.strip()):
            log_ev = self._save_log(ctx, logs, device, "unverified", 0)
            return CapabilityResult.failure(
                "MISSING_VERIFY_CMD",
                "deploy.run 缺少 params.verify_cmd：不做部署后校验就无法确认设备"
                "真的在跑新版本（设计 §8.3），因此本次部署不能判为成功",
                retryable=False,
                status="unverified",
                device=device,
                deployed_version="",
                verify_output="",
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        ctx.log_info(f"[deploy] $ {verify_cmd}")
        # 不给 workdir：`workdir` 是**部署通道**的工作目录（ctx.workdir 来自部署
        # target），设备上没有这个目录，带过去会撞 ShellRunner 的 `exit 97`，
        # 让「校验命令本身没问题」被判成基础设施失败。
        #
        # ---- 3a) verify_cmd 本身也要等：shell 通了 != 业务层通了
        #
        # 实测（dut3 真刷机）：`echo __bugfix_ready__` 在第 1 次探测就通了，
        # 而 `cli -c 'show version'` 报 `Rtrmgr is not ready`，设备还要再起
        # 约 4 分钟才肯接活儿。只等 shell 的话，每次真刷机都必然「部署失败」，
        # 而失败原因是「设备在正常启动」，让人对着一个假故障找原因。
        # 依据：ISSUE-DEPLOY-RTRMGR-1。
        verify_attempts = _resolve_attempts(params)
        verify_attempts_used = 0
        while True:
            try:
                ver = verify_runner.run(
                    str(verify_cmd).strip(), timeout=min(timeout, 600)
                )
            except FileNotFoundError as exc:
                return CapabilityResult.failure(
                    "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
                )
            verify_attempts_used += 1
            if not _verify_pending(ver):
                break
            if verify_attempts_used >= verify_attempts:
                logs.append(
                    f"# 设备仍未就绪（已试 {verify_attempts_used} 次），"
                    f"按失败处理：{(ver.combined() or '').strip()[:300]}"
                )
                break
            logs.append(
                f"# 设备尚未就绪（第 {verify_attempts_used}/{verify_attempts} 次）："
                f"{(ver.combined() or '').strip()[:200]}，"
                f"{reconnect_wait_sec}s 后再试"
            )
            ctx.log_info(
                f"[deploy] 设备尚未就绪，{reconnect_wait_sec}s 后重试校验 "
                f"({verify_attempts_used}/{verify_attempts})"
            )
            _sleep(reconnect_wait_sec, sleep_override)
            reconnect_waited_sec += float(reconnect_wait_sec)

        verify_output = ver.combined().strip()
        logs.append(f"$ {verify_cmd}")
        logs.append(verify_output)
        logs.append(f"[verify exit {ver.exit_code}]")

        expect = params.get("expect_version") or params.get("deployed_version")
        expect_s = str(expect).strip() if expect not in (None, "") else None
        version_candidates = _version_candidates(verify_output)
        deployed_version = self._extract_version(verify_output, expect_s)
        version_match = ""
        version_value = ""
        if expect_s:
            for cand in version_candidates:
                kind = _version_match(expect_s, cand)
                if kind:
                    version_match, version_value = kind, cand
                    break

        if not ver.ok:
            log_ev = self._save_log(ctx, logs, device, "verify_failed", ver.exit_code)
            return CapabilityResult.failure(
                "DEPLOY_VERIFY_FAILED",
                f"部署后校验命令失败（exit={ver.exit_code}）：{verify_output[-3000:]}",
                retryable=False,
                exit_code=ver.exit_code,
                status="verify_failed",
                device=device,
                deployed_version=deployed_version,
                expected_version=expect_s,
                verify_output=verify_output,
                verify_exit_code=ver.exit_code,
                # 失败时也要报「等了几轮」：否则「设备起得慢，你只等 3 分钟」
                # 和「刷坏了」在报告里长得一模一样。
                verify_attempts_used=verify_attempts_used,
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        if expect_s and not version_match:
            log_ev = self._save_log(ctx, logs, device, "version_mismatch", 0)
            seen = "、".join(repr(c) for c in version_candidates[:3]) or "（没读到任何版本串）"
            return CapabilityResult.failure(
                "VERSION_MISMATCH",
                f"设备 {device} 回读的版本不是期望的 {expect_s!r}："
                f"读到 {seen}。完整输出：{verify_output[-2000:]}",
                retryable=False,
                status="version_mismatch",
                device=device,
                deployed_version=deployed_version,
                expected_version=expect_s,
                version_candidates=version_candidates[:5],
                version_match="",
                verify_output=verify_output,
                verify_exit_code=ver.exit_code,
                verify_attempts_used=verify_attempts_used,
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        # 只匹配到前缀 = 期望值没覆盖到产品码/commit，这时不算「刷对了镜像」。
        # 之所以不直接判失败：期望值本来就允许写版本号前缀（人常常只知道 9.8.7），
        # 但必须让人看见「这次只核到 9.8.7」。所以照常成功，同时把程度写进证据。
        if version_match in ("prefix", "contained"):
            logs.append(
                f"# 版本只匹配到 {version_match}：期望 {expect_s!r}，"
                f"设备实际 {version_value!r}（产品码/commit 未核到）"
            )
            ctx.log_warn(
                f"[deploy] 版本只匹配到 {version_match}：期望 {expect_s!r}，"
                f"设备实际 {version_value!r}"
            )

        log_ev = self._save_log(ctx, logs, device, "success", 0)
        outputs = {
            "status": "success",
            "device": device,
            "deployed_version": deployed_version,
            "expected_version": expect_s,
            "version_match": version_match,
            "version_value": version_value,  # 不能叫 *_token，会被脱敏成 ***
            "version_candidates": version_candidates[:5],
            "verify_output": verify_output,
            "verify_exit_code": ver.exit_code,
            "log_artifact_id": log_ev.meta["rel_path"],
            "log_sha256": log_ev.meta["sha256"],
            "deploy_command": command,
            "method": method,
            "source": source,
            "duration_sec": round(
                (dep.duration_ms + ver.duration_ms) / 1000.0 + reconnect_waited_sec, 3
            ),
            "upgrade_command": upgrade_cmd_s,
            # 设备侧日志落在登录用户家目录（不是 /tmp）。留给人工复查：
            # 刷机失败时真正的错误在设备上，不在工作流日志里。
            "upgrade_log_path": upgrade_log_path,
            "upgrade_submitted": upgrade_submitted,
            "reconnect_attempts_used": reconnect_attempts_used,
            # verify_cmd 单独计数：它等的是「业务层就绪」，比 ssh 恢复晚几分钟，
            # 两个数分开记才能区分「网络慢」和「设备起得慢」。
            "verify_attempts_used": verify_attempts_used,
            "reconnect_wait_sec": reconnect_wait_sec,
            "reconnect_waited_sec": round(reconnect_waited_sec, 3),
            "reconnected": reconnected,
        }
        summary = f"部署到 {device} 成功"
        if upgrade_submitted:
            summary += (
                f"，已刷机并在第 {reconnect_attempts_used} 次探测等到设备恢复"
            )
        if version_value:
            summary += f"，设备回读版本 {version_value}"
            if version_match != "exact":
                summary += f"（与期望只匹配到 {version_match}）"
        elif deployed_version:
            summary += f"，设备回读版本含 {deployed_version}"
        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[log_ev])

    # ---------------------------------------------------------------- helpers

    def _save_log(
        self,
        ctx: CapabilityContext,
        lines: list[str],
        device: str,
        status: str,
        exit_code: int | None,
    ):
        text = "\n".join(str(line) for line in lines) + "\n"
        return self.save_text(
            ctx,
            "deploy.log",
            text,
            EvidenceType.LOG,
            summary=f"部署日志（device={device}, status={status}）",
            meta={"device": device, "status": status, "exit_code": exit_code},
        )

    @staticmethod
    def _extract_version(verify_output: str, expect: str | None) -> str:
        """从 verify 输出里提取版本行。

        优先：包含期望版本的那一行（最贴近「部署上去的是哪个版本」）。
        其次：含 version / 版本 / image 关键字的第一行。
        都没有则返回空串——不猜、不编造。

        注意这里返回的是**整行原文**而不是剥出来的版本串：报告要把设备自己打的
        那行照抄给读者（含 commit），剥成 ``9.8.7`` 反而丢信息。要拿纯版本串
        用 ``_version_candidates()``。
        """
        lines = [ln.strip() for ln in verify_output.splitlines() if ln.strip()]
        if expect:
            for line in lines:
                if expect in line:
                    return line
        for line in lines:
            if _VERSION_LABEL_RE.search(line):
                return line
        lowered = ("version", "版本", "image", "firmware", "build")
        for line in lines:
            if any(k in line.lower() for k in lowered):
                return line
        return ""


register(DeployRunCapability())
