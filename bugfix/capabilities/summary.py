"""修复总结能力：``report.summary``。

格式来自 ``picos-bug-summary`` skill（用户 m14591 要求工作流每次都要出这份报告）。
skill 只有 SKILL.md 没有脚本，所以这里把它的五段模板与字段规范落成代码。

与 ``report.generate`` 的区别：那个按 ``report/bug_fix.md`` 模板出**过程报告**
（含复现、门禁判定、未验证项），这个出**交付报告**（问题描述/根因/影响范围/
引入影响四段，供团队归档与代码审查）。两者互补，不是替代。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..contracts import CapabilityContext, CapabilityResult, EvidenceType
from .registry import BaseCapability, register

__all__ = ["ReportSummaryCapability", "render_summary"]


def _s(value: Any, default: str = "缺失") -> str:
    if value is None or value == "" or value == [] or value == {}:
        return default
    return str(value)


def _missing(label: str, what: str) -> str:
    return f"**缺失**：{label}；需要补充：{what}"


def _bullets(items: Any, empty: str) -> str:
    if not isinstance(items, (list, tuple)) or not items:
        return empty
    return "\n".join(f"- {x}" for x in items)


#: 自测过程里各类步骤的中文标签。认不出的原样显示（宁可露出英文也别编）。
_STEP_KIND_ZH = {
    "prepare": "准备",
    "baseline": "基线",
    "state": "状态",
    "trigger": "触发",
    "rollback": "回滚",
    "pass": "通过",
    "fail": "失败",
    "skip": "跳过",
    "session": "会话",
    "truncated": "截断",
}


def _suite_label(suite: Any) -> str:
    """把 suite 折成一行可读的套件名。

    suite 可能是字符串、也可能是命令列表（test 能力按 argv 存）——直接 str()
    会在报告里印出 ``['/path/python.exe', '-E', 'x.py']``，读者看到一坨带引号的
    列表。取列表最后一项的 basename 最接近「用户认得的那个脚本名」。
    """
    if isinstance(suite, str):
        return suite.strip() or "未记录套件"
    if isinstance(suite, (list, tuple)) and suite:
        last = str(suite[-1])
        return last.replace("\\", "/").rsplit("/", 1)[-1] or last
    return "未记录套件"


def _render_steps(verify: dict[str, Any], regression: dict[str, Any]) -> str:
    """把 verify / regression 节点里的 steps 渲染成「自测过程」清单。

    用户 m01011 第 3 条：报告里要能看到「初始状态 → 下了哪些命令 → show 到什么」，
    不用太详细，重要的操作过程就行。全量日志另有产物留存，这里只给骨架。

    两个套件都抽不到步骤时明确写「本次未提供过程记录」并说明原因，
    不空着、也不假装有——空章节最容易被误读成「没做自测」。
    """
    blocks: list[str] = []
    for title, node in (("修复验证", verify), ("回归验证", regression)):
        if not isinstance(node, dict):
            continue
        steps = node.get("steps")
        if not isinstance(steps, (list, tuple)) or not steps:
            continue
        lines = [f"**{title}**（`{_suite_label(node.get('suite'))}`）", ""]
        for step in steps:
            if not isinstance(step, dict):
                continue
            kind = str(step.get("kind") or "").strip().lower()
            text = str(step.get("text") or "").strip()
            if not text:
                continue
            if kind == "session":
                # 设备会话原样放：读者要能一眼看出敲了什么、交换机回了什么。
                dev = str(step.get("device") or "").strip()
                lines.append(f"```text{(' ' + dev) if dev else ''}")
                lines.extend(text.split("\n"))
                lines.append("```")
                lines.append("")
                continue
            label = _STEP_KIND_ZH.get(kind)
            lines.append(f"- `[{label}]` {text}" if label else f"- {text}")
        lines.append("")
        if node.get("total") is not None:
            lines.append(
                f"合计 {node.get('total')} 例：通过 {node.get('passed')}，"
                f"失败 {node.get('failed')}，跳过 {node.get('skipped')}"
            )
            lines.append("")
        blocks.append("\n".join(lines))

    if blocks:
        return "\n".join(blocks).rstrip()

    # 明确区分「脚本没打标记」与「压根没跑」，避免读者误判
    ran = [
        name
        for name, node in (("修复验证", verify), ("回归验证", regression))
        if isinstance(node, dict) and node.get("verdict")
    ]
    if ran:
        return (
            f"**缺失**：{'、'.join(ran)}已执行（判定见上），但用例脚本没有输出过程记录。"
            "需要补充：让用例脚本把真实的设备交互夹在"
            "`===== CLI SESSION <设备> =====` 与 `===== END CLI SESSION =====` 之间打印，"
            "报告会把这段原文贴进本节；`PASS CASE`/`FAIL CASE` 行也会一并收进来。"
        )
    return "**缺失**：本次没有可用的测试节点输出。需要补充：重跑 verify_fix / regression。"


def render_summary(b: dict[str, Any]) -> str:
    """按 picos-bug-summary 的模板渲染。b 是 bindings。"""
    inp = b.get("inputs") or {}
    ana = b.get("analysis") or {}
    plan = b.get("plan") or {}
    applied = b.get("applied") or {}
    diff = b.get("diff") or {}
    verify = b.get("verify") or {}
    regression = b.get("regression") or {}
    repo = b.get("repo") or {}

    bug_id = _s(inp.get("bug_id"), "未知")
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")

    files = applied.get("files_changed") or []
    if isinstance(files, list) and files and isinstance(files[0], dict):
        # 行数优先用 collect_diff 的 git 实算：apply_fix 的 files_changed 是 Agent
        # 自述，事后被人工微调（如按注释从简原则精简注释）就会和 §五 的 diff 统计
        # 打架，一份报告里出现两个加删数。ISSUE-DIFF-SIDE-EFFECTS-1。
        real_lines = None
        if diff.get("files_changed") == 1 and len(files) == 1:
            real_lines = (diff.get("insertions"), diff.get("deletions"))
        files_txt = "\n".join(
            f"- `{f.get('path', '?')}`（{f.get('summary', '')}；"
            f"+{real_lines[0] if real_lines else f.get('lines_added', 0)}"
            f"/-{real_lines[1] if real_lines else f.get('lines_removed', 0)}）"
            for f in files
        )
    else:
        files_txt = _bullets(files, "")

    root_cause = ana.get("root_cause")
    locate = ana.get("suspected_functions") or ana.get("suspected_files")
    expected = ana.get("expected_behavior")

    before = after = ""
    for ch in plan.get("changes") or []:
        if isinstance(ch, dict) and ch.get("before") is not None:
            before = str(ch.get("before"))
            after = str(ch.get("after"))
            break

    scope_bullets = _bullets(plan.get("regression_scope"), "（未给出回归范围）")
    rejected = _bullets(plan.get("alternatives_rejected"), "（未记录否决方案）")

    verdict = verify.get("verdict") or "未运行"
    reg_verdict = regression.get("verdict") or "未运行"
    stat = diff.get("stat")
    patch_sha = diff.get("patch_sha256")

    lines: list[str] = []
    A = lines.append
    A(f"# Bug #{bug_id} 修复总结报告")
    A("")
    A(f"> 生成时间: {now}")
    A(f"> 设备型号: {_s(inp.get('model') or inp.get('device'), '缺失：需补充设备型号')}")
    A(f"> 软件版本: {_s(inp.get('version'), '缺失：需补充 Software Version')}")
    A(f"> 组件: {_s(inp.get('component'), '缺失：需补充 Bugzilla Component')}")
    A("")
    A("---")
    A("")
    A("## 一、问题描述")
    A("")
    if inp.get("description"):
        A(f"**环境**：{_s(inp.get('device'), '缺失设备')}，软件版本 "
          f"{_s(inp.get('version'), '缺失')}，{_s(inp.get('component'), '')} 场景。")
        A("")
        A(f"**现象**：{inp.get('description')}")
    else:
        A(_missing("问题描述", "在 bug_input.description 里给出环境/操作/现象/预期"))
    A("")
    A(f"**预期**：{_s(expected, '缺失：需在 analyze_result.expected_behavior 给出')}")
    A("")
    A("---")
    A("")
    A("## 二、问题根本原因")
    A("")
    A(f"**根因**：{_s(root_cause, _missing('根因', '重跑 analyze 节点'))}")
    A("")
    A(f"**定位**：{_bullets(locate, '缺失：需在 analyze_result.suspected_functions 给出')}")
    if before or after:
        A("")
        A("**改前**：")
        A("```")
        A(before)
        A("```")
        A("**改后**：")
        A("```")
        A(after)
        A("```")
    A("")
    A("---")
    A("")
    A("## 三、问题影响范围")
    A("")
    A(f"**受影响功能**：{_s(', '.join(plan.get('affected_modules') or []) or None, '缺失：需在 plan_fix_result.affected_modules 给出')}")
    A("")
    A(f"**风险等级**：{_s(plan.get('risk'), '缺失')}")
    A("")
    A("---")
    A("")
    A("## 四、修复代码引入影响范围")
    A("")
    A("**修改内容**：")
    A("")
    A(files_txt or _missing("改动清单", "重跑 apply_fix 节点"))
    A("")
    A(f"**回归要求**：")
    A("")
    A(scope_bullets)
    A("")
    A("**考虑过但否决的方案**：")
    A("")
    A(rejected)
    A("")
    A("---")
    A("")
    A("## 五、验证与交付")
    A("")
    A(f"- 修复验证判定：{verdict}")
    A(f"- 回归判定：{reg_verdict}")
    A(f"- diff 统计：{_s(stat, '缺失')}")
    A(f"- patch sha256：{_s(patch_sha, '缺失')}")
    A("")
    A("### 自测过程")
    A("")
    A(_render_steps(verify, regression))
    A("")
    A("**改动位置**（提交代码用这个 worktree）：")
    A("")
    A(f"- worktree：`{_s(repo.get('workspace'), '缺失：重跑 prepare_repo')}`")
    A(f"- 分支：`{_s(repo.get('branch'), '缺失')}`")
    A(f"- 基线 commit：`{_s(repo.get('base_commit'), '缺失')}`")
    A("")
    A("改动**未 commit / 未 push / 未 merge**，等待人工审查后提交。")
    A("")
    return "\n".join(lines)


class ReportSummaryCapability(BaseCapability):
    """``report.summary``：出 picos-bug-summary 格式的交付报告。"""

    name = "report.summary"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        b = params.get("bindings")
        if not isinstance(b, dict):
            b = ctx.context if isinstance(ctx.context, dict) else {}
        b = dict(b)
        for key in ("inputs", "nodes"):
            if key not in b and isinstance(ctx.context, dict) and key in ctx.context:
                b[key] = ctx.context[key]
        if "repo" not in b and isinstance(ctx.context, dict):
            nodes = ctx.context.get("nodes") or {}
            prep = nodes.get("prepare_repo") or {}
            if isinstance(prep, dict) and isinstance(prep.get("output"), dict):
                b["repo"] = prep["output"]

        try:
            markdown = render_summary(b)
        except Exception as exc:  # noqa: BLE001
            return CapabilityResult.failure(
                "RENDER_FAILED",
                f"渲染修复总结失败: {type(exc).__name__}: {exc}",
                retryable=False,
            )

        inp = b.get("inputs") or {}
        bug_id = _s(inp.get("bug_id"), "unknown")
        name = f"bug-{bug_id}-fix-summary.md"

        ev = self.save_text(
            ctx, name, markdown, EvidenceType.REPORT, summary="Bug 修复总结报告"
        )
        out = {
            "markdown_artifact_id": ev.meta["rel_path"],
            "markdown_sha256": ev.meta["sha256"],
            "markdown_bytes": ev.meta["bytes"],
            "suggested_path": f"bug-reports/{name}",
            "bug_id": bug_id,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        return CapabilityResult(
            ok=True,
            summary=f"已生成修复总结 {ev.meta['rel_path']}（{ev.meta['bytes']} 字节）",
            outputs=out,
            evidence=[ev],
        )


register(ReportSummaryCapability())
