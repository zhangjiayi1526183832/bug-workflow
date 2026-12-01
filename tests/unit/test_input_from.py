"""ISSUE-INTAKE-DEAD-1 的回归测试：归一化结果必须真的进 ``inputs``。

## 问题是什么

``{{ inputs.x }}`` 读的是 ``run["bug_input"]``，这份值在 ``create_run``
之后就固定了。而 ``intake.normalize`` 补的默认值（``deploy_method``）、
做的类型归一（``comments`` 容忍单串/dict/list、``build_artifact_globs``
容忍单串）全写在自己的节点输出里。

全仓 ``nodes.intake`` **零命中** —— 没有任何节点读那份输出。于是归一化
等于写进了死信箱：``inputs`` 里还是调用方给的原样，24 处 ``{{ inputs.* }}``
一处都没吃到归一结果。

## 修法与这里锁的行为

新增声明式字段 ``NodeDef.input_from``：节点成功后，把它 ``outputs`` 里
指定的那个键整体写回 ``run["bug_input"]``（``Store.update_run_input``）。
用声明式字段而不是在引擎里判 ``capability == "intake.normalize"``，
是因为引擎不该认识具体能力的名字。

三条边界也都锁住了：

- 输出里没有那个键 → **什么都不做**，不是把 inputs 清空；
- 那个键不是 dict → 同样不动（说明能力改了契约，塞坏值比沉默更糟）；
- ``Store.update_run_input`` 不接受 ``None``。

另有一条用例直接盯生产定义：``definitions/bug_fix.yaml`` 的 intake 节点
必须声明 ``input_from: normalized_inputs``，而 ``intake.normalize`` 的输出里
必须真有这个键。两者少一个，这条链路就悄悄断掉——而「悄悄断掉」正是本
issue 的原始形态（有归一化、没人用，且没有任何报错）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.capabilities.intake import IntakeNormalizeCapability
from bugfix.contracts import CapabilityContext, CapabilityResult, RunStatus
from bugfix.db.store import Store, StoreError
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def, load_workflow_def_text

REPO = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ 探针


class _Probe:
    """把收到的 params 记下来，供断言「下游到底看见什么」。"""

    def __init__(self, name: str, outputs: dict[str, Any] | None = None) -> None:
        self.name = name
        self.seen: dict[str, Any] = {}
        self._outputs = outputs or {}

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.seen = dict(params)
        return CapabilityResult(ok=True, summary="ok", outputs=dict(self._outputs))


def _run(tmp_path: Path, yaml_text: str) -> tuple[Store, str]:
    store = Store(tmp_path / "inputfrom.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    return store, run["id"]


# 注意别用 str.format 拼这段 YAML：{kind: local} 会被当成占位符。
_HAPPY_YAML = """
id: inputfrom_flow
version: 1
order: [normalize, consume]
targets:
  local: {kind: local}
nodes:
  normalize:
    type: capability
    capability: t.produce
    input_from: normalized_inputs
  consume:
    type: capability
    capability: t.consume
    params:
      method: "{{ inputs.deploy_method }}"
      repo: "{{ inputs.repo }}"
"""


def test_output_key_is_written_back_to_bug_input(tmp_path: Path) -> None:
    """核心断言：归一后的值必须出现在 ``run["bug_input"]`` 里。"""
    producer = _Probe(
        "t.produce",
        {"normalized_inputs": {"deploy_method": "pull", "repo": "/srv/repo"}},
    )
    consumer = _Probe("t.consume")
    registry.register(producer)
    registry.register(consumer)

    store, run_id = _run(tmp_path, _HAPPY_YAML)
    try:
        run = store.get_run(run_id)
        assert run is not None
        # 写回的是整体替换后的结果
        assert run["bug_input"]["deploy_method"] == "pull"
        assert run["bug_input"]["repo"] == "/srv/repo"
        # 下游节点插值拿到的是新值，不是 create_run 时的 None
        assert consumer.seen["method"] == "pull", consumer.seen
        assert consumer.seen["repo"] == "/srv/repo", consumer.seen
    finally:
        store.close()


_NO_KEY_YAML = """
id: inputfrom_missing
version: 1
order: [normalize, consume]
targets:
  local: {kind: local}
nodes:
  normalize:
    type: capability
    capability: t.produce
    input_from: normalized_inputs
  consume:
    type: capability
    capability: t.consume
    params:
      repo: "{{ inputs.repo }}"
"""


def test_missing_output_key_leaves_inputs_untouched(tmp_path: Path) -> None:
    """输出里没有声明的键时**不能**把 inputs 清成空 dict。

    清空的后果是后面每一步都报「缺少字段」，把「能力没按契约返回」这个
    真错因埋掉。这里的期望是「原样不动」。
    """
    producer = _Probe("t.produce", {"something_else": 1})
    consumer = _Probe("t.consume")
    registry.register(producer)
    registry.register(consumer)

    store, run_id = _run(tmp_path, _NO_KEY_YAML)
    try:
        run = store.get_run(run_id)
        assert run is not None
        assert run["bug_input"] == {"bug_id": "B-1", "title": "t"}, run["bug_input"]
        assert consumer.seen["repo"] is None, consumer.seen
    finally:
        store.close()


_NOT_DICT_YAML = """
id: inputfrom_not_dict
version: 1
order: [normalize]
targets:
  local: {kind: local}
nodes:
  normalize:
    type: capability
    capability: t.produce
    input_from: normalized_inputs
"""


def test_non_mapping_output_is_ignored(tmp_path: Path) -> None:
    """声明键存在但不是 dict：沉默不动，而不是把坏值写进 inputs。"""
    producer = _Probe("t.produce", {"normalized_inputs": ["not", "a", "mapping"]})
    registry.register(producer)

    store, run_id = _run(tmp_path, _NOT_DICT_YAML)
    try:
        run = store.get_run(run_id)
        assert run is not None
        assert run["bug_input"] == {"bug_id": "B-1", "title": "t"}, run["bug_input"]
    finally:
        store.close()


def test_update_run_input_rejects_none(tmp_path: Path) -> None:
    """``None`` 是「清空输入」而不是本方法的语义，必须当场报错。"""
    store = Store(tmp_path / "none.sqlite3")
    store.init_schema()
    try:
        run = store.create_run("d", 1, {"bug_id": "B-1"})
        with pytest.raises(StoreError):
            store.update_run_input(run["id"], None)  # type: ignore[arg-type]
        # 报错后原值仍在
        assert store.get_run(run["id"])["bug_input"] == {"bug_id": "B-1"}
    finally:
        store.close()


# ------------------------------------------------------------- 生产定义


def test_production_intake_declares_input_from() -> None:
    """生产定义的 intake 必须声明 ``input_from``。

    少了这一行，整条归一化链路又回到「有产出、没人用」的原始状态，
    而且不会有任何报错。
    """
    wf, _text = load_workflow_def(REPO / "definitions" / "bug_fix.yaml")
    intake = wf.node("intake")
    assert intake.capability == "intake.normalize"
    assert intake.input_from == "normalized_inputs", intake.input_from


def test_intake_capability_emits_the_declared_key(tmp_path: Path) -> None:
    """``intake.normalize`` 必须真的产出 ``normalized_inputs``，且**能覆盖 inputs 的语义**。

    只断「这个键存在」不够：键存在但是空 dict 也能过。这里直接拿
    真正缺 ``deploy_method`` 的输入跑一遍，断言归一结果里补上了默认值。
    """
    cap = IntakeNormalizeCapability()
    result = cap.run(
        _ctx(tmp_path),
        {"bug": {"bug_id": "22012", "title": "t", "topology": "topo.yaml"}},
    )
    assert result.ok, result.summary
    flat = result.outputs["normalized_inputs"]
    assert isinstance(flat, dict)
    # 归一化补的默认值必须在写回的这一份里
    assert flat["deploy_method"] == "tftp", flat
    # schema 之外的字段必须被摊平上来：留在 _unrecognized 里会让
    # {{ inputs.topology }} 变成 None，比不归一更糟
    assert flat["topology"] == "topo.yaml", flat
    assert "_unrecognized" not in flat, flat


def _ctx(tmp_path: Path) -> CapabilityContext:
    """最小可用的 CapabilityContext（这个能力只用 save_text 那条路径）。"""
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="run_x",
        node_run_id="nr_x",
        node_key="intake",
        iteration=0,
        attempt=0,
        idempotency_key="idem_x",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={},
    )
