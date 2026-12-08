"""Git 能力：worktree 准备 + 只读查询。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.5、§8.1；`docs/TEAM_SPEC.md` §3 规则 3。

为什么只做「worktree 创建 + 读」：
  V1 §14 明令禁止平台 commit/push/merge——代码改动必须由 Harness 完成并可审查。
  这里用 ``_READ_ONLY_VERBS`` 白名单机械地拦掉越权命令，而不是只靠注释约定：
  将来有人手滑加一句 ``commit``，会在调用点直接抛异常转成能力失败，而不是悄悄改仓库。

为什么 worktree 而不是 branch：
  §1.5 的三条理由都指向「不打扰用户主工作区」。因此即使主工作区是脏的
  （``git status`` 非空）也**不阻塞**——那正是 worktree 要解决的问题；
  我们只把脏状态作为 ``repo_dirty`` 上报，让人知道基线可能不干净。
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from ._exec import ExecResult, ShellRunner
from .registry import BaseCapability, register

__all__ = [
    "GitCapability",
    "GitDiffCapability",
    "GitListChangedCapability",
    "GitPrepareWorkspaceCapability",
    "GitStatusCapability",
]

#: 允许执行的 git 子命令。``worktree`` / ``submodule`` 是会写仓库元数据的动词
#: （§1.5 明确要求 worktree），其余全是只读。commit/push/merge/rebase/reset
#: 一律不在名单里——``submodule update`` 只做 checkout 不做 rebase，见
#: ``_init_submodules`` 里对 ``--checkout`` 的解释。
_READ_ONLY_VERBS = frozenset(
    {
        "rev-parse",
        "status",
        "diff",
        "worktree",
        "submodule",
        "log",
        "show",
        "ls-files",
        "merge-base",
        "for-each-ref",
        "cat-file",
        "config",
    }
)

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py），单独区分便于定位配置错误。
_EXIT_WORKDIR_MISSING = 97


class GitCommandNotAllowed(RuntimeError):
    """内部防线：试图执行白名单外的 git 命令。"""


def _quote(value: str) -> str:
    return shlex.quote(str(value))


def _runner(ctx: CapabilityContext, params: dict[str, Any], timeout: int) -> ShellRunner:
    """取引擎注入的 runner；拿不到就按 target 自建（TEAM_SPEC §2.3）。"""
    injected = params.get("__runner__")
    if injected is not None:
        return injected  # type: ignore[return-value]
    target = ctx.context.get("target")
    if target is None:
        raise _NoTarget()
    return ShellRunner(target, default_timeout=timeout)


class _NoTarget(RuntimeError):
    """既没有注入 runner，也没有 target——无法执行外部命令。"""


def _git(
    runner: ShellRunner,
    args: str,
    *,
    workdir: str,
    timeout: int = 120,
) -> ExecResult:
    """跑一条 git 命令。动词白名单在这里统一校验。"""
    parts = args.split()
    verb = parts[0] if parts else ""
    if verb not in _READ_ONLY_VERBS:
        raise GitCommandNotAllowed(
            f"git 能力不允许执行 {verb!r}：V1 §14 禁止平台 commit/push/merge"
        )
    return runner.run(f"git {args}", timeout=timeout, workdir=workdir)


def _git_in(
    runner: ShellRunner,
    repo: str,
    args: str,
    *,
    timeout: int = 120,
) -> ExecResult:
    """在指定仓库目录内执行，不依赖 ``cd``（避免 workdir 与 -C 的语义差异）。"""
    parts = args.split()
    verb = parts[0] if parts else ""
    if verb not in _READ_ONLY_VERBS:
        raise GitCommandNotAllowed(f"git 能力不允许执行 {verb!r}")
    return runner.run(f"git -C {_quote(repo)} {args}", timeout=timeout)


def _branch_safe(run_id: str) -> str:
    """把 run_id 变成合法分支名片段：只保留字母数字和 ``-``。"""
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "-" for c in run_id)
    return cleaned.strip("-") or "run"


#: pica8 的四个架构代码目录。一架构一份代码是硬约束：``build/`` 下的
#: ``frr`` / ``gnmi`` / ``gnmi-frr`` / ``pcre2`` 不按架构分子目录，两个架构
#: 共用一棵树会互相踩 ``.o``（``file format not recognized``），
#: 见 docs/V2_ARCH_ISOLATION_PLAN.md §4.1。
ARCHITECTURES: tuple[str, ...] = ("x86", "x86h", "arm", "mips")


def _as_flag(raw: Any) -> bool:
    """把节点参数里的布尔开关读成 bool。

    YAML 里的插值结果常常是字符串（``"true"`` / ``""``），直接 ``if raw`` 会把
    ``"false"`` 当成真——inplace 模式的 ``strict_clean`` 靠它决定要不要放行脏
    目录，读错就是静默把别人的改动算进补丁。
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _repo_by_arch(ctx: CapabilityContext) -> dict[str, str]:
    """读 ``target.extra.repo_by_arch``（arch → 该架构专属代码目录）。

    为什么放在 target 的 extra 里而不是节点参数：真实内网路径不能进仓库
    （tools/check_no_internal_ids.py 会拦），只能写在 gitignore 的
    ``definitions/targets.local.yaml``。target 的 extra 是那边唯一的落点。
    """
    target = ctx.context.get("target")
    extra = getattr(target, "extra", None) if target is not None else None
    if not isinstance(extra, dict):
        return {}
    raw = extra.get("repo_by_arch")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for arch, path in raw.items():
        if isinstance(path, str) and path.strip():
            out[str(arch).strip()] = path.strip().rstrip("/")
    return out


class ArchRepoUnmapped(RuntimeError):
    """给了 arch 但本地没有对应的代码目录映射。"""

    def __init__(self, arch: str, known: str) -> None:
        super().__init__(arch)
        self.arch = arch
        self.known = known


def _resolve_repo(
    ctx: CapabilityContext, params: dict[str, Any]
) -> tuple[str | None, str, str, str]:
    """决定这次在哪个代码目录上干活。

    返回 ``(repo, arch, repo_source, note)``；``repo`` 为 None 表示没得可编。

    顺序：
      1. 显式 ``params.repo``（调用方钉死的路径，最高优先级）；
      2. ``params.arch`` 查 ``target.extra.repo_by_arch``（平台代选目录）；
      3. ``ctx.workdir``（target 的 workdir，老行为）。

    第 2 步查不到**不回落**到 ctx.workdir：workdir 指向某个具体架构（当前是
    x86h），给 arm 的 bug 编出 x86h 的包，刷上去就是变砖。宁可停下报错。
    """
    arch = str(params.get("arch") or "").strip().lower()
    explicit = str(params.get("repo") or params.get("workspace") or "").strip()
    explicit = explicit.rstrip("/") if explicit else ""
    table = _repo_by_arch(ctx)

    if explicit:
        note = ""
        mapped = table.get(arch) if arch else None
        if mapped and mapped != explicit:
            # 弱校验（V2 §3.4）：只警告不阻塞——人可能有意指定某个副本目录。
            note = (
                f"arch={arch} 在 repo_by_arch 里映射到 {mapped}，"
                f"但本次显式给了 repo={explicit}；按显式路径执行"
            )
        return explicit, arch, "explicit", note

    if arch:
        mapped = table.get(arch)
        if mapped:
            return mapped, arch, "arch_map", ""
        known = ", ".join(sorted(table)) or "（target.extra.repo_by_arch 未配置）"
        raise ArchRepoUnmapped(arch, known)

    workdir = str(ctx.workdir or "").strip().rstrip("/")
    return (workdir or None), "", "workdir", ""


def _is_repo(runner: ShellRunner, repo: str, timeout: int) -> tuple[bool, str]:
    r = _git_in(runner, repo, "rev-parse --git-dir", timeout=timeout)
    if r.exit_code == _EXIT_WORKDIR_MISSING:
        return False, f"仓库目录不存在: {repo}"
    if not r.ok:
        return False, f"不是 git 仓库: {repo} ({r.tail(300)})"
    return True, ""


#: commit SHA 的形状。``git rev-parse <ref>^{commit}`` 成功时只输出这一行。
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


def _pick_commit(stdout: str) -> str | None:
    """从输出里挑出 commit SHA；挑不到返回 ``None``。

    为什么不能直接取第一行（ISSUE-GIT-MOTD-1）：``bash -lc`` 会加载
    ``/etc/profile``，而本仓实测的编译机在 profile 里打印 MOTD，于是
    ``rev-parse`` 的 stdout 以 ``System information as of time: ...`` 开头。
    取第一行会把这个当 commit SHA 传给 ``git worktree add``，报
    ``fatal: not a valid object name``——而错误信息指向「对象不存在」，
    排查方向完全偏了。

    执行层（``ShellRunner``）已经用起止标记剥掉标记外内容，这里是第二道防线：
    只要输出里存在一行合法的 SHA 就认它，不存在就明确返回 ``None``
    （而不是拿「看起来像第一个」的东西顶上）。
    """
    for line in stdout.splitlines():
        token = line.strip()
        if _COMMIT_RE.match(token):
            return token
    return None


def _rev_parse(runner: ShellRunner, repo: str, ref: str, timeout: int) -> str | None:
    r = _git_in(runner, repo, f"rev-parse {_quote(ref)}^{{commit}}", timeout=timeout)
    if not r.ok:
        return None
    return _pick_commit(r.stdout)


def _worktree_paths(runner: ShellRunner, repo: str, timeout: int) -> list[str]:
    """``git worktree list --porcelain`` 里的全部 worktree 绝对路径。"""
    r = _git_in(runner, repo, "worktree list --porcelain", timeout=timeout)
    if not r.ok:
        return []
    out: list[str] = []
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            out.append(line[len("worktree ") :].strip().rstrip("/"))
    return out


def _dir_exists(runner: ShellRunner, path: str, timeout: int) -> bool:
    # 用 test -d 而不是去列举目录内容：只关心存在性，避免大目录扫描
    r = runner.run(f"test -d {_quote(path)} && echo yes || echo no", timeout=timeout)
    return r.stdout.strip().endswith("yes")


def _init_submodules(
    runner: ShellRunner, workspace: str, timeout: int
) -> tuple[bool, str, list[str]]:
    """在 worktree 里初始化子模块，返回 ``(ok, note, submodule_paths)``。

    为什么必须在建 worktree 之后立刻做（ISSUE-WORKTREE-SUBMODULE-1）：

    ``git worktree add`` **不会**初始化子模块——新建的 worktree 里 ``linux/``
    是个空目录（实测 0 条目、无 ``.git``）。而 pica8 的 ``build.sh:407`` 是::

        (cd linux && git remote set-branches origin ${LINUX_BRANCH} && git fetch --depth 1 ...)

    空目录里没有 ``.git``，``git`` 就向上找到**父仓库** ``pica8``，把父仓库的
    refspec 改成只追 ``refs/heads/4.19.y-picos-main``，而 pica8 的远端没有这个
    分支 ⇒ ``fatal: couldn't find remote ref`` ⇒ ``[[ $? != 0 ]] && error"``。
    症状是「编译跑到第 5 分钟突然 exit 128」，且**父仓库的 refspec 被改坏**，
    下一次在别处 fetch 也会受影响。

    为什么用 ``--checkout`` 而不是默认策略：

    ``.gitmodules`` 给 ``submodule.linux`` 配了 ``update = rebase``，默认
    ``git submodule update --init`` 会走 rebase。而 linux 子模块的 ODB 里
    同时有两个历史（``88ab240f27`` 与 ``4caebe45d9``），rebase 会撞
    ``CONFLICT (add/add)`` 并留下 rebase 中间态（实测 ``init_rc=128``、
    48411 个冲突文件）。``--checkout`` 直接 checkout 超级项目记录的那个
    commit，不做 rebase。实测同一 worktree 上 ``--checkout`` 9 秒成功。

    失败不阻塞（返回 ``ok=False`` 只上报）：有些仓库没有子模块，也有些用户
    的编译不依赖子模块；把它升级成硬失败会让本来能跑的场景跑不动。真正需要
    子模块的 build 会在自己那一步报明确错误，且此时 ``outputs`` 里已经写清
    了 ``submodules_initialized`` 供排查。
    """
    r = _git_in(runner, workspace, "submodule status --recursive", timeout=timeout)
    if not r.ok:
        return True, "取不到子模块列表，跳过初始化", []
    paths: list[str] = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            paths.append(parts[1])
    if not paths:
        return True, "无子模块，跳过", []

    # -9 前缀表示未初始化（`git submodule status` 用 '-' 标记）
    pending = [
        ln.split()[1]
        for ln in r.stdout.splitlines()
        if ln.startswith("-") and len(ln.split()) >= 2
    ]
    if not pending:
        return True, f"{len(paths)} 个子模块已就绪", paths

    init = _git_in(
        runner,
        workspace,
        "submodule update --init --checkout -- "
        + " ".join(_quote(p) for p in pending),
        timeout=max(timeout, 900),
    )
    if not init.ok:
        return (
            False,
            "子模块初始化失败（不影响本步结论，但依赖子模块的编译步骤会失败）：\n"
            + init.tail(1500),
            paths,
        )
    return True, f"初始化 {len(pending)} 个子模块: {', '.join(pending)}", paths


#: autotools 必需的辅助脚本名。它们在 pica8 里基本都不是 Git 跟踪的：
#: ``.gitignore`` 的 ``*.m4``/``aclocal.m4``/``configure``/``Makefile.in``
#: 一系规则把 autoreconf/libtoolize 的产物全排除掉了。
_AUTOTOOLS_AUX_NAMES = (
    "install-sh",
    "missing",
    "compile",
    "depcomp",
    "config.guess",
    "config.sub",
    "ltmain.sh",
    "ar-lib",
)

#: 镜像时回显用的标记，配合解析出「补了哪些文件」。
_AUX_MARK = "@@AUX@@"

#: 源本身就是断链时的标记。这些不能镜像——把断链复制过去只会让 worktree 里
#: 多出一个同样打不开的文件，而 ``configure`` 报错时看到的是「找不到
#: install-sh」，看不出「找到了但打不开」。
_AUX_DEAD_MARK = "@@AUXDEAD@@"

_MIRROR_AUX_SCRIPT = (
    'R=%(repo)s\n'
    'W=%(workspace)s\n'
    'for n in %(names)s; do\n'
    '  find "$R" -maxdepth 6 -name "$n" -print0 2>/dev/null |\n'
    '  while IFS= read -r -d "" f; do\n'
    '    rel=${f#"$R"/}\n'
    '    case "$rel" in\n'
    '      build/*|linux/*|.worktrees/*) continue ;;\n'
    '    esac\n'
    '    if [ -e "$W/$rel" ] || [ -L "$W/$rel" ]; then continue; fi\n'
    '    if [ -L "$f" ] && [ ! -e "$f" ]; then\n'
    '      echo "%(dead)s $rel -> $(readlink "$f" 2>/dev/null)"\n'
    '      continue\n'
    '    fi\n'
    '    d=$(dirname "$W/$rel") || continue\n'
    '    mkdir -p "$d" || continue\n'
    '    cp -a "$f" "$W/$rel" 2>/dev/null || continue\n'
    '    echo "%(mark)s $rel"\n'
    '  done\n'
    'done\n'
    'echo @@DONE@@\n'
)


def _mirror_build_aux(
    runner: ShellRunner, repo: str, workspace: str, timeout: int
) -> tuple[bool, str, list[str]]:
    """把主工作区里的 autotools 辅助脚本补进 worktree，返回 ``(ok, note, rel_paths)``。

    为什么必须补（ISSUE-WORKTREE-AUX-1）::

        configure: error: cannot find install-sh, install.sh, or shtool in "." "./.." "./../.."
        configure: error: ./configure failed for xorp
        ERROR: Failed in building XORPLUS

    ``git worktree add`` 只还原 **Git 跟踪**的文件。而 pica8 的 ``install-sh``/
    ``missing``/``compile``/``config.guess``/``config.sub``/``ltmain.sh`` 这些
    autoreconf/libtoolize 的产物被 ``.gitignore`` 排除（实测 ``git ls-files``
    对它们返回 0 条、``git status --ignored`` 全是 ``!!``），于是**主工作区
    能编、worktree 编不了**——同一份 commit、同一个容器，差别只在这几个
    untracked 文件上。

    实测差异（主仓库 vs worktree，2026-11-30）::

        rootfs/package/libnss-tacplus/config/*      主有 7 个，worktree 全缺
        rootfs/package/pam_tacplus-1.3.8/config/*   主有 7 个，worktree 全缺
        ./install-sh ./missing ./compile ./config.guess ...   主有，worktree 缺

    为什么用 ``cp -a`` 而不是全量 rsync 主工作区：``build/`` 有 4~5 GB 缓存、
    ``linux/`` 是子模块、``.worktrees/`` 里是别的 run，镜像它们既慢又错。
    这里只按**文件名**在白名单里找，且只补 worktree 里**不存在**的路径，
    已存在的文件一律不动（worktree 里的改动优先）。

    ``cp -a`` 保留软链形态：主仓库根目录的 ``install-sh`` 是指向
    ``/usr/share/automake-1.16/install-sh`` 的链接，复制过去仍是链接，目标在
    容器里存在，能用。

    **源本身是断链的一律跳过并单独上报**（``_AUX_DEAD_MARK``）：主仓库里有
    3 个包（``libnss-tacplus``/``pam_tacplus-1.3.8``/``kea``）的 ``config/``
    下 11 个链接指向 ``/opt/host/share/automake-1.15/*`` —— 那是 **buildroot
    镜像**的路径，debian 镜像里没有 ``/opt/host``。把这些断链原样 ``cp -a``
    过去，worktree 里就多出同样打不开的文件，而 ``configure`` 只会报「找不到
    install-sh」，看不出「存在但打不开」。诊断代价远高于不复制。

    失败只上报不阻塞——有些仓库/平台确实不需要这些文件。
    """
    if not repo or not workspace:
        return True, "未提供仓库或工作区，跳过", []
    script = _MIRROR_AUX_SCRIPT % {
        "repo": _quote(repo.rstrip("/") or "/"),
        "workspace": _quote(workspace.rstrip("/") or "/"),
        "names": " ".join(_quote(n) for n in _AUTOTOOLS_AUX_NAMES),
        "mark": _AUX_MARK,
        "dead": _AUX_DEAD_MARK,
    }
    try:
        r = runner.run(script, timeout=max(timeout, 120))
    except FileNotFoundError:
        return True, "执行通道不可用，跳过 autotools 辅助脚本镜像", []
    if not r.ok:
        return (
            False,
            "autotools 辅助脚本镜像失败（不影响本步结论，但 autoreconf 阶段可能失败）：\n"
            + r.tail(1200),
            [],
        )
    copied: list[str] = []
    dead: list[str] = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line.startswith(_AUX_DEAD_MARK):
            dead.append(line[len(_AUX_DEAD_MARK):].strip())
        elif line.startswith(_AUX_MARK):
            copied.append(line[len(_AUX_MARK):].strip())
    if not copied and not dead:
        return True, "autotools 辅助脚本已齐备", []
    note = f"补齐 {len(copied)} 个 autotools 辅助脚本" if copied else "没有可补的辅助脚本"
    if dead:
        note += (
            f"；跳过 {len(dead)} 个源断链（指向镜像外的绝对路径，复制过去也打不开）："
            + "、".join(dead[:5])
        )
    return True, note, copied


class GitPrepareWorkspaceCapability(BaseCapability):
    """``git.prepare_workspace``：为一次 run 准备代码工作区。

    in:  {repo?, arch?, base_ref, run_id?, workspace_key?, worktree_root?, mode?}
    out: {workspace, branch, base_commit, worktree: bool, reused, repo_dirty,
          workspace_dirty, arch, repo_source, ...}

    代码目录的选法见 :func:`_resolve_repo`：显式 repo → arch 查表 → workdir。

    两种 ``mode``（V2 §5.1）：

    - ``worktree``（默认）：在 ``<repo>/.worktrees/bugfix-<key>`` 建一棵树，
      不动主工作区。适合普通仓库。
    - ``inplace``：直接在 ``<repo>`` 里干活，不建 worktree。pica8 只能用这个：
      ``build/`` 被 ``.gitignore`` 排除，worktree 里没有那 7.6G 编译缓存，
      等于每次从零编 3~4 小时；子模块在 worktree 里也是空目录，``build.sh``
      的 ``cd linux`` 会向上找到主仓库并改坏它的 refspec。
    """

    name = "git.prepare_workspace"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            repo, arch, repo_source, repo_note = _resolve_repo(ctx, params)
        except ArchRepoUnmapped as e:
            return CapabilityResult.failure(
                "ARCH_REPO_UNMAPPED",
                f"arch={e.arch} 在 target.extra.repo_by_arch 里没有对应目录"
                f"（已配置 {e.known}）。请先在 definitions/targets.local.yaml 的"
                f"code_linux.extra.repo_by_arch 里补上 {e.arch}，"
                "或显式传 repo。不回落 workdir 是因为那会编错架构。",
                retryable=False,
                arch=e.arch,
                known_archs=e.known,
            )
        if not repo:
            return CapabilityResult.failure(
                "MISSING_REPO",
                "git.prepare_workspace 缺少 params.repo，ctx.workdir 也为空；"
                "请在节点参数里指定代码仓库路径或传 arch",
                retryable=False,
            )
        repo = str(repo).rstrip("/") or "/"
        base_ref = str(params.get("base_ref") or "HEAD")
        run_id = str(params.get("run_id") or ctx.run_id)
        timeout = int(params.get("timeout_sec") or 300)

        try:
            runner = _runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）",
                retryable=False,
            )

        # ---- 前置：仓库有效性 + 主工作区脏状态（仅上报，不阻塞，见模块 docstring）
        ok, why = _is_repo(runner, repo, timeout)
        if not ok:
            return CapabilityResult.failure("REPO_UNAVAILABLE", why, retryable=False)

        base_commit = _rev_parse(runner, repo, base_ref, timeout)
        if not base_commit:
            return CapabilityResult.failure(
                "UNKNOWN_BASE_REF",
                f"无法在 {repo} 解析 base_ref={base_ref!r} 对应的提交",
                retryable=False,
            )

        dirty = False
        st = _git_in(runner, repo, "status --porcelain=v1", timeout=timeout)
        if st.ok:
            dirty = bool([ln for ln in st.stdout.splitlines() if ln.strip()])

        mode = str(params.get("mode") or "").strip().lower()
        if mode not in ("", "auto", "worktree", "inplace"):
            return CapabilityResult.failure(
                "INVALID_MODE",
                f"params.mode={mode!r} 不认识，只支持 worktree / inplace / auto",
                retryable=False,
            )
        if mode in ("", "auto"):
            # 自动判据用**目录来源**而不是目录名：走了 arch 映射就说明这是
            # pica8 那套「一架构一份代码」的目录（build/ 被 gitignore、子模块
            # 由构建脚本初始化），只有这种目录必须 inplace；显式给了 repo 的
            # 普通仓库仍然开 worktree，保持原行为。
            mode = "inplace" if repo_source == "arch_map" else "worktree"
        if mode == "inplace":
            return self._inplace(
                ctx, runner, repo, arch, repo_source, repo_note,
                base_commit=base_commit, base_ref=base_ref, dirty=dirty,
                strict_clean=_as_flag(params.get("strict_clean")), timeout=timeout,
            )

        # ---- worktree 位置：<repo>/.worktrees/bugfix-<key>（§1.5 原文路径）
        #
        # 默认 key 是 run_id，每跑一次就是一个新 worktree。同一个 bug 反复跑
        # （分析循环、人工 retry）会各建一棵树，而 pica8 的 build/ 是 7.6G 的
        # 编译缓存——新建树等于从头再编 3~4 小时。调用方可以传 workspace_key
        # 把 key 钉在「bug 号 + 第几版」（例如 21422-v1）：同一个 key 第二次跑
        # 会命中下面的复用分支，build/ 缓存与已改的代码都还在原地。
        #
        # 为什么不在平台里自己拼 bug_id：run 作用域里没有 bug_id（它在 inputs
        # 里），而且「这是第几遍」没有计数器可查。猜一个编号只会让两次 run
        # 撞同一棵树却没人知道，所以编号一律由调用方给。
        root = params.get("worktree_root") or ".worktrees"
        workspace_key = str(params.get("workspace_key") or "").strip()
        key = _branch_safe(workspace_key or run_id)
        wt_name = f"bugfix-{key}"
        workspace = posixpath.join(repo, str(root).strip("/"), wt_name)
        # 分支名不能带 `/`：pica8 的 build.sh 用 `git rev-parse --abbrev-ref HEAD`
        # 直接拼镜像名（`PICOS_IMAGE=PicOS-${RELEASE}...`，build.sh:483），而
        # `build.sh:129` 的 RELEASE 里一旦有 `/`，产物就写到 `build/PicOS-x.y-bugfix/`
        # 这样的不存在父目录，`cp` 直接失败；`build/*.bin` 的 glob 也匹配不到。
        # 见 docs/V2_ARCH_ISOLATION_PLAN.md §3 与 ISSUE-GIT-BRANCH-1。
        branch = f"bugfix-{key}"
        reused = False

        created = False
        add_note = ""
        if _dir_exists(runner, workspace, timeout):
            reused = True
        elif workspace.rstrip("/") in _worktree_paths(runner, repo, timeout):
            # 目录在手但工作区已注册（例如有人 mv 过）：直接复用更安全
            reused = True
        else:
            r = _git_in(
                runner, repo,
                f"worktree add -b {_quote(branch)} {_quote(workspace)} {_quote(base_commit)}",
                timeout=timeout,
            )
            if not r.ok:
                # 分支已存在（上一轮 run 同名）时，退一步用现有分支建 worktree，
                # 而不是删分支——删分支会丢上一轮未审查的改动（§1.5 清理策略要求保留）。
                alt = _git_in(
                    runner, repo,
                    f"worktree add {_quote(workspace)} {_quote(branch)}",
                    timeout=timeout,
                )
                if not alt.ok:
                    return CapabilityResult.failure(
                        "WORKTREE_CREATE_FAILED",
                        f"创建 worktree 失败: {workspace}\n--- git worktree add ---\n"
                        f"{r.tail(1500)}\n--- 复用现有分支 ---\n{alt.tail(1500)}",
                        retryable=False,
                        exit_code=r.exit_code,
                    )
                add_note = "分支已存在，worktree 复用现有分支创建（未删除旧分支）"
            created = True

        # ---- 复用校验：worktree 必须确实来自 base_commit（§8.1 前置）
        head = _rev_parse(runner, workspace, "HEAD", timeout=timeout)
        if not head:
            return CapabilityResult.failure(
                "WORKSPACE_UNREADABLE",
                f"worktree {workspace} 无法解析 HEAD，目录可能已损坏",
                retryable=False,
            )
        if reused:
            # 用「base_commit 是否为 HEAD 祖先」判定同源：worktree 里可能已有
            # Harness 的新提交，直接比 sha 会把合法复用误判成冲突。
            anc = _git_in(
                runner, workspace,
                f"merge-base --is-ancestor {_quote(base_commit)} HEAD", timeout=timeout,
            )
            if not (anc.exit_code == 0 or head == base_commit):
                return CapabilityResult.failure(
                    "WORKSPACE_BASE_MISMATCH",
                    f"worktree {workspace} 不是从 {base_ref} ({base_commit[:12]}) 派生的："
                    f"HEAD={head[:12]}；请人工确认后清理该 worktree 再重跑",
                    retryable=False,
                    workspace=workspace,
                    expected_base_commit=base_commit,
                    actual_head=head,
                )

        # ---- 复用时的脏状态：同一棵树接着跑，上一轮的改动还在（这正是复用的
        # 目的：build/ 缓存与已改代码都保住）。但必须把它报出来——否则下游
        # collect_diff 会把上一轮的改动算进这一轮的 diff 里。
        workspace_dirty = False
        if reused:
            wst = _git_in(runner, workspace, "status --porcelain=v1", timeout=timeout)
            if wst.ok:
                workspace_dirty = bool(
                    [ln for ln in wst.stdout.splitlines() if ln.strip()]
                )

        # ---- 子模块：worktree 不会自动初始化，必须在交给 build 之前补上
        # （ISSUE-WORKTREE-SUBMODULE-1；详见 _init_submodules 的 docstring）
        sub_ok, sub_note, sub_paths = _init_submodules(runner, workspace, timeout)

        # ---- autotools 辅助脚本：同样是 worktree 带不过来的东西
        # （ISSUE-WORKTREE-AUX-1；详见 _mirror_build_aux 的 docstring）
        aux_ok, aux_note, aux_paths = _mirror_build_aux(runner, repo, workspace, timeout)

        outputs = {
            "workspace": workspace,
            "branch": branch,
            "base_commit": base_commit,
            "base_ref": base_ref,
            "worktree": True,
            "reused": reused,
            "created": created,
            "repo": repo,
            "arch": arch,
            "repo_source": repo_source,
            "repo_dirty": dirty,
            "workspace_dirty": workspace_dirty,
            "head_commit": head,
            "submodules": sub_paths,
            "submodules_ok": sub_ok,
            "submodule_note": sub_note,
            "build_aux": aux_paths,
            "build_aux_ok": aux_ok,
            "build_aux_note": aux_note,
        }
        if add_note:
            outputs["note"] = add_note
        if repo_note:
            outputs["repo_note"] = repo_note

        summary = (
            f"{'复用' if reused else '创建'} worktree {workspace}"
            f"（分支 {branch}，base {base_commit[:12]}）"
        )
        if arch:
            summary += f"；架构 {arch}（目录来源 {repo_source}）"
        if repo_note:
            summary += f"；注意：{repo_note}"
        if dirty:
            summary += "；注意主工作区有未提交改动，worktree 基线可能不含它们"
        if workspace_dirty:
            summary += "；该 worktree 里已有未提交改动（复用了上一轮的现场，collect_diff 会带上它们）"
        if sub_paths:
            summary += f"；子模块: {sub_note}"
        if aux_paths:
            summary += f"；{aux_note}"

        ev = self.save_text(
            ctx,
            "git_workspace.json",
            json.dumps(outputs, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.LOG,
            summary=f"worktree 准备结果: {workspace}",
            meta={"workspace": workspace, "base_commit": base_commit},
        )
        outputs["info_artifact"] = ev.meta["rel_path"]
        outputs["info_sha256"] = ev.meta["sha256"]
        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[ev])

    def _inplace(
        self,
        ctx: CapabilityContext,
        runner: ShellRunner,
        repo: str,
        arch: str,
        repo_source: str,
        repo_note: str,
        *,
        base_commit: str,
        base_ref: str,
        dirty: bool,
        strict_clean: bool,
        timeout: int,
    ) -> CapabilityResult:
        """``mode: inplace``：直接在代码目录里干活，不建 worktree（V2 §5.1）。

        为什么 pica8 必须走这条：``build/`` 被 ``.gitignore`` 排除，worktree 里
        没有那 7.6G 缓存，每次都要从零编 3~4 小时；子模块在 worktree 里是空目录，
        ``build.sh`` 的 ``cd linux`` 会向上找到主仓库并改坏它的 refspec。
        代价是同一目录不能并发——由 ``build-dir`` 设备锁保证（见
        ``docs/V2_ARCH_ISOLATION_PLAN.md`` §4.4）。

        主工作区脏状态的处理：``git.diff`` 的 ``since`` 是这里的 ``base_commit``，
        **已经存在的**未提交改动会被算进这次的补丁里。默认不阻塞（与 worktree
        模式一致：那里也只是上报 ``workspace_dirty``）——inplace 目录天然会被
        上一轮 attempt 的改动占着，硬拦会让重试完全无法进行。但要把脏文件清单
        落成输出与证据，让人能判断补丁里混没混进别人的东西。
        传 ``strict_clean: true`` 时改为硬失败，用于人工确认目录本该干净的场景。
        """
        pre_dirty: list[str] = []
        if dirty:
            st = _git_in(runner, repo, "status --porcelain=v1", timeout=timeout)
            if st.ok:
                pre_dirty = [ln.strip() for ln in st.stdout.splitlines() if ln.strip()]
        if pre_dirty and strict_clean:
            return CapabilityResult.failure(
                "INPLACE_REPO_DIRTY",
                f"{repo} 有 {len(pre_dirty)} 项未提交改动，inplace 模式下它们会混进本次补丁："
                f"{pre_dirty[:10]}。请先提交/暂存，或去掉 strict_clean",
                retryable=False,
                repo=repo,
                dirty=True,
                pre_dirty_files=pre_dirty,
            )

        head = _rev_parse(runner, repo, "HEAD", timeout=timeout)
        if not head:
            return CapabilityResult.failure(
                "WORKSPACE_UNREADABLE",
                f"{repo} 无法解析 HEAD，目录可能已损坏",
                retryable=False,
            )
        br = _git_in(runner, repo, "rev-parse --abbrev-ref HEAD", timeout=timeout)
        branch = br.stdout.strip().splitlines()[-1].strip() if br.ok and br.stdout.strip() else ""
        if not branch or branch == "HEAD":
            return CapabilityResult.failure(
                "DETACHED_HEAD",
                f"{repo} 处于 detached HEAD，inplace 模式无法确定分支；"
                "pica8 的构建脚本用分支名拼镜像文件名，必须在一个具体分支上",
                retryable=False,
                repo=repo,
                head_commit=head,
            )

        outputs = {
            "workspace": repo,
            "branch": branch,
            "base_commit": base_commit,
            "base_ref": base_ref,
            "worktree": False,
            "mode": "inplace",
            "reused": True,
            "created": False,
            "repo": repo,
            "arch": arch,
            "repo_source": repo_source,
            "repo_dirty": dirty,
            "workspace_dirty": dirty,
            "pre_dirty_files": pre_dirty,
            "head_commit": head,
            "submodules": [],
            "submodules_ok": True,
            "submodule_note": "inplace 模式不初始化子模块（主工作区本来就有）",
            "build_aux": [],
            "build_aux_ok": True,
            "build_aux_note": "inplace 模式不镜像 autotools 辅助脚本（主工作区本来就有）",
        }
        if repo_note:
            outputs["repo_note"] = repo_note

        summary = f"直接在 {repo} 上工作（inplace，分支 {branch}，base {base_commit[:12]}）"
        if arch:
            summary += f"；架构 {arch}（目录来源 {repo_source}）"
        if repo_note:
            summary += f"；注意：{repo_note}"
        if dirty:
            summary += "；注意该目录有未提交改动，collect_diff 会把它们算进本次补丁"

        ev = self.save_text(
            ctx,
            "git_workspace.json",
            json.dumps(outputs, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.LOG,
            summary=f"inplace 工作区: {repo}",
            meta={"workspace": repo, "base_commit": base_commit, "mode": "inplace"},
        )
        outputs["info_artifact"] = ev.meta["rel_path"]
        outputs["info_sha256"] = ev.meta["sha256"]
        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[ev])


class GitStatusCapability(BaseCapability):
    """``git.status``：结构化工作区状态。

    in:  {workspace}  out: {dirty, files: [{path, status, index, worktree}], branch, count}
    """

    name = "git.status"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        workspace = params.get("workspace") or params.get("repo") or ctx.workdir
        if not workspace:
            return CapabilityResult.failure(
                "MISSING_WORKSPACE", "git.status 需要 params.workspace", retryable=False
            )
        workspace = str(workspace)
        timeout = int(params.get("timeout_sec") or 120)
        try:
            runner = _runner(ctx, params, timeout)
            r = _git_in(runner, workspace, "status --porcelain=v1 --branch", timeout=timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )
        except GitCommandNotAllowed as e:  # pragma: no cover - 内部防线
            return CapabilityResult.failure("GIT_FORBIDDEN_OPERATION", str(e), retryable=False)

        if r.exit_code == _EXIT_WORKDIR_MISSING:
            return CapabilityResult.failure(
                "WORKSPACE_MISSING", f"工作区不存在: {workspace}", retryable=False
            )
        if not r.ok:
            return CapabilityResult.failure(
                "GIT_STATUS_FAILED", f"git status 失败: {r.tail(1500)}",
                retryable=True, exit_code=r.exit_code,
            )

        branch = ""
        files: list[dict[str, Any]] = []
        for line in r.stdout.splitlines():
            if line.startswith("## "):
                branch = line[3:].strip()
                continue
            if len(line) < 3:
                continue
            index, worktree = line[0], line[1]
            path = line[3:]
            entry: dict[str, Any] = {
                "path": path,
                "status": (index + worktree).strip() or "?",
                "index": index,
                "worktree": worktree,
            }
            if " -> " in path:
                # porcelain 重命名行形如 "R  old -> new"；拆开便于下游按新路径定位
                old, _, new = path.partition(" -> ")
                entry["old_path"] = old.strip()
                entry["path"] = new.strip()
            files.append(entry)

        outputs = {
            "workspace": workspace,
            "branch": branch,
            "dirty": bool(files),
            "files": files,
            "count": len(files),
        }
        ev = self.save_text(
            ctx, "git_status.json",
            json.dumps(outputs, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.CLI_OUTPUT,
            summary=f"git status: {len(files)} 个文件有改动",
            meta={"workspace": workspace},
        )
        outputs["status_artifact"] = ev.meta["rel_path"]
        summary = (
            f"{workspace} 有 {len(files)} 个文件改动（分支 {branch or '未知'}）"
            if files
            else f"{workspace} 工作区干净（分支 {branch or '未知'}）"
        )
        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[ev])


def _parse_numstat(text: str) -> dict[str, int]:
    insertions = deletions = files = 0
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        for idx in (0, 1):
            # 二进制文件的 numstat 是 "-"，不能当 0 之外的数累加
            if parts[idx].isdigit():
                if idx == 0:
                    insertions += int(parts[idx])
                else:
                    deletions += int(parts[idx])
    return {"files_changed": files, "insertions": insertions, "deletions": deletions}


class GitDiffCapability(BaseCapability):
    """``git.diff``：相对 since 的补丁与统计，补丁落盘成 DIFF 证据。

    in:  {workspace, since, paths?}
    out: {patch_artifact, patch_sha256, stat, files_changed, insertions, deletions}
    """

    name = "git.diff"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        workspace = params.get("workspace") or params.get("repo") or ctx.workdir
        if not workspace:
            return CapabilityResult.failure(
                "MISSING_WORKSPACE", "git.diff 需要 params.workspace", retryable=False
            )
        workspace = str(workspace)
        # 默认 HEAD：语义是「当前未提交的改动」，也就是 Harness 这一轮做的修复
        since = str(params.get("since") or params.get("base_commit") or "HEAD")
        timeout = int(params.get("timeout_sec") or 180)
        paths = params.get("paths") or []
        if isinstance(paths, str):
            paths = [paths]
        pathspec = (" -- " + " ".join(_quote(str(p)) for p in paths)) if paths else ""

        try:
            runner = _runner(ctx, params, timeout)
            patch = _git_in(
                runner, workspace, f"diff {_quote(since)}{pathspec}", timeout=timeout
            )
            if not patch.ok:
                return CapabilityResult.failure(
                    "GIT_DIFF_FAILED", f"git diff 失败: {patch.tail(1500)}",
                    retryable=True, exit_code=patch.exit_code,
                )
            numstat = _git_in(
                runner, workspace, f"diff --numstat {_quote(since)}{pathspec}", timeout=timeout
            )
            stat_txt = _git_in(
                runner, workspace, f"diff --stat {_quote(since)}{pathspec}", timeout=timeout
            )
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )
        except GitCommandNotAllowed as e:  # pragma: no cover - 内部防线
            return CapabilityResult.failure("GIT_FORBIDDEN_OPERATION", str(e), retryable=False)

        stats = _parse_numstat(numstat.stdout if numstat.ok else "")
        # 补丁可能很大，但它是门禁/报告的关键证据，必须完整落盘（不截断）
        ev = self.save_bytes(
            ctx, "changes.patch", patch.stdout.encode("utf-8"),
            EvidenceType.DIFF,
            summary=f"相对 {since} 的补丁（{stats['files_changed']} 文件）",
            meta={"workspace": workspace, "since": since},
        )
        stat_ev = self.save_text(
            ctx, "diff_stat.txt", stat_txt.stdout,
            EvidenceType.CLI_OUTPUT, summary="diff --stat",
        )
        outputs = {
            "workspace": workspace,
            "since": since,
            "patch_artifact": ev.meta["rel_path"],
            "patch_sha256": ev.meta["sha256"],
            "patch_bytes": ev.meta["bytes"],
            "stat": stat_txt.stdout.strip(),
            "stat_artifact": stat_ev.meta["rel_path"],
            **stats,
            "empty": not patch.stdout.strip(),
        }
        summary = (
            f"相对 {since} 有 {stats['files_changed']} 个文件改动"
            f"（+{stats['insertions']}/-{stats['deletions']}）"
            if not outputs["empty"]
            else f"相对 {since} 无改动"
        )
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev, stat_ev]
        )


class GitListChangedCapability(BaseCapability):
    """``git.list_changed``：变更文件清单。

    in:  {workspace, since}  out: {files: [{path, status}], count}
    """

    name = "git.list_changed"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        workspace = params.get("workspace") or params.get("repo") or ctx.workdir
        if not workspace:
            return CapabilityResult.failure(
                "MISSING_WORKSPACE", "git.list_changed 需要 params.workspace",
                retryable=False,
            )
        workspace = str(workspace)
        since = str(params.get("since") or params.get("base_commit") or "HEAD")
        timeout = int(params.get("timeout_sec") or 120)

        try:
            runner = _runner(ctx, params, timeout)
            # 用 --name-status 而不是解析 patch：更稳，且不需要猜行首格式
            r = _git_in(
                runner, workspace, f"diff --name-status {_quote(since)}", timeout=timeout
            )
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )
        except GitCommandNotAllowed as e:  # pragma: no cover - 内部防线
            return CapabilityResult.failure("GIT_FORBIDDEN_OPERATION", str(e), retryable=False)

        if not r.ok:
            return CapabilityResult.failure(
                "GIT_LIST_CHANGED_FAILED", f"git diff --name-status 失败: {r.tail(1500)}",
                retryable=True, exit_code=r.exit_code,
            )

        files: list[dict[str, Any]] = []
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0].strip()
            entry: dict[str, Any] = {"status": code, "path": parts[-1].strip()}
            if code.startswith(("R", "C")) and len(parts) >= 3:
                entry["old_path"] = parts[1].strip()
                entry["path"] = parts[2].strip()
            files.append(entry)

        outputs = {"workspace": workspace, "since": since, "files": files, "count": len(files)}
        ev = self.save_text(
            ctx, "changed_files.json",
            json.dumps(outputs, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.CLI_OUTPUT,
            summary=f"相对 {since} 变更 {len(files)} 个文件",
        )
        outputs["list_artifact"] = ev.meta["rel_path"]
        return CapabilityResult(
            ok=True,
            summary=f"相对 {since} 变更 {len(files)} 个文件",
            outputs=outputs,
            evidence=[ev],
        )


register(GitPrepareWorkspaceCapability())
register(GitStatusCapability())
register(GitDiffCapability())
register(GitListChangedCapability())
