"""每个 agent 节点都必须带 instructions，否则 agent 领到的是「哑任务」。"""
from pathlib import Path

import pytest

from bugfix.engine.loader import load_workflow_def

DEFS = Path(__file__).resolve().parents[2] / "definitions"


def test_every_agent_node_carries_instructions():
    """agent 节点的 instructions 是它唯一的任务说明。

    `plan_fix` / `apply_fix` 曾经是空的：agent 只拿到 inputs 和 result_schema，
    没有任何一句「你该做什么、哪些不许做」。`apply_fix` 尤其危险——没有
    「不要 commit」这句话，模型完全可能自己提交，而 V1 §14 明令禁止。
    """
    wf, _ = load_workflow_def(DEFS / "bug_fix.yaml")
    missing = [
        key
        for key in wf.node_order
        if wf.node(key).type == "agent" and not (wf.node(key).instructions or "").strip()
    ]
    assert missing == [], f"这些 agent 节点缺 instructions: {missing}"


def test_apply_fix_forbids_commit_and_push():
    """`apply_fix` 的提示词必须显式禁止 commit/push/merge（V1 §14）。"""
    wf, _ = load_workflow_def(DEFS / "bug_fix.yaml")
    text = wf.node("apply_fix").instructions or ""
    assert "commit" in text.lower()
    assert "push" in text.lower()
    assert "merge" in text.lower()


def test_plan_fix_asks_for_before_after_on_behaviour_change():
    """协议行为变化必须给改前/改后对照——这条只写在 schema 描述里容易被忽略。"""
    wf, _ = load_workflow_def(DEFS / "bug_fix.yaml")
    text = wf.node("plan_fix").instructions or ""
    assert "before" in text.lower() and "after" in text.lower()


MINI_YAML = """
id: instr_demo
version: 1
inputs_schema:
  type: object
  required: [bug_id, title]
  properties:
    bug_id: {type: string}
    title: {type: string}
targets:
  local: {kind: local}
nodes:
  analyze:
    type: agent
    task: bug.analyze
    instructions: |
      这是针对这个 bug 的分析指令。
    result_schema: schemas/analyze_result.json
    inputs:
      bug: "{{ inputs }}"
order: [analyze]
final_status: WAITING_FOR_REVIEW
"""


def test_agent_instructions_reach_the_claim_payload(tmp_path):
    """装出来的 instructions 要真能到 claim 的返回体里。

    ``store.claim_agent_task`` 返回的 ``AgentTask.instructions`` 是硬编码空串
    （注释写着「由调用方（engine）填充」），真正填它的是
    ``Runtime.claim_agent_task`` 的 ``task.instructions or node.instructions``。
    这条用例走 Runtime 那一层，避免只测到 store 的空值。
    """
    from bugfix.db.store import Store
    from bugfix.engine.engine import Engine
    from bugfix.engine.loader import load_workflow_def_text
    from bugfix.contracts import RunStatus
    from bugfix.runtime import Runtime

    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "instr_demo.yaml").write_text(MINI_YAML, encoding="utf-8")
    (defs / "schemas").mkdir()
    (defs / "schemas" / "analyze_result.json").write_text(
        '{"type":"object","required":["root_cause"],'
        '"properties":{"root_cause":{"type":"string"}}}',
        encoding="utf-8",
    )

    rt = Runtime(tmp_path / "rt.sqlite3", defs, tmp_path / "arts", targets_overlay={})
    try:
        run = rt.create_run({"bug_id": "1", "title": "t"})
        store = rt.store
        store.set_run_status(run["id"], RunStatus.RUNNING)
        wf = rt.get_definition("instr_demo")
        eng = Engine(store, wf, tmp_path / "arts", sleep_fn=lambda _s: None)
        eng.start(run["id"])
        task = rt.claim_agent_task("w", run_id=run["id"])
        assert task is not None
        assert "分析指令" in (task.get("instructions") or "")
    finally:
        rt.close()
