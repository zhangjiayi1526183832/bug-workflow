"""``WAITING_FOR_EXTERNAL`` 在控制台上的四处接线（后端给了状态，前端不能显示成英文）。

控制台是单文件静态页 + 原生 JS，没有构建期检查，所以这里对 HTML 做结构性
断言：状态名表、着色、脉动动画、暂停按钮条件。少一处，用户看到的就是一个
没有中文名、不闪、还能点暂停的灰色徽标。
"""

from __future__ import annotations

from pathlib import Path

HTML = Path(__file__).resolve().parents[2] / "bugfix" / "api" / "static" / "index.html"


def _src() -> str:
    return HTML.read_text(encoding="utf-8")


def test_status_has_a_chinese_label() -> None:
    assert 'WAITING_FOR_EXTERNAL: "后台执行中"' in _src()


def test_status_is_coloured_and_pulses() -> None:
    src = _src()
    assert ".st-WAITING_FOR_EXTERNAL {" in src
    assert 'st === "WAITING_FOR_EXTERNAL"' in src, "徽标不会脉动，看起来像卡死了"


def test_pause_is_not_offered_while_a_node_runs_in_the_background() -> None:
    """暂停按钮只剩 RUNNING / WAITING_FOR_AGENT 两种可用状态。"""
    src = _src()
    line = [x for x in src.splitlines() if 'btn-pause").disabled' in x][0]
    assert "WAITING_FOR_EXTERNAL" not in line.split("//")[0]


def test_backend_marks_the_node_running_so_the_progress_bar_moves() -> None:
    """``_active_node_key`` 靠 node_run 的 RUNNING 行定位，后台节点正好是 RUNNING。"""
    from bugfix.api.app import _active_node_key

    run = {
        "status": "WAITING_FOR_EXTERNAL",
        "current_node": "prepare_repo",
        "node_runs": [
            {"node_key": "prepare_repo", "status": "SUCCEEDED"},
            {"node_key": "build", "status": "RUNNING"},
        ],
    }
    assert _active_node_key(None, run) == "build"
