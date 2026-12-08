"""能力层 A 单测：git / build / deploy / test / artifact / report / intake。

全部用 ``tmp_path`` + 假 ShellRunner，**不连真机、不需要 ssh、不依赖
~/.ssh/config**（TEAM_SPEC 硬性规则 8）。

为什么默认用假 runner 而不是真跑命令：
  这些能力的价值在于「怎么判定、怎么落证据、失败是否可重试」，
  用假 runner 能把每种退出码/输出文本精确摆出来，断言的就是业务逻辑本身，
  而不是在测 WSL/bash 的平台差异。只有一条用例故意走 local target 真跑
  ``bash``，用来证明真实执行通道与假 runner 的调用形状一致（没有 bash 就跳过）。
"""

from __future__ import annotations

import json
import shlex
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities._exec import ExecResult, ShellRunner
from bugfix.contracts import (
    CapabilityContext,
    EvidenceType,
    GateDef,
    TargetDef,
    Verdict,
)

# 直接导入被测模块，不经过 load_all()：并行开发时其它能力模块的导入错误
# 不该影响本文件的测试结果（各模块的 register 副作用与这里无关）。
from bugfix.capabilities import (
    artifact as artifact_cap,
    build as build_cap,
    deploy as deploy_cap,
    git as git_cap,
    intake as intake_cap,
    report as report_cap,
    test as test_cap,
)


# --------------------------------------------------------------------------
# 测试替身与工具
# --------------------------------------------------------------------------


class FakeRunner:
    """按命令文本返回预设结果的假执行通道。

    ``responses`` 键是命令的**精确**匹配，找不到就用 ``default``；
    值可以是 ``ExecResult``、``Exception``（触发时抛出）或 ``None``（空成功）。
    """

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        *,
        default: Any = None,
        files: dict[str, bytes] | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.files = dict(files or {})
        self.read_error = read_error
        self.calls: list[tuple[str, int | None]] = []
        self.reads: list[str] = []

    def run(self, command: str, *, timeout: int | None = None, **_kwargs: Any) -> ExecResult:
        self.calls.append((command, timeout))
        payload = self.responses.get(command, self.default)
        if isinstance(payload, Exception):
            raise payload
        if payload is None:
            return _exec(command)
        if isinstance(payload, ExecResult):
            return payload
        raise AssertionError(f"FakeRunner 不认识该响应类型: {payload!r}")

    def read_file(self, path: str, timeout: int = 120) -> bytes:
        self.reads.append(path)
        if self.read_error is not None:
            raise self.read_error
        if path not in self.files:
            raise AssertionError(f"FakeRunner 没有准备文件 {path!r} 的内容")
        return self.files[path]


def _exec(
    command: str,
    *,
    exit_code: int = 0,
    stdout: str = "",
    stderr: str = "",
    timed_out: bool = False,
) -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
        timed_out=timed_out,
        truncated=False,
        target_key="fake",
    )


def _ctx(tmp_path: Path, *, node_key: str = "node") -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run1",
        node_run_id="nr1",
        node_key=node_key,
        iteration=0,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={},
    )


def _target() -> TargetDef:
    return TargetDef(key="fake", kind="local")


def _artifact_path(ctx: CapabilityContext, rel: str) -> Path:
    return Path(ctx.artifact_dir) / rel


def _assert_evidence_on_disk(ctx: CapabilityContext, result) -> None:
    """每条证据的 rel_path 都必须真的落在 artifact_dir 里（门禁要复算 sha）。"""
    assert result.evidence, "成功路径必须至少有一条证据"
    for ev in result.evidence:
        rel = ev.meta["rel_path"]
        assert _artifact_path(ctx, rel).is_file(), f"证据文件不存在: {rel}"
        assert len(ev.meta["sha256"]) == 64
        assert ev.meta["bytes"] >= 0


def _git_in(repo: str, args: str) -> str:
    """复刻 git.py 里 ``_git_in`` 的命令拼法，保证测试用的 key 与实现一致。"""
    return f"git -C {shlex.quote(repo)} {args}"


def _git_at(workdir: str, args: str) -> str:
    return f"git -C {shlex.quote(workdir)} {args}"


_SHA = "a" * 40
_SHA_HEAD = "b" * 40


# --------------------------------------------------------------------------
# git.prepare_workspace
# --------------------------------------------------------------------------


def _prepare_responses(
    repo: str, *, workspace_exists: bool = False, key: str = "run1"
) -> dict[str, Any]:
    ws = f"{repo}/.worktrees/bugfix-{key}"
    responses: dict[str, Any] = {
        _git_in(repo, "rev-parse --git-dir"): _exec("", stdout=".git\n"),
        _git_in(repo, "status --porcelain=v1"): _exec("", stdout=""),
        _git_in(repo, "rev-parse HEAD^{commit}"): _exec("", stdout=f"{_SHA}\n"),
        f"test -d {shlex.quote(ws)} && echo yes || echo no": _exec("", stdout="no\n"),
        _git_in(repo, "worktree list --porcelain"): _exec("", stdout=f"worktree {repo}\n"),
    }
    if workspace_exists:
        responses[f"test -d {shlex.quote(ws)} && echo yes || echo no"] = _exec(
            "", stdout="yes\n"
        )
        responses[_git_at(ws, "rev-parse HEAD^{commit}")] = _exec("", stdout=f"{_SHA}\n")
        responses[_git_at(ws, "status --porcelain=v1")] = _exec("", stdout="")
        responses[_git_at(ws, f"merge-base --is-ancestor {_SHA} HEAD")] = _exec("")
    return responses


def test_git_prepare_workspace_creates_worktree(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_responses(repo)
    responses[
        _git_in(repo, f"worktree add -b bugfix-run1 {ws} {_SHA}")
    ] = _exec("", stdout="")
    responses[_git_at(ws, "rev-parse HEAD^{commit}")] = _exec("", stdout=f"{_SHA}\n")
    runner = FakeRunner(responses)

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"repo": repo, "run_id": "run1", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == ws
    # ISSUE-CAPA-1 已定稿：统一用设计 §8.1 的 workspace，workdir 别名已删除
    assert "workdir" not in result.outputs
    assert result.outputs["branch"] == "bugfix-run1"
    assert result.outputs["base_commit"] == _SHA
    assert result.outputs["worktree"] is True
    assert result.outputs["created"] is True
    assert result.outputs["reused"] is False
    _assert_evidence_on_disk(ctx, result)


def test_git_prepare_workspace_ignores_login_banner_before_sha(
    tmp_path: Path,
) -> None:
    """编译机 ``bash -lc`` 打 MOTD 时，``base_commit`` 仍必须是那个 40 位 SHA。

    ISSUE-GIT-MOTD-1 的真实故障：MOTD 混进 stdout，``_rev_parse`` 取首行拿到
    ``System information as of time: ...``，于是 ``worktree add`` 报
    ``fatal: not a valid object name``。这里让假 runner 返回「MOTD + SHA」，
    锁死解析不能依赖「第一行就是答案」。
    """
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    banner = (
        "System information as of time: Sat Nov 28 01:31:26 PM CST 2026\n"
        "System load: 2.29\n"
    )
    responses = _prepare_responses(repo)
    # 注意：真实 ``ShellRunner`` 已在执行层剥掉标记外内容，这里刻意保留 MOTD
    # 是为了让本用例在「执行层没剥」时也能暴露问题——两道防线都要能站住。
    responses[_git_in(repo, "rev-parse HEAD^{commit}")] = _exec(
        "", stdout=banner + f"{_SHA}\n"
    )
    responses[
        _git_in(repo, f"worktree add -b bugfix-run1 {ws} {_SHA}")
    ] = _exec("", stdout="")
    responses[_git_at(ws, "rev-parse HEAD^{commit}")] = _exec("", stdout=f"{_SHA}\n")
    runner = FakeRunner(responses)

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"repo": repo, "run_id": "run1", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["base_commit"] == _SHA
    assert "System information" not in str(result.outputs["base_commit"])


def test_git_prepare_workspace_reuses_existing_worktree(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    runner = FakeRunner(_prepare_responses(repo, workspace_exists=True))

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"repo": repo, "run_id": "run1", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["reused"] is True
    assert result.outputs["created"] is False
    # 复用不应再发 worktree add
    assert not any("worktree add" in c for c, _ in runner.calls)


def test_git_prepare_workspace_uses_workspace_key(tmp_path: Path) -> None:
    """同一个 bug 反复跑要复用同一棵树：``workspace_key`` 决定目录与分支名。

    pica8 的 ``build/`` 是 7.6G 编译缓存，按 run_id 每次新建一棵树等于每次
    从头再编 3~4 小时。这里锁死两件事：名称只取 ``workspace_key``；两次不同
    run_id 传同一个 key 时，第二次走复用而不是新建。
    """
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-21422-v1"
    responses = _prepare_responses(repo, key="21422-v1")
    responses[_git_in(repo, f"worktree add -b bugfix-21422-v1 {ws} {_SHA}")] = _exec(
        "", stdout=""
    )
    responses[_git_at(ws, "rev-parse HEAD^{commit}")] = _exec("", stdout=f"{_SHA}\n")
    runner = FakeRunner(responses)

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx,
        {
            "repo": repo,
            "run_id": "run1",
            "workspace_key": "21422-v1",
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == ws
    assert result.outputs["branch"] == "bugfix-21422-v1"
    assert result.outputs["created"] is True


def test_git_prepare_workspace_reuse_is_stable_across_run_ids(tmp_path: Path) -> None:
    """换一个 run_id 但传出同一个 key，必须落到同一棵树上并标记 reused。"""
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-21422-v1"
    runner = FakeRunner(
        _prepare_responses(repo, workspace_exists=True, key="21422-v1")
    )

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx,
        {
            "repo": repo,
            "run_id": "run2",
            "workspace_key": "21422-v1",
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == ws
    assert result.outputs["reused"] is True
    assert not any("worktree add" in c for c, _ in runner.calls)


def test_git_prepare_workspace_reports_reused_dirty_tree(tmp_path: Path) -> None:
    """复用的树里带着上一轮未提交改动时必须报出来。

    否则下游 ``collect_diff`` 会把上一轮的改动算进这一轮的 diff，补丁里混进
    别人的修改而没人知道。
    """
    ctx = _ctx(tmp_path)
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-21422-v1"
    responses = _prepare_responses(repo, workspace_exists=True, key="21422-v1")
    responses[_git_at(ws, "status --porcelain=v1")] = _exec(
        "", stdout=" M pica/src/stp/port.c\n"
    )
    runner = FakeRunner(responses)

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx,
        {
            "repo": repo,
            "run_id": "run2",
            "workspace_key": "21422-v1",
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    assert result.outputs["workspace_dirty"] is True
    assert "未提交改动" in result.summary


def test_git_capability_rejects_write_verbs(tmp_path: Path) -> None:
    """V1 §14：平台绝不 commit/push/merge，白名单之外必须直接抛异常。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner()
    for verb in ("commit -m x", "push origin main", "merge feature", "reset --hard"):
        with pytest.raises(git_cap.GitCommandNotAllowed):
            git_cap._git(runner, verb, workdir=tmp_path.as_posix())
    # 只读动词可以被放行
    git_cap._git(runner, "status --porcelain", workdir=tmp_path.as_posix())
    assert runner.calls and runner.calls[-1][0].startswith("git status")


# --------------------------------------------------------------------------
# git.prepare_workspace：按 arch 选代码目录（四架构隔离，V2 §4.1）
# --------------------------------------------------------------------------

_ARCH_MAP = {
    "x86": "/repos/x86/pica8",
    "x86h": "/repos/x86h/pica8",
    "arm": "/repos/arm/pica8",
    "mips": "/repos/mips/pica8",
}


def _ctx_with_arch_map(tmp_path: Path, *, workdir: str | None = None) -> CapabilityContext:
    from dataclasses import replace

    ctx = _ctx(tmp_path)
    target = replace(
        TargetDef(key="code_linux", kind="local", workdir=workdir),
        extra={"repo_by_arch": dict(_ARCH_MAP)},
    )
    return replace(ctx, context={"target": target}, workdir=workdir)


def _prepare_responses_for(repo: str, *, key: str = "run1") -> dict[str, Any]:
    """worktree 模式的一组响应。"""
    ws = f"{repo}/.worktrees/bugfix-{key}"
    return {
        _git_in(repo, "rev-parse --git-dir"): _exec("", stdout=".git\n"),
        _git_in(repo, "status --porcelain=v1"): _exec("", stdout=""),
        _git_in(repo, "rev-parse HEAD^{commit}"): _exec("", stdout=f"{_SHA}\n"),
        f"test -d {shlex.quote(ws)} && echo yes || echo no": _exec("", stdout="no\n"),
        _git_in(repo, "worktree list --porcelain"): _exec("", stdout=f"worktree {repo}\n"),
        _git_in(repo, f"worktree add -b bugfix-{key} {ws} {_SHA}"): _exec(""),
        _git_at(ws, "rev-parse HEAD^{commit}"): _exec("", stdout=f"{_SHA}\n"),
    }


def _inplace_responses_for(repo: str, *, branch: str = "main") -> dict[str, Any]:
    """inplace 模式的一组响应（不建 worktree，只读 HEAD / 分支）。"""
    return {
        _git_in(repo, "rev-parse --git-dir"): _exec("", stdout=".git\n"),
        _git_in(repo, "status --porcelain=v1"): _exec("", stdout=""),
        _git_in(repo, "rev-parse HEAD^{commit}"): _exec("", stdout=f"{_SHA}\n"),
        _git_in(repo, "rev-parse --abbrev-ref HEAD"): _exec("", stdout=f"{branch}\n"),
    }


def test_git_prepare_workspace_picks_repo_by_arch(tmp_path: Path) -> None:
    """只给 arch 时，工作区落在该架构专属目录，且默认走 inplace。

    这是 V2 §4.1 / §5.1 的核心约束：一份代码只能编一个架构，且 pica8 那套
    代码开不了 worktree（build/ 被 gitignore，新树里没有 7.6G 缓存）。
    退回 workdir 更危险：给 arm 的 bug 会拿 x86h 的树去编，产物刷上去变砖。
    """
    repo = _ARCH_MAP["arm"]
    ctx = _ctx_with_arch_map(tmp_path, workdir="/repos/x86h/pica8")
    runner = FakeRunner(_inplace_responses_for(repo))

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"arch": "arm", "run_id": "run1", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == repo
    assert result.outputs["repo"] == repo
    assert result.outputs["arch"] == "arm"
    assert result.outputs["repo_source"] == "arch_map"
    assert result.outputs["mode"] == "inplace"
    assert result.outputs["worktree"] is False
    assert result.outputs["branch"] == "main"
    assert "arm" in result.summary
    # 一条 worktree 命令都不该发出去
    assert not [c for c, _ in runner.calls if "worktree" in c]
    _assert_evidence_on_disk(ctx, result)


def test_git_prepare_workspace_arch_unmapped_does_not_fall_back(
    tmp_path: Path,
) -> None:
    """arch 查不到时**不**回落到 workdir，而是 ARCH_REPO_UNMAPPED。

    回落的行为比直接失败更危险：产物会带着错架构的镜像一路走到 deploy，
    到刷机那一步才炸，而且那时错误信息离真正的原因隔了三个节点。
    """
    ctx = _ctx_with_arch_map(tmp_path, workdir="/repos/x86h/pica8")
    runner = FakeRunner()

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"arch": "ppc", "run_id": "run1", "__runner__": runner}
    )

    assert not result.ok
    assert result.error is not None and result.error.code == "ARCH_REPO_UNMAPPED"
    assert result.error.retryable is False
    assert result.error.details["arch"] == "ppc"
    # 一条 git 命令都不该跑：连目录都没确定就去动仓库是更糟的失败模式
    assert runner.calls == []


def test_git_prepare_workspace_explicit_repo_wins_and_warns(tmp_path: Path) -> None:
    """显式 repo 优先；它与 arch 的映射不一致时只警告，不擅自换目录。"""
    explicit = "/repos/x86/pica8"
    ctx = _ctx_with_arch_map(tmp_path, workdir="/repos/x86h/pica8")
    runner = FakeRunner(_prepare_responses_for(explicit))

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx,
        {"repo": explicit, "arch": "arm", "run_id": "run1", "__runner__": runner},
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == f"{explicit}/.worktrees/bugfix-run1"
    assert result.outputs["repo_source"] == "explicit"
    assert "/repos/arm/pica8" in result.outputs["repo_note"]
    assert "注意" in result.summary


def test_git_prepare_workspace_keeps_workdir_when_no_arch(tmp_path: Path) -> None:
    """既没 repo 也没 arch 时保持老行为：用 target.workdir。"""
    repo = "/repos/x86h/pica8"
    ctx = _ctx_with_arch_map(tmp_path, workdir=repo)
    runner = FakeRunner(_prepare_responses_for(repo))

    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"run_id": "run1", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["workspace"] == f"{repo}/.worktrees/bugfix-run1"
    assert result.outputs["repo_source"] == "workdir"
    assert result.outputs["arch"] == ""


def test_prepare_repo_node_passes_arch_from_inputs_or_device() -> None:
    """YAML 里的 arch 插值：输入优先，其次 resolve_device 读到的设备架构。"""
    from pathlib import Path as _P

    from bugfix.engine.loader import load_workflow_def

    defs = _P(__file__).resolve().parents[2] / "definitions" / "bug_fix.yaml"
    wf, _ = load_workflow_def(defs, overlay=None)
    node = wf.node("prepare_repo")
    assert "arch" in node.params, "prepare_repo 必须把 arch 传给能力层"
    tpl = str(node.params["arch"])
    assert "inputs.arch" in tpl and "resolve_device" in tpl

    from bugfix.engine.expr import interpolate

    base = {
        "inputs": {"repo": None, "arch": None},
        "nodes": {"resolve_device": {"output": {"device": {"arch": "arm"}}}},
        "run": {"id": "r1"}, "loop": {}, "config": {}, "env": {},
    }
    # 1) 输入没给 arch → 用拓扑库里读出的设备架构
    assert interpolate({"a": tpl}, base)["a"] == "arm"
    # 2) 输入给了 arch → 输入优先（人可能知道拓扑库没登记的新设备）
    with_input = dict(base, inputs={"repo": None, "arch": "mips"})
    assert interpolate({"a": tpl}, with_input)["a"] == "mips"
    # 3) 两边都没有 → 空串，能力层据此不查表
    no_device = dict(base, nodes={})
    assert interpolate({"a": tpl}, no_device)["a"] == ""


# --------------------------------------------------------------------------
# git.status / git.diff / git.list_changed
# --------------------------------------------------------------------------


def test_git_status_parses_porcelain(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ws = tmp_path.as_posix()
    status_out = "## main...origin/main\n M a.py\nR  old.py -> new.py\n"
    runner = FakeRunner(
        {_git_in(ws, "status --porcelain=v1 --branch"): _exec("", stdout=status_out)}
    )

    result = git_cap.GitStatusCapability().run(ctx, {"workspace": ws, "__runner__": runner})

    assert result.ok, result.summary
    assert result.outputs["dirty"] is True
    assert result.outputs["branch"] == "main...origin/main"
    files = result.outputs["files"]
    assert [f["path"] for f in files] == ["a.py", "new.py"]
    assert files[1]["old_path"] == "old.py"
    assert files[1]["status"] == "R"
    assert result.outputs["count"] == 2
    _assert_evidence_on_disk(ctx, result)


def test_git_diff_writes_patch_artifact(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ws = tmp_path.as_posix()
    patch = "diff --git a/a.py b/a.py\n+fixed\n"
    runner = FakeRunner(
        {
            _git_in(ws, "diff HEAD"): _exec("", stdout=patch),
            _git_in(ws, "diff --numstat HEAD"): _exec("", stdout="1\t0\ta.py\n"),
            _git_in(ws, "diff --stat HEAD"): _exec("", stdout=" a.py | 1 +\n"),
        }
    )

    result = git_cap.GitDiffCapability().run(ctx, {"workspace": ws, "__runner__": runner})

    assert result.ok, result.summary
    assert result.outputs["files_changed"] == 1
    assert result.outputs["insertions"] == 1
    assert result.outputs["deletions"] == 0
    assert result.outputs["empty"] is False
    patch_ev = next(e for e in result.evidence if e.type is EvidenceType.DIFF)
    assert _artifact_path(ctx, patch_ev.meta["rel_path"]).read_text(encoding="utf-8") == patch
    _assert_evidence_on_disk(ctx, result)


def test_git_list_changed_parses_name_status(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ws = tmp_path.as_posix()
    runner = FakeRunner(
        {
            _git_in(ws, "diff --name-status HEAD"): _exec(
                "", stdout="M\ta.py\nA\tb.py\nR100\told.py\tnew.py\n"
            )
        }
    )

    result = git_cap.GitListChangedCapability().run(
        ctx, {"workspace": ws, "__runner__": runner}
    )

    assert result.ok, result.summary
    files = result.outputs["files"]
    assert result.outputs["count"] == 3
    assert files[0] == {"status": "M", "path": "a.py"}
    assert files[2]["old_path"] == "old.py"
    assert files[2]["path"] == "new.py"
    _assert_evidence_on_disk(ctx, result)


# --------------------------------------------------------------------------
# build.run
# --------------------------------------------------------------------------


def test_build_run_success(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"make -j8": _exec("make -j8", stdout="built ok\n")})

    result = build_cap.BuildRunCapability().run(
        ctx, {"workdir": "/repo", "command": "make -j8", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["status"] == "success"
    # 成功时 exit_code 必须是 0，不能是 None。
    # 门禁 build_result 的 accept_when 写的是
    # "nodes.build.output.exit_code == 0"，成功回 None 会让它恒为假。
    # 这条断言原先是 `is None`，等于把缺陷写进了测试；lead 已修正实现，同步改断言。
    assert result.outputs["exit_code"] == 0
    assert result.outputs["steps"][0]["exit_code"] == 0
    # 日志无成败都要落盘，否则失败时没有诊断依据
    assert _artifact_path(ctx, result.outputs["log_artifact_id"]).is_file()
    _assert_evidence_on_disk(ctx, result)


def test_build_run_failure_is_retryable(tmp_path: Path) -> None:
    """§1.10：编译失败允许重试（2 次），所以 retryable 必须是 True。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {"make": _exec("make", exit_code=2, stderr="error: expected ';'\n")}
    )

    result = build_cap.BuildRunCapability().run(
        ctx, {"workdir": "/repo", "command": "make", "__runner__": runner}
    )

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "BUILD_FAILED"
    assert result.error.retryable is True
    assert result.exit_code == 2
    # 失败也要留下日志证据，且 outputs 里带 log_artifact_id
    log_rel = result.error.details["log_artifact_id"]
    assert _artifact_path(ctx, log_rel).is_file()
    assert "error: expected" in _artifact_path(ctx, log_rel).read_text(encoding="utf-8")


def test_build_missing_command_does_not_pretend_success(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = build_cap.BuildRunCapability().run(
        ctx, {"workdir": "/repo", "__runner__": FakeRunner()}
    )
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "MISSING_COMMAND"
    assert result.error.retryable is False


@pytest.mark.skipif(shutil.which("bash") is None, reason="本地没有 bash，跳过真实执行用例")
def test_build_run_real_local_target(tmp_path: Path) -> None:
    """真实执行通道（local target）跑一次 ``false``：证明退出码能正确转成失败。"""
    ctx = _ctx(tmp_path)
    runner = ShellRunner(_target(), default_timeout=60)

    result = build_cap.BuildRunCapability().run(
        ctx, {"target": _target(), "command": "false", "__runner__": runner}
    )

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "BUILD_FAILED"
    assert result.exit_code == 1
    assert result.error.retryable is True


def test_build_artifact_script_uses_compgen_not_quoted_for_list(tmp_path: Path) -> None:
    """回归：quoted glob 不能直接进 ``for f in`` 列表，否则 glob 不展开。

    原始缺陷是 ``for f in '*.bin'``：引号抑制展开，``[ -f "*.bin" ]`` 恒假，
    stdout 为空、exit 0，artifacts 永远是 []。这里只断言「发给 runner 的脚本文本」
    （假 runner 不真执行），因为本机 bash 跑多语句脚本会失真（见模块 docstring）。
    """
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"make -j8": _exec("make -j8", stdout="built ok\n")})

    result = build_cap.BuildRunCapability().run(
        ctx,
        {
            "workdir": "/repo",
            "command": "make -j8",
            "artifact_globs": ["*.bin"],
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    # 不按调用序号取：build.run 还会读写平台戳（ISSUE-BUILD-STALE-CACHE-1），
    # 序号随实现变化，而这里要验的是「产物收集脚本长什么样」。
    collect_calls = [c[0] for c in runner.calls if "compgen -G" in c[0]]
    assert len(collect_calls) == 1, f"产物收集脚本应当恰好一条，实际 {len(collect_calls)}"
    collect_script = collect_calls[0]

    # 展开必须交给 compgen -G，且模式参数仍被 shlex.quote 包成 '*.bin'
    assert 'compgen -G "$pat"' in collect_script
    assert "for pat in '*.bin'" in collect_script
    # 缺陷形态：引号直接进入 for 的列表项
    assert "for f in '*.bin'" not in collect_script
    # 输出契约没变：四段 tab 分隔（路径 / 字节数 / sha256 / mtime）
    # 输出契约没变：四段 tab 分隔（路径 / 字节数 / sha256 / mtime），
    # 但每行前面加了 @@ART@@ 标记，解析器只认带标记的行（ISSUE-BUILD-MOTD-1）。
    assert 'printf "@@ART@@%s\\t%s\\t%s\\t%s\\n"' in collect_script
    assert result.outputs["artifacts"] == []


def test_build_artifacts_parse_tab_separated_output(tmp_path: Path) -> None:
    """产物收集 stdout 按 tab 切成 name/path/artifact_id/size/sha256/mtime。

    只给假 runner 一行预置输出，不去真跑 bash——本机 bash 多语句脚本会失真，
    真实展开行为留给 Linux 目标机验证（见交付说明的【未验证】）。
    """
    ctx = _ctx(tmp_path)
    # 解析器只认 @@ART@@ 前缀行（见 ISSUE-BUILD-MOTD-1），假输出也要带前缀。
    # mtime 取「现在」：比任务开始还旧的产物会被判 BUILD_ARTIFACT_STALE。
    fresh = str(int(time.time()))
    line = f"@@ART@@a.bin\t3\tabc123\t{fresh}\n"
    # 构建命令按精确文本匹配；产物收集脚本较长且不该被写死，用 default 兜底
    runner = FakeRunner(
        {"make -j8": _exec("make -j8", stdout="built ok\n")},
        default=_exec("", stdout=line),
    )

    result = build_cap.BuildRunCapability().run(
        ctx,
        {
            "workdir": "/repo",
            "command": "make -j8",
            "artifact_globs": ["*.bin"],
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    assert result.outputs["artifacts"] == [
        {
            "name": "a.bin",
            "path": "a.bin",
            "artifact_id": "",
            "size": 3,
            "sha256": "abc123",
            "mtime": fresh,
        }
    ]
    assert result.outputs["artifact_count"] == 1


def test_build_artifacts_ignores_login_banner_noise(tmp_path: Path) -> None:
    """登录 banner 里带 tab 的行不能被当成产物（ISSUE-BUILD-MOTD-1）。

    真机 SSH 走 ``bash -lc``（login shell），远端 /etc/profile 会把 MOTD 打到
    stdout。MOTD 里 ``System load:\t2.29`` 这类行本身就含 tab，会被按 tab 拆行
    的解析逻辑误收成 artifact。192.0.2.16 实测一次返回 11 条，其中 10 条是
    banner 垃圾，真正的产物只有最后一条。
    """
    ctx = _ctx(tmp_path)
    motd = (
        "\n"
        "System information as of time: \tThu Nov 26 11:04:57 AM CST 2026\n"
        "System load: \t2.29\n"
        "Processes: \t864\n"
        "Memory used: \t13.2%\n"
        "Users online: \t46\n"
        "IP address: \t192.0.2.16\n"
        "\n"
    )
    real = f"@@ART@@build/PicOS-x86h.bin\t327317797\t548f310a\t{int(time.time())}\n"
    runner = FakeRunner(
        {"make -j8": _exec("make -j8", stdout="built ok\n")},
        default=_exec("", stdout=motd + real),
    )

    result = build_cap.BuildRunCapability().run(
        ctx,
        {
            "workdir": "/repo",
            "command": "make -j8",
            "artifact_globs": ["build/PicOS-*.bin"],
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    artifacts = result.outputs["artifacts"]
    # banner 的 6 行一条都不能进来
    assert len(artifacts) == 1, artifacts
    assert artifacts[0]["path"] == "build/PicOS-x86h.bin"
    assert artifacts[0]["size"] == 327317797
    assert artifacts[0]["sha256"] == "548f310a"
    assert result.outputs["artifact_count"] == 1


def test_build_artifact_script_prefixes_every_output_line(tmp_path: Path) -> None:
    """脚本必须在 printf 里打上标记，否则上一条用例只是空转。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {"make -j8": _exec("make -j8", stdout="built ok\n")},
        default=_exec("", stdout=""),
    )

    build_cap.BuildRunCapability().run(
        ctx,
        {
            "workdir": "/repo",
            "command": "make -j8",
            "artifact_globs": ["*.bin"],
            "__runner__": runner,
        },
    )

    # 按内容找产物收集命令（平台戳的读写让调用序号不再固定）
    collect_cmds = [c[0] for c in runner.calls if "compgen -G" in c[0]]
    assert len(collect_cmds) == 1, collect_cmds
    collect_cmd = collect_cmds[0]
    assert 'printf "@@ART@@' in collect_cmd, collect_cmd
    assert "compgen -G" in collect_cmd


# --------------------------------------------------------------------------
# deploy.run
# --------------------------------------------------------------------------


def test_deploy_success_requires_version_check(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            "cp -f /build/picos.bin /tftp/": _exec("", stdout=""),
            "show version": _exec("", stdout="PicOS 4.6.1 build 20260101\n"),
        }
    )

    result = deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/tftp/",
            "verify_cmd": "show version",
            "expect_version": "4.6.1",
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    assert result.outputs["status"] == "success"
    assert result.outputs["device"] == "sw1"
    assert "4.6.1" in result.outputs["deployed_version"]
    assert _artifact_path(ctx, result.outputs["log_artifact_id"]).is_file()
    _assert_evidence_on_disk(ctx, result)


def test_deploy_failure_is_never_retryable(tmp_path: Path) -> None:
    """§1.10：部署 0 次重试，任何失败都不许标 retryable。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"cp -f /build/picos.bin /tftp/": _exec("", exit_code=1, stderr="no space")})

    result = deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/tftp/",
            "verify_cmd": "show version",
            "__runner__": runner,
        },
    )

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "DEPLOY_FAILED"
    assert result.error.retryable is False


def test_deploy_without_verify_cmd_is_not_success(tmp_path: Path) -> None:
    """没有部署后校验就无法确认设备在跑新版本（§8.3），不能判成功。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"cp -f /a.bin /t/": _exec("")})

    result = deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/a.bin",
            "dest": "/t/",
            "__runner__": runner,
        },
    )

    assert not result.ok
    assert result.error is not None
    assert result.error.code == "MISSING_VERIFY_CMD"
    assert result.error.retryable is False


class _ChannelSpy:
    """记录每条命令与 workdir 的执行通道，用于区分「部署通道」与「设备通道」。"""

    def __init__(self, key: str, *, verify_stdout: str = "") -> None:
        self.key = key
        self.verify_stdout = verify_stdout
        self.calls: list[tuple[str, str | None]] = []

    def run(
        self, command: str, *, timeout: int | None = None,
        workdir: str | None = None, **_kwargs: Any,
    ) -> Any:
        self.calls.append((command, workdir))
        out = self.verify_stdout if "show version" in command else ""
        return _exec(command, stdout=out)


def test_deploy_verify_cmd_uses_verify_runner_not_deploy_runner(tmp_path: Path) -> None:
    """verify_cmd 必须由设备自己回答，不能发到部署通道（控制机）上跑。

    见 ISSUE-DEPLOY-VERIFY-TARGET-1：``scp``/``curl`` 从控制机发起，
    ``show version`` 只能由设备回答；旧实现两条命令都交给同一个 runner，
    于是设备版本校验实际上是在控制机上跑的。
    """
    ctx = _ctx(tmp_path)
    deploy_spy = _ChannelSpy("control_local")
    verify_spy = _ChannelSpy("device_picos", verify_stdout="PicOS 4.6.1\n")

    result = deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/tftp/",
            "verify_cmd": "show version",
            "expect_version": "4.6.1",
            "__runner__": deploy_spy,
            "__verify_runner__": verify_spy,
        },
    )

    assert result.ok, result.summary
    deploy_cmds = [c[0] for c in deploy_spy.calls]
    verify_cmds = [c[0] for c in verify_spy.calls]
    assert any("cp -f /build/picos.bin" in c for c in deploy_cmds), deploy_cmds
    assert "show version" not in deploy_cmds, deploy_cmds
    assert verify_cmds == ["show version"], verify_cmds


def test_deploy_verify_runner_gets_no_workdir(tmp_path: Path) -> None:
    """workdir 属于部署通道；带给设备会撞 `exit 97` 被误判成基础设施失败。"""
    ctx = _ctx(tmp_path)
    deploy_spy = _ChannelSpy("control_local")
    verify_spy = _ChannelSpy("device_picos", verify_stdout="PicOS 4.6.1\n")

    deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/tftp/",
            "workdir": "/srv/repos/picos",
            "verify_cmd": "show version",
            "expect_version": "4.6.1",
            "__runner__": deploy_spy,
            "__verify_runner__": verify_spy,
        },
    )

    assert [c[1] for c in verify_spy.calls] == [None], verify_spy.calls
    # 部署通道仍然带 workdir（它的目录确实存在）
    assert any(c[1] == "/srv/repos/picos" for c in deploy_spy.calls), deploy_spy.calls


def test_deploy_without_verify_runner_warns_but_still_works(tmp_path: Path) -> None:
    """没配 verify_target 时回落部署通道（向后兼容），但必须在日志里点明。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {
            "cp -f /build/picos.bin /tftp/": _exec("", stdout=""),
            "show version": _exec("show version", stdout="PicOS 4.6.1\n"),
        }
    )

    result = deploy_cap.DeployRunCapability().run(
        ctx,
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/tftp/",
            "verify_cmd": "show version",
            "expect_version": "4.6.1",
            "__runner__": runner,
        },
    )

    assert result.ok, result.summary
    log_text = _artifact_path(ctx, result.outputs["log_artifact_id"]).read_text(encoding="utf-8")
    assert "verify_cmd 将走部署通道" in log_text, log_text


# --------------------------------------------------------------------------
# test.run —— 三值 verdict
# --------------------------------------------------------------------------


def test_test_run_pass(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"pytest -q": _exec("", stdout="=== 3 passed in 0.12s ===\n")})

    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "pytest -q", "__runner__": runner}
    )

    assert result.ok, result.summary
    assert result.outputs["verdict"] == Verdict.PASS.value
    assert result.outputs["passed"] == 3
    assert result.outputs["failed"] == 0
    types = {e.type for e in result.evidence}
    # 门禁 required_evidence_types 里有 test_report 与 log，两样都必须给
    assert EvidenceType.TEST_REPORT in types
    assert EvidenceType.LOG in types
    _assert_evidence_on_disk(ctx, result)


def test_test_run_fail_reports_failed_case(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    out = (
        "FAILED tests/test_x.py::test_y - assert 1 == 2\n"
        "=== 1 failed, 2 passed in 0.2s ===\n"
    )
    runner = FakeRunner({"pytest -q": _exec("", exit_code=1, stdout=out)})

    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "pytest -q", "__runner__": runner}
    )

    # 关键契约：能力本身执行成功（ok=True），判定结论只在 outputs["verdict"] 里。
    # 否则 engine.py:441 的 ok 判断会跳过门禁，fix_verification 门禁等于不存在。
    assert result.ok is True, result.summary
    assert result.outputs["verdict"] == Verdict.FAIL.value
    assert result.outputs["failed"] == 1
    assert result.outputs["failed_cases"][0]["name"] == "tests/test_x.py::test_y"
    # 被测命令的真实退出码要保留在 outputs 里，不能因为 ok=True 而丢失
    assert result.outputs["exit_code"] == 1
    _assert_evidence_on_disk(ctx, result)


def test_test_run_undetermined_never_degrades_to_pass(tmp_path: Path) -> None:
    """门禁的正确性前提：看不懂的输出必须是 undetermined，绝不能算 pass。"""
    ctx = _ctx(tmp_path)
    runner = FakeRunner({"run-tests": _exec("", exit_code=0, stdout="hello world\n")})

    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "run-tests", "__runner__": runner}
    )

    # undetermined 可以 ok=True（能力确实执行完了），但判定值必须如实是
    # undetermined —— 门禁读到非 "pass" 一律不放行（设计 §8.4：undetermined 等同失败）。
    assert result.ok is True, result.summary
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["verdict"] != Verdict.PASS.value
    _assert_evidence_on_disk(ctx, result)


def test_test_run_timeout_is_undetermined(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    runner = FakeRunner(
        {"tclsh tc.tcl": _exec("", exit_code=124, stdout="CASE 1: PASS\n", timed_out=True)}
    )

    result = test_cap.TestRunCapability().run(
        ctx,
        {"device": "sw1", "suite": "tclsh tc.tcl", "timeout_sec": 5, "__runner__": runner},
    )

    # 超时也是「跑完了但判不出来」：verdict 必须是 undetermined，不得退化成 pass
    assert result.ok is True, result.summary
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    assert result.outputs["timed_out"] is True
    _assert_evidence_on_disk(ctx, result)


# --------------------------------------------------------------------------
# artifact.put / get / verify
# --------------------------------------------------------------------------


def test_artifact_put_then_get_roundtrip(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    put = artifact_cap.ArtifactPutCapability().run(
        ctx, {"name": "note.txt", "content": "修正内容\n", "evidence_type": "LOG"}
    )
    assert put.ok, put.summary
    rel = put.outputs["rel_path"]
    assert put.outputs["artifact_id"] == ""  # 由引擎回填
    assert _artifact_path(ctx, rel).is_file()

    got = artifact_cap.ArtifactGetCapability().run(ctx, {"rel_path": rel})
    assert got.ok, got.summary
    assert got.outputs["content"] == "修正内容\n"
    assert got.outputs["sha256"] == put.outputs["sha256"]
    assert got.outputs["bytes"] == put.outputs["bytes"]


def test_artifact_put_from_local_file(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    src = tmp_path / "image.bin"
    src.write_bytes(b"\x00\x01\x02")
    put = artifact_cap.ArtifactPutCapability().run(
        ctx, {"name": "image.bin", "path": str(src)}
    )
    assert put.ok, put.summary
    assert _artifact_path(ctx, put.outputs["rel_path"]).read_bytes() == b"\x00\x01\x02"


def test_artifact_verify_detects_tamper(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    put = artifact_cap.ArtifactPutCapability().run(
        ctx, {"name": "note.txt", "content": "原始内容\n"}
    )
    rel = put.outputs["rel_path"]
    sha = put.outputs["sha256"]

    ok = artifact_cap.ArtifactVerifyCapability().run(
        ctx, {"rel_path": rel, "sha256": sha, "bytes": put.outputs["bytes"]}
    )
    assert ok.ok, ok.summary
    assert ok.outputs["ok"] is True
    assert ok.outputs["actual_sha256"] == sha

    # 篡改文件后必须报失败，且 ok=False 写进 details
    _artifact_path(ctx, rel).write_bytes(b"tampered!\n")
    bad = artifact_cap.ArtifactVerifyCapability().run(
        ctx, {"rel_path": rel, "sha256": sha}
    )
    assert not bad.ok
    assert bad.error is not None
    assert bad.error.code in ("ARTIFACT_CORRUPTED", "ARTIFACT_SIZE_MISMATCH")
    assert bad.error.details["ok"] is False
    assert bad.error.details["actual_sha256"] != sha


def test_artifact_verify_requires_recorded_sha(tmp_path: Path) -> None:
    """没有记录摘要时不能因为「文件读得出来」就判通过。"""
    ctx = _ctx(tmp_path)
    put = artifact_cap.ArtifactPutCapability().run(
        ctx, {"name": "note.txt", "content": "x\n"}
    )
    result = artifact_cap.ArtifactVerifyCapability().run(
        ctx, {"rel_path": put.outputs["rel_path"]}
    )
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "ARTIFACT_NO_RECORD"


# --------------------------------------------------------------------------
# report.generate
# --------------------------------------------------------------------------


def test_report_generate_renders_template_and_lists_missing(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    tpl = tmp_path / "tpl.md"
    tpl.write_text(
        "# Bug {{ inputs.bug_id }}\n\n"
        "根因：{{ analysis.root_cause }}\n\n"
        "未定义变量不炸：{{ nothing_here }}\n",
        encoding="utf-8",
    )

    result = report_cap.ReportGenerateCapability().run(
        ctx,
        {
            "template": str(tpl),
            "bindings": {"inputs": {"bug_id": "22012", "title": "STP 转发延迟"}},
        },
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    assert "22012" in md
    assert "根因：" in md  # ChainableUndefined 渲染成空串而不是抛异常
    assert result.outputs["template_fallback"] is False
    # analysis/plan/applied/verify/regression 全缺 → 必须逐条写清「缺什么」
    missing = result.outputs["missing"]
    assert len(missing) >= 4
    assert all("需要补充" in item for item in missing)
    _assert_evidence_on_disk(ctx, result)


def test_report_generate_falls_back_to_builtin_template(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = report_cap.ReportGenerateCapability().run(
        ctx,
        {
            "template": str(tmp_path / "no_such_template.md"),
            "bindings": {"inputs": {"bug_id": "1", "title": "t"}},
        },
    )
    assert result.ok, result.summary
    assert result.outputs["template_fallback"] is True
    assert any("需要补充" in note for note in result.outputs["notes"])
    assert _artifact_path(ctx, result.outputs["markdown_artifact_id"]).is_file()


# --------------------------------------------------------------------------
# report.generate §6：Git 实算的 diff 优先于 Agent 自述
# --------------------------------------------------------------------------

#: 报告 §6 的数据源有三态，这里用生产模板逐态验证（模板本身是 lead 的资产，
#: 所以必须直接渲染 report/bug_fix.md，而不是自造一个简化模板）。
_REPORT_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "report" / "bug_fix.md"
)


def _report_bindings(diff: dict[str, Any] | None) -> dict[str, Any]:
    bindings: dict[str, Any] = {
        "inputs": {"bug_id": "22012", "title": "STP 不收 BPDU"},
        "applied": {
            "applied": True,
            "files_changed": [{"path": "stp/port.c"}],
            "diff_summary": "Agent 自述的摘要",
            "committed": False,
        },
    }
    if diff is not None:
        bindings["diff"] = diff
    return bindings


def test_report_section6_prefers_git_diff_over_agent_claim(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    diff = {
        "since": "a" * 40,
        "files_changed": 1,
        "insertions": 2,
        "deletions": 1,
        "empty": False,
        "patch_artifact": "artifacts/run1/nr1/changes.patch",
        "patch_sha256": "f" * 64,
        "patch_bytes": 321,
        "stat": " stp/port.c | 3 ++-",
        "stat_artifact": "artifacts/run1/nr1/diff_stat.txt",
    }

    result = report_cap.ReportGenerateCapability().run(
        ctx, {"template": str(_REPORT_TEMPLATE), "bindings": _report_bindings(diff)}
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    # §6 声明数据来自 Git 实算，并给出规模/补丁/统计
    assert "Git 实算" in md
    assert "+2 / -1" in md
    assert diff["patch_artifact"] in md
    assert "f" * 12 in md
    assert " stp/port.c | 3 ++-" in md
    # diff 非空时不再把 Agent 自述摘要抬成主叙述（避免两份说法打架）
    assert "Agent 自述的摘要" not in md
    # 但文件表格与提交状态仍然保留
    assert "`stp/port.c`" in md
    assert "未提交，改动保留在 worktree 内" in md


def test_report_section6_flags_git_diff_empty_against_agent_claim(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    diff = {
        "since": "HEAD",
        "files_changed": 0,
        "insertions": 0,
        "deletions": 0,
        "empty": True,
        "patch_artifact": "artifacts/run1/nr1/changes.patch",
        "patch_sha256": "0" * 64,
        "patch_bytes": 0,
        "stat": "",
        "stat_artifact": "artifacts/run1/nr1/diff_stat.txt",
    }

    result = report_cap.ReportGenerateCapability().run(
        ctx, {"template": str(_REPORT_TEMPLATE), "bindings": _report_bindings(diff)}
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    # git 说没改动、Agent 说改了 → 必须点出来让人核查，不能静默采信
    assert "**无改动**" in md
    assert "需人工核查" in md
    # 此时 Agent 自述反而成了唯一的信息源，应当展示出来
    assert "Agent 自述的摘要" in md


def test_report_section6_without_diff_binding_keeps_old_behavior(tmp_path: Path) -> None:
    """向后兼容：没有 diff 绑定时（旧调用方）仍然是原来的 Agent 自述段落。"""
    ctx = _ctx(tmp_path)
    result = report_cap.ReportGenerateCapability().run(
        ctx, {"template": str(_REPORT_TEMPLATE), "bindings": _report_bindings(None)}
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    assert "Git 实算" not in md
    assert "Agent 自述的摘要" in md
    assert "`stp/port.c`" in md


# --------------------------------------------------------------------------
# intake.normalize
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# report.generate §7/§9：用例数与未验证项
# --------------------------------------------------------------------------


def test_report_section7_renders_case_counts_from_real_node_output(
    tmp_path: Path,
) -> None:
    """`test.run` 输出的键是 `total`/`passed`，模板曾读 `cases_total`/`cases_passed`。

    结果就是报告永远只印「判定：pass」，看不出跑了几条用例——真实跑过和没跑过
    在报告里长得一样，这比缺字段更危险。
    """
    ctx = _ctx(tmp_path)
    bindings = _report_bindings(None)
    bindings["verify"] = {
        "verdict": "pass", "reason": "命令退出码 0，解析出 4 条通过", "total": 4,
        "passed": 4, "failed": 0, "skipped": 0,
    }
    bindings["regression"] = {
        "verdict": "pass", "reason": "命令退出码 0，解析出 8 条通过", "total": 8,
        "passed": 8, "failed": 0, "skipped": 0,
    }

    result = report_cap.ReportGenerateCapability().run(
        ctx, {"template": str(_REPORT_TEMPLATE), "bindings": bindings}
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    assert "4 / 4" in md, "修复验证的用例数没渲染出来"
    assert "8 / 8" in md, "回归的用例数没渲染出来"
    # reason 是能力节点对判定的解释，不该被丢掉
    assert "解析出 4 条通过" in md


def test_report_section9_lists_caller_supplied_unverified_items(
    tmp_path: Path,
) -> None:
    """结论层面的不确定必须能进报告。

    第 9 节原本只列「字段缺失」；实验室拓扑复现不出缺陷、根因仅静态收敛这类
    情况不属于字段缺失，模板会印「无」，等于把「验不了」说成「都验过了」。
    """
    ctx = _ctx(tmp_path)
    bindings = _report_bindings(None)
    bindings["unverified"] = [
        "本实验室拓扑复现不出该现象，verify 的 pass 只证明没引入回退",
        "根因来自静态收敛，未在设备上反查硬件表项",
    ]

    result = report_cap.ReportGenerateCapability().run(
        ctx, {"template": str(_REPORT_TEMPLATE), "bindings": bindings}
    )

    assert result.ok, result.summary
    md = _artifact_path(ctx, result.outputs["markdown_artifact_id"]).read_text(
        encoding="utf-8"
    )
    assert "只证明没引入回退" in md
    assert "未在设备上反查硬件表项" in md
    # 有内容时不能再印「无。」
    section9 = md.split("## 9. 未验证项", 1)[1]
    assert section9.strip().splitlines()[0] != "无。"


def test_intake_normalize_fills_defaults(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = intake_cap.IntakeNormalizeCapability().run(
        ctx,
        {
            "bug": {
                "bug_id": "22012",
                "title": "STP 转发延迟过大",
                "component": "STP",
                "repo": "/home/dev/repos/your-repo",
                "build_command": "make -j8",
                "custom_field": "keep me",
            }
        },
    )

    assert result.ok, result.summary
    assert result.outputs["bug_id"] == "22012"
    assert result.outputs["title"] == "STP 转发延迟过大"
    assert result.outputs["deploy_method"] == "tftp"
    assert "deploy_method=tftp" in result.outputs["defaults_applied"]
    normalized = result.outputs["normalized"]
    assert normalized["_unrecognized"] == {"custom_field": "keep me"}
    assert _artifact_path(ctx, result.outputs["input_artifact"]).is_file()


def test_intake_passes_full_input_through_to_normalized(tmp_path: Path) -> None:
    """归一化后的结构必须完整，缺失字段补 None 方便下游 `or '缺失'` 稳定命中。"""
    ctx = _ctx(tmp_path)
    result = intake_cap.IntakeNormalizeCapability().run(
        ctx, {"bug": {"bug_id": "9", "title": "t"}}
    )
    assert result.ok
    normalized = result.outputs["normalized"]
    for field in ("component", "severity", "version", "device", "base_ref"):
        assert field in normalized
    assert any("repo" in w for w in result.outputs["warnings"])


def test_intake_missing_required_field(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = intake_cap.IntakeNormalizeCapability().run(
        ctx, {"bug": {"bug_id": "22012"}}
    )
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "MISSING_REQUIRED_FIELD"
    assert result.error.details["missing"] == ["title"]
    assert result.error.retryable is False


def test_intake_accepts_json_string_input(tmp_path: Path) -> None:
    """Harness 有时把 bug_input 序列化成 JSON 字符串传来（design §8 的 input 参数）。"""
    ctx = _ctx(tmp_path)
    payload = json.dumps({"bug_id": "1", "title": "t"})
    result = intake_cap.IntakeNormalizeCapability().run(ctx, {"input": payload})
    assert result.ok, result.summary
    assert result.outputs["bug_id"] == "1"


# --------------------------------------------------------------------------
# test.run 与门禁的端到端契约
#
# 这一组用例存在的理由：test.run 的返回值形状不是内部实现细节，它决定了
# engine.py:441 的 `if result.ok and (result.exit_code in (None, 0))` 会不会
# 进入门禁分支。若 test.run 在 fail/undetermined 时返回 ok=False，门禁会被
# 整个跳过，verify_fix / regression 两个必过门禁就形同虚设——这是安全侧缺陷。
# 所以除了单测各分支，还要真走一遍 evaluate_gate 证明三值判定不被压成两值。
# --------------------------------------------------------------------------


def _evidence_dicts(result: Any) -> list[dict[str, Any]]:
    """按 engine._persist_and_collect 的形状把 EvidenceRef 转成门禁输入。"""
    return [
        {
            "type": ev.type.value,
            "rel_path": ev.meta.get("rel_path", ""),
            "sha256": ev.meta.get("sha256", ""),
            "artifact_id": "",
            "summary": ev.summary,
        }
        for ev in result.evidence
    ]


def _test_gate() -> GateDef:
    """与 definitions/bug_fix.yaml 的 fix_verification / regression 门禁一致。"""
    return GateDef(
        key="fix_verification",
        required=True,
        required_evidence_types=["test_report", "log"],
        on_fail="pause_for_human",
    )


def test_test_run_pass_lets_gate_through(tmp_path: Path) -> None:
    from bugfix.engine.gates import evaluate_gate

    ctx = _ctx(tmp_path)
    runner = FakeRunner({"pytest -q": _exec("", stdout="=== 3 passed in 0.12s ===\n")})
    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "pytest -q", "__runner__": runner}
    )

    decision = evaluate_gate(
        _test_gate(),
        scope={},
        evidence=_evidence_dicts(result),
        artifact_root=ctx.artifact_dir,
        verdict_value=str(result.outputs.get("verdict")),
    )
    assert decision.passed is True, decision.reasons
    assert decision.verdict is Verdict.PASS


def test_test_run_fail_is_blocked_by_gate(tmp_path: Path) -> None:
    from bugfix.engine.gates import evaluate_gate

    ctx = _ctx(tmp_path)
    out = "FAILED tests/test_x.py::test_y - assert 1 == 2\n=== 1 failed in 0.2s ===\n"
    runner = FakeRunner({"pytest -q": _exec("", exit_code=1, stdout=out)})
    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "pytest -q", "__runner__": runner}
    )

    # 关键点：ok=True 也必须被门禁拦下。证据齐全、sha 也一致，
    # 唯一拦它的就是 verdict 不是 pass —— 正好验证门禁第 1 重校验。
    assert result.ok is True
    decision = evaluate_gate(
        _test_gate(),
        scope={},
        evidence=_evidence_dicts(result),
        artifact_root=ctx.artifact_dir,
        verdict_value=str(result.outputs.get("verdict")),
    )
    assert decision.passed is False, "verdict=fail 绝不能被门禁放行"
    assert decision.verdict is Verdict.FAIL


def test_test_run_undetermined_is_never_pass_at_gate(tmp_path: Path) -> None:
    """门禁正确性的最后一道防线：判不出来 ≠ 通过。"""
    from bugfix.engine.gates import evaluate_gate

    ctx = _ctx(tmp_path)
    runner = FakeRunner({"run-tests": _exec("", exit_code=0, stdout="hello world\n")})
    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "run-tests", "__runner__": runner}
    )

    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value
    decision = evaluate_gate(
        _test_gate(),
        scope={},
        evidence=_evidence_dicts(result),
        artifact_root=ctx.artifact_dir,
        verdict_value=str(result.outputs.get("verdict")),
    )
    assert decision.passed is False
    # 三值语义不能退化：上游判不出来，门禁也必须说「判不了」而非「违规」
    assert decision.verdict is Verdict.UNDETERMINED


def test_test_run_pass_is_blocked_when_evidence_tampered(tmp_path: Path) -> None:
    """verdict=pass 但证据被动过 → 门禁仍必须拦下（第 2 重校验）。"""
    from bugfix.engine.gates import evaluate_gate

    ctx = _ctx(tmp_path)
    runner = FakeRunner({"pytest -q": _exec("", stdout="=== 2 passed in 0.1s ===\n")})
    result = test_cap.TestRunCapability().run(
        ctx, {"device": "sw1", "suite": "pytest -q", "__runner__": runner}
    )
    evidence = _evidence_dicts(result)
    # 篡改其中一份证据文件，模拟报告被人动过
    target = ctx.artifact_dir / evidence[0]["rel_path"]
    target.write_text("tampered by someone\n", encoding="utf-8")

    decision = evaluate_gate(
        _test_gate(),
        scope={},
        evidence=evidence,
        artifact_root=ctx.artifact_dir,
        verdict_value=str(result.outputs.get("verdict")),
    )
    assert decision.passed is False
    assert decision.integrity_failures, "sha256 不一致必须被记录为完整性失败"
