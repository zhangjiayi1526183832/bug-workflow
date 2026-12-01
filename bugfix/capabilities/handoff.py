"""交付能力：``handoff.report``。

用户 m14591 第 3 条：改完代码要告诉人「是哪个 git worktree」，好去提交。
放在工作流结尾，让 run 的最后一屏自带这条信息，而不是等人翻节点输出。
"""

from __future__ import annotations

from typing import Any

from ..contracts import CapabilityContext, CapabilityResult, EvidenceType
from .registry import BaseCapability, register

__all__ = ["HandoffReportCapability"]


def _nodes(b: dict[str, Any]) -> dict[str, Any]:
    n = b.get("nodes")
    return n if isinstance(n, dict) else {}


def _out(b: dict[str, Any], key: str) -> dict[str, Any]:
    entry = _nodes(b).get(key)
    if isinstance(entry, dict) and isinstance(entry.get("output"), dict):
        return entry["output"]
    return {}


class HandoffReportCapability(BaseCapability):
    """``handoff.report``：把 worktree / 分支 / 变更清单摆到交付点。"""

    name = "handoff.report"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        b = params.get("bindings")
        if not isinstance(b, dict):
            b = ctx.context if isinstance(ctx.context, dict) else {}
        b = dict(b)

        prep = b.get("repo") if isinstance(b.get("repo"), dict) else _out(b, "prepare_repo")
        diff = b.get("diff") if isinstance(b.get("diff"), dict) else _out(b, "collect_diff")
        applied = b.get("applied") if isinstance(b.get("applied"), dict) else _out(b, "apply_fix")
        res = applied.get("result") if isinstance(applied.get("result"), dict) else applied

        workspace = prep.get("workspace") or ""
        branch = prep.get("branch") or ""
        base = prep.get("base_commit") or ""

        files: list[str] = []
        for f in (res.get("files_changed") or []):
            if isinstance(f, dict):
                files.append(str(f.get("path") or ""))
            elif isinstance(f, str):
                files.append(f)
        files = [f for f in files if f]
        if not files and diff.get("files_changed"):
            files = [f"（未逐个列出，共 {diff['files_changed']} 个文件，见 collect_diff）"]

        lines = ["# 交付说明", ""]
        if workspace:
            lines += [
                "**改动所在 worktree**（去这里提交）：",
                "",
                f"```\n{workspace}\n```",
                "",
                f"- 分支：`{branch or '缺失'}`",
                f"- 基线 commit：`{base or '缺失'}`",
            ]
        else:
            lines += [
                "**改动位置缺失**；需要补充：重跑 prepare_repo 节点取得 worktree 路径。",
            ]
        lines += ["", "**变更文件**：", ""]
        if files:
            lines += [f"- `{f}`" for f in files]
        else:
            lines += ["- （apply_fix 未产出 files_changed，需人工确认改了什么）"]
        if diff.get("stat"):
            lines += ["", f"**diff 统计**：{diff['stat'].strip()}"]
        if diff.get("patch_sha256"):
            lines += [f"**patch sha256**：`{diff['patch_sha256']}`"]
        lines += [
            "",
            "改动**未 commit / 未 push / 未 merge**，等待人工审查后提交。",
            "",
        ]
        text = "\n".join(lines)

        ev = self.save_text(ctx, "handoff.md", text, EvidenceType.REPORT, summary="交付说明")

        if workspace:
            summary = f"改动在 worktree {workspace}（分支 {branch or '?'}），未提交"
        else:
            summary = "改动位置缺失：prepare_repo 未产出 workspace"

        return CapabilityResult(
            ok=bool(workspace),
            summary=summary,
            outputs={
                "workspace": workspace,
                "branch": branch,
                "base_commit": base,
                "files": files,
                "patch_sha256": diff.get("patch_sha256") or "",
                "handoff_artifact": ev.meta["rel_path"],
                "ready_to_commit": bool(workspace and files),
            },
            evidence=[ev],
        )


register(HandoffReportCapability())
