"""验证判定能力：``validation.evaluate``。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §8.8（接口）、§9.1（三重校验）、
§9.3（哪些节点必须过门禁）、V1 §5（证据不足不能判定修复成功）。

**这个能力的全部价值在于「不确定时不许说通过」**。门禁误判成 pass 的代价是
把没验证过的修复送进人工审查，人看到「门禁通过」就会降低警惕；而误判成
undetermined 只是多问一次。所以判定顺序被刻意排成「先找不能判定的理由」：

1. 必需输入缺失（result / evidence / required_evidence_types / artifact_root）；
2. verdict 缺失或不是三值之一（拿不到可信的上游结论）；
3. 证据交给 ``engine.gates.evaluate_gate`` 判：证据非空、artifact 存在且
   sha256 一致、必需证据类型齐全、``accept_when`` 成立、跳过用例写明原因；
4. 上面都过了才看本能力独有的 ``rules`` 附加层（GateDef 没有 rules 概念）：
   规则因缺字段而求值失败算 ``undetermined``（不是 fail——「没给出值」不等于
   「违反了」）；只有拿到实际值、且明确不满足规则时才 ``fail``。

以上任一条落在「判不了」→ ``undetermined``。``passed`` 字段按设计 §8.8 保留，
但它**只能是 verdict==pass 的镜像**，任何代码路径都不允许在 verdict!=pass 时
把 passed 置真。

## 与 engine/gates.py 的关系

**已委托。** 生产门禁（引擎 ``_check_attached_gate`` / ``_run_gate``）与外部
单独调用 ``validation.evaluate`` 现在走同一份 ``engine.gates.evaluate_gate``，
所以 ``accept_when``、``require_skip_reason``、证据完整性（路径存在 / 是否越界 /
sha256 是否一致）、必需证据类型这几件事的语义只有一处实现，不会再出现「同一个
门禁定义喂给两边结论不同」的分叉。

本能力保留的、gate 没有的东西只有两样：

1. **输入适配层**：外部调用方拿不到 ``GateDef``，只能给
   ``{gate_key, result, verdict?, evidence?, required_evidence_types?, rules?,
   artifact_root?, accept_when?, require_skip_reason?, scope?}`` 这种字典。本能力
   把字典翻译成 ``GateDef`` + ``scope`` + ``verdict_value``，并把证据归一化成
   gate 认得的 ``{type, rel_path, sha256}`` 形状（保留 ``path`` /
   ``artifact_path`` 与 ``sha`` 别名宽容）。
2. **``rules`` 规则层**：``GateDef`` 没有 ``rules`` 字段，规则求值是本能力给
   外部调用方的附加值（``evaluate_rules``，支持 ``a.b[0].c`` 路径与数值/字符串
   比较）。它在 gate 之后求值，只会在 gate 通过的前提下把结论进一步收紧。

**为什么模块级 import 不会造成循环依赖**：依赖链是
``capabilities/__init__.py`` → ``validation`` → ``engine.gates`` →
``contracts`` + ``engine.expr``；``engine.engine`` 只依赖
``capabilities.registry``（不依赖 ``capabilities.validation``），而
``capabilities/__init__.py`` 是在包导入时就 ``load_all()`` 的，此时
``engine.gates`` 尚未被 ``engine.engine`` 导入，正好由本模块先导入完成，
两者都不回头依赖对方。实测两条导入顺序都成立（见交付记录）：

    python -c "import bugfix.capabilities"
    python -c "import bugfix.engine.engine"

**历史注记**：``docs/ISSUES.md`` 的 ISSUE-GATE-SHA-1 就是当初两套实现分叉踩出来
的——gate 曾在证据缺 sha256 时直接放过，而本能力判 undetermined。现在两边共用
一份实现，``tests/unit/test_capabilities_b.py``「与 engine/gates.py 的语义对齐」
一节的回归用例仍然看住这一点：谁把缺摘要改回放过，那条用例就会红。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
    GateDef,
    Verdict,
)
from ..engine.gates import evaluate_gate
from .registry import BaseCapability, register

__all__ = [
    "DEFAULT_GATE_KEY",
    "ValidationEvaluateCap",
    "evaluate_rules",
    "resolve_path",
]

#: 没传 gate_key 时用的占位名（只写进输出，不参与判定）。
DEFAULT_GATE_KEY = "validation"

#: 简单路径语法：``a.b.c`` / ``a[0].b``。不做完整表达式求值，避免在本能力里
#: 再造一个 expr 解释器（engine/expr.py 已经有一个，门禁求值用它）。
_PATH_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def resolve_path(path: str, data: Any) -> tuple[bool, Any]:
    """按 ``a.b[0].c`` 取值。返回 ``(是否存在, 值)``。

    区分「存在但为 None」与「根本不存在」：前者是明确的事实（可能就表示
    「没有结果」），后者是调用方漏给了输入。两种情况结论不同，不能合并。
    """
    current = data
    for match in _PATH_TOKEN.finditer(path or ""):
        key, index = match.group(1), match.group(2)
        if index is not None:
            if not isinstance(current, (list, tuple)):
                return False, None
            i = int(index)
            if i >= len(current):
                return False, None
            current = current[i]
        else:
            if not isinstance(current, dict) or key not in current:
                return False, None
            current = current[key]
    return True, current


def _compare(op: str, actual: Any, expected: Any) -> tuple[bool, str]:
    """执行一条规则比较。返回 (是否满足, 说明)。op 不认识时抛 ValueError。"""
    if op in ("eq", "=="):
        ok = actual == expected
        return ok, f"实际 {actual!r} {'==' if ok else '!='} 期望 {expected!r}"
    if op in ("ne", "!="):
        ok = actual != expected
        return ok, f"实际 {actual!r} {'!=' if ok else '=='} 期望 {expected!r}"
    if op == "in":
        values = expected if isinstance(expected, (list, tuple, set)) else [expected]
        ok = actual in values
        return ok, f"实际 {actual!r} {'在' if ok else '不在'} {list(values)!r}"
    if op == "not_in":
        values = expected if isinstance(expected, (list, tuple, set)) else [expected]
        ok = actual not in values
        return ok, f"实际 {actual!r} {'不在' if ok else '在'} {list(values)!r}"
    if op == "contains":
        try:
            ok = str(expected) in (actual or "")
        except TypeError:
            ok = False
        return ok, f"实际内容{'包含' if ok else '不包含'} {expected!r}"
    if op == "not_contains":
        try:
            ok = str(expected) not in (actual or "")
        except TypeError:
            ok = True
        return ok, f"实际内容{'不包含' if ok else '包含'} {expected!r}"
    if op == "exists":
        ok = actual is not None
        return ok, f"值{'存在' if ok else '缺失'}"
    if op == "truthy":
        ok = bool(actual)
        return ok, f"真值判定为 {bool(actual)}"
    if op == "falsy":
        ok = not bool(actual)
        return ok, f"真值判定为 {bool(actual)}"
    if op in ("gte", ">=", "lte", "<=", "gt", ">", "lt", "<"):
        try:
            left, right = float(actual), float(expected)
        except (TypeError, ValueError):
            raise ValueError(f"op={op} 需要数值，实际 {actual!r} / 期望 {expected!r}")
        table = {
            "gte": left >= right, ">=": left >= right,
            "lte": left <= right, "<=": left <= right,
            "gt": left > right, ">": left > right,
            "lt": left < right, "<": left < right,
        }
        return table[op], f"实际 {left} {op} 期望 {right} → {table[op]}"
    if op == "regex":
        try:
            ok = re.search(str(expected), str(actual or "")) is not None
        except re.error as e:
            raise ValueError(f"规则正则不合法 {expected!r}: {e}") from e
        return ok, f"正则 {expected!r} {'命中' if ok else '未命中'}"
    raise ValueError(f"不支持的规则运算符 op={op!r}")


def evaluate_rules(
    rules: list[dict[str, Any]], data: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """执行规则列表，返回 ``(违反的规则, 无法判定的规则, 通过的规则)``。

    三分类而不是两分类：一条规则因为「数据里没有这个字段」而不成立时，那说明
    输入不全，属于 undetermined；只有拿到实际值且明确不满足才是 fail。
    """
    violations: list[dict[str, Any]] = []
    undetermined: list[dict[str, Any]] = []
    passed: list[dict[str, Any]] = []

    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            undetermined.append(
                {"rule": f"#{index}", "actual": None, "reason": "规则不是映射，无法求值"}
            )
            continue
        name = str(rule.get("rule") or rule.get("key") or f"#{index}")
        path = rule.get("path") or rule.get("field")
        if not path:
            undetermined.append(
                {"rule": name, "actual": None, "reason": "规则缺少 path 字段"}
            )
            continue

        exists, actual = resolve_path(str(path), data)
        if not exists:
            undetermined.append(
                {
                    "rule": name,
                    "path": str(path),
                    "actual": None,
                    "reason": f"输入中不存在字段 {path!r}，无法判定",
                }
            )
            continue

        op = str(rule.get("op") or "eq")
        expected = rule.get("value")
        try:
            ok, note = _compare(op, actual, expected)
        except ValueError as e:
            undetermined.append(
                {"rule": name, "path": str(path), "actual": actual, "reason": str(e)}
            )
            continue

        record = {"rule": name, "path": str(path), "op": op, "actual": actual, "note": note}
        if ok:
            passed.append(record)
        else:
            violations.append(record)

    return violations, undetermined, passed


def _normalize_evidence(ev: Any) -> dict[str, Any]:
    """把一条证据归一化成 ``evaluate_gate`` 认得的形状，**不修改调用方对象**。

    只保留 ``type`` / ``rel_path`` / ``sha256`` 三个键（gate 只看这三个）：

    - 路径依次取 ``rel_path`` → ``path`` → ``artifact_path``（artifact.get 形状
      的别名宽容，旧实现 ``_evidence_field`` 也是这么容忍的）；
    - 摘要依次取 ``sha256`` → ``sha``，并统一小写——gate 是逐字符比对，旧实现
      比对前也做了 lower()，不统一会把「摘要写大写」误判成篡改；
    - ``type`` 原样带过去，不改写、不校验类型名（校验类型名曾是本能力更严的
      分叉点之一，现在 gate 只看必需类型是否出现，不再单独校验类型名）。

    别名宽容只作用于**键名**，绝不给缺失的摘要找补：缺 sha256 仍会被 gate 判
    「证据不可信」——那是 ISSUE-GATE-SHA-1 的底线（详见模块 docstring）。
    """
    if not isinstance(ev, dict):
        # 非映射没法交给 gate（它会直接 ev.get 崩掉）。归一成必然校验失败的
        # 形状，让门禁按「证据不可信」判 undetermined，而不是抛异常。
        return {"type": "", "rel_path": "", "sha256": ""}

    def _first(*names: str) -> str:
        for name in names:
            value = ev.get(name)
            if value:
                return str(value).strip()
        return ""

    return {
        "type": ev.get("type"),
        "rel_path": _first("rel_path", "path", "artifact_path"),
        "sha256": _first("sha256", "sha").lower(),
    }


class ValidationEvaluateCap(BaseCapability):
    """把上游节点输出变成三值判定，供门禁使用。

    设计 §8.8：``in: {gate_key, result, required_evidence_types}``，
    ``out: {passed: bool, failed_rules: [{rule, actual}]}``。额外输出 ``verdict``，
    因为引擎读门禁结论读的是 ``outputs["verdict"]``（engine.py:636），
    只给 ``passed`` 布尔值会让 undetermined 与 fail 在门禁侧无法区分。

    判定本身不在这里实现：归一化后委托 ``engine.gates.evaluate_gate``，本能力
    只负责输入适配与 ``rules`` 附加层（见模块 docstring）。
    """

    name = "validation.evaluate"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        gate_key = str(params.get("gate_key") or DEFAULT_GATE_KEY)
        missing_inputs: list[str] = []

        # ---- 1. 收集必需输入，缺一个就记下来（不提前返回，一次性报全）
        result_value = params.get("result")
        explicit_verdict = params.get("verdict")
        if result_value is None and explicit_verdict is None:
            missing_inputs.append("result/verdict")

        if "evidence" not in params:
            # 允许从 result 里继承证据：上游能力节点的输出里本来就带着 evidence
            # 列表（引擎入库形状），YAML 里再抄一遍容易遗漏、抄错。
            inherited = (
                (result_value or {}).get("evidence")
                if isinstance(result_value, dict)
                else None
            )
            if isinstance(inherited, list):
                evidence_raw: Any = inherited
            else:
                missing_inputs.append("evidence")
                evidence_raw = []
        else:
            evidence_raw = params.get("evidence")
        if not isinstance(evidence_raw, list):
            missing_inputs.append("evidence（必须是列表）")
            evidence: list[Any] = []
        else:
            evidence = evidence_raw

        if "required_evidence_types" not in params:
            missing_inputs.append("required_evidence_types")
            required_types_raw: Any = None
        else:
            required_types_raw = params.get("required_evidence_types")
        required_types = [
            str(t).strip() for t in (required_types_raw or []) if str(t).strip()
        ]

        rules = params.get("rules") or []
        if not isinstance(rules, list):
            missing_inputs.append("rules（必须是列表）")
            rules = []

        # ---- 2. verdict：显式给的优先，否则从 result 里取
        verdict_raw = explicit_verdict
        verdict_source = "params.verdict"
        if verdict_raw is None and isinstance(result_value, dict):
            if "verdict" in result_value:
                verdict_raw = result_value.get("verdict")
                verdict_source = "result.verdict"
            elif "passed" in result_value:
                # 只有布尔值时映射到 pass/fail，绝不把 False 当「不确定」
                verdict_raw = "pass" if result_value.get("passed") else "fail"
                verdict_source = "result.passed"

        verdict = self._parse_verdict(verdict_raw)

        # ---- 3. 证据归一化：统一输入层，形状对齐 evaluate_gate 的契约
        # 只读不写：每条证据都复制成新 dict，调用方传进来的原列表/原 dict 不动。
        normalized_evidence = [_normalize_evidence(ev) for ev in evidence]

        # ---- 4. 构造 GateDef 并委托给唯一的门禁实现
        artifact_root = self._resolve_artifact_root(ctx, params, missing_inputs)
        gate = GateDef(
            key=gate_key,
            required=True,
            accept_when=[str(e) for e in (params.get("accept_when") or [])],
            required_evidence_types=required_types,
            on_fail="pause_for_human",
            require_verdict=True,
            require_skip_reason=bool(params.get("require_skip_reason")),
        )
        scope = self._build_scope(params, result_value)
        decision = None
        if artifact_root is not None:
            # artifact_root 缺失时不能传 None 给 evaluate_gate（它要拼路径读文件）：
            # 这种输入无法校验证据，直接判 undetermined，理由走上面的
            # missing_inputs（"artifact_root" / "artifact_root（目录不存在: ...）"）。
            decision = evaluate_gate(
                gate,
                scope=scope,
                evidence=normalized_evidence,
                artifact_root=artifact_root,
                verdict_value=verdict.value if verdict else None,
            )

        # ---- 5. 规则求值（GateDef 没有 rules 概念，这是本能力的附加层）
        violations, rule_undetermined, rule_passed = evaluate_rules(
            rules, result_value or {}
        )
        have_types = {
            str(ev.get("type") or "") for ev in normalized_evidence if isinstance(ev, dict)
        }

        # ---- 6. 汇总判定：委托结论优先，规则层只能在其之上收紧
        if missing_inputs:
            final = Verdict.UNDETERMINED
        elif verdict is None:
            # 上游结论拿不到可信值。此时 evaluate_gate 可能从 scope 里回退捡到
            # 一个「不是 pass」的值并判 fail，但那是「判不了」而不是「明确违规」
            # ——旧实现（委托前）对同一输入也是 undetermined，语义必须保持。
            final = Verdict.UNDETERMINED
        elif decision is None:
            final = Verdict.UNDETERMINED
        elif decision.verdict != Verdict.PASS:
            final = decision.verdict
        elif rule_undetermined:
            final = Verdict.UNDETERMINED
        elif violations:
            final = Verdict.FAIL
        else:
            final = Verdict.PASS

        # reasons：先放委托来的判定依据，再放规则层/输入层的补充
        reasons: list[str] = list(decision.reasons) if decision else []
        if missing_inputs:
            reasons.append(f"缺少必需输入: {missing_inputs}")
        if verdict is None:
            reasons.append(
                f"verdict 缺失或不是三值之一（实际 {verdict_raw!r}，来源 {verdict_source}）"
            )
        if rule_undetermined:
            reasons.append(f"{len(rule_undetermined)} 条规则因输入缺失而无法求值")
        if violations:
            reasons.append(f"{len(violations)} 条规则明确不满足")
        if final == Verdict.PASS:
            reasons.append(
                f"{len(rule_passed)} 条规则全部满足" if rules else "未设置额外规则"
            )

        outputs = {
            # 门禁读这个字段（engine.py:636）；三值，不退化成 bool
            "verdict": final.value,
            # 设计 §8.8 的字段名，语义是 verdict==pass 的镜像
            "passed": final == Verdict.PASS,
            "gate_key": gate_key,
            "failed_rules": violations,
            "undetermined_rules": rule_undetermined,
            "passed_rules": rule_passed,
            "reasons": reasons,
            "missing_inputs": missing_inputs,
            "missing_evidence_types": decision.missing_types if decision else [],
            "integrity_failures": decision.integrity_failures if decision else [],
            "checked_evidence": decision.checked_evidence if decision else 0,
            "evidence_types": sorted(t for t in have_types if t),
            "required_evidence_types": required_types,
            "verdict_source": verdict_source,
            "upstream_verdict": verdict.value if verdict else None,
            "decidable": final != Verdict.UNDETERMINED,
            # 便于排查：一眼看出判定是谁做的、门禁原始结论是什么
            "delegated_to": "engine.gates.evaluate_gate",
            "gate_decision": decision.to_dict() if decision else None,
        }

        ctx.log_info(
            f"validation.evaluate gate={gate_key}: verdict={final.value}，"
            f"证据 {outputs['checked_evidence']} 条，规则违规 {len(violations)} 条，"
            f"缺少输入 {len(missing_inputs)} 项"
        )

        # 生产一条判定报告 artifact：门禁结论必须能被人复查（TEAM_SPEC 规则 1）。
        report_ev = self.save_text(
            ctx,
            f"validation_{gate_key}.json",
            json.dumps(outputs, ensure_ascii=False, indent=2, default=str),
            EvidenceType.REPORT,
            summary=f"验证判定 {gate_key}: {final.value}",
            meta={"gate_key": gate_key, "verdict": final.value},
        )
        outputs["report_artifact"] = report_ev.meta["rel_path"]

        # 能力本身总是「执行成功」：判定结论在 verdict 里，能力不该因为
        # 判定为 fail/undetermined 就报执行错误——那是门禁层要处理的事。
        return CapabilityResult(
            ok=True,
            summary=f"验证判定 {gate_key}: {final.value}（{'; '.join(reasons[:3])}）",
            outputs=outputs,
            evidence=[report_ev],
            exit_code=0,
        )

    # ------------------------------------------------------------ 内部

    def _parse_verdict(self, raw: Any) -> Verdict | None:
        """把输入解析成三值枚举；不认识的值返回 None（→ undetermined）。"""
        if raw is None:
            return None
        if isinstance(raw, Verdict):
            return raw
        text = str(raw).strip().lower()
        for candidate in Verdict:
            if text == candidate.value:
                return candidate
        return None

    def _build_scope(
        self, params: dict[str, Any], result_value: Any
    ) -> dict[str, Any]:
        """构造 ``expr.py`` 允许的根命名空间，供 ``accept_when`` 求值。

        只放 ``nodes`` / ``inputs`` / ``loop`` / ``run`` 四个根（expr 的白名单里
        还有 env/now/config，这里不自己造）。调用方给的 ``params["scope"]`` 里
        同名键浅合并进来（``nodes`` 逐节点 update）。

        最后注入 ``nodes.validation.output``：门禁求值时本节点的输出还没并进
        run context，不临时注入的话 ``accept_when`` 写
        ``nodes.validation.output.failed == 0`` 会恒为假（引擎侧
        ``_check_attached_gate`` 对能力节点也是这么做的）。
        """
        scope: dict[str, Any] = {"nodes": {}, "inputs": {}, "loop": {}, "run": {}}
        given = params.get("scope")
        if isinstance(given, dict):
            for key in ("nodes", "inputs", "loop", "run"):
                value = given.get(key)
                if not isinstance(value, dict):
                    continue
                if key == "nodes":
                    for node_key, entry in value.items():
                        scope["nodes"][node_key] = entry
                else:
                    scope[key].update(value)
        scope["nodes"]["validation"] = {
            "output": result_value if isinstance(result_value, dict) else {}
        }
        return scope

    def _resolve_artifact_root(
        self, ctx: CapabilityContext, params: dict[str, Any], missing_inputs: list[str]
    ) -> Path | None:
        """定位 artifact 根目录，用于校验证据文件。

        优先显式参数，其次 ctx.artifact_dir（引擎注入的根）。都没有就无法校验
        证据完整性 —— 这属于必需输入缺失，判 undetermined。
        """
        raw = params.get("artifact_root")
        if raw:
            root = Path(str(raw))
        elif ctx.artifact_dir is not None:
            root = Path(ctx.artifact_dir)
        else:
            missing_inputs.append("artifact_root")
            return None
        if not root.exists():
            missing_inputs.append(f"artifact_root（目录不存在: {root}）")
            return None
        return root


register(ValidationEvaluateCap())
