"""``build.run`` 清理源码树里的悬空 autotools 软链（ISSUE-WORKTREE-SYMLINK-1）。

背景：在 buildroot 镜像里跑过一次 ``autoreconf``，``libtoolize`` 会把
``/opt/host/share/aclocal/*.m4`` 链进 ``rootfs/package/kea/m4macros/``。这些
``*.m4`` 被 ``.gitignore`` 的 ``*.m4``/``m4/`` 覆盖 ⇒ ``git worktree add`` 不带
过来，却跟着源码树一直留着。换到 debian 镜像后 ``/opt/host`` 不存在，链接悬空，
``aclocal`` 报 ``file 'm4macros/lt~obsolete.m4' does not exist``，整个编译在
xorplus 阶段失败——那时已经跑了几分钟，报错里没有一个字提到镜像。

这里锁四件事：
  1. 只在编译前扫一次，且扫的是**指定的几个宏目录**，不是全仓；
  2. 判据是「断了 **且** 目标是绝对路径」，相对路径的断链不碰；
  3. 扫不到、扫失败都不中断编译（有些平台没这些目录）；
  4. ``xorp/m4`` 会被补建（它在 git 里是 untracked，worktree 里整个目录都没有）。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities.build import (
    BuildRunCapability,
    _clean_dangling_macro_links,
    _looks_like_dangling_macro,
)
from bugfix.contracts import CapabilityContext

STAMP = ".bugfix-platform"
MARK = "@@DANGLING@@"
WT = "/wt"


class _Runner:
    """按内容路由的假 runner；``links`` 决定扫描脚本回显哪些断链。"""

    def __init__(
        self,
        *,
        links: list[str] | None = None,
        scan_ok: bool = True,
        mkdir_ok: bool = True,
        build_ok: bool = True,
        build_tail: str = "",
    ) -> None:
        self.commands: list[str] = []
        self.links = links or []
        self.scan_ok = scan_ok
        self.mkdir_ok = mkdir_ok
        self.build_ok = build_ok
        self.build_tail = build_tail

    def run(self, command, *, timeout=None, workdir=None, env=None, check_ssh=False):
        self.commands.append(command)

        if "cat " in command and STAMP in command:
            return _res(command, 0, "")
        if "mkdir -p " in command and "@@CLEARED@@" in command:
            return _res(command, 0, "@@DONE@@\n")
        if "mkdir -p " in command and "xorp/m4" in command:
            return _res(command, 0 if self.mkdir_ok else 1, "@@DONE@@\n")
        if MARK in command:
            if not self.scan_ok:
                return _res(command, 1, "")
            out = "".join(f"{MARK} {path} -> /opt/host/share/aclocal/x.m4\n" for path in self.links)
            return _res(command, 0, out + "@@DONE@@\n")
        if "compgen -G" in command:
            return _res(command, 0, "")
        if command.startswith("./build.sh") or command.startswith("make"):
            if self.build_ok:
                return _res(command, 0, "build ok\n")
            return _res(command, 2, self.build_tail + "\n")
        return _res(command, 0, "")

    def commands_matching(self, needle: str) -> list[str]:
        return [c for c in self.commands if needle in c]


def _res(command: str, exit_code: int, stdout: str = ""):
    class _R:
        pass

    r = _R()
    r.command = command
    r.exit_code = exit_code
    r.stdout = stdout
    r.stderr = ""
    r.duration_ms = 1
    r.timed_out = False
    r.truncated = False
    r.ok = exit_code == 0
    r.combined = stdout
    r.tail = lambda n=3000: stdout[-n:]
    r.to_dict = lambda: {}
    return r


def _ctx(tmp_path) -> CapabilityContext:
    return CapabilityContext(
        run_id="run_symlink",
        node_run_id="nr_1",
        node_key="build",
        iteration=0,
        attempt=0,
        idempotency_key="k1",
        artifact_dir=tmp_path,
        workdir=str(tmp_path),
    )


def _params(**extra):
    p = {
        "command": "./build.sh s5860",
        "workdir": WT,
        "artifact_globs": ["build/*.bin"],
        "__runner__": None,
        "timeout_sec": 60,
        "platform_cache": "never",
    }
    p.update(extra)
    return p


# ------------------------------------------------------------------ 识别

def test_the_real_aclocal_error_is_recognised():
    """真机原始报错（节选）必须被认出来。"""
    text = (
        "aclocal: error: aclocal: file 'm4macros/lt~obsolete.m4' does not exist\n"
        "autoreconf: aclocal failed with exit status: 1\n"
        "ERROR: Failed in building XORPLUS\n"
    )
    assert _looks_like_dangling_macro(text) is True


def test_ordinary_errors_are_not_mistaken_for_dangling_macros():
    assert _looks_like_dangling_macro("gcc: error: foo.c: No such file\n") is False
    # 只有一半特征：正常的 autoreconf 输出里也有 aclocal 字样
    assert _looks_like_dangling_macro("aclocal: installing 'm4/libtool.m4'\n") is False
    assert _looks_like_dangling_macro("rm: cannot remove: does not exist\n") is False
    # autoreconf 失败但没说是「文件不存在」——可能是别的宏问题，不能一口咬定是断链
    assert (
        _looks_like_dangling_macro("autoreconf: aclocal failed with exit status: 1\n")
        is False
    )


# ------------------------------------------------------------------ 扫描

def _clean(tmp_path, runner):
    return _clean_dangling_macro_links(_ctx(tmp_path), runner, WT, timeout=60)


def test_dangling_links_are_reported_and_removed(tmp_path):
    """清单里带上链接目标：``-> /opt/host/...`` 才是「来自别的镜像」的直接证据。"""
    path = f"{WT}/rootfs/package/kea/m4macros/lt~obsolete.m4"
    runner = _Runner(links=[path])
    info = _clean(tmp_path, runner)

    assert info["symlink_cleaned"] == [f"{path} -> /opt/host/share/aclocal/x.m4"]
    assert "1 个悬空软链" in info["symlink_note"]


def test_scan_is_limited_to_the_macro_directories(tmp_path):
    """只扫 m4macros/m4 与 xorp/m4，不做全仓 find。

    本 worktree 上 ``find -xtype l`` 有 46512 条，绝大多数是
    ``pica/etc/.../data-models/*.yang`` 这类正常模板链，全删会砸掉别的东西。
    """
    runner = _Runner()
    _clean(tmp_path, runner)
    script = runner.commands_matching(MARK)[0]

    assert "rootfs/package/*/m4macros" in script
    assert "rootfs/package/*/m4" in script
    assert f"{WT}/xorp/m4" in script
    assert "data-models" not in script
    assert "find " not in script


def test_relative_broken_links_are_left_alone(tmp_path):
    """判据是「断了且目标是绝对路径」——相对路径断开说明 checkout 不完整。"""
    runner = _Runner()
    _clean(tmp_path, runner)
    script = runner.commands_matching(MARK)[0]

    assert '[ -L "$f" ]' in script
    assert '[ -e "$f" ] && continue' in script
    # 只有 /* 开头的目标才删
    assert "case \"$tgt\" in" in script
    assert '/*) rm -f "$f"' in script


def test_nothing_found_leaves_the_note_empty(tmp_path):
    runner = _Runner(links=[])
    info = _clean(tmp_path, runner)

    assert info["symlink_cleaned"] == []
    assert info["symlink_note"] == ""


def test_scan_failure_does_not_abort_the_build(tmp_path):
    """没有这些目录的平台不该因为一次探测失败就编不下去。"""
    runner = _Runner(scan_ok=False)
    info = _clean(tmp_path, runner)

    assert info["symlink_cleaned"] == []
    assert info["symlink_note"] == ""


def test_xorp_m4_directory_is_ensured(tmp_path):
    """``xorp/m4`` 在 git 里是 untracked，worktree 里整个目录都不存在。"""
    runner = _Runner()
    _clean(tmp_path, runner)

    ensure = [c for c in runner.commands_matching("xorp/m4") if c.startswith("mkdir -p ")]
    assert len(ensure) == 1


def test_missing_workdir_runs_nothing(tmp_path):
    info = _clean_dangling_macro_links(_ctx(tmp_path), _Runner(), "", timeout=60)
    assert info["symlink_cleaned"] == []


# ------------------------------------------------------------------ 接线

def test_build_runs_the_scan_before_the_command(tmp_path):
    runner = _Runner()
    BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    cmds = runner.commands
    scan_at = next(i for i, c in enumerate(cmds) if MARK in c)
    build_at = next(i for i, c in enumerate(cmds) if c.startswith("./build.sh"))
    assert scan_at < build_at


def test_outputs_carry_the_cleanup_result(tmp_path):
    runner = _Runner(links=[f"{WT}/xorp/m4/libtool.m4"])
    result = BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.ok is True
    assert result.outputs["symlink_cleaned"] == [
        f"{WT}/xorp/m4/libtool.m4 -> /opt/host/share/aclocal/x.m4"
    ]
    assert result.outputs["symlink_note"] == "清理 1 个悬空软链"


def test_dangling_macro_failure_gets_its_own_code(tmp_path):
    """编译期才炸的（扫描没覆盖到）要指到断链上，且不自动重试。"""
    tail = (
        "aclocal: error: aclocal: file 'm4macros/lt~obsolete.m4' does not exist\n"
        "autoreconf: aclocal failed with exit status: 1\n"
    )
    runner = _Runner(build_ok=False, build_tail=tail)
    result = BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.ok is False
    assert result.error.code == "BUILD_DANGLING_MACROS"
    assert result.error.retryable is False
    assert "悬空软链" in result.error.message


def test_plain_failure_keeps_the_generic_code(tmp_path):
    runner = _Runner(build_ok=False, build_tail="gcc: error: boom\n")
    result = BuildRunCapability().run(_ctx(tmp_path), _params(__runner__=runner))

    assert result.error.code == "BUILD_FAILED"
