"""``report.summary`` / ``handoff.report`` 的用例。

这两个能力的共同点：**它们不产生新信息，只把已有节点输出摆成一份人能直接用的
文档**。所以用例的重点不是「渲染成功」，而是「该说的地方说了、缺的地方明说」。

踩过的坑写在这里省下次：
- 只断「报告非空」等于没断。空模板也能渲染出非空字符串。
- 只断「包含 bug 号」也不够：bug 号在标题里恒出现，字段缺失时照样命中。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities.handoff import HandoffReportCapability
from bugfix.capabilities.summary import ReportSummaryCapability, render_summary
from bugfix.contracts import CapabilityContext


def _ctx(tmp_path) -> CapabilityContext:
    return CapabilityContext(
        run_id="run_t",
        node_run_id="nr_t",
        node_key="summary",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=tmp_path,
        workdir=tmp_path,
        log=lambda *a, **k: None,
        context={},
    )


FULL = {
    "inputs": {
        "bug_id": "20861",
        "title": "MLAG design: packet loss",
        "component": "MLAG",
        "device": "dut3",
        "version": "9.8.7-fixbug-18897-EC1",
        "description": "在 MLAG 成员口加一个 VLAN，整条链路断。",
    },
    "analysis": {
        "root_cause": "validate_cc_link 把 trunk VLAN 差异误判为致命不一致。",
        "suspected_functions": ["pica/sif/mlag/mlag_mgr.cc:2067 MlagMgr::validate_cc_link"],
        "expected_behavior": "只有被改动的 VLAN 受影响。",
    },
    "plan": {
        "affected_modules": ["MLAG", "MSTP/PVST"],
        "risk": "medium",
        "changes": [{"file": "a.cc", "before": "A1", "after": "A2"}],
        "regression_scope": ["双机 MLAG 单侧加 VLAN"],
        "alternatives_rejected": ["改消费点影响面太大"],
    },
    "applied": {
        "files_changed": [
            {"path": "pica/sif/mlag/mlag_mgr.cc", "summary": "删掉 TYPE_ONE", "lines_added": 7, "lines_removed": 1}
        ]
    },
    "diff": {"stat": "1 file changed", "patch_sha256": "abc123"},
    "verify": {"verdict": "pass"},
    "regression": {"verdict": "pass"},
    "repo": {"workspace": "/srv/w/tree", "branch": "bugfix-run_x", "base_commit": "191f32c"},
}


def test_summary_covers_the_four_sections_the_skill_requires() -> None:
    text = render_summary(FULL)
    for head in ("## 一、问题描述", "## 二、问题根本原因", "## 三、问题影响范围",
                 "## 四、修复代码引入影响范围"):
        assert head in text, f"缺章节 {head}"


def test_summary_carries_root_cause_and_before_after_from_upstream() -> None:
    text = render_summary(FULL)
    assert "validate_cc_link 把 trunk VLAN 差异误判为致命不一致。" in text
    assert "A1" in text and "A2" in text, "改前/改后没进报告"


def test_missing_root_cause_says_what_to_do_instead_of_leaving_blank() -> None:
    b = {**FULL, "analysis": {}}
    text = render_summary(b)
    assert "**缺失**" in text
    assert "重跑 analyze" in text, "只说缺失不说怎么办，等于把问题推回给读报告的人"


def test_missing_files_changed_does_not_render_an_empty_section() -> None:
    b = {**FULL, "applied": {}}
    text = render_summary(b)
    assert "重跑 apply_fix" in text


def test_per_file_line_counts_prefer_the_git_diff_over_the_agent_claim() -> None:
    """一份报告里不能出现两个加删数。

    `apply_fix` 的 `files_changed` 是 Agent 自述，之后人工按「注释从简」精简过
    注释，行数就会和 `collect_diff` 的 git 实算对不上（ISSUE-DIFF-SIDE-EFFECTS-1）。
    单文件场景下一律用 git 实算，保证 §四 的文件清单与 §五 的 diff 统计一致。
    """
    b = {
        **FULL,
        "applied": {"files_changed": [
            {"path": "pica/sif/mlag/mlag_mgr.cc", "summary": "改 flag", "lines_added": 9, "lines_removed": 1}
        ]},
        "diff": {"stat": "pica/sif/mlag/mlag_mgr.cc | 3 ++-", "patch_sha256": "abc123",
                 "files_changed": 1, "insertions": 2, "deletions": 1},
    }
    text = render_summary(b)
    assert "+2/-1" in text, "文件清单没有采用 git 实算的行数"
    assert "+9/-1" not in text, "Agent 自述的旧行数仍在，报告自相矛盾"


def test_multi_file_diff_keeps_the_per_file_breakdown() -> None:
    """多文件时 git 只给总数，逐文件行数仍用 Agent 自述，不能丢。"""
    b = {
        **FULL,
        "applied": {"files_changed": [
            {"path": "a.cc", "summary": "改 A", "lines_added": 3, "lines_removed": 0},
            {"path": "b.cc", "summary": "改 B", "lines_added": 1, "lines_removed": 2},
        ]},
        "diff": {"stat": "2 files changed", "patch_sha256": "abc123",
                 "files_changed": 2, "insertions": 4, "deletions": 2},
    }
    text = render_summary(b)
    assert "+3/-0" in text and "+1/-2" in text


def test_worktree_path_lands_in_the_report() -> None:
    text = render_summary(FULL)
    assert "/srv/w/tree" in text
    assert "bugfix-run_x" in text


def test_capability_writes_artifact_and_reports_bytes(tmp_path) -> None:
    cap = ReportSummaryCapability()
    r = cap.run(_ctx(tmp_path), {"bindings": FULL})
    assert r.ok, r.error
    assert r.outputs["markdown_bytes"] > 1000
    assert r.outputs["suggested_path"] == "bug-reports/bug-20861-fix-summary.md"
    assert r.evidence and r.evidence[0].meta["sha256"]


def test_handoff_names_the_worktree_for_committing(tmp_path) -> None:
    cap = HandoffReportCapability()
    r = cap.run(_ctx(tmp_path), {"bindings": {"nodes": {
        "prepare_repo": {"output": {"workspace": "/srv/w/tree", "branch": "bugfix-run_x", "base_commit": "191f32c"}},
        "collect_diff": {"output": {"stat": "1 file changed", "patch_sha256": "abc"}},
        "apply_fix": {"output": {"result": {"files_changed": [{"path": "pica/x.cc"}]}}},
    }}})
    assert r.ok, r.error
    assert r.outputs["workspace"] == "/srv/w/tree"
    assert r.outputs["ready_to_commit"] is True
    assert r.outputs["files"] == ["pica/x.cc"]


def test_handoff_without_workspace_fails_loudly(tmp_path) -> None:
    """拿不到 worktree 路径时必须失败，不能「交付成功但没说在哪儿提交」。"""
    cap = HandoffReportCapability()
    r = cap.run(_ctx(tmp_path), {"bindings": {"nodes": {}}})
    assert not r.ok
    assert "prepare_repo" in r.summary


def test_without_worktree_the_report_says_it_is_missing() -> None:
    """补这条是因为变异验证抓到了盲区：只测「有路径」时，把缺失分支删掉用例照样绿。"""
    b = {**FULL, "repo": {}}
    text = render_summary(b)
    assert "缺失" in text.split("改动位置")[-1], "没有 worktree 时不能说「改动位置」后面空着"
    assert "prepare_repo" in text


# ---- 生产定义接线：光有能力不接线等于没做（用户 m14591 第 1、3 条）----------


def test_production_definition_generates_the_summary_every_run() -> None:
    """summary 节点必须在 report 之后、handoff 之前，且无条件执行（不能有 when）。"""
    from bugfix.engine.loader import load_workflow_def

    wf, _ = load_workflow_def("definitions/bug_fix.yaml")
    order = list(wf.node_order)
    assert "summary" in order, "生产定义没有 summary 节点，工作流不会出修复总结"
    assert order.index("summary") == order.index("report") + 1
    assert order.index("handoff") == order.index("summary") + 1

    node = wf.node("summary")
    assert node.capability == "report.summary"
    assert node.when is None, "总结是每轮必出，不能加 when 条件"


def test_production_handoff_prints_the_worktree_path() -> None:
    from bugfix.engine.loader import load_workflow_def

    wf, _ = load_workflow_def("definitions/bug_fix.yaml")
    node = wf.node("handoff")
    assert node.capability == "handoff.report", "交付节点必须报 worktree，不能是空 noop"
    assert node.type == "capability"


def test_production_summary_binds_verify_and_regression() -> None:
    """不绑 verify/regression，交付报告会把「跑过了」印成「未运行」。"""
    from bugfix.engine.loader import load_workflow_def

    wf, _ = load_workflow_def("definitions/bug_fix.yaml")
    bindings = wf.node("summary").params["bindings"]
    for key in ("verify", "regression", "repo"):
        assert key in bindings, f"summary 少了 {key} 绑定"


def test_dropping_the_verify_binding_is_what_prints_not_run() -> None:
    """去掉 verify 绑定，「修复验证判定」那行就印成「未运行」——这条绑定确实有用。"""
    from bugfix.capabilities.summary import render_summary

    def line(text: str) -> str:
        return next(x for x in text.split("\n") if "修复验证判定" in x)

    with_verify = render_summary({"inputs": {"bug_id": "1", "title": "t"}, "verify": {"verdict": "pass"}})
    without = render_summary({"inputs": {"bug_id": "1", "title": "t"}})
    assert "pass" in line(with_verify)
    assert "未运行" in line(without)
