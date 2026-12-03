"""编译超时预算必须能覆盖真实编译时长（用户要求：解决编译节点「假失败」）。

事故现场（run_832e628a8d07443b，bug 18599）：s5860 从零全量编译实测 2~5 小时，
而 build 节点的 ``timeout_sec`` 是 3600。于是节点在一个小时整点被判
``BUILD_TIMEOUT``——**编译并没有出错**，日志里 ``grep -c " error: "`` 是 0，
过一会儿镜像还能正常产出。这就是「假失败」：界面红着，活其实在正常干。

更糟的是当时服务器跑的是旧代码，``BUILD_TIMEOUT`` 不在不可重试名单里，
引擎自动又起了第二个 attempt，两棵编译树写同一个 ``build/``。

这里锁住三件事：
  1. 默认预算足够长（不能再是 1 小时）；
  2. 定义里 build 节点的预算跟默认值一致（否则改一处不生效）；
  3. ``BUILD_TIMEOUT`` 不可自动重试（重试只会变成并发编译）。
"""

from __future__ import annotations

from pathlib import Path

from bugfix.capabilities import build as build_mod
from bugfix.engine.loader import load_workflow_def

REPO = Path(__file__).resolve().parents[2]


def test_default_budget_covers_a_real_full_build() -> None:
    """实测上界 5 小时，默认值必须留出余量（这里按 ≥5h 卡，允许更保守）。"""
    assert build_mod.DEFAULT_TIMEOUT_SEC >= 5 * 3600


def test_definition_build_node_matches_the_default() -> None:
    """定义里写死的小预算会盖掉默认值 —— 两处必须一致。"""
    wf, _ = load_workflow_def(str(REPO / "definitions" / "bug_fix.yaml"))
    assert wf.node("build").timeout_sec == build_mod.DEFAULT_TIMEOUT_SEC


def test_timeout_is_not_auto_retried() -> None:
    """超时重试会在脏现场再起一棵编译树，必须交给人工。"""
    assert "BUILD_TIMEOUT" in build_mod._NON_RETRYABLE_BUILD


def test_timeout_message_tells_the_human_not_to_retry() -> None:
    """超时提示必须写清「别 retry」，否则人工照做正好踩并发编译。"""
    msg = build_mod._timeout_hint(3600)
    assert "retry" in msg.lower() or "重试" in msg
    assert "skip_node" in msg


def test_timeout_hint_keeps_the_elapsed_seconds() -> None:
    assert "7200" in build_mod._timeout_hint(7200)
