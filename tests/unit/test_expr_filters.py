"""表达式过滤器与 ``in`` 运算符（ISSUE-EXPR-FILTER-1）。

设计依据
========

``Bug_Fix工作流_V1.1_设计补全.md``：

- ``:600`` 门禁示例写的是 ``result.evidence | length > 0``；
- ``:614`` 示例写的是 ``all(result.skipped_cases | map(.reason))``；
- ``:615`` 明确点名要支持「比较运算符、``and``/``or``/``not``、``in``、
  ``default()``、``length``、``map``、``all``、``any``」。

修复前 ``bugfix/engine/expr.py`` 的语法只到
``or_expr → and_expr → not_expr → comparison → atom``：没有管道运算符、
没有 ``in``、没有列表字面量。``_INTERP_RE`` 会把整串
``inputs.a | default('smoke')`` 当一条路径名去查，查不到返回 ``None`` ——
模板于是插值成空串，**既没报错也没生效**，是最难自查的一类失败。

两个语义选择必须有用例锁住
============================

1. ``length``/``map``/``all``/``any`` 作用于 ``None`` 时**抛 ExprError**，
   不返回 ``0``/``[]``/``True``。``all([])`` 恒为真，若把「字段取不到」
   当空列表，门禁会在证据根本没采到的情况下判定通过。
2. ``default`` 是唯一允许把 ``None`` 换成值的过滤器：它的语义就是
   「缺了就用这个」。

``evaluate_value`` 与 ``evaluate`` 的区别也要锁住：前者返回**值**
（``length`` 得到 ``3``），后者返回布尔。混用会让
``evaluate("result.evidence | length", scope)`` 这种写法静默变成
「非空列表为真」，而写它的人本意是拿个数。
"""

from __future__ import annotations

import pytest

from bugfix.engine.expr import (
    ExprError,
    evaluate,
    evaluate_value,
    interpolate,
    is_plain_path,
)

SCOPE = {
    "inputs": {
        "a": None,
        "b": "smoke",
        "ports": [1, 2, 3],
        "verdict": "pass",
        "empty": [],
        "suite": "pytest -q tests/",
    },
    "nodes": {
        "regression": {
            "output": {
                "skipped_cases": [
                    {"name": "t1", "reason": "platform"},
                    {"name": "t2", "reason": "platform"},
                ],
                "evidence": [{"type": "log", "rel_path": "a.log"}],
                "verdict": "pass_with_skips",
            }
        },
        "regression_bad": {
            "output": {
                "skipped_cases": [{"name": "t1", "reason": "platform"}, {"name": "t2"}]
            }
        },
    },
    "loop": {},
    "run": {"id": "r1"},
    "env": {},
    "now": None,
    "config": {},
}


# ------------------------------------------------------------------ default


def test_default_filters_a_missing_value_in_pipe_form() -> None:
    """``{{ inputs.a | default('smoke') }}`` 的整串取值形态。"""
    assert evaluate_value("inputs.a | default('smoke')", SCOPE) == "smoke"
    assert interpolate("{{ inputs.a | default('smoke') }}", SCOPE) == "smoke"


def test_default_passes_a_present_value_through() -> None:
    assert evaluate_value("inputs.b | default('smoke')", SCOPE) == "smoke"
    assert evaluate_value("inputs.b | default('fallback')", SCOPE) == "smoke"


def test_default_works_in_function_form() -> None:
    """函数形态与管道形态必须等价，否则文档里两种写法会分叉。"""
    assert evaluate_value("default(inputs.a, 'smoke')", SCOPE) == "smoke"
    assert evaluate_value("default(inputs.b, 'x')", SCOPE) == "smoke"


def test_default_handles_a_nested_missing_field() -> None:
    assert evaluate_value("nodes.nope.output.verdict | default('unknown')", SCOPE) == "unknown"


# ------------------------------------------------------------------- length


def test_length_filters_a_list() -> None:
    assert evaluate_value("inputs.ports | length", SCOPE) == 3
    assert evaluate_value("length(inputs.ports)", SCOPE) == 3


def test_length_of_empty_list_is_zero_not_an_error() -> None:
    """空列表是真值，与「字段取不到」必须区分开。"""
    assert evaluate_value("inputs.empty | length", SCOPE) == 0


def test_length_feeds_a_comparison() -> None:
    """设计文档 §6.1 的原始写法：``result.evidence | length > 0``。"""
    assert evaluate("nodes.regression.output.evidence | length > 0", SCOPE) is True
    assert evaluate("nodes.regression_bad.output.skipped_cases | length > 0", SCOPE) is True


# ---------------------------------------------------------------------- map


def test_map_extracts_a_field_relative_to_each_item() -> None:
    vals = evaluate_value("nodes.regression.output.skipped_cases | map(.reason)", SCOPE)
    assert vals == ["platform", "platform"]


def test_map_then_all_is_the_design_document_example() -> None:
    """§6.2 原句：``all(result.skipped_cases | map(.reason))``。"""
    assert evaluate(
        "all(nodes.regression.output.skipped_cases | map(.reason))", SCOPE
    ) is True
    # 第二条没有 reason -> map 出 None -> all 为假（确实缺了原因）
    assert evaluate(
        "all(nodes.regression_bad.output.skipped_cases | map(.reason))", SCOPE
    ) is False


def test_map_requires_a_selector_argument() -> None:
    with pytest.raises(ExprError):
        evaluate_value("inputs.ports | map('reason')", SCOPE)
    with pytest.raises(ExprError):
        evaluate_value("inputs.ports | map", SCOPE)


# ------------------------------------------------------------------ all/any


def test_all_and_any_on_real_lists() -> None:
    scope = {"inputs": {"bits": [True, True], "mixed": [True, False]}}
    assert evaluate("all(inputs.bits)", scope) is True
    assert evaluate("any(inputs.mixed)", scope) is True
    assert evaluate("all(inputs.mixed)", scope) is False


def test_all_and_any_reject_a_missing_field_instead_of_guessing() -> None:
    """**核心语义**：取不到不是「空集」。

    ``all([])`` 恒真 —— 若把 None 当空列表，门禁会在证据没采到时就通过，
    这是「静默放行」，比报错危险得多。
    """
    with pytest.raises(ExprError):
        evaluate_value("all(inputs.missing)", SCOPE)
    with pytest.raises(ExprError):
        evaluate_value("any(inputs.missing)", SCOPE)
    with pytest.raises(ExprError):
        evaluate_value("nodes.nope.output.x | length", SCOPE)
    with pytest.raises(ExprError):
        evaluate_value("nodes.nope.output.x | map(.a)", SCOPE)


def test_all_and_any_reject_a_string_subject() -> None:
    """字符串会被逐字符遍历出无意义结果，直接拒绝。"""
    with pytest.raises(ExprError):
        evaluate_value("all(inputs.b)", SCOPE)


# ----------------------------------------------------------------- in / not in


def test_in_operator_on_a_list_literal() -> None:
    assert evaluate("inputs.verdict in ['pass', 'pass_with_skips']", SCOPE) is True
    assert evaluate("inputs.verdict in ['fail']", SCOPE) is False


def test_not_in_operator() -> None:
    assert evaluate("inputs.verdict not in ['fail']", SCOPE) is True
    assert evaluate("inputs.verdict not in ['pass']", SCOPE) is False


def test_in_operator_on_a_reference_list() -> None:
    """右侧是节点输出里的真列表（不是字符串）时的成员测试。"""
    scope = {
        "inputs": {"verdict": "pass"},
        "nodes": {"gates": {"output": {"allowed": ["pass", "pass_with_skips"]}}},
    }
    assert evaluate("inputs.verdict in nodes.gates.output.allowed", scope) is True
    scope["inputs"] = {"verdict": "fail"}
    assert evaluate("inputs.verdict in nodes.gates.output.allowed", scope) is False


def test_in_operator_raises_when_the_right_side_is_missing() -> None:
    """右侧取不到时不能答「不在里面」——那会让人去改判定值，而错在路径。"""
    with pytest.raises(ExprError):
        evaluate("inputs.b in nodes.nope.output.list", SCOPE)


def test_in_operator_rejects_non_string_needle_against_a_string() -> None:
    with pytest.raises(ExprError):
        evaluate("inputs.ports in inputs.b", SCOPE)


# -------------------------------------------------------------- 过滤器报错


def test_unknown_filter_name_is_rejected() -> None:
    with pytest.raises(ExprError) as ei:
        evaluate_value("inputs.b | upper", SCOPE)
    assert "upper" in str(ei.value)


def test_evaluate_value_returns_the_value_not_a_boolean() -> None:
    """``evaluate`` 把 3 变成 True；拿个数的场景必须用 ``evaluate_value``。"""
    assert evaluate_value("inputs.ports | length", SCOPE) == 3
    assert evaluate("inputs.ports | length", SCOPE) is True


def test_is_plain_path_distinguishes_templates_from_expressions() -> None:
    assert is_plain_path("inputs.a")
    assert is_plain_path("nodes.analyze.output.root_cause")
    assert not is_plain_path("inputs.a | default('x')")
    assert not is_plain_path("a == 1")


# ------------------------------------------------------------------ 兼容性


def test_plain_path_still_raises_on_an_unknown_root() -> None:
    """插值走完整表达式之后，模板里的非法根命名空间仍必须报错。"""
    with pytest.raises(ExprError):
        interpolate("{{ __import__('os').system('ls') }}", {})
    with pytest.raises(ExprError):
        interpolate("{{ foo.bar }}", {})


def test_existing_operators_still_work() -> None:
    scope = {"nodes": {"a": {"output": {"n": 3, "flag": True}}}}
    assert evaluate("nodes.a.output.n == 3 and nodes.a.output.flag", scope) is True
    assert evaluate("not nodes.a.output.flag", scope) is False
    assert evaluate("nodes.a.output.n >= 2", scope) is True


def test_interpolate_mixes_filters_with_literal_text() -> None:
    out = interpolate("suite={{ inputs.a | default('smoke') }};", SCOPE)
    assert out == "suite=smoke;"
