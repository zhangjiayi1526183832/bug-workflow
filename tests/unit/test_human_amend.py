"""``provide_info`` 必须真的能改输入，否则它等于一个装饰性的枚举。

设计的 §7.3 里这个动作叫「补充信息后继续」。原实现把它映射成 ``resume``，
而 ``resume`` 对已失败的 run 什么也不做（节点还是 FAILED，指针没动）——于是
「补充了信息」这件事既不进 ``bug_input``，也不触发重跑，人只能去重建 run。
重建的代价不是「重跑一遍节点」，而是**新建一个 worktree**：实测里那意味着
已经编了三小时的缓存全废。

这组用例锁两件事：
1. 补丁真的落进 ``bug_input``（浅合并，没改到的键必须原样）；
2. 改完真的重跑失败节点，而不是只记一条审计就结束。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bugfix.contracts import NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.runtime import Runtime, RuntimeError_

#: 两个节点：``produce`` 一定会失败，``consume`` 只是占位。
#: 用真能力名之外的自定义名字，避免与其它测试文件的探针撞车。
DEF_TEXT = """
id: amend_demo
version: 1
nodes:
  produce:
    type: capability
    capability: t.amend_producer
    params:
      url: "{{ inputs.source_url }}"
  consume:
    type: capability
    capability: t.amend_consumer
    params:
      url: "{{ inputs.source_url }}"
order: [produce, consume]
final_status: WAITING_FOR_REVIEW
"""


class _Fail:
    name = "t.amend_producer"
    seen: list = []

    def run(self, ctx, params):  # noqa: ANN001, ANN201
        type(self).seen.append(params.get("url"))
        from bugfix.contracts import CapabilityResult

        return CapabilityResult.failure(
            "NOPE", f"拿不到 {params.get('url')!r}", retryable=False
        )


class _Ok:
    name = "t.amend_consumer"

    def run(self, ctx, params):  # noqa: ANN001, ANN201
        raise AssertionError("补丁正确时不该走到这里；本用例只关心 produce 重跑")


@pytest.fixture()
def rt(tmp_path: Path):
    from bugfix.capabilities import registry

    for cap in (_Fail(), _Ok()):
        try:
            registry.register(cap)
        except Exception:  # noqa: BLE001 - 其它测试文件可能已注册同名探针
            pass
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "amend_demo.yaml").write_text(DEF_TEXT, encoding="utf-8")
    r = Runtime(
        str(tmp_path / "x.db"),
        str(defs),
        str(tmp_path / "arts"),
        targets_overlay={},
        default_definition="amend_demo",
    )
    yield r
    r.close()


def _failed_run(rt: Runtime) -> str:
    """建一个跑到 produce 失败、停在 WAITING_FOR_HUMAN 的 run。"""
    run = rt.create_run({"bug_id": "1", "title": "t", "source_url": "http://h/bad.bin"})
    rt.start_run(run["id"])
    got = rt.get_run(run["id"])
    assert got["status"] == RunStatus.WAITING_FOR_HUMAN.value, got["status"]
    return run["id"]


def test_patch_lands_in_bug_input(rt: Runtime) -> None:
    run_id = _failed_run(rt)
    rt.amend_inputs(run_id, {"source_url": "http://h/real.bin"}, reason="文件名写错了")
    after = rt.get_run(run_id)["bug_input"]
    assert after["source_url"] == "http://h/real.bin"


def test_untouched_keys_are_left_alone(rt: Runtime) -> None:
    """浅合并：只给一个键，别的键必须一字不动。

    整体替换的写法会要求调用方抄完整对象，抄错一个字段的后果比不改更糟。
    """
    run_id = _failed_run(rt)
    rt.amend_inputs(run_id, {"source_url": "http://h/real.bin"})
    after = rt.get_run(run_id)["bug_input"]
    assert after["bug_id"] == "1"
    assert after["title"] == "t"


def test_amending_reports_which_keys_changed(rt: Runtime) -> None:
    run_id = _failed_run(rt)
    out = rt.amend_inputs(run_id, {"source_url": "http://h/real.bin"})
    assert out["changed"] == ["source_url"]


def test_no_op_patch_changes_nothing(rt: Runtime) -> None:
    """给同一个值不算修改：不该记一条「改了什么」的假审计。"""
    run_id = _failed_run(rt)
    out = rt.amend_inputs(run_id, {"source_url": "http://h/bad.bin"})
    assert out["changed"] == []


def test_patch_must_be_a_non_empty_dict(rt: Runtime) -> None:
    run_id = _failed_run(rt)
    with pytest.raises(RuntimeError_):
        rt.amend_inputs(run_id, {})


def test_amend_action_reruns_the_failed_node(rt: Runtime) -> None:
    """``provide_info`` 的正规落地：改输入 + 重跑，缺一不可。

    只改输入不重跑，人补完信息还是停在原地；只重跑不改输入，等于把同一个
    失败再演一遍（真实事故里 source_url 指向不存在的文件，重跑必然再失败）。
    """
    run_id = _failed_run(rt)
    before = len(_Fail.seen)
    rt.submit_human_action(
        run_id,
        "amend",
        reason="文件名写错了",
        payload={"inputs": {"source_url": "http://h/real.bin"}},
    )
    assert len(_Fail.seen) > before, "失败节点没有被重跑"
    assert _Fail.seen[-1] == "http://h/real.bin", f"重跑时用的还是旧参数: {_Fail.seen[-1]}"


def test_amend_records_the_change_in_audit(rt: Runtime) -> None:
    run_id = _failed_run(rt)
    rt.submit_human_action(
        run_id,
        "amend",
        reason="文件名写错了",
        payload={"inputs": {"source_url": "http://h/real.bin"}},
    )
    actions = rt.store.list_human_actions(run_id)
    assert any(a["action"] == "provide_info" for a in actions)


def test_amend_without_inputs_degrades_to_resume(rt: Runtime) -> None:
    """只补充信息、不改参数是合法用法（设计里 provide_info 就包含这种情况）。

    强制要求 ``inputs`` 会把「贴一段日志供后续参考」变成报错。
    """
    run_id = _failed_run(rt)
    out = rt.submit_human_action(run_id, "amend", reason="补充日志", payload={"log": "x"})
    # 审计里记的是 Runtime 层的动作名（amend）；调用方原始枚举 provide_info
    # 由 API/MCP 层放进 payload["_requested_action"]（HTTP 那条路径）。
    actions = rt.store.list_human_actions(run_id)
    assert any(a["action"] == "amend" for a in actions)
    assert "已改输入字段" not in (out.reason or ""), "没给补丁不该声称改过参数"


def test_amend_refuses_a_running_run(rt: Runtime) -> None:
    """跑到一半改参数会让同一节点前后用两套值——必须拒绝，而不是尽力而为。"""
    run_id = _failed_run(rt)
    rt.store.set_run_status(run_id, RunStatus.RUNNING)
    with pytest.raises(Exception) as ei:
        rt.amend_inputs(run_id, {"source_url": "http://h/real.bin"})
    assert "才能改输入" in str(ei.value)
