"""编译能力：``build.run``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.7（命令不硬编码）、§1.10（编译失败可重试）、§8.2。

为什么命令必须来自 params：
  §1.7 明确「同一套工作流要能跑不同仓库」。把 ``make``/``cmake`` 写死在能力里，
  换一个仓库就得改代码。所以这里只负责「执行 + 收集日志 + 收集产物」，
  命令本身由 definitions/bug_fix.yaml 的节点参数（最终来自 bug_input.build_command）提供。

为什么编译失败 retryable=True：
  §1.10 的重试矩阵里编译允许重试——编译失败常常是环境抖动（依赖没拉下来、
  并发构建抢锁），重试有意义。而部署 0 次重试（见 deploy.py），因为重试部署
  等于在设备上重复刷镜像，风险不对称。

为什么不把二进制产物本体搬进 artifact 库：
  产物可能几百 MB，逐个 read_file 传回来既慢又可能撑爆 inline 限制。
  这里只记录「路径 / 大小 / sha256」（sha256 用目标机上的 sha256sum 算，
  不是本进程重算字节），产物仍留在目标机上，日志本体才是要归档的证据。
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from datetime import datetime, timezone
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from ..envfile import env_int
from ..remotepaths import prepare as prepare_remote_dir
from . import _bgjob
from ._exec import ExecResult, ShellRunner, node_timeout_sec
from .registry import BaseCapability, register

__all__ = ["BuildRunCapability"]

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py）。单独区分，
#: 是为了让「路径配错」和「编译报错」不要混成一个 BUILD_FAILED。
_EXIT_WORKDIR_MISSING = 97

#: 编译预算。真机实测 s5860 从零全量编译 2~5 小时（见 ISSUE-BUILD-LONG-TASK-1），
#: 原先的 3600s 必然在「编译还在正常进行」时把节点判成 BUILD_TIMEOUT —— 那正是
#: 「假失败」：节点红了，编译其实没出错，镜像过一会儿还能正常产出。
#: 取 6 小时，覆盖实测上界后再留 20% 余量。
DEFAULT_TIMEOUT_SEC = 21600

#: 这几种失败重试同一条件仍会失败，或会在脏现场并发再跑一次，只能人工处理。
_NON_RETRYABLE_BUILD = (
    "BUILD_TIMEOUT",
    "BUILD_STALE_CACHE",
    "BUILD_DANGLING_MACROS",
    "WORKSPACE_BUSY",
)

# 产物收集脚本的输出行标记。脚本用 printf 在每行前打这个前缀，
# 解析器只认带前缀的行——SSH 走 bash -lc（login shell），远端 /etc/profile
# 会先往 stdout 打登录 banner，里面像 "System load:<TAB>2.29" 这种行自带
# tab，会被按 tab 拆行的解析逻辑误收成 artifact。真机实测（192.0.2.16）
# 一次收集返回 11 条，其中 10 条是 banner 垃圾。见 ISSUE-BUILD-MOTD-1。
_ARTIFACT_MARK = "@@ART@@"


#: 平台戳文件名。放在 ``<build 目录>/.bugfix-platform``，记录「这份缓存是给哪个
# 平台编的」。
#:
#: 为什么需要它：pica8 的 ``build/`` 是跨平台共用目录（``build/sdk``、
#: ``build/linux``、``build/arm`` 都在里面），而生成的 ``.d`` 依赖里写着
#: sysroot 的绝对路径。s3410 用 buildroot 的
#: ``/opt/host/arm-buildroot-linux-gnueabi/sysroot``，s5860 用 debian 的
#: ``arm-linux-gnueabi-``；换平台后 ``make`` 会去找上一份 sysroot 里的头文件，
#: 报 ``No rule to make target '.../stdc-predef.h'``。真机实测（ISSUE-BUILD-STALE-CACHE-1）。
#:
#: 为什么由 build 能力自己管、而不是让 prepare_repo 清：只有 build 拿到
#: ``command``/``artifact_globs`` 才认得出平台；prepare_repo 那一层看到的是
#: 「同一个 worktree」，无从判断这次要编什么。
_PLATFORM_STAMP_NAME = ".bugfix-platform"

#: 缓存目录里「跨平台共用、换平台必须清」的子目录。只清这几个，不清整个
#: ``build/``：``installer``/``rootfs.tar.gz`` 与平台无关，清掉等于让下一次
#: 编译白跑几十分钟。
_PLATFORM_CACHE_DIRS = ("sdk", "arm", "linux", "s3410", "s5860", "s5810", "s3270")


def _platform_signature(commands: list[str], globs: list[str]) -> str:
    """从构建命令行与产物 glob 推出「缓存归属」标识。

    取整个命令串的哈希而不是解析出平台名：``build.sh s5860`` 里有平台名，
    ``--driver n3132`` 这种形态没有；解析就必然漏，而哈希对两种都成立。
    命令变了就认为缓存归属变了——保守方向是「多清一次」，代价是重编，
    而漏清一次就是编到一半报找不到头文件。
    """
    import hashlib

    basis = "\n".join(commands) + "\n---\n" + "\n".join(globs)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _read_stamp(runner: ShellRunner, build_dir: str, timeout: int) -> str:
    """读平台戳；不存在或读不到返回空串（= 上次没记，无从判断）。"""
    marker = "@@STAMP@@"
    script = (
        f'if [ -f {shlex.quote(posixpath.join(build_dir, _PLATFORM_STAMP_NAME))} ]; then '
        f'printf "{marker}%s\\n" "$(cat '
        f'{shlex.quote(posixpath.join(build_dir, _PLATFORM_STAMP_NAME))} 2>/dev/null)"; fi'
    )
    try:
        r = runner.run(script, timeout=timeout, workdir=build_dir)
    except FileNotFoundError:
        return ""
    for line in r.stdout.splitlines():
        if line.startswith(marker):
            return line[len(marker):].strip()
    return ""


def _prepare_platform_cache(
    ctx: CapabilityContext,
    runner: ShellRunner,
    workdir: str | None,
    commands: list[str],
    globs: list[str],
    *,
    timeout: int,
    policy: str = "auto",
) -> dict[str, Any]:
    """换平台时清掉跨平台共用的缓子目录，并写入新戳。

    ``policy``：
      - ``"auto"``（默认）：戳存在且与本次签名不同才清；戳不存在视为「不知道」，
        不清，但要记一条警告——首次在新 worktree 编译时戳本来就没有，
        这时候清纯属浪费；而如果缓存确实来自别的平台，make 会自己报错，
        报错信息里有 ``/opt/host/...sysroot`` 字样，能被 ``_classify_failure``
        认出来（见下）。
      - ``"always"``：无条件清（人明确知道缓存脏了）。
      - ``"never"``：从不清（有共享缓存、确认同平台复用）。

    返回 ``{"platform_cleared": [...], "platform_stamp": str, "platform_policy": str}``。
    """
    result: dict[str, Any] = {
        "platform_cleared": [],
        "platform_stamp": "",
        "platform_policy": policy,
    }
    if not workdir or not commands:
        return result

    build_dir = posixpath.join(str(workdir), "build")
    signature = _platform_signature(commands, globs)
    result["platform_stamp"] = signature

    if policy == "never":
        return result

    old = _read_stamp(runner, build_dir, timeout)
    if policy != "always" and old == signature:
        # 同一平台重跑：缓存是好的，清了等于白跑几十分钟。
        return result

    stamp_path = posixpath.join(build_dir, _PLATFORM_STAMP_NAME)
    write_stamp = (
        f"mkdir -p {shlex.quote(build_dir)} && "
        f"printf '%s\\n' {shlex.quote(signature)} > {shlex.quote(stamp_path)}"
    )

    if policy != "always" and not old:
        # 没有戳 = 不知道缓存是谁留下的。首次在新 worktree 编译时戳本来就没有，
        # 这时候清缓存纯属浪费；若缓存真来自别的平台，make 会报出带 sysroot
        # 的错，那时按 _looks_like_stale_cache 处理。这里只补写戳供下一次判断。
        try:
            runner.run(write_stamp, timeout=timeout, workdir=workdir)
        except FileNotFoundError:
            return result
        ctx.log_info(
            f"[build] 无历史平台戳，记录本次归属 {signature}（首次编译不清缓存）"
        )
        return result

    targets = [posixpath.join(build_dir, name) for name in _PLATFORM_CACHE_DIRS]
    quoted = " ".join(shlex.quote(t) for t in targets)
    # 每个真正被删掉的目录回一行 ``@@CLEARED@@ <路径>``。
    # 不这么做就只能按 _PLATFORM_CACHE_DIRS 整份上报「已清理」，
    # 而实际上可能一个都不存在 —— 报告说清了、其实没清，比不报更糟。
    script = (
        f"mkdir -p {shlex.quote(build_dir)} && "
        f"for d in {quoted}; do "
        f"if [ -e \"$d\" ]; then rm -rf \"$d\" && echo @@CLEARED@@ \"$d\"; fi; "
        f"done; "
        f"printf '%s\\n' {shlex.quote(signature)} > {shlex.quote(stamp_path)}; "
        f"echo @@DONE@@"
    )
    try:
        r = runner.run(script, timeout=timeout, workdir=workdir)
    except FileNotFoundError:
        return result

    if not r.ok:
        ctx.log_warn(
            f"[build] 跨平台缓存清理失败 exit={r.exit_code}: {r.tail(300)}"
            "（继续编译，可能在阶段中途报头文件缺失）"
        )
        return result

    cleared: list[str] = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("@@CLEARED@@"):
            name = posixpath.basename(line[len("@@CLEARED@@"):].strip())
            if name:
                cleared.append(name)
    result["platform_cleared"] = cleared

    if cleared:
        listed = ", ".join(cleared)
        if old:
            ctx.log_info(
                f"[build] 平台变更（{old} -> {signature}），已清理跨平台缓存: {listed}"
            )
        else:
            # policy=always 且没有历史戳：确实清了，不能沿用「首次编译不清缓存」
            # 那句文案 —— 它会让人以为清理没生效，进而手工再清一遍。
            ctx.log_info(
                f"[build] 无历史平台戳，按 platform_cache=always 强制清理: {listed}"
                f"；本次归属 {signature}"
            )
    elif old:
        ctx.log_info(
            f"[build] 平台变更（{old} -> {signature}），但跨平台缓存目录都不存在，"
            "无需清理"
        )
    else:
        ctx.log_info(
            f"[build] 无历史平台戳，记录本次归属 {signature}（无可清理的缓存）"
        )
    return result

#: 残留缓存的特征：make 去找上一份 sysroot 里的文件。
#: 真机原始报错（s5860，缓存来自 s3410）：
#:   make[2]: *** No rule to make target
#:   '/opt/host/arm-buildroot-linux-gnueabi/sysroot/usr/include/stdc-predef.h'
#: 关键词取 ``sysroot`` 与 ``No rule to make target`` 同时出现——
#: 单看前者会误伤正常的交叉编译输出，单看后者会漏掉别的缺文件场景。
_STALE_CACHE_HINT = "No rule to make target"
_STALE_CACHE_MARK = "sysroot"


def _looks_like_stale_cache(text: str) -> bool:
    """日志是否像「缓存来自别的平台」。只用于改进错误文案，不改变成败判定。"""
    return _STALE_CACHE_HINT in text and _STALE_CACHE_MARK in text


#: 悬空 autotools 宏的特征。真机原始报错（ISSUE-WORKTREE-SYMLINK-1）：
#:   aclocal: error: aclocal: file 'm4macros/lt~obsolete.m4' does not exist
#:   autoreconf: aclocal failed with exit status: 1
#:   ERROR: Failed in building XORPLUS
#: 两个关键词同时出现才算：单看 ``aclocal`` 会误伤正常的 autoreconf 输出，
#: 单看 ``does not exist`` 会把任何缺文件都算进来。
_DANGLING_MACRO_HINTS = ("aclocal failed", "does not exist")


def _looks_like_dangling_macro(text: str) -> bool:
    """日志是否像「autotools 宏目录里的软链断了」。只影响错误码与文案。"""
    low = text.lower()
    return all(h in low for h in _DANGLING_MACRO_HINTS)


#: autotools 宏目录名。上一个镜像跑 ``autoreconf`` 时 ``libtoolize`` 会把
#: ``/opt/host/share/aclocal/*.m4`` 链进这些目录；换镜像后 ``/opt/host`` 不存在，
#: 链接就悬空了，``aclocal`` 报 ``file 'lt~obsolete.m4' does not exist``
#: （ISSUE-WORKTREE-SYMLINK-1）。
#:
#: 只扫这几类目录，不做全仓 ``find -xtype l``：本 worktree 上后者有 46512 条，
#: 绝大多数是 ``pica/etc/.../data-models/*.yang`` 这类正常的模板链，全删会砸掉
#: 别的东西。判据也不止「链接断了」，而是「链接断了 **且** 目标写的是绝对路径」——
#: 相对路径的断开往往说明 checkout 不完整，那该报错而不是悄悄清理。
_AUTOTOOLS_MACRO_DIRS = ("m4macros", "m4")
_SYMLINK_MARK = "@@DANGLING@@"
#: ``xorp`` 的 m4 目录在 git 里是 untracked（主仓库有 5 个 m4 文件，worktree 里
#: 整个目录都不存在），而 ``xorp/configure.ac`` 是 ``AC_CONFIG_MACRO_DIR([m4])``。
#: 目录不存在时 aclocal 直接失败，补一个空目录就够——宏由 build.sh 自己的
#: ``autoreconf`` 生成。
_XORP_M4_REL = "xorp/m4"

#: 扫悬空软链的 shell 片段。用 ``.format`` 而不是 f-string 拼：这段里既有 shell 的
#: ``$d``/``$f``，又有 ``%s`` 和单引号，f-string 混起来极易把引号配错
#: （第一次就是这么坏的，语法检查当场报 "''(' was never closed"）。
_DANGLING_LINK_SCRIPT = (
    "for d in {dirs}; do "
    '[ -d "$d" ] || continue; '
    'for f in "$d"/* "$d"/.[!.]*; do '
    '[ -L "$f" ] || continue; '
    '[ -e "$f" ] && continue; '
    'tgt=$(readlink "$f" 2>/dev/null); '
    'case "$tgt" in '
    '/*) rm -f "$f" && echo "{mark} $f -> $tgt" ;; '
    "esac; "
    "done; "
    "done; "
    "echo @@DONE@@"
)


def _clean_dangling_macro_links(
    ctx: CapabilityContext, runner: ShellRunner, workdir: str, *, timeout: int
) -> dict[str, Any]:
    """清掉源码树里指向别处绝对路径的悬空 autotools 软链。

    为什么必须在编译前做：这类链接被 ``.gitignore`` 的 ``*.m4``/``m4/`` 覆盖，
    ``git worktree add`` 不会带过来、``git clean`` 才有，于是「同一个 worktree
    换镜像重编」必然踩。而它炸的位置是 xorplus 阶段（编译开始几分钟后），
    报错是三行 ``aclocal`` 信息，看不出跟镜像有关。

    返回 ``{"symlink_cleaned": [...], "symlink_note": str}``。失败只记警告，
    不中断编译——有些平台压根没有这些目录。
    """
    result: dict[str, Any] = {"symlink_cleaned": [], "symlink_note": ""}
    if not workdir:
        return result

    root = shlex.quote(str(workdir))
    dirs = " ".join(
        f"{root}/rootfs/package/*/{name}" for name in _AUTOTOOLS_MACRO_DIRS
    )
    dirs = f"{dirs} {root}/{shlex.quote(_XORP_M4_REL)}"
    script = _DANGLING_LINK_SCRIPT.format(dirs=dirs, mark=_SYMLINK_MARK)
    try:
        r = runner.run(script, timeout=timeout, workdir=workdir)
    except FileNotFoundError:
        return result
    if not r.ok:
        ctx.log_warn(
            f"[build] 悬空软链检查失败 exit={r.exit_code}: {r.tail(300)}"
            "（继续编译，可能在 autoreconf 阶段报宏文件缺失）"
        )
        return result

    removed: list[str] = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line.startswith(_SYMLINK_MARK):
            removed.append(line[len(_SYMLINK_MARK):].strip())
    result["symlink_cleaned"] = removed
    if removed:
        shown = "; ".join(removed[:4])
        more = f" 等 {len(removed)} 处" if len(removed) > 4 else ""
        ctx.log_info(
            f"[build] 清掉 {len(removed)} 个指向别处绝对路径的悬空软链: {shown}{more}"
        )
        result["symlink_note"] = f"清理 {len(removed)} 个悬空软链"

    # xorp 的宏目录在 worktree 里根本不存在，补一个空目录即可（幂等）。
    ensure = f"mkdir -p {root}/{shlex.quote(_XORP_M4_REL)} && echo @@DONE@@"
    try:
        r2 = runner.run(ensure, timeout=min(timeout, 60), workdir=workdir)
    except FileNotFoundError:
        return result
    if not r2.ok:
        # 目录建不出来通常说明 workdir 本身有问题，编译马上会报更有用的错。
        return result
    return result


class _NoTarget(RuntimeError):
    """既没有注入 runner，也没有 target——无法执行外部命令。"""


def _resolve_runner(
    ctx: CapabilityContext, params: dict[str, Any], default_timeout: int
) -> ShellRunner:
    """取引擎注入的 runner；拿不到就按 ctx.context['target'] 自建（TEAM_SPEC §2.3）。"""
    injected = params.get("__runner__")
    if injected is not None:
        return injected  # type: ignore[return-value]
    target = ctx.context.get("target")
    if target is None:
        raise _NoTarget()
    return ShellRunner(target, default_timeout=default_timeout)


def _timeout_hint(seconds: int) -> str:
    """超时后的处置建议。

    本地超时只杀了发起命令的那一端，编译器常常还在远端写同一棵 ``build/`` 树。
    此时自动重试等于两份编译并发（ISSUE-BUILD-TIMEOUT-RETRY-1），所以文案必须
    把「别 retry」和「等它产包后用 skip_node 跳过」直接写出来 —— 实测人工第一反应
    就是点重试，然后撞上 `configure: error: could not determine ...`。
    """
    hours = seconds / 3600
    return (
        f"；已跑满 {seconds}s（约 {hours:.1f} 小时）。超时只终止了本地执行通道，"
        "远端可能仍有编译在写同一份 build/。先确认残留编译进程"
        "（如 docker exec … ps -ef | grep build.sh）：若**还在跑**，不要去 retry"
        "（会变成两棵编译树写同一份 build/，见 ISSUE-BUILD-TIMEOUT-RETRY-1），"
        "等它自己产出镜像，然后用 skip_node 跳过本节点、从 deploy 继续；"
        "若已不在跑，清理干净后再人工 retry"
    )


_PROBE_TIMEOUT_SEC = 120


def _combined_text(r: Any) -> str:
    """stdout+stderr 的合并文本；``ExecResult.combined`` 是方法，测试替身是属性。"""
    combined = getattr(r, "combined", "")
    return (combined() if callable(combined) else str(combined or "")) or ""


def _probe_orphan_build(
    runner: Any, workdir: Any, timeout: int = _PROBE_TIMEOUT_SEC
) -> dict[str, Any]:
    """超时后回探一次：远端还有没有在写这棵树的编译进程。

    ``ISSUE-BUILD-TIMEOUT-RETRY-1`` 的残留缺口：本地超时只断了发起端，
    ``docker exec`` 里的 ``build.sh`` 会变成 PPID=0 的孤儿继续编译。人看到红灯
    第一反应是 retry，于是两棵编译树写同一份 ``build/``；或者反过来，编译其实
    早就死了，人还在傻等。两种都靠人工 ``ps`` 才发现，太晚。

    这里只做**观测**，不杀进程：拿到事实交给提示文案，并且（超时时）让
    引擎知道产物可能稍后才出现。探测失败返回 ``unknown``，绝不假装「没在跑」。
    """
    pattern = "build.sh"
    cmd = (
        f"cd {workdir or '.'} 2>/dev/null; "
        f"ps -eo pid,ppid,etime,args 2>/dev/null | grep -F '{pattern}' "
        f"| grep -v grep || true"
    )
    try:
        r = runner.run(cmd, timeout=timeout, workdir=str(workdir) if workdir else None)
    except Exception as exc:  # 目标机不可达/无 ps：观测不到就说观测不到
        return {"orphan_unknown": True, "orphan_error": str(exc)[:200]}

    text = _combined_text(r)
    if not getattr(r, "ok", True):
        return {"orphan_unknown": True, "orphan_error": (text or "ps 探测失败")[:200]}

    procs = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # grep -F 'build.sh' 也会匹配到探测命令自身（ps 里能看到 shell 的 -c 字符串），
    # 用 ps 自己的 args 前缀粗筛：要求行里有 build.sh 且带脚本执行特征。
    procs = [p for p in procs if "build.sh" in p and "grep" not in p]
    return {
        "orphan_running": bool(procs),
        "orphan_processes": procs[:5],
        "orphan_unknown": False,
    }


def _preflight_workspace(
    runner: Any, workdir: Any, timeout: int = _PROBE_TIMEOUT_SEC
) -> dict[str, Any]:
    """起编译前确认同一棵树上没有另一份编译（ISSUE-ORPHAN-EXEC-1）。

    容器内 args 只有 ``bash ./build.sh s5860``，判断不了是不是这个 worktree，
    所以命中即拒绝，另留 ``preflight_busy=off`` 让人放行。
    """
    probe = _probe_orphan_build(runner, workdir, timeout)
    if probe.get("orphan_running"):
        return {
            "workspace_busy": True,
            "workspace_processes": probe.get("orphan_processes") or [],
        }
    if probe.get("orphan_unknown"):
        # None 与「确认空闲」的 False 分开：看不到不等于没在跑，但也不该卡死编译。
        return {
            "workspace_busy": None,
            "workspace_probe_error": probe.get("orphan_error") or "ps 探测失败",
        }
    return {"workspace_busy": False}


def _timeout_hint(seconds: int, probe: dict[str, Any] | None = None) -> str:
    """超时后的处置建议。

    本地超时只杀了发起命令的那一端，编译器常常还在远端写同一棵 ``build/`` 树。
    此时自动重试等于两份编译并发（ISSUE-BUILD-TIMEOUT-RETRY-1），所以文案必须
    把「别 retry」和「等它产包后用 skip_node 跳过」直接写出来 —— 实测人工第一反应
    就是点重试，然后撞上 `configure: error: could not determine ...`。

    给了 ``probe`` 时不再让人自己去 ``ps``：直接把回探结果写进提示，
    「还在跑」与「已经没了」给出相反的动作建议。
    """
    hours = seconds / 3600
    base = (
        f"；已跑满 {seconds}s（约 {hours:.1f} 小时）。超时只终止了本地执行通道，"
        "远端可能仍有编译在写同一份 build/"
    )
    pr = probe or {}
    if pr.get("orphan_running"):
        sample = "；".join(pr.get("orphan_processes") or [])[:300]
        return (
            base + f"。回探结果：**仍在跑**（{sample}）。"
            "不要 retry（会变成两棵编译树写同一份 build/，见 ISSUE-BUILD-TIMEOUT-RETRY-1），"
            "等它自己产出镜像，然后用 skip_node 跳过本节点、从 deploy 继续"
        )
    if pr and not pr.get("orphan_unknown"):
        return (
            base + "。回探结果：**已无编译进程**，说明确实中断了；"
            "清理干净（残留的 .o/.lo 与 configure 状态）后可人工 retry"
        )
    return (
        base
        + "。先确认残留编译进程（如 docker exec … ps -ef | grep build.sh）："
        "若**还在跑**，不要去 retry（会变成两棵编译树写同一份 build/，"
        "见 ISSUE-BUILD-TIMEOUT-RETRY-1），等它自己产出镜像，然后用 skip_node "
        "跳过本节点、从 deploy 继续；若已不在跑，清理干净后再人工 retry"
    )


def _resolve_timeout(params: dict[str, Any], default: int | None = None) -> int:
    """timeout 必须显式给到每条外部命令（TEAM_SPEC §3 规则 6）。

    设计 §8.2 的字段名是 timeout_sec；新数据要整型，这里同时容忍 "1800" 这类字符串
    （YAML 模板插值后可能变成字符串）。
    """
    if default is None:
        # 真编译首次可能 3-4 小时，默认值来自 BUGFIX_BUILD_TIMEOUT_SEC
        default = node_timeout_sec(
            params, env_int("BUGFIX_BUILD_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
        )
    raw = params.get("timeout_sec")
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _as_command_list(command: Any) -> list[str]:
    """规范化命令输入。

    允许两种形态：字符串（原样交给 shell）与列表（逐条顺序执行）。
    §1.7 只要求「可配置」，没规定形态；列表形态让「先 configure 再 make」这种
    多步构建不必在 YAML 里写成一长串 ``&&``。
    """
    if command is None:
        return []
    if isinstance(command, str):
        text = command.strip()
        return [text] if text else []
    if isinstance(command, (list, tuple)):
        return [str(c).strip() for c in command if str(c).strip()]
    return [str(command).strip()]


def _as_glob_list(raw: Any) -> list[str]:
    """产物 glob 规范化：容忍字符串 / 逗号分隔字符串 / 列表。"""
    if not raw:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(p).strip() for p in raw if str(p).strip()]
    return [str(raw).strip()]


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stale_artifacts(
    artifacts: list[dict[str, Any]], started_at: Any
) -> list[dict[str, Any]]:
    """挑出「比本次任务开始还旧」的产物。

    编译报 exit 0 不代表产物是这次生成的：``build/`` 里可能留着上一轮的镜像，
    make 认为无事可做就直接成功。门禁只看退出码与日志，这种陈旧产物会一路
    流到部署，最后刷上去的是上一版固件。
    """
    text = str(started_at or "")
    if not text:
        return []
    try:
        begin = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return []
    # 留 60 秒余量：目标机与平台时钟常有几秒差，卡太死会误报。
    limit = begin.timestamp() - 60
    stale: list[dict[str, Any]] = []
    for entry in artifacts:
        raw = str(entry.get("mtime") or "").strip()
        if not raw:
            continue
        try:
            if float(raw) < limit:
                stale.append(entry)
        except ValueError:
            continue
    return stale


def _elapsed_sec(started_at: Any) -> float:
    """从 ISO 时间戳算到现在的秒数；算不出就返回 0（不编造耗时）。"""
    text = str(started_at or "")
    if not text:
        return 0.0
    try:
        begin = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return 0.0
    return round((datetime.now(timezone.utc) - begin).total_seconds(), 3)


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOCKER_LAUNCH_RE = re.compile(r"\bdocker\s+(?:exec|run)\b")


def _docker_has_env(command: str, name: str) -> bool:
    """命令里是否已把 ``name`` 交给 docker（``-e``/``--env`` 的三种写法）。"""
    return any(
        token in command
        for token in (f"-e {name}", f"--env {name}", f"--env={name}", f"-e{name}=")
    )


def _inject_docker_env(command: str, names: list[str]) -> str:
    """补不带值的 ``-e KEY``：表示从当前环境继承，正好接住 ``_bgjob._script`` 的 export。"""
    if not _DOCKER_LAUNCH_RE.search(command):
        return command
    missing = [name for name in names if not _docker_has_env(command, name)]
    if not missing:
        return command
    flags = "".join(f" -e {name}" for name in missing)
    return _DOCKER_LAUNCH_RE.sub(lambda m: m.group(0) + flags, command)


def _apply_docker_env(
    ctx: Any, commands: list[str], env: dict[str, str], mode: Any
) -> list[str]:
    """把 ``env`` 送进容器；``mode="off"`` 不改命令，只在缺 ``-e`` 时告警。

    export 只作用于宿主机那层 shell，docker exec 不继承（ISSUE-BUILD-PARALLEL-1）。
    """
    if not env:
        return commands
    names = [name for name in env if _ENV_NAME_RE.match(name)]
    if not names:
        return commands
    if str(mode or "auto").strip().lower() == "off":
        warn = _docker_env_gap(commands, names)
        if warn:
            ctx.log_warn(f"[build] {warn}")
        return commands
    fixed = [_inject_docker_env(command, names) for command in commands]
    if fixed != commands:
        ctx.log_info(
            f"[build] 已把 {', '.join(names)} 注入 docker exec/run（不带值的 -e，从当前环境继承）"
        )
    return fixed


def _as_jobs(raw: Any) -> int | None:
    """正整数才算数；``-jabc``/``-j0`` 当作没给，别把非法值塞给 make。"""
    if raw in (None, "", 0):
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _resolve_env(params: dict[str, Any]) -> dict[str, str]:
    """``env`` + ``jobs``（合成 ``MAKEFLAGS=-jN``）；显式 MAKEFLAGS 优先。"""
    env_raw = params.get("env") or {}
    env: dict[str, str] = {}
    if isinstance(env_raw, dict):
        env = {str(k): str(v) for k, v in env_raw.items() if v is not None}
    jobs = _as_jobs(params.get("jobs"))
    if jobs and "MAKEFLAGS" not in env:
        env["MAKEFLAGS"] = f"-j{jobs}"
    return env


def _docker_env_gap(commands: list[str], names: list[str]) -> str:
    """``docker_env=off`` 时检查 env 是否真的能进容器，穿不过去返回一句告警。"""
    launches = [c for c in commands if _DOCKER_LAUNCH_RE.search(c)]
    if not launches:
        return ""
    for name in names:
        if all(_docker_has_env(command, name) for command in launches):
            continue
        return (
            f"构建命令走 docker exec，但没带 `-e {name}`："
            "容器里拿不到平台导出的这份环境（实测容器内 `$MAKEFLAGS` 为空），"
            f"并行度不会生效。在命令的 `docker exec` 后加不带值的 `-e {name}` 即可继承，"
            "或把 docker_env 改回 auto 让平台自动补"
        )
    return ""


def _summarise_run(results: list[ExecResult]) -> str:
    """把多步执行的尾部日志拼起来，用于失败时给人看。"""
    chunks: list[str] = []
    for r in results:
        chunks.append(f"$ {r.command}")
        tail = r.tail(2000).strip()
        if tail:
            chunks.append(tail)
        chunks.append(f"[exit {r.exit_code}]")
    return "\n".join(chunks)


class BuildRunCapability(BaseCapability):
    """``build.run``：在目标机上执行构建命令，归档日志与产物清单。

    in:
        workdir        str  构建目录（通常来自 nodes.prepare_repo.output.workdir）
        command        str | list[str]  构建命令，必须由上游参数给（§1.7）
        timeout_sec    int  单步超时（默认 21600，见 DEFAULT_TIMEOUT_SEC）
        env            dict 追加环境变量（叠加在目标机环境之上）
        artifact_globs str | list[str] 构建产物 glob，用于产出 artifacts[]
        skip_if_no_op  bool 命令为空时是否直接成功（默认 False，空命令算配置错误）

    out:
        status           "success" | "failed" | "timeout"
        exit_code        int | None
        log_artifact_id  str  日志 artifact 的 rel_path（引擎随后回填 DB id）
        log_sha256       str
        artifacts        list[{path, size, sha256, mtime}]  产物在目标机上的位置
        duration_sec     float
        steps            list[{command, exit_code, timed_out, duration_ms}]
        stdout_tail      str
    """

    name = "build.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        action = str(params.get("action") or "run")
        if action == "submit":
            return self._submit(ctx, params)
        if action == "collect":
            return self._collect(ctx, params)
        if action == "stop":
            return self._stop(ctx, params)
        return self._run_sync(ctx, params)

    # ------------------------------------------------------------ 后台两步

    def _submit(
        self, ctx: CapabilityContext, params: dict[str, Any]
    ) -> CapabilityResult:
        """把编译提交到目标机后台，立刻返回句柄。

        句柄由引擎落进 ``node_run.external_json``：进程重启后按它回探，
        任务还在跑就接着等，不必从头再编一遍（ISSUE-BUILD-LONG-TASK-1）。
        """
        commands = _as_command_list(params.get("command"))
        if not commands:
            return CapabilityResult.failure(
                "MISSING_COMMAND",
                "build.run 缺少 params.command；构建命令必须来自节点参数（设计 §1.7）",
                retryable=False,
            )

        workdir = params.get("workdir") or ctx.workdir
        timeout = _resolve_timeout(params)
        env = _resolve_env(params)
        # 注入过 -e 的命令只用于执行：平台戳按原始命令算，否则改一次并行度
        # 就会被判成「换了平台」，白白清掉几十分钟的 build/ 缓存。
        exec_commands = _apply_docker_env(ctx, commands, env, params.get("docker_env"))

        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        busy = self._preflight(ctx, runner, workdir, params)
        if isinstance(busy, CapabilityResult):
            return busy

        # 缓存与软链必须在提交前处理：编译一旦在后台跑起来，清 build/ 就是
        # 在拆别人正在用的地基。
        global_globs = _as_glob_list(params.get("artifact_globs"))
        cache_info = _prepare_platform_cache(
            ctx, runner, str(workdir) if workdir else None, commands, global_globs,
            timeout=min(timeout, 600),
            policy=str(params.get("platform_cache") or "auto"),
        )
        link_info = _clean_dangling_macro_links(
            ctx, runner, str(workdir) if workdir else "", timeout=min(timeout, 300)
        )

        base_dir, err = prepare_remote_dir(runner)
        if err:
            return CapabilityResult.failure("REMOTE_DIR_FAILED", err, retryable=True)

        job_name = f"build-{ctx.run_id}-{ctx.node_run_id}"
        handle, err = _bgjob.start_job(
            runner,
            commands=exec_commands,
            workdir=str(workdir) if workdir else None,
            base_dir=base_dir,
            job_name=job_name,
            timeout=min(timeout, 120),
            env=env,
        )
        if err:
            return CapabilityResult.failure(
                "BG_SUBMIT_FAILED", err, retryable=True, **cache_info, **link_info
            )
        handle["artifact_globs"] = _as_glob_list(params.get("artifact_globs"))
        handle["timeout_sec"] = timeout
        handle["started_at"] = _utcnow()
        ctx.log_info(
            f"[build] 已提交后台编译 pid={handle.get('pid_path')}，"
            f"日志 {handle['log_path']}"
        )
        return CapabilityResult(
            ok=True,
            summary=f"编译已提交后台（{len(commands)} 步），等待完成",
            outputs={
                "status": "submitted",
                "handle": handle,
                "workdir": str(workdir) if workdir else None,
                "command": commands,
                **cache_info,
                **link_info,
            },
        )

    def _collect(
        self, ctx: CapabilityContext, params: dict[str, Any]
    ) -> CapabilityResult:
        """回探后台编译：还在跑就返回 pending，结束了就按同步路径的语义收尾。"""
        handle = params.get("handle") or {}
        if not isinstance(handle, dict) or not handle.get("exit_path"):
            return CapabilityResult.failure(
                "BG_HANDLE_MISSING",
                "collect 需要 submit 返回的 handle（引擎会把它从 node_run 带回来）",
                retryable=False,
            )

        workdir = handle.get("workdir")
        timeout = int(handle.get("timeout_sec") or _resolve_timeout(params))
        globs = handle.get("artifact_globs") or []
        started_at = handle.get("started_at")
        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )

        probe = _bgjob.probe_job(runner, handle)
        state = probe.get("state")
        if state in ("running", "unknown"):
            # unknown 不等于结束：连不上就继续等，判失败会把还在编的任务丢掉。
            return CapabilityResult(
                ok=True,
                summary=f"编译仍在后台执行（{state}）",
                outputs={"status": "pending", "probe_state": state, "handle": handle},
            )

        log_text = _bgjob.read_log_tail(runner, str(handle.get("log_path") or ""))
        exit_code = probe.get("exit_code")
        status = "success"
        if state == "gone":
            # 进程没了又没写退出码：被 SIGKILL 或机器重启掐掉，结果不可知。
            status = "lost"
            exit_code = None
        elif exit_code not in (None, 0):
            status = "failed" if exit_code != 124 else "timeout"

        log_ev = self.save_text(
            ctx,
            "build.log",
            log_text or "<后台编译没有留下日志>\n",
            EvidenceType.LOG,
            summary=f"构建日志（status={status}）",
            meta={"status": status, "exit_code": exit_code},
        )
        artifacts = self._collect_artifacts(
            ctx, runner, workdir, _as_glob_list(globs), timeout=min(timeout, 300)
        )
        stale = _stale_artifacts(artifacts, started_at)
        step = {
            "command": " ".join(handle.get("commands") or []),
            "exit_code": exit_code,
            "timed_out": status == "timeout",
            "duration_ms": 0,
            "truncated": False,
        }
        outputs: dict[str, Any] = {
            "status": status,
            "exit_code": exit_code,
            "log_artifact_id": log_ev.meta["rel_path"],
            "log_sha256": log_ev.meta["sha256"],
            "artifacts": artifacts,
            "artifact_count": len(artifacts),
            "stale_artifacts": stale,
            "duration_sec": _elapsed_sec(handle.get("started_at")),
            "steps": [step],
            "stdout_tail": (log_text or "")[-2000:],
            "workdir": workdir,
            "command": handle.get("commands") or [],
            "log_path": handle.get("log_path"),
        }

        if stale:
            names = "、".join(str(a.get("name") or a.get("path")) for a in stale[:5])
            return CapabilityResult.failure(
                "BUILD_ARTIFACT_STALE",
                f"编译报成功，但 {len(stale)} 个产物比本次任务开始还旧（{names}）。"
                "make 判定无事可做，这些是上一轮遗留的文件；刷上去就是旧固件。"
                "确认 build/ 干净后带 platform_cache=always 重跑，或先清掉旧产物",
                retryable=False,
                **outputs,
            )

        if status == "success":
            return CapabilityResult(
                ok=True,
                summary=(
                    f"构建成功（{len(artifacts)} 个产物，"
                    f"{outputs['duration_sec']}s）"
                ),
                outputs=outputs,
                evidence=[log_ev],
                exit_code=0,
            )

        if status == "lost":
            return CapabilityResult.failure(
                "BUILD_LOST",
                f"后台编译进程已消失但没有留下退出码，结果不可知"
                f"（日志在 {handle.get('log_path')}）。确认现场后人工重试或 skip_node",
                retryable=False,
                **outputs,
            )

        tail = (log_text or "")[-3000:] or "<无输出>"
        code = "BUILD_TIMEOUT" if status == "timeout" else "BUILD_FAILED"
        hint = ""
        if _looks_like_stale_cache(tail):
            code = "BUILD_STALE_CACHE"
            hint = (
                "；日志里出现 sysroot 路径找不到，通常是 build/ 里残留了"
                "另一个平台的构建缓存。确认后带 platform_cache=always 重跑"
            )
        elif _looks_like_dangling_macro(tail):
            code = "BUILD_DANGLING_MACROS"
            hint = "；aclocal 报宏文件不存在，查 m4macros 下的断链后重跑"
        return CapabilityResult.failure(
            code,
            f"构建失败（exit={exit_code}）：{tail}{hint}",
            retryable=(code not in _NON_RETRYABLE_BUILD),
            **outputs,
        )

    def _stop(
        self, ctx: CapabilityContext, params: dict[str, Any]
    ) -> CapabilityResult:
        """终止提交出去的后台编译（``cancel_run`` 用）。

        只改库状态不杀进程，等于让一份两小时的编译继续占用 ``build/``，
        下一轮再撞 ISSUE-ORPHAN-EXEC-1。
        """
        handle = params.get("handle") or {}
        if not isinstance(handle, dict) or not handle.get("pid_path"):
            return CapabilityResult.failure(
                "BG_HANDLE_MISSING", "stop 需要 submit 返回的 handle", retryable=False
            )
        try:
            runner = _resolve_runner(ctx, params, int(handle.get("timeout_sec") or 90))
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )
        outcome = _bgjob.stop_job(runner, handle)
        ctx.log_info(f"[build] {outcome['message']}")
        # 停不掉不算编译失败：run 已经被取消了，这里只负责尽力清理现场。
        return CapabilityResult(
            ok=True,
            summary=outcome["message"],
            outputs={"status": "stopped", "stopped": outcome["stopped"], **outcome},
        )

    def _preflight(
        self,
        ctx: CapabilityContext,
        runner: Any,
        workdir: Any,
        params: dict[str, Any],
    ) -> dict[str, Any] | CapabilityResult:
        """占用预检。通过返回 busy 字典，不通过直接返回失败的 CapabilityResult。"""
        busy: dict[str, Any] = {}
        if str(params.get("preflight_busy") or "auto") == "off":
            return busy
        busy = _preflight_workspace(runner, workdir)
        if busy.get("workspace_busy"):
            sample = "；".join(busy.get("workspace_processes") or [])
            return CapabilityResult.failure(
                "WORKSPACE_BUSY",
                f"构建目录 {workdir or '<default>'} 已有一份编译在跑"
                f"（{sample[:300] or '<未取到进程行>'}）。再起一份会变成两棵编译树"
                "写同一份 build/，第二个只会报「git clone 到非空目录」这类与真实"
                "原因无关的错（ISSUE-ORPHAN-EXEC-1）。等它跑完用 skip_node 跳过本"
                "节点，或确认那是别的 worktree 的编译后带 preflight_busy=off 重跑",
                retryable=False,
                workdir=str(workdir) if workdir else None,
                **busy,
            )
        if busy.get("workspace_busy") is None:
            ctx.log_warn(
                "[build] 无法确认构建目录是否被占用"
                f"（{busy.get('workspace_probe_error')}），按未被占用继续"
            )
        return busy

    def _run_sync(
        self, ctx: CapabilityContext, params: dict[str, Any]
    ) -> CapabilityResult:
        commands = _as_command_list(params.get("command"))
        if not commands:
            if params.get("skip_if_no_op"):
                # 显式允许「这个仓库不需要编译」的场景，但必须由调用方声明，
                # 不能让空命令默默变成成功（那是吞异常，违反 §3 规则 5）。
                return CapabilityResult(
                    ok=True,
                    summary="未提供构建命令（skip_if_no_op=true），跳过编译",
                    outputs={
                        "status": "skipped",
                        "exit_code": None,
                        "log_artifact_id": "",
                        "artifacts": [],
                        "duration_sec": 0.0,
                        "steps": [],
                    },
                )
            return CapabilityResult.failure(
                "MISSING_COMMAND",
                "build.run 缺少 params.command；构建命令必须来自节点参数（设计 §1.7），"
                "不允许在能力内硬编码",
                retryable=False,
            )

        workdir = params.get("workdir") or ctx.workdir
        timeout = _resolve_timeout(params)
        env = _resolve_env(params)
        # 同 _submit：平台戳按原始命令算，注入的 -e 只影响执行。
        exec_commands = _apply_docker_env(ctx, commands, env, params.get("docker_env"))

        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        # 别人正在写的树上不能起编译（ISSUE-ORPHAN-EXEC-1），且必须排在清缓存之前。
        busy = self._preflight(ctx, runner, workdir, params)
        if isinstance(busy, CapabilityResult):
            return busy

        # 跨平台缓存：build/ 是共用的，换平台后残留的 .d 会让 make 去找
        # 上一份 sysroot（ISSUE-BUILD-STALE-CACHE-1）。必须在执行前处理，
        # 不能等到失败再补救——那时已经白跑了几十分钟。
        global_globs = _as_glob_list(params.get("artifact_globs"))
        cache_info = _prepare_platform_cache(
            ctx, runner, str(workdir) if workdir else None, commands, global_globs,
            timeout=min(timeout, 600),
            policy=str(params.get("platform_cache") or "auto"),
        )

        # 源码树里的悬空 autotools 软链（ISSUE-WORKTREE-SYMLINK-1）：与缓存是
        # 两码事——清 ``build/`` 救不了它，它炸在 xorplus 的 autoreconf 上。
        link_info = _clean_dangling_macro_links(
            ctx, runner, str(workdir) if workdir else "", timeout=min(timeout, 300)
        )

        results: list[ExecResult] = []
        status = "success"
        # 给产物时效校验用：比这更旧的文件不是本次编出来的。
        run_started_at = _utcnow()
        # 构建的真实退出码。成功时是 0，不能留 None：
        # 门禁的 accept_when 会写 ``nodes.build.output.exit_code == 0``，
        # 若成功回 None 这条条件恒为假，门禁永远过不去。
        # （原实现叫 failed_exit，只在失败分支赋值，成功时输出 None —— 真实缺陷。）
        build_exit: int | None = 0

        for command in exec_commands:
            ctx.log_info(f"[build] $ {command}  (cwd={workdir or '<default>'}, timeout={timeout}s)")
            try:
                r = runner.run(
                    command,
                    timeout=timeout,
                    workdir=str(workdir) if workdir else None,
                    env=env or None,
                )
            except FileNotFoundError as exc:
                # 目标机连 bash 都没有：这是环境问题，重试无意义
                return CapabilityResult.failure(
                    "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
                )
            results.append(r)

            if r.exit_code == _EXIT_WORKDIR_MISSING:
                return CapabilityResult.failure(
                    "WORKDIR_MISSING",
                    f"构建目录不存在: {workdir}；请确认 prepare_repo 节点的 workdir 是否正确",
                    retryable=False,
                    workdir=str(workdir) if workdir else None,
                    steps=[self._step(r) for r in results],
                )
            if r.timed_out:
                status = "timeout"
                build_exit = r.exit_code
                break
            if not r.ok:
                status = "failed"
                build_exit = r.exit_code
                break

        duration_sec = round(sum(r.duration_ms for r in results) / 1000.0, 3)
        log_text = _summarise_run(results) + "\n"

        # 日志无论成败都落盘：失败时的 tail 是唯一的诊断依据（§3 规则 1）。
        log_ev = self.save_text(
            ctx,
            "build.log",
            log_text,
            EvidenceType.LOG,
            summary=f"构建日志（status={status}）",
            meta={"status": status, "exit_code": build_exit},
        )

        artifacts = self._collect_artifacts(
            ctx, runner, workdir, _as_glob_list(params.get("artifact_globs")),
            timeout=min(timeout, 300),
        )
        stale = _stale_artifacts(artifacts, run_started_at)

        outputs: dict[str, Any] = {
            "status": status,
            "exit_code": build_exit,
            "log_artifact_id": log_ev.meta["rel_path"],
            "log_sha256": log_ev.meta["sha256"],
            "artifacts": artifacts,
            "artifact_count": len(artifacts),
            "stale_artifacts": stale,
            "duration_sec": duration_sec,
            "steps": [self._step(r) for r in results],
            "stdout_tail": results[-1].tail(2000) if results else "",
            "workdir": str(workdir) if workdir else None,
            "command": commands,
            **busy,
            **cache_info,
            **link_info,
        }

        if status == "success" and stale:
            names = "、".join(str(a.get("name") or a.get("path")) for a in stale[:5])
            return CapabilityResult.failure(
                "BUILD_ARTIFACT_STALE",
                f"编译报成功，但 {len(stale)} 个产物比本次任务开始还旧（{names}）。"
                "make 判定无事可做，这些是上一轮遗留的文件；刷上去就是旧固件。"
                "确认 build/ 干净后带 platform_cache=always 重跑，或先清掉旧产物",
                retryable=False,
                **outputs,
            )

        if status != "success":
            # §1.10：编译失败可重试（环境抖动居多）。
            code = "BUILD_TIMEOUT" if status == "timeout" else "BUILD_FAILED"
            tail = results[-1].tail(3000) if results else "<无输出>"
            hint = ""
            probe: dict[str, Any] = {}
            if status == "timeout":
                # 超时是唯一会留下孤儿编译的场景：回探一次，把「还在跑/已经没了」
                # 写进提示与产物，人工不必再自己 ps（ISSUE-BUILD-TIMEOUT-RETRY-1）。
                probe = _probe_orphan_build(runner, workdir)
                hint = _timeout_hint(timeout, probe)
            elif _looks_like_stale_cache(tail):
                # 这一条几乎总是「换了平台但 build/ 里还是上一个平台的产物」。
                # 不自动重试（重试同一条件还会失败），要人确认后带
                # platform_cache=always 重跑。
                code = "BUILD_STALE_CACHE"
                hint = (
                    "；日志里出现 sysroot 路径找不到，通常是 build/ 里残留了"
                    "另一个平台的构建缓存。确认后带 platform_cache=always 重跑，"
                    "或手工清掉 build/sdk、build/arm、build/linux"
                )
            elif _looks_like_dangling_macro(tail):
                # 清 ``build/`` 救不了：问题在**源码树**里（ISSUE-WORKTREE-SYMLINK-1）。
                # 本方法在编译前已经清过一轮，还报这个说明链接是在编译过程中
                # 由 autoreconf/libtoolize 新造出来的，或路径不在扫描范围内。
                code = "BUILD_DANGLING_MACROS"
                hint = (
                    "；aclocal 报宏文件不存在，通常是源码树里残留了上一个镜像的"
                    "悬空软链（指向 /opt/host/... 之类不存在的绝对路径）。"
                    "查 rootfs/package/*/m4macros 与 xorp/m4 下的链接目标，"
                    "删掉断链后重跑"
                )
            # 注意：outputs 里已经带 "exit_code"，这里不能再显式传 exit_code=，
            # 否则 failure() 会收到重复关键字参数而抛 TypeError。
            return CapabilityResult.failure(
                code,
                f"构建{'超时' if status == 'timeout' else '失败'}"
                f"（exit={build_exit}）：{tail}{hint}",
                retryable=(code not in _NON_RETRYABLE_BUILD),
                **outputs,
                **probe,
            )

        summary = f"构建成功（{len(results)} 步，{duration_sec}s，{len(artifacts)} 个产物）"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[log_ev], exit_code=0
        )

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _step(r: ExecResult) -> dict[str, Any]:
        return {
            "command": r.command,
            "exit_code": r.exit_code,
            "timed_out": r.timed_out,
            "duration_ms": r.duration_ms,
            "truncated": r.truncated,
        }

    def _collect_artifacts(
        self,
        ctx: CapabilityContext,
        runner: ShellRunner,
        workdir: Any,
        globs: list[str],
        *,
        timeout: int,
    ) -> list[dict[str, Any]]:
        """在目标机上展开 glob，返回 {path,size,sha256}。

        为什么用 ``stat`` + ``sha256sum`` 而不是把文件读回来：
        产物可能很大，读回本进程再算哈希既慢又占内存；目标机上算一次即可。
        sha256sum 缺失时降级为 sha256=""，不编造摘要（§3 规则 1）。
        """
        if not globs or not workdir:
            return []

        # 单个 shell 循环完成展开：避免 glob 过大时产生 N 次 SSH 往返。
        #
        # 为什么用 ``compgen -G`` 而不是 ``for f in <pattern>``：
        # pattern 必须过 shlex.quote（用户给的模式里可能带空格或分号，裸拼进
        # 脚本就是命令注入）。但引号一旦进入 ``for f in`` 的列表，就会抑制
        # glob 展开——``for f in '*.bin'`` 只得到字面量 ``*.bin``，
        # ``[ -f "*.bin" ]`` 恒假，脚本静默输出空清单（exit 仍是 0，
        # 失败被当成「没有产物」吞掉）。
        # 因此引号只包住「交给 compgen 的模式参数」，展开交给 compgen；
        # 它每个匹配输出一行，再由 ``while IFS= read -r`` 逐行读，
        # 文件名里的空格因此不会被当成分隔符（不能用 ``for f in $(...)``，
        # 那会按 IFS 拆词）。
        #
        # 一个 pattern 都没命中时 compgen 返回非 0，``|| true`` 兜住它，
        # 避免整个脚本失败——空清单是合法结果，不该记成收集失败。
        #
        # 同一文件被多个 pattern 命中时会重复输出（与旧实现语义一致：
        # 旧代码的 ``[ -f ]`` 也不去重）。保留重复而不加 seen 集合，是因为
        # 去重需要额外的临时文件或关联数组，而 artifacts[] 只用于清单展示
        # 与 deploy 取 path，重复项不产生副作用；为去重扩大改动面不划算。
        pattern_args = " ".join(shlex.quote(g) for g in globs)
        script = (
            f"for pat in {pattern_args}; do\n"
            "  while IFS= read -r f || [ -n \"$f\" ]; do\n"
            "    [ -f \"$f\" ] || continue\n"
            '    sz=$(wc -c <"$f" 2>/dev/null | tr -d " ")\n'
            '    mt=$(date -r "$f" +%s 2>/dev/null || echo "")\n'
            "    if command -v sha256sum >/dev/null 2>&1; then\n"
            '      sh=$(sha256sum "$f" | cut -d" " -f1)\n'
            "    else\n"
            '      sh=""\n'
            "    fi\n"
            '    printf "@@ART@@%s\\t%s\\t%s\\t%s\\n" "$f" "$sz" "$sh" "$mt"\n'
            '  done < <(compgen -G "$pat" || true)\n'
            "done"
        )
        try:
            r = runner.run(script, timeout=timeout, workdir=str(workdir))
        except FileNotFoundError:
            return []
        if not r.ok and r.exit_code != 0:
            # 产物收集失败不推翻构建结论，但要在日志里说明，避免悄悄少报产物。
            ctx.log_warn(
                f"[build] 产物收集失败 exit={r.exit_code}: {r.tail(300)}"
            )
            return []

        found: list[dict[str, Any]] = []
        for line in r.stdout.splitlines():
            # 只认本脚本自己的输出行，见 _ARTIFACT_MARK 的注释。
            if not line.startswith(_ARTIFACT_MARK):
                continue
            line = line[len(_ARTIFACT_MARK):]
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            path = parts[0].strip()
            if not path:
                continue
            size_raw = parts[1].strip()
            entry: dict[str, Any] = {
                # §8.2 的 artifacts 契约是 [{name, artifact_id, sha256}]；
                # 这里额外给 path/size，因为产物留在目标机上，没有 artifact_id
                # （我们不把二进制搬进本机产物库，理由见模块 docstring），
                # 下游 deploy.run 需要 path 才能部署。
                "name": path.rsplit("/", 1)[-1],
                "path": path,
                "artifact_id": "",
                "size": int(size_raw) if size_raw.isdigit() else None,
                "sha256": parts[2].strip() if len(parts) > 2 else "",
            }
            if len(parts) > 3 and parts[3].strip():
                entry["mtime"] = parts[3].strip()
            found.append(entry)
        return found


register(BuildRunCapability())
