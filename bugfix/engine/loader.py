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

__all__ = [
    "resolve_schema_ref",
    "DefinitionError",
    "load_targets_overlay",
    "load_workflow_def",
    "load_workflow_def_text",
    "merge_targets_overlay",
]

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

    input_from = raw.get("input_from")
    if input_from is not None and not isinstance(input_from, str):
        raise DefinitionError(f"节点 {key!r} 的 input_from 必须是 outputs 里的键名")
    if isinstance(input_from, str) and not input_from.strip():
        raise DefinitionError(f"节点 {key!r} 的 input_from 是空串；要么不写，要么写键名")

    title = raw.get("title")
    if title is not None and not isinstance(title, str):
        raise DefinitionError(f"节点 {key!r} 的 title 必须是字符串（给人看的中文名）")

    background = raw.get("background")
    if background is not None and not isinstance(background, bool):
        raise DefinitionError(f"节点 {key!r} 的 background 必须是 true/false")
    if background and ntype != "capability":
        raise DefinitionError(
            f"节点 {key!r} 写了 background，但 type={ntype!r}；只有 capability 节点能后台跑"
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
        background=bool(background),
        instructions=str(raw.get("instructions") or ""),
        input_from=input_from.strip() if isinstance(input_from, str) else None,
        title=str(title).strip() if isinstance(title, str) else "",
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


def load_workflow_def_text(
    text: str,
    *,
    source: str = "<inline>",
    overlay: dict[str, Any] | None = None,
) -> WorkflowDef:
    """解析定义原文。``overlay`` 是本地覆盖（只用于换 target 地址）。"""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise DefinitionError(f"{source}: YAML 解析失败: {e}") from e

    if not isinstance(raw, dict):
        raise DefinitionError(f"{source}: 顶层必须是映射")

    if overlay:
        raw = merge_targets_overlay(raw, overlay, where=f"{source} 的本地覆盖")

    wid = _req(raw, "id", source)
    version = int(_req(raw, "version", source))

    nodes_raw = _req(raw, "nodes", source)
    if not isinstance(nodes_raw, dict) or not nodes_raw:
        raise DefinitionError(f"{source}: nodes 必须是非空映射")
    nodes = {k: _parse_node(k, v) for k, v in nodes_raw.items()}
    node_keys = set(nodes)

    # result_schema 写文件名时在这里就读成 dict（唯一解析点，见
    # resolve_schema_ref 的 docstring）。读不到就保留原字符串：引擎的既有分支
    # 会把它当「没有 schema」处理，而交付侧同样返回 None——两边一致。
    for _node in nodes.values():
        _ref = _node.result_schema
        if isinstance(_ref, str) and _ref.strip():
            _resolved = resolve_schema_ref(_ref.strip(), source=source)
            if _resolved is not None:
                _node.result_schema = _resolved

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


def resolve_schema_ref(
    ref: str, *, source: str = "<inline>"
) -> dict[str, Any] | None:
    """把一个 ``result_schema`` 文件引用读成 dict；读不到返回 ``None``。

    **为什么必须有唯一的这个函数**：``result_schema`` 在定义里写的是相对仓库
    根的文件名（``schemas/analyze_result.json``）。曾经有两处各自解析：

    - ``Engine.submit_agent_result`` 只试 ``Path(ref)``（相对**进程当前目录**）；
    - ``Runtime.claim_agent_task`` 试 cwd / 定义目录 / 定义目录的父目录。

    结果同一条链上「校验方」和「交付方」看到的东西不一样：从别处启动进程
    （``cd /tmp && python -m bugfix``）时引擎读不到文件，于是**静默跳过校验**，
    而领任务的一方拿到的是读成功的 schema。校验被悄悄取消，比报错更难发现。

    候选顺序与 ``Runtime._load_schema_file`` 保持同一条：cwd → 定义文件所在
    目录 → 该目录的父目录（生产布局是 ``definitions/`` 与 ``schemas/`` 同级）。
    """
    base: Path | None = None
    if source and not source.startswith("<"):
        base = Path(source).parent
    candidates: list[Path] = [Path(ref)]
    if base is not None:
        candidates.append(base / ref)
        candidates.append(base.parent / ref)
    for cand in candidates:
        try:
            if cand.is_file():
                import json as _json

                parsed = _json.loads(cand.read_text(encoding="utf-8"))
                return parsed if isinstance(parsed, dict) else None
        except (OSError, ValueError):
            continue
    return None


def merge_targets_overlay(
    raw: dict[str, Any], overlay: dict[str, Any], *, where: str
) -> dict[str, Any]:
    """把本地覆盖文件里的 ``targets`` 合并进定义原文。

    **为什么需要这一层**：``definitions/bug_fix.yaml`` 要进公开仓库，里面不能
    写真实内网地址；但每个部署环境又必须填自己的构建机/设备地址。让调用者
    「clone 后手改 YAML」有两个问题：改完容易被误提交，且改了哪几处没有记录。
    做成覆盖文件后，真实地址只存在本地（已被 .gitignore 排除），仓库里的定义
    永远是占位符。

    合并语义——**按 target key 逐字段覆盖**，不是整段替换：

    - 覆盖文件里出现的 key 必须已在定义中声明（拼错 key 会静默失效，这是最
      容易踩的坑，所以直接报错）；
    - 只覆盖覆盖文件里给出的字段，没给的（例如 ``kind``/``extra.login_shell``）
      保留定义中的值——这样覆盖文件可以只写 ``host``/``user`` 两行；
    - ``extra`` 做浅合并，避免覆盖 ``login_shell`` 时把别的 extra 键丢掉。

    不合并 ``nodes``/``gates``/``loops``：这些是工作流逻辑，不该因环境而变。
    真需要改逻辑就改定义本身，否则同一份 bug 换台机器跑出来的流程都不一样。
    """
    if not isinstance(overlay, dict):
        raise DefinitionError(f"{where}: 覆盖文件顶层必须是映射")
    extra_keys = set(overlay) - {"targets"}
    if extra_keys:
        raise DefinitionError(
            f"{where}: 覆盖文件只支持 targets，不支持 {sorted(extra_keys)}"
            "（nodes/gates/loops 属于工作流逻辑，不因环境而变）"
        )

    targets_overlay = overlay.get("targets") or {}
    if not isinstance(targets_overlay, dict):
        raise DefinitionError(f"{where}: targets 必须是映射")
    if not targets_overlay:
        return raw

    targets_raw = raw.get("targets")
    if not isinstance(targets_raw, dict):
        targets_raw = {}
    merged = {k: (dict(v) if isinstance(v, dict) else v) for k, v in targets_raw.items()}

    for key, patch in targets_overlay.items():
        if key not in merged:
            raise DefinitionError(
                f"{where}: 覆盖了未声明的 target {key!r}，"
                f"定义里只有 {sorted(merged)}（key 拼错会静默失效，所以这里报错）"
            )
        if not isinstance(patch, dict):
            raise DefinitionError(f"{where}: target {key!r} 的覆盖值必须是映射")
        base = dict(merged[key]) if isinstance(merged[key], dict) else {}
        for field_name, value in patch.items():
            if field_name == "extra" and isinstance(value, dict):
                merged_extra = dict(base.get("extra") or {})
                merged_extra.update(value)
                base["extra"] = merged_extra
            else:
                base[field_name] = value
        merged[key] = base

    out = dict(raw)
    out["targets"] = merged
    return out


def load_targets_overlay(path: str | Path) -> dict[str, Any]:
    """读入本地覆盖文件；不存在返回空 dict（覆盖是可选的）。"""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise DefinitionError(f"{p}: 覆盖文件 YAML 解析失败: {e}") from e
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise DefinitionError(f"{p}: 覆盖文件顶层必须是映射")
    return loaded


def load_workflow_def(
    path: str | Path, *, overlay: dict[str, Any] | None = None
) -> tuple[WorkflowDef, str]:
    """返回 (定义, 原文)。原文入库用于版本追踪。

    ``原文`` 是**合并前**的文本——它代表仓库里那份定义的身份，本地覆盖不该
    改变 version 追踪的语义（否则两台机器跑同一个 commit 却有不同的 sha）。
    """
    p = Path(path)
    if not p.exists():
        raise DefinitionError(f"定义文件不存在: {p}")
    text = p.read_text(encoding="utf-8")
    return load_workflow_def_text(text, source=str(p), overlay=overlay), text
