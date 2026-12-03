"""总结文档第五节要能看到「交换机上真实的输入输出」。

事故背景：run_832e628a8d07443b（bug 18599）的总结里，第五节只有「修复验证判定：
pass」两行判定，外加 diff 统计和 patch sha256。读者看不到到底在交换机上敲了什么、
交换机回了什么——而这恰恰是判断「真的修好了」唯一能看的东西（全量日志在产物里，
但没人会专门去翻）。

第一版只抽脚本自己打的 ``[prepare]/[state]`` 摘要行，用户 m01653 指出理解错了：
要的是**设备会话原文**，不是脚本作者加工的说明。所以 ``test.run`` 现在把
``===== CLI SESSION <设备> =====`` 与 ``===== END CLI SESSION =====`` 之间的
原文抽成 kind=``session`` 的步骤，``report.summary`` 渲染成带设备名的代码块；
用户后来补的 ``[tag]`` 摘要行与 ``PASS CASE`` 判定行仍然保留，作为骨架。

这里同时锁住两侧：

* 抽不出来时必须返回空列表，不能编步骤（宁可空着让人去补脚本）；
* 报告里抽不到步骤时要说清是「脚本没打会话」还是「压根没跑」，不能留个空章节。
"""

from __future__ import annotations

from bugfix.capabilities.summary import _render_steps, render_summary
from bugfix.capabilities.test import extract_steps

#: 真实日志片段（_bug18599/verify_bug18599.py 的输出，节选）。
#: 会话块之间夹着的说明行与判定行也保留，用来锁住「两者并存」的行为。
REAL_LOG = """# --- 初始状态：dut4 的 ae1 ---
===== CLI SESSION dut4 =====
admin@PICOS> show interface aggregate-ethernet ae1 | match "Physical interface|Members|te-1/1/9"
Physical interface: ae1, Enabled, error-discard False, Physical link is Up
  Members         Status          Port Speed
  te-1/1/9        Up(active)      1Gb/s
admin@PICOS>
===== END CLI SESSION =====
# --- 触发后：dut4 的 ae1 ---
===== CLI SESSION dut4 =====
admin@PICOS# set interface aggregate-ethernet ae1 family ethernet-switching vlan members 201
admin@PICOS# commit
Commit OK.
admin@PICOS> show interface aggregate-ethernet ae1 | match "Physical interface|Members|te-1/1/9"
Physical interface: ae1, Enabled, error-discard True(MLAG), Physical link is Down(MLAG)
  Members         Status          Port Speed
  te-1/1/9        Down            Auto
admin@PICOS>
===== END CLI SESSION =====
PASS CASE 1 基线 ae1 Up 且 error-discard False
PASS CASE 3 被 MLAG down 后 error-discard True(MLAG)
Total: 5, Passed: 5, Failed: 0
VERDICT: PASS
"""


# --------------------------------------------------------------------------
# extract_steps：从日志抽步骤
# --------------------------------------------------------------------------


def test_extracts_device_sessions_between_markers() -> None:
    """会话块原文进 steps，并带上设备名。"""
    sessions = [s for s in extract_steps(REAL_LOG) if s["kind"] == "session"]
    assert len(sessions) == 2
    assert sessions[0]["device"] == "dut4"
    assert "error-discard False, Physical link is Up" in sessions[0]["text"]
    assert "error-discard True(MLAG), Physical link is Down(MLAG)" in sessions[1]["text"]
    # 敲的命令必须在里面 —— 只留 show 结果就看不出做过什么
    assert "vlan members 201" in sessions[1]["text"]


def test_session_body_keeps_commit_ok() -> None:
    """会话原文不能过滤：``Commit OK.`` 是设备真实应答的一部分。

    早期版本按「噪音」把 ``Commit OK.`` 删掉，结果读者无法确认 commit 成功——
    会话块里一律不过滤，过滤只对会话外的说明行生效。
    """
    sessions = [s for s in extract_steps(REAL_LOG) if s["kind"] == "session"]
    assert "Commit OK." in sessions[1]["text"]


def test_drops_the_noise_between_steps() -> None:
    """``Total: ...`` / ``VERDICT`` 这类汇总行不该混进过程清单。"""
    text = "\n".join(s["text"] for s in extract_steps(REAL_LOG))
    assert "VERDICT" not in text


def test_case_lines_still_collected() -> None:
    steps = extract_steps(REAL_LOG)
    passes = [s for s in steps if s["kind"] == "pass"]
    assert len(passes) == 2
    assert passes[1]["text"].startswith("CASE 3")


def test_tagged_lines_still_collected() -> None:
    """脚本自己打的 ``[state]`` 摘要行仍可用（不是所有脚本都会打会话块）。"""
    steps = extract_steps("[prepare] connecting dut3\n[state] ae1 -> Up\n")
    assert [s["kind"] for s in steps] == ["prepare", "state"]
    assert steps[1]["text"] == "ae1 -> Up"


def test_returns_empty_for_a_log_without_markers() -> None:
    """脚本既不打会话也不打标记时必须返回空列表 —— 绝不能猜。"""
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
    """超长摘要行（比如整段 show 输出粘在一行）要截断，否则报告被它撑爆。"""
    steps = extract_steps("[state] " + "x" * 5000)
    assert len(steps) == 1
    assert len(steps[0]["text"]) <= 240


def test_truncates_a_very_long_session() -> None:
    """会话块太长时截断并说明去哪看全文，不能静默丢也不能撑爆报告。"""
    body = "\n".join(f"line {i}" for i in range(200))
    log = "===== CLI SESSION dut4 =====\n%s\n===== END CLI SESSION =====" % body
    steps = extract_steps(log)
    assert len(steps) == 1
    assert steps[0]["kind"] == "session"
    assert "已截断" in steps[0]["text"]
    assert steps[0]["text"].count("\n") <= 61


def test_unterminated_session_does_not_swallow_the_rest() -> None:
    """END 缺失时只能取到日志结尾，且不能抛异常。"""
    steps = extract_steps("===== CLI SESSION dut4 =====\nadmin@PICOS> show foo\nPhysical link is Up")
    assert steps[0]["kind"] == "session"
    assert "Physical link is Up" in steps[0]["text"]


def test_ignores_untagged_case_word_inside_prose() -> None:
    """``PASS`` 出现在句子中间不算用例结果，必须在行首且后跟 CASE。"""
    assert extract_steps("the test would PASS if CASE 1 were fixed") == []


# --------------------------------------------------------------------------
# _render_steps：渲染成报告段落
# --------------------------------------------------------------------------


def test_renders_session_as_a_fenced_block_with_device_name() -> None:
    """会话要原样放，带设备名，读者能分清是哪台机器。"""
    out = _render_steps(
        {"verdict": "pass", "suite": "verify_bug18599.py", "steps": extract_steps(REAL_LOG)},
        {},
    )
    assert "```text dut4" in out
    assert "error-discard True(MLAG), Physical link is Down(MLAG)" in out
    # 原文不能加列表前缀，否则贴回去没法核对
    assert "- admin@PICOS>" not in out


def test_renders_case_lines_as_bullets() -> None:
    out = _render_steps({"verdict": "pass", "suite": "v.py", "steps": extract_steps(REAL_LOG)}, {})
    assert "- `[通过]` CASE 3" in out


def test_renders_tagged_lines_translated() -> None:
    """老脚本没有会话块，只打 ``[prepare]`` 摘要时仍要翻译成中文。"""
    out = _render_steps(
        {"verdict": "pass", "steps": [{"kind": "prepare", "text": "connecting dut3"}]}, {}
    )
    assert "- `[准备]` connecting dut3" in out


def test_renders_totals_when_present() -> None:
    out = _render_steps(
        {"verdict": "pass", "total": 5, "passed": 5, "failed": 0, "skipped": 0,
         "steps": [{"kind": "session", "device": "dut4", "text": "x"}]},
        {},
    )
    assert "合计 5 例" in out and "通过 5" in out


def test_says_script_did_not_print_sessions_when_test_ran() -> None:
    """跑了但没打会话 → 说清缺什么、怎么补，而不是留空。"""
    out = _render_steps({"verdict": "pass", "suite": "old_script.py"}, {})
    assert "没有输出过程记录" in out
    assert "`===== CLI SESSION <设备> =====`" in out
    assert "`PASS CASE`/`FAIL CASE`" in out


def test_says_no_test_output_when_nothing_ran() -> None:
    out = _render_steps({}, {})
    assert "没有可用的测试节点输出" in out


def test_renders_both_suites() -> None:
    out = _render_steps(
        {"verdict": "pass", "suite": "v.py", "steps": [{"kind": "state", "text": "a"}]},
        {"verdict": "pass", "suite": "r.py", "steps": [{"kind": "state", "text": "b"}]},
    )
    assert "**修复验证**" in out and "**回归验证**" in out


def test_section_five_carries_the_sessions() -> None:
    """端到端：第五节里真的能看到设备会话（不是只在辅助函数里）。"""
    md = render_summary(
        {
            "inputs": {"bug_id": "18599", "title": "t"},
            "verify": {"verdict": "pass", "suite": "verify_bug18599.py", "steps": extract_steps(REAL_LOG)},
        }
    )
    head = md.index("## 五、验证与交付")
    section = md[head:]
    assert "### 自测过程" in section
    assert "```text dut4" in section
    assert "Physical link is Down(MLAG)" in section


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
