"""交换机配置器：在「不破坏复现现场」的前提下把配置命令下发到设备。

为什么单独建一个模块，而不是把写命令塞进 ``net.exec``
------------------------------------------------------
``net.py`` 的模块 docstring 写死了 net.exec 只读，依据是 V1 §14 的平台边界：
平台只交付待审查的修改，不代替人改环境。而「配置交换机」本质就是下发写命令，
两者的校验规则方向相反（那边是「不许改」，这边是「允许改但必须可审计」），
不可能共用同一段代码。硬塞进 net.exec 只会让那条只读边界名存实亡，所以写通道
单独放在这里，并用下面几道门禁把它关起来。

写操作在什么条件下才允许
------------------------
1. ``dry_run`` 默认 True：不显式写 ``dry_run: false`` 就只产出「将要执行的命令
   清单 + 变更前快照」，永不碰设备配置。默认值朝向安全一侧——忘了配参数的下场
   是「什么都没发生」，而不是「设备被改了」。
2. ``confirm`` 令牌：``dry_run: false`` 时还必须给 ``confirm``，且必须等于
   ``APPLY``，或本次计划的指纹 ``plan_digest`` 前 16 位。前者表达「人已授权」，
   后者表达「人看过这份计划」——命令改一个字符指纹就变，能挡住「审的不是跑的
   那一份」。
3. ``device`` 必填：引擎只在 ``params["device"]`` 存在时才抢设备独占锁
   （``engine.py:_acquire_device``），所以这里强制要求 device，缺了就拒绝——
   否则就是多个节点并发改同一台设备。锁由引擎持有并心跳续租，本模块**不重复
   实现锁**，两套锁只会互相打架（TEAM_SPEC 与本模块共享同一套 store API）。
4. 变更前后 ``show running-config`` 快照 + unified diff 落 artifact：没有前后
   快照的变更等于没有证据，「改了什么」必须可复查（TEAM_SPEC §3 规则 1）。
   连「后快照没采到」都算失败（``SNAPSHOT_FAILED``），因为那时我们无法举证
   设备变成了什么样子。

为什么失败即停、不回滚
----------------------
回滚本身也是写操作。在「某条命令超时、设备状态未知」的前提下再自动下发一批
回滚命令，可能把设备推到第三种状态，比停在中间更难收拾。所以这里的选择是：
失败即停、把已下发条数记进 ``applied_count``、把前后快照与 diff 全部落盘，
交给人判断下一步。危险方向上的重试也一律关掉（``retryable=False``）：自动重试
会把同一条配置下发两遍，而配置命令大多不是幂等的。

为什么 dry-run 不预测 diff
--------------------------
交换机命令的实际效果依赖当前配置状态（``set vlan 10`` 在 VLAN 已存在与不存在
时结果不同），本地无法模拟。所以 dry-run 只交付「命令清单 + 前置快照」，不承诺
预测结果——承诺不了的事就不写进 outputs，免得下游拿去当证据。

错误分类为什么拆这么细
----------------------
不可达、认证失败、命令被拒的处置动作完全不同：不可达该重试、认证失败该换凭据
（重试一万次也没用）、命令被拒是配置内容写错了（该改命令）。归到一个
``COMMAND_FAILED`` 里，排障的人就得自己从 stderr 里猜。

与 net.py 的关系
----------------
只读校验、runner 解析、超时解析这些**不涉及写**的通用件直接复用 ``net``（
``check_readonly_command`` / ``resolve_runner`` / ``resolve_timeout`` /
``looks_like_infra_failure``），避免两套只读白名单漂移。写通道的校验
（``check_writable_command``）只在本模块存在。

为什么又要加一个 PicOS 专用驱动（``switch.picos``）
--------------------------------------------------
``switch.configure`` 是「通用交换机」模型：一条命令一次 ``runner.run``，靠
``show running-config`` 的前后文本比对判断变化。它对 Cisco 式的 ``configure
terminal`` 会话模型勉强能用，对 PicOS 不行，因为 PicOS 的写操作**必须**落在
配置模式里（``set``/``delete``/``commit`` 只在 ``configure`` 之后有意义，
``run show`` 也要先进配置模式），而 ``ShellRunner`` 是一次性 ``subprocess.run``、
没有 PTY，拿不到「提示符变了没有」的反馈。所以这里把模式切换**写进脚本本身**
（进模式 → 命令 → ``exit discard`` 或 ``exit``），用脚本文本框住模式边界，再按
命令首词推断该进哪个模式。调用方因此只需要给命令字符串，不必记模式前缀。

模式判定猜错时的方向很关键：判成 ``native`` 只会在设备上得到「非法命令」，
判成 ``config`` 却可能让一条本该在 Linux 里跑的命令进入配置模式——前者是白跑，
后者是噪音，都不是「静默改配置」。所以白名单之外的命令一律兜底到 ``native``。

未 commit 的配置块用 ``exit discard`` 收尾，而不是 ``exit``：后者在 PicOS 上
会把未提交的改动留在缓冲区，形成「既没生效、也没丢弃」的第三种状态，下一个人
接手时要先猜这台设备处于什么状态。

登录语境不是常量：bash 还是 PicOS CLI
------------------------------------
早期版本假定「ssh 登录一定落在 Linux bash」，于是无条件拼 ``cli -c '...'``。
这个假定对真机 ``admin`` 成立（它的 shell 是 ``/bin/bash``），但对 shell 字段是
``/pica/bin/pica_sh`` 的账号（真机 ``guest``）**不成立**——那种账号登录后已经
在 PicOS 原生 CLI 里，再调 ``cli`` 只会得到 "cli: not found"，而失败的样子很像
「设备不认这条配置」，极难排查。

所以 ``switch.picos`` 有一个 ``login_shell`` 参数（``bash`` / ``cli``，默认
``bash``）：``cli`` 时不套启动器，配置块直接逐行喂给原生 CLI，Linux 块则**保留**
``start shell sh``（那时它是进 Linux 的唯一途径，与 bash 登录下必须剔掉的规则
正好相反）。判定「登录后在哪个语境」需要一次设备探测（``echo`` 可以当探针：
PicOS CLI 不认 ``echo``），所以这个判断交给调用方做一次，构建脚本的
``build_picos_script`` 保持纯函数、不联网。

配物理口之前为什么必须先确认口是 up 的
--------------------------------------
物理层没通时，「配了没生效」和「软件 bug」在现象上分不出来：链路 down 会导致
流量不通、协议不建立、计数不增长，全都长得像软件问题。等配置下发完再去分辨，
配置本身已经成了噪声源——排查的人要先把配置回退、再复现，成本全落在人身上。
所以在下发**涉及物理口**的写命令之前，先取一次 ``show interface brief``，只要
有一个目标口不是 up 就整批拒绝（``PORT_NOT_UP``，不可重试），一条配置都不发。
这是「在源头挡」，不是为了报告问题，而是为了不让问题被配置噪声掩盖。

边界刻意收紧，避免这道闸变成障碍：
- 只查**物理口**（``ge-/xe-/te-/ce-/et-/fa-/gi-<fpc>/<pic>/<port>``）。VLAN、
  聚合口（``ae``）、回环口（``lo``）没有物理链路状态，硬要求它们 up 只会制造
  假失败，反而促使人把闸关掉。
- 只查**写命令直接点名**的口。只读命令里带端口名不触发检查——看一眼不需要
  口是 up 的。
- 拿不到端口状态（命令失败、没有 CLI 回显、表格解析不出任何行）一律按失败处理：
  「不知道」不能当成「全部 up」，那等于把这道闸变成装饰。
- 端口清单不预置。每台机器的口数、前缀、命名都不一样，写死一张表等于把某台
  设备的形态固化进平台；只在真正要用某个口时，从写命令里抽出那个口去查状态。
- ``show interface brief`` 的真实表里，40G/100G 口会带括号别名（``te-1/1/1(49)``），
  解析时先剥掉括号后缀再认端口名——剥不掉就等于把这类口全部当成「未知」，
  于是一个 up 的口永远配不上去。
- 区间 ``ge-1/1/1-4`` 与逗号列表 ``ge-1/1/1,ge-1/1/5`` 在这里**不做任何适配**。
  真机（S3410 / PicOS 9.8.7）本身就不认这两种写法——``set`` 回 ``argument
  "ge-1/1/1-4" is not valid``、``delete`` 直接回 ``syntax error``。替设备把区间
  拆成单口只是凭空多一层猜测，改变不了「设备不认」这件事，反而会让一条注定失败
  的命令看起来被认真处理过。这类写法由 ``unsupported_port_tokens`` 挑出来，以
  ``INVALID_PARAMS`` 明确拒绝，提示改成逐个口下发——既不静默跳过端口检查，也不
  假装自己支持。
- 有 ``require_ports_up`` 开关，默认开。默认关等于让最需要它的场景刚好没有
  保护；需要「口确实 down 但我要先配别的东西」时可以显式关掉，代价自负。

gdb 为什么单独拆一个能力
------------------------
装 gdb 是「下载 → 按后缀解包/装包 → 校验可执行」的多步流程，还要判中间结果。
用一串命令表达就得让调用方自己写 ``&&`` 链，而 ``check_picos_command`` 恰好
禁止 ``&&``（防命令拆条）。做成能力后校验规则留在代码里。下载地址与安装目录
**必须由调用方给**：那属于环境信息，写死在代码里等于把某套实验环境固化进平台
（TEAM_SPEC §3 规则 4）。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceRef,
    EvidenceType,
)
from ..envfile import env_int
from ._exec import ExecError, ExecResult, artifact_rel_path
from .net import (
    check_readonly_command,
    failure_result,
    looks_like_infra_failure,
    normalise_steps,
    resolve_runner,
    resolve_timeout,
)
from .registry import BaseCapability, register

__all__ = [
    "CONFIRM_TOKEN",
    "DEFAULT_PICOS_PORT_CHECK_COMMAND",
    "DEFAULT_PICOS_SNAPSHOT_COMMAND",
    "DEFAULT_SNAPSHOT_COMMAND",
    "DEFAULT_TIMEOUT_SEC",
    "MAX_CONFIG_COMMANDS",
    "PICOS_LOGIN_SHELLS",
    "PICOS_LOGIN_SHELL_BASH",
    "PICOS_LOGIN_SHELL_CLI",
    "PICOS_MODES",
    "PICOS_MODE_CONFIG",
    "PICOS_MODE_LINUX",
    "PICOS_MODE_NATIVE",
    "SwitchConfigureCap",
    "SwitchGdbCap",
    "SwitchPicosCap",
    "SwitchSnapshotCap",
    "build_picos_script",
    "check_writable_command",
    "classify_device_failure",
    "classify_picos_mode",
    "extract_physical_ports",
    "extract_picos_config_lines",
    "parse_interface_status",
    "plan_digest_of",
    "strip_pager_noise",
    "unified_diff_text",
]

#: 单条设备命令的默认超时。所有下发都必须显式传 ``timeout=``，这里只是缺省值。
DEFAULT_TIMEOUT_SEC = 60

#: 快照命令。只读，且必须 ``show`` 开头（经 ``net.check_readonly_command`` 校验）。
DEFAULT_SNAPSHOT_COMMAND = "show running-config"

#: 人工授权令牌。写死一个常量是为了让人在 YAML 里能一眼看见「这里动了设备」。
CONFIRM_TOKEN = "APPLY"

#: 一次最多下发多少条配置命令。防御 YAML 模板渲染失控（把上千条命令砸到一台
#: 实验设备上），超过就拒绝而不是慢慢发。
MAX_CONFIG_COMMANDS = 200

#: 写在配置命令里即视为「想顺带执行 shell」的元字符。配置命令经系统 ssh +
#: ``bash -lc`` 下行，只要带这些符号就能绕过交换机 CLI 直接跑 shell。
_SHELL_METACHARS = (";", "&&", "||", "`", "$(", "\n", "\r", "\x00")

#: 认证失败的典型回显。放在不可达判断之前：``Permission denied (publickey)``
#: 在 net 侧算「连不上」，但对人来说那明确是凭据问题，重试没有意义。
_AUTH_FAIL_PATTERNS = (
    "permission denied",
    "authentication failed",
    "authentication fail",
    "auth fail",
    "login incorrect",
    "invalid password",
    "access denied",
    "not authorized",
    "too many authentication failures",
)

#: 审计与快照 artifact 的文件名（都经过 registry._safe，字母数字/._- 原样保留）。
_ARTIFACT_AUDIT = "switch_audit.json"
_ARTIFACT_BEFORE = "running_config_before.txt"
_ARTIFACT_AFTER = "running_config_after.txt"
_ARTIFACT_DIFF = "running_config.diff"
_ARTIFACT_PLAN = "config_plan.txt"
_ARTIFACT_SNAPSHOT = "running_config.txt"

#: PicOS 驱动用的 artifact 名。与上面的通用名分开，避免两条链路互相覆盖——
#: 同一个节点里既有 switch.configure 又有 switch.picos 时，文件名撞车会让
#: 「哪个是哪个的证据」变得不可判。
_ARTIFACT_PICOS_PLAN = "picos_plan.txt"
_ARTIFACT_PICOS_AUDIT = "picos_audit.json"
_ARTIFACT_PICOS_BEFORE = "picos_config_before.txt"
_ARTIFACT_PICOS_AFTER = "picos_config_after.txt"
_ARTIFACT_PICOS_DIFF = "picos_config.diff"
_ARTIFACT_PICOS_PORT_CHECK = "picos_port_check.txt"


# --------------------------------------------------------------------------
# 参数与命令校验
# --------------------------------------------------------------------------


def _as_bool(raw: Any, *, default: bool) -> bool:
    """解析布尔参数。**不认识的值一律报错**，不悄悄取默认值。

    这一条对 ``dry_run`` 尤其重要：把 ``dry_run: "no"`` 里的拼写错误当成 True
    只是白跑一次，当成 False 就会真的改设备。所以宁可让节点失败。
    """
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    raise ValueError(f"布尔参数取值无法识别: {raw!r}（用 true/false）")


def check_writable_command(command: str) -> str | None:
    """校验一条**要下发**的配置命令，返回拒绝理由，``None`` 表示通过。

    与 ``net.check_readonly_command`` 的目标正好相反：那边不许改配置，这边允许
    改、但不许顺带执行 shell。因为命令最终经 ``bash -lc`` 下行，``;`` / ``$(``
    这类符号会跳出交换机 CLI 的语境，在本地就 fail closed。
    """
    text = (command or "").strip()
    if not text:
        return "命令为空"
    for token in _SHELL_METACHARS:
        if token in text:
            shown = token if token not in {"\n", "\r", "\x00"} else repr(token)
            return f"命令里出现 shell 元字符 {shown!r}（会绕过交换机 CLI 执行 shell）"
    if text.startswith("|") or text.startswith("#"):
        return "命令不能以管道符或注释符开头"
    return None


def plan_digest_of(commands: list[str]) -> str:
    """计划指纹：对「按序拼接的命令」取 sha256。

    只覆盖命令文本本身，不覆盖超时/设备等参数——人的审阅对象是「要下发什么」，
    指纹要正好绑定这一件事，否则改了无关参数就得重新确认，反而会被绕过。
    """
    joined = "\n".join(str(c).strip() for c in commands).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()


def classify_device_failure(result: ExecResult) -> str | None:
    """把「命令跑完但设备侧出问题」归到可处置的失败码上。

    返回 ``AUTH_FAILED`` / ``DEVICE_UNREACHABLE`` / ``None``（命令自己的问题）。

    **认证失败必须同时满足「退出码 255」+「有认证字样」。** 只凭字样判会误伤：
    真机踩过两次——读 ``/var/log/messages`` 时日志正文里有
    ``error: PAM: Authentication failure for admin``；用 gdb 读一个没权限的 core
    时 gdb 自己往 stderr 打 ``Permission denied.``。这两次都是**命令的输出**，
    不是本次连接的结果，却都被判成 ``AUTH_FAILED`` 且不可重试，等于把「看一眼
    日志」「看一个 core」这类最常用的只读操作锁死。

    为什么用 255 作证：``ssh`` 在连接/认证阶段失败时退出码固定 255，那时远端
    根本没能执行命令；反过来，退出码不是 255 就说明命令真的跑起来了，认证必然
    是通的。所以「255」比「扫关键词」更能区分「连接层失败」与「命令自己失败」。
    """ 
    if result.timed_out:
        # 命令没跑完 = 没拿到证据，当设备侧问题处理，交给引擎重试。
        return "DEVICE_UNREACHABLE"
    if result.exit_code == 255:
        # 255 只有 ssh 连接/认证阶段会给出；此时两个流都可能是 ssh 自己的输出。
        text = ((result.stderr or "") + "\n" + (result.stdout or "")).lower()
        if any(pattern in text for pattern in _AUTH_FAIL_PATTERNS):
            return "AUTH_FAILED"
        return "DEVICE_UNREACHABLE"
    if looks_like_infra_failure(result):
        return "DEVICE_UNREACHABLE"
    return None


def _lock_is_expired(expires_at: str, *, now: str | None = None) -> bool:
    """判断一条锁记录的失效时间是否已经过去。

    ``expires_at`` 的格式由引擎固定为 ``%Y-%m-%dT%H:%M:%SZ``（UTC），这个格式
    按字典序比较与按时间比较是等价的，所以不需要引入 ``datetime`` 解析——少一次
    解析就少一处时区/格式踩坑的机会。

    **解析不了时按「未过期」处理**，也就是仍然算有人占用。理由：这里唯一的用途是
    「要不要放行一次写操作」，格式不明时放行等于在别人的锁上动手；宁可让一个畸形
    条目把设备挡住（人能看见、能去数据库里改），也不要靠猜把配置写出去。
    """
    value = (expires_at or "").strip()
    if not value:
        # 没有失效时间 = 无从判断，按占用处理，同上。
        return False
    current = now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return value < current


def _device_lock_conflict(ctx: CapabilityContext, device: str) -> CapabilityResult | None:
    """在真正下发命令之前，读一眼「这台设备现在被谁占着」。

    能力层不允许读数据库（TEAM_SPEC §3 规则 2），所以这里读的是引擎在
    ``_acquire_device`` 之后注入的一份**只读抄本** ``ctx.context["device_locks"]``，
    形如 ``{device_id: {run_id, node_run_id, acquired_at, expires_at}}``。

    三个设计取舍写在这里，免得后人以为是漏写：

    1. **不能只用「键存在」判断冲突**。本节点自己抢到的锁也在抄本里（注入发生在
       抢锁之后），只看键存在会把「我自己持有」误判成「别人占着」，等于自己挡自己。
       必须比 ``run_id``。
    2. **过期条目当空闲处理，但要留一条 warn**。引擎当前注入前已经按
       ``expires_at > now`` 过滤，所以这条在正常流程里不会触发；保留它是为了防
       「注入点将来不再过滤」的回归——那种情况下一个崩掉的任务留下的死锁会让设备
       永远无法使用，只能人工改数据库。反过来，把过期当占用是**更坏**的选择：
       它把「异常残留」变成「永久故障」。
    3. **``retryable`` 恒为 False**。配置命令不幂等，自动重试会在对方松手之后突然
       补发一条；「等一会儿再来」在这里不是安全动作。要换设备或换时间，由人决定。

    ``device`` 为空时直接放行：``switch.snapshot`` 允许不带 device 做纯只读，
    没有 device 就没有锁的概念，不该被拦。
    """
    if not device:
        return None
    locks = ctx.context.get("device_locks") or {}
    entry = locks.get(device)
    if not isinstance(entry, dict):
        return None
    holder = str(entry.get("run_id") or "")
    if not holder or holder == ctx.run_id:
        # 没写占用者（抄本形状异常）当空闲处理：宁可少挡一次，也不要凭一个残缺
        # 条目拒绝，那种拒绝没法解释，也没法让人排查。
        return None
    expires_at = str(entry.get("expires_at") or "")
    if _lock_is_expired(expires_at):
        # 过期 = 那个任务多半已经死了。放行，但必须留痕：否则「为什么这次没被挡」
        # 在事后复盘时无从解释。
        ctx.log_warn(
            f"设备 {device!r} 的锁记录已过期（run_id={holder}, expires_at={expires_at}），"
            "按空闲处理并继续；若该任务其实仍在运行，请立即停止本次写操作"
        )
        return None
    return CapabilityResult.failure(
        "DEVICE_BUSY",
        f"设备 {device!r} 正被另一个任务占用（run_id={holder}），"
        "本次不下发任何命令。配置命令不幂等，等对方结束也不代表补发是安全的，"
        "请换一台设备或等人确认后再跑",
        retryable=False,
        device=device,
        holder_run_id=holder,
        holder_node_run_id=str(entry.get("node_run_id") or ""),
        expires_at=expires_at,
    )


def unified_diff_text(
    before: str,
    after: str,
    *,
    fromfile: str = "running-config(before)",
    tofile: str = "running-config(after)",
) -> str:
    """生成 unified diff 文本。

    ``lineterm=""`` 是为了让 join 之后的文本不带多余空行；输入统一按 ``\\n``
    切行，避免 Windows 侧 ``\\r\\n`` 让每一行都变成「改动」。
    """
    before_lines = before.replace("\r\n", "\n").splitlines()
    after_lines = after.replace("\r\n", "\n").splitlines()
    return "\n".join(
        difflib.unified_diff(before_lines, after_lines, fromfile=fromfile, tofile=tofile, lineterm="")
    )


def _diff_counts(diff_text: str) -> tuple[int, int]:
    """统计 diff 里的新增/删除行数（跳过 ``+++``/``---`` 文件头）."""
    added = removed = 0
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def _normalise_checks(raw: Any, *, default_timeout: int) -> list[dict[str, Any]]:
    """把 ``verify`` 参数归一化成 ``[{command, timeout_sec, expect}]``。

    不直接复用 ``normalise_steps``：校验项除了命令还带 ``expect``（期望在输出里
    出现的子串），那个字段会被 ``normalise_steps`` 丢掉。
    """
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    checks: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            command = item.strip()
            expect = ""
        elif isinstance(item, dict):
            command = str(item.get("command") or item.get("cmd") or "").strip()
            expect = str(item.get("expect") or item.get("contains") or "").strip()
        else:
            continue
        if not command:
            continue
        timeout_raw = item.get("timeout_sec") if isinstance(item, dict) else None
        try:
            timeout = int(timeout_raw) if timeout_raw is not None else default_timeout
        except (TypeError, ValueError):
            timeout = default_timeout
        checks.append(
            {
                "command": command,
                "expect": expect,
                "timeout_sec": timeout if timeout > 0 else default_timeout,
            }
        )
    return checks


def _confirm_ok(confirm: str, digest: str) -> bool:
    """``confirm`` 是否足以放行。接受固定令牌或计划指纹前 16 位（大小写不敏感）。"""
    text = (confirm or "").strip()
    if not text:
        return False
    return text.upper() == CONFIRM_TOKEN or text.lower() == digest[:16]


# --------------------------------------------------------------------------
# 证据落盘
# --------------------------------------------------------------------------


def _save_cli(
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


@dataclass
class _Snapshot:
    """一次配置快照的产物。``sha256`` 用于前后对比时证明「文件没被换过」。"""

    text: str
    sha256: str
    lines: int
    result: ExecResult
    evidence: EvidenceRef


# --------------------------------------------------------------------------
# switch.snapshot —— 只读
# --------------------------------------------------------------------------


class SwitchSnapshotCap(BaseCapability):
    """拍一张配置快照，可选地跟基线做 unified diff。

    设计动机：``net.show`` 也能跑 ``show running-config``，但它不理解「配置」——
    不会算 sha256、不会做行级 diff、也不会拒绝空输出。变更前后要对比，需要一个
    能把快照当结构化证据看的能力。

    为什么空输出算失败：``show running-config`` 返回空，几乎不可能是「设备真的
    没配置」，更可能是登录到了别的 shell 或命令被分页器吞了。拿空文本当基线去
    diff，会得出「整个配置被删光」这种灾难性结论——所以这里拒绝猜测
    （``EMPTY_SNAPSHOT``）。
    """

    name = "switch.snapshot"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            timeout = resolve_timeout(
                params, env_int("BUGFIX_SWITCH_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
            )
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        command = str(
            params.get("command")
            or params.get("snapshot_command")
            or DEFAULT_SNAPSHOT_COMMAND
        ).strip()

        reason = check_readonly_command(command, require_show_prefix=True)
        if reason:
            return CapabilityResult.failure(
                "READONLY_ONLY",
                f"switch.snapshot 只做只读快照，拒绝执行 {command!r}：{reason}"
                "（要下发配置请用 switch.configure，它有关键门禁）",
                rejected_command=command,
            )

        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        device = str(params.get("device") or "")
        conflict = _device_lock_conflict(ctx, device.strip())
        if conflict is not None:
            return conflict
        try:
            result = runner.run(command, timeout=timeout)
        except ExecError as e:
            # 连 bash/ssh 都起不来：基础设施问题，不是设备问题
            return CapabilityResult.failure(
                "EXEC_ERROR", f"无法启动命令 {command!r}: {e}", retryable=True
            )

        evidence = [
            _save_cli(
                self,
                ctx,
                _ARTIFACT_SNAPSHOT,
                result,
                summary=f"配置快照: {command}",
                meta={"device": device, "kind": "switch.snapshot"},
            )
        ]
        outputs: dict[str, Any] = {
            "device": device,
            "command": command,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "evidence": evidence[0].meta["rel_path"],
        }

        code = classify_device_failure(result)
        if code:
            return failure_result(
                f"取配置快照失败（{code}）：{result.tail(500)}",
                code,
                retryable=code == "DEVICE_UNREACHABLE",
                exit_code=result.exit_code,
                evidence=evidence,
                outputs=outputs,
            )

        text = result.combined().replace("\r\n", "\n")
        if not result.ok:
            # 非 0 退出说明这条「快照」根本没跑成：combined() 里混着 stderr，
            # 拿它当基线会把错误信息当成配置行，diff 结论必然错。
            return failure_result(
                f"配置快照命令失败（exit={result.exit_code}），没有拿到可信基线："
                f"{result.tail(500)}",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=evidence,
                outputs=outputs,
            )
        if not text.strip():
            return failure_result(
                f"配置快照为空：{command!r} 退出码 0 但没有任何输出。"
                "空配置当基线会让 diff 得出「配置被删光」的错误结论，故拒绝",
                "EMPTY_SNAPSHOT",
                exit_code=result.exit_code,
                evidence=evidence,
                outputs=outputs,
            )

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        outputs.update(
            {
                "text": text,
                "sha256": digest,
                "lines": len(text.splitlines()),
            }
        )

        # ---- 可选：跟基线做 diff。基线只从参数来，不去猜别的 artifact。
        baseline = params.get("baseline")
        if baseline is not None:
            baseline_text = str(baseline).replace("\r\n", "\n")
            diff_text = unified_diff_text(baseline_text, text)
            added, removed = _diff_counts(diff_text)
            diff_ev = self.save_text(
                ctx,
                _ARTIFACT_DIFF,
                diff_text or "（无差异）\n",
                EvidenceType.DIFF,
                summary="配置快照与基线的差异",
                meta={
                    "device": device,
                    "changed": bool(diff_text),
                    "added_lines": added,
                    "removed_lines": removed,
                },
            )
            evidence.append(diff_ev)
            outputs.update(
                {
                    "diff": diff_text,
                    "diff_artifact": diff_ev.meta["rel_path"],
                    "changed": bool(diff_text),
                    "added_lines": added,
                    "removed_lines": removed,
                }
            )

        return CapabilityResult(
            ok=True,
            summary=(
                f"配置快照已落盘：{outputs['lines']} 行，sha256={digest[:16]}"
                + (
                    f"，与基线差异 +{outputs['added_lines']}/-{outputs['removed_lines']} 行"
                    if "diff" in outputs and outputs["changed"]
                    else "，与基线无差异"
                    if "diff" in outputs
                    else ""
                )
            ),
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )


# --------------------------------------------------------------------------
# switch.configure —— 唯一允许写设备的能力
# --------------------------------------------------------------------------


class SwitchConfigureCap(BaseCapability):
    """按门禁把配置命令逐条下发，并把全过程变成证据。

    设计动机与安全边界见模块 docstring。摘要一句：默认 dry-run，真下发要
    ``dry_run: false`` + ``confirm``，且必须有 ``device``（换独占锁）、必须留
    前后快照。失败即停不回滚，把已下发条数如实报出来。
    """

    name = "switch.configure"

    # ------------------------------------------------------------------ 入口

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        # ---- 1. 参数校验：所有校验都在碰设备之前做完（fail closed）
        try:
            timeout = resolve_timeout(
                params, env_int("BUGFIX_SWITCH_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
            )
            dry_run = _as_bool(params.get("dry_run"), default=True)
            want_snapshot = _as_bool(params.get("snapshot"), default=True)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        device = str(params.get("device") or "").strip()
        if not device:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "switch.configure 要求 params.device 非空：引擎只在 device 存在时"
                "才抢设备独占锁（engine.py:_acquire_device），缺了它等于允许并发改同一台设备",
            )

        # 抢锁是引擎做的，但注入的抄本要到 _acquire_device 之后才有；这里再核一次，
        # 是为了在「本次 run 没抢到锁但引擎仍然放行了」这类异常编排下也别把配置
        # 写给别人的设备。真正的互斥仍由 acquire_device 的 UPSERT 保证。
        conflict = _device_lock_conflict(ctx, device)
        if conflict is not None:
            return conflict

        raw_commands = params.get("commands")
        if raw_commands is None:
            raw_commands = params.get("command")
        if raw_commands is None:
            raw_commands = params.get("cmd")
        steps = normalise_steps(raw_commands, default_timeout=timeout)
        if not steps:
            return CapabilityResult.failure(
                "INVALID_PARAMS", "switch.configure 需要 commands 参数（至少一条配置命令）"
            )
        max_config_commands = env_int("BUGFIX_MAX_PICOS_COMMANDS", MAX_CONFIG_COMMANDS)
        if len(steps) > max_config_commands:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"一次最多下发 {max_config_commands} 条命令，本次 {len(steps)} 条。"
                "请确认是不是 YAML 模板渲染失控——批量下发不适合当成一条流水线的默认路径",
                command_count=len(steps),
            )

        # 全部命令先校验再执行：第一条若带 shell 元字符，现场就已经不是一个
        # 干净的交换机了，后面再报错也晚了。
        for step in steps:
            reason = check_writable_command(step["command"])
            if reason:
                return CapabilityResult.failure(
                    "UNSAFE_COMMAND",
                    f"拒绝下发命令 {step['command']!r}：{reason}",
                    rejected_command=step["command"],
                )

        # 校验项同样要在写之前校验完：等改完设备才发现 verify 配错，最尴尬。
        checks = _normalise_checks(params.get("verify"), default_timeout=timeout)
        for check in checks:
            reason = check_readonly_command(check["command"])
            if reason:
                return CapabilityResult.failure(
                    "UNSAFE_COMMAND",
                    f"verify 只允许只读命令，拒绝 {check['command']!r}：{reason}",
                    rejected_command=check["command"],
                )

        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        plan = [step["command"] for step in steps]
        digest = plan_digest_of(plan)
        summary_command = str(
            params.get("snapshot_command")
            or params.get("command_for_snapshot")
            or DEFAULT_SNAPSHOT_COMMAND
        ).strip()
        # 快照命令本身也要过只读校验：它是这个能力里唯一「读了不写」的部分，
        # 一旦被写成 show 之外的东西，前后对比就失去意义。
        reason = check_readonly_command(summary_command, require_show_prefix=True)
        if reason:
            return CapabilityResult.failure(
                "READONLY_ONLY",
                f"快照命令必须是只读 show 类命令，拒绝 {summary_command!r}：{reason}",
                rejected_command=summary_command,
            )

        # ---- 2. dry-run：只产出可审阅的计划，不碰设备配置
        if dry_run:
            return self._dry_run(
                ctx,
                runner=runner,
                device=device,
                plan=plan,
                digest=digest,
                timeout=timeout,
                want_snapshot=want_snapshot,
                snapshot_command=summary_command,
                checks=checks,
            )

        # ---- 3. confirm 令牌：没有它，一条命令都不发
        confirm = str(params.get("confirm") or "")
        if not _confirm_ok(confirm, digest):
            return CapabilityResult.failure(
                "CONFIRM_REQUIRED",
                "dry_run=false 需要 confirm 令牌：传 confirm: APPLY 表示人工授权，"
                f"或传本次计划指纹 {digest[:16]} 表示审阅过这份命令清单。"
                f"本次计划指纹为 {digest}，共 {len(plan)} 条命令",
                plan_digest=digest,
                expected_confirm=[CONFIRM_TOKEN, digest[:16]],
                command_count=len(plan),
            )

        # ---- 4. 变更前快照：拿不到就不改设备
        # 注：这里**没有**幂等跳过。曾经做过一版「同节点同计划指纹就跳过」，
        # 已按用户要求摘掉（2026-11-26）。摘掉的理由不只是「先不做」：
        # 审计文件按 run_id/node_run_id 落盘，跨节点/跨 run 根本看不见，那层
        # 「幂等」只能挡住同一个节点重跑，却会让人误以为整条链路都幂等——
        # 一个只在窄条件下成立的保护，比明确没有保护更容易被误信。
        # 真要幂等，得先有跨 run 的持久账本（要改 db），那是另一件事。
        evidence: list[EvidenceRef] = []
        before: _Snapshot | None = None
        if want_snapshot:
            before, snap_failure = self._take_snapshot(
                ctx,
                runner,
                command=summary_command,
                timeout=timeout,
                device=device,
                artifact_name=_ARTIFACT_BEFORE,
                label="变更前",
            )
            if snap_failure is not None:
                return snap_failure
            assert before is not None  # snap_failure 为 None 时必然有快照
            evidence.append(before.evidence)

        # ---- 6. 逐条下发：失败即停，不回滚
        records: list[dict[str, Any]] = []
        applied_count = 0
        stop_code = ""
        stop_note = ""
        for index, command in enumerate(plan, start=1):
            try:
                result = runner.run(command, timeout=steps[index - 1]["timeout_sec"])
            except ExecError as e:
                stop_code = "EXEC_ERROR"
                stop_note = f"无法启动命令 {command!r}: {e}"
                records.append(
                    {
                        "index": index,
                        "command": command,
                        "status": "failed",
                        "exit_code": None,
                        "timed_out": False,
                        "note": stop_note,
                    }
                )
                break

            ev = _save_cli(
                self,
                ctx,
                f"apply_{index:02d}_output.txt",
                result,
                summary=f"下发命令 {index}: {command}",
                meta={
                    "device": device,
                    "kind": "switch.configure",
                    "index": index,
                    "plan_digest": digest,
                },
            )
            evidence.append(ev)
            ok = result.ok
            records.append(
                {
                    "index": index,
                    "command": command,
                    "status": "applied" if ok else "failed",
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "evidence": ev.meta["rel_path"],
                    "tail": result.tail(1000) if not ok else "",
                }
            )
            if ok:
                applied_count += 1
                continue

            # 失败：先分类，再决定「停」的性质。超时的写命令状态未知，
            # 一律不当成可重试——重放有可能把同一条配置下发两次。
            code = classify_device_failure(result)
            if result.timed_out:
                stop_code = "PARTIAL_APPLY"
                stop_note = (
                    f"第 {index} 条命令超时（{steps[index-1]['timeout_sec']}s），设备状态未知"
                )
            elif code:
                stop_code = "PARTIAL_APPLY" if applied_count > 0 else code
                stop_note = f"第 {index} 条命令失败（{code}）：{result.tail(300)}"
            else:
                stop_code = "PARTIAL_APPLY" if applied_count > 0 else "COMMAND_REJECTED"
                stop_note = f"第 {index} 条命令被拒绝：{result.tail(300)}"
            break

        # ---- 7. 变更后快照 + diff：即便失败也要留下「设备现在什么样」
        after: _Snapshot | None = None
        after_failure_note = ""
        if want_snapshot:
            after, snap_failure = self._take_snapshot(
                ctx,
                runner,
                command=summary_command,
                timeout=timeout,
                device=device,
                artifact_name=_ARTIFACT_AFTER,
                label="变更后",
            )
            if snap_failure is not None:
                after_failure_note = snap_failure.summary
                ctx.log_warn(f"switch.configure: 变更后快照失败：{after_failure_note}")
            else:
                assert after is not None
                evidence.append(after.evidence)

        diff_text = ""
        diff_ev: EvidenceRef | None = None
        diff_note = "未采集前后快照（params.snapshot=false），本次不提供配置差异"
        if before is not None and after is not None:
            diff_text = unified_diff_text(before.text, after.text)
            diff_ev = self.save_text(
                ctx,
                _ARTIFACT_DIFF,
                diff_text or "（无差异）\n",
                EvidenceType.DIFF,
                summary="本次配置变更前后差异",
                meta={
                    "device": device,
                    "plan_digest": digest,
                    "changed": bool(diff_text),
                },
            )
            evidence.append(diff_ev)
            diff_note = diff_text or "（无差异）"

        added, removed = _diff_counts(diff_text)

        # ---- 8. 校验项：只有「已经下发成功」才值得校验
        verify_records: list[dict[str, Any]] = []
        verify_failed: list[str] = []
        if not stop_code and checks:
            for index, check in enumerate(checks, start=1):
                try:
                    result = runner.run(check["command"], timeout=check["timeout_sec"])
                except ExecError as e:
                    verify_records.append(
                        {
                            "index": index,
                            "command": check["command"],
                            "expect": check["expect"],
                            "passed": False,
                            "exit_code": None,
                            "note": f"无法启动命令: {e}",
                        }
                    )
                    verify_failed.append(check["command"])
                    continue
                ev = _save_cli(
                    self,
                    ctx,
                    f"verify_{index:02d}_output.txt",
                    result,
                    summary=f"校验命令 {index}: {check['command']}",
                    meta={"device": device, "kind": "switch.configure.verify", "index": index},
                )
                evidence.append(ev)
                combined = result.combined()
                if check["expect"]:
                    passed = result.ok and check["expect"] in combined
                    note = (
                        ""
                        if passed
                        else f"输出里没有出现期望子串 {check['expect']!r}（exit={result.exit_code}）"
                    )
                else:
                    # 没给 expect 就只要求命令本身成功；这时「通过」不含语义判断，
                    # 报告里必须写清楚，别让人误以为验证了配置效果。
                    passed = result.ok
                    note = "" if passed else f"命令失败（exit={result.exit_code}）"
                verify_records.append(
                    {
                        "index": index,
                        "command": check["command"],
                        "expect": check["expect"],
                        "passed": passed,
                        "exit_code": result.exit_code,
                        "note": note,
                        "evidence": ev.meta["rel_path"],
                    }
                )
                if not passed:
                    verify_failed.append(check["command"])

        # ---- 9. 汇总 outputs + 审计 + 判定
        outputs: dict[str, Any] = {
            "device": device,
            "dry_run": False,
            "applied": applied_count > 0,
            "applied_count": applied_count,
            "total": len(plan),
            "plan_digest": digest,
            # 没有 "reused" 字段：本能力不做幂等跳过（2026-11-26 摘除）。留一个
            # 恒为 False 的键，会让人以为存在「命中复用」的可能，反而误导。
            "commands": records,
            "verify": verify_records,
            "diff": diff_text,
            # 关掉快照时这里必须写清「本能力这次不提供差异」，否则下游会把
            # 空的 diff 当成「设备没变化」——两个含义完全不同。
            "diff_note": diff_note,
            "changed": bool(diff_text),
            "added_lines": added,
            "removed_lines": removed,
            "diff_artifact": diff_ev.meta["rel_path"] if diff_ev else "",
            "before_artifact": before.evidence.meta["rel_path"] if before else "",
            "after_artifact": after.evidence.meta["rel_path"] if after else "",
            "evidence": [ev.meta["rel_path"] for ev in evidence],
        }

        state = "applied"
        if stop_code:
            state = "partial" if applied_count > 0 else "rejected"
        elif verify_failed:
            state = "applied_unverified"

        audit_ev = self.save_text(
            ctx,
            _ARTIFACT_AUDIT,
            json.dumps(
                {
                    "device": device,
                    "plan_digest": digest,
                    "state": state,
                    "applied": applied_count > 0,
                    "applied_count": applied_count,
                    "total": len(plan),
                    "idempotency_key": ctx.idempotency_key,
                    "before_sha256": before.sha256 if before else "",
                    "after_sha256": after.sha256 if after else "",
                    "diff_artifact": outputs["diff_artifact"],
                    "commands": records,
                    "verify": verify_records,
                    "stop_code": stop_code,
                    "stop_note": stop_note,
                },
                ensure_ascii=False,
                indent=2,
            ),
            EvidenceType.REPORT,
            summary=f"配置下发审计（{state}，{applied_count}/{len(plan)} 条已下发）",
            meta={"device": device, "plan_digest": digest, "state": state},
        )
        evidence.append(audit_ev)
        outputs["audit_artifact"] = audit_ev.meta["rel_path"]
        outputs["state"] = state
        outputs["evidence"] = [ev.meta["rel_path"] for ev in evidence]

        # 9.1 下发中断：优先报「设备现在处于什么状态」，而不是「哪条命令错了」
        if stop_code:
            return failure_result(
                f"配置下发中止：{applied_count}/{len(plan)} 条已下发。{stop_note}"
                f"（失败即停、未回滚；前后快照与逐条输出见 {audit_ev.meta['rel_path']}）",
                stop_code,
                # 只有「一条都没下发 + 设备不可达」才值得自动重试；
                # 已经下发过就不重试，否则会重复下发同一批配置。
                retryable=stop_code in {"DEVICE_UNREACHABLE", "EXEC_ERROR"} and applied_count == 0,
                exit_code=next((r["exit_code"] for r in records if r.get("exit_code")), None),
                evidence=evidence,
                outputs=outputs,
            )

        # 9.2 后快照失败：配置可能已经生效，但「变成什么样」拿不出证据
        if want_snapshot and after is None:
            return failure_result(
                "配置已下发（"
                f"{applied_count}/{len(plan)} 条），但变更后快照失败，"
                f"无法举证设备当前配置：{after_failure_note}",
                "SNAPSHOT_FAILED",
                retryable=False,
                evidence=evidence,
                outputs=outputs,
            )

        # 9.3 校验不过：已下发，但效果没得到确认
        if verify_failed:
            return failure_result(
                f"配置已下发（{applied_count}/{len(plan)} 条），但 {len(verify_failed)} 条校验"
                f"未通过：{', '.join(verify_failed[:3])}"
                f"（差异见 {outputs['diff_artifact'] or '未采集'}）",
                "VERIFY_FAILED",
                retryable=False,
                exit_code=0,
                evidence=evidence,
                outputs=outputs,
            )

        return CapabilityResult(
            ok=True,
            summary=(
                f"配置下发完成：{applied_count}/{len(plan)} 条，"
                f"配置差异 +{added}/-{removed} 行"
                + (f"，{len(verify_records)} 条校验通过" if verify_records else "，未配置校验项")
                + f"；审计 {audit_ev.meta['rel_path']}"
            ),
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )

    # ------------------------------------------------------------ 内部步骤

    def _dry_run(
        self,
        ctx: CapabilityContext,
        *,
        runner: Any,
        device: str,
        plan: list[str],
        digest: str,
        timeout: int,
        want_snapshot: bool,
        snapshot_command: str,
        checks: list[dict[str, Any]],
    ) -> CapabilityResult:
        """只产出可审阅的物料：命令清单 + 前置快照 + 计划指纹。

        为什么还要拍快照：人审「这五条命令要不要发」时必须同时看到「现在是
        什么配置」，否则无法判断哪条会造成变化。快照是只读的，dry-run 里做
        它是安全且必要的。
        """
        evidence: list[EvidenceRef] = []
        before: _Snapshot | None = None
        if want_snapshot:
            before, snap_failure = self._take_snapshot(
                ctx,
                runner,
                command=snapshot_command,
                timeout=timeout,
                device=device,
                artifact_name=_ARTIFACT_BEFORE,
                label="变更前",
            )
            if snap_failure is not None:
                return snap_failure
            assert before is not None
            evidence.append(before.evidence)

        plan_lines = [
            f"# device: {device}",
            f"# plan_digest: {digest}",
            f"# command_count: {len(plan)}",
            "# 确认无误后传 dry_run: false + confirm: " + digest[:16] + " 才会真正下发",
            "",
        ]
        plan_lines += [f"{i:02d}. {c}" for i, c in enumerate(plan, start=1)]
        if checks:
            plan_lines += ["", "# 下发后的校验项："]
            plan_lines += [
                f"V{i:02d}. {c['command']}" + (f"   expect: {c['expect']}" if c["expect"] else "")
                for i, c in enumerate(checks, start=1)
            ]

        plan_ev = self.save_text(
            ctx,
            _ARTIFACT_PLAN,
            "\n".join(plan_lines) + "\n",
            EvidenceType.REPORT,
            summary=f"待下发的配置计划（{len(plan)} 条，dry-run 未执行）",
            meta={"device": device, "plan_digest": digest, "command_count": len(plan)},
        )
        evidence.append(plan_ev)

        return CapabilityResult(
            ok=True,
            summary=(
                f"dry-run：计划下发 {len(plan)} 条命令（指纹 {digest[:16]}），"
                "未改动设备。确认后传 dry_run: false + confirm 才会执行"
                + ("；已附变更前快照" if before is not None else "")
            ),
            outputs={
                "device": device,
                "dry_run": True,
                "applied": False,
                "applied_count": 0,
                "total": len(plan),
                "plan_digest": digest,
                "plan": plan,
                "plan_artifact": plan_ev.meta["rel_path"],
                "before_artifact": before.evidence.meta["rel_path"] if before else "",
                "diff": "",
                "diff_note": "dry-run 不预测差异：交换机命令效果依赖当前配置状态，本地无法模拟",
                "commands": [
                    {"index": i, "command": c, "status": "pending"}
                    for i, c in enumerate(plan, start=1)
                ],
                "verify": [
                    {"index": i, "command": c["command"], "expect": c["expect"]}
                    for i, c in enumerate(checks, start=1)
                ],
                "evidence": [ev.meta["rel_path"] for ev in evidence],
            },
            evidence=evidence,
            exit_code=0,
        )

    def _take_snapshot(
        self,
        ctx: CapabilityContext,
        runner: Any,
        *,
        command: str,
        timeout: int,
        device: str,
        artifact_name: str,
        label: str,
    ) -> tuple[_Snapshot | None, CapabilityResult | None]:
        """拍一次快照。返回 ``(快照, None)`` 或 ``(None, 失败结果)``。

        失败返回结果而不是抛异常：能力层要把「为什么没拿到」连同已采集的证据
        一起交回去，异常会把这些线索丢掉。
        """
        try:
            result = runner.run(command, timeout=timeout)
        except ExecError as e:
            return None, failure_result(
                f"{label}快照无法执行 {command!r}: {e}",
                "EXEC_ERROR",
                retryable=True,
                outputs={"device": device},
            )

        ev = _save_cli(
            self,
            ctx,
            artifact_name,
            result,
            summary=f"{label}配置快照: {command}",
            meta={"device": device, "kind": "switch.configure.snapshot", "phase": label},
        )

        code = classify_device_failure(result)
        if code:
            return None, failure_result(
                f"{label}快照失败（{code}），已停止后续动作：{result.tail(500)}",
                code,
                retryable=code == "DEVICE_UNREACHABLE",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )

        text = result.combined().replace("\r\n", "\n")
        if not result.ok:
            return None, failure_result(
                f"{label}快照命令失败（exit={result.exit_code}），已停止后续动作："
                f"{result.tail(500)}",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        if not text.strip():
            return None, failure_result(
                f"{label}快照为空：{command!r} 退出码 0 但没有输出。"
                "没有可信的前后对比就不该继续改配置",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )

        return (
            _Snapshot(
                text=text,
                sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                lines=len(text.splitlines()),
                result=result,
                evidence=ev,
            ),
            None,
        )

# --------------------------------------------------------------------------
# PicOS 多模式驱动：只传命令字符串，自动路由到 native / config / linux
# --------------------------------------------------------------------------
#
# 为什么要有这一层：同一个动作在 PicOS 的不同模式下命令文本不一样——原生模式写
# ``show``，配置模式必须写成 ``run show``，而 ``show | display set`` 偏偏又不能
# 加 ``run``；Linux 侧完全是另一套命令。让调用方去记这些规则，等于把「模式知识」
# 复制进每一份 YAML，改一处就得全校对。所以对外只收命令字符串：
# ``classify_picos_mode`` 判断它属于哪个模式，``build_picos_script`` 拼出带模式
# 切换的脚本，调用方不需要写 ``configure`` / ``run`` 这类前缀。
#
# 为什么不做真正的交互式会话（等提示符再发下一条）：平台在 ``_exec.py:6`` 定死了
# 「用系统 ssh 复用 ~/.ssh/config 而不是 paramiko」，而 venv 里确实没有 paramiko。
# 没有 PTY 就无法「读提示符→判断状态→发下一条」，于是退一步改成「一次 ssh 下发
# 一段带模式切换的脚本，再在本地按输出关键字判定成败」。代价是分页器、异步告警
# 这类交互噪声只能事后清洗（``strip_pager_noise``），这是已知局限，不当作已解决。
#
# 写操作的门禁与 ``switch.configure`` 保持同一套口径（dry_run 默认开、confirm
# 令牌、device 必填靠引擎锁、前后快照），差别只在于「命令文本怎么落到设备上」：
# 这里要额外处理模式切换，所以不能直接复用 ``switch.configure`` 的逐条下发循环。

#: PicOS 的三个命令模式。vtysh 不在此列：它是独立进程，语义与 PicOS 原生配置
#: 互不相通（``write memory`` 才持久化），混进来只会让人以为两个配置是同一份。
PICOS_MODE_NATIVE = "native"
PICOS_MODE_CONFIG = "config"
PICOS_MODE_LINUX = "linux"
PICOS_MODES = (PICOS_MODE_NATIVE, PICOS_MODE_CONFIG, PICOS_MODE_LINUX)

#: 查看「机器当前已有的全局配置」用这条。它必须在配置模式下执行，且**不加**
#: ``run`` 前缀——这正是 PicOS 里最容易被记错的一条，故做成常量而不是散在代码里。
DEFAULT_PICOS_SNAPSHOT_COMMAND = "show | display set"

#: 设备上启动 PicOS CLI 的程序。ssh 登录落在 Linux bash，PicOS CLI 要显式调用它。
#: 之所以做成可覆盖参数而不是写死：不同版本/型号的启动器路径可能不同，而路径属于
#: 环境信息（TEAM_SPEC §3 规则 4）。默认值来自真机实测：
#: ``/usr/bin/cli`` 是调用 ``/pica/bin/pica_sh`` 的 62 字节 sh 包装脚本。
DEFAULT_PICOS_CLI_ENTRY = "cli"

#: ssh 登录后落在哪个语境。这两个值不是「模式」，而是**调用方账号的 shell 字段**
#: 决定的既成事实：``/etc/passwd`` 里 shell 是 ``/bin/bash`` 的账号（真机 admin）
#: 登录后是 Linux shell；shell 是 ``/pica/bin/pica_sh`` 的账号（真机 guest）登录后
#: 直接在 PicOS 原生 CLI 里。它决定「要不要再套一层 ``cli -c``」。
#:
#: 为什么要显式区分：早期版本假定「登录必是 bash」，无条件拼 ``cli -c '...'``。
#: 一旦换成直接进 CLI 的账号，那条 ``cli`` 命令在 pica_sh 里根本不存在，所有命令
#: 都会失败——而且失败得很像「设备不认这条配置」，极难排查。
PICOS_LOGIN_SHELL_BASH = "bash"
PICOS_LOGIN_SHELL_CLI = "cli"
PICOS_LOGIN_SHELLS = (PICOS_LOGIN_SHELL_BASH, PICOS_LOGIN_SHELL_CLI)

#: ``cli -c`` 每执行一条命令都会回显这一行。用它区分「命令跑起来了但配置是空的」
#: 和「CLI 通道压根没通」——这两种情况在输出里都可能是空，但含义完全相反。
_PICOS_CLI_MARKER = "Execute command:"

#: 一批最多下发多少条 PicOS 命令。与配置命令同一上限，理由相同。
#:
#: 注意它不是「硬上限」：超过这个数的命令会自动切成多批、每批各自 commit，
#: 而不是直接拒绝（2026-11-26 按用户要求改）。原来的行为是把 400 条配置打回
#: 去让人自己拆成两次，等于平台拒绝做它本来该做的事。
MAX_PICOS_COMMANDS = MAX_CONFIG_COMMANDS

#: 分批下发时，每批末尾自动补的那条命令。
#:
#: 为什么分批必须补 commit：单批时「没 commit」是一个合法状态（用户可能只是
#: 在暂存区里试改），但一旦拆成多批，第 1 批不 commit 就会被 ``exit discard``
#: 丢掉，第 2 批再 commit 也补不回第 1 批——那样分批就成了静默丢配置。
_PICOS_BATCH_COMMIT = "commit"

#: 出现在输出里即说明「这条命令设备没接受」。这些串取自设备 CLI 的典型回显，
#: 且只在**退出码为 0** 时才需要看（退出码非 0 已经能判定失败）。
_PICOS_REJECT_PATTERNS = (
    "syntax error",
    "unknown command",
    "invalid command",
    "incomplete command",
    "ambiguous command",
    "command not found",
    "permission denied",
    "not authorized",
    "% error",
    "error:",
    "commit failed",
    "commit error",
)

#: 上表里「软信号」的子集：这些串在正常业务输出中也会出现（例如某条日志文本、
#: 某个计数文案）。只读路径用 ``strict=True`` 把它们排除，避免把「看一眼」判成故障。
_PICOS_REJECT_SOFT_PATTERNS = frozenset({"error:", "% error"})

#: Linux 模式的首词白名单。用来把「这是 shell 命令」和「这是交换机 CLI 命令」
#: 分开；`set` / `delete` / `commit` 这些**不在**这里，它们走配置模式。
_PICOS_LINUX_FIRST_WORDS = frozenset(
    {
        "awk", "basename", "bash", "cat", "chmod", "chown", "cp", "curl", "cut",
        "date", "dd", "df", "diff", "dirname", "dmesg", "du", "echo", "egrep",
        "env", "exit", "export", "file", "find", "free", "gdb", "grep", "gunzip",
        "gzip", "head", "hostname", "ifconfig", "ip", "journalctl", "kill",
        "killall", "less", "ln", "ls", "lsof", "md5sum", "mkdir", "more", "mount",
        "mv", "netstat", "nice", "nohup", "nproc", "nslookup", "od", "pidof",
        "ping", "ps", "pwd", "readlink", "renice", "rm", "rmdir", "route",
        "rsync", "scp", "sed", "sha256sum", "sleep", "sort", "ss", "stat", "sudo",
        "tail", "tar", "tee", "telnet", "top", "touch", "tr", "traceroute",
        "truncate", "umount", "uname", "uniq", "uptime", "vi", "vim", "watch",
        "wc", "wget", "which", "whoami", "xargs", "zcat",
    }
)

#: 配置模式的首词。这些命令在配置模式下执行（``set``/``delete`` 需要 ``commit``
#: 才生效；``commit`` 自己就是提交）。
_PICOS_CONFIG_FIRST_WORDS = frozenset(
    {"set", "delete", "commit", "rollback", "discard", "abort", "edit", "rename"}
)

#: 查物理口 up/down 用这条。它是**原生模式**命令，进配置模式反而要加 ``run``
#: 前缀，所以这里不带 ``run``——由 ``classify_picos_mode`` 决定怎么包。
DEFAULT_PICOS_PORT_CHECK_COMMAND = "show interface brief"

#: 物理口名的形状：``ge-1/1/1`` / ``xe-1/1/1`` / ``te-1/1/1`` / ``ce-1/1/1``。
#: 前缀集合取自真机与 PicOS 文档（ge/xe/te/ce），另外把 fa/gi 加进来兼容
#: 通用命名。**故意不匹配** ``ae1`` / ``vlan10`` / ``lo``：聚合口与逻辑口没有
#: 物理链路状态，强行要求它们「up」只会制造假失败；聚合口的成员口是否需要
#: 另外校验，见模块 docstring 里写明的边界。
_PHYSICAL_PORT_RE = re.compile(
    r"^(?:ge|xe|te|ce|et|fa|gi)-\d+(?:/\d+){1,3}$", re.IGNORECASE
)

#: 「看起来像端口、但不是我能确认的写法」。单独探测它的原因见
#: ``unsupported_port_tokens`` 的 docstring：静默跳过一道保护，比没有这道保护更危险。
#:
#: 这里刻意把**区间**（``ge-1/1/1-4``）与**逗号列表**（``ge-1/1/1,ge-1/1/5``）也算
#: 进「像端口」：它们确实是端口写法，只是 PicOS 不认。认成「像端口」才能被拒，
#: 认不出来就会被当成「这条命令与物理口无关」而放过去——那正是这道闸最不该有的样子。
_PORT_ITEM = r"[A-Za-z]{2,4}-?\d*(?:/\d+){1,3}(?:-\d+)?"
#: 末尾逗号也算「像端口」（``ge-1/1/1,``）——那通常是被截断的列表，同样不能静默放过。
_PORT_LIKE_RE = re.compile(rf"^{_PORT_ITEM}(?:,{_PORT_ITEM})*,?$")


def strip_pager_noise(text: str) -> str:
    """去掉分页器与终端控制噪声，返回「像配置内容」的文本。

    为什么要洗：``show`` 类命令经非交互 ssh 下发时，设备可能仍在按终端宽度分页，
    输出里会夹 ``--More--``、退格、ANSI 颜色码，``\\r`` 还会把行尾覆盖成半截。
    这些东西混进快照，前后 diff 会把「同一份配置」算成一堆改动，结论就全错了。
    这里只做「删除明确是噪声的字符」，不猜语义、不补内容。
    """
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    # ANSI  CSI 序列（颜色、清屏、光标移动）与 OSC 序列
    cleaned = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", cleaned)
    cleaned = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", cleaned)
    # 分页提示的几种常见外观：--More--、-- More --、(more)、<--- More --->
    lines: list[str] = []
    for line in cleaned.split("\n"):
        stripped = re.sub(r"^[\s\x08]*(?:--+|-+)?\s*more\s*(?:--+|-+)?[\s\x08]*$", "", line, flags=re.I)
        stripped = re.sub(r"<\s*-+\s*more\s*-+\s*>", "", stripped, flags=re.I)
        stripped = re.sub(r"\(\s*more\s*\d*%\s*\)", "", stripped, flags=re.I)
        # 退格符是分页器/编辑器的残留，直接丢掉（它不是配置内容的一部分）
        stripped = stripped.replace("\x08", "")
        lines.append(stripped.rstrip())
    return "\n".join(lines)


def extract_picos_config_lines(text: str) -> str:
    """从 ``cli -c`` 的整段回显里抽出「配置行」，丢掉协议噪声。

    为什么必须抽：``cli -c`` 的回显是**整段会话**，包含

    * 握手横幅：``Synchronizing configuration...OK.`` / ``Welcome to PICOS``
    * 每步回显：``Execute command: configure.`` / ``Entering configuration mode.``
    * 每步后的提示符行：``admin@PICOS> `` / ``admin@PICOS# ``

    这些内容每次调用都出现、且含时间无关的固定文本，如果直接拿去 diff，
    「配置没变」也会算出一堆改动。真机实测的配置行只有两种形状：

    * 已提交：``    set vlans vlan-id 95``（前导 4 空格）
    * 未提交：``>   set vlans vlan-id 95``（前导 ``>`` 是「未提交」标记）

    所以判定规则是：去掉前导 ``>`` 与空白后，以 ``set `` 或 ``delete `` 开头。
    这是**白名单**而不是「排除提示符」，因为漏掉一行配置会把差异算错，而多留一行
    噪声只影响可读性——宁可偏向保守（漏报差异只是少信息，误报差异会误导决策，
    但白名单不会误报）。

    实测例外：``delete`` 的输出是 ``}`` + ``OK`` 这种交互式回显，不含 ``delete``
    行本身，所以删除操作在快照里表现为「那一行不见了」，正是 diff 想要的效果。
    """
    kept: list[str] = []
    for raw in strip_pager_noise(text).split("\n"):
        line = raw.strip()
        # 去掉未提交标记（可能连续出现）
        while line.startswith(">"):
            line = line[1:].strip()
        if line.startswith("set ") or line.startswith("delete "):
            kept.append(line)
    return "\n".join(kept)


def extract_physical_ports(command: str) -> list[str]:
    """从一条配置命令里挑出它**直接操作**的物理口名，按出现顺序去重。

    为什么要专门抽这一步：用户的要求是「配物理口之前必须先确认这个口是 up 的」，
    而 ``set`` 命令里端口名出现的位置并不固定——``set interface gigabit-ethernet
    ge-1/1/1 family ...`` 里它在第 4 个词，``set protocols spanning-tree pvst vlan
    10 interface ge-1/1/1 path-cost 100`` 里它在第 7 个词。按位置取会漏，所以
    对每个词用 ``_PHYSICAL_PORT_RE`` 全量匹配。

    只认单个口 ``xx-N/N/N``。区间 ``ge-1/1/1-4`` 与逗号列表 ``ge-1/1/1,ge-1/1/2``
    **故意不认、也不展开**：真机 PicOS 本身就拒绝这两种写法（``set`` 回
    ``argument ... is not valid``、``delete`` 回 ``syntax error``），替它拆成单口
    改变不了结局，只是凭空多一层猜测。它们会被 ``unsupported_port_tokens`` 挑出来
    拒绝——既不静默跳过这道闸，也不假装支持一个设备不支持的写法。

    只认 ``xx-N/N/N`` 形状：``ae1`` / ``vlan10`` / ``lo`` 这些没有物理链路状态
    （或状态由别的对象决定），把它们也算进来会让「配聚合口」永远被假失败挡住。
    """
    ports: list[str] = []

    for token in (command or "").split():
        # 命令里可能带引号或末尾标点（``"ge-1/1/1"``、``ge-1/1/1;``），先剥掉。
        cleaned = token.strip("\"'`;()[]")
        if cleaned and _PHYSICAL_PORT_RE.match(cleaned) and cleaned not in ports:
            ports.append(cleaned)
    return ports


def unsupported_port_tokens(command: str) -> list[str]:
    """挑出「看起来像端口、但 ``extract_physical_ports`` 不认识」的写法。

    为什么需要它：``extract_physical_ports`` 抽不出端口时，端口 up 校验会**整段
    跳过**。这在一个子集上是对的（配 VLAN 本来就不该查口），但如果是「命令确实
    点名了一个物理口、只是写法我不认识」（例如别的厂商风格 ``Gi1/1/1``，或 PicOS
    不支持的区间 ``ge-1/1/1-4``、逗号列表 ``ge-1/1/1,ge-1/1/2``），就会变成
    「闸看起来在、其实没生效」。返回非空时调用方应当拒绝下发。

    判据故意保守：只要 token 形如「字母+数字段、可带 ``/``、可带 ``-N`` 区间、
    可用逗号连多个」，而严格正则又不认，就当可疑。宁可让调用方多拒绝一次
    （信息里写明哪个写法不认识），也不要静默放行。
    """
    suspicious: list[str] = []
    for token in (command or "").split():
        cleaned = token.strip("\"'`;()[]")
        if not cleaned:
            continue
        if _PHYSICAL_PORT_RE.match(cleaned):
            continue
        if _PORT_LIKE_RE.match(cleaned) and cleaned not in suspicious:
            suspicious.append(cleaned)
    return suspicious


def parse_interface_status(text: str) -> dict[str, str]:
    """从 ``show interface brief`` 的表里解析出 ``{端口: up|down}``。

    只做一件事：把「设备怎么描述端口状态」翻译成两个小写值。表结构在真机上是
    7 列（``Interface / Management / Status / Flow Control / Duplex / Speed /
    Description``），但列宽会随描述文字变化，所以**不按列位置硬切**，而是：
    跳过表头与 ``-----`` 分隔行，取每行第一个词当端口名、在整行里找 ``up`` /
    ``down`` 这类状态词。

    为什么不用「第 3 列」：真机上描述为空时行尾会被 rstrip 掉，但列之间仍是多个
    空格；描述非空时描述里也可能出现 ``Down`` 字样（例如 "link down for maintenance"）。
    先按词定位、遇到歧义就取**靠前的**一个更稳——``Status`` 列永远在描述之前。

    解析不出来的行直接跳过，不猜。返回空 dict 表示「一条也没解析出来」，调用方
    必须把它当失败处理（拿不到状态就不该往下配）。
    """
    statuses: dict[str, str] = {}
    header_seen = False
    for raw in strip_pager_noise(text).split("\n"):
        line = raw.strip()
        if not line:
            continue
        if set(line) <= set("- "):
            continue
        words = line.split()
        if not words:
            continue
        first = words[0].lower()
        if first == "interface":
            header_seen = True
            continue
        # 真机上 40G/100G 口会带一个括号别名，形如 ``te-1/1/1(49)``——括号里是
        # 内部端口号。直接把整个词拿去匹配正则必然失败，那一行就会被跳过；跳过
        # 的后果不是「少一条信息」，而是调用方查不到这个口的状态、把它当未知而
        # 拒绝下发，于是一个明明是 up 的口永远配不上去。所以先剥掉括号后缀。
        port_name = words[0].split("(", 1)[0].strip()
        if not _PHYSICAL_PORT_RE.match(port_name):
            continue
        state = ""
        for word in words[1:]:
            lowered = word.strip(",;").lower()
            if lowered in {"up", "down"}:
                state = lowered
                break
            # ``admin-down`` / ``err-disabled`` 这类也当 down：只要不是明确 up，
            # 就不该放行配置。``*down`` 前面的星号是「非管理性 down」标记。
            if lowered.lstrip("*").endswith("down") or lowered in {
                "disabled",
                "err-disabled",
                "notconnect",
            }:
                state = "down"
                break
        if state:
            statuses[port_name] = state
    # header_seen 只是为了让「完全没有表头」这种异常输出更容易在调试时被发现；
    # 这里不因为缺表头就丢弃已解析到的行——某些版本会省略表头。
    _ = header_seen
    return statuses


def classify_picos_mode(command: str) -> str:
    """判断一条命令应该在哪个 PicOS 模式下执行。

    只按**命令首词**判断，不看上下文——因为上下文（当前在哪个模式）是由本模块
    自己控制的，调用方给的永远是一条「按它自己的语义该去哪」的命令。判断顺序
    有讲究：``run show`` 必须先进配置模式（``run`` 只在配置模式有意义），
    ``show | display set`` 又要留在配置模式但**不能**加 ``run``，这两条例外都
    在下面显式处理，不能靠「以 show 开头就算原生模式」这种粗规则。
    """
    text = " ".join((command or "").split())
    if not text:
        return PICOS_MODE_NATIVE
    lowered = text.lower()

    # 例外一：show | display set 系（配置模式下执行，但不加 run）
    if re.match(r"^(?:show|display)\b[^|]*\|\s*display\s+set\b", lowered):
        return PICOS_MODE_CONFIG
    # 例外二：run 前缀（配置模式专属）
    if lowered.startswith("run "):
        return PICOS_MODE_CONFIG
    # 显式模式切换命令本身归到目标模式，方便调用方写「进配置模式做点事」
    if lowered in {"configure", "configure terminal", "conf t"}:
        return PICOS_MODE_CONFIG
    if lowered in {"start shell sh", "start shell", "shell"}:
        return PICOS_MODE_LINUX

    first = lowered.split(" ", 1)[0]
    if first in _PICOS_CONFIG_FIRST_WORDS:
        return PICOS_MODE_CONFIG
    if first in _PICOS_LINUX_FIRST_WORDS:
        return PICOS_MODE_LINUX
    # 剩下的按只读 CLI 命令处理：原生模式下 show/clear/ping 直接可用；
    # 万一调用方给的是本模块没见过的写命令，原生模式会把它当成非法命令报错，
    # 不会静默改配置——这是「猜错也要往安全一侧错」的取舍。
    return PICOS_MODE_NATIVE


def check_picos_command(command: str) -> str | None:
    """校验一条 PicOS 命令文本，返回拒绝理由，``None`` 表示通过。

    与 ``check_writable_command`` 的区别：Linux 模式里 ``|`` 和 ``>`` 是正常用法
    （``tail ... | grep``、``-w /tmp/x.pcap``），不能一并禁掉；真正要挡的是能把
    命令拆成多条、或跳出当前 CLI 语境的东西（``;``、``&&``、``$(``、反引号、
    换行）。因为这些命令最终仍要经系统 ssh 下发，多一条命令就是多一次未经审计
    的写操作。
    """
    text = command or ""
    if not text.strip():
        return "命令为空"
    for token in (";", "&&", "||", "`", "$(", "\x00", "\n", "\r"):
        if token in text:
            return f"命令里出现 {token!r}（会把一条命令拆成多条，绕过逐条审计）"
    return None


def build_picos_script(
    mode: str,
    commands: Sequence[str],
    *,
    cli_entry: str = "",
    login_shell: str = PICOS_LOGIN_SHELL_BASH,
) -> str:
    """把「某个模式下的一串命令」拼成一段可直接下发的脚本。

    ``login_shell`` 说明**登录后已经落在哪个语境**，它决定要不要再加一层
    ``cli -c``：

    * ``bash``（默认）：ssh 登录落在 Linux bash。真机实测（2026-11-26，
      S3410-48TS-P / PicOS 9.8.7）：``admin`` 的登录 shell 是 ``/bin/bash``，
      PicOS CLI 必须通过设备上的 ``/usr/bin/cli`` 启动。
    * ``cli``：登录后**直接就是 PicOS 原生 CLI**（`/etc/passwd` 里 shell 字段
      是 ``/pica/bin/pica_sh`` 的账号，例如真机上的 ``guest``）。这时设备已经在
      CLI 里了，再套一层 ``cli -c`` 只会得到 "cli: not found"。

    为什么这个参数必须显式给而不是自动猜：登录语境的判定要靠一次探测（真机验证
    过 ``echo`` 可以当探针——PicOS CLI 不认 ``echo``，bash 认），那是**另一次
    设备交互**；把它塞进每条命令的构建路径会让「构建脚本」这个纯函数变成要联网
    的动作，测试也得跟着连设备。所以判定交给调用方一次，构建保持纯函数。

    **注意**：平台 ``ShellRunner`` 固定用 ``bash -lc`` 包装远端命令（见
    ``_exec.py``）。如果登录 shell 真是 ``pica_sh``，那个包装本身就会先失败，
    此时 ``login_shell="cli"`` 需要配一个不加 bash 包装的执行通道才有意义；
    本模块只负责把脚本拼对，不负责改执行通道。

    **真机实测决定了下发通道**：

    * ``printf '%s\\n' <逐行> | cli``（用 stdin 喂多行）**只回显提示符，不执行
      命令**——这条通道是死的，早期版本按它设计，真机上一条配置都下不去。
    * ``cli -c "<cmd1>; <cmd2>; <cmd3>"`` **可用，且分号之间保持模式状态**：
      ``cli -c "configure; set vlans vlan-id 99; show | display set; exit discard"``
      实测正确进模式、执行、退出。
    * ``-c`` 里放**真实换行无效**（``syntax error, expecting 'exclusive'``），
      只有分号分隔有效；多个 ``-c`` 参数也会被拼成一条而失败。

    Linux 模式（bash 登录时）**不加** ``cli`` 包装：登录 shell 本来就是 bash，
    直接跑命令即可。早期版本写 ``start shell sh`` 是错的——那是 PicOS CLI 内部的
    切换命令，``cli -c "start shell sh; uname -m"`` 实测 ``uname`` 仍报
    ``unknown command``，因为 ``-c`` 的每条命令都在同一个 CLI 解析器里。

    为什么模式切换写死在脚本里：一次 ssh 会话拿不到提示符反馈，只能靠「进模式
    命令 + 退出命令」把边界框住，让下一条命令一定落在预期模式里。
    """
    if login_shell not in PICOS_LOGIN_SHELLS:
        raise ValueError(
            f"未知的登录语境: {login_shell!r}（可选 {', '.join(PICOS_LOGIN_SHELLS)}）"
        )
    lines: list[str] = []

    if mode == PICOS_MODE_CONFIG:
        lines.append("configure")
        lines.extend(str(c).strip() for c in commands if str(c).strip())
        # exit discard：走到这里说明这串命令没有以 commit 收尾（有 commit 时
        # commit 已在 commands 里）。用 discard 而不是 exit，是为了让「没提交的
        # 改动」明确作废，而不是留在设备上成为第三种状态。
        last = lines[-1].strip().lower() if lines else ""
        if not (last == "commit" or last.startswith("commit ")):
            lines.append("exit discard")
        else:
            lines.append("exit")
    elif mode == PICOS_MODE_LINUX:
        if login_shell == PICOS_LOGIN_SHELL_CLI:
            # 登录在 PicOS CLI 时，要先进 Linux shell 才能跑 shell 命令；
            # 这时 `start shell sh` 是**必需**的，不能像 bash 登录那样剔掉。
            body = [
                str(c).strip()
                for c in commands
                if str(c).strip() and str(c).strip().lower() != "exit"
            ]
            if not body:
                raise ValueError("Linux 模式下没有可执行命令")
            return "\n".join(["start shell sh", *body, "exit"])
        # 去掉可能被调用方顺手写进来的模式切换命令：登录已在 bash，
        # `start shell sh` 在这里只会变成 "start: not found"。
        body = [
            str(c).strip()
            for c in commands
            if str(c).strip()
            and str(c).strip().lower() not in {"start shell sh", "start shell", "shell", "exit"}
        ]
        if not body:
            raise ValueError("Linux 模式下没有可执行命令（模式切换命令已被剔除）")
        return "\n".join(body)
    elif mode == PICOS_MODE_NATIVE:
        lines.extend(str(c).strip() for c in commands if str(c).strip())
        if not lines:
            raise ValueError("原生模式下没有可执行命令")
    else:
        raise ValueError(f"未知的 PicOS 模式: {mode!r}（可选 {', '.join(PICOS_MODES)}）")

    if login_shell == PICOS_LOGIN_SHELL_CLI:
        # 已经在 CLI 里：逐行喂给 pica_sh 即可，不能再套 `cli -c`。
        # 用换行而不是分号：分号是 `-c` 参数里的串联约定，交互式 CLI 的
        # 每条命令本来就以换行为界（真机 `-c` 内部换行无效，正是因为它把
        # 整串当一个命令行解析）。
        return "\n".join(lines)

    entry = (cli_entry or DEFAULT_PICOS_CLI_ENTRY).strip()
    # 分号是唯一被真机接受的串联符；shlex.quote 保证整串作为单个参数传给 -c。
    return f"{entry} -c {shlex.quote('; '.join(lines))}"


def _plan_picos_blocks(
    commands: Sequence[str], *, auto_commit_rollback: bool = True
) -> list[dict[str, Any]]:
    """把命令序列切成「连续同模式」的块，并标注哪些块补了 commit。

    为什么要分块而不是逐条下发：每次进/出模式都是设备上的一次状态切换，
    逐条下发会让 10 条配置变成 20 多条命令；更重要的是，同模式的多条命令共用
    一次 ``configure``，具备原子性外观——中途失败时「这一块整体没提交」是可
    解释的状态，比「提交到第 7 条」更好收拾。
    """
    blocks: list[dict[str, Any]] = []
    for raw in commands:
        command = " ".join(str(raw).split())
        if not command:
            continue
        mode = classify_picos_mode(command)
        if (
            blocks
            and blocks[-1]["mode"] == mode
            and not blocks[-1].get("sealed")
        ):
            blocks[-1]["commands"].append(command)
        else:
            blocks.append({"mode": mode, "commands": [command], "auto_commit": False})

    for block in blocks:
        if block["mode"] != PICOS_MODE_CONFIG:
            continue
        if not auto_commit_rollback:
            continue
        has_rollback = any(
            c.lower().startswith("rollback") for c in block["commands"]
        )
        has_commit = any(
            c.lower() == "commit" or c.lower().startswith("commit ")
            for c in block["commands"]
        )
        if has_rollback and not has_commit:
            # rollback 不 commit 等于什么都没做（PicOS 语义），调用方说「回滚」
            # 的意图里就包含「让它生效」，所以这里补一条 commit 并显式记进审计，
            # 让人看得见「有一条不是你要的、是我补的」。
            block["commands"].append("commit")
            block["auto_commit"] = True
            block["auto_commit_reason"] = "rollback"
    return blocks


def _plan_picos_batches(
    commands: Sequence[str],
    *,
    auto_commit_rollback: bool = True,
    batch_size: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """把命令切成多批并分块，返回 ``(blocks, batch_count)``。

    为什么要分批而不是拒绝超长清单：一次下发几百条配置是真实用法（整台设备
    的 VLAN 表、一批端口配置）。原来的做法是超过 200 条直接 ``INVALID_PARAMS``
    把清单打回去，让调用方自己拆成多次调用——但拆分时需要「每批各自 commit」
    这个关键约束，调用方并不知道，拆错了就是前一批静默丢失。

    分批**必须**补 commit（``_PICOS_BATCH_COMMIT``）：第 1 批的脚本执行完会
    ``exit discard``，未提交的改动随连接一起消失；第 2 批再 commit 也补不回
    第 1 批。所以只要发生分批，每个含写命令的 config 块都要有 commit 兜底，
    且原因单独标成 ``"batch"``（与 rollback 自动补的 commit 区分开，审计里
    能看出「这条是我为了分批补的」）。
    """
    if batch_size is None:
        batch_size = env_int("BUGFIX_MAX_PICOS_COMMANDS", MAX_PICOS_COMMANDS)
    size = max(1, int(batch_size))
    batches = [list(commands[i : i + size]) for i in range(0, len(commands), size)]
    if not batches:
        return [], 0

    multi = len(batches) > 1
    blocks: list[dict[str, Any]] = []
    for batch_index, batch in enumerate(batches, start=1):
        batch_blocks = _plan_picos_blocks(
            batch, auto_commit_rollback=auto_commit_rollback
        )
        if multi:
            # 必须逐块判、逐块补，不能只看「整批里有没有 commit」。
            # 一个 batch 内部会按模式切块：200 条 set 中间夹一条 show version
            # 就会切成 config / native / config 三块。这时若只给最后一个
            # config 块补 commit，前面那块收尾是 exit discard —— 里面几十条
            # set 一条都不会留在设备上，而 outputs 会报它们全部 applied。
            # 这跟批级别的丢弃是同一个机制，只是发生在块级别。
            for block in batch_blocks:
                if block["mode"] != PICOS_MODE_CONFIG:
                    continue
                # 纯读的 config 块（例如只有 show | display set）不要补 commit：
                # 那会把它从「看一眼」变成「提交一次」，属于自己制造写操作。
                if not any(
                    _picos_command_is_write(c) for c in block["commands"]
                ):
                    continue
                # 块里已有 commit 的不重复追加 —— 但判据必须是「最后一条
                # commit 之后还有没有写命令」，不能只看「块里出现过 commit」。
                # 反例（真会被写出来）：`set A; commit; set B; set C`，块里
                # 有 commit 却只覆盖了 A，B/C 仍是未提交状态，块收尾
                # exit discard 一样把它们丢掉。所以只有「末尾就是 commit」
                # 这种才跳过。
                tail_start = 0
                for pos, cmd in enumerate(block["commands"]):
                    lowered = cmd.lower()
                    if lowered == "commit" or lowered.startswith("commit "):
                        tail_start = pos + 1
                if not any(
                    _picos_command_is_write(c)
                    for c in block["commands"][tail_start:]
                ):
                    continue
                block["commands"].append(_PICOS_BATCH_COMMIT)
                block["auto_commit"] = True
                block["auto_commit_reason"] = "batch"
        for block in batch_blocks:
            block["batch"] = batch_index
        blocks.extend(batch_blocks)
    return blocks, len(batches)


def _picos_output_rejected(text: str, *, strict: bool = False) -> str | None:
    """输出里是否出现「设备拒绝了这条命令」的迹象，返回命中的模式串。

    ``strict=True`` 只用「语法/命令解析失败」这一类强信号，丢掉 ``error:`` /
    ``% error`` 这种在正常业务输出里也会出现的泛化串。为什么需要这个开关：
    文本判定本质是启发式，而 CLI 的**只读输出是不可控的**——``show`` 打印的
    某条日志、某个计数字段里就可能带 ``error:``。对只读路径宁可漏判（那是
    少一层校验），也不要误判（那会让「看一眼」变成假故障）。
    """
    lowered = (text or "").lower()
    for pattern in _PICOS_REJECT_PATTERNS:
        if strict and pattern in _PICOS_REJECT_SOFT_PATTERNS:
            continue
        if pattern in lowered:
            return pattern
    return None


def _picos_command_is_write(command: str) -> bool:
    """这条命令会不会改设备状态。

    ``rollback`` / ``commit`` / ``set`` / ``delete`` 都算写；``discard`` 也会动
    未提交缓冲区，按写处理更保守。判断用首词，和 ``classify_picos_mode`` 同源，
    避免两处规则漂移。
    """
    lowered = " ".join((command or "").split()).lower()
    if not lowered:
        return False
    if lowered.startswith("run "):
        return False
    first = lowered.split(" ", 1)[0]
    return first in {"set", "delete", "commit", "rollback", "discard", "abort"}


def _save_picos_session(
    cap: BaseCapability,
    ctx: CapabilityContext,
    name: str,
    *,
    mode: str,
    script: str,
    result: ExecResult,
    summary: str,
    meta: dict[str, Any] | None = None,
) -> EvidenceRef:
    """把「一个模式块的脚本 + 它拿回来的输出」整体落成证据。"""
    body = (
        f"$ [{mode}] {script}\n"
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
            "mode": mode,
            "script": script,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            **(meta or {}),
        },
    )


class SwitchPicosCap(BaseCapability):
    """PicOS 多模式驱动：给命令字符串，自动选模式、拼脚本、下发、留证据。

    调用方只写「要做什么」，不写「怎么进模式」::

        commands:
          - set vlans vlan10 vlan-id 10
          - set vlans vlan10 vlan-id 20     # 与上一条同模式，合进同一个 configure
          - commit
          - run show vlans                  # 自动进配置模式并补 run
          - show | display set              # 配置模式、但不补 run
          - sudo tcpdump -c 5 -i swp1 -n    # 自动进 Linux shell

    安全边界与 ``switch.configure`` 完全一致（dry_run 默认开、confirm 令牌、
    device 必填、前后快照、失败即停不回滚），只是下发粒度从「一条命令」变成
    「一个模式块」。块内失败时整块视为未提交，已成功下发的块数记进
    ``applied_blocks``，供人判断下一步。

    ``stop_on_error``（默认 ``true``）可以关掉「失败即停」：置 ``false`` 时某块
    失败后仍继续下发后续块，适合「一揽子独立配置、允许逐条失败」的场景。
    这时 ``outputs.stop_on_error``、``outputs.failed_blocks`` 与摘要都会明说
    「没停」，因为继续跑往往意味着后续块的 ``commit`` 会把失败块的半截配置一起
    提交——操作者必须知道设备上多了什么。
    """

    name = "switch.picos"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        # ---- 1. 解析参数 + 在碰设备之前完成全部校验（fail closed）
        try:
            timeout = resolve_timeout(
                params, env_int("BUGFIX_SWITCH_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
            )
            dry_run = _as_bool(params.get("dry_run"), default=True)
            want_snapshot = _as_bool(params.get("snapshot"), default=True)
            auto_commit_rollback = _as_bool(
                params.get("auto_commit_rollback"), default=True
            )
            stop_on_error = _as_bool(params.get("stop_on_error"), default=True)
            # 物理口 up 前置校验默认开：这是「源头排除物理层问题」的那道闸，
            # 默认关掉等于让最需要它的场景（人忘了配参数）刚好没有保护。
            require_ports_up = _as_bool(params.get("require_ports_up"), default=True)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        raw_commands = params.get("commands")
        if raw_commands is None:
            raw_commands = params.get("command")
        if raw_commands is None:
            raw_commands = params.get("cmd")
        if isinstance(raw_commands, str):
            candidates: list[Any] = [raw_commands]
        elif isinstance(raw_commands, (list, tuple)):
            candidates = list(raw_commands)
        else:
            candidates = []
        commands = [" ".join(str(c).split()) for c in candidates if str(c).strip()]
        if not commands:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "switch.picos 需要 commands 参数（至少一条命令字符串，不需要写模式前缀）",
            )
        # 超过 MAX_PICOS_COMMANDS 不再拒绝，改为下面自动分批（每批各自 commit）。
        # 拒绝的话调用方得自己拆，而「每批必须 commit」这条约束他不知道，
        # 拆错了就是前面几批静默丢弃。

        for command in commands:
            reason = check_picos_command(command)
            if reason:
                return CapabilityResult.failure(
                    "UNSAFE_COMMAND",
                    f"拒绝下发命令 {command!r}：{reason}",
                    rejected_command=command,
                )

        has_write = any(_picos_command_is_write(c) for c in commands)
        device = str(params.get("device") or "").strip()
        if has_write and not device:
            # 只读命令不需要设备锁（不担心并发），写命令没有 device 就没有互斥，
            # 这条拒绝的理由与 switch.configure 相同，故复用同一段措辞。
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "命令里包含写操作（set/delete/commit/rollback），params.device 必须非空："
                "引擎只在 device 存在时才抢设备独占锁（engine.py:_acquire_device）",
            )

        if has_write:
            # 只读命令不查锁：看一眼状态是最安全的动作，不该因为别人在跑回归就被卡住。
            conflict = _device_lock_conflict(ctx, device)
            if conflict is not None:
                return conflict

        cli_entry = str(params.get("cli_entry") or "").strip()
        if cli_entry:
            reason = check_picos_command(cli_entry)
            if reason:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    f"cli_entry 非法：{reason}",
                    rejected_command=cli_entry,
                )

        # 登录后落在哪个语境，由账号的 shell 字段决定，不能假定一定是 bash。
        login_shell = str(params.get("login_shell") or PICOS_LOGIN_SHELL_BASH).strip().lower()
        if login_shell not in PICOS_LOGIN_SHELLS:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"login_shell 只能是 {PICOS_LOGIN_SHELL_BASH} 或 "
                f"{PICOS_LOGIN_SHELL_CLI}，收到 {login_shell!r}。"
                f"它说的是「ssh 登录后已经在哪个语境」，由账号的 shell 字段决定："
                f"shell 为 /bin/bash 的账号填 bash（默认），"
                f"shell 为 /pica/bin/pica_sh 的账号填 cli",
            )

        snapshot_command = str(
            params.get("snapshot_command") or DEFAULT_PICOS_SNAPSHOT_COMMAND
        ).strip()
        reason = check_picos_command(snapshot_command)
        if reason:
            return CapabilityResult.failure(
                "INVALID_PARAMS", f"snapshot_command 非法：{reason}"
            )

        port_check_command = str(
            params.get("port_check_command") or DEFAULT_PICOS_PORT_CHECK_COMMAND
        ).strip()
        reason = check_picos_command(port_check_command)
        if reason:
            return CapabilityResult.failure(
                "INVALID_PARAMS", f"port_check_command 非法：{reason}"
            )

        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        blocks, batch_count = _plan_picos_batches(
            commands, auto_commit_rollback=auto_commit_rollback
        )
        plan = [c for block in blocks for c in block["commands"]]
        digest = plan_digest_of(plan)
        writes = [c for c in plan if _picos_command_is_write(c)]

        # 本次真正要动的物理口。只从**写命令**里取：只读的 ``show interface``
        # 也带端口名，但它不改任何东西，没有理由因为那个口 down 就拒绝「看一眼」。
        target_ports: list[str] = []
        suspicious: list[str] = []
        for command in writes:
            for port in extract_physical_ports(command):
                if port not in target_ports:
                    target_ports.append(port)
            if require_ports_up:
                for token in unsupported_port_tokens(command):
                    if token not in suspicious:
                        suspicious.append(token)

        # 写命令里有「像端口但我不认识的写法」时直接拒绝，而不是当成「这条命令
        # 不涉及物理口」放过去。区别在于：配 VLAN 那种命令本来就没有端口 token，
        # 而 `Gi1/1/1` 这种是**有**端口、只是语法不是我认的那种——放过去等于让
        # 端口闸在一个子集上静默失效，而用户以为它在生效。
        if suspicious:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "写命令里有无法识别的端口写法："
                f"{', '.join(suspicious)}。当前只支持单个口，形如 ge-1/1/1"
                "（前缀 ge-/xe-/te-/ce-/et-/fa-/gi- 之一 + 短横线 + N/N/N）。"
                "区间（ge-1/1/1-4）与逗号列表（ge-1/1/1,ge-1/1/2）这类型号本身"
                "不认，请改成每个口一条命令后重试。"
                "无法确认它指的是哪个物理口，就不能确认那些口是 up，"
                "故不下发。若确实不需要端口校验，显式传 require_ports_up: false。",
                ports=target_ports,
                unsupported=suspicious,
            )

        outputs_base: dict[str, Any] = {
            "device": device,
            "cli_entry": cli_entry,
            "login_shell": login_shell,
            "plan_digest": digest,
            "batches": batch_count,
            "ports": target_ports,
            "require_ports_up": require_ports_up,
            "blocks": [
                {
                    "mode": b["mode"],
                    "commands": list(b["commands"]),
                    "auto_commit": b["auto_commit"],
                    # 分批补的 commit 与 rollback 补的 commit 都叫 auto_commit，
                    # 但原因不同，审计里要能分开看。
                    "auto_commit_reason": b.get("auto_commit_reason", ""),
                    "batch": b.get("batch", 1),
                }
                for b in blocks
            ],
            "write_commands": writes,
        }

        # ---- 2. dry-run：只交付「会怎么下发」，不碰设备
        if has_write and dry_run:
            plan_text = "\n".join(
                _render_picos_plan(
                    blocks,
                    cli_entry=cli_entry,
                    login_shell=login_shell,
                    ports=target_ports,
                    require_ports_up=require_ports_up,
                )
            )
            ev = self.save_text(
                ctx,
                _ARTIFACT_PICOS_PLAN,
                plan_text + "\n",
                EvidenceType.REPORT,
                summary="PicOS 配置计划（dry-run，未下发）",
                meta={"device": device, "plan_digest": digest, "dry_run": True},
            )
            return CapabilityResult(
                ok=True,
                summary=(
                    f"dry-run：{len(blocks)} 个模式块 / {len(plan)} 条命令待下发"
                    f"（写命令 {len(writes)} 条"
                    + (f"，分 {batch_count} 批、每批各自 commit" if batch_count > 1 else "")
                    + f"），计划指纹 {digest[:16]}；"
                    # dry-run 不连设备（那是它的价值：不产生任何副作用），所以这里
                    # 只说「正式下发时会先校验这些口」，不要把校验说成已经做过。
                    + (
                        f"正式下发前会先校验物理口 {', '.join(target_ports)} 是否 up；"
                        if require_ports_up and target_ports
                        else ""
                    )
                    + "确认无误后加 dry_run: false 与 confirm: APPLY"
                ),
                outputs={
                    **outputs_base,
                    "dry_run": True,
                    "applied": False,
                    "applied_blocks": 0,
                    "total_blocks": len(blocks),
                    "committed": False,
                    "batches": batch_count,
                    "plan_artifact": ev.meta["rel_path"],
                    "evidence": [ev.meta["rel_path"]],
                },
                evidence=[ev],
                exit_code=0,
            )

        # ---- 3. confirm 令牌
        if has_write and not _confirm_ok(str(params.get("confirm") or ""), digest):
            return CapabilityResult.failure(
                "CONFIRM_REQUIRED",
                "命令里包含写操作，dry_run=false 需要 confirm 令牌："
                "confirm: APPLY（人工授权）或本次计划指纹前 16 位",
                plan_digest=digest,
            )

        # ---- 4. 物理口 up 前置校验
        # 用户要求：配物理口之前必须先确认物理口是 up 的，从源头排除「其实是
        # 链路没通，却被当成软件问题去分析」。这道闸放在 confirm 之后、快照之前：
        # 放在 confirm 之前会让 dry-run 也去连设备（没必要），放在快照之后则会在
        # 一个已知不可用的口上白采一次快照。
        #
        # 只检查**写命令直接点名**的物理口。命令里没有物理口（配 VLAN、配 L3
        # 接口、配聚合口）时不查——那些对象没有物理链路状态，硬要求 up 只会
        # 制造假失败，反而促使人去关掉这道闸。
        port_evidence: EvidenceRef | None = None
        port_status: dict[str, str] = {}
        if has_write and require_ports_up and target_ports:
            port_status, port_evidence, port_failure = self._check_ports_up(
                ctx,
                runner,
                ports=target_ports,
                command=port_check_command,
                timeout=timeout,
                device=device,
                cli_entry=cli_entry,
                login_shell=login_shell,
                artifact_name=_ARTIFACT_PICOS_PORT_CHECK,
            )
            if port_failure is not None:
                # 拿不到状态、或有关口 down：一条配置都不下发。这是「在源头挡」
                # 的含义——不是为了报告问题，而是为了不让问题被配置噪声掩盖。
                return port_failure

        # ---- 5. 变更前快照
        # 注：这里**没有**幂等跳过（2026-11-26 按用户要求摘掉）。原来的判定读的是
        # 本节点自己落盘的审计文件，同一 run 换个节点就看不见，跨 run 更看不见，
        # 所以它只能挡住「同一个节点重跑」，却容易被当成「整条链路幂等」。一个
        # 只在窄条件下成立的保护，比明确没有保护更容易被误信。要真幂等，得先有
        # 跨 run 的持久账本（那是 db 层的事，不在本模块）。
        evidence: list[EvidenceRef] = []
        if port_evidence is not None:
            # 端口状态检查是关键判据：它证明「下发前这些口确实是 up 的」，
            # 也证明这次为什么没下发。必须进证据链，不能只留在返回值里。
            evidence.append(port_evidence)
        before_text = ""
        before_sha = ""
        # 必须先初始化：want_snapshot=false 时下面的快照分支整段跳过，
        # 后面 diff 判断要读它（否则 UnboundLocalError）。
        before_ev: EvidenceRef | None = None
        if has_write and want_snapshot:
            before_text, before_ev, snap_failure = self._snapshot(
                ctx,
                runner,
                command=snapshot_command,
                timeout=timeout,
                device=device,
                cli_entry=cli_entry,
                login_shell=login_shell,
                artifact_name=_ARTIFACT_PICOS_BEFORE,
                label="变更前",
            )
            if snap_failure is not None:
                # 没有可信基线就不动设备：这是「复现现场不被无意义破坏」的底线。
                return snap_failure
            assert before_ev is not None
            evidence.append(before_ev)
            before_sha = hashlib.sha256(before_text.encode("utf-8")).hexdigest()

        # ---- 6. 逐块下发
        records: list[dict[str, Any]] = []
        applied_blocks = 0
        applied_commands = 0
        committed = False
        stop_code = ""
        stop_note = ""
        failed_notes: list[str] = []
        # 只读调用的原始输出。以前只留在 evidence 文件里，调用方要拿「看到了什么」
        # 只能去翻 artifacts；报告要「先给初始配置、再给过程」，就需要一个能直接
        # 插进模板的字段（用户 m01529 第 9 条）。写操作不收集：那份内容在
        # before/after 快照与 diff 里已经有了，重复一份只会让 outputs 变大。
        observed_parts: list[str] = []

        for index, block in enumerate(blocks, start=1):
            script = build_picos_script(
                block["mode"],
                block["commands"],
                cli_entry=cli_entry,
                login_shell=login_shell,
            )
            try:
                result = runner.run(script, timeout=timeout)
            except ExecError as e:
                stop_code = "EXEC_ERROR"
                stop_note = f"第 {index} 块无法启动命令：{e}"
                records.append(
                    {
                        "index": index,
                        "mode": block["mode"],
                        "commands": block["commands"],
                        "script": script,
                        "exit_code": None,
                        "failed": True,
                        "note": stop_note,
                    }
                )
                ctx.log_error(f"switch.picos: {stop_note}")
                break

            ev = _save_picos_session(
                self,
                ctx,
                f"picos_block_{index:02d}_{block['mode']}.txt",
                mode=block["mode"],
                script=script,
                result=result,
                summary=f"PicOS 第 {index} 块（{block['mode']}）：{len(block['commands'])} 条命令",
                meta={"device": device, "plan_digest": digest, "index": index},
            )
            evidence.append(ev)

            device_code = classify_device_failure(result)
            # Linux 模式的输出是**任意命令的自然输出**，里面出现 ``error:`` /
            # ``permission denied`` 往往正是要看的东西（真机实测：读
            # /var/log/messages 的输出里就有 ``error: PAM: Authentication failure``）。
            # 在这个模式下只认退出码，不做文本拒绝判定，否则「看日志」这个最常用
            # 的只读操作会被自己的日志内容判成失败。
            if block["mode"] == PICOS_MODE_LINUX:
                rejected = None
            else:
                # 纯只读的整次调用用 strict：输出内容不可控，泛化串容易误判。
                rejected = (
                    None
                    if device_code
                    else _picos_output_rejected(
                        result.combined(), strict=not has_write
                    )
                )
            failed = bool(device_code) or (not result.ok) or bool(rejected)
            note = ""
            if device_code:
                note = f"设备侧失败（{device_code}）"
            elif rejected:
                note = f"设备拒绝了命令（命中 {rejected!r}）"
            elif not result.ok:
                note = f"命令返回非 0 退出码（exit={result.exit_code}）"

            records.append(
                {
                    "index": index,
                    "mode": block["mode"],
                    "commands": block["commands"],
                    "script": script,
                    "auto_commit": block["auto_commit"],
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "failed": failed,
                    "note": note,
                    "evidence": ev.meta["rel_path"],
                    "tail": result.tail(600),
                }
            )

            if failed:
                stop_code = device_code or "COMMAND_REJECTED"
                this_note = f"第 {index} 块（{block['mode']}）未成功：{note or result.tail(300)}"
                failed_notes.append(this_note)
                # 只留第一处失败的原文：后续块失败往往是前一块把设备留在
                # 半截状态导致的连带结果，把最后一条当根因会误导排查方向。
                if not stop_note:
                    stop_note = this_note
                ctx.log_error(f"switch.picos: {this_note}")
                if stop_on_error:
                    break
                continue

            applied_blocks += 1
            applied_commands += len(block["commands"])
            if not has_write:
                observed_parts.append(result.combined())
            if any(
                c.lower() == "commit" or c.lower().startswith("commit ")
                for c in block["commands"]
            ):
                committed = True

        # ---- 7. 变更后快照 + diff
        after_text = ""
        after_sha = ""
        diff_text = ""
        diff_ev: EvidenceRef | None = None
        # 快照成功与否只看 evidence 是否存在：空配置是合法基线（文本为空串），
        # 用 ``if before_text`` 判断会把「干净的设备」误判成「没取到快照」。
        before_ok = bool(before_ev is not None)
        after_ok = False
        diff_note = (
            "未采集前后快照（params.snapshot=false 或本次没有写命令），"
            "本次不提供配置差异"
        )
        if has_write and want_snapshot and applied_blocks:
            after_text, after_ev, _after_failure = self._snapshot(
                ctx,
                runner,
                command=snapshot_command,
                timeout=timeout,
                device=device,
                cli_entry=cli_entry,
                login_shell=login_shell,
                artifact_name=_ARTIFACT_PICOS_AFTER,
                label="变更后",
            )
            if after_ev is not None:
                evidence.append(after_ev)
                after_sha = hashlib.sha256(after_text.encode("utf-8")).hexdigest()
                after_ok = True
            if before_ok and after_ok:
                diff_text = unified_diff_text(before_text, after_text)
                diff_ev = self.save_text(
                    ctx,
                    _ARTIFACT_PICOS_DIFF,
                    diff_text or "（无差异）\n",
                    EvidenceType.DIFF,
                    summary="PicOS 变更前后配置差异（show | display set）",
                    meta={
                        "device": device,
                        "plan_digest": digest,
                        "changed": bool(diff_text),
                    },
                )
                evidence.append(diff_ev)
                diff_note = diff_text or "（无差异）"
            elif not after_ok:
                diff_note = "变更后快照不可用，本次无法提供差异（不是「没有变化」）"

        added, removed = _diff_counts(diff_text)

        # ---- 8. 审计 + 判定
        if stop_code:
            state = "partial" if applied_blocks else "rejected"
        elif has_write and not committed:
            # 下发成功但没提交：设备上不会留下这些改动，必须说清楚，
            # 否则调用方会以为「配置生效了」。
            state = "applied_uncommitted"
        else:
            state = "applied" if has_write else "observed"

        audit_ev = self.save_text(
            ctx,
            _ARTIFACT_PICOS_AUDIT,
            json.dumps(
                {
                    "device": device,
                    "plan_digest": digest,
                    "cli_entry": cli_entry,
                    "state": state,
                    "applied_blocks": applied_blocks,
                    "total_blocks": len(blocks),
                    "batches": batch_count,
                    "ports": target_ports,
                    "port_status": port_status,
                    "require_ports_up": require_ports_up,
                    "applied_commands": applied_commands,
                    "total_commands": len(plan),
                    "committed": committed,
                    "before_sha256": before_sha,
                    "after_sha256": after_sha,
                    "diff_artifact": diff_ev.meta["rel_path"] if diff_ev else "",
                    "blocks": records,
                    "stop_code": stop_code,
                    "stop_note": stop_note,
                    "stop_on_error": stop_on_error,
                    "failed_blocks": len(failed_notes),
                    "failed_notes": failed_notes,
                    "idempotency_key": ctx.idempotency_key,
                },
                ensure_ascii=False,
                indent=2,
            ),
            EvidenceType.REPORT,
            summary=f"PicOS 下发审计（{state}，{applied_blocks}/{len(blocks)} 块）",
            meta={"device": device, "plan_digest": digest, "state": state},
        )
        evidence.append(audit_ev)

        outputs: dict[str, Any] = {
            **outputs_base,
            "dry_run": False,
            "applied": applied_blocks > 0,
            "applied_blocks": applied_blocks,
            "total_blocks": len(blocks),
            "batches": batch_count,
            "applied_commands": applied_commands,
            "total_commands": len(plan),
            "committed": committed,
            "state": state,
            # 同 switch.configure：不做幂等，就不吐恒为 False 的 "reused"。
            "records": records,
            "diff": diff_text,
            "diff_note": diff_note,
            "changed": bool(diff_text),
            "added_lines": added,
            "removed_lines": removed,
            "diff_artifact": diff_ev.meta["rel_path"] if diff_ev else "",
            "audit_artifact": audit_ev.meta["rel_path"],
            "evidence": [ev.meta["rel_path"] for ev in evidence],
            # 失败块数与 stop_on_error 一起决定「说停就真的停了」还是
            # 「跳过后继续跑」——两者对设备的影响完全不同，必须机器可读。
            "failed_blocks": len(failed_notes),
            "stop_on_error": stop_on_error,
            # 只读调用拿回来的原文（写操作为空串）。报告拿它当「初始配置」段。
            "observed": "\n".join(p for p in observed_parts if p.strip()),
        }

        if stop_code:
            if stop_on_error:
                tail_desc = "失败即停、未回滚"
            else:
                tail_desc = (
                    f"失败后未停（stop_on_error=false），后续块继续下发，"
                    f"本次共 {len(failed_notes)} 块失败、未回滚"
                )
            return failure_result(
                f"PicOS 下发中止：{applied_blocks}/{len(blocks)} 块完成。{stop_note}"
                f"（{tail_desc}；逐块输出见 {audit_ev.meta['rel_path']}）",
                "PARTIAL_APPLY" if applied_blocks else stop_code,
                retryable=stop_code in {"DEVICE_UNREACHABLE", "EXEC_ERROR"}
                and applied_blocks == 0,
                exit_code=next(
                    (r.get("exit_code") for r in records if r.get("failed")), None
                ),
                evidence=evidence,
                outputs=outputs,
            )

        if state == "applied_uncommitted":
            # 严格说这是「成功执行了命令」，但不是「配置已生效」。用 ok=False 会
            # 让引擎按失败处理、可能重试；用 ok=True 又可能让人误读。折中：ok=True
            # 但 summary 与 state 都明说未提交，并在 outputs.committed=False 上
            # 留机器可读的判据（下游要做强判定就查这个字段）。
            return CapabilityResult(
                ok=True,
                summary=(
                    f"命令已下发（{applied_blocks}/{len(blocks)} 块），但**没有 commit**，"
                    "按 PicOS 语义已 exit discard 丢弃，设备配置未变化。"
                    "要生效请在 commands 里加 commit"
                ),
                outputs=outputs,
                evidence=evidence,
                exit_code=0,
            )

        return CapabilityResult(
            ok=True,
            summary=(
                f"PicOS 执行完成：{applied_blocks}/{len(blocks)} 块、"
                f"{applied_commands}/{len(plan)} 条命令"
                + ("，已提交" if committed else "，只读操作")
                + (
                    f"，配置差异 +{added}/-{removed} 行"
                    if diff_text
                    else "，无配置差异（或本次未采集）"
                )
            ),
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )

    # ------------------------------------------------------------------ 内部

    def _check_ports_up(
        self,
        ctx: CapabilityContext,
        runner: Any,
        *,
        ports: Sequence[str],
        command: str,
        timeout: int,
        device: str,
        cli_entry: str,
        login_shell: str,
        artifact_name: str,
    ) -> tuple[dict[str, str], EvidenceRef | None, CapabilityResult | None]:
        """查一次 ``show interface brief``，确认 ``ports`` 全部 up。

        返回 ``(statuses, evidence, failure)``：成功时 failure 为 None；失败时
        statuses 只保留已经解析到的部分（便于失败信息里列出「哪些口 down」），
        failure 可直接 return。
        """
        script = build_picos_script(
            PICOS_MODE_NATIVE,
            [command],
            cli_entry=cli_entry,
            login_shell=login_shell,
        )
        try:
            result = runner.run(script, timeout=timeout)
        except ExecError as e:
            return {}, None, CapabilityResult.failure(
                "EXEC_ERROR",
                f"端口状态检查无法启动命令：{e}",
                retryable=True,
            )

        ev = _save_picos_session(
            self,
            ctx,
            artifact_name,
            mode=PICOS_MODE_NATIVE,
            script=script,
            result=result,
            summary=f"物理口状态检查（{command}）：{', '.join(ports)}",
            meta={
                "device": device,
                "kind": "switch.picos.port_check",
                "ports": list(ports),
            },
        )
        device_code = classify_device_failure(result)
        if device_code:
            return {}, ev, failure_result(
                f"端口状态检查失败（{device_code}）：{result.tail(400)}",
                device_code,
                retryable=device_code == "DEVICE_UNREACHABLE",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        if not result.ok:
            return {}, ev, failure_result(
                f"端口状态检查命令失败（exit={result.exit_code}）：{result.tail(400)}",
                "PORT_CHECK_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        if _PICOS_CLI_MARKER not in result.combined():
            return {}, ev, failure_result(
                f"端口状态检查没有拿到 CLI 回显（缺少 {_PICOS_CLI_MARKER!r}），"
                f"说明 PicOS CLI 通道没通：{result.tail(400)}",
                "PORT_CHECK_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )

        statuses = parse_interface_status(result.combined())
        if not statuses:
            # 一条也没解析出来 = 不知道端口状态。这时继续下发等于把「物理层可能
            # 有问题」这件事直接忽略掉，正是用户要避免的，所以按失败处理。
            return {}, ev, failure_result(
                "端口状态检查拿不到任何端口信息，无法确认物理口是否 up，"
                f"故不下发配置：{result.tail(400)}",
                "PORT_CHECK_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device, "ports": list(ports)},
            )

        down = [p for p in ports if statuses.get(p) != "up"]
        if down:
            detail = ", ".join(f"{p}={statuses.get(p, '未知')}" for p in down)
            return statuses, ev, failure_result(
                f"拒绝下发：以下物理口不是 up 状态（{detail}）。"
                "物理层没通时，任何配置引起的现象都无法与链路问题区分，"
                "继续下发只会把物理问题伪装成软件问题。"
                "请先确认线缆/光模块/对端口状态，或在不涉及该口的命令里继续",
                "PORT_NOT_UP",
                retryable=False,
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={
                    "device": device,
                    "ports": list(ports),
                    "port_status": {p: statuses.get(p, "") for p in ports},
                    "down_ports": down,
                },
            )
        return statuses, ev, None

    def _snapshot(
        self,
        ctx: CapabilityContext,
        runner: Any,
        *,
        command: str,
        timeout: int,
        device: str,
        cli_entry: str,
        login_shell: str,
        artifact_name: str,
        label: str,
    ) -> tuple[str, EvidenceRef | None, CapabilityResult | None]:
        """在配置模式下取一次 ``show | display set``，清洗后返回文本。

        返回 ``(text, evidence, failure)``：成功时 failure 为 None；失败时
        text 为空串且 failure 已是可以直接 return 的结果。
        """
        script = build_picos_script(
            PICOS_MODE_CONFIG,
            [command],
            cli_entry=cli_entry,
            login_shell=login_shell,
        )
        try:
            result = runner.run(script, timeout=timeout)
        except ExecError as e:
            return "", None, CapabilityResult.failure(
                "EXEC_ERROR",
                f"{label}快照无法启动命令：{e}",
                retryable=True,
            )

        ev = _save_picos_session(
            self,
            ctx,
            artifact_name,
            mode=PICOS_MODE_CONFIG,
            script=script,
            result=result,
            summary=f"{label}配置快照（{command}）",
            meta={"device": device, "kind": "switch.picos.snapshot"},
        )
        device_code = classify_device_failure(result)
        if device_code:
            return "", ev, failure_result(
                f"{label}快照失败（{device_code}）：{result.tail(400)}",
                device_code,
                retryable=device_code == "DEVICE_UNREACHABLE",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        if not result.ok:
            return "", ev, failure_result(
                f"{label}快照命令失败（exit={result.exit_code}）：{result.tail(400)}",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        # 快照是只读路径：用 strict 判定，避免配置里某个描述字段恰好带 "error:"
        # 就被当成「设备拒绝」。真正的「通道没通」由下面的 CLI 标记检查兜住。
        rejected = _picos_output_rejected(result.combined(), strict=True)
        if rejected:
            return "", ev, failure_result(
                f"{label}快照被设备拒绝（命中 {rejected!r}）：{result.tail(400)}",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        # 「空配置」是合法基线，不能当失败：真机出厂/清理后 ``show | display set``
        # 本来就是空输出。早期版本把空输出判成 SNAPSHOT_FAILED，结果是「干净的
        # 设备反而永远配不进去」。区分办法是看 CLI 到底跑没跑起来——``cli -c``
        # 每执行一条命令都会回显 ``Execute command: <cmd>``，没有这行才说明
        # 通道没通（例如调用了不存在的启动器）。
        if _PICOS_CLI_MARKER not in result.combined():
            return "", ev, failure_result(
                f"{label}快照没有拿到 CLI 回显（缺少 {_PICOS_CLI_MARKER!r}），"
                f"说明 PicOS CLI 通道没通：{result.tail(400)}",
                "SNAPSHOT_FAILED",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs={"device": device},
            )
        text = extract_picos_config_lines(result.combined())
        if not text.strip():
            # 空配置是合法基线（出厂态 / ``rollback default`` 之后就是这样），
            # 不是失败。返回空串本身；调用方必须看 ``evidence is not None`` 判断
            # 「快照取到了」，**不能**用 ``if before_text`` —— 那会把「干净的设备」
            # 误判成「没取到快照」而跳过 diff。
            return "", ev, None
        return text, ev, None

def _render_picos_plan(
    blocks: Sequence[dict[str, Any]],
    *,
    cli_entry: str,
    login_shell: str = PICOS_LOGIN_SHELL_BASH,
    ports: Sequence[str] = (),
    require_ports_up: bool = True,
) -> list[str]:
    """把分块结果渲染成人能读的执行计划（dry-run 的交付物）。"""
    lines: list[str] = []
    if require_ports_up and ports:
        # dry-run 本身不连设备（不产生副作用），但必须让人知道「正式下发时会先
        # 校验这些口」，否则他看到计划里没有端口检查，会以为这道闸不存在。
        lines.append(
            "# 前置检查：正式下发前会先执行一次端口状态查询，"
            f"只有以下物理口全部 up 才会继续：{', '.join(ports)}"
        )
        lines.append("#   任一口不是 up，整批拒绝下发（PORT_NOT_UP，不自动重试）")
        lines.append("")
    for index, block in enumerate(blocks, start=1):
        batch = block.get("batch", 1)
        lines.append(f"# 块 {index}：模式={block['mode']}（第 {batch} 批）")
        if block.get("auto_commit_reason") == "rollback":
            lines.append("#   注意：本块原命令里没有 commit，rollback 不会生效，已自动补一条 commit")
        elif block.get("auto_commit_reason") == "batch":
            lines.append(
                "#   注意：命令太多已分批下发，本批末尾自动补一条 commit；"
                "否则本批改动会随 exit discard 一起丢掉"
            )
        for command in block["commands"]:
            lines.append(f"  {command}")
        lines.append("")
        script = build_picos_script(
            block["mode"],
            block["commands"],
            cli_entry=cli_entry,
            login_shell=login_shell,
        )
        lines.append("  实际下发脚本：")
        lines.extend(f"    {row}" for row in script.split("\n"))
        lines.append("")
    return lines


# --------------------------------------------------------------------------
# switch.gdb —— 按需装 gdb、按需跑 gdb
# --------------------------------------------------------------------------
#
# 为什么单独拆一个能力而不是塞进 switch.picos 的 commands：装 gdb 是「多步 + 需要
# 判断中间结果」的过程（下载成没成、解包出来的是不是可执行文件），用一串命令表达
# 会让调用方自己去写 `&&` 链；而后端的 `check_picos_command` 恰好禁止 `&&`（防
# 命令拆条）。把这条流程做成能力，校验规则与安全边界就都留在代码里。


def _gdb_env_prefix(library_path: str) -> str:
    """把 ``library_path`` 变成一段可以安全前置在命令前面的 shell 语句。

    为什么用 ``export`` 而不是 ``VAR=x cmd`` 前缀赋值：前缀赋值只对**紧跟的那一条**
    命令生效，写成 ``LD_LIBRARY_PATH=/x command -v gdb && gdb --version`` 时，
    版本查询那条根本没拿到库路径（真机实测：路径打印出来了，紧接着就是
    ``error while loading shared libraries``）。``export`` 对整个脚本生效。

    为什么不让调用方写 ``binary="env LD_LIBRARY_PATH=/x /data/gdb"``：``binary``
    会被 ``shlex.quote`` 包成一个整词，shell 会去找一个名字里含空格的程序
    （真机实测 exit=127、输出为空）。所以库路径必须是独立参数。

    路径为空时返回空串，调用方可以无条件拼接。
    """
    if not library_path:
        return ""
    return f"export LD_LIBRARY_PATH={shlex.quote(library_path)}:$LD_LIBRARY_PATH; "


class SwitchGdbCap(BaseCapability):
    """在设备上检查 / 安装 / 运行 gdb。

    为什么安装地址必须由调用方给：设备不一定预装 gdb，而下载源属于环境信息，
    写死在代码里就等于把某一套实验环境固化进平台（TEAM_SPEC §3 规则 4）。
    所以 ``download_url`` 与 ``install_dir`` 都是必填参数，缺了直接报错而不是
    去猜一个默认地址。

    取包支持两条通道，调用方按源站情况二选一：

    * ``scp_source``（**推荐**）：``user@host:/path/file.tar.gz`` 形式的远程
      路径，由设备上的 ``scp`` 直接拉。跟「从服务器下载到本地」没有区别，
      只是把复制动作放到设备上做。这条在真机上跑通过（sha256 与源文件一致）。
    * ``download_url``：HTTP 地址，交给设备自己的 ``curl``。真机也端到端
      验证过（内网 HTTP 源 200 → 解包 → ``gdb --version`` 正常），用于
      源站只开了 HTTP 的情况。

    为什么 scp 要给 ``scp_password``：设备上**没有 sshpass / expect**，而
    ``scp`` 本身必须完成认证。真机实测「不输密码的 scp」直接
    ``Permission denied (publickey,password)``——设备上没有任何已授权的
    密钥。所以免交互只有两种办法：要么事先把设备公钥加进源站
    ``authorized_keys``（那是对**别人服务器**的持久改动，不该由平台偷偷做），
    要么把密码传进来、用 ``SSH_ASKPASS`` + ``setsid`` 喂给它。这里选后者：
    密码是调用时传入的，平台不落盘、不写进任何配置文件；``setsid`` 是为了
    让 ``scp`` 脱离当前无 tty 的会话，否则它会拒绝走 askpass。

    密码一旦出现在命令里就有泄进证据的风险，所以 ``install``/``fetch`` 都把
    它记进 ``redact``，落盘前统一替换成 ``***``；两处都断言过「证据里查不到
    明文密码」。

    「平台侧推包」那条路已删除：平台 ``put_file`` 走 base64-in-argv，在本机
    Windows 上会撞 ``WinError 206`` 文件名过长，从未跑通。

    ``action`` 三选一：

    * ``check``：只查有没有、什么版本（只读，不需要 device 锁）
    * ``install``：下载到 ``install_dir``，按后缀解包/装包，最后 chmod
    * ``run``：以 batch 模式跑一组 ``-ex`` 命令，输出落证据
    """

    name = "switch.gdb"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            timeout = resolve_timeout(params, DEFAULT_TIMEOUT_SEC * 5)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        action = str(params.get("action") or "check").strip().lower()
        if action not in {"check", "install", "run"}:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"action 只能是 check / install / run，收到 {action!r}",
            )

        binary = str(params.get("binary") or "gdb").strip()
        reason = check_picos_command(binary)
        if reason:
            return CapabilityResult.failure(
                "INVALID_PARAMS", f"binary 非法：{reason}", rejected_command=binary
            )

        # 自己带 .so 的 gdb（例如装到 /data 的 armel 静态包）必须能把库目录
        # 传进来。真机踩过：`/data/gdb --version` 直接报
        # `error while loading shared libraries: libreadline.so.7`；而把它写成
        # `binary="env LD_LIBRARY_PATH=/data/lib /data/gdb"` 也不行——binary 会
        # 被 shlex.quote 包成一个整词，shell 只会去找一个名字里带空格的
        # 可执行文件，最终 exit=127、输出为空。所以库路径必须是独立参数。
        library_path = str(params.get("library_path") or "").strip()
        if library_path:
            bad = check_picos_command(library_path)
            if bad:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    f"library_path 非法：{bad}",
                    rejected_command=library_path,
                )
        env_prefix = _gdb_env_prefix(library_path)

        device = str(params.get("device") or "").strip()
        runner, error = resolve_runner(ctx, params, default_timeout=timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        if action == "check":
            # 不能用 `... || true` 兜住退出码：那样「没装」也会变成 exit=0，
            # 下面「exit 非 0 → GDB_MISSING」的判定永远不会触发（真机踩过：
            # 设备上没有 gdb，却返回 ok=True）。这里让 `command -v` 的退出码
            # 直接决定成败，再用 `&&` 串上版本查询——没装就短路，装上才查版本。
            script = (
                env_prefix
                + f"command -v {shlex.quote(binary)} && "
                + f"{shlex.quote(binary)} --version 2>&1 | head -n 2"
            )
            return self._exec_and_report(
                ctx,
                runner,
                script=script,
                timeout=timeout,
                device=device,
                artifact="gdb_check.txt",
                ok_code="GDB_MISSING",
                title="gdb 检查",
                params=params,
            )

        if action == "install":
            # 装东西要往目标机的文件系统里写，属于写操作；check / run 是只读，
            # 不查锁——别人在跑回归时仍然需要能「看一眼有没有装」。
            conflict = _device_lock_conflict(ctx, device)
            if conflict is not None:
                return conflict
            install_dir = str(params.get("install_dir") or "").strip()
            scp_source = str(params.get("scp_source") or "").strip()
            scp_password = str(params.get("scp_password") or "")
            download_url = str(params.get("download_url") or "").strip()
            if not install_dir:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    "install 需要 install_dir（平台不替你选目录：那属于环境信息。"
                    "真机实测 / 只有 46M、/tmp 只有 10M，gdb 装不进去，"
                    "应指向 /data 或 /pica 这类可写卷）",
                )
            if not scp_source and not download_url:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    "install 需要 scp_source 或 download_url 之一："
                    "scp_source 形如 user@host:/path/pkg.tar.gz（设备用 scp 拉，"
                    "推荐）；download_url 是设备用 curl 取的 HTTP 地址。"
                    "真机实测设备能直连内网 IP，但解析不了公网域名，"
                    "所以给 HTTP 源时必须是内网地址。",
                )
            if scp_source and download_url:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    "scp_source 与 download_url 只能给一个：两条通道都走会导致"
                    "「到底从哪拿的包」无法从证据里判断",
                )
            if scp_source and not scp_password:
                # 真机实测设备上没有任何已授权的密钥：`scp -o BatchMode=yes`
                # 直接 Permission denied。所以要么事先做密钥交换（那是改
                # 别人的服务器，不该由平台偷偷做），要么把密码给进来。
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    "scp_source 需要同时给 scp_password：设备上没有 sshpass / "
                    "expect，也没有任何已授权的密钥，不输密码的 scp 会直接 "
                    "Permission denied（真机实测）。密码不会写入任何文件，"
                    "只在本次命令里用 SSH_ASKPASS 喂给 scp，落证据前会被抹掉。",
                )
            for label, value in (
                ("install_dir", install_dir),
                ("scp_source", scp_source),
                ("download_url", download_url),
            ):
                if not value:
                    continue
                bad = check_picos_command(value)
                if bad:
                    return CapabilityResult.failure(
                        "INVALID_PARAMS",
                        f"{label} 非法：{bad}",
                        rejected_command=value,
                    )

            archive = str(params.get("archive_name") or "").strip()
            if not archive:
                # 从远程路径/URL 推文件名，让 case 后缀分支能命中；推不出来
                # 就用 gdb.pkg 走「当可执行文件处理」的兜底分支。
                source_for_name = scp_source or download_url
                archive = source_for_name.rstrip("/").rsplit("/", 1)[-1] or "gdb.pkg"
            bad = check_picos_command(archive)
            if bad:
                return CapabilityResult.failure(
                    "INVALID_PARAMS", f"archive_name 非法：{bad}"
                )
            target = f"{install_dir.rstrip('/')}/{archive}"

            steps: list[str] = ["set -e", f"mkdir -p {shlex.quote(install_dir)}"]
            if scp_source:
                # 走 scp：设备直接把服务器上的文件复制下来，跟「下载」没区别，
                # 只是复制动作发生在设备上。设备没有 sshpass，所以用
                # SSH_ASKPASS + setsid 把密码喂给 scp；setsid 是必需的——当前
                # 会话没有 tty，scp 在这种情况下会拒绝走 askpass。被删掉的
                # ap.sh 里含明文密码，用 trap 保证无论成败都会清掉。
                askpass = f"{install_dir.rstrip('/')}/.scp_askpass.sh"
                steps += [
                    f"AP={shlex.quote(askpass)}; trap 'rm -f \"$AP\"' EXIT INT TERM",
                    f"printf '#!/bin/sh\\nprintf %%s \"$BUGFIX_SCP_PASS\"\\n' > \"$AP\"",
                    'chmod 700 "$AP"',
                    "DISPLAY=:0 SSH_ASKPASS=\"$AP\" "
                    f"BUGFIX_SCP_PASS={shlex.quote(scp_password)} "
                    "setsid scp -o StrictHostKeyChecking=no "
                    "-o PreferredAuthentications=password -o PubkeyAuthentication=no "
                    "-o NumberOfPasswordPrompts=1 "
                    f"{shlex.quote(scp_source)} {shlex.quote(target)} < /dev/null",
                ]
            else:
                # HTTP 通道：设备能直连内网 IP（实测 http_code=200 → 解包 →
                # gdb --version 正常），但解析不了公网域名，所以这个地址
                # 必须是内网源。早先的 local_archive（平台侧 put_file 推包）
                # 已删除：它从未跑通（平台 put_file 走 base64-in-argv，在本机
                # Windows 上会撞 WinError 206 文件名过长）。
                steps.append(
                    f"curl -fL --retry 2 --connect-timeout 15 -o {shlex.quote(target)} "
                    f"{shlex.quote(download_url)}"
                )

            steps.extend(
                [
                    "case \"$ARCHIVE\" in",
                    # 不能用 tar -z / tar -J：真机是 BusyBox 1.33.1，实测
                    # `tar: invalid option -- 'z'`（它的 tar 只有 -x -f -C）。
                    # 所以解压统一走「外部解压器 + 裸 tar -xf -」；gzip/xz 在
                    # 真机上都单独存在（xz 是静态链接的，设备没有 liblzma 共享
                    # 库不影响这个二进制本身可用）。
                    "  *.tar.gz|*.tgz) gzip -dc \"$ARCHIVE\" | tar -xf - -C \"$DIR\" ;;",
                    "  *.tar.xz) xz -dc \"$ARCHIVE\" | tar -xf - -C \"$DIR\" ;;",
                    "  *.tar) tar -xf \"$ARCHIVE\" -C \"$DIR\" ;;",
                    # 真机没有 dpkg（Buildroot），.deb 分支保留但会明确失败，
                    # 而不是让调用方以为「装上了」。
                    "  *.deb) echo 'ERROR: 该设备没有 dpkg（Buildroot），无法安装 .deb' >&2; exit 3 ;;",
                    "  *) chmod +x \"$ARCHIVE\" ;;",
                    "esac",
                    # 装完必须自己验一次，否则「解包成功」和「真能跑」会被混为
                    # 一谈（真机踩过：解包成功但 .so 没挂上，gdb 起不来）。
                    # 库目录优先用调用方给的 library_path；没给才按自包含包的
                    # 目录约定退到 <install_dir>/lib。
                    (library_path and f"export LD_LIBRARY_PATH={shlex.quote(library_path)}:$LD_LIBRARY_PATH")
                    or "if [ -d \"$DIR/lib\" ]; then export LD_LIBRARY_PATH=\"$DIR/lib\"; fi",
                    f"BIN={shlex.quote(binary)}",
                    "if [ ! -x \"$BIN\" ]; then BIN=$(command -v " + shlex.quote(binary) + " 2>/dev/null || true); fi",
                    "if [ ! -x \"$BIN\" ] && [ -x \"$DIR/" + Path(binary).name + "\" ]; then BIN=\"$DIR/" + Path(binary).name + "\"; fi",
                    "if [ ! -x \"$BIN\" ]; then echo 'ERROR: 安装后仍找不到可执行的 " + Path(binary).name + "' >&2; exit 4; fi",
                    "\"$BIN\" --version 2>&1 | head -n 1",
                ]
            )
            # 用环境变量把路径带进 case，避免把调用方给的路径直接拼进 shell 语句
            script = "\n".join(steps)
            script = f"ARCHIVE={shlex.quote(target)}; DIR={shlex.quote(install_dir)}; " + script
            return self._exec_and_report(
                ctx,
                runner,
                script=script,
                timeout=timeout,
                device=device,
                artifact="gdb_install.txt",
                ok_code="GDB_INSTALL_FAILED",
                title="gdb 安装",
                params=params,
                # 密码是命令的一部分，脚本会整段进证据；不抹掉就等于把凭据
                # 永久留在 artifact 目录下。
                redact=(scp_password,) if scp_password else (),
            )

        # ---- run
        executable = str(params.get("executable") or "").strip()
        core = str(params.get("core") or "").strip()
        extra_commands = params.get("commands")
        if isinstance(extra_commands, str):
            extra_list = [extra_commands]
        elif isinstance(extra_commands, (list, tuple)):
            extra_list = [str(c) for c in extra_commands]
        else:
            extra_list = []
        for label, value in (("executable", executable), ("core", core)):
            if value:
                bad = check_picos_command(value)
                if bad:
                    return CapabilityResult.failure(
                        "INVALID_PARAMS",
                        f"{label} 非法：{bad}",
                        rejected_command=value,
                    )
        for item in extra_list:
            bad = check_picos_command(item)
            if bad:
                return CapabilityResult.failure(
                    "INVALID_PARAMS",
                    f"gdb 命令非法：{bad}",
                    rejected_command=item,
                )
        if not executable and not core:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "run 至少需要 executable 或 core 之一（gdb 要有个被调试对象）",
            )

        argv = [
            shlex.quote(binary),
            "-batch",
            "-nx",
            "-ex",
            shlex.quote("set pagination off"),
            "-ex",
            shlex.quote("set confirm off"),
        ]
        for item in extra_list or ["thread apply all bt"]:
            argv += ["-ex", shlex.quote(item)]
        if executable:
            argv.append(shlex.quote(executable))
        if core:
            argv.append(shlex.quote(core))
        # 同样要带上库路径，否则「check 通过但 run 起不来」——两者共用同一个
        # 自包含包，没有理由只让 check 拿到 LD_LIBRARY_PATH。
        script = env_prefix + " ".join(argv)
        return self._exec_and_report(
            ctx,
            runner,
            script=script,
            timeout=timeout,
            device=device,
            artifact="gdb_run.txt",
            ok_code="GDB_RUN_FAILED",
            title="gdb 运行",
            params=params,
            # 真机踩过：core 文件属 root、当前账号读不了时，gdb 只打印
            # `Permission denied.` + `No stack.`，**退出码却是 0**。只看退出码
            # 就会把「什么都没看到」报成成功，调用方会以为崩溃现场本来就没有栈帧。
            # 这里认 gdb 自己的 `No stack.`（它只在拿不到栈时输出），把这类
            # 「跑起来了但没拿到结果」判成失败并保留原文证据。
            # 不把 `Permission denied.` 当标记：被调试程序自己也可能打印这句，
            # 那属于程序的正常输出，不该否定 gdb 的结果。
            fail_markers=("No stack.",),
        )

    def _exec_and_report(
        self,
        ctx: CapabilityContext,
        runner: Any,
        *,
        script: str,
        timeout: int,
        device: str,
        artifact: str,
        ok_code: str,
        title: str,
        params: dict[str, Any],
        fail_markers: Sequence[str] = (),
        redact: Sequence[str] = (),
    ) -> CapabilityResult:
        """跑脚本 + 落证据 + 归一化失败码（三个 action 共用这一条尾巴）。

        ``fail_markers`` 是「命令退出码为 0，但输出里出现了它自认失败的字样」。
        为什么需要它：有些工具（gdb 就是）把「跑起来了但没拿到结果」也按成功
        退出，只看 ``exit_code`` 会把空结果报成成功。标记由调用方按工具语义给，
        不做全局猜测；证据照样先落盘，失败时也能看到原始输出。

        ``redact`` 是必须在落盘前抹掉的字符串（目前只有 scp 密码）。为什么
        不能只靠「不打印」：脚本本身就会被整段写进证据，密码作为命令的一部分
        必然出现在里面；不抹掉就等于把凭据永久留在了 artifact 下。
        """
        try:
            result = runner.run(script, timeout=timeout)
        except ExecError as e:
            return CapabilityResult.failure(
                "EXEC_ERROR", f"{title}无法启动命令：{e}", retryable=True
            )

        def _clean(text: str) -> str:
            for secret in redact:
                if secret:
                    text = text.replace(secret, "***")
            return text

        body = _clean(
            f"$ {script}\n[exit={result.exit_code} timed_out={result.timed_out}]\n"
            f"{result.combined()}"
        )
        ev = self.save_text(
            ctx,
            artifact,
            body,
            EvidenceType.CLI_OUTPUT,
            summary=f"{title}：exit={result.exit_code}",
            meta={
                "device": device,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "kind": "switch.gdb",
            },
        )
        text_out = _clean(result.combined())
        outputs = {
            "device": device,
            "action": str(params.get("action") or "check"),
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "text": text_out,
            "evidence": ev.meta["rel_path"],
        }
        device_code = classify_device_failure(result)
        if device_code:
            return failure_result(
                f"{title}失败（{device_code}）：{_clean(result.tail(400))}",
                device_code,
                retryable=device_code == "DEVICE_UNREACHABLE",
                exit_code=result.exit_code,
                evidence=[ev],
                outputs=outputs,
            )
        if not result.ok:
            # 「没装」是环境状态而不是平台故障，报错文案要说清是哪种，
            # 否则看报告的人会以为命令挂了。
            hint = "目标程序不存在（可用 action=install 装上）" if ok_code == "GDB_MISSING" else ""
            return failure_result(
                f"{title}失败（exit={result.exit_code}）"
                f"{'：' + hint if hint else ''}：{_clean(result.tail(400))}",
                ok_code,
                exit_code=result.exit_code,
                evidence=[ev],
                outputs=outputs,
            )
        if fail_markers:
            text = result.combined()
            hit = next((m for m in fail_markers if m in text), "")
            if hit:
                # 退出码 0 但工具自己说没拿到结果 —— 不能算成功，否则调用方
                # 会把「没有栈帧」当成「崩溃时确实没有栈」。
                return failure_result(
                    f"{title}失败：命令退出码为 0，但输出里出现 {hit!r}，"
                    f"说明没有拿到结果：{_clean(result.tail(400))}",
                    ok_code,
                    exit_code=result.exit_code,
                    evidence=[ev],
                    outputs=outputs,
                )
        return CapabilityResult(
            ok=True,
            summary=f"{title}完成（exit=0），输出见 {ev.meta['rel_path']}",
            outputs=outputs,
            evidence=[ev],
            exit_code=0,
        )


register(SwitchSnapshotCap())
register(SwitchConfigureCap())
register(SwitchPicosCap())
register(SwitchGdbCap())
