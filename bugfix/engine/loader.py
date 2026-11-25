"""工作流定义加载与校验。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §6。

加载时做**全量静态校验**，任何结构性错误在加载阶段就失败，
不允许运行到一半才发现节点引用不存在（违反「失败要早」）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml

from ..contracts import GateDef, LoopDef, NodeDef, TargetDef, WorkflowDef

__all__ = ["DefinitionError", "load_workflow_def", "load_workflow_def_text"]

_VALID_NODE_TYPES = {"capability", "agent", "gate", "noop"}
_VALID_TARGET_KINDS = {"local", "ssh"}
_VALID_ON_EXHAUSTED = {"pause_for_human", "continue", "fail"}


class DefinitionError(Exception):
    """工作流定义非法。"""


def _req(d: dict[str, Any], key: str, where: str) -> Any:
    if key not in d or d[key] is None:
        raise DefinitionError(f"{where} 缺少必填字段 {key!r}")
    return d[key]


def _parse_node(key: str, raw: dict[str, Any]) -> NodeDef:
    if not isinstance(raw, dict):
        raise DefinitionError(f"节点 {key!r} 必须是映射")
    ntype = _req(raw, "type", f"节点 {key!r}")
    if ntype not in _VALID_NODE_TYPES:
        raise DefinitionError(
            f"节点 {key!r} 的 type={ntype!r} 非法，允许 {sorted(_VALID_NODE_TYPES)}"
        )

    cap = raw.get("capability")
    task = raw.get("task")
    if ntype == "capability" and not cap:
        raise DefinitionError(f"capability 节点 {key!r} 必须指定 capability")
    if ntype == "agent" and not task:
        raise DefinitionError(f"agent 节点 {key!r} 必须指定 task")
    if ntype == "gate" and not raw.get("gate"):
        raise DefinitionError(f"gate 节点 {key!r} 必须指定 gate")

    rs = raw.get("result_schema")
    if rs is not None and not isinstance(rs, (dict, str)):
        raise DefinitionError(f"节点 {key!r} 的 result_schema 必须是映射或文件名")

    on_ex = raw.get("on_exhausted")
    if on_ex is not None and on_ex not in _VALID_ON_EXHAUSTED:
        raise DefinitionError(
            f"节点 {key!r} 的 on_exhausted={on_ex!r} 非法，允许 {sorted(_VALID_ON_EXHAUSTED)}"
        )

    return NodeDef(
        key=key,
        type=ntype,  # type: ignore[arg-type]
        capability=cap,
        task=task,
        result_schema=rs,
        loop=raw.get("loop"),
        when=raw.get("when"),
        gate=raw.get("gate"),
        params=dict(raw.get("params") or {}),
        inputs=dict(raw.get("inputs") or {}),
        timeout_sec=raw.get("timeout_sec"),
        max_attempts=raw.get("max_attempts"),
        on_exhausted=on_ex,
        instructions=str(raw.get("instructions") or ""),
    )


def _parse_target(key: str, raw: dict[str, Any]) -> TargetDef:
    if not isinstance(raw, dict):
        raise DefinitionError(f"target {key!r} 必须是映射")
    kind = _req(raw, "kind", f"target {key!r}")
    if kind not in _VALID_TARGET_KINDS:
        raise DefinitionError(
            f"target {key!r} 的 kind={kind!r} 非法，允许 {sorted(_VALID_TARGET_KINDS)}"
        )
    if kind == "ssh" and not raw.get("host"):
        raise DefinitionError(f"ssh target {key!r} 必须指定 host")
    return TargetDef(
        key=key,
        kind=kind,  # type: ignore[arg-type]
        host=raw.get("host"),
        user=raw.get("user"),
        port=int(raw.get("port", 22)),
        workdir=raw.get("workdir"),
        extra=dict(raw.get("extra") or {}),
    )


def _parse_loop(key: str, raw: dict[str, Any], node_keys: set[str]) -> LoopDef:
    if not isinstance(raw, dict):
        raise DefinitionError(f"loop {key!r} 必须是映射")
    entry = _req(raw, "entry", f"loop {key!r}")
    if entry not in node_keys:
        raise DefinitionError(f"loop {key!r} 的 entry={entry!r} 不是已知节点")
    mr = raw.get("max_rounds", 3)
    if not isinstance(mr, int) or mr < 1:
        raise DefinitionError(f"loop {key!r} 的 max_rounds 必须是 >=1 的整数，收到 {mr!r}")
    oe = raw.get("on_exhausted", "pause_for_human")
    if oe not in _VALID_ON_EXHAUSTED:
        raise DefinitionError(f"loop {key!r} 的 on_exhausted={oe!r} 非法")
    return LoopDef(key=key, entry=entry, max_rounds=mr, on_exhausted=oe)  # type: ignore[arg-type]


def _parse_gate(key: str, raw: dict[str, Any]) -> GateDef:
    if not isinstance(raw, dict):
        raise DefinitionError(f"gate {key!r} 必须是映射")
    aw = raw.get("accept_when") or []
    if not isinstance(aw, list) or not all(isinstance(x, str) for x in aw):
        raise DefinitionError(f"gate {key!r} 的 accept_when 必须是字符串列表")
    ret = raw.get("required_evidence_types") or []
    if not isinstance(ret, list) or not all(isinstance(x, str) for x in ret):
        raise DefinitionError(f"gate {key!r} 的 required_evidence_types 必须是字符串列表")
    on_fail = raw.get("on_fail", "pause_for_human")
    if on_fail not in _VALID_ON_EXHAUSTED:
        raise DefinitionError(f"gate {key!r} 的 on_fail={on_fail!r} 非法")
    require_verdict = raw.get("require_verdict", True)
    if not isinstance(require_verdict, bool):
        raise DefinitionError(f"gate {key!r} 的 require_verdict 必须是布尔值")
    if not require_verdict and not aw:
        # 不要求 verdict，又没有 accept_when，门禁就没有任何判定依据了，
        # 会退化成「只要有证据就过」——那不是门禁。
        raise DefinitionError(
            f"gate {key!r} 设了 require_verdict=false 但没有 accept_when："
            f"必须用表达式明确写出通过条件（例如 "
            f"\"nodes.build.output.exit_code == 0\"）"
        )
    require_skip_reason = raw.get("require_skip_reason", False)
    if not isinstance(require_skip_reason, bool):
        raise DefinitionError(f"gate {key!r} 的 require_skip_reason 必须是布尔值")
    return GateDef(
        key=key,
        required=bool(raw.get("required", True)),
        accept_when=list(aw),
        required_evidence_types=list(ret),
        on_fail=on_fail,  # type: ignore[arg-type]
        max_fail_attempts=int(raw.get("max_fail_attempts", 1)),
        require_verdict=require_verdict,
        require_skip_reason=require_skip_reason,
    )


def load_workflow_def_text(text: str, *, source: str = "<inline>") -> WorkflowDef:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise DefinitionError(f"{source}: YAML 解析失败: {e}") from e

    if not isinstance(raw, dict):
        raise DefinitionError(f"{source}: 顶层必须是映射")

    wid = _req(raw, "id", source)
    version = int(_req(raw, "version", source))

    nodes_raw = _req(raw, "nodes", source)
    if not isinstance(nodes_raw, dict) or not nodes_raw:
        raise DefinitionError(f"{source}: nodes 必须是非空映射")
    nodes = {k: _parse_node(k, v) for k, v in nodes_raw.items()}
    node_keys = set(nodes)

    # 节点顺序：显式 order 优先，否则按 YAML 声明顺序
    order_raw = raw.get("order")
    if order_raw is None:
        node_order = list(nodes_raw.keys())
    else:
        if not isinstance(order_raw, list) or not all(isinstance(x, str) for x in order_raw):
            raise DefinitionError(f"{source}: order 必须是字符串列表")
        node_order = list(order_raw)
        missing = set(node_order) - node_keys
        if missing:
            raise DefinitionError(f"{source}: order 引用了不存在的节点 {sorted(missing)}")
        absent = node_keys - set(node_order)
        if absent:
            raise DefinitionError(f"{source}: 节点未出现在 order 中 {sorted(absent)}")

    loops_raw = raw.get("loops") or {}
    loops = {k: _parse_loop(k, v, node_keys) for k, v in loops_raw.items()}

    # 校验节点引用的 loop 存在
    for n in nodes.values():
        if n.loop and n.loop not in loops:
            raise DefinitionError(f"{source}: 节点 {n.key!r} 引用未定义的 loop {n.loop!r}")

    gates_raw = raw.get("gates") or {}
    gates = {k: _parse_gate(k, v) for k, v in gates_raw.items()}

    for n in nodes.values():
        if n.gate and n.gate not in gates:
            raise DefinitionError(f"{source}: 节点 {n.key!r} 引用未定义的 gate {n.gate!r}")

    targets_raw = raw.get("targets") or {}
    targets = {k: _parse_target(k, v) for k, v in targets_raw.items()}

    defaults = dict(raw.get("defaults") or {})
    agent_defaults = dict(raw.get("agent_defaults") or {})

    return WorkflowDef(
        id=str(wid),
        version=version,
        nodes=nodes,
        node_order=node_order,
        targets=targets,
        loops=loops,
        gates=gates,
        defaults=defaults,
        agent_defaults=agent_defaults,
        inputs_schema=raw.get("inputs_schema"),
        final_status=str(raw.get("final_status", "WAITING_FOR_REVIEW")),
        yaml_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def load_workflow_def(path: str | Path) -> tuple[WorkflowDef, str]:
    """返回 (定义, 原文)。原文入库用于版本追踪。"""
    p = Path(path)
    if not p.exists():
        raise DefinitionError(f"定义文件不存在: {p}")
    text = p.read_text(encoding="utf-8")
    return load_workflow_def_text(text, source=str(p)), text
