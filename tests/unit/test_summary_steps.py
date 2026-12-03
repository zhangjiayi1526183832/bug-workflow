"""总结文档第五节要能看到自测过程（用户要求：初始状态 → 下了哪些命令 → show 到啥）。

事故背景：run_832e628a8d07443b（bug 18599）的总结里，第五节只有「修复验证判定：
pass」「回归判定：pass」两行判定，外加 diff 统计和 patch sha256。读者看不到到底
跑了什么、先是什么状态、改了什么、之后变成什么——而这恰恰是判断「真的修好了」
唯一能看的东西（全量日志在产物里，但没人会专门去翻）。

做法：``test.run`` 从日志里抽出带标签的关键步骤塞进 ``outputs["steps"]``，
``report.summary`` 渲染成清单。这里同时锁住两侧：

* 抽不出来时必须返回空列表，不能编步骤（宁可空着让人去补脚本）；
* 报告里抽不到步骤时要说清是「脚本没打标记」还是「压根没跑」，不能留个空章节。
"""

from __future__ import annotations

from bugfix.capabilities.summary import _render_steps, render_summary
from bugfix.capabilities.test import extract_steps

#: 真实日志片段（run_832e628a8d07443b 的 verify_fix 产物，节选）。
REAL_LOG = """[prepare] connecting dut3
[prepare] connecting dut4
[prepare] dut4 MLAG side (node 1)
[state] dut4 ae1 -> Physical interface: ae1, Enabled, error-discard False, Physical link is Up
[trigger] dut4 set interface aggregate-ethernet ae1 family ethernet-switching vlan members 201
Commit OK.
[state] dut4 ae1 -> Physical interface: ae1, Enabled, error-discard True(MLAG), Physical link is Down(MLAG)
[rollback] dut4 delete interface aggregate-ethernet ae1 family ethernet-switching vlan members 201
PASS CASE 1 baseline ae1 Up
PASS CASE 3 error-discard True(MLAG)
Total: 5, Passed: 5, Failed: 0
VERDICT: PASS
"""


# --------------------------------------------------------------------------
# extract_steps：从日志抽步骤
# --------------------------------------------------------------------------


def test_extracts_tagged_and_case_lines_from_a_real_log() -> None:
    steps = extract_steps(REAL_LOG)
    kinds = [s["kind"] for s in steps]
    assert kinds == ["prepare", "prepare", "prepare", "state", "trigger", "state", "rollback", "pass", "pass"]
    assert steps[4]["text"].startswith("dut4 set interface aggregate-ethernet ae1")
    assert "error-discard True(MLAG)" in steps[5]["text"]


def test_drops_the_noise_between_steps() -> None:
    """``Commit OK.``、``Total: ...``、``VERDICT: PASS`` 这些不该混进过程清单。

    过程清单是给人扫一眼的骨架；把每条 CLI 回显的 ``Commit OK.`` 都列出来只是噪音。
    """
    text = "\n".join(s["text"] for s in extract_steps(REAL_LOG))
    assert "Commit OK" not in text
    assert "Total: 5" not in text
    assert "VERDICT" not in text


def test_returns_empty_for_a_log_without_markers() -> None:
    """脚本没打标记时必须返回空列表 —— 绝不能猜。"""
    assert extract_steps("connecting...\nsome output\nall done\n") == []


def test_returns_empty_for_empty_input() -> None:
    assert extract_steps("") == []


def test_caps_the_step_count_and_says_so() -> None:
    """步骤特别多时截断，并明确写出「已截断」，不静默丢。"""
    log = "\n".join(f"[state] step {i}" for i in range(100))
    steps = extract_steps(log, limit=5)
    assert len(steps) == 6  # 5 条 + 1 条截断提示
    assert steps[-1]["kind"] == "truncated"
    assert "截断" in steps[-1]["text"]


def test_truncates_a_single_long_line() -> None:
    """超长反馈（比如整段 show 输出粘在一行）要截断，否则报告被它撑爆。"""
    steps = extract_steps("[state] " + "x" * 5000)
    assert len(steps) == 1
    assert len(steps[0]["text"]) <= 240


def test_ignores_untagged_case_word_inside_prose() -> None:
    """``PASS`` 出现在句子中间不算用例结果，必须在行首且后跟 CASE。"""
    assert extract_steps("the test would PASS if CASE 1 were fixed") == []


# --------------------------------------------------------------------------
# _render_steps：渲染成报告段落
# --------------------------------------------------------------------------


def test_renders_tags_in_chinese() -> None:
    out = _render_steps({"verdict": "pass", "suite": "verify.py", "steps": extract_steps(REAL_LOG)}, {})
    assert "**修复验证**" in out
    assert "[准备]" in out and "[触发]" in out and "[通过]" in out
    assert "Physical interface: ae1, Enabled, error-discard False" in out


def test_renders_totals_when_present() -> None:
    out = _render_steps(
        {"verdict": "pass", "total": 5, "passed": 5, "failed": 0, "skipped": 0,
         "steps": [{"kind": "state", "text": "x"}]},
        {},
    )
    assert "合计 5 例" in out and "通过 5" in out


def test_says_script_did_not_mark_steps_when_test_ran() -> None:
    """跑了但没打标记 → 说清缺什么、怎么补，而不是留空。"""
    out = _render_steps({"verdict": "pass", "suite": "old_script.py"}, {})
    assert "没有输出过程标记" in out
    assert "`[prepare]/[state]/[trigger]/[rollback]`" in out


def test_says_no_test_output_when_nothing_ran() -> None:
    out = _render_steps({}, {})
    assert "没有可用的测试节点输出" in out


def test_renders_both_suites() -> None:
    out = _render_steps(
        {"verdict": "pass", "suite": "v.py", "steps": [{"kind": "state", "text": "a"}]},
        {"verdict": "pass", "suite": "r.py", "steps": [{"kind": "state", "text": "b"}]},
    )
    assert "**修复验证**" in out and "**回归验证**" in out


def test_section_five_carries_the_steps() -> None:
    """端到端：第五节里真的能看到自测过程（不是只在辅助函数里）。"""
    md = render_summary(
        {
            "inputs": {"bug_id": "18599", "title": "t"},
            "verify": {"verdict": "pass", "suite": "verify_bug18599.py", "steps": extract_steps(REAL_LOG)},
        }
    )
    head = md.index("## 五、验证与交付")
    section = md[head:]
    assert "### 自测过程" in section
    assert "[触发]" in section


def test_unknown_tag_is_shown_as_is_not_invented() -> None:
    """认不出的标签只出正文，不编中文标签糊上去。"""
    out = _render_steps({"verdict": "pass", "steps": [{"kind": "weirdtag", "text": "y"}]}, {})
    assert "y" in out
    assert "weirdtag" not in out
    assert "[未知]" not in out  # 别用占位词冒充翻译


def test_suite_as_argv_list_renders_the_script_name() -> None:
    """suite 是命令列表时不能直接 str()。

    test 能力把 verify_suite 按 argv 存成 list，直接 str() 会在报告里印
    ``['/path/python.exe', '-E', 'x.py']`` —— 带引号的一坨，读者认不出是哪个脚本。
    """
    text = render_summary(
        {
            "inputs": {"bug_id": "18599", "title": "t"},
            "verify": {
                "verdict": "pass",
                "suite": ["/usr/bin/python3", "-E", "D:/lab/verify_bug18599.py"],
                "steps": [{"kind": "state", "text": "ae1 -> Up"}],
            },
        }
    )
    assert "`verify_bug18599.py`" in text
    assert "['/usr/bin/python3'" not in text


def test_suite_missing_says_so() -> None:
    text = render_summary(
        {
            "inputs": {"bug_id": "18599", "title": "t"},
            "verify": {"verdict": "pass", "steps": [{"kind": "state", "text": "x"}]},
        }
    )
    assert "未记录套件" in text
