"""诊断能力：``diag.collect``。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §6（「失败不默认调 AI，先收集证据」）、
§8.6（接口）、V1 §7（Diagnostic Capability：收集日志、抓包、命令输出和故障证据）。

核心语义有两条，其余实现细节都为它们服务：

1. **单条命令失败不中断**。诊断本来就是去查一个已经不正常的环境，希望每条
   ``show tech`` / ``dmesg`` 都成功是不现实的。如果第一条失败就返回，剩下的
   证据全丢，analyze 下一轮只能靠猜。所以这里逐条跑、逐条记，最后汇总。

2. **「收不到」和「收到了失败信息」必须分开**。设备连不上（ssh 层就断了）
   的话，汇总 artifact 里写的「没有日志」会被人误读成「设备上没有异常」。
   因此把失败分成 ``unreachable``（基础设施问题，整体 failure + retryable）
   和 ``command_failed``（命令自己返回非 0，是证据，节点照常成功）。

出参里的 ``artifacts`` 是**逐个 item 一条 EvidenceRef**（设计 §8.6 的
``{artifacts: [...], summary}``），这样门禁的 ``required_evidence_types`` 能按
类型检查，analyze 也能只挑自己需要的日志看。
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceRef,
    EvidenceType,
)
from ._exec import ExecError, ExecResult
from .net import (
    failure_result,
    looks_like_infra_failure,
    normalise_steps,
    resolve_runner,
    resolve_timeout,
)
from .registry import BaseCapability, register

__all__ = [
    "COLLECT_SUMMARY_FILE",
    "DEFAULT_DIAG_ITEMS",
    "DiagCollectCap",
    "ITEM_KINDS",
]

#: 汇总 artifact 的名字。单独一个常量，方便测试和下游按名引用。
COLLECT_SUMMARY_FILE = "diag_summary.json"

#: 设计 §8.6 列出的四类 item 名，各自对应一条默认只读命令。
#: 命令只是**缺省值**：真实命令随 PicOS 版本变化，调用方用 ``items`` 覆盖即可
#: （V1 §10：定义层引用接口，不把具体命令写进代码逻辑）。
DEFAULT_DIAG_ITEMS: dict[str, str] = {
    "show_tech": "show tech-support",
    "logs": "cat /var/log/messages",
    "core_dump": "ls -l /var/crash",
    "counters": "show interface counters",
}

#: item 种类 → evidence 类型。core_dump 是文件清单，归到 LOG（没有更贴切
#: 的类型，且门禁多半只要求 log/cli_output）。
ITEM_KINDS: dict[str, EvidenceType] = {
    "show_tech": EvidenceType.CLI_OUTPUT,
    "logs": EvidenceType.LOG,
    "core_dump": EvidenceType.LOG,
    "counters": EvidenceType.CLI_OUTPUT,
}

#: 单条诊断命令的兜底超时（show tech 可能很慢，缺省给足）。
_ITEM_DEFAULT_TIMEOUT = 120


def _normalise_items(
    raw: Any, *, default_timeout: int
) -> list[dict[str, Any]]:
    """把 ``items`` 归一化成 ``[{"name", "command", "timeout_sec", "kind"}]``。

    接受三种写法：
      - 字符串列表 ``["show tech-support", "cat /var/log/messages"]`` —— item 名
        从命令首词推不出来，用序号命名，够用且不误导；
      - 映射列表 ``[{name, command, timeout_sec, kind}]`` —— 设计 §8.6 的形态；
      - 字符串列表里出现四类已知 item 名（``show_tech`` 等）—— 用内置默认命令。

    默认为空时回退到 ``DEFAULT_DIAG_ITEMS``：诊断能力被调用就是为了收证据，
    空参数返回空结果没有任何价值，不如按四类标准件收一遍。
    """
    kind_set = set(DEFAULT_DIAG_ITEMS)
    entries: list[Any]

    if raw is None:
        entries = list(DEFAULT_DIAG_ITEMS)
    elif isinstance(raw, (str, dict)):
        entries = [raw]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        return []

    items: list[dict[str, Any]] = []
    for index, entry in enumerate(entries, start=1):
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            if text in kind_set:
                # 已知 item 名 → 用内置默认命令
                items.append(
                    {
                        "name": text,
                        "kind": text,
                        "command": DEFAULT_DIAG_ITEMS[text],
                        "timeout_sec": default_timeout,
                    }
                )
            else:
                items.append(
                    {
                        "name": f"item_{index:02d}",
                        "kind": "custom",
                        "command": text,
                        "timeout_sec": default_timeout,
                    }
                )
            continue

        if isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("kind") or "").strip()
            command = str(
                entry.get("command") or entry.get("cmd") or ""
            ).strip()
            kind = str(entry.get("kind") or name or "custom").strip()
            if not command and kind in DEFAULT_DIAG_ITEMS:
                command = DEFAULT_DIAG_ITEMS[kind]
            if not command:
                continue
            try:
                item_timeout = int(entry.get("timeout_sec") or default_timeout)
            except (TypeError, ValueError):
                item_timeout = default_timeout
            items.append(
                {
                    "name": name or f"item_{index:02d}",
                    "kind": kind,
                    "command": command,
                    "timeout_sec": item_timeout if item_timeout > 0 else default_timeout,
                }
            )
    return items


def _evidence_type_for(kind: str) -> EvidenceType:
    return ITEM_KINDS.get(kind, EvidenceType.LOG)


def _save_item(
    cap: BaseCapability,
    ctx: CapabilityContext,
    item: dict[str, Any],
    result: ExecResult,
) -> EvidenceRef:
    """一条诊断命令的原始输出落盘。文件名带 item 名，便于人工直接翻。"""
    safe_name = "".join(
        c if c.isalnum() or c in "._-" else "_" for c in item["name"]
    ) or "item"
    body = (
        f"# diag item: {item['name']} (kind={item['kind']})\n"
        f"$ {result.command}\n"
        f"[exit={result.exit_code} timed_out={result.timed_out} "
        f"duration_ms={result.duration_ms} truncated={result.truncated}]\n"
        f"{result.combined()}"
    )
    return cap.save_text(
        ctx,
        f"diag_{safe_name}.txt",
        body,
        _evidence_type_for(item["kind"]),
        summary=f"诊断采集 {item['name']}: exit={result.exit_code}",
        meta={
            "diag_item": item["name"],
            "kind": item["kind"],
            "command": result.command,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
        },
    )


class DiagCollectCap(BaseCapability):
    """逐条执行诊断命令并汇总，**不判定故障原因**。

    刻意不做根因判断：设计 §6 要求「先收集证据，再交给 analyze」。这个能力
    只回答「收全了没有、哪些没收到」，结论留给 Harness。
    """

    name = "diag.collect"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            default_timeout = resolve_timeout(params, _ITEM_DEFAULT_TIMEOUT)
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        items = _normalise_items(params.get("items"), default_timeout=default_timeout)
        if not items:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "diag.collect 需要 items 参数（诊断命令列表）；"
                f"不传时默认采集 {sorted(DEFAULT_DIAG_ITEMS)}，但解析后为空",
            )

        runner, error = resolve_runner(ctx, params, default_timeout=default_timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        device = str(params.get("device") or "")
        evidence: list[EvidenceRef] = []
        collected: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []
        unreachable_items: list[dict[str, Any]] = []

        ctx.log_info(f"diag.collect 开始，共 {len(items)} 项，device={device or '(未指定)'}")

        for item in items:
            command = item["command"]
            try:
                result = runner.run(command, timeout=item["timeout_sec"])
            except ExecError as e:
                # 连 subprocess 都起不来：记为 unreachable，继续跑剩下的 item
                failed_items.append(
                    {"name": item["name"], "command": command, "reason": str(e),
                     "category": "infra"}
                )
                unreachable_items.append({"name": item["name"], "command": command})
                ctx.log_warn(f"诊断项 {item['name']} 无法执行: {e}")
                continue

            ev = _save_item(self, ctx, item, result)
            evidence.append(ev)
            record = {
                "name": item["name"],
                "kind": item["kind"],
                "command": command,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "truncated": result.truncated,
                "duration_ms": result.duration_ms,
                "evidence": ev.meta["rel_path"],
                "evidence_type": ev.type.value,
                "bytes": ev.meta["bytes"],
            }
            collected.append(record)

            if looks_like_infra_failure(result):
                unreachable_items.append(
                    {"name": item["name"], "command": command,
                     "reason": result.tail(300)}
                )
                failed_items.append(
                    {"name": item["name"], "command": command,
                     "category": "unreachable", "exit_code": result.exit_code,
                     "reason": result.tail(300)}
                )
                ctx.log_warn(f"诊断项 {item['name']} 设备不可达")
            elif not result.ok:
                failed_items.append(
                    {"name": item["name"], "command": command,
                     "category": "command_failed", "exit_code": result.exit_code,
                     "timed_out": result.timed_out, "reason": result.tail(300)}
                )
                ctx.log_warn(
                    f"诊断项 {item['name']} 命令失败 exit={result.exit_code}（已记录，不中断）"
                )

        # 汇总 artifact：把「哪些收到了、哪些没收到、为什么」写成机器可读的一份，
        # 下游 analyze 与门禁都不需要再去翻每个文件。
        summary_payload = {
            "device": device,
            "item_total": len(items),
            "item_collected": len(collected),
            "item_failed": len(failed_items),
            "failed_items": failed_items,
            "unreachable_items": unreachable_items,
            "items": collected,
            "note": (
                "command_failed 表示命令执行了但返回非 0，输出本身是证据；"
                "unreachable 表示没连上设备，此时对应项**没有**任何现场信息。"
            ),
        }
        summary_ev = self.save_text(
            ctx,
            COLLECT_SUMMARY_FILE,
            json.dumps(summary_payload, ensure_ascii=False, indent=2),
            EvidenceType.LOG,
            summary=(
                f"诊断汇总：{len(collected)}/{len(items)} 项采集到输出，"
                f"{len(failed_items)} 项失败"
            ),
            meta={
                "device": device,
                "item_total": len(items),
                "item_collected": len(collected),
                "item_failed": len(failed_items),
            },
        )
        evidence.append(summary_ev)

        outputs = {
            "artifacts": [ev.meta["rel_path"] for ev in evidence],
            "summary": summary_payload,
            "summary_artifact": summary_ev.meta["rel_path"],
            "device": device,
            "collected": collected,
            "failed_items": failed_items,
            "unreachable_items": unreachable_items,
            "evidence_types": sorted({ev.type.value for ev in evidence}),
        }

        # 全部项都因为设备不可达而失败 → 没有采集到任何现场信息，整体算失败
        if collected and all(
            record["name"] in {u["name"] for u in unreachable_items}
            for record in collected
        ):
            return failure_result(
                f"诊断采集全部失败：{len(items)} 项都未能从设备取到信息"
                "（设备不可达）。此时没有任何证据可交给 analyze。",
                "DEVICE_UNREACHABLE",
                retryable=True,
                evidence=evidence,
                outputs=outputs,
            )

        if not collected:
            return failure_result(
                f"诊断采集全部失败：{len(items)} 项都没能执行",
                "DIAG_COLLECT_FAILED",
                retryable=True,
                evidence=evidence,
                outputs=outputs,
            )

        # 部分失败仍然是成功：收到的证据有价值，缺失项已写进汇总 artifact
        summary = f"诊断采集完成：{len(collected)}/{len(items)} 项有输出"
        if failed_items:
            names = ", ".join(f["name"] for f in failed_items)
            summary += f"；未采集完整: {names}"

        return CapabilityResult(
            ok=True,
            summary=summary,
            outputs=outputs,
            evidence=evidence,
            exit_code=0,
        )


register(DiagCollectCap())
