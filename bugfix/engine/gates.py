"""门禁求值。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §9。

三重校验，缺一不可：
  1. ``verdict`` 明确等于 pass（不是 "看起来没问题"）；
  2. 至少有一条证据，且每条证据的 artifact 存在、sha256 与记录一致；
  3. ``required_evidence_types`` 全部出现在证据里。

另有两条可选校验（按 GateDef 开关）：
  4. ``require_skip_reason``：被跳过的用例必须写明原因（设计 §9.3 的 regression）；
  5. ``accept_when``：额外表达式的与条件。

任何一项不满足都返回 ``undetermined``，**不得**当作通过。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import GateDef, Verdict
from .expr import ExprError, evaluate

__all__ = ["GateDecision", "evaluate_gate", "verify_artifact_integrity"]


@dataclass
class GateDecision:
    """门禁判定结果。"""

    gate_key: str
    passed: bool
    verdict: Verdict
    reasons: list[str] = field(default_factory=list)
    checked_evidence: int = 0
    missing_types: list[str] = field(default_factory=list)
    integrity_failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_key": self.gate_key,
            "passed": self.passed,
            "verdict": self.verdict.value,
            "reasons": list(self.reasons),
            "checked_evidence": self.checked_evidence,
            "missing_types": list(self.missing_types),
            "integrity_failures": list(self.integrity_failures),
        }


def verify_artifact_integrity(
    artifact_root: Path, rel_path: str, expected_sha256: str
) -> tuple[bool, str]:
    """校验 artifact 文件存在且 sha256 与记录一致。

    返回 (ok, reason)。读不到文件、没有摘要、或摘要不符都算失败——证据不可信
    就不能过门禁。

    注意：``expected_sha256`` 为空时**判失败**，不是跳过比对。
    依据 V1 §13-9「证据不足时不能判定成功」与 §9.2「否则证据只是一个字符串」：
    没有摘要就无法确认文件未被篡改，这种证据和没交证据等价。
    原实现写成 ``if expected_sha256 and actual != expected_sha256``，
    缺摘要时直接放过——与 ``capabilities/validation.py`` 的判法相反
    （见 docs/ISSUES.md ISSUE-GATE-SHA-1）。
    """
    if not rel_path:
        return False, "证据缺少 rel_path"
    if not expected_sha256:
        return False, f"证据缺少 sha256，无法确认内容未被篡改: {rel_path}"
    p = artifact_root / rel_path
    # 防目录穿越
    try:
        p.resolve().relative_to(artifact_root.resolve())
    except ValueError:
        return False, f"证据路径越界: {rel_path}"
    if not p.is_file():
        return False, f"证据文件不存在: {rel_path}"
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    actual = h.hexdigest()
    if expected_sha256 and actual != expected_sha256:
        return False, f"sha256 不符: {rel_path} 期望 {expected_sha256[:12]}… 实际 {actual[:12]}…"
    return True, "ok"


def _skip_gaps(scope: dict[str, Any]) -> tuple[int, list[str], list[str]]:
    """核对「跳过的用例」是否都有原因（设计 §9.3 regression 附加条件）。

    返回 ``(跳过的用例总数, 没写原因的名字, 只有计数没有明细的节点说明)``。

    两种缺口都要抓：
      1. 用例名抓到了，但 ``reason`` 是空的；
      2. 汇总行说跳过了 N 条，但一条明细都没抓到（``skipped=N`` 而
         ``skipped_cases=[]``）——这时连「哪条被跳过」都不知道，更谈不上原因。

    只看形状对的：节点输出是映射且带 ``skipped``/``skipped_cases``。
    看不清形状的一律忽略——门禁不该因为输出格式不认识就误判。
    """
    total = 0
    missing: list[str] = []
    unresolved: list[str] = []
    nodes = scope.get("nodes")
    if not isinstance(nodes, dict):
        return total, missing, unresolved
    for key, entry in nodes.items():
        if not isinstance(entry, dict):
            continue
        output = entry.get("output")
        if not isinstance(output, dict):
            continue
        cases = output.get("skipped_cases")
        cases = cases if isinstance(cases, list) else []
        raw_count = output.get("skipped")
        try:
            announced = int(raw_count)
        except (TypeError, ValueError):
            announced = 0
        node_total = max(announced, len(cases))
        if node_total <= 0:
            continue
        total += node_total
        for case in cases:
            if not isinstance(case, dict):
                continue
            name = str(case.get("name") or "?")
            if not str(case.get("reason") or "").strip():
                missing.append(name)
        if announced > len(cases):
            unresolved.append(f"{key}（汇总报告跳过 {announced} 条，只抓到 {len(cases)} 条明细）")
    return total, missing, unresolved


def evaluate_gate(
    gate: GateDef,
    *,
    scope: dict[str, Any],
    evidence: list[dict[str, Any]],
    artifact_root: Path,
    verdict_value: str | None = None,
) -> GateDecision:
    """执行门禁三重校验。

    ``evidence`` 是引擎从数据库读出的证据列表，每项至少含
    ``type`` / ``rel_path`` / ``sha256``。
    ``verdict_value`` 显式传入被测节点的 verdict（如 test.run 的输出）。
    """
    reasons: list[str] = []
    decision = GateDecision(
        gate_key=gate.key, passed=False, verdict=Verdict.UNDETERMINED
    )

    # ---- 1. verdict 必须明确为 pass（require_verdict=True 时）
    implied = verdict_value
    if implied is None:
        # 没有显式 verdict 时，尝试从 scope 里找常见位置
        for path in (
            "nodes.test.output.verdict",
            "nodes.validate_fix.output.verdict",
            "nodes.validation.output.verdict",
        ):
            try:
                v = evaluate(f"{path} != null", scope)
            except ExprError:
                continue
            if v:
                from .expr import resolve_path

                implied = resolve_path(path, scope)
                break

    if gate.require_verdict:
        if implied is None:
            reasons.append("缺少 verdict 字段，无法判定")
        elif str(implied).lower() != Verdict.PASS.value:
            reasons.append(f"verdict 不是 pass，实际为 {implied!r}")
        else:
            reasons.append("verdict=pass")
    else:
        # build/deploy 这类节点没有 verdict 概念，成败由 accept_when 表达式判定。
        # 但若它意外给出了 verdict，仍然尊重它——不能因为「不强制」就忽略它。
        if implied is None:
            reasons.append("按配置不要求 verdict，由 accept_when 判定")
        elif str(implied).lower() != Verdict.PASS.value:
            reasons.append(f"verdict 不是 pass，实际为 {implied!r}")
        else:
            reasons.append("verdict=pass")

    # ---- 2. 证据非空且完整性通过
    if not evidence:
        reasons.append("没有任何证据，不允许通过")
    else:
        for ev in evidence:
            rel = ev.get("rel_path") or ""
            sha = ev.get("sha256") or ""
            ok, why = verify_artifact_integrity(artifact_root, rel, sha)
            decision.checked_evidence += 1
            if not ok:
                decision.integrity_failures.append(why)
        if decision.integrity_failures:
            reasons.append(
                f"{len(decision.integrity_failures)} 条证据完整性校验失败"
            )
        else:
            reasons.append(f"{decision.checked_evidence} 条证据完整性通过")

    # ---- 3. 必需证据类型齐全
    if gate.required_evidence_types:
        have = {str(ev.get("type") or "") for ev in evidence}
        decision.missing_types = [
            t for t in gate.required_evidence_types if t not in have
        ]
        if decision.missing_types:
            reasons.append(f"缺少必需证据类型: {decision.missing_types}")
        else:
            reasons.append("必需证据类型齐全")

    # ---- 4. 被跳过的用例必须写明原因（设计 §9.3：regression 的附加条件）
    skip_reason_ok = True
    if gate.require_skip_reason:
        skip_total, missing_reason, unresolved = _skip_gaps(scope)
        if missing_reason:
            # 「跳过了但没说为什么」不是违规，是证据不足——处置动作是补原因，
            # 不是去改代码。所以计入 undetermined 分支而不是 fail 分支。
            shown = ", ".join(missing_reason[:5])
            more = f" 等 {len(missing_reason)} 条" if len(missing_reason) > 5 else ""
            skip_reason_ok = False
            reasons.append(f"有跳过用例未写明原因: {shown}{more}")
        if unresolved:
            # 连明细都没抓到，等于「跳过了但不知道是哪条」——同样无法确认原因。
            skip_reason_ok = False
            reasons.append("跳过用例缺少明细，无法确认原因: " + "; ".join(unresolved[:5]))
        if skip_reason_ok and skip_total:
            reasons.append(f"{skip_total} 条跳过用例都写明了原因")
        elif skip_reason_ok:
            reasons.append("没有被跳过的用例")

    # ---- 5. 附加表达式条件（全部为真才通过）
    expr_ok = True
    expr_undetermined = False
    for expr in gate.accept_when:
        try:
            if not evaluate(expr, scope):
                expr_ok = False
                reasons.append(f"条件不满足: {expr}")
        except ExprError as e:
            # 表达式算不出来（比如引用了不存在的字段）不是「条件为假」，
            # 而是「无法判定」。混为一谈会让人去改代码而不是补证据。
            expr_ok = False
            expr_undetermined = True
            reasons.append(f"条件求值失败: {expr} ({e})")

    verdict_is_pass = str(implied).lower() == Verdict.PASS.value if implied else False
    # require_verdict=False 时，verdict 缺失不算不合格：成败完全由 accept_when 决定。
    verdict_ok = verdict_is_pass or (not gate.require_verdict and implied is None)
    integrity_ok = bool(evidence) and not decision.integrity_failures
    types_ok = not decision.missing_types

    # 上游 verdict 本身是 undetermined 时，门禁也只能说「判不了」，不能说「违规」。
    # 否则人工复查看到 fail 会去查「哪条规则被违反」，而真实原因是「证据没采到」——
    # 两者处置动作相反（改代码 vs 补采集）。三值语义不能在这里退化成两值。
    # 依据：ISSUE-GATE-1（docs/ISSUES.md），发现者 cap-b。
    upstream_undetermined = (
        implied is not None
        and str(implied).lower() == Verdict.UNDETERMINED.value
    )

    decision.passed = verdict_ok and integrity_ok and types_ok and expr_ok and skip_reason_ok
    if decision.passed:
        decision.verdict = Verdict.PASS
    elif (not integrity_ok or not types_ok
          or upstream_undetermined or expr_undetermined
          or not skip_reason_ok
          or (gate.require_verdict and implied is None)):
        # 证据不可信 / 缺证据 / 上游判不了 / 表达式算不出来 / 跳过用例没写原因 /
        # 该给 verdict 却没给 → 无法判定，不是"失败"
        decision.verdict = Verdict.UNDETERMINED
    elif (gate.require_verdict or implied is not None) and not verdict_is_pass:
        # verdict 明确不是 pass → 明确违规
        decision.verdict = Verdict.FAIL
    else:
        # require_verdict=False、没有 verdict、但 accept_when 没满足：
        # 条件是明确写了却没达成，这是「违规」不是「判不了」。
        decision.verdict = Verdict.FAIL

    # 把判定依据挂到 decision 上。原先只在局部 list 里攒 reasons，
    # 从未赋给 decision.reasons —— 于是 gate.evaluated 事件和人工待办里
    # 的 reasons 永远是空数组，人只被告知「没过」却不知道「为什么没过」。
    # 这与全局 AGENTS.md 第 1 条「每个结论都要有出处」直接冲突。
    decision.reasons = reasons

    return decision
