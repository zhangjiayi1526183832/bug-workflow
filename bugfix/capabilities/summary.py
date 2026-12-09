"""修复总结能力：``report.summary``。

格式来自 ``picos-bug-summary`` skill（用户 m14591 要求工作流每次都要出这份报告）。
skill 只有 SKILL.md 没有脚本，所以这里把它的五段模板与字段规范落成代码。

与 ``report.generate`` 的区别：那个按 ``report/bug_fix.md`` 模板出**过程报告**
（含复现、门禁判定、未验证项），这个出**交付报告**（问题描述/根因/影响范围/
引入影响四段，供团队归档与代码审查）。两者互补，不是替代。
"""

from __future__ import annotations

import re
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


_IMPACT_TEXT = {
    "none": "无影响",
    "low": "低",
    "medium": "中",
    "high": "高",
}


def _side_effect_bullets(items: Any) -> str:
    """渲染 plan.side_effects：每条都要带影响判定与理由，空数组当缺失处理。"""
    if not isinstance(items, (list, tuple)) or not items:
        return _missing("副作用评估", "重跑 plan_fix 节点，在 side_effects 里逐条评估")

    rendered: list[str] = []
    for item in items:
        if isinstance(item, dict):
            behavior = str(item.get("behavior") or "（未说明波及面）")
            impact = _IMPACT_TEXT.get(str(item.get("impact") or ""), "未判定")
            reason = str(item.get("reason") or "（未说明依据）")
            line = f"- {behavior} · 影响：{impact} — {reason}"
            check = item.get("check")
            if check:
                line += f"（验证：{check}）"
            rendered.append(line)
        else:
            rendered.append(f"- {item}")
    return "\n".join(rendered)


#: 「自测过程」整节最多多少行。一次修 bug 会在设备上敲几十条命令，
#: 全贴上报告就是几百行，读者找不到「修好没修好」那几行。超出后保留头尾、
#: 省略中间并注明去哪看全文，不静默丢。
#:
#: 取 400 而不是更小的值：bug 22236 三轮 delete/rollback 的会话在去重之后
#: 仍有 317 行，120 行会把中间两轮整段裁掉——而被裁掉的正是「每轮都能恢复」
#: 这条结论的证据。这里只防病态输入（几百条命令），
#: 不替脚本决定哪些轮次值得看。
_MAX_TOTAL_LINES = 400

#: 会话里「提示符 + 命令」那一行（``admin@dut3> show version``）。去重时靠它把
#: 一段会话里敲过的所有命令都留下，而只丢掉回显。
_RE_PROMPT_LINE = re.compile(r"^admin@\S+\s*[>#]\s*\S")


#: 「初始配置」段最多多少行。设备配置动辄几百行，整段贴进来会把自测过程挤到
#: 报告末尾；超出后截断并指向产物，而不是静默丢。
_MAX_INITIAL_CONFIG_LINES = 200


def _render_initial_config(initial: Any) -> str:
    """把部署后、自测前的设备配置渲染成「初始配置」段。

    用户的要求是报告里先给「自测开始前设备是什么样」，再给自测过程——
    缺了这一段，读报告的人只能从过程里反推现场。

    取不到时明写缺什么、怎么补：留空会让人误以为设备本来就是无配置。
    """
    text = str(initial or "").strip("\n")
    if not text.strip():
        return (
            "**缺失**：本次没有取到设备初始配置。"
            "需要补充：确认 bug_input 给了 device 或 device_host 后重跑 "
            "capture_initial_config 节点，或手工贴上 `show | display set` 的输出。"
        )
    body = text.split("\n")
    if len(body) > _MAX_INITIAL_CONFIG_LINES:
        omitted = len(body) - _MAX_INITIAL_CONFIG_LINES
        body = body[:_MAX_INITIAL_CONFIG_LINES] + [
            f"（其余 {omitted} 行省略，完整输出见 capture_initial_config 的产物）"
        ]
    return "\n".join(["```text", *body, "```"])


def _render_steps(verify: dict[str, Any], regression: dict[str, Any]) -> str:
    """把 verify / regression 节点里的设备会话渲染成「自测过程」。

    用户 m01011 第 3 条：报告里要能看到「初始状态 → 下了哪些命令 → show 到什么」。
    用户 m01653 纠正过方向：要的是**设备上真实的输入输出**，不是脚本自己打的摘要。
    用户 m02439 / m02445 又收紧了形态：「只需要自测过程的代码块」——一个块就够，
    不要每个会话一个块，也不要 CASE 清单和「合计 N 例」。

    所以产出是**一个** ```text 块：按设备分节（``----- dut4 -----``），把两个套件
    的会话按出现顺序接起来。判定行、脚本说明行都不再进报告——判定在上一行的
    「修复验证判定 / 回归判定」里已经说了，重复只会把设备交互淹掉。

    两个套件都抽不到会话时明确写缺什么、怎么补，不空着也不假装有。
    """
    sessions: list[dict[str, str]] = []
    for node in (verify, regression):
        if not isinstance(node, dict):
            continue
        steps = node.get("steps")
        if not isinstance(steps, (list, tuple)):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            if str(step.get("kind") or "").strip().lower() != "session":
                continue
            text = str(step.get("text") or "").strip("\n")
            if text.strip():
                sessions.append(
                    {"device": str(step.get("device") or "").strip(), "text": text}
                )

    if sessions:
        # 先拼成 (设备, 行) 的扁平序列，再决定怎么裁。
        #
        # 同一条命令的输出完全相同时只留第一次：bug 22236 的 verify 脚本每轮都
        # show running-config，8 次里 6 次一模一样（366 行），把整节配额吃光，
        # 真正要看的三轮 delete/rollback 证据反被挤进「中间省略」。
        # 用 (设备, 整段文本) 判重——只比命令名不够，同一条 show 前后输出是会变的。
        flat: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in sessions:
            text_lines = item["text"].split("\n")
            key = (item["device"], item["text"])
            if key in seen:
                # 保留**命令本身**，回显换成一行说明。一段会话可能敲了好几条命令
                # （configure → delete mlag → commit → exit），只留第一行会把真正
                # 的动作丢掉——bug 22236 第二轮起就只剩 `configure`，
                # 「这轮到底删了什么、回滚了没」在报告里看不见。
                cmds = [ln for ln in text_lines if _RE_PROMPT_LINE.match(ln)]
                flat.extend((item["device"], c) for c in (cmds or text_lines[:1]))
                flat.append(
                    (
                        item["device"],
                        f"（与上面同一条命令的输出相同，省略 {len(text_lines) - len(cmds)} 行）",
                    )
                )
                continue
            seen.add(key)
            for text_line in text_lines:
                flat.append((item["device"], text_line))

        # 整节有总行数上限：一次修 bug 会在设备上敲几十条命令，全贴上就是几百行，
        # 读者反而找不到「修好没修好」那几行。
        #
        # 裁的时候**保留头尾**，不能只留前面：开头是「改之前什么样」，结尾才是
        # 「改完什么样」——恰恰是判断修没修好的两个关键点。中间省略并注明去哪看全文。
        if len(flat) > _MAX_TOTAL_LINES:
            head_n = _MAX_TOTAL_LINES * 2 // 5
            tail_n = _MAX_TOTAL_LINES - head_n
            omitted = len(flat) - head_n - tail_n
            flat = (
                flat[:head_n]
                + [("", f"（中间省略 {omitted} 行，完整输入输出见 test.log 产物）")]
                + flat[-tail_n:]
            )

        lines = ["```text"]
        last_dev = None
        for dev, text_line in flat:
            # 设备变化时打分节标题；省略行（dev 为空）不打断分节状态。
            if dev and dev != last_dev:
                if len(lines) > 1 and lines[-1].strip():
                    lines.append("")
                lines.append(f"----- {dev} -----")
                last_dev = dev
            lines.append(text_line)
        lines.append("```")
        # 分节标题后紧跟空行会让块内出现连续空行，压一下
        cleaned: list[str] = []
        for line in lines:
            if not line.strip() and cleaned and not cleaned[-1].strip():
                continue
            cleaned.append(line)
        return "\n".join(cleaned)

    # 明确区分「跑过但脚本没打设备会话」与「压根没跑」，避免误判成「没做自测」
    ran = [
        name
        for name, node in (("修复验证", verify), ("回归验证", regression))
        if isinstance(node, dict) and node.get("verdict")
    ]
    if ran:
        return (
            f"**缺失**：{'、'.join(ran)}已执行（判定见上），但用例脚本没有输出设备会话。"
            "需要补充：让用例脚本把真实的设备交互夹在"
            "`===== CLI SESSION <设备> =====` 与 `===== END CLI SESSION =====` 之间打印；"
            "老脚本不打标记也可以——只要把设备回显原样打印出来（含 `admin@<设备>>` 提示符），"
            "报告同样能还原出「敲了什么、回了什么」。"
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
    initial_config = b.get("initial_config") or ""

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
    side_effects = _side_effect_bullets(plan.get("side_effects"))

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
    A("**副作用评估**：")
    A("")
    A(side_effects)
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
    A("### 初始配置")
    A("")
    A(_render_initial_config(initial_config))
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
