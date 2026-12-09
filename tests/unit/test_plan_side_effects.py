"""plan_fix 的「副作用评估」契约用例（用户 m00001）。

用户原话是「agent 分析并解决问题时不应只关注解决 bug 单问题，同时也要注意
不能引起其他的问题」。落地成机械约束而不是一句劝告：

- ``schemas/plan_fix_result.json`` 把 ``side_effects`` 设成必填且至少一条：
  空数组等于「没评估」，必须被拒；
- 每个元素要带 impact 枚举与非空 reason：只写「无影响」三个字过不了；
- 报告模板与修复总结都要把这节渲染出来，缺字段时明说；
- 任务书里写清楚「扩面要回 plan_fix」，否则 apply_fix 会自作主张扩改动面。

这里不测「渲染成功」，测的是「该拦的拦住、该说的话说了」。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities.report import ReportGenerateCapability
from bugfix.capabilities.summary import render_summary
from bugfix.contracts import CapabilityContext
from bugfix.engine.engine import validate_schema
from bugfix.engine.loader import load_workflow_def

REPO = Path(__file__).resolve().parents[2]
SCHEMA = REPO / "schemas" / "plan_fix_result.json"
TEMPLATE = REPO / "report" / "bug_fix.md"


def _ctx(tmp_path) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run_t",
        node_run_id="nr_t",
        node_key="report",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=root,
        workdir=None,
        log=lambda *a, **kw: None,
        context={},
    )


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA.read_text(encoding="utf-8"))


def _plan(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "changes": [{"file": "a.cc", "intent": "改 BPDU 判断"}],
        "rationale": "根因在提前返回。",
        "side_effects": [
            {
                "behavior": "stp/port.c:430 角色迁移",
                "impact": "none",
                "reason": "走的是处理后路径",
            }
        ],
    }
    base.update(over)
    return base


# ---- 契约本身 ---------------------------------------------------------------


def test_side_effects_is_required_by_the_plan_schema() -> None:
    schema = _schema()
    assert "side_effects" in schema["required"], "不设必填，agent 会一如既往只写改动清单"


def test_side_effects_must_have_at_least_one_entry() -> None:
    assert _schema()["properties"]["side_effects"].get("minItems") == 1, (
        "空数组等于没评估，必须被 minItems 挡住"
    )


def test_impact_is_a_closed_enum() -> None:
    impact = _schema()["properties"]["side_effects"]["items"]["properties"]["impact"]
    assert "none" in impact["enum"], "确认无影响也要显式写 none，别让空值混过去"
    assert impact["enum"] == ["none", "low", "medium", "high"]


def test_a_complete_plan_passes_validation() -> None:
    assert validate_schema(_plan(), _schema()) == []


def test_missing_side_effects_is_rejected() -> None:
    plan = _plan()
    del plan["side_effects"]
    errs = validate_schema(plan, _schema())
    assert any("side_effects" in e for e in errs), f"缺字段没报错: {errs}"


def test_empty_side_effects_is_rejected() -> None:
    errs = validate_schema(_plan(side_effects=[]), _schema())
    assert any("少于下限" in e for e in errs), f"空数组没被拦住: {errs}"


def test_engine_supports_min_items_so_changes_is_also_guarded() -> None:
    """`changes` 的 `minItems: 1` 一直写在 schema 里但校验器不认，空数组能过。

    这次给 ``validate_schema`` 补了 ``minItems`` / ``maxItems``，顺手把这条老
    约定也坐实——空 changes 的「修复方案」不该被当成方案。
    """
    errs = validate_schema(_plan(changes=[]), _schema())
    assert any("少于下限" in e for e in errs), f"空 changes 没被拦住: {errs}"


def test_arbitrary_impact_word_is_rejected() -> None:
    plan = _plan(side_effects=[
        {"behavior": "b", "impact": "应该没事吧", "reason": "猜的"}
    ])
    assert validate_schema(plan, _schema()), "impact 不是自由文本，不能凭感觉写"


def test_side_effect_without_reason_is_rejected() -> None:
    plan = _plan(side_effects=[{"behavior": "b", "impact": "none"}])
    errs = validate_schema(plan, _schema())
    assert any("reason" in e for e in errs), f"没有理由的「无影响」不算评估: {errs}"


def test_side_effect_allows_extra_fields() -> None:
    """check 是可选字段，agent 多给点信息不该被判错。"""
    plan = _plan(side_effects=[
        {"behavior": "b", "impact": "low", "reason": "r", "check": "跑 xx 用例"}
    ])
    assert validate_schema(plan, _schema()) == []


# ---- 报告模板 ---------------------------------------------------------------


def test_report_template_renders_the_side_effect_section() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "### 副作用评估" in text, "报告里看不到这节，等于没要求"


def test_report_renders_side_effects_with_the_production_template(tmp_path) -> None:
    """用生产模板真渲染一次：这节要真出现，且带影响判定与验证方法。"""
    ctx = _ctx(tmp_path)
    result = ReportGenerateCapability().run(
        ctx,
        {
            "template": str(TEMPLATE),
            "bindings": {
                "inputs": {"bug_id": "22012", "title": "STP 不收 BPDU"},
                "analysis": {"root_cause": "提前返回"},
                "plan": _plan(side_effects=[
                    {"behavior": "stp/port.c:430 角色迁移", "impact": "low",
                     "reason": "共用同一判断", "check": "跑 test_stp_role_change"},
                ]),
            },
        },
    )
    assert result.ok, result.summary
    md = (Path(ctx.artifact_dir) / result.outputs["markdown_artifact_id"]).read_text(encoding="utf-8")
    assert "### 副作用评估" in md
    assert "stp/port.c:430 角色迁移" in md
    assert "跑 test_stp_role_change" in md


def test_old_plan_without_side_effects_lands_in_the_missing_list(tmp_path) -> None:
    """旧 payload 没有这字段时，报告不能装作没这回事——要进「未验证项」。"""
    ctx = _ctx(tmp_path)
    result = ReportGenerateCapability().run(
        ctx,
        {
            "template": str(TEMPLATE),
            "bindings": {
                "inputs": {"bug_id": "1", "title": "t"},
                "analysis": {"root_cause": "r"},
                "plan": {"rationale": "r", "changes": [{"file": "a.cc", "intent": "i"}]},
            },
        },
    )
    assert result.ok, result.summary
    missing = result.outputs["missing"]
    assert any("side_effects" in m for m in missing), f"缺失清单漏了副作用评估: {missing}"
    md = (Path(ctx.artifact_dir) / result.outputs["markdown_artifact_id"]).read_text(encoding="utf-8")
    assert "side_effects" in md, "缺失项要出现在正文第 9 节，而不是只留在节点输出里"


def test_report_omits_the_section_when_plan_has_no_side_effects(tmp_path) -> None:
    """旧 payload 没有这节时不能印一个空标题出来。"""
    ctx = _ctx(tmp_path)
    result = ReportGenerateCapability().run(
        ctx,
        {
            "template": str(TEMPLATE),
            "bindings": {
                "inputs": {"bug_id": "1", "title": "t"},
                "analysis": {"root_cause": "r"},
                "plan": {"rationale": "r", "changes": [{"file": "a.cc", "intent": "i"}]},
            },
        },
    )
    assert result.ok, result.summary
    md = (Path(ctx.artifact_dir) / result.outputs["markdown_artifact_id"]).read_text(encoding="utf-8")
    assert "### 副作用评估" not in md


# ---- 修复总结 ---------------------------------------------------------------


def test_summary_lists_each_side_effect_with_its_verdict() -> None:
    bindings = {
        "inputs": {"bug_id": "22012", "title": "t"},
        "analysis": {"root_cause": "r"},
        "plan": {
            "side_effects": [
                {"behavior": "stp/port.c:430 角色迁移", "impact": "none", "reason": "走处理后路径"},
                {"behavior": "show spanning-tree 输出", "impact": "medium",
                 "reason": "角色字段语义变了", "check": "对比改前后 show 输出"},
            ],
        },
    }
    text = render_summary(bindings)
    assert "副作用评估" in text
    assert "stp/port.c:430 角色迁移" in text
    assert "无影响" in text, "impact=none 要译成人话，别把枚举原样印给读者"
    assert "中" in text and "角色字段语义变了" in text
    assert "对比改前后 show 输出" in text, "给了验证方法就要显示出来"


def test_summary_says_side_effects_are_missing_and_how_to_fix() -> None:
    bindings = {
        "inputs": {"bug_id": "22012", "title": "t"},
        "analysis": {"root_cause": "r"},
        "plan": {"changes": [{"file": "a.cc"}]},
    }
    text = render_summary(bindings)
    assert "副作用评估" in text
    assert "**缺失**" in text
    assert "重跑 plan_fix" in text, "只说缺失不说怎么办，等于把问题推回给读报告的人"


# ---- 任务书 -----------------------------------------------------------------


def test_plan_fix_instructions_ask_for_side_effects() -> None:
    wf, _ = load_workflow_def("definitions/bug_fix.yaml")
    text = wf.node("plan_fix").instructions
    assert "side_effects" in text, "任务书不提，agent 就只看 schema 蒙一个空数组"
    assert "impact" in text


def test_apply_fix_must_not_widen_the_blast_radius_on_its_own() -> None:
    wf, _ = load_workflow_def("definitions/bug_fix.yaml")
    text = wf.node("apply_fix").instructions
    assert "side_effects" in text, "apply_fix 要受 plan 的评估面约束"
    assert "plan_fix" in text, "扩面要回到 plan_fix 重新评估"
