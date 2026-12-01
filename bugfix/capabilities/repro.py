"""复现能力：``repro.run``。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §8.7（接口）、§2（分析↔复现循环 D1）、
V1 §2（「Harness 负责判断是否需要复现」）。

三条语义决定了整个实现，其余都是细节：

1. **能力只负责执行，不负责决定怎么复现**。§8.7 写明 ``steps`` 由 analyze 节点
   （Harness）产出；能力按顺序跑完、把每条命令的完整输出落成证据。这样
   「复现什么」的判断留在有上下文的 Agent 侧，能力层保持无业务假设。

2. **``reproduced=False`` 是正常结果，不是失败**。D1 循环要的正是「这一轮没复现」
   这个信息——analyze 下一轮据此换假设（§2.2）。只有当**一条命令都没真正执行**
   （没有 steps、连不上设备）时才 failure，因为那时没有任何观察值能回传，
   把空结果当「没复现」会误导下一轮分析。

3. **没有判据就不许给 true**。``reproduced=True`` 必须由一个明示判据支撑：
   - steps 里逐步写的 ``expect_*``（期望观察到的故障现象）；
   - 或 ``expected_symptom`` / ``symptom_regex`` 在输出里命中。
   两者都没有时返回 ``reproduced=False`` **并且** ``decidable=False``，把原始输出
   放进 ``observed``。宁可标「判不了」，也不猜一个看起来更像成功答案的布尔值
   （TEAM_SPEC 硬性规则 1：每个结论都要有出处）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceRef,
    EvidenceType,
)
from ..envfile import env_int
from ._exec import ExecError, ExecResult
from .net import (
    failure_result,
    infra_failure_kind,
    looks_like_infra_failure,
    resolve_runner,
    resolve_timeout,
)
from .registry import BaseCapability, register

__all__ = [
    "DEFAULT_REPRO_TIMEOUT_SEC",
    "REPRO_SUMMARY_FILE",
    "ReproRunCap",
]

#: 复现命令的默认超时。复现常含 ping/等待类命令，比普通 show 宽一点。
DEFAULT_REPRO_TIMEOUT_SEC = 120

#: 复现汇总 artifact 名。单列一份机器可读汇总，下一轮 analyze 不必逐文件翻。
REPRO_SUMMARY_FILE = "repro_summary.json"

#: ``observed`` 里每条命令保留的输出字符数上限；完整输出本来就在 artifact 里。
_OBSERVED_TAIL = 3000

#: ``observed`` 总长上限，防止 10 条 show tech 把 outputs 撑爆。
_OBSERVED_MAX = 12000

#: capture 取值归一化：cli 与 cli_output 同义（设计 §8.7 写的是 log/packet/cli）。
_CAPTURE_ALIASES = {
    "cli": "cli_output",
    "command": "cli_output",
    "pcap": "packet",
}


def _normalise_capture(raw: Any) -> list[str]:
    """把 ``capture`` 归一化成类型名列表；不认识的取值直接丢弃并留痕。"""
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw or [])
    out: list[str] = []
    for item in items:
        name = str(item or "").strip().lower()
        if not name:
            continue
        out.append(_CAPTURE_ALIASES.get(name, name))
    return out


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _non_negative_int(value: Any, default: int) -> int | None:
    """允许 0 的整数解析。

    轮次必须用它：设计 §2.2 明确「轮次从 0 开始」，用 ``_positive_int`` 会把
    第 0 轮（初判那一轮）当成非法值替换掉，导致复现记录挂在错误的轮次上。
    """
    if value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else None


def _normalise_repro_steps(raw: Any, *, default_timeout: int) -> list[dict[str, Any]]:
    """归一化复现步骤，**保留判据字段**。

    不复用 ``net.normalise_steps``：那个只保留 command/timeout_sec，而复现需要
    逐步的 ``expect_*``（否则没法判断现象是否出现）。
    """
    if raw is None:
        return []
    items = [raw] if isinstance(raw, (str, dict)) else list(raw)
    steps: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            command = item.strip()
            if command:
                steps.append({"command": command, "timeout_sec": default_timeout})
            continue
        if not isinstance(item, dict):
            continue
        command = str(item.get("command") or item.get("cmd") or "").strip()
        if not command:
            continue
        step: dict[str, Any] = {
            "command": command,
            "timeout_sec": _positive_int(item.get("timeout_sec"), default_timeout),
            "kind": str(item.get("kind") or "cli_output").strip().lower() or "cli_output",
        }
        for key in (
            "expect_exit_code",
            "expect_contains",
            "expect_not_contains",
            "expect_regex",
        ):
            if item.get(key) is not None:
                step[key] = item[key]
        steps.append(step)
    return steps


def _has_expectation(step: dict[str, Any]) -> bool:
    return any(
        step.get(key) is not None
        for key in ("expect_exit_code", "expect_contains", "expect_not_contains", "expect_regex")
    )


def _as_text_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _check_step_expectation(step: dict[str, Any], result: ExecResult) -> tuple[bool, str]:
    """按步骤自带的判据判断「现象是否出现」。返回 (是否满足, 说明)。"""
    text = result.combined()
    notes: list[str] = []
    satisfied = True

    codes = step.get("expect_exit_code")
    if codes is not None:
        wanted = [int(c) for c in _as_text_list(codes)]
        ok = result.exit_code in wanted
        notes.append(f"exit_code={result.exit_code} 期望 {wanted} → {'满足' if ok else '不满足'}")
        satisfied = satisfied and ok

    for needle in _as_text_list(step.get("expect_contains")):
        ok = needle in text
        notes.append(f"包含 {needle!r} → {'满足' if ok else '不满足'}")
        satisfied = satisfied and ok

    for needle in _as_text_list(step.get("expect_not_contains")):
        ok = needle not in text
        notes.append(f"不含 {needle!r} → {'满足' if ok else '不满足'}")
        satisfied = satisfied and ok

    pattern = step.get("expect_regex")
    if pattern:
        try:
            ok = re.search(str(pattern), text) is not None
        except re.error as e:
            # 判据本身写错了：既不能说满足也不能说不满足，交给上层记为「判不了」
            raise ValueError(f"expect_regex 不合法 {pattern!r}: {e}") from e
        notes.append(f"正则 {pattern!r} 命中 → {'满足' if ok else '不满足'}")
        satisfied = satisfied and ok

    return satisfied, "；".join(notes)


def _evidence_type_for_step(step: dict[str, Any]) -> EvidenceType:
    kind = str(step.get("kind") or "").lower()
    if kind in ("log", "logs", "journal"):
        return EvidenceType.LOG
    return EvidenceType.CLI_OUTPUT


class ReproRunCap(BaseCapability):
    """执行 analyze 给出的复现步骤，并把观察结果回传给下一轮 analyze。"""

    name = "repro.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        try:
            default_timeout = resolve_timeout(
                params, env_int("BUGFIX_REPRO_TIMEOUT_SEC", DEFAULT_REPRO_TIMEOUT_SEC)
            )
        except ValueError as e:
            return CapabilityResult.failure("INVALID_PARAMS", str(e))

        steps = _normalise_repro_steps(params.get("steps"), default_timeout=default_timeout)
        if not steps:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                "repro.run 需要 steps 参数：复现命令序列由 analyze 节点输出提供"
                "（设计 §8.7），不能为空；空 steps 意味着没有任何可观察的现象。",
            )

        runner, error = resolve_runner(ctx, params, default_timeout=default_timeout)
        if runner is None:
            return CapabilityResult.failure("NO_RUNNER", error or "缺少执行通道")

        # 轮次优先取显式参数，其次取引擎给的 iteration（§2.2：iteration = round）。
        # 用 _non_negative_int：第 0 轮是合法的「初判」轮次，不能被替换掉。
        round_no = _non_negative_int(params.get("round"), ctx.iteration)
        if round_no is None:
            return CapabilityResult.failure(
                "INVALID_PARAMS",
                f"round 必须是非负整数（轮次从 0 开始，见设计 §2.2），"
                f"实际为 {params.get('round')!r}",
            )

        device = str(params.get("device") or "")
        capture = _normalise_capture(params.get("capture"))
        evidence: list[EvidenceRef] = []
        step_records: list[dict[str, Any]] = []
        failed_steps: list[dict[str, Any]] = []
        observed_parts: list[str] = []
        executed = 0
        infra_failures = 0
        judgement_notes: list[str] = []
        decisions: list[bool] = []
        undecidable_steps: list[int] = []

        ctx.log_info(
            f"repro.run 第 {round_no} 轮开始：{len(steps)} 步，device={device or '(未指定)'}"
        )

        for index, step in enumerate(steps):
            command = step["command"]
            try:
                result = runner.run(command, timeout=step["timeout_sec"])
            except ExecError as e:
                # 起不了进程：这一步完全没执行，无法提供观察值
                infra_failures += 1
                failed_steps.append(
                    {"index": index, "command": command, "category": "infra", "reason": str(e)}
                )
                ctx.log_warn(f"复现步骤 {index} 无法执行: {e}")
                if _has_expectation(step):
                    undecidable_steps.append(index)
                continue

            # 注意：这里**不算** executed。真跑了命令但 ssh 层就断了时，返回值
            # 只是一条连接错误，不是设备的观察值；把它算作「已执行」会让
            # 「全部步骤都连不上」被当成正常复现结果回传给 analyze。
            body = (
                f"# repro round={round_no} step={index}\n"
                f"$ {result.command}\n"
                f"[exit={result.exit_code} timed_out={result.timed_out} "
                f"duration_ms={result.duration_ms} truncated={result.truncated}]\n"
                f"{result.combined()}"
            )
            ev = self.save_text(
                ctx,
                f"repro_r{round_no}_step{index:02d}.txt",
                body,
                _evidence_type_for_step(step),
                summary=(
                    f"复现第 {round_no} 轮步骤 {index}: {command} "
                    f"(exit={result.exit_code})"
                ),
                meta={
                    "round": round_no,
                    "step_index": index,
                    "command": result.command,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "device": device,
                },
            )
            evidence.append(ev)

            record: dict[str, Any] = {
                "index": index,
                "command": command,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "truncated": result.truncated,
                "duration_ms": result.duration_ms,
                "evidence": ev.meta["rel_path"],
                "evidence_type": ev.type.value,
            }

            infra_kind = infra_failure_kind(result)
            if infra_kind is not None:
                infra_failures += 1
                record["category"] = infra_kind
                failed_steps.append(
                    {
                        "index": index,
                        "command": command,
                        "category": infra_kind,
                        "exit_code": result.exit_code,
                        "reason": result.tail(300),
                    }
                )
                # 没连上设备 → 这一步的现象无从观察
                if _has_expectation(step):
                    undecidable_steps.append(index)
                    record["judged"] = "undetermined"
                if infra_kind == "not_found":
                    ctx.log_warn(
                        f"复现步骤 {index} 的命令在执行通道上不存在"
                        f"（exit={result.exit_code}）：这条命令没有到达设备，"
                        f"要么 target 配错了，要么设备上没有这个命令"
                    )
                else:
                    ctx.log_warn(f"复现步骤 {index} 设备不可达")
            else:
                # 真的在设备上跑起来了：这一步产生了可回传给 analyze 的观察值
                executed += 1
                if _has_expectation(step):
                    try:
                        satisfied, note = _check_step_expectation(step, result)
                    except ValueError as e:
                        undecidable_steps.append(index)
                        record["judged"] = "undetermined"
                        record["judge_note"] = str(e)
                        judgement_notes.append(f"步骤 {index}：{e}")
                        ctx.log_warn(f"复现步骤 {index} 判据无法求值: {e}")
                    else:
                        decisions.append(satisfied)
                        record["judged"] = "reproduced" if satisfied else "not_reproduced"
                        record["judge_note"] = note
                        judgement_notes.append(f"步骤 {index}：{note}")
                else:
                    record["judged"] = "executed_only"

            step_records.append(record)
            observed_parts.append(
                f"--- step {index}: {command} [exit={result.exit_code}"
                f"{' timed_out' if result.timed_out else ''}] ---\n{result.tail(_OBSERVED_TAIL)}"
            )

        # ---- 抓包：capture 里点名要 packet 且给了 iface 才做，失败不影响复现结论
        packet_note = ""
        pcap_rel = ""
        if "packet" in capture:
            iface = str(params.get("iface") or params.get("interface") or "").strip()
            if not iface:
                packet_note = "capture 要求 packet，但没有给 iface，已跳过抓包"
                ctx.log_warn(packet_note)
            else:
                # 复用 net.capture，避免两套抓包实现漂移（§8.5 与 §8.7 共用同一台设备）
                from .net import NetCaptureCap

                cap_params = {
                    "device": device,
                    "iface": iface,
                    "filter": params.get("filter") or "",
                    "duration_sec": params.get("duration_sec", 10),
                    "timeout_sec": params.get("capture_timeout_sec", default_timeout),
                    "__runner__": runner,
                }
                cap_result = NetCaptureCap().run(ctx, cap_params)
                if cap_result.ok:
                    pcap_rel = str((cap_result.outputs or {}).get("pcap") or "")
                    evidence.extend(cap_result.evidence)
                    packet_note = cap_result.summary
                else:
                    packet_note = f"抓包失败（不影响复现结论）：{cap_result.summary}"
                    ctx.log_warn(packet_note)

        # ---- 汇总判定
        reproduced, decidable, match_basis = self._decide(
            params, decisions, undecidable_steps, observed_parts
        )

        observed = self._render_observed(round_no, steps, executed, observed_parts)

        log_rels = [
            ev.meta["rel_path"]
            for ev in evidence
            if ev.type in (EvidenceType.LOG, EvidenceType.CLI_OUTPUT)
        ]
        log_rel = log_rels[0] if log_rels else ""

        summary_payload = {
            "round": round_no,
            "device": device,
            "reproduced": reproduced,
            "decidable": decidable,
            "match_basis": match_basis,
            "executed": executed,
            "steps_total": len(steps),
            # steps_done 只数真正在设备上跑起来的步骤；连不上的不算「已完成」
            "steps_done": executed,
            "steps": step_records,
            "failed_steps": failed_steps,
            "undecidable_steps": undecidable_steps,
            "capture": capture,
            "packet_note": packet_note,
            "login_count": _positive_int(params.get("login_count"), 1),
            "note": (
                "reproduced=false 是正常结果：它表示本轮没有观察到预期故障现象，"
                "下一轮 analyze 应据此换假设。decidable=false 表示调用方没给任何"
                "判据（expect_*/expected_symptom），此时 reproduced 不代表否定结论。"
            ),
        }
        summary_ev = self.save_text(
            ctx,
            REPRO_SUMMARY_FILE,
            json.dumps(summary_payload, ensure_ascii=False, indent=2),
            EvidenceType.LOG,
            summary=(
                f"复现汇总（第 {round_no} 轮）：{executed}/{len(steps)} 步真正执行，"
                f"reproduced={reproduced}, decidable={decidable}"
            ),
            meta={"round": round_no, "reproduced": reproduced, "device": device},
        )
        evidence.append(summary_ev)

        outputs = {
            # 任务书要求的三个字段
            "reproduced": reproduced,
            "observed": observed,
            "round": round_no,
            # 判据透明度：没有判据时 decidable=false，reproduced 不构成否定结论
            "decidable": decidable,
            "match_basis": match_basis,
            # 设计 §8.7 的字段名保留，语义与 reproduced 一致
            "matched_expected_symptom": reproduced,
            "executed": executed,
            # steps_done 只数真正在设备上跑起来的步骤；连不上的不算「已完成」
            "steps_done": executed,
            "steps_total": len(steps),
            "steps": step_records,
            "failed_steps": failed_steps,
            "device": device,
            "capture": capture,
            "packet_note": packet_note,
            "login_count": summary_payload["login_count"],
            "iteration": ctx.iteration,
            "evidence": [ev.meta["rel_path"] for ev in evidence],
            "evidence_types": sorted({ev.type.value for ev in evidence}),
            # 能力层不写数据库，artifact_id 由引擎回填；这里给的是可寻址的 rel_path
            "log_artifact_id": log_rel,
            "pcap_artifact_id": pcap_rel,
            "summary_artifact": summary_ev.meta["rel_path"],
            "judgement_notes": judgement_notes,
        }

        # ---- 只有「一条命令都没真正执行」才算失败
        if executed == 0:
            if infra_failures:
                # 细分「连不上」与「命令不存在」：前者重试有意义，后者重试一百次
                # 也一样，得去改 target 或改步骤（ISSUE-REPRO-EXIT127-1）。
                not_found = [x for x in failed_steps if x.get("category") == "not_found"]
                if not_found:
                    head = (
                        f"复现无法执行：{len(not_found)}/{len(steps)} 步的命令在"
                        f"执行通道上不存在（exit={not_found[0].get('exit_code')}），"
                        f"这些命令没有到达设备。首个：{not_found[0].get('command')!r}"
                    )
                    return failure_result(
                        head + "；请确认复现命令属于设备 CLI 且 target 指向设备本身。",
                        "COMMAND_NOT_FOUND",
                        # 改 target 是人的动作，重试同样的配置不会变
                        retryable=False,
                        evidence=evidence,
                        outputs=outputs,
                    )
                return failure_result(
                    f"复现无法执行：{len(steps)} 步全部失败于基础设施层（设备不可达），"
                    "没有任何观察值可以回传给 analyze。",
                    "DEVICE_UNREACHABLE",
                    retryable=True,
                    evidence=evidence,
                    outputs=outputs,
                )
            return failure_result(
                f"复现无法执行：{len(steps)} 步都没有真正跑起来",
                "REPRO_UNAVAILABLE",
                retryable=True,
                evidence=evidence,
                outputs=outputs,
            )

        verdict_text = (
            "已复现（观察到预期故障现象）"
            if reproduced
            else (
                "未观察到预期故障现象（reproduced=false，正常结果，交给下一轮分析）"
                if decidable
                else "未给判据，无法判断是否复现（只记录观察值）"
            )
        )
        return CapabilityResult(
            ok=True,
            summary=f"复现第 {round_no} 轮：{executed}/{len(steps)} 步真正执行，{verdict_text}",
            outputs=outputs,
            evidence=evidence,
            # 只要步骤真的跑了，节点就算完成；复现与否体现在 outputs 里
            exit_code=0,
        )

    # ------------------------------------------------------------ 判定

    def _decide(
        self,
        params: dict[str, Any],
        decisions: list[bool],
        undecidable_steps: list[int],
        observed_parts: list[str],
    ) -> tuple[bool, bool, str]:
        """给出 (reproduced, decidable, 判据说明)。

        判定顺序：逐步 expect_* → expected_symptom/symptom_regex → 无判据。
        任何一环「判不了」都不能升级成 True（门禁正确性前提的同类要求）。
        """
        if decisions or undecidable_steps:
            if undecidable_steps:
                return False, False, (
                    f"有 {len(undecidable_steps)} 个带判据的步骤未能判定"
                    f"（步骤 {undecidable_steps}），不能声称已复现"
                )
            return all(decisions), True, "按 steps 里的 expect_* 判据"

        symptom = params.get("expected_symptom") or params.get("symptom")
        regex = params.get("symptom_regex")
        text = "\n".join(observed_parts)
        if regex:
            try:
                hit = re.search(str(regex), text) is not None
            except re.error as e:
                return False, False, f"symptom_regex 不合法 {regex!r}: {e}"
            return hit, True, f"symptom_regex={regex!r} 在输出中{'命中' if hit else '未命中'}"
        if symptom:
            hit = str(symptom) in text
            return (
                hit,
                True,
                f"expected_symptom 文本{'出现在' if hit else '未出现在'}输出中",
            )

        # 没有判据：如实标「判不了」，不猜
        return False, False, "调用方未提供判据（expect_*/expected_symptom/symptom_regex），不判定是否复现"

    def _render_observed(
        self,
        round_no: int,
        steps: list[dict[str, Any]],
        executed: int,
        observed_parts: list[str],
    ) -> str:
        """把实际观察到的现象拼成可读文本（受长度上限保护）。"""
        head = (
            f"第 {round_no} 轮复现：共 {len(steps)} 步，"
            f"真正执行 {executed} 步。"
        )
        body = "\n\n".join(observed_parts) if observed_parts else "（没有任何步骤产生输出）"
        text = f"{head}\n\n{body}"
        if len(text) > _OBSERVED_MAX:
            omitted = len(text) - _OBSERVED_MAX
            text = (
                text[:_OBSERVED_MAX]
                + f"\n\n…[observed 已截断，省略 {omitted} 字符；完整输出见 artifact]…"
            )
        return text


register(ReproRunCap())
