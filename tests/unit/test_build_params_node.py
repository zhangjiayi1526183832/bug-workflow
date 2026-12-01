# -*- coding: utf-8 -*-
"""``build_params`` 节点在生产定义里的接线：查到的 build_command 要真的落到 build 手里。

## 为什么要单独锁这一层

能力单测（``test_build_params.py``）只证明「给它型号能查出命令」。
但工作流能不能用上，还取决于另外三件互相独立的事：

1. 节点在 ``order`` 里排在 ``build`` **之前**（否则 build 先跑，拿到的还是 None）；
2. ``when`` 表达式写对（两个条件缺一不可：没给 build_command，且给了
   platform 或 model）；
3. ``input_from: build_resolved`` 把值写回 run inputs，``{{ inputs.build_command }}``
   才读得到 —— 这一条正是 ISSUE-INTAKE-DEAD-1 的形态：能力产出了、节点成功了、
   下游一无所知，且**全程没有任何报错**。

这三个断点里任何一个断了，症状都是「build 拿到空命令」，而空命令会被
``build.run`` 报成 ``MISSING_PARAM`` —— 那句话离真正的原因隔了一个节点。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.capabilities.buildparams import BuildParamsCapability
from bugfix.contracts import CapabilityContext, CapabilityResult, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def, load_workflow_def_text

REPO = Path(__file__).resolve().parents[2]


class _BuildProbe:
    """冒充 ``build.run``：只记下收到的 command，不真编译。"""

    name = "t.build"

    def __init__(self) -> None:
        self.seen: dict[str, Any] = {}

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.seen = dict(params)
        return CapabilityResult(
            ok=True,
            summary="假装编译好了",
            outputs={"command": params.get("command"), "exit_code": 0},
        )


def _flow(tmp_path: Path, yaml_text: str, bug_input: dict[str, Any]) -> tuple[Store, str]:
    store = Store(tmp_path / "bp.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, bug_input)
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    return store, run["id"]


# 注意别用 str.format 拼这段 YAML：{kind: local} 会被当成占位符。
_FLOW_YAML = """
id: buildparams_flow
version: 1
order: [build_params, build]
targets:
  local: {kind: local}
nodes:
  build_params:
    type: capability
    capability: build.params
    when: "inputs.build_command == null and (inputs.platform != null or inputs.model != null)"
    params:
      model: "{{ inputs.model }}"
      platform: "{{ inputs.platform }}"
    input_from: build_resolved
  build:
    type: capability
    capability: t.build
    params:
      command: "{{ inputs.build_command }}"
"""


pytestmark = pytest.mark.skipif(
    __import__("bugfix.capabilities.buildparams", fromlist=["_find_script"])._find_script()[0]
    is None,
    reason="picos-build-params skill 未安装",
)


def test_resolved_command_reaches_the_build_node(tmp_path: Path) -> None:
    """核心：只给型号，build 节点必须拿到 ``./build.sh <平台>``。"""
    registry.register(BuildParamsCapability())
    probe = _BuildProbe()
    registry.register(probe)

    store, run_id = _flow(
        tmp_path, _FLOW_YAML, {"bug_id": "B-1", "title": "t", "model": "S5860-48XMG-U"}
    )
    try:
        assert probe.seen["command"] == "./build.sh s5860", probe.seen
        run = store.get_run(run_id)
        assert run is not None
        # 写回的是 build_resolved 里的那两项，不是整份 outputs
        assert run["bug_input"]["build_command"] == "./build.sh s5860"
        assert run["bug_input"]["build_artifact_globs"] == ["build/*.bin"]
        assert "raw" not in run["bug_input"]
    finally:
        store.close()


def test_explicit_build_command_is_not_overwritten(tmp_path: Path) -> None:
    """调用方给了 build_command 就跳过本节点，原值一路走到 build。

    跳过不算失败；同时要保证「跳过时 build_command 仍是原值」——
    如果 when 写反，这里会变成查表结果覆盖掉用户显式给的特殊命令。
    """
    registry.register(BuildParamsCapability())
    probe = _BuildProbe()
    registry.register(probe)

    store, run_id = _flow(
        tmp_path,
        _FLOW_YAML,
        {
            "bug_id": "B-2",
            "title": "t",
            "build_command": "./build.sh --driver n3132",  # 表里没有的特殊参数
            "model": "S5860-48XMG-U",
        },
    )
    try:
        assert probe.seen["command"] == "./build.sh --driver n3132", probe.seen
        run = store.get_run(run_id)
        assert run is not None
        # 节点被跳过，build_command 保持原样
        node_runs = {n["node_key"]: n for n in store.list_node_runs(run_id)}
        assert node_runs["build_params"]["status"] == "SKIPPED"
    finally:
        store.close()


def test_nothing_to_look_up_skips_the_node(tmp_path: Path) -> None:
    """既没 platform 也没 model 时跳过，不判失败。

    老调用方全都走 build_command 手填那条路，这里若判失败会把所有既有用法打断。
    """
    registry.register(BuildParamsCapability())
    probe = _BuildProbe()
    registry.register(probe)

    store, run_id = _flow(
        tmp_path,
        _FLOW_YAML,
        {"bug_id": "B-3", "title": "t", "build_command": "./build.sh x86h"},
    )
    try:
        node_runs = {n["node_key"]: n for n in store.list_node_runs(run_id)}
        assert node_runs["build_params"]["status"] == "SKIPPED"
    finally:
        store.close()


def test_production_build_reads_the_field_this_node_writes() -> None:
    """链条两端必须对同一个字段名：build_params 写 `build_command`，build 读它。

    这两处分别位于 YAML 的 different 节点上，任何一边改名都不会报错 ——
    build 会拿到 None 然后报「缺少命令」，看上去像 build 能力的问题。
    """
    wf, _text = load_workflow_def(REPO / "definitions" / "bug_fix.yaml")

    build = wf.node("build")
    assert build.params.get("command") == "{{ inputs.build_command }}", build.params

    # 能力输出里那个键必须与 build 读的是同一个
    from bugfix.capabilities.buildparams import _find_script

    if _find_script()[0] is None:  # pragma: no cover - skill 未装时跳过
        pytest.skip("picos-build-params skill 未安装")

    from bugfix.contracts import CapabilityContext

    ctx = CapabilityContext(
        run_id="r",
        node_run_id="n",
        node_key="build_params",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=Path("."),
        workdir=None,
        log=lambda level, message: None,
        context={},
    )
    from bugfix.capabilities.buildparams import BuildParamsCapability

    result = BuildParamsCapability().run(ctx, {"model": "S5860-48XMG-U"})
    assert result.ok, result.error
    assert result.outputs[wf.node("build_params").input_from]["build_command"] == (
        result.outputs["build_command"]
    )


def test_production_definition_places_the_node_before_build() -> None:
    """生产定义里 build_params 必须排在 build 之前，且声明 input_from。

    这条用例直接盯 YAML —— 顺序错了的后果是 build 先跑、拿到空的 command，
    而错误报告出现在 build 节点上，人不会想到去查顺序。
    """
    wf, _text = load_workflow_def(REPO / "definitions" / "bug_fix.yaml")

    order = list(wf.node_order)
    assert "build_params" in order
    assert order.index("build_params") < order.index("build")
    # 必须紧邻在 build 之前：中间插别的节点会让「查到的命令」与「用它编译」
    # 之间多出一段可能改 inputs 的路径
    assert order.index("build") - order.index("build_params") == 1

    node = wf.node("build_params")
    assert node.capability == "build.params"
    assert node.input_from == "build_resolved"
    # when 必须同时要求「没给 build_command」与「给了 platform 或 model」
    assert node.when is not None
    assert "build_command == null" in node.when
    assert "platform != null" in node.when
    assert "model != null" in node.when


def test_capability_emits_the_declared_writeback_key() -> None:
    """能力输出里必须有 input_from 指定的那个键，否则整条链路静默断掉。

    这正是 ISSUE-INTAKE-DEAD-1 的形态：声明了 input_from 但能力没产出那个键，
    引擎 `_apply_input_from` 会安静地 return，没有任何报错。
    """
    from bugfix.capabilities.buildparams import _find_script

    script = _find_script()[0]
    assert script is not None
    ctx = CapabilityContext(
        run_id="r",
        node_run_id="n",
        node_key="build_params",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=Path("."),
        workdir=None,
        log=lambda level, message: None,
        context={},
    )
    result = BuildParamsCapability().run(ctx, {"model": "S5860-48XMG-U"})
    assert result.ok, result.error

    wf, _t = load_workflow_def(REPO / "definitions" / "bug_fix.yaml")
    declared = wf.node("build_params").input_from
    assert declared
    assert declared in result.outputs, (
        f"节点声明 input_from={declared!r}，但能力输出里没有这个键；"
        "写回会静默失败"
    )
