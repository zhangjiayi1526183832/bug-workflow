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

#: 允许执行的 git 子命令。``worktree`` 是唯一会写仓库元数据的动词（§1.5 明确要求），
#: 其余全是只读。commit/push/merge/rebase/reset 一律不在名单里。
_READ_ONLY_VERBS = frozenset(
    {
        "rev-parse",
        "status",
        "diff",
        "worktree",
        "log",
        "show",
        "ls-files",
        "merge-base",
        "for-each-ref",
        "cat-file",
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


def _is_repo(runner: ShellRunner, repo: str, timeout: int) -> tuple[bool, str]:
    r = _git_in(runner, repo, "rev-parse --git-dir", timeout=timeout)
    if r.exit_code == _EXIT_WORKDIR_MISSING:
        return False, f"仓库目录不存在: {repo}"
    if not r.ok:
        return False, f"不是 git 仓库: {repo} ({r.tail(300)})"
    return True, ""


def _rev_parse(runner: ShellRunner, repo: str, ref: str, timeout: int) -> str | None:
    r = _git_in(runner, repo, f"rev-parse {_quote(ref)}^{{commit}}", timeout=timeout)
    if not r.ok:
        return None
    return r.stdout.strip().splitlines()[0] if r.stdout.strip() else None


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


class GitPrepareWorkspaceCapability(BaseCapability):
    """``git.prepare_workspace``：为一次 run 建立隔离的 worktree。

    in:  {repo, base_ref, run_id?, worktree_root?, timeout_sec?}
    out: {workspace, branch, base_commit, worktree: bool, reused, repo_dirty, ...}
    """

    name = "git.prepare_workspace"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        repo = params.get("repo") or params.get("workspace") or ctx.workdir
        if not repo:
            return CapabilityResult.failure(
                "MISSING_REPO",
                "git.prepare_workspace 缺少 params.repo，且 ctx.workdir 为空；"
                "请在节点参数里指定代码仓库路径",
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

        # ---- worktree 位置：<repo>/.worktrees/bugfix-<run_id>（§1.5 原文路径）
        root = params.get("worktree_root") or ".worktrees"
        wt_name = f"bugfix-{_branch_safe(run_id)}"
        workspace = posixpath.join(repo, str(root).strip("/"), wt_name)
        branch = f"bugfix/{_branch_safe(run_id)}"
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

        outputs = {
            "workspace": workspace,
            "branch": branch,
            "base_commit": base_commit,
            "base_ref": base_ref,
            "worktree": True,
            "reused": reused,
            "created": created,
            "repo": repo,
            "repo_dirty": dirty,
            "head_commit": head,
        }
        if add_note:
            outputs["note"] = add_note

        summary = (
            f"{'复用' if reused else '创建'} worktree {workspace}"
            f"（分支 {branch}，base {base_commit[:12]}）"
        )
        if dirty:
            summary += "；注意主工作区有未提交改动，worktree 基线可能不含它们"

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
