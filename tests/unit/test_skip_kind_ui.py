"""控制台把 SKIPPED 的三种来源分开显示（用户追问：网页上「跳过」是真跳过吗）。

后端已经在 ``node_runs[].skip_kind`` 上给了 ``when`` / ``human_skip`` /
``superseded_retry``，但如果前端仍然统一渲染「跳过」，用户看到的还是同一个词。
这里对静态页做结构性断言：不跑浏览器，只锁住「这个区分真的接到了渲染路径上」。

为什么不写浏览器端用例：控制台是单文件静态页 + 原生 JS，没有构建期检查，
起浏览器测这段渲染要拖进 e2e 造价；而这几个契约（文案映射、着色分支、
tooltip 解释）用文本断言就能锁住，改坏了立刻红。
"""

from __future__ import annotations

from pathlib import Path

HTML = Path(__file__).resolve().parents[2] / "bugfix" / "api" / "static" / "index.html"


def _src() -> str:
    return HTML.read_text(encoding="utf-8")


def test_skip_kind_labels_exist() -> None:
    src = _src()
    assert "SKIP_KIND_ZH" in src
    for kind, label in (
        ("when", "条件跳过"),
        ("human_skip", "人工跳过"),
        ("superseded_retry", "已重跑"),
    ):
        assert f'{kind}: "{label}"' in src, f"缺 {kind} 的中文文案"


def test_status_renderer_consults_the_run_row() -> None:
    """``nodeStatusZh`` 必须拿到 node_run 才能区分来源，签名不能只有 status。"""
    src = _src()
    assert "function nodeStatusZh(status, nr)" in src
    assert "SKIP_KIND_ZH[nr.skip_kind]" in src


def test_both_call_sites_pass_the_row() -> None:
    """节点条上的状态文字与 tooltip 都要传，否则一处分不清一处分得清。"""
    src = _src()
    # 定义处有 1 次，节点条状态文字与 tooltip 各 1 次 —— 三处都必须是 (status, nr)。
    assert src.count("nodeStatusZh(status, nr)") == 3
    assert "nodeStatusZh(status)" not in src


def test_superseded_rows_are_not_struck_through() -> None:
    """被重试取代的历史尝试不算跳过：不能划掉，得用单独的样式类。"""
    src = _src()
    assert 'nr.skip_kind === "superseded_retry" ? "superseded" : "skip"' in src
    assert ".node.superseded" in src
    assert ".node.superseded .nm { text-decoration: none; }" in src


def test_tooltip_explains_each_kind() -> None:
    src = _src()
    assert "条件不满足，本次运行不需要该节点" in src
    assert "人工跳过，该节点没有产出证据" in src
    assert "本次尝试已被人工重试取代，不是跳过" in src
