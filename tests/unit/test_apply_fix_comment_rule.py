"""apply_fix 的任务书必须限制注释量。

真机跑 bug 20861 时，7 行代码改动配了 7 行解释性注释，注释比代码还多。
"""

from __future__ import annotations

from pathlib import Path

from bugfix.engine.loader import load_workflow_def

ROOT = Path(__file__).resolve().parents[2]


def _instructions() -> str:
    wf, _ = load_workflow_def(str(ROOT / "definitions" / "bug_fix.yaml"))
    return wf.nodes["apply_fix"].instructions


def test_apply_fix_limits_comments() -> None:
    text = _instructions()
    assert "只写必要的注释" in text
    assert "不要写进代码" in text
    assert "报告的内容" in text
