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
    """既不打会话标记、也没有设备提示符时必须返回空列表 —— 绝不能猜。"""
    assert extract_steps("connecting...\nsome output\nall done\n") == []


def test_returns_empty_for_empty_input() -> None:
    assert extract_steps("") == []


#: 老脚本的真实输出形状：不打 ``===== CLI SESSION =====``，设备回显里只有提示符。
#: 取自 run_503825e44d49464d 的 verify 日志（bug 18531），内网地址换成 RFC5737
#: 文档地址以免触发脱敏守卫——被测的是切段逻辑，不是地址本身。
LEGACY_LOG = """[prepare] connecting dut3
admin@dut3# set protocols mlag domain 1 node 0
admin@dut3# set protocols mlag domain 1 peer-ip 192.0.2.2 peer-link "ae2"


admin@dut3#
[state] 等 MLAG 收敛
admin@dut3> show mlag domain 1


Domain ID: 1    Domain MAC: 48:6E:73:FF:00:01    Node ID: 0


Peer Link  Peer IP          Peer Vlan  Neighbor Status  Config Matched  MAC Synced


ae2        192.0.2.2    4000       ESTABLISHED      Yes             Yes


admin@dut3>
Total: 1, Passed: 1, Failed: 0
VERDICT: PASS
"""


def test_falls_back_to_device_prompts_without_markers() -> None:
    """老脚本不打会话标记，也要能抽出设备会话（ISSUE-REPORT-STEPS-2）。

    用户真实环境里跑的脚本是 lab.py 早期版本，从不打印
    ``===== CLI SESSION =====``；只有 ``admin@dut3>`` 这种提示符。
    要求每个脚本作者先学会打标记才看得到自测过程，等于这个功能对他们不存在。
    """
    sessions = [s for s in extract_steps(LEGACY_LOG) if s["kind"] == "session"]
    assert len(sessions) == 2
    assert sessions[0]["device"] == "dut3"
    # 敲的命令要看得见
    assert "set protocols mlag domain 1 node 0" in sessions[0]["text"]
    # show 的回显也要看得见
    assert "ESTABLISHED" in sessions[1]["text"]
    assert "show mlag domain 1" in sessions[1]["text"]


def test_prompt_fallback_stops_at_script_and_summary_lines() -> None:
    """兜底切块不能把 ``[state]`` 说明行和 ``VERDICT`` 吞进设备会话。"""
    sessions = [s for s in extract_steps(LEGACY_LOG) if s["kind"] == "session"]
    for s in sessions:
        assert "[state]" not in s["text"]
        assert "[prepare]" not in s["text"]
        assert "VERDICT" not in s["text"]
        assert "Total:" not in s["text"]


def test_prompt_fallback_drops_empty_prompts() -> None:
    """只有提示符、没有命令也没有回显的空段不记录。

    设备在命令之间会补打空提示符；逐段留会得到几十个只有
    ``admin@dut3>`` 一行的代码块，把报告撑满且毫无信息量。
    """
    for s in extract_steps(LEGACY_LOG):
        if s["kind"] == "session":
            assert s["text"].strip() not in ("admin@dut3>", "admin@dut3#")


def test_markers_win_over_prompts_when_both_present() -> None:
    """打了标记就按标记切，不能因为回显里有提示符再切一遍。"""
    sessions = [s for s in extract_steps(REAL_LOG) if s["kind"] == "session"]
    assert len(sessions) == 2
    # 标记模式下整段 show 都在一个块里，而不是被提示符切成碎块
    assert sessions[1]["text"].count("admin@PICOS") <= 4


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


def test_renders_all_sessions_in_one_fenced_block() -> None:
    """用户 m02439：只需要自测过程**一个**代码块。

    早期版本每个会话一个 ```text 块，一份日志里有十几个，读者翻不到重点。
    现在整节只有一个块，设备之间用 ``----- <设备> -----`` 分隔。
    """
    out = _render_steps(
        {"verdict": "pass", "suite": "verify_bug18599.py", "steps": extract_steps(REAL_LOG)},
        {},
    )
    assert out.startswith("```text\n")
    assert out.endswith("\n```")
    assert out.count("```text") == 1


def test_sessions_are_split_by_device_not_by_step() -> None:
    """换设备才打分隔标题；同一台设备的连续段落不重复打。"""
    out = _render_steps(
        {
            "verdict": "pass",
            "steps": [
                {"kind": "session", "device": "dut4", "text": "a1"},
                {"kind": "session", "device": "dut4", "text": "a2"},
                {"kind": "session", "device": "dut3", "text": "b1"},
            ],
        },
        {},
    )
    assert out.count("----- dut4 -----") == 1
    assert out.count("----- dut3 -----") == 1
    # 原文顺序保留
    assert out.index("a1") < out.index("a2") < out.index("b1")


def test_case_lines_are_not_in_the_block() -> None:
    """用户 m02445：「第二个选项的也不用」——CASE 清单不进报告。

    判定已经由上一行的「修复验证判定 / 回归判定」给出，再列一遍 CASE
    只会把读者要看的设备交互挤走。
    """
    out = _render_steps(
        {"verdict": "pass", "suite": "v.py", "steps": extract_steps(REAL_LOG)}, {}
    )
    assert "CASE 3" not in out
    assert "[通过]" not in out


def test_tagged_script_lines_are_not_in_the_block() -> None:
    """脚本自己打的 ``[prepare]`` 摘要也不进报告——要的是设备原文。"""
    out = _render_steps(
        {"verdict": "pass", "steps": [{"kind": "prepare", "text": "connecting dut3"}]}, {}
    )
    # 只有脚注没有会话 → 落到缺失分支，而不是把标签行当内容印出来
    assert "[准备]" not in out
    assert "connecting dut3" not in out


def test_total_line_is_not_rendered() -> None:
    """用户 m02445：合计/通过数不用——判定行里已经有结论。"""
    out = _render_steps(
        {"verdict": "pass", "total": 5, "passed": 5, "failed": 0, "skipped": 0,
         "steps": [{"kind": "session", "device": "dut4", "text": "x"}]},
        {},
    )
    assert "合计" not in out
    assert "通过 5" not in out


def test_says_script_did_not_print_sessions_when_test_ran() -> None:
    """跑了但没打会话 → 说清缺什么、怎么补，而不是留空。"""
    out = _render_steps({"verdict": "pass", "suite": "old_script.py"}, {})
    assert "没有输出设备会话" in out
    assert "`===== CLI SESSION <设备> =====`" in out
    # 老脚本靠提示符也能被认出来，这条要写明，否则读者以为必须改脚本
    assert "admin@<设备>>" in out


def test_says_no_test_output_when_nothing_ran() -> None:
    out = _render_steps({}, {})
    assert "没有可用的测试节点输出" in out


def test_budget_caps_the_block_and_says_where_to_look() -> None:
    """整节行数封顶，超出后注明去哪看全文（不静默丢）。

    预算从 120 提到 400：bug 22236 三轮 delete/rollback 的会话去重后仍有
    317 行，120 行会把中间两轮整段裁掉，而「每轮都能恢复」恰恰靠它们证明。
    这里只防病态输入，所以用例要给到远超 400 行才触发封顶。
    """
    huge = "\n".join(f"line {i}" for i in range(900))
    out = _render_steps(
        {"verdict": "pass", "steps": [{"kind": "session", "device": "dut4", "text": huge}]}, {}
    )
    assert "中间省略" in out
    assert "test.log" in out
    # 封顶后总行数不会失控（围栏 + 上限 + 说明）
    assert out.count("\n") < 410


def test_budget_keeps_both_the_head_and_the_tail() -> None:
    """裁的时候不能只留开头——结尾才是「改完什么样」。

    现场：一次修 bug 在设备上敲几十条命令，超了行数上限后旧实现直接截断，
    报告最后停在半截的 ``show mlag domain 1`` 表头，「修好没修好」那一行恰好被
    吃掉。开头（改之前）和结尾（改之后）都必须留。
    """
    lines = [f"step {i}" for i in range(900)]
    lines[0] = "BEFORE: error-discard False"
    lines[-1] = "AFTER: error-discard True(MLAG)"
    out = _render_steps(
        {"verdict": "pass", "steps": [{"kind": "session", "device": "dut4", "text": "\n".join(lines)}]},
        {},
    )
    assert "BEFORE: error-discard False" in out
    assert "AFTER: error-discard True(MLAG)" in out


def test_identical_session_output_is_shown_once() -> None:
    """同一条命令输出完全相同时只贴一次，省下的行留给会变的那些。

    现场（bug 22236）：verify 脚本每轮都 ``show running-config``，8 次里 6 次
    一字不差，366 行重复把整节配额吃光，真正要看的三轮 delete/rollback 反而被
    挤进「中间省略」。判重必须按整段文本，不能只按命令名——同一条 show 前后
    输出是会变的，按命令名判重会把真实变化也丢掉。
    """
    same = "admin@dut3> show running-config\n    interface {\n        vlan {}\n    }"
    changed = "admin@dut3> show running-config\n    interface {\n        vlan {\n            members 200\n        }\n    }"
    out = _render_steps(
        {
            "verdict": "pass",
            "steps": [
                {"kind": "session", "device": "dut3", "text": same},
                {"kind": "session", "device": "dut3", "text": same},
                {"kind": "session", "device": "dut3", "text": changed},
            ],
        },
        {},
    )
    assert out.count("show running-config") == 3  # 三次命令本身都在
    assert "与上面同一条命令的输出相同" in out
    # 变化过的那次必须原样贴出来
    assert "members 200" in out


def test_dedup_keeps_every_command_not_just_the_first_line() -> None:
    """去重时一段会话敲过的每条命令都要留下，不能只留第一行。

    现场（bug 22236）：每轮的动作是一段多命令会话
    ``configure → delete protocols mlag → commit → exit``。旧实现命中重复只贴
    ``text.split()[0]``，于是第二轮起报告里只剩一个 ``configure``，
    「这轮删了什么、回滚了没有」全看不见——结论「三轮都能恢复」也就无从核对。
    """
    round1 = (
        "admin@dut3> configure\n"
        "Entering configuration mode.\n"
        "admin@dut3# delete protocols mlag\n"
        "OK\n"
        "admin@dut3# commit\n"
        "Commit OK.\n"
        "admin@dut3# exit\n"
        "admin@dut3>"
    )
    out = _render_steps(
        {
            "verdict": "pass",
            "steps": [
                {"kind": "session", "device": "dut3", "text": round1},
                {"kind": "session", "device": "dut3", "text": round1},
            ],
        },
        {},
    )
    # 两条命令在两轮里都要能看见
    assert out.count("delete protocols mlag") == 2
    assert out.count("commit") >= 2
    # 回显只贴一次，第二次给省略说明
    assert out.count("Commit OK.") == 1
    assert "与上面同一条命令的输出相同" in out


def test_merges_both_suites_into_the_same_block() -> None:
    """verify 与 regression 的会话按顺序接进同一个块。"""
    out = _render_steps(
        {"verdict": "pass", "steps": [{"kind": "session", "device": "dut4", "text": "verify-side"}]},
        {"verdict": "pass", "steps": [{"kind": "session", "device": "dut4", "text": "regress-side"}]},
    )
    assert out.count("```text") == 1
    assert out.index("verify-side") < out.index("regress-side")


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
    assert "```text" in section
    assert "Physical link is Down(MLAG)" in section
    # 原文不能加列表前缀，否则贴回去没法核对
    assert "- admin@PICOS>" not in section


def test_section_five_works_with_legacy_logs() -> None:
    """老脚本（无会话标记、只有提示符）端到端也能出内容。"""
    md = render_summary(
        {
            "inputs": {"bug_id": "18531", "title": "t"},
            "verify": {"verdict": "pass", "suite": "verify_bug18531.py", "steps": extract_steps(LEGACY_LOG)},
        }
    )
    section = md[md.index("## 五、验证与交付"):]
    assert "### 自测过程" in section
    assert "ESTABLISHED" in section
    assert "set protocols mlag domain 1 node 0" in section
