"""报告能力：``report.generate``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §8.6；`docs/TEAM_SPEC.md` §3 规则 1；
`report/bug_fix.md`（已存在的模板，本能力只负责渲染，不改模板）。

三条设计约束：

1. **内容只能来自上游节点的真实输出。**
   bindings 由调用方（YAML 的 report 节点）从 ``nodes.<key>.output`` 里取。
   本能力不做任何「编一个合理根因」的补全——那会让报告变成不可信文档。

2. **缺字段必须显式说「缺失 + 需要补充什么」，不填占位符。**
   模板自己已经给每个区块写了缺失分支；而模板覆盖不到的键（例如上游某节点
   压根没产出），这里统一收集成 ``missing`` 列表并注入 ``unverified``，
   让报告第 9 节「未验证项」把它们列出来。

3. **渲染必须容忍未定义变量。**
   模板里大量 ``{% if analysis and ... %}`` / ``is defined``，如果 Jinja2 用
   StrictUndefined，遇到缺字段会直接抛异常，整个报告节点失败——那等于
   "因为信息不全所以不出报告"，与「报告要指出缺什么」的目标正好相反。
   所以用 ChainableUndefined：缺失的链式属性取到空值，但仍在 missing 里报出来。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from .registry import BaseCapability, register

__all__ = ["DEFAULT_TEMPLATE", "ReportGenerateCapability"]

#: 内置兜底模板。为什么要有它：
#: 模板文件可能被删/路径配错。这时宁可输出一份结构完整的「最小报告」并明确
#: 说明模板缺失，也不要让整个报告节点失败、让人拿不到任何东西。
DEFAULT_TEMPLATE = """# Bug 修复报告 · #{{ inputs.bug_id }}

> 模板文件缺失，以下为内置兜底结构。需要补充：恢复 `{{ template_name }}` 模板文件。

## 1. 缺陷信息

- 缺陷号：{{ inputs.bug_id or '缺失' }}
- 标题：{{ inputs.title or '缺失' }}
- 组件：{{ inputs.component or '缺失：需补充 Bugzilla Component' }}

## 2. 问题根本原因

{% if analysis and analysis.root_cause %}{{ analysis.root_cause }}{% else %}**缺失**：分析节点未产出根因结论。需要补充：重新运行 analyze 节点或人工确认根因。{% endif %}

## 3. 修复方案

{% if plan and plan.rationale %}{{ plan.rationale }}{% else %}**缺失**：修复方案节点未产出方案。需要补充：重新运行 plan_fix 或人工制定方案。{% endif %}

## 4. 验证与回归

- 修复验证判定：{{ verify.verdict if verify else '缺失' }}
- 回归判定：{{ regression.verdict if regression else '缺失' }}

## 5. 未验证项

{% for u in unverified %}- {{ u }}
{% else %}- 无。
{% endfor %}

*报告生成时间：{{ generated_at }}*
"""

#: 模板解析失败/找不到时用来判断「是不是路径问题」的候选根目录数量上限。
_MAX_TEMPLATE_BYTES = 4 * 1024 * 1024


def _build_environment():
    """构造 Jinja2 环境。

    延迟 import：jinja2 是项目依赖（已装在 .venv 里），但 import 失败时要给出
    明确的 failure 而不是让模块 import 期崩掉整套能力注册。
    """
    from jinja2 import Environment, StrictUndefined, Undefined
    from jinja2.exceptions import UndefinedError

    class ChainableUndefined(Undefined):
        """给缺失的链式属性返回自身而不是抛异常。

        Jinja2 3.x 自带同名类；这里显式声明一份是为了照抄它的语义同时
        不被版本差异影响（3.0 之前没有 ChainableUndefined）。
        """

        def __getattr__(self, name: str):
            if name.startswith("__"):
                raise AttributeError(name)
            return self

        def __getitem__(self, key):
            return self

        def __call__(self, *args: Any, **kwargs: Any) -> "ChainableUndefined":
            return self

        def __str__(self) -> str:
            return ""

        def __iter__(self):
            return iter(())

        def __bool__(self) -> bool:
            return False

        def __len__(self) -> int:
            return 0

    _ = (StrictUndefined, UndefinedError)  # 保留 import 以便将来切换严格模式
    env = Environment(
        autoescape=False,  # Markdown 输出，不需要 HTML 转义
        undefined=ChainableUndefined,
        keep_trailing_newline=True,
        trim_blocks=False,
        lstrip_blocks=False,
    )
    return env


def _template_candidates(raw: str) -> list[Path]:
    """把 params.template 解析成若干候选路径。

    §8.6 里 template 写作 ``report/bug_fix.md``（相对仓库根）。
    但 relative-to-what 没规定，所以按「越具体越优先」列候选：
      1. 绝对路径直接用；
      2. 相对当前进程 cwd；
      3. 相对本模块所在仓库根（bugfix/capabilities/../../）；
      4. 相对 ctx.artifact_dir 的上一级（某些部署把 report/ 放在数据目录旁）。
    """
    p = Path(raw)
    if p.is_absolute():
        return [p]
    here = Path(__file__).resolve()
    repo_root = here.parent.parent.parent  # bugfix/capabilities/x.py -> 仓库根
    out = [Path.cwd() / p, repo_root / p]
    # bugfix 包的上一级再试一次（源码布局与安装布局不同都会命中一个）
    out.append(repo_root.parent / p)
    return out


def _read_text(path: Path, limit: int = _MAX_TEMPLATE_BYTES) -> str:
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError(f"模板过大（{len(data)} 字节 > 上限 {limit}）")
    return data.decode("utf-8")


#: 每个区块「缺了它就无法下结论」的必需键。用于把缺失项写进未验证列表。
_REQUIRED_BLOCKS: tuple[tuple[str, str], ...] = (
    ("inputs", "缺陷输入（bug_input）"),
    ("analysis", "分析结论（nodes.analyze.output）"),
    ("plan", "修复方案（nodes.plan_fix.output）"),
    ("applied", "实际改动（nodes.apply_fix.output）"),
    ("verify", "修复验证结果（nodes.verify_fix.output）"),
    ("regression", "回归结果（nodes.regression.output）"),
)

#: 每个区块里「决定了报告可信度」的关键字段，缺了要单独点名。
_KEY_FIELDS: dict[str, tuple[str, ...]] = {
    "inputs": ("bug_id", "title", "component", "version", "device"),
    "analysis": ("root_cause",),
    "plan": ("rationale", "side_effects"),
    "verify": ("verdict",),
    "regression": ("verdict",),
}


def _collect_missing(bindings: dict[str, Any]) -> list[str]:
    """收集「缺失 + 需要补充什么」清单。这是报告诚实性的机械保障。"""
    missing: list[str] = []
    for block, label in _REQUIRED_BLOCKS:
        value = bindings.get(block)
        if value in (None, "", {}, []):
            missing.append(f"{label} 缺失；需要补充：重跑对应节点或人工提供该节点输出")
            continue
        if not isinstance(value, dict):
            continue
        for field in _KEY_FIELDS.get(block, ()):
            if value.get(field) in (None, ""):
                missing.append(
                    f"{label} 的字段 `{field}` 缺失；需要补充："
                    f"在 {block} 节点输出里补上该字段"
                )
    return missing


def _count_evidence(bindings: dict[str, Any]) -> int | None:
    """统计报告覆盖的证据条数：优先用调用方给的，其次数 nodes.*.output 里的证据引用。"""
    raw = bindings.get("evidence_total")
    if isinstance(raw, int):
        return raw
    nodes = bindings.get("nodes")
    if not isinstance(nodes, dict):
        return None
    total = 0
    for entry in nodes.values():
        if not isinstance(entry, dict):
            continue
        output = entry.get("output")
        if not isinstance(output, dict):
            continue
        total += len(output.get("evidence") or [])
    return total or None


class ReportGenerateCapability(BaseCapability):
    """``report.generate``：用 Jinja2 渲染 Markdown 报告并归档。

    in:
        template   str  模板路径（默认 ``report/bug_fix.md``）
        bindings   dict 渲染上下文；典型是 {inputs, analysis, plan, applied,
                        build, deploy, verify, regression, repro, nodes}
        add_missing bool 是否把缺失字段自动并入 unverified（默认 True）
        evidence_total int 调用方已知的证据总数（可选）

    out:
        markdown_artifact_id  str  报告 rel_path（引擎随后回填 DB id）
        markdown_sha256       str
        markdown_bytes        int
        summary               str
        missing               list[str]  缺失项清单
        template              str  实际使用的模板路径（或 "<builtin>"）
        template_fallback     bool 是否用了内置兜底模板
        generated_at          str  ISO8601 时间戳
    """

    name = "report.generate"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        template_raw = params.get("template") or "report/bug_fix.md"
        template_name = str(template_raw)

        bindings_in = params.get("bindings")
        if bindings_in is None:
            # 允许直接把整个 context 当 bindings（§8.6 "bindings = whole context"）
            bindings_in = ctx.context or {}
        if not isinstance(bindings_in, dict):
            return CapabilityResult.failure(
                "BAD_BINDINGS",
                f"params.bindings 必须是 dict，实际是 {type(bindings_in).__name__}",
                retryable=False,
            )

        bindings: dict[str, Any] = dict(bindings_in)
        # nodes / inputs 若没显式给，从 ctx.context 兜一层（引擎把上游输出放这儿）
        for key in ("nodes", "inputs"):
            if key not in bindings and isinstance(ctx.context, dict):
                if key in ctx.context:
                    bindings[key] = ctx.context[key]

        generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        bindings.setdefault("generated_at", generated_at)

        missing = _collect_missing(bindings)
        if params.get("add_missing", True):
            # 把缺失项并入 unverified：模板第 9 节会逐条列出，
            # 这样「缺什么」永远出现在报告正文里，而不是只留在节点输出中。
            existing = bindings.get("unverified")
            merged: list[str] = []
            if isinstance(existing, (list, tuple)):
                merged.extend(str(x) for x in existing)
            for item in missing:
                if item not in merged:
                    merged.append(item)
            if merged:
                bindings["unverified"] = merged

        evidence_total = _count_evidence(bindings)
        if evidence_total is not None:
            bindings.setdefault("evidence_total", evidence_total)

        # ---- 选模板：先找文件，找不到才用内置兜底
        env = _build_environment()
        source: str | None = None
        used_template = ""
        fallback = False
        notes: list[str] = []

        for cand in _template_candidates(template_name):
            if cand.is_file():
                try:
                    source = _read_text(cand)
                    used_template = str(cand)
                    break
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    notes.append(f"读取模板 {cand} 失败: {exc}")

        if source is None:
            fallback = True
            used_template = "<builtin>"
            source = DEFAULT_TEMPLATE
            notes.append(
                f"未找到模板 {template_name}（已尝试 "
                f"{', '.join(str(c) for c in _template_candidates(template_name))}），"
                f"改用内置兜底模板；需要补充：恢复该模板文件"
            )
            ctx.log_warn(notes[-1])

        # ---- 渲染
        try:
            template = env.from_string(source)
            markdown = template.render(**bindings)
        except Exception as exc:  # noqa: BLE001 - Jinja2 的异常层级随版本变化
            # 渲染失败不能静默降级成空报告：那会让「报告生成成功」变成谎言。
            return CapabilityResult.failure(
                "RENDER_FAILED",
                f"渲染模板 {used_template} 失败: {type(exc).__name__}: {exc}",
                retryable=False,
                template=used_template,
                template_fallback=fallback,
            )

        if not markdown.strip():
            return CapabilityResult.failure(
                "EMPTY_REPORT",
                f"模板 {used_template} 渲染结果为空；需要补充：检查模板内容与 bindings",
                retryable=False,
                template=used_template,
            )

        ev = self.save_text(
            ctx,
            "bug_fix_report.md",
            markdown,
            EvidenceType.REPORT,
            summary="Bug 修复报告（Markdown）",
            meta={
                "template": used_template,
                "template_fallback": fallback,
                "missing_count": len(missing),
                "generated_at": generated_at,
            },
        )

        head = next((ln.strip() for ln in markdown.splitlines() if ln.strip()), "")
        outputs: dict[str, Any] = {
            "markdown_artifact_id": ev.meta["rel_path"],
            "markdown_sha256": ev.meta["sha256"],
            "markdown_bytes": ev.meta["bytes"],
            "summary": head or f"报告 {ev.meta['rel_path']}",
            "missing": missing,
            "template": used_template,
            "template_fallback": fallback,
            "generated_at": generated_at,
            "notes": notes,
        }

        summary = f"已生成报告 {ev.meta['rel_path']}（{ev.meta['bytes']} 字节"
        summary += f"，{len(missing)} 项缺失）" if missing else "）"
        if fallback:
            summary += "；注意：使用了内置兜底模板"

        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[ev])


register(ReportGenerateCapability())
