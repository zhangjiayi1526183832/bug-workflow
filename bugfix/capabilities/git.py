"""Git 能力：worktree 准备 + 只读查询 + 本地提交。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.5、§8.1；`docs/TEAM_SPEC.md` §3 规则 3。

为什么主要做「worktree 创建 + 读」：
  V1 §14 禁止平台 push/merge——代码改动必须由 Harness 完成并可审查。
  这里用 ``_READ_ONLY_VERBS`` 白名单机械地拦掉越权命令，而不是只靠注释约定：
  将来有人手滑加一句 ``commit``，会在调用点直接抛异常转成能力失败，而不是悄悄改仓库。

唯一的写例外：``git.commit``（用户 2026-12-08 决定）。
  每个 bug 修完在本地提交一次，不推远端。它走独立的 ``_WRITE_VERBS`` 白名单，
  只放行 ``checkout`` / ``add`` / ``commit`` / ``stash``；push / merge / rebase /
  reset 仍然进不来。提交只加「本次补丁里的业务代码」——编译产物、容器配置、
  子模块指针一律排除，见 ``_COMMIT_EXCLUDE``。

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

#: 只有 ``git.commit`` 能用的写动词。push / merge / rebase / reset 永远不放行：
#: 推远端会把未经审查的改动送上去，后三个会改历史或丢改动，都超出「本地留痕」的范围。
_WRITE_VERBS = frozenset(
    {"checkout", "add", "commit", "stash", "branch", "rev-parse", "status", "diff"}
)

#: 绝不能进提交的路径。两份来源：
#:   1. 实测编译会把它们改掉（2026-12-08 在 x86h/arm 两个目录上看到的）；
#:   2. 用户明确要求排除的（m11613：「.container.run 和 linux 子模块指针不进提交」）。
#:
#: 为什么用前缀匹配而不是 fnmatch：``build/`` 下有几万文件，逐个展开太慢；
#: ``.cache`` / ``.ccache-bin`` / ``.rpmdb`` 是 ccache 与本机 rpm 库的落点。
_COMMIT_EXCLUDE = (
    ".container.run",       # 容器运行配置，被 build 改写
    "linux",                # 子模块指针，构建脚本会切内核分支
    "build/",               # 编译缓存与产物
    ".cache/",
    ".ccache-bin/",
    ".rpmdb/",
    ".worktrees/",          # 平台自己的 worktree 根
    "installer_common/",    # 构建时生成的 shell 头
)

#: 按后缀排除的编译产物。这些在 pica8 里通常没被 .gitignore 覆盖，
#: 实测 ``dev-tools/lnctool/lnctool`` 就躺在未跟踪列表里。
_COMMIT_EXCLUDE_SUFFIX = (
    ".o", ".a", ".so", ".d", ".pyc", ".install", ".lnctool",
)

#: 冲突标记。带标记的文件提交进去等于把仓库弄坏，必须先拦。
_RE_CONFLICT = re.compile(r"^(<{7}|={7}|>{7})(\s|$)", re.MULTILINE)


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


def _git_write_in(
    runner: ShellRunner,
    repo: str,
    args: str,
    *,
    timeout: int = 120,
) -> ExecResult:
    """会改仓库的 git 命令（只给 ``git.commit`` 用），动词走 ``_WRITE_VERBS``。

    刻意不复用 ``_git_in``：两个白名单分开写，读路径永远拿不到写权限。
    """
    parts = args.split()
    verb = parts[0] if parts else ""
    if verb not in _WRITE_VERBS:
        raise GitCommandNotAllowed(f"git.commit 不允许执行 {verb!r}")
    return runner.run(f"git -C {_quote(repo)} {args}", timeout=timeout)


def _resolve_branch_base(
    runner: ShellRunner,
    repo: str,
    base_ref: str,
    timeout: int,
) -> tuple[str, str]:
    """把 ``base_ref`` 归一成本地分支名，供 ``checkout -B`` 当起点。

    为什么需要这一步（用户 m11697）：「bug 的分支必须是从问题分支迁出的。
    比如如果 main 有问题，那就是从 main 迁出。方便 rebase」。``checkout -B x
    <提交号>`` 切出来的分支和 main 没有任何关系，rebase 时找不到上游；必须
    落在分支名上。

    接受的写法：
      - ``main`` / ``bug22236``：本地已存在的分支，直接用；
      - ``origin/main``：先把本地 ``main`` 同步到 ``origin/main`` 再返回 ``main``；
      - 空 / ``HEAD``：用目录当前所在的分支（它就是「问题分支」）。

    返回 ``(本地分支名, 说明)``；拿不到真分支时抛 ``ValueError``，由调用方转成
    带错误码的失败——静默退回提交号会让 rebase 断链。
    """
    ref = str(base_ref or "").strip()

    def _local_exists(name: str) -> bool:
        r = _git_in(
            runner, repo, f"rev-parse --verify --quiet {_quote(f'refs/heads/{name}')}",
            timeout=timeout,
        )
        return r.ok and bool(r.stdout.strip())

    if not ref or ref == "HEAD":
        cur = _git_in(runner, repo, "rev-parse --abbrev-ref HEAD", timeout=timeout)
        name = cur.stdout.strip().splitlines()[-1].strip() if cur.ok else ""
        if not name or name == "HEAD":
            raise ValueError(
                "base_ref 为空且目录处于 detached HEAD，无法确定问题所在的分支"
            )
        return name, f"未指定 base_ref，按目录当前分支 {name}"

    if ref.startswith("refs/heads/"):
        ref = ref[len("refs/heads/"):]

    # 远程分支：本地同步到远程 tip，再以本地同名分支为起点
    if ref.startswith(("origin/", "upstream/")):
        remote, _, local = ref.partition("/")
        if not local:
            raise ValueError(f"base_ref={ref!r} 缺少分支名")
        r = _git_in(
            runner, repo,
            f"rev-parse --verify --quiet {_quote(f'refs/remotes/{remote}/{local}')}",
            timeout=timeout,
        )
        if not (r.ok and r.stdout.strip()):
            raise ValueError(f"{repo} 里没有远程分支 {ref}")
        if _local_exists(local):
            sync = _git_write_in(
                runner, repo, f"branch -f {_quote(local)} {_quote(ref)}", timeout=timeout,
            )
            if not sync.ok:
                raise ValueError(f"同步本地 {local} 到 {ref} 失败：{sync.tail(300)}")
            return local, f"本地 {local} 已快进到 {ref}"
        mk = _git_write_in(
            runner, repo, f"branch --track {_quote(local)} {_quote(ref)}", timeout=timeout,
        )
        if not mk.ok:
            raise ValueError(f"从 {ref} 建本地分支 {local} 失败：{mk.tail(300)}")
        return local, f"从 {ref} 建了本地跟踪分支 {local}"

    # 提交号 / 标签都不是分支，rebase 没有上游
    if not _local_exists(ref):
        raise ValueError(
            f"{ref!r} 不是本地分支（本地分支需已存在；远程请写 origin/{ref}）"
        )
    return ref, ""


def _status_path(line: str) -> str:
    """从 ``git status --porcelain`` 的一行里取出路径。

    格式是 ``XY <path>``（重命名是 ``XY <old> -> <new>``）；带空格的文件名会被
    整段引号包住。这里只取「最终落盘的那个路径」，因为排除判断看的是产物位置。
    """
    body = line[3:] if len(line) > 3 else ""
    if " -> " in body:
        body = body.split(" -> ", 1)[1]
    return body.strip().strip('"')


def _norm_path(path: str) -> str:
    """把 status 里的路径归一成「相对仓库根的 posix 路径」。

    不能写 ``lstrip("./")``：那是按字符集删除，``.container.run`` 会被削成
    ``container.run``，所有以点开头的排除项（``.cache``/``.rpmdb``…）当场失效。
    """
    p = (path or "").strip().strip('"').replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _commit_excluded(path: str) -> bool:
    """这个路径该不该被排除在提交之外（编译产物 / 容器配置 / 子模块指针）。"""
    p = _norm_path(path)
    if not p:
        return True
    for pre in _COMMIT_EXCLUDE:
        if pre.endswith("/"):
            if p == pre.rstrip("/") or p.startswith(pre):
                return True
        elif p == pre or p.startswith(pre + "/"):
            return True
    for suf in _COMMIT_EXCLUDE_SUFFIX:
        if p.endswith(suf):
            return True
    return False


def _generated_from_template(
    runner: ShellRunner,
    repo: str,
    candidates: list[str],
    timeout: int,
) -> set[str]:
    """未跟踪文件里，哪些是从模板生成的（``x`` 旁边有已跟踪的 ``x.in`` / ``.am`` / ``.ac``）。

    为什么需要：``dev-tools/lnctool/lnctool`` 是 configure 从 ``lnctool.in``
    生成的可执行脚本，没有后缀，纯看名字像源码（2026-12-08 在 x86h 上实测
    它躺在未跟踪列表里）。规则只在**未跟踪**文件上生效：已跟踪的
    ``Makefile`` 有 1822 个（实测 ``git ls-files``），按模板猜会误伤业务文件。

    逐个 ``ls-files --error-unmatch`` 探测，而不是先把整份跟踪清单拉下来：
    这个仓库几万文件，全量输出会被截断，也会拖慢每次提交。
    """
    out: set[str] = set()
    for p in candidates:
        if _commit_excluded(p) or p.endswith(tuple(_COMMIT_EXCLUDE_SUFFIX)):
            continue
        for suf in (".in", ".am", ".ac"):
            r = _git_in(
                runner, repo,
                f"ls-files --error-unmatch {_quote(p + suf)}", timeout=timeout,
            )
            if r.ok and r.stdout.strip():
                out.add(p)
                break
    return out


def _commit_message(
    *,
    bug_id: str,
    summary: str,
    body: str = "",
    prefix: str = "Fix bug",
) -> str:
    """按团队提交规范拼提交信息（用户 m11605 给的格式，逐字照抄示例）。

    ```
    Fix bug#12345,fix user authentication issue
    ```

    细节：
      - 前缀首字母大写（``Fix bug`` / ``Add feat`` / ``Ref``），描述照原文保留
        小写——示例 1 就是 ``…,fix user authentication issue``，不额外改大小写；
      - 关联号紧贴前缀、不带空格：``Fix bug#12345``、``Add feat#12345``；
      - 没有 bug_id 时省略 ``#…``，而不是拼出 ``#None``；
      - body 是可选的一句话说明，放在空行之后。
    """
    pre = (prefix or "Fix bug").strip()
    if pre not in ("Fix bug", "Add feat", "Ref"):
        raise ValueError(f"不认识的前缀 {prefix!r}，只支持 Fix bug / Add feat / Ref")
    subj = " ".join(str(summary or "").split())
    if not subj:
        raise ValueError("提交描述不能为空")
    bid = str(bug_id or "").strip().lstrip("#")
    head = f"{pre}#{bid},{subj}" if bid else f"{pre},{subj}"
    extra = " ".join(str(body or "").split())
    return f"{head}\n\n{extra}\n" if extra else f"{head}\n"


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
                branch_mode=str(params.get("branch_mode") or "keep").strip().lower(),
                bug_key=str(params.get("bug_id") or "").strip(),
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
        branch_mode: str = "keep",
        bug_key: str = "",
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

        ``branch_mode: per_bug`` 时额外把目录切到 ``bugfix-<bug号>``（见下方
        「每个 bug 一条本地分支」的注释）；默认 ``keep`` 不动分支，与旧行为一致。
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

        # ---- 每个 bug 一条本地分支（用户 2026-12-08 决定，方案 A）
        #
        # **必须从 base_ref 这个分支迁出，而不是从当前目录停的提交迁出**
        # （用户 m11697 原话：「bug的分支必须是从问题分支迁出的。比如如果main
        # 有问题。那就是从main迁出。方便rebase」）。所以：
        #   - base_ref 必须是真实存在的本地分支名，不能是 HEAD / 提交号；
        #   - ``checkout -B`` 的起点用分支名而不是 base_commit——用分支名才留下
        #     「我是 main 的下游」这层关系，后面 rebase 才有落点。
        #
        # 为什么必须切：``base_commit`` 是本函数入参，由调用方按 ``base_ref``
        # 解析得到，但目录实际停在哪个分支这里不看。两者不一致时
        # ``collect_diff`` 的 ``since`` 不是 HEAD 的祖先，diff 会把无关改动
        # 算进补丁。切一次分支就把这个缺口补上了。
        #
        # 分支名不含 ``/``：``build.sh:129`` 用分支名拼镜像名，带 ``/`` 会让
        # 打包时的 ``cp`` 写到不存在的父目录（编 3~4 小时后才失败），
        # 见 docs/V2_ARCH_ISOLATION_PLAN.md §5.2。
        switched = False
        prev_branch = branch
        branch_note = ""
        branch_base = base_ref
        if branch_mode == "per_bug":
            if not bug_key:
                return CapabilityResult.failure(
                    "MISSING_BUG_ID",
                    "branch_mode=per_bug 需要 params.bug_id 才能命名分支",
                    retryable=False,
                    repo=repo,
                )
            # base_ref 得是一个真分支：HEAD / 提交号 / 远程分支都不能直接当 rebase 起点，
            # 由 _resolve_branch_base 归一成「本地分支名」（origin/x → 本地 x）。
            try:
                branch_base, base_note = _resolve_branch_base(
                    runner, repo, base_ref, timeout
                )
            except ValueError as e:
                return CapabilityResult.failure(
                    "BASE_REF_NOT_BRANCH",
                    f"branch_mode=per_bug 要求 base_ref 能落到本地分支（当前 {base_ref!r}）：{e}。"
                    "bug 分支必须从出问题的那个分支迁出，否则后续无法 rebase",
                    retryable=False,
                    repo=repo,
                    base_ref=base_ref,
                    current_branch=prev_branch,
                )
            if base_note:
                branch_note = base_note
            target = f"bugfix-{_branch_safe(bug_key)}"
            # 业务代码有未提交改动时不能切：checkout 会把它们带到新分支，
            # 也可能直接失败。编译产物那几类（.container.run / linux / build/）
            # 允许留着——它们本来就一直在改，拦掉等于永远切不了分支。
            biz_dirty = [p for p in pre_dirty if not _commit_excluded(_status_path(p))]
            if biz_dirty:
                return CapabilityResult.failure(
                    "INPLACE_BUSINESS_DIRTY",
                    f"{repo} 有 {len(biz_dirty)} 个业务文件未提交，切分支会把它们带到新分支："
                    f"{biz_dirty[:10]}。请先提交（git.commit 节点）或用 stash 收走再重跑",
                    retryable=False,
                    repo=repo,
                    dirty=True,
                    business_dirty_files=biz_dirty,
                )
            # 被跟踪的编译副作用（.container.run / linux）会挡住 checkout：
            # 先 stash 它们，切完再放回来，避免人工收拾。
            side = [p for p in pre_dirty if _commit_excluded(_status_path(p))]
            stashed = False
            if side:
                st = _git_write_in(
                    runner, repo,
                    f"stash push -m bugfix-side-effects -- {' '.join(_quote(_status_path(p)) for p in side)}",
                    timeout=timeout,
                )
                stashed = st.ok
                branch_note = (
                    f"切分支前暂存了 {len(side)} 个编译副作用文件"
                    if stashed else
                    f"暂存编译副作用失败（{st.tail(200)}），下面直接切分支"
                )
            # 起点用分支名：前提是 base_ref 已经校验过存在，且 base_commit 就是它的 tip。
            co = _git_write_in(
                runner, repo, f"checkout -B {_quote(target)} {_quote(branch_base)}",
                timeout=timeout,
            )
            if not co.ok:
                return CapabilityResult.failure(
                    "BRANCH_CHECKOUT_FAILED",
                    f"无法在 {repo} 从 {branch_base} 切到 {target}：{co.tail(800)}",
                    retryable=True,
                    repo=repo,
                    target_branch=target,
                    base_ref=branch_base,
                    base_commit=base_commit,
                )
            if stashed:
                _git_write_in(runner, repo, "stash pop", timeout=timeout)
            branch = target
            switched = True
            # 切完之后 HEAD 必须等于 base_ref 的 tip，重新读一遍确认
            head = _rev_parse(runner, repo, "HEAD", timeout=timeout) or head
            if head != base_commit:
                return CapabilityResult.failure(
                    "BRANCH_BASE_MISMATCH",
                    f"从 {branch_base} 切到 {target} 后 HEAD={head[:12]}，"
                    f"但 {branch_base} 的 tip 是 {base_commit[:12]}；"
                    "base_ref 可能在解析后被移动过，请重跑",
                    retryable=False,
                    repo=repo,
                    target_branch=target,
                    expected_base_commit=base_commit,
                    actual_head=head,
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
            "branch_switched": switched,
            "prev_branch": prev_branch,
            "branch_note": branch_note,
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


class GitCommitCapability(BaseCapability):
    """``git.commit``：把这个 bug 的业务改动提交到本地分支（不推远端）。

    in:  {workspace, bug_id, summary, prefix?, body?, allow_empty?, dry_run?, paths?}
    out: {committed, commit, branch, short, message, files, excluded, skipped_reason}

    设计约束（用户 2026-12-08 决定）：
      1. **只本地提交**，绝不 push——远端仍由人审查后再推。
      2. **只提交业务代码**：``.container.run``、``linux`` 子模块指针、``build/``
         与各类编译产物一律排除（``_COMMIT_EXCLUDE``）；它们是编译的副产物，
         提交进去会让补丁里混着几十万行无关变更。
      3. 提交信息按团队规范拼（``_commit_message``）。

    为什么用 ``git add -A -- <排除后的路径>`` 而不是 ``git add -u``：
      ``-u`` 只覆盖已跟踪文件，新增的源文件（修 bug 时新建的模块）会漏掉。
      反过来直接 ``git add -A .`` 会把编译产物一起加进来，所以按路径白名单加。

    为什么先跑 ``git diff --check``：
      带冲突标记的文件提交进去等于把仓库弄坏。实测 ``git diff --check`` 会报
      ``leftover conflict marker``（2026-12-08 在 x86h 的 angular.json 上验证过），
      比手工读文件可靠。
    """

    name = "git.commit"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        workspace = params.get("workspace") or params.get("repo") or ctx.workdir
        if not workspace:
            return CapabilityResult.failure(
                "MISSING_WORKSPACE", "git.commit 需要 params.workspace", retryable=False
            )
        workspace = str(workspace)
        timeout = int(params.get("timeout_sec") or 180)
        bug_id = str(params.get("bug_id") or "").strip()
        summary_text = str(params.get("summary") or "").strip()
        prefix = str(params.get("prefix") or "Fix bug")
        body = str(params.get("body") or "")
        dry_run = _as_flag(params.get("dry_run"))
        allow_empty = _as_flag(params.get("allow_empty"))
        # 不按 since 圈定文件范围：工作区里未提交的改动就是这次修复的全部，
        # 编译产物与子模块指针由 _commit_excluded 排掉。传 since 进来也不会更准
        # ——它与「工作区里到底哪些文件被改过」是两回事，两个都算会让漏提交。
        given_paths = params.get("paths") or []
        if isinstance(given_paths, str):
            given_paths = [given_paths]

        if not summary_text:
            return CapabilityResult.failure(
                "MISSING_SUMMARY",
                "git.commit 需要 params.summary（一句话说明改了什么）",
                retryable=False,
            )
        try:
            message = _commit_message(
                bug_id=bug_id, summary=summary_text, body=body, prefix=prefix
            )
        except ValueError as e:
            return CapabilityResult.failure("BAD_COMMIT_MESSAGE", str(e), retryable=False)

        try:
            runner = _runner(ctx, params, timeout)
            ok, why = _is_repo(runner, workspace, timeout)
            if not ok:
                return CapabilityResult.failure("REPO_UNAVAILABLE", why, retryable=False)

            br = _git_in(runner, workspace, "rev-parse --abbrev-ref HEAD", timeout=timeout)
            branch = (
                br.stdout.strip().splitlines()[-1].strip()
                if br.ok and br.stdout.strip() else ""
            )
            if not branch or branch == "HEAD":
                return CapabilityResult.failure(
                    "DETACHED_HEAD",
                    f"{workspace} 处于 detached HEAD，提交会丢（没有分支指向它）",
                    retryable=False,
                )

            # ---- 待提交清单：已跟踪改动 + 未跟踪文件，排除编译产物与子模块指针
            st = _git_in(
                runner, workspace, "status --porcelain=v1 -uall", timeout=timeout
            )
            if not st.ok:
                return CapabilityResult.failure(
                    "GIT_STATUS_FAILED", f"git status 失败: {st.tail(800)}",
                    retryable=True, exit_code=st.exit_code,
                )
            all_entries = [ln for ln in st.stdout.splitlines() if ln.strip()]
            wanted: list[str] = []
            excluded: list[str] = []
            untracked: list[str] = []
            for line in all_entries:
                p = _status_path(line)
                if not p:
                    continue
                if given_paths and not any(
                    p == str(g) or p.startswith(str(g).rstrip("/") + "/")
                    for g in given_paths
                ):
                    continue
                if line[:2].strip() == "??":
                    untracked.append(p)
                if _commit_excluded(p):
                    excluded.append(p)
                else:
                    wanted.append(p)

            # 模板生成的未跟踪文件（``lnctool`` ← ``lnctool.in``）也归到排除里
            gen = _generated_from_template(runner, workspace, untracked, timeout)
            if gen:
                wanted = [p for p in wanted if p not in gen]
                excluded.extend(sorted(gen))

            if not wanted:
                if allow_empty:
                    return CapabilityResult(
                        ok=True,
                        summary="没有需要提交的业务改动（allow_empty，跳过提交）",
                        outputs={
                            "committed": False, "commit": "", "branch": branch,
                            "short": "", "message": message, "files": [],
                            "excluded": excluded,
                            "skipped_reason": "no_business_changes",
                        },
                    )
                return CapabilityResult.failure(
                    "NOTHING_TO_COMMIT",
                    f"{workspace} 没有业务改动可提交（被排除 {len(excluded)} 项："
                    f"{excluded[:10]}）；如果确实没改代码，传 allow_empty: true",
                    retryable=False,
                    branch=branch,
                    excluded=excluded,
                )

            # ---- 冲突标记：git diff --check 会把它们指出来
            chk = _git_in(runner, workspace, "diff --check", timeout=timeout)
            conflicts: list[str] = []
            if chk.ok or chk.stdout.strip():
                conflicts = [
                    ln for ln in chk.stdout.splitlines() if "conflict marker" in ln
                ]
            # 未跟踪的新文件不在 diff 里，逐个读前 64KB 扫一遍（跳过二进制）
            if not conflicts:
                for p in wanted:
                    tracked = _git_in(
                        runner, workspace,
                        f"ls-files --error-unmatch {_quote(p)}", timeout=timeout,
                    )
                    if tracked.ok:
                        continue
                    blob = runner.run(
                        f"head -c 65536 -- {_quote(p)}", timeout=timeout,
                    )
                    text = blob.stdout if blob.ok else ""
                    if not text or "\x00" in text:
                        continue
                    if _RE_CONFLICT.search(text):
                        conflicts.append(f"{p}: leftover conflict marker")
                    if len(conflicts) >= 5:
                        break
            if conflicts:
                return CapabilityResult.failure(
                    "CONFLICT_MARKERS",
                    f"{workspace} 有未解决的冲突标记，拒绝提交：{conflicts[:5]}",
                    retryable=False,
                    branch=branch,
                    conflicts=conflicts,
                )

            if dry_run:
                return CapabilityResult(
                    ok=True,
                    summary=(
                        f"[dry_run] 将提交 {len(wanted)} 个文件到 {branch}，"
                        f"排除 {len(excluded)} 项"
                    ),
                    outputs={
                        "committed": False, "commit": "", "branch": branch,
                        "short": "", "message": message, "files": wanted,
                        "excluded": excluded, "skipped_reason": "dry_run",
                    },
                )

            # ---- 逐个 add：路径数可能上千，一次拼长命令行会撞 ARG_MAX
            CHUNK = 200
            for i in range(0, len(wanted), CHUNK):
                chunk = wanted[i:i + CHUNK]
                add = _git_write_in(
                    runner, workspace,
                    "add -A -- " + " ".join(_quote(p) for p in chunk),
                    timeout=timeout,
                )
                if not add.ok:
                    return CapabilityResult.failure(
                        "GIT_ADD_FAILED", f"git add 失败: {add.tail(1200)}",
                        retryable=True, exit_code=add.exit_code,
                    )

            # ---- 提交：message 走文件传，避免多行 + 引号在 shell 里被拆坏
            top_r = _git_in(runner, workspace, "rev-parse --show-toplevel", timeout=timeout)
            top = top_r.stdout.strip() if top_r.ok and top_r.stdout.strip() else workspace
            tmp_abs = f"{top}/.bugfix-commit-msg-{ctx.node_run_id}.txt"
            put = runner.run(
                f"printf '%s' {_quote(message)} > {_quote(tmp_abs)}",
                timeout=timeout,
            )
            if not put.ok:
                return CapabilityResult.failure(
                    "COMMIT_MSG_WRITE_FAILED",
                    f"写提交信息临时文件失败: {put.tail(600)}",
                    retryable=True,
                )
            commit = _git_write_in(
                runner, workspace,
                f"commit -F {_quote(tmp_abs)} --no-verify", timeout=timeout,
            )
            runner.run(f"rm -f {_quote(tmp_abs)}", timeout=30)
            if not commit.ok:
                return CapabilityResult.failure(
                    "GIT_COMMIT_FAILED", f"git commit 失败: {commit.tail(1500)}",
                    retryable=True, exit_code=commit.exit_code, message=message,
                )

            rev = _git_in(runner, workspace, "rev-parse HEAD", timeout=timeout)
            commit_id = rev.stdout.strip().splitlines()[-1].strip() if rev.ok else ""
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标", retryable=False
            )
        except GitCommandNotAllowed as e:  # pragma: no cover - 内部防线
            return CapabilityResult.failure(
                "GIT_FORBIDDEN_OPERATION", str(e), retryable=False
            )

        out_txt = (
            f"branch: {branch}\ncommit: {commit_id}\n\n{message}\n\n"
            f"committed files ({len(wanted)}):\n"
            + "\n".join(f"  {p}" for p in wanted)
            + f"\n\nexcluded ({len(excluded)}):\n"
            + "\n".join(f"  {p}" for p in excluded)
            + "\n"
        )
        ev = self.save_text(
            ctx, "commit.txt", out_txt, EvidenceType.LOG,
            summary=f"本地提交 {commit_id[:12]}（{len(wanted)} 文件）",
            meta={"workspace": workspace, "branch": branch, "commit": commit_id},
        )
        outputs = {
            "committed": True,
            "commit": commit_id,
            "short": commit_id[:12],
            "branch": branch,
            "message": message,
            "files": wanted,
            "excluded": excluded,
            "commit_artifact": ev.meta["rel_path"],
        }
        return CapabilityResult(
            ok=True,
            summary=(
                f"已在 {branch} 本地提交 {commit_id[:12]}（{len(wanted)} 文件，"
                f"排除 {len(excluded)} 项编译产物）"
            ),
            outputs=outputs,
            evidence=[ev],
        )


register(GitPrepareWorkspaceCapability())
register(GitStatusCapability())
register(GitDiffCapability())
register(GitListChangedCapability())
register(GitCommitCapability())
