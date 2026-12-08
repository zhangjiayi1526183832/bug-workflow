"""``git.commit``：只提交业务代码，分支从「问题分支」迁出。

## 为什么这三块各自要单独锁

1. **排除规则**：``.container.run`` / ``linux`` 子模块指针 / ``build/`` 是编译
   副产物，提交进去等于在补丁里塞几十万行无关变更。2026-12-08 实测
   ``arm/pica8`` 与 ``x86h/pica8`` 两个目录都带这几种脏文件。第一版实现用
   ``lstrip("./")`` 归一化路径，那是按字符集删，``.container.run`` 被削成
   ``container.run``，排除当场失效——所以有一条用例专门盯这个。

2. **提交信息格式**：团队规范是 ``Fix bug#12345,fix user authentication issue``
   （用户 m11605 给的原文）。描述部分不改大小写——示例 1 就是小写 ``fix``。

3. **分支起点**：用户 m11697 要求「bug 的分支必须是从问题分支迁出的……
   方便 rebase」。``checkout -B x <提交号>`` 切出来的分支和 main 没关系，
   rebase 找不到上游；必须落在分支名上。

这三条都不依赖真实 git：假 runner 按命令内容路由，把 ``git status`` /
``ls-files`` 的输出喂回去即可。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import git as git_cap
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext, TargetDef


def _ok(cmd: str, out: str = "") -> ExecResult:
    return ExecResult(command=cmd, exit_code=0, stdout=out, stderr="", duration_ms=1)


class _Runner:
    """按子命令路由的假执行通道。``status`` 的内容由用例给。"""

    def __init__(
        self,
        *,
        status: str = "",
        branch: str = "bug22236",
        head: str = "b" * 40,
        tracked: tuple[str, ...] = (),
        diff_check: str = "",
        commit_rc: int = 0,
        branches: tuple[str, ...] = ("main", "bug22236"),
        remotes: tuple[str, ...] = ("origin/main",),
    ) -> None:
        self.status = status
        self.branch = branch
        self.head = head
        self.tracked = tracked
        self.diff_check = diff_check
        self.commit_rc = commit_rc
        self.branches = branches
        self.remotes = remotes
        self.calls: list[str] = []

    def run(self, command: str, *, timeout: int | None = None, **_kw: Any) -> ExecResult:
        self.calls.append(command)

        # ---- 分支查询
        if "--abbrev-ref HEAD" in command:
            return _ok(command, self.branch + "\n")
        if "rev-parse --verify --quiet refs/heads/" in command:
            name = command.split("refs/heads/", 1)[1].split("'")[0].split('"')[0].strip()
            if name in self.branches:
                return _ok(command, "c" * 40 + "\n")
            return ExecResult(command=command, exit_code=1, stdout="", stderr="", duration_ms=1)
        if "rev-parse --verify --quiet refs/remotes/" in command:
            spec = command.split("refs/remotes/", 1)[1].split("'")[0].split('"')[0].strip()
            if spec in self.remotes:
                return _ok(command, "d" * 40 + "\n")
            return ExecResult(command=command, exit_code=1, stdout="", stderr="", duration_ms=1)
        if "rev-parse --show-toplevel" in command:
            return _ok(command, "/repo\n")
        if command.endswith("rev-parse HEAD"):
            return _ok(command, self.head + "\n")

        # ---- 状态与清单
        if "status --porcelain" in command:
            return _ok(command, self.status)
        if "diff --check" in command:
            return _ok(command, self.diff_check)
        if "ls-files --error-unmatch" in command:
            target = command.split("--error-unmatch ", 1)[1].split("'")[0].split('"')[0].strip()
            if target in self.tracked:
                return _ok(command, target + "\n")
            return ExecResult(command=command, exit_code=1, stdout="", stderr="", duration_ms=1)

        # ---- 写操作
        if " commit " in f" {command} " and "-F " in command:
            if self.commit_rc:
                return ExecResult(
                    command=command, exit_code=self.commit_rc,
                    stdout="", stderr="nothing to commit", duration_ms=1,
                )
            return _ok(command, "[bugfix-1 1234567] msg\n")
        if " rev-parse --is-inside-work-tree" in command:
            return _ok(command, "true\n")
        if " ls-files " in command and "--error-unmatch" not in command:
            return _ok(command, "os-dev/Makefile\n")

        return _ok(command, "")

    def commands_matching(self, needle: str) -> list[str]:
        return [c for c in self.calls if needle in c]


def _ctx(tmp_path: Path) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run1",
        node_run_id="nr1",
        node_key="commit",
        iteration=0,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={"target": TargetDef(key="code_linux", kind="local", workdir="/repo")},
    )


# --------------------------------------------------------------- 排除规则


@pytest.mark.parametrize(
    "path",
    [
        ".container.run",     # 被 build 改写的容器配置
        "linux",              # 子模块指针
        "build/os-dev/foo.o",
        ".cache/ccache",
        ".ccache-bin/gcc",
        ".rpmdb/x",
        ".worktrees/other",
        "dev-tools/x/lnctool.install",  # 后缀命中
        "pica/a/b.o",
        "pica/a/b.so",
    ],
)
def test_commit_excludes_build_side_effects(path: str) -> None:
    assert git_cap._commit_excluded(path), f"{path} 必须被排除"


@pytest.mark.parametrize(
    "path",
    [
        "pica/stp/port.c",
        "pica/webserver/frontend/angular.json",
        "os-dev/Makefile",          # 已跟踪 1822 个，不能误伤
        "pica/new/module.c",
    ],
)
def test_commit_keeps_business_code(path: str) -> None:
    assert not git_cap._commit_excluded(path), f"{path} 是业务代码，不应被排除"


def test_dotfile_is_not_stripped_by_lstrip() -> None:
    """回归：``lstrip("./")`` 会把 ``.container.run`` 削成 ``container.run``。"""
    assert git_cap._norm_path(".container.run") == ".container.run"
    assert git_cap._commit_excluded(".container.run")


def test_status_path_parses_rename() -> None:
    assert git_cap._status_path("R  old/a.c -> new/b.c") == "new/b.c"
    assert git_cap._status_path(" M linux") == "linux"


# --------------------------------------------------------- 模板生成的文件


def test_generated_from_template_detected(tmp_path: Path) -> None:
    """``lnctool`` 没有后缀，但旁边有已跟踪的 ``lnctool.in`` ⇒ 排除。"""
    runner = _Runner(tracked=("dev-tools/lnctool/lnctool.in",))
    got = git_cap._generated_from_template(
        runner, "/repo", ["dev-tools/lnctool/lnctool"], 60
    )
    assert got == {"dev-tools/lnctool/lnctool"}


def test_generated_from_template_leaves_real_source(tmp_path: Path) -> None:
    runner = _Runner(tracked=())
    got = git_cap._generated_from_template(runner, "/repo", ["pica/foo/bar.c"], 60)
    assert got == set()


# ------------------------------------------------------------ 提交信息格式


def test_commit_message_matches_team_format() -> None:
    msg = git_cap._commit_message(
        bug_id="12345", summary="fix user authentication issue"
    )
    assert msg == "Fix bug#12345,fix user authentication issue\n"


def test_commit_message_add_feat_keeps_lowercase() -> None:
    msg = git_cap._commit_message(
        bug_id="12345",
        summary="add call send add static_mac to port",
        prefix="Add feat",
    )
    assert msg == "Add feat#12345,add call send add static_mac to port\n"


def test_commit_message_without_bug_id_omits_hash() -> None:
    msg = git_cap._commit_message(bug_id="", summary="refactor build env", prefix="Ref")
    assert msg == "Ref,refactor build env\n"
    assert "#" not in msg


def test_commit_message_rejects_unknown_prefix() -> None:
    with pytest.raises(ValueError, match="前缀"):
        git_cap._commit_message(bug_id="1", summary="x", prefix="Chore")


def test_commit_message_rejects_empty_summary() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        git_cap._commit_message(bug_id="1", summary="   ")


# ------------------------------------------------------------- 分支起点解析


@pytest.mark.parametrize(
    "base_ref, expect_branch",
    [
        ("main", "main"),                 # 本地分支直接用
        ("bug22236", "bug22236"),         # 问题分支就是这个
        ("refs/heads/main", "main"),      # 完整 ref 也能认
        ("", "bug22236"),                 # 空 ⇒ 目录当前分支
        ("HEAD", "bug22236"),             # HEAD ⇒ 目录当前分支
    ],
)
def test_resolve_branch_base_accepts(base_ref: str, expect_branch: str) -> None:
    runner = _Runner(branch="bug22236")
    name, _note = git_cap._resolve_branch_base(runner, "/repo", base_ref, 60)
    assert name == expect_branch


def test_resolve_branch_base_syncs_remote() -> None:
    """``origin/main`` ⇒ 本地 ``main`` 快进到远程，再以 ``main`` 为起点。"""
    runner = _Runner(branches=("main",), remotes=("origin/main",))
    name, note = git_cap._resolve_branch_base(runner, "/repo", "origin/main", 60)
    assert name == "main"
    assert "快进" in note
    assert runner.commands_matching("branch -f") != []


def test_resolve_branch_base_creates_tracking_branch() -> None:
    runner = _Runner(branches=(), remotes=("origin/main",))
    name, note = git_cap._resolve_branch_base(runner, "/repo", "origin/main", 60)
    assert name == "main"
    assert "跟踪分支" in note
    assert runner.commands_matching("branch --track") != []


def test_resolve_branch_base_rejects_commit_sha() -> None:
    """提交号不是分支：checkout 出来没有上游，rebase 断链。"""
    runner = _Runner(branches=("main",))
    with pytest.raises(ValueError, match="不是本地分支"):
        git_cap._resolve_branch_base(runner, "/repo", "deadbeef", 60)


def test_resolve_branch_base_rejects_detached_head() -> None:
    runner = _Runner(branch="HEAD")
    with pytest.raises(ValueError, match="detached HEAD"):
        git_cap._resolve_branch_base(runner, "/repo", "", 60)


def test_resolve_branch_base_rejects_missing_remote() -> None:
    runner = _Runner(remotes=())
    with pytest.raises(ValueError, match="没有远程分支"):
        git_cap._resolve_branch_base(runner, "/repo", "origin/nope", 60)


# ---------------------------------------------------------------- 提交动作


def test_commit_skips_build_side_effects(tmp_path: Path) -> None:
    """真正的验收：脏列表里混着编译产物时，只有业务文件被 add。"""
    status = "\n".join(
        [
            " M .container.run",
            " M linux",
            "?? .cache/",
            "?? pica/stp/port.c",
            " M os-dev/Makefile",
        ]
    )
    runner = _Runner(status=status, tracked=("os-dev/Makefile",))
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx,
        {
            "__runner__": runner,
            "workspace": "/repo",
            "bug_id": "22236",
            "summary": "fix mlag peer mac lost",
            "dry_run": True,
        },
    )
    assert res.ok, res.summary
    files = res.outputs["files"]
    assert "pica/stp/port.c" in files
    assert "os-dev/Makefile" in files
    assert ".container.run" not in files
    assert "linux" not in files
    assert ".cache/" not in files
    assert ".container.run" in res.outputs["excluded"]
    assert "linux" in res.outputs["excluded"]


def test_commit_rejects_conflict_markers(tmp_path: Path) -> None:
    """带冲突标记提交等于把仓库弄坏（x86h 的 angular.json 就是这样）。"""
    runner = _Runner(
        status=" M pica/webserver/frontend/angular.json",
        diff_check="pica/webserver/frontend/angular.json:31: leftover conflict marker",
    )
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx,
        {
            "__runner__": runner,
            "workspace": "/repo",
            "bug_id": "22236",
            "summary": "x",
        },
    )
    assert not res.ok
    assert res.error is not None and res.error.code == "CONFLICT_MARKERS"


def test_commit_rejects_detached_head(tmp_path: Path) -> None:
    runner = _Runner(branch="HEAD")
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx, {"__runner__": runner, "workspace": "/repo", "bug_id": "1", "summary": "x"}
    )
    assert not res.ok and res.error is not None
    assert res.error.code == "DETACHED_HEAD"


def test_commit_nothing_to_commit(tmp_path: Path) -> None:
    runner = _Runner(status=" M .container.run\n?? .cache/")
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx, {"__runner__": runner, "workspace": "/repo", "bug_id": "1", "summary": "x"}
    )
    assert not res.ok and res.error is not None
    assert res.error.code == "NOTHING_TO_COMMIT"


def test_commit_allow_empty_is_ok(tmp_path: Path) -> None:
    runner = _Runner(status=" M .container.run")
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx,
        {
            "__runner__": runner, "workspace": "/repo", "bug_id": "1",
            "summary": "x", "allow_empty": True,
        },
    )
    assert res.ok
    assert res.outputs["committed"] is False
    assert res.outputs["skipped_reason"] == "no_business_changes"


def test_commit_requires_summary(tmp_path: Path) -> None:
    runner = _Runner()
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx, {"__runner__": runner, "workspace": "/repo", "bug_id": "1"}
    )
    assert not res.ok and res.error is not None
    assert res.error.code == "MISSING_SUMMARY"


def test_commit_never_pushes(tmp_path: Path) -> None:
    """硬约束：能力不允许 push 到远端。"""
    runner = _Runner(status=" M pica/stp/port.c")
    ctx = _ctx(tmp_path)
    res = git_cap.GitCommitCapability().run(
        ctx, {"__runner__": runner, "workspace": "/repo", "bug_id": "22236", "summary": "x"}
    )
    assert res.ok, res.summary
    assert runner.commands_matching(" push") == []
    assert runner.commands_matching(" merge") == []
    assert runner.commands_matching(" reset") == []


def test_write_verbs_do_not_include_push() -> None:
    for forbidden in ("push", "merge", "rebase", "reset", "pull"):
        assert forbidden not in git_cap._WRITE_VERBS
