"""端到端集成测试：真实定义 + 真实能力 + 真实引擎 + 真实门禁。

本文件的被测对象是**生产配置**，不是自造的测试夹具：

* ``definitions/bug_fix.yaml`` —— 13 节点的真实工作流定义；
* ``bugfix/capabilities/*``   —— 真实能力实现（build/deploy/test/repro/report…）；
* ``bugfix/engine/*``         —— 真实引擎（循环、门禁、状态机）；
* ``bugfix/runtime.Runtime``  —— 对外公开 API。

唯一被替换的是「shell 执行通道」。为什么必须替换：

    本机 Python 的 ``subprocess`` 调 Windows 侧 ``bash.exe``（MSYS winuxcmd）时，
    ``bash -lc "<多语句脚本>"`` 的 argv 路径会失真——变量赋值、命令替换、
    for 循环变量、glob 展开全部失效。而 ``bugfix/capabilities/_exec.py`` 的
    ``ShellRunner`` local 分支正是 ``["bash", "-lc", f"set -o pipefail; {command}"]``。
    若不替换，测试会去真跑 bash / 真连 ssh / 真碰交换机。

替换点是 ``bugfix/engine/engine.py:471`` —— ``_run_capability`` 里的**函数内延迟
导入** ``from ..capabilities._exec import ShellRunner``，随后
``params.setdefault("__runner__", ShellRunner(...))``。因此
``monkeypatch.setattr(bugfix.capabilities._exec, "ShellRunner", FakeShell)``
能让**所有**能力节点统一走假通道，且不需要改动任何生产代码。

设计约束（见 ``Bug_Fix工作流_V1.1_设计补全.md`` §11 验收点）：

* 完全离线、可重复、无 ``time.sleep``；
* ``Runtime`` 每次操作都新建 ``Engine``，``sleep_fn`` 不可注入，所以用例只走
  **不可重试**的失败路径（deploy ``retryable=False``；test.run 恒 ``ok=True``
  但 verdict 非 pass），绝不制造 build 失败（``BUILD_FAILED`` 是 retryable=True，
  会真睡 ``backoff_sec[0]=5`` 秒）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

import bugfix.capabilities  # noqa: F401  —— 导入即注册全部能力（否则 RegistryError）
import bugfix.capabilities._exec as exec_mod
from bugfix.capabilities._exec import ExecResult
from bugfix.db.store import Store
from bugfix.engine.loader import load_workflow_def
from bugfix.runtime import Runtime

# --------------------------------------------------------------------------
# 固定输入
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFINITIONS_DIR = REPO_ROOT / "definitions"
DEFINITION_PATH = DEFINITIONS_DIR / "bug_fix.yaml"

SHA_A = "a" * 40          # 主仓库 base_commit
SHA_B = "b" * 40          # worktree HEAD
SHA_C = "c" * 64          # 构建产物 sha256
SHA_D = "d" * 40          # git.commit 提交后的 HEAD

BUG: dict[str, Any] = {
    "bug_id": "B-22012",
    "title": "STP 端口不收 BPDU",
    "component": "STP",
    "version": "4.5.1",
    "device": "dut2",
    "description": "端口 role 一直 Designated，收不到 BPDU",
    "repo": "/repo/bugfix-demo",
    "base_ref": "HEAD",
    "build_command": "make -j8",
    # schema 里 build_artifact_globs 是 array（capabilities/build.py 的
    # _as_glob_list 两种都收，但 inputs_schema 才是对外契约，以 schema 为准）。
    "build_artifact_globs": ["*.bin"],
    "deploy_method": "tftp",
    "device_host": "192.0.2.11",
    "deploy_verify_cmd": "show version",
    "expect_version": "4.5.1",
    "verify_suite": "pytest tests/ -q",
    "regression_suite": "smoke",
}

#: 生产定义里的 18 个节点，顺序必须与此完全一致（防止定义被误改）。
EXPECTED_ORDER = [
    "intake",
    "resolve_device",
    "prepare_repo",
    "analyze",
    "reproduce",
    "plan_fix",
    "apply_fix",
    "collect_diff",
    "build_params",
    "build",
    "deploy",
    "capture_initial_config",
    "verify_fix",
    "regression",
    "commit",
    "report",
    "summary",
    "handoff",
]

# ---- agent 结果：必须通过 schemas/*.json 的校验，否则引擎抛 EngineError ----

ANALYZE_ROUND0: dict[str, Any] = {
    "root_cause": "stp/port.c 的 BPDU 接收判断把 Designated 端口提前短路，BPDU 被丢弃",
    "confidence": 0.8,
    "needs_repro": True,
    "repro_steps": ["show interface brief"],
    "expected_behavior": "端口进入 Forwarding",
}

ANALYZE_ROUND1: dict[str, Any] = {
    "root_cause": "确认：stp/port.c:412 在 role==Designated 时直接 return，未处理 BPDU",
    "confidence": 0.95,
    "needs_repro": False,
    "expected_behavior": "端口进入 Forwarding",
}

PLAN_FIX: dict[str, Any] = {
    "changes": [{"file": "stp/port.c", "intent": "修正 BPDU 接收判断"}],
    "rationale": "Designated 端口同样必须参与 BPDU 接收，去掉提前返回。",
    "side_effects": [
        {
            "behavior": "stp/port.c:430 的端口角色迁移也复用同一 BPDU 接收判断",
            "impact": "low",
            "reason": "角色迁移调用的是处理后路径，不受这次提前返回调整影响",
            "check": "回归用例 test_stp_role_change 覆盖",
        }
    ],
}

APPLY_FIX: dict[str, Any] = {
    "applied": True,
    "files_changed": [{"path": "stp/port.c"}],
    "diff_summary": "移除 role==Designated 时的提前 return。",
}

#: (node_key, iteration) -> agent 应当提交的结果
AGENT_RESULTS: dict[tuple[str, int], dict[str, Any]] = {
    ("analyze", 0): ANALYZE_ROUND0,
    ("analyze", 1): ANALYZE_ROUND1,
    ("plan_fix", 0): PLAN_FIX,
    ("apply_fix", 0): APPLY_FIX,
}


# --------------------------------------------------------------------------
# FakeShell：按命令文本路由的假执行通道
# --------------------------------------------------------------------------


class ShellHarness:
    """暴露给用例的句柄：可即时调整路由返回，并记录全部命令。"""

    def __init__(self, state: dict[str, list], config: dict[str, Any]) -> None:
        self.state = state
        self.config = config

    @property
    def calls(self) -> list[tuple[str, str | None]]:
        return self.state["calls"]

    @property
    def unmatched(self) -> list[str]:
        return self.state["unmatched"]

    def commands(self) -> list[str]:
        return [cmd for cmd, _workdir in self.state["calls"]]

    def assert_no_unmatched(self) -> None:
        assert self.state["unmatched"] == [], (
            f"有 {len(self.state['unmatched'])} 条命令没被 FakeShell 路由匹配："
            f"{self.state['unmatched']}"
        )


def _make_fake_shell(state: dict[str, list], config: dict[str, Any]) -> type:
    """按真实代码发出的命令构造路由表（顺序判定，先命中先返回）。"""

    class FakeShell:
        def __init__(self, target: Any = None, default_timeout: int = 1800) -> None:
            self.target = target
            self.default_timeout = default_timeout

        def run(
            self,
            command: str,
            *,
            timeout: int | None = None,
            workdir: str | None = None,
            env: dict[str, str] | None = None,
            check_ssh: bool = True,
        ) -> ExecResult:
            text = str(command)
            state["calls"].append((text, workdir))

            def res(exit_code: int = 0, stdout: str = "", stderr: str = "") -> ExecResult:
                return ExecResult(
                    command=text,
                    exit_code=exit_code,
                    stdout=stdout,
                    stderr=stderr,
                    duration_ms=1,
                )

            # --- 1. git.prepare_workspace（bugfix/capabilities/git.py）
            if "--git-dir" in text:
                return res(0, "")
            if "worktree list" in text:
                return res(0, "")
            if "worktree add" in text:
                return res(0, "")
            # git.prepare_workspace 建完 worktree 会查子模块并初始化
            # （ISSUE-WORKTREE-SUBMODULE-1）。假仓库没有子模块，回空列表即可。
            if "submodule status" in text:
                return res(0, "")
            if "submodule update" in text:
                return res(0, "")
            # build.run 会在编译前读/写平台戳，换平台时清跨平台缓存
            # （ISSUE-BUILD-STALE-CACHE-1）。假仓库没有历史戳，回空即可。
            if ".bugfix-platform" in text:
                return res(0, "")
            # build.run 编译前会清源码树里断掉的 autotools 宏软链
            # （ISSUE-WORKTREE-SYMLINK-1）。假仓库没有这类链接，回空即可。
            if "@@DANGLING@@" in text:
                return res(0, "")
            if "mkdir -p" in text and "xorp/m4" in text:
                return res(0, "")
            # prepare_repo 把主仓库里 untracked 的 autotools 辅助脚本补进
            # worktree（ISSUE-WORKTREE-AUX-1）。假仓库没有主/从之分，回空即可。
            if "@@AUX@@" in text and "@@DONE@@" in text:
                return res(0, "@@DONE@@\n")
            if "status --porcelain" in text:
                return res(0, "")
            # git.commit（commit 节点）：先把「当前分支」答出来——假仓库里
            # 不能是 HEAD，否则被判 DETACHED_HEAD 直接拒绝提交。
            if "abbrev-ref HEAD" in text:
                return res(0, "bugfix-21422\n")
            # status 里给一条已跟踪文件的改动，让 commit 走「真的提交」分支；
            # 回空会落进 allow_empty 的跳过路径，等于没验提交链路。
            if "status --porcelain" in text:
                return res(0, " M stp/port.c\n")
            # _generated_from_template 探测模板原件；假仓库里没有 ⇒ 非零退出，
            # 表示「这不是从模板生成的」，正是我们想要的。
            if "ls-files --error-unmatch" in text:
                return res(1, "", "error: pathspec did not match")
            # git diff --check：没有冲突标记
            if "diff --check" in text:
                return res(0, "")
            if "rev-parse --show-toplevel" in text:
                return res(0, f"{config['repo_top']}\n")
            if " add -A -- " in text:
                return res(0, "")
            if "commit -F" in text:
                return res(0, "[bugfix-21422 abc1234] Fix bug#21422,修正 BPDU 接收\n")
            if text.strip().endswith("rev-parse HEAD"):
                return res(0, SHA_D + "\n")
            if "^{commit}" in text:
                sha = SHA_B if ".worktrees" in text else SHA_A
                return res(0, sha + "\n")
            if "test -d" in text:
                # _dir_exists 用 .endswith("yes") 判断；回 no 走「新建 worktree」分支
                return res(0, "no\n")
            if "merge-base --is-ancestor" in text:
                return res(0, "")

            # --- 1b. git.diff（collect_diff 节点）：三条命令，注意 --numstat/--stat
            #        必须先于裸 diff 判断，否则会被裸 diff 抢先命中。
            if "diff --numstat" in text:
                return res(0, "2\t1\tstp/port.c\n")
            if "diff --stat" in text:
                return res(
                    0,
                    " stp/port.c | 3 ++-\n 1 file changed, 2 insertions(+), 1 deletion(-)\n",
                )
            if " diff " in text:
                return res(
                    0,
                    "diff --git a/stp/port.c b/stp/port.c\n"
                    "--- a/stp/port.c\n"
                    "+++ b/stp/port.c\n"
                    "@@ -410,6 +410,7 @@\n"
                    "     if (role == STP_ROLE_DESIGNATED) {\n"
                    "-        return;\n"
                    "+        /* BPDU 必须继续处理 */\n"
                    "     }\n",
                )

            # --- 2. repro.run（步骤来自 analyze 的 repro_steps）
            if "show interface brief" in text:
                return res(0, "SW1# show interface brief\nEth1  Designated  Forwarding\n")

            # --- 3. build.run：先看有没有别人在编，再跑构建命令，最后收集产物
            # 占用探测（ISSUE-ORPHAN-EXEC-1）在起编译之前跑。假环境没有进程，
            # 回空即「这棵树没人用」。
            if "ps -eo" in text:
                return res(0, "")
            if "compgen -G" in text:
                # mtime 取「刚刚」：产物比任务开始还旧会被判
                # BUILD_ARTIFACT_STALE（旧镜像刷上去就是旧固件）。
                fresh = str(int(time.time()))
                return res(0, f"@@ART@@out.bin\t8\t{SHA_C}\t{fresh}\n")
            # 后台任务（bugfix/capabilities/_bgjob.py）：提交、回探、读日志。
            # 回探一律答「已完成 exit=0」——这里验的是引擎的状态流转，不是
            # 目标机上的真实时序（真时序在 test_build_background_job 里）。
            if "bugfix-logs" in text and "mkdir -p" in text:
                return res(0, "/home/bugfix/bugfix-logs\n")
            if "__bugfix_job_started__" in text or "setsid nohup" in text:
                return res(0, "__bugfix_job_started__\n")
            if "__bugfix_job_done__" in text:
                return res(0, "__bugfix_job_done__\n0\n")
            if "tail -c" in text:
                return res(0, "build ok\n")
            if "make" in text:
                return res(0, "build ok\n")

            # --- 4. deploy.run：tftp 上传 + verify_cmd 回读版本
            if "curl " in text:
                return res(0, "")
            if "show version" in text:
                return res(0, "PICOS version 4.5.1\n")
            # capture_initial_config：部署后抓设备基线（只读，configure 空跑后 exit discard）
            if "display set" in text:
                return res(
                    0,
                    "admin@SW1> show | display set\n"
                    "set system hostname SW1\n"
                    "set interface gigabit-ethernet te-1/1/1.1\n",
                )

            # --- 5. test.run：suite 分别为 pytest 与 smoke
            if "smoke" in text:
                return res(0, config["regression_stdout"])
            if "pytest tests/ -q" in text:
                return res(config["verify_exit"], config["verify_stdout"])

            # 未命中的命令返回明显失败，便于一眼看出漏匹配
            state["unmatched"].append(text)
            return res(127, "", f"UNMATCHED: {text}")

    return FakeShell


@pytest.fixture
def shell(monkeypatch: pytest.MonkeyPatch) -> Any:
    """把引擎注入的执行通道换成 FakeShell（所有能力节点统一生效）。"""
    state: dict[str, list] = {"calls": [], "unmatched": []}
    config: dict[str, Any] = {
        "verify_stdout": "1 passed in 0.01s\n",
        "verify_exit": 0,
        "regression_stdout": "3 passed in 0.02s\n",
        # git.commit 需要知道仓库顶层（写提交信息临时文件的位置）
        "repo_top": "/repo/bugfix-demo",
    }
    fake = _make_fake_shell(state, config)
    monkeypatch.setattr(exec_mod, "ShellRunner", fake)
    harness = ShellHarness(state, config)
    yield harness
    harness.assert_no_unmatched()


# --------------------------------------------------------------------------
# 驱动辅助
# --------------------------------------------------------------------------


def _new_runtime(tmp_path: Path) -> Runtime:
    """每个用例独立 db + artifact_root，互不干扰。"""
    return Runtime(
        tmp_path / "bugfix.sqlite3",
        DEFINITIONS_DIR,
        tmp_path / "artifacts",
        # 显式不要本地覆盖：仓库里的定义只有占位符，用例不该随着开发机的
        # targets.local.yaml 改变行为（那份文件里有真实内网地址）。
        targets_overlay={},
    )


def _run_loop(
    rt: Runtime,
    run_id: str,
    agent_results: dict[tuple[str, int], dict[str, Any]],
    outcome: Any,
    *,
    stop_at: tuple[str, ...] = ("WAITING_FOR_REVIEW", "WAITING_FOR_HUMAN", "FAILED", "CANCELLED"),
    max_steps: int = 80,
) -> Any:
    """推进到指定状态：WAITING_FOR_AGENT 就领任务+交结果，其余状态继续推进。"""
    for _ in range(max_steps):
        status = outcome.status
        if status in stop_at:
            return outcome
        if status == "WAITING_FOR_AGENT":
            task = rt.claim_agent_task("w1", run_id=run_id)
            assert task is not None, f"状态 WAITING_FOR_AGENT 但领不到任务: {outcome}"
            key = (task["node_key"], int(task["iteration"]))
            assert key in agent_results, (
                f"没有为 agent 任务 {key} 准备结果；已准备: {sorted(agent_results)}"
            )
            outcome = rt.submit_agent_result(
                task["task_id"], task["claim_token"], agent_results[key]
            )
            continue
        if status == "RUNNING":
            outcome = rt.advance_run(run_id)
            continue
        if status == "WAITING_FOR_EXTERNAL":
            # 后台节点（真定义里 build 就是）跑在目标机上，靠回探收结果。
            outcome = rt.poll_external_run(run_id)
            continue
        if status == "PAUSED":
            outcome = rt.resume_run(run_id)
            continue
        raise AssertionError(f"未处理的 run 状态: {status!r}（outcome={outcome}）")
    raise AssertionError(f"推进 {max_steps} 步仍未停下，最后状态 {outcome}")


def _drive(
    rt: Runtime,
    run_id: str,
    agent_results: dict[tuple[str, int], dict[str, Any]],
    *,
    stop_at: tuple[str, ...] = ("WAITING_FOR_REVIEW", "WAITING_FOR_HUMAN", "FAILED", "CANCELLED"),
) -> Any:
    return _run_loop(rt, run_id, agent_results, rt.start_run(run_id), stop_at=stop_at)


def _node_runs(detail: dict[str, Any], key: str, iteration: int | None = None) -> list[dict]:
    """取某节点的 node_run，按 (iteration, attempt) 排序。

    不依赖 ``Store.list_node_runs`` 的 SQL 排序：它按 ``started_at IS NULL,
    started_at`` 排，而 SKIPPED 的 node_run 从未 start（started_at 为 NULL），
    位置由 SQLite 对 NULL 的处理细节决定。用例需要的是「第几轮第几次」，
    所以自己按 (iteration, attempt) 定序。
    """
    rows = [
        r
        for r in detail["node_runs"]
        if r["node_key"] == key and (iteration is None or r["iteration"] == iteration)
    ]
    return sorted(rows, key=lambda r: (int(r["iteration"]), int(r["attempt"])))


def _device_locks(rt: Runtime) -> list[str]:
    """当前仍被占用的设备（设计 §1.8 的悲观锁表）。"""
    with rt.store.read() as cur:
        cur.execute("SELECT device_id FROM device_lock ORDER BY device_id")
        return [r["device_id"] for r in cur.fetchall()]


class DeviceSpy:
    """记录 store 层设备锁的全部调用（证明「确实加过锁」，而不只是「锁表最后是空的」）。

    只看 `device_lock` 表的终态是不够的：引擎压根没接过锁时表也是空的，
    两种情形在终态上完全一样。必须同时断言 acquire / release 都发生过。
    """

    def __init__(self) -> None:
        self.acquires: list[tuple[str, str, str, int]] = []
        self.renews: list[tuple[str, str, int]] = []
        self.releases: list[tuple[str, str]] = []

    @property
    def acquired_devices(self) -> list[str]:
        return [device for device, _run, _nr, _ttl in self.acquires]

    def acquire_events(self) -> list[str]:
        """按发生顺序返回 'acquire:SW1' / 'release:SW1'，用于断言交叠关系。"""
        events: list[tuple[int, str]] = []
        for i, (device, _r, _n, _t) in enumerate(self.acquires):
            events.append((i * 2, f"acquire:{device}"))
        for i, (device, _r) in enumerate(self.releases):
            events.append((i * 2 + 1, f"release:{device}"))
        return [name for _order, name in sorted(events)]


@pytest.fixture
def device_spy(monkeypatch: pytest.MonkeyPatch) -> DeviceSpy:
    """包住 Store 的三个设备锁方法，记录调用参数（不改变行为）。"""
    spy = DeviceSpy()
    orig_acquire = Store.acquire_device
    orig_renew = Store.renew_device
    orig_release = Store.release_device

    def acquire(self, device_id, run_id, node_run_id, ttl_sec):  # type: ignore[no-untyped-def]
        spy.acquires.append((device_id, run_id, node_run_id, int(ttl_sec)))
        return orig_acquire(self, device_id, run_id, node_run_id, ttl_sec)

    def renew(self, device_id, run_id, ttl_sec):  # type: ignore[no-untyped-def]
        spy.renews.append((device_id, run_id, int(ttl_sec)))
        return orig_renew(self, device_id, run_id, ttl_sec)

    def release(self, device_id, run_id):  # type: ignore[no-untyped-def]
        spy.releases.append((device_id, run_id))
        return orig_release(self, device_id, run_id)

    monkeypatch.setattr(Store, "acquire_device", acquire)
    monkeypatch.setattr(Store, "renew_device", renew)
    monkeypatch.setattr(Store, "release_device", release)
    return spy


def _assert_node_status(detail: dict[str, Any], key: str, expected: str) -> None:
    rows = _node_runs(detail, key)
    assert rows, (
        f"缺少节点 {key!r} 的 node_run；实际节点: "
        f"{sorted({r['node_key'] for r in detail['node_runs']})}"
    )
    assert rows[-1]["status"] == expected, (
        f"节点 {key!r} 最后一次 node_run 状态期望 {expected}，实际 "
        f"{rows[-1]['status']}（iteration={rows[-1]['iteration']}）"
    )


# --------------------------------------------------------------------------
# 用例 1：happy path —— 13 节点全走，含 1 轮复现循环
# 覆盖验收点：完整流程可达 WAITING_FOR_REVIEW / 循环轮次 / 产物贯通 / 报告落盘
# --------------------------------------------------------------------------


def test_full_workflow_reaches_waiting_for_review(
    tmp_path: Path, shell: ShellHarness, device_spy: DeviceSpy
) -> None:
    rt = _new_runtime(tmp_path)
    try:
        run_id = rt.create_run(dict(BUG))["id"]
        outcome = _drive(rt, run_id, AGENT_RESULTS)

        assert outcome.status == "WAITING_FOR_REVIEW", (
            f"期望 WAITING_FOR_REVIEW，实际 {outcome.status}（stopped_at={outcome.stopped_at}, "
            f"reason={outcome.reason}）"
        )

        detail = rt.get_run(run_id)
        assert detail is not None, f"run {run_id} 不存在"
        assert detail["status"] == "WAITING_FOR_REVIEW", detail["status"]
        assert detail["current_node"] == "handoff", detail["current_node"]
        assert rt.pending_human(run_id) == [], (
            f"happy path 不该有待人工动作，实际 {rt.pending_human(run_id)}"
        )

        # 1 轮复现循环：round 0 要求复现 → reproduce → round 1 收敛
        round_no = (detail["loop_state"].get("analysis_repro") or {}).get("round")
        assert round_no == 1, f"analysis_repro.round 期望 1，实际 {round_no}（{detail['loop_state']}）"

        # analyze 两轮都成功；reproduce 第 0 轮真跑、第 1 轮被 when 跳过
        analyze_rows = _node_runs(detail, "analyze")
        assert [r["status"] for r in analyze_rows] == ["SUCCEEDED", "SUCCEEDED"], [
            (r["iteration"], r["status"]) for r in analyze_rows
        ]
        repro_rows = _node_runs(detail, "reproduce")
        assert [(r["iteration"], r["status"]) for r in repro_rows] == [
            (0, "SUCCEEDED"),
            (1, "SKIPPED"),
        ], [(r["iteration"], r["status"]) for r in repro_rows]

        for key in (
            "intake",
            "prepare_repo",
            "plan_fix",
            "apply_fix",
            "collect_diff",
            "build",
            "deploy",
            "capture_initial_config",
            "verify_fix",
            "regression",
            "report",
            "summary",
            "handoff",
        ):
            _assert_node_status(detail, key, "SUCCEEDED")

        # 结尾必须报出改动所在的 worktree，人才知道去哪儿提交（用户要求）。
        handoff_output = _node_runs(detail, "handoff")[-1]["output"] or {}
        prep_output = _node_runs(detail, "prepare_repo")[-1]["output"] or {}
        assert handoff_output.get("workspace") == prep_output.get("workspace"), handoff_output
        assert handoff_output.get("branch") == prep_output.get("branch"), handoff_output
        assert handoff_output.get("ready_to_commit") is True, handoff_output
        assert handoff_output.get("patch_sha256"), handoff_output

        # 总结报告必须每轮都出，且落在 artifacts 里
        summary_output = _node_runs(detail, "summary")[-1]["output"] or {}
        assert summary_output.get("markdown_bytes", 0) > 0, summary_output
        assert summary_output.get("suggested_path", "").startswith("bug-reports/"), summary_output

        # Git 实算的改动必须真的进了报告（V1 §11-7：Diff 由 Git 算，不靠 Agent 自述）。
        # 历史缺口：git.diff 能力实现完整却从未被定义引用，报告 §6 只有 Agent 自述。
        diff_rows = _node_runs(detail, "collect_diff")
        diff_output = diff_rows[-1]["output"] or {}
        assert diff_output.get("files_changed") == 1, diff_output.get("files_changed")
        assert diff_output.get("insertions") == 2, diff_output.get("insertions")
        assert diff_output.get("deletions") == 1, diff_output.get("deletions")
        assert diff_output.get("empty") is False, diff_output.get("empty")
        assert diff_output.get("since") == SHA_A, diff_output.get("since")

        # 产物贯通回归：build 的产物必须真被 deploy 用上。
        # 历史缺陷：产物收集脚本因 glob 引号写法错误返回空清单，deploy 报 MISSING_ARTIFACT。
        build_rows = _node_runs(detail, "build")
        build_output = build_rows[-1]["output"] or {}
        artifacts = build_output.get("artifacts") or []
        assert len(artifacts) == 1, f"build 产物数量期望 1，实际 {artifacts}"
        assert artifacts[0]["path"] == "out.bin", artifacts[0]
        assert artifacts[0]["sha256"] == SHA_C, artifacts[0]

        deploy_rows = _node_runs(detail, "deploy")
        deploy_output = deploy_rows[-1]["output"] or {}
        deploy_command = str(deploy_output.get("deploy_command") or "")
        assert "out.bin" in deploy_command, (
            f"deploy 命令里必须出现 build 产物 out.bin，实际 {deploy_command!r}"
        )
        assert deploy_output.get("status") == "success", deploy_output.get("status")

        # 报告 markdown 证据真实存在，且内容带 bug_id
        all_artifacts = detail["artifacts"]
        assert all_artifacts, "整条流程没有产出任何 artifact"
        report_rows = [a for a in all_artifacts if a["name"] == "bug_fix_report.md"]
        assert report_rows, f"没有 bug_fix_report.md，实际产物: {[a['name'] for a in all_artifacts]}"
        report_path = rt.artifact_root / report_rows[0]["rel_path"]
        assert report_path.is_file(), f"报告文件不存在: {report_path}"
        markdown = report_path.read_text(encoding="utf-8")
        assert "B-22012" in markdown, f"报告正文未包含 B-22012，前 200 字: {markdown[:200]!r}"
        # 报告 §6 必须来自 Git 实算（stat 与 patch 引用），而不是只写 Agent 自述
        assert "Git 实算" in markdown, (
            f"报告 §6 未标注数据来自 Git 实算，摘要: {markdown[:400]!r}"
        )
        assert "stp/port.c | 3 ++-" in markdown, (
            "报告 §6 未包含 git diff --stat 的实际输出"
        )
        assert diff_output["patch_artifact"] in markdown, (
            f"报告未引用补丁证据 {diff_output['patch_artifact']}"
        )

        # 初始配置（用户 m01529 第 9 条）：部署后、自测前必须抓一次设备基线，
        # 且两份报告都要能看到。以前没有任何节点接 switch.picos，报告只能从
        # 自测过程反推现场。
        initial_rows = _node_runs(detail, "capture_initial_config")
        assert [r["status"] for r in initial_rows] == ["SUCCEEDED"], [
            (r["iteration"], r["status"]) for r in initial_rows
        ]
        initial_output = initial_rows[-1]["output"] or {}
        observed = str(initial_output.get("observed") or "")
        assert "set system hostname SW1" in observed, (
            f"初始配置未抓到设备回显，实际 {observed!r}"
        )
        assert "### 7.1 初始配置" in markdown, (
            f"过程报告没有初始配置段，摘要: {markdown[-600:]!r}"
        )
        assert "set system hostname SW1" in markdown, (
            "过程报告的初始配置段没有内容"
        )
        summary_rows = _node_runs(detail, "summary")
        summary_path = rt.artifact_root / (
            (summary_rows[-1]["output"] or {}).get("markdown_artifact_id") or ""
        )
        summary_md = summary_path.read_text(encoding="utf-8")
        assert "### 初始配置" in summary_md, (
            f"修复总结没有初始配置段，摘要: {summary_md[-600:]!r}"
        )
        assert summary_md.index("### 初始配置") < summary_md.index("### 自测过程"), (
            "初始配置必须排在自测过程之前"
        )
        assert "set system hostname SW1" in summary_md, (
            "修复总结的初始配置段没有内容"
        )

        # 设备锁（设计 §1.8）：reproduce/deploy/verify_fix/regression 都声明了
        # device=dut2，跑完必须一把不剩——漏释放会让后续 run 永久卡在 DEVICE_BUSY。
        assert _device_locks(rt) == [], f"跑完后仍有设备锁未释放: {_device_locks(rt)}"
        # 但「锁表是空的」本身不足以证明加过锁：引擎完全没接锁时表也是空的。
        # 所以要同时证明 acquire 真的发生过，且每个 acquire 都有配对的 release。
        assert device_spy.acquires, (
            "整条流程一次 acquire_device 都没发生 —— 设备锁没有接进引擎"
        )
        assert set(device_spy.acquired_devices) >= {"dut2"}, device_spy.acquired_devices
        # build 节点还声明了 resource_lock=build-dir（§4.4）：同一个 build/ 目录
        # 不能让两个 run 同时写。它和设备锁共用一张 lock 表，所以这里一定能看到
        # 一条 build-dir:... 的加锁；除此之外不该有别的锁 id 混进来。
        extra_locks = {d for d in device_spy.acquired_devices if d != "dut2"}
        assert all(d.startswith("build-dir:") for d in extra_locks), (
            f"出现了非预期的锁 id: {sorted(extra_locks)}"
        )
        assert any(d.startswith("build-dir:") for d in extra_locks), (
            "build 节点没有抢编译目录锁 —— resource_lock 没接进引擎"
        )
        assert len(device_spy.acquires) >= 4, (
            f"声明了 device 的节点至少有 reproduce/deploy/verify_fix/regression 四个，"
            f"实际只加了 {len(device_spy.acquires)} 次锁: {device_spy.acquires}"
        )
        assert len(device_spy.releases) == len(device_spy.acquires), (
            f"加锁 {len(device_spy.acquires)} 次但释放 {len(device_spy.releases)} 次"
            f"（{device_spy.acquires} / {device_spy.releases}）"
        )
        # 每次加锁的 run 都是本 run，node_run 各不相同（不同节点各自持有过）
        assert {run for _d, run, _n, _t in device_spy.acquires} == {run_id}, (
            device_spy.acquires
        )
        assert len({nr for _d, _r, nr, _t in device_spy.acquires}) == len(
            device_spy.acquires
        ), f"同一 node_run 重复加锁说明 finally 没释放: {device_spy.acquires}"
        # ttl 来自 defaults.device_lock_ttl_sec = 1800
        assert {ttl for _d, _r, _n, ttl in device_spy.acquires} == {1800}, (
            device_spy.acquires
        )

        shell.assert_no_unmatched()
    finally:
        rt.close()


# --------------------------------------------------------------------------
# 用例 2：verdict 为 undetermined 时必须停下等人工（验收点 #9）
# 覆盖：三值语义不能退化成两值 + skip 语义（reset 失败节点 + 从后继继续）
# --------------------------------------------------------------------------


def test_verify_verdict_undetermined_pauses_for_human(
    tmp_path: Path, shell: ShellHarness
) -> None:
    # 测试命令跑完、exit 0，但输出里没有任何测试结果 → verdict 只能是 undetermined
    shell.config["verify_stdout"] = ""
    shell.config["verify_exit"] = 0

    rt = _new_runtime(tmp_path)
    try:
        run_id = rt.create_run(dict(BUG))["id"]
        outcome = _drive(
            rt, run_id, AGENT_RESULTS,
            stop_at=("WAITING_FOR_HUMAN", "WAITING_FOR_REVIEW", "FAILED", "CANCELLED"),
        )

        assert outcome.status == "WAITING_FOR_HUMAN", (
            f"证据不足必须停人工，期望 WAITING_FOR_HUMAN，实际 {outcome.status}"
            f"（reason={outcome.reason}）"
        )
        detail = rt.get_run(run_id)
        assert detail["status"] == "WAITING_FOR_HUMAN", detail["status"]
        assert detail["status"] != "WAITING_FOR_REVIEW", (
            "verdict=undetermined 绝不能被当成通过进入待审查"
        )

        pending = rt.pending_human(run_id)
        assert pending, "状态是 WAITING_FOR_HUMAN，pending_human 不能为空"
        gate_actions = [a for a in pending if a["action"] == "gate_failed"]
        assert len(gate_actions) == 1, (
            f"期望恰好 1 条 gate_failed，实际动作: {[a['action'] for a in pending]}"
        )

        verify_rows = _node_runs(detail, "verify_fix")
        assert verify_rows, "verify_fix 没有 node_run"
        verify_row = verify_rows[-1]
        assert verify_row["id"] == gate_actions[0]["node_run_id"], (
            f"gate_failed 应指向 verify_fix 的 node_run，实际 {gate_actions[0]['node_run_id']} "
            f"vs {verify_row['id']}"
        )
        verify_output = verify_row["output"] or {}
        assert verify_output.get("verdict") == "undetermined", (
            f"verify_fix 的 verdict 期望 undetermined，实际 {verify_output.get('verdict')}"
        )
        assert verify_output.get("gate", {}).get("gate_key") == "fix_verification", (
            verify_output.get("gate")
        )
        # 被门禁拦下的节点必须保留能力层的诊断字段（ISSUE-ENGINE-3）：
        # 只留 verdict/gate 的话，人工无法区分「测试真失败」和「命令根本没跑成」，
        # 只能去翻 node.log 事件。这些字段来自 test.run 自己的 outputs。
        for key in ("reason", "suite", "total", "passed", "failed", "exit_code"):
            assert key in verify_output, (
                f"门禁失败后 verify_fix 的 output 丢了 {key!r}，实际键: "
                f"{sorted(verify_output)}"
            )
        assert verify_output["total"] == 0, verify_output["total"]
        assert verify_output["failed"] == 0, verify_output["failed"]
        # 文案来自 test.py 的 _decide：命令跑完了但解析不出用例 → undetermined
        assert "解析不出任何测试结果" in str(verify_output["reason"]), verify_output["reason"]
        # 门禁挂在 verify_fix 上，regression 还没跑
        assert _node_runs(detail, "regression") == [], (
            "门禁拦截后不应继续执行 regression"
        )

        # skip：reset 失败节点，从该节点之后继续
        outcome = rt.submit_human_action(
            run_id, "skip", reason="测试用例暂缺，先放行"
        )
        outcome = _run_loop(
            rt, run_id, AGENT_RESULTS, outcome,
            stop_at=("WAITING_FOR_REVIEW", "WAITING_FOR_HUMAN", "FAILED", "CANCELLED"),
        )
        assert outcome.status == "WAITING_FOR_REVIEW", (
            f"skip 之后流程应继续到 WAITING_FOR_REVIEW，实际 {outcome.status}"
            f"（reason={outcome.reason}）"
        )

        detail = rt.get_run(run_id)
        assert detail["status"] == "WAITING_FOR_REVIEW", detail["status"]
        assert detail["current_node"] == "handoff", detail["current_node"]
        # regression 被真的跑过，且通过
        _assert_node_status(detail, "regression", "SUCCEEDED")
        # 被 skip 的 verify_fix 记为 SKIPPED（不是 SUCCEEDED —— 它确实没通过）
        assert _node_runs(detail, "verify_fix")[-1]["status"] == "SKIPPED", (
            _node_runs(detail, "verify_fix")[-1]["status"]
        )
        assert rt.pending_human(run_id) == [], rt.pending_human(run_id)

        shell.assert_no_unmatched()
    finally:
        rt.close()


# --------------------------------------------------------------------------
# 用例 3：进程重启后状态不丢（验收点 #6）
# --------------------------------------------------------------------------


def test_state_survives_process_restart(tmp_path: Path, shell: ShellHarness) -> None:
    db_path = tmp_path / "bugfix.sqlite3"
    artifact_root = tmp_path / "artifacts"

    rt: Runtime | None = Runtime(db_path, DEFINITIONS_DIR, artifact_root, targets_overlay={})
    rt2: Runtime | None = None
    try:
        run_id = rt.create_run(dict(BUG))["id"]
        outcome = _drive(rt, run_id, AGENT_RESULTS, stop_at=("WAITING_FOR_AGENT",))
        assert outcome.status == "WAITING_FOR_AGENT", (
            f"期望停在 WAITING_FOR_AGENT，实际 {outcome.status}（reason={outcome.reason}）"
        )
        assert outcome.stopped_at == "analyze", outcome.stopped_at

        # 模拟进程重启：关掉旧 Runtime，用同一个 db / 定义目录 / artifact_root 新建
        rt.close()
        rt = None
        rt2 = Runtime(db_path, DEFINITIONS_DIR, artifact_root, targets_overlay={})

        detail = rt2.get_run(run_id)
        assert detail is not None, f"重启后 run {run_id} 丢失"
        assert detail["status"] == "WAITING_FOR_AGENT", detail["status"]
        assert detail["current_node"] == "analyze", detail["current_node"]

        task = rt2.claim_agent_task("w1", run_id=run_id)
        assert task is not None, "重启后应仍能领到 analyze 任务"
        assert task["node_key"] == "analyze", task["node_key"]
        assert int(task["iteration"]) == 0, task["iteration"]

        outcome = rt2.submit_agent_result(
            task["task_id"], task["claim_token"], ANALYZE_ROUND0
        )
        outcome = _run_loop(
            rt2, run_id, AGENT_RESULTS, outcome,
            stop_at=("WAITING_FOR_REVIEW", "WAITING_FOR_HUMAN", "FAILED", "CANCELLED"),
        )
        assert outcome.status == "WAITING_FOR_REVIEW", (
            f"重启后继续推进应到 WAITING_FOR_REVIEW，实际 {outcome.status}"
            f"（reason={outcome.reason}）"
        )

        detail = rt2.get_run(run_id)
        assert detail["status"] == "WAITING_FOR_REVIEW", detail["status"]
        assert detail["current_node"] == "handoff", detail["current_node"]
        _assert_node_status(detail, "handoff", "SUCCEEDED")

        shell.assert_no_unmatched()
    finally:
        if rt2 is not None:
            rt2.close()
        if rt is not None:
            rt.close()


# --------------------------------------------------------------------------
# 用例 4：测试命令失败、但输出里没有任何用例行 → 仍判 undetermined（不是 fail）
# 覆盖：三值语义的「无证据 ≠ 违规」，与用例 2 互补（用例 2 是 exit 0 无输出）
# --------------------------------------------------------------------------


def test_gate_blocks_when_test_not_run(tmp_path: Path, shell: ShellHarness) -> None:
    # 命令退出码非 0，但输出里既没有汇总行也没有用例行 → 无从判定
    shell.config["verify_stdout"] = ""
    shell.config["verify_exit"] = 1

    rt = _new_runtime(tmp_path)
    try:
        run_id = rt.create_run(dict(BUG))["id"]
        outcome = _drive(
            rt, run_id, AGENT_RESULTS,
            stop_at=("WAITING_FOR_HUMAN", "WAITING_FOR_REVIEW", "FAILED", "CANCELLED"),
        )

        assert outcome.status == "WAITING_FOR_HUMAN", (
            f"期望 WAITING_FOR_HUMAN，实际 {outcome.status}（reason={outcome.reason}）"
        )

        detail = rt.get_run(run_id)
        verify_row = _node_runs(detail, "verify_fix")[-1]
        verify_output = verify_row["output"] or {}
        assert verify_output.get("verdict") == "undetermined", (
            "退出码非 0 但解析不出用例行时必须判 undetermined，"
            f"不能冒充 fail 或 pass，实际 {verify_output.get('verdict')}"
        )
        # 门禁把「判不了」和「违规」分开：verdict 必须是 undetermined 而非 fail
        gate_decision = verify_output.get("gate") or {}
        assert gate_decision.get("passed") is False, gate_decision
        assert gate_decision.get("verdict") == "undetermined", gate_decision.get("verdict")
        assert verify_row["status"] == "FAILED", verify_row["status"]
        assert (verify_row["error"] or {}).get("code") == "GATE_FAILED", verify_row["error"]

        pending = rt.pending_human(run_id)
        assert [a["action"] for a in pending] == ["gate_failed"], (
            f"期望一条 gate_failed，实际 {[a['action'] for a in pending]}"
        )

        shell.assert_no_unmatched()
    finally:
        rt.close()


# --------------------------------------------------------------------------
# 用例 5：定义结构断言（防止生产 YAML 被误改）
#
# 这里断言的是「定义与报告的接线关系」而不是实现细节：
#   * 15 个节点的顺序 = 设计文档 §4 的节点表 + resolve_device（设备地址查库）
#     + build_params（型号 → build.sh 平台名）；
#   * collect_diff 必须存在且是 git.diff（V1 §11-7 要求 Diff 由 Git 算）；
#   * report 必须把 nodes.collect_diff.output 绑进 diff（否则 §6 又退回只看 Agent 自述）。
# 少任何一条，报告就会在没人察觉的情况下丢掉确定性证据。
# --------------------------------------------------------------------------


def test_workflow_definition_has_18_nodes_in_order() -> None:
    wf, raw = load_workflow_def(DEFINITION_PATH)

    assert wf.id == "bug_fix", wf.id
    assert isinstance(raw, str) and raw.strip(), "load_workflow_def 应返回原始 YAML 文本"
    assert len(wf.node_order) == 18, f"节点数期望 18，实际 {len(wf.node_order)}：{wf.node_order}"
    assert list(wf.node_order) == EXPECTED_ORDER, (
        f"节点顺序被改动，实际 {list(wf.node_order)}"
    )
    # collect_diff 必须是「Git 实算」能力节点，且插在 apply_fix 之后、build 之前
    diff_node = wf.nodes["collect_diff"]
    assert diff_node.type == "capability", diff_node.type
    assert diff_node.capability == "git.diff", diff_node.capability
    assert diff_node.params.get("workspace") == (
        "{{ nodes.prepare_repo.output.workspace }}"
    ), diff_node.params
    # since 必须锚在 prepare_repo 的 base_commit 上：锚 HEAD 会把 Agent 之后
    # 可能出现的新提交算成「改动」，锚 base_commit 才是这一轮修复的真实范围。
    assert diff_node.params.get("since") == "{{ nodes.prepare_repo.output.base_commit }}", (
        diff_node.params
    )

    # report 必须把 Git 实算结果绑进 diff，否则模板 §6 会静默退回只看 Agent 自述
    report_node = wf.nodes["report"]
    bindings = report_node.params.get("bindings") or {}
    assert bindings.get("diff") == "{{ nodes.collect_diff.output }}", sorted(bindings)
    # 旧绑定不能被顺手删掉（模板其它章节还在用）
    for key in ("inputs", "analysis", "plan", "applied", "verify", "regression"):
        assert key in bindings, f"report 少了 {key} 绑定，现有 {sorted(bindings)}"

    # 声明 device 的节点必须正是这四个：多一个会莫名占机，少一个则该节点可并发上机
    device_nodes = [
        key for key, node in wf.nodes.items() if (node.params or {}).get("device")
    ]
    assert set(device_nodes) == {
        "reproduce",
        "deploy",
        "verify_fix",
        "regression",
    }, f"声明 device 的节点变了: {sorted(device_nodes)}"

    assert wf.final_status == "WAITING_FOR_REVIEW", wf.final_status
    assert set(wf.gates) == {
        "build_result",
        "deploy_result",
        "fix_verification",
        "regression",
    }, sorted(wf.gates)
    assert "analysis_repro" in wf.loops, sorted(wf.loops)
    assert wf.loops["analysis_repro"].entry == "analyze", wf.loops["analysis_repro"].entry
    assert wf.loops["analysis_repro"].max_rounds == 3, (
        wf.loops["analysis_repro"].max_rounds
    )
