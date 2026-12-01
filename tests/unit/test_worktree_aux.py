"""``git.prepare_workspace`` 必须把 autotools 辅助脚本补进 worktree。

## 为什么这条必须有专门用例

``git worktree add`` 只还原 **Git 跟踪**的文件。而 pica8 的 ``install-sh`` /
``missing`` / ``compile`` / ``config.guess`` / ``config.sub`` / ``ltmain.sh``
都是 autoreconf / libtoolize 的产物，被 ``.gitignore`` 的
``*.m4`` / ``aclocal.m4`` / ``configure`` / ``Makefile.in`` 一系规则排除：

    $ git ls-files -- install-sh missing compile configure aclocal.m4
    （0 条）
    $ git status --porcelain --ignored | head
    !! aclocal.m4
    !! compile
    !! config.guess
    ...

于是同一份 commit、同一个容器，**主工作区能编、worktree 编不了**，差别只在
这几个 untracked 文件上。真实故障（bug20861 的 s5860 编译）::

    configure: error: cannot find install-sh, install.sh, or shtool in "." "./.." "./../.."
    configure: error: ./configure failed for xorp
    ERROR: Failed in building XORPLUS

实测差异（主仓库 vs worktree，2026-11-30）::

    rootfs/package/libnss-tacplus/config/*      主有 7 个，worktree 全缺
    rootfs/package/pam_tacplus-1.3.8/config/*   主有 7 个，worktree 全缺
    ./install-sh ./missing ./compile ./config.guess ...   主有，worktree 缺

所以三条断言锁三件不同的事：
1. **真的补了**（不能只写一句 note 就放过）；
2. **只补缺的**（worktree 里已有的文件不许被主仓库覆盖——worktree 才是本轮
   要编译的东西，覆盖等于把改动冲掉）；
3. **不扫 build/ linux/ .worktrees/**（前者 4~5 GB 产物、中者是子模块、
   后者是别的 run 的工作区，都不是模板来源）。
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from bugfix.capabilities import git as git_cap
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext, TargetDef

_SHA = "a" * 40


class _Runner:
    """按命令内容路由的假执行通道（脚本是拼出来的，没法用精确串匹配）。"""

    def __init__(self, aux_out: str = "", aux_rc: int = 0) -> None:
        self.aux_out = aux_out
        self.aux_rc = aux_rc
        self.calls: list[str] = []

    def run(self, command: str, *, timeout: int | None = None, **_kw: Any) -> ExecResult:
        self.calls.append(command)
        if "for n in" in command and "@@DONE@@" in command:
            return ExecResult(
                command=command,
                exit_code=self.aux_rc,
                stdout=self.aux_out,
                stderr="",
                duration_ms=1,
            )
        if "submodule status" in command:
            return ExecResult(command=command, exit_code=0, stdout="", stderr="", duration_ms=1)
        return ExecResult(command=command, exit_code=0, stdout="", stderr="", duration_ms=1)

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
    return f"git -C {shlex.quote(repo)} {args}"


def _base(tmp_path: Path, runner: _Runner) -> tuple[CapabilityContext, Any]:
    repo = tmp_path.as_posix()
    ws = f"{repo}/.worktrees/bugfix-run1"
    runner.responses = {  # type: ignore[attr-defined]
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
    return _ctx(tmp_path), repo


class _RoutedRunner(_Runner):
    """先查精确路由表，命中返回；否则走内容路由。"""

    def __init__(self, responses: dict[str, Any] | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.responses = dict(responses or {})

    def run(self, command: str, *, timeout: int | None = None, **_kw: Any) -> ExecResult:
        self.calls.append(command)
        hit = self.responses.get(command)
        if isinstance(hit, ExecResult):
            return hit
        if "for n in" in command and "@@DONE@@" in command:
            return ExecResult(
                command=command,
                exit_code=self.aux_rc,
                stdout=self.aux_out,
                stderr="",
                duration_ms=1,
            )
        return ExecResult(command=command, exit_code=0, stdout="", stderr="", duration_ms=1)


def _run(tmp_path: Path, aux_out: str = "", aux_rc: int = 0):
    runner = _RoutedRunner(aux_out=aux_out, aux_rc=aux_rc)
    ctx, repo = _base(tmp_path, runner)
    result = git_cap.GitPrepareWorkspaceCapability().run(
        ctx, {"repo": repo, "run_id": "run1", "__runner__": runner}
    )
    return result, runner, repo


def test_missing_aux_files_are_actually_copied(tmp_path: Path) -> None:
    """主仓库有、worktree 缺的辅助脚本必须被复制过去，而不只是记一条 note。"""
    out = (
        "@@AUX@@ install-sh\n"
        "@@AUX@@ rootfs/package/pam_tacplus-1.3.8/config/config.guess\n"
        "@@DONE@@\n"
    )
    result, _, _ = _run(tmp_path, aux_out=out)

    assert result.ok, result.summary
    assert result.outputs["build_aux"] == [
        "install-sh",
        "rootfs/package/pam_tacplus-1.3.8/config/config.guess",
    ]
    assert result.outputs["build_aux_ok"] is True
    assert "补齐 2 个 autotools 辅助脚本" in result.summary


def test_only_missing_paths_are_filled(tmp_path: Path) -> None:
    """worktree 里已有的文件不许被主仓库覆盖——那会冲掉本轮要编的改动。

    判据必须同时看 ``-e`` 与 ``-L``：``-e`` 会跟随软链，worktree 里已存在的
    **断链**（目标在别的镜像里）对 ``-e`` 来说是假，只看 ``-e`` 会把同一个
    文件每一轮都重拷一遍，而且是悄悄重拷——看起来「补齐 N 个」永远不为 0。
    真机上实测就是这样：连跑两次都报「补齐 14 个」。
    """
    _, runner, _ = _run(tmp_path)
    script = runner.commands_matching("for n in")[0]
    assert '[ -e "$W/$rel" ] || [ -L "$W/$rel" ]' in script, script


def test_dangling_source_links_are_not_copied(tmp_path: Path) -> None:
    """源本身是断链的一律跳过，并单独计数上报。

    主仓库 ``libnss-tacplus``/``pam_tacplus-1.3.8``/``kea`` 的 ``config/`` 下
    11 个链接指向 ``/opt/host/share/automake-1.15/*``（buildroot 镜像的路径），
    debian 镜像里没有 ``/opt/host``。原样复制过去，worktree 里就多一个同样
    打不开的文件，``configure`` 只会说「找不到 install-sh」。
    """
    out = (
        "@@AUXDEAD@@ rootfs/package/kea/config/install-sh -> /opt/host/share/automake-1.15/install-sh\n"
        "@@AUX@@ install-sh\n"
        "@@DONE@@\n"
    )
    result, _, _ = _run(tmp_path, aux_out=out)
    assert result.ok, result.summary
    assert result.outputs["build_aux"] == ["install-sh"]
    assert "跳过 1 个源断链" in result.summary
    assert "/opt/host/share/automake-1.15/install-sh" in result.summary


def test_mirror_script_skips_dead_sources(tmp_path: Path) -> None:
    """脚本里必须有断链判据，不能只靠 Python 侧过滤回显。"""
    _, runner, _ = _run(tmp_path)
    script = runner.commands_matching("for n in")[0]
    assert '[ -L "$f" ] && [ ! -e "$f" ]' in script, script
    assert "@@AUXDEAD@@" in script, script


def test_build_submodule_and_other_worktrees_are_skipped(tmp_path: Path) -> None:
    """``build/``（4~5 GB 产物）、``linux/``（子模块）、``.worktrees/``（别的 run）不当模板。"""
    _, runner, _ = _run(tmp_path)
    script = runner.commands_matching("for n in")[0]
    assert "build/*|linux/*|.worktrees/*" in script, script


def test_mirror_reads_the_main_repo_and_writes_the_worktree(tmp_path: Path) -> None:
    """源与目标是两个不同的目录；搞反了就是把 worktree 的东西写回主仓库。"""
    _, runner, repo = _run(tmp_path)
    script = runner.commands_matching("for n in")[0]
    assert f"R={shlex.quote(repo)}" in script, script
    assert f"W={shlex.quote(repo)}/.worktrees/bugfix-run1" in script or (
        "W=" in script and ".worktrees/bugfix-run1" in script
    )


def test_all_eight_aux_names_are_covered(tmp_path: Path) -> None:
    """漏一个名字就等于某条 configure 路径仍然会炸。"""
    _, runner, _ = _run(tmp_path)
    script = runner.commands_matching("for n in")[0]
    for name in (
        "install-sh",
        "missing",
        "compile",
        "depcomp",
        "config.guess",
        "config.sub",
        "ltmain.sh",
        "ar-lib",
    ):
        assert name in script, f"脚本里没有 {name}"


def test_mirror_failure_is_reported_not_raised(tmp_path: Path) -> None:
    """镜像失败只上报，不能让 prepare_repo 直接判失败（有些仓库压根不需要）。"""
    result, _, _ = _run(tmp_path, aux_rc=1, aux_out="")
    assert result.ok, result.summary
    assert result.outputs["build_aux_ok"] is False
    assert result.outputs["build_aux"] == []
    assert "镜像失败" in result.outputs["build_aux_note"]


def test_nothing_copied_still_succeeds(tmp_path: Path) -> None:
    """全都已就绪时不该报错，也不该往 summary 里塞噪音。"""
    result, _, _ = _run(tmp_path, aux_out="@@DONE@@\n")
    assert result.ok
    assert result.outputs["build_aux"] == []
    assert result.outputs["build_aux_ok"] is True
    assert "autotools 辅助脚本" not in result.summary
