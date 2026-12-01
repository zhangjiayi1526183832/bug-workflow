"""``git.prepare_workspace`` 必须初始化子模块（ISSUE-WORKTREE-SUBMODULE-1）。

## 为什么这条必须有专门用例

``git worktree add`` **不会**初始化子模块。新建的 worktree 里 ``linux/`` 是个
空目录（0 条目、无 ``.git``）。而 pica8 的 ``build.sh:407`` 是::

    (cd linux && git remote set-branches origin ${LINUX_BRANCH} && git fetch --depth 1)

空目录里没有 ``.git``，``git`` 就向上找到**父仓库** ``pica8``，把父仓库的
refspec 改成只追 ``refs/heads/4.19.y-picos-main``；pica8 的远端没有这个分支，
于是 ``fatal: couldn't find remote ref`` ⇒ ``error "Fail to sync"``。

真实故障表现（bug20861 的 run_bdc53b5655f145ce）：
- build 节点跑到第 5 分钟左右 exit=128，报错文本里只有 git 的那句 fatal，
  **完全看不出是子模块没初始化**；
- 更糟的是**父仓库的 refspec 被永久改坏**，之后在仓库根 `git fetch` 也拉不到
  别的分支。这个副作用在报错里一个字都没提。

所以这里三条断言锁的是三件不同的事：
1. 子模块**确实被初始化了**（不能只写日志就放过）；
2. 用的是 ``--checkout``（``.gitmodules`` 配了 ``update = rebase``，rebase 会撞
   ``CONFLICT (add/add)`` 留 48411 个冲突文件，实测 init_rc=128）；
3. 已经就绪的子模块**不重复初始化**（否则每次复用 worktree 都要多花 9 秒 +
   一次网络往返）。
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from bugfix.capabilities import git as git_cap
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext, TargetDef

_SHA = "a" * 40


class FakeRunner:
    """按命令文本精确路由的假执行通道（形状与 ShellRunner.run 一致）。"""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[str] = []

    def run(self, command: str, *, timeout: int | None = None, **_kw: Any) -> ExecResult:
        self.calls.append(command)
        payload = self.responses.get(command)
        if isinstance(payload, ExecResult):
            return payload
        return ExecResult(
            command=command, exit_code=0, stdout="", stderr="", duration_ms=1
        )

    def commands_matching(self, needle: str) -> list[str]:
        return [c for c in self.calls if needle in c]


def _ctx(tmp_path: Path) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run1",
        node_run_id="nr1",
        node_key="prepare_repo",
        iteration=0,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={"target": TargetDef(key="fake", kind="local")},
    )


def _git_in(repo: str, args: str) -> str:
    """复刻 git.py 的拼法，保证测试 key 与实现一致。"""
    return f"git -C {shlex.quote(repo)} {args}"


def _prepare_base(repo: str) -> dict[str, Any]:
    ws = f"{repo}/.worktrees/bugfix-run1"
    return {
        _git_in(repo, "rev-parse --git-dir"): ExecResult(
            command="", exit_code=0, stdout=".git\n", stderr="", duration_ms=1
        ),
        _git_in(repo, "status --porcelain=v1"): ExecResult(
            command="", exit_code=0, stdout="", stderr="", duration_ms=1
        ),
        _git_in(repo, "rev-parse HEAD^{commit}"): ExecResult(
            command="", exit_code=0, stdout=f"{_SHA}\n", stderr="", duration_ms=1
        ),
        f"test -d {shlex.quote(ws)} && echo yes || echo no": ExecResult(
            command="", exit_code=0, stdout="no\n", stderr="", duration_ms=1
        ),
        _git_in(repo, "worktree list --porcelain"): ExecResult(
            command="", exit_code=0, stdout=f"worktree {repo}\n", stderr="", duration_ms=1
        ),
        _git_in(repo, f"worktree add -b bugfix-run1 {ws} {_SHA}"): ExecResult(
            command="", exit_code=0, stdout="", stderr="", duration_ms=1
        ),
        _git_in(ws, "rev-parse HEAD^{commit}"): ExecResult(
            command="", exit_code=0, stdout=f"{_SHA}\n", stderr="", duration_ms=1
        ),
    }


def _run(tmp_path: Path, responses: dict[str, Any]):
    repo = tmp_path.as_posix()
    runner = FakeRunner(responses)
    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx := _ctx(tmp_path), {"repo": repo, "run_id": "run1", "__runner__": runner}
    )
    return ctx, runner, result, repo


#: ``git submodule status --recursive`` 的真实输出形状：
#: 前导 '-' = 未初始化，' ' = 已就绪，'+' = 与记录的 commit 不一致。
_STATUS_PENDING = "-4caebe45d902a4703fe1a2463d23b6bd628b1c59 linux\n"
_STATUS_READY = " 4caebe45d902a4703fe1a2463d23b6bd628b1c59 linux\n"
_STATUS_TWO_PENDING = (
    "-4caebe45d902a4703fe1a2463d23b6bd628b1c59 linux\n"
    "-1111111111111111111111111111111111111111 frr\n"
)


def test_uninitialised_submodule_gets_initialised(tmp_path: Path) -> None:
    """未初始化的子模块必须真的被 init，而不是只在 outputs 里写一句 note。"""
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_PENDING, stderr="", duration_ms=1
    )

    _ctx_, runner, result, _ = _run(tmp_path, responses)

    assert result.ok, result.summary
    assert result.outputs["submodules"] == ["linux"]
    assert result.outputs["submodules_ok"] is True
    init = runner.commands_matching("submodule update")
    assert len(init) == 1, f"应当只发一次 init，实际: {init}"
    assert " --init " in init[0]
    assert " --checkout " in init[0]
    assert init[0].endswith("linux")


def test_init_uses_checkout_because_gitmodules_says_rebase(tmp_path: Path) -> None:
    """``.gitmodules`` 的 ``update = rebase`` 会撞 add/add 冲突，必须显式 --checkout。

    实测（arm 仓库 linux 子模块）：默认策略 → ``CONFLICT (add/add)`` × n、
    ``init_rc=128``、worktree 里留下 48411 个冲突文件；``--checkout`` → 9 秒成功。
    """
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_PENDING, stderr="", duration_ms=1
    )

    _ctx_, runner, _result, _ = _run(tmp_path, responses)

    init = runner.commands_matching("submodule update")[0]
    assert "--checkout" in init, f"少了 --checkout 会走 rebase: {init}"
    assert "--rebase" not in init


def test_ready_submodules_are_not_reinitialised(tmp_path: Path) -> None:
    """已就绪的子模块不重复 init——复用 worktree 时不值得再花一次网络往返。"""
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_READY, stderr="", duration_ms=1
    )

    _ctx_, runner, result, _ = _run(tmp_path, responses)

    assert result.ok, result.summary
    assert result.outputs["submodules"] == ["linux"]
    assert result.outputs["submodules_ok"] is True
    assert "已就绪" in result.outputs["submodule_note"]
    assert runner.commands_matching("submodule update") == []


def test_every_pending_submodule_is_named(tmp_path: Path) -> None:
    """多个未初始化子模块要一次全带上，不能只处理第一个。"""
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_TWO_PENDING, stderr="", duration_ms=1
    )

    _ctx_, runner, result, _ = _run(tmp_path, responses)

    assert result.outputs["submodules"] == ["linux", "frr"]
    init = runner.commands_matching("submodule update")[0]
    assert init.endswith("linux frr"), f"两个子模块都要带上: {init}"


def test_init_failure_is_reported_not_raised(tmp_path: Path) -> None:
    """init 失败只上报、不把 prepare_workspace 整条打挂。

    理由：有些仓库没有子模块、有些用户的编译不依赖子模块；把它升级成硬失败会
    让本来能跑的场景跑不动。但 ``submodules_ok=False`` 与失败输出必须留在
    outputs 里，让后续步骤的报错能对上号。
    """
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_PENDING, stderr="", duration_ms=1
    )
    responses[
        _git_in(ws, "submodule update --init --checkout -- linux")
    ] = ExecResult(
        command="",
        exit_code=128,
        stdout="",
        stderr="fatal: could not fetch linux\n",
        duration_ms=1,
    )

    _ctx_, _runner, result, _ = _run(tmp_path, responses)

    assert result.ok, "子模块失败不应阻断 prepare_workspace"
    assert result.outputs["submodules_ok"] is False
    assert "子模块初始化失败" in result.outputs["submodule_note"]
    assert "could not fetch linux" in result.outputs["submodule_note"]


def test_repo_without_submodules_is_not_a_problem(tmp_path: Path) -> None:
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    # 空 stdout = 没有子模块
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout="", stderr="", duration_ms=1
    )

    _ctx_, runner, result, _ = _run(tmp_path, responses)

    assert result.ok
    assert result.outputs["submodules"] == []
    assert result.outputs["submodules_ok"] is True
    assert runner.commands_matching("submodule update") == []


def test_submodule_check_runs_inside_the_worktree_not_the_repo(
    tmp_path: Path,
) -> None:
    """必须在 worktree 里查，不能在主仓库里查。

    在 ``repo`` 里查会读到主仓库已初始化的子模块（``git submodule status`` 有
    输出、无 ``-`` 前缀），于是误判「已就绪」而跳过 init——而 worktree 里的
    ``linux/`` 依然是空的，build 照样炸。这正是 bug20861 第一次跑时的情形。
    """
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    responses = _prepare_base(repo)
    responses[_git_in(ws, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_PENDING, stderr="", duration_ms=1
    )
    # 主仓库里是「已就绪」，若实现查错了目录就会走「跳过」分支
    responses[_git_in(repo, "submodule status --recursive")] = ExecResult(
        command="", exit_code=0, stdout=_STATUS_READY, stderr="", duration_ms=1
    )

    _ctx_, runner, result, _ = _run(tmp_path, responses)

    assert result.outputs["submodules_ok"] is True
    assert runner.commands_matching("submodule update"), "查错目录就会漏掉 init"
