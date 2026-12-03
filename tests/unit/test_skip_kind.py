"""SKIPPED 的三种来源必须能分开（用户要求：网页上「跳过」是不是真跳过）。

同一个 ``NodeStatus.SKIPPED`` 在库里对应三件不同的事，混用一个中文词会误导：

* ``when``：节点的 ``when`` 条件为假，引擎自动跳过。**真没执行**，这次 run
  本来就不需要它（本次事故里 ``reproduce`` 因为 ``needs_repro=false``、
  ``build_params`` 因为 ``build_command`` 已直填）。
* ``human_skip``：人工 ``skip_node`` 绕过失败节点。**真没跑成功**，后继是在
  「缺这个节点的产出」的前提下继续的（本次 ``build`` 超时后跳过去做 deploy）。
* ``superseded_retry``：人工 ``retry_node`` 把这行历史置 SKIPPED。**不是跳过**，
  同一个节点后面还有一次尝试且成功了（本次 ``verify_fix``）。

后端在 ``/api/runs`` 与 ``/api/runs/{id}`` 的每条 node_run 上派生 ``skip_kind``，
前端据此换文案。这里锁住派生规则与三条落库来源。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import _annotate_skip_kinds, create_app
from bugfix.contracts import NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.runtime import Runtime

DEF_TEXT = """
id: skip_flow
version: 1
nodes:
  prepare:
    type: noop
  guard:
    type: noop
    when: inputs.need_guard == true
order: [prepare, guard]
"""


# --------------------------------------------------------------------------
# 派生规则（纯函数，不碰 db）
# --------------------------------------------------------------------------


def test_when_skip_is_labelled_when() -> None:
    run = {
        "node_runs": [
            {"node_key": "guard", "status": "SKIPPED", "error": {"code": "SKIPPED", "message": "when 条件为假: x", "source": "when"}}
        ]
    }
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == "when"


def test_when_skip_falls_back_to_message_prefix() -> None:
    """老行没有 ``source`` 字段（加了标记之前写进去的），靠 message 前缀识别。"""
    run = {
        "node_runs": [
            {"node_key": "guard", "status": "SKIPPED", "error": {"code": "SKIPPED", "message": "when 条件为假: abc"}}
        ]
    }
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == "when"


def test_human_skip_is_labelled_human_skip() -> None:
    run = {
        "node_runs": [
            {
                "node_key": "build",
                "status": "SKIPPED",
                "error": {
                    "code": "BUILD_TIMEOUT",
                    "message": "超时",
                    "superseded_by_human": True,
                    "superseded_reason": "跳过编译",
                    "superseded_kind": "skip",
                },
            }
        ]
    }
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == "human_skip"


def test_retry_supersede_is_not_counted_as_skip() -> None:
    """retry 归档的行必须标成 superseded_retry，绝不能显示成「跳过」。"""
    run = {
        "node_runs": [
            {
                "node_key": "verify_fix",
                "status": "SKIPPED",
                "error": {
                    "code": "GATE_FAILED",
                    "message": "门禁未通过",
                    "superseded_by_human": True,
                    "superseded_reason": "人工重试",
                    "superseded_kind": "retry",
                },
            }
        ]
    }
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == "superseded_retry"


def test_old_row_without_kind_defaults_to_retry() -> None:
    """加 ``superseded_kind`` 之前落库的行只有 ``superseded_by_human``。

    那时的 SKIPPED 全部来自 ``reset_failed_node_run``，而 ``skip_node`` 是后加的
    人工动作，历史数据里出现最多的就是 retry 归档，所以默认按 retry 解释。
    """
    run = {
        "node_runs": [
            {"node_key": "x", "status": "SKIPPED", "error": {"superseded_by_human": True}}
        ]
    }
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == "superseded_retry"


def test_non_skipped_rows_are_untouched() -> None:
    run = {
        "node_runs": [
            {"node_key": "a", "status": "SUCCEEDED", "error": {"superseded_by_human": True}},
            {"node_key": "b", "status": "FAILED"},
        ]
    }
    _annotate_skip_kinds(run)
    assert "skip_kind" not in run["node_runs"][0]
    assert "skip_kind" not in run["node_runs"][1]


def test_rows_without_error_dict_are_tolerated() -> None:
    """``error`` 可能是 None（store 行没有 error_json 时），不能炸。"""
    run = {"node_runs": [{"node_key": "a", "status": "SKIPPED", "error": None}]}
    _annotate_skip_kinds(run)
    assert run["node_runs"][0]["skip_kind"] == ""


# --------------------------------------------------------------------------
# 落库来源：when 跳过带 source、人工动作带 superseded_kind
# --------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "skip.db")
    s.init_schema()
    yield s
    s.close()


def _seed_skipped(store: Store, run_id: str, **kwargs) -> dict:
    nr = store.create_node_run(run_id, "guard", 0, 0, {})
    store.start_node(nr["id"])
    store.mark_node_skipped(nr["id"], "when 条件为假: x", **kwargs)
    return nr


def _new_run(store: Store) -> str:
    run = store.create_run("skip_flow", 1, {"bug_id": "B", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    return run["id"]


def test_mark_node_skipped_records_source(store: Store) -> None:
    run_id = _new_run(store)
    _seed_skipped(store, run_id, source="when")
    row = store.find_node_run(run_id, "guard", 0)[0]
    assert row["status"] == NodeStatus.SKIPPED.value
    assert row["error"]["source"] == "when"


def test_mark_node_skipped_without_source_keeps_error_clean(store: Store) -> None:
    """不传 source 时不能凭空塞个空字符串字段（老调用方/测试不受影响）。"""
    run_id = _new_run(store)
    _seed_skipped(store, run_id)
    row = store.find_node_run(run_id, "guard", 0)[0]
    assert "source" not in row["error"]


def test_reset_failed_records_kind(store: Store) -> None:
    run_id = _new_run(store)
    nr = store.create_node_run(run_id, "guard", 0, 0, {})
    store.start_node(nr["id"])
    store.finish_node(nr["id"], NodeStatus.FAILED, error={"code": "BOOM", "message": "?"})

    store.reset_failed_node_run(run_id, reason="跳过", kind="skip")

    row = store.find_node_run(run_id, "guard", 0)[0]
    assert row["status"] == NodeStatus.SKIPPED.value
    assert row["error"]["superseded_kind"] == "skip"


def test_reset_failed_defaults_to_retry_kind(store: Store) -> None:
    run_id = _new_run(store)
    nr = store.create_node_run(run_id, "guard", 0, 0, {})
    store.start_node(nr["id"])
    store.finish_node(nr["id"], NodeStatus.FAILED, error={"code": "BOOM", "message": "?"})

    store.reset_failed_node_run(run_id)

    row = store.find_node_run(run_id, "guard", 0)[0]
    assert row["error"]["superseded_kind"] == "retry"


# --------------------------------------------------------------------------
# 端到端：API 返回上真的能看到 skip_kind
# --------------------------------------------------------------------------


@pytest.fixture()
def api_env(tmp_path: Path):
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "skip_flow.yaml").write_text(DEF_TEXT, encoding="utf-8")
    runtime = Runtime(tmp_path / "api.db", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    with TestClient(app) as client:
        yield client, runtime


def test_api_exposes_when_skip_kind(api_env) -> None:
    """need_guard 没给 ⇒ guard 的 when 为假 ⇒ 详情页该看到「条件跳过」。"""
    client, _ = api_env
    r = client.post("/api/runs", json={"bug_input": {"bug_id": "B", "title": "t"}})
    assert r.status_code == 201, r.text
    run_id = r.json()["id"]
    client.post(f"/api/runs/{run_id}/start")

    run = client.get(f"/api/runs/{run_id}").json()
    rows = [x for x in run["node_runs"] if x["node_key"] == "guard"]
    assert rows and rows[-1]["status"] == "SKIPPED"
    assert rows[-1]["skip_kind"] == "when"
    # 落库时就要带来源标记。只靠 message 前缀识别太脆——哪天文案改一个词，
    # 历史行就全变成「原因不明」，所以引擎必须显式写 source。
    assert rows[-1]["error"]["source"] == "when"


def test_api_exposes_human_skip_kind(api_env) -> None:
    client, runtime = api_env
    r = client.post("/api/runs", json={"bug_input": {"bug_id": "B", "title": "t"}})
    assert r.status_code == 201, r.text
    run_id = r.json()["id"]
    store = runtime.store
    nr = store.create_node_run(run_id, "guard", 0, 0, {})
    store.start_node(nr["id"])
    store.finish_node(nr["id"], NodeStatus.FAILED, error={"code": "BOOM", "message": "?"})
    store.reset_failed_node_run(run_id, reason="跳过", kind="skip")

    run = client.get(f"/api/runs/{run_id}").json()
    rows = [x for x in run["node_runs"] if x["node_key"] == "guard"]
    assert rows[-1]["skip_kind"] == "human_skip"
