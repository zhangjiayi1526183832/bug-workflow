"""列表接口的「正在跑哪个节点」与 run 级墙钟耗时。

对应 ISSUE-ACTIVE-NODE-1：列表行里原本没有 ``node_runs``，``_active_node_key``
于是永远拿不到「正在跑/正在等」的节点，界面只能退回游标 ``current_node``
（= 已经跑完的那一步），用户看到的就是「agent 明明在干活，列表写着我上一步」。

对应 ISSUE-RUN-ELAPSED-1：界面上只有单节点 ``duration_ms``，没有 run 级墙钟，
节点之和与真实耗时的差额（run 停在等人工/等 agent 的空档）无处显示。

约定与 ``test_api`` 一致：tmp_path 建临时库/定义，``scheduler_interval=None``
关掉后台线程，避免调度线程在断言中途改状态。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import _elapsed_ms, create_app
from bugfix.contracts import NodeStatus, RunStatus
from bugfix.runtime import Runtime

DEF_TEXT = """
id: test_flow
version: 1
nodes:
  prepare:
    type: noop
  cleanup:
    type: noop
order: [prepare, cleanup]
"""


@pytest.fixture()
def env(tmp_path: Path):
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "test_flow.yaml").write_text(DEF_TEXT, encoding="utf-8")
    runtime = Runtime(tmp_path / "api.db", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    with TestClient(app) as client:
        yield client, runtime


def _run_with_running_node(runtime: Runtime) -> str:
    """造一个 RUNNING 的 run，且 ``cleanup`` 节点真的处于 RUNNING。"""
    run = runtime.create_run({"bug_id": "22012", "title": "测试缺陷"}, def_id="test_flow")
    run_id = run["id"]
    runtime.store.set_run_status(run_id, RunStatus.RUNNING, current_node="prepare")
    nr = runtime.store.create_node_run(run_id, "cleanup")
    runtime.store.start_node(nr["id"])
    return run_id


# ---------------------------------------------------------------- active_node


def test_list_marks_the_node_that_is_running(env):
    """列表必须给出「正在跑」的节点，而不是游标指向的上一步。"""
    client, runtime = env
    _run_with_running_node(runtime)
    listed = client.get("/api/runs").json()["runs"]
    assert listed[0]["status"] == "RUNNING"
    assert listed[0]["active_node"] == "cleanup"
    # current_node 仍是已完成的 prepare：两个键语义不同，别混
    assert listed[0]["current_node"] == "prepare"


def test_list_does_not_ship_node_rows(env):
    """``node_runs`` 只是为了算 active_node 临时挂的，算完必须摘掉。

    50 条 run 每行都带整份节点行会让列表响应多出几百 KB，而列表一行只用
    ``active_node``；要看节点明细走 ``GET /api/runs/{id}``。
    """
    client, runtime = env
    run_id = _run_with_running_node(runtime)
    listed = client.get("/api/runs").json()["runs"][0]
    assert "node_runs" not in listed
    # 详情照旧带明细
    assert client.get(f"/api/runs/{run_id}").json()["node_runs"]


def test_terminal_run_is_not_annotated_with_an_old_running_node(env):
    """终态 run 不该被陈旧的 RUNNING 行「复活」成进行中。

    这种行真实存在：取消 run 时节点没被置终态。终态 run 本来就不查节点行，
    所以 active_node 恒为空，界面退回「上一步」。
    """
    client, runtime = env
    run_id = _run_with_running_node(runtime)
    runtime.store.set_run_status(
        run_id, RunStatus.WAITING_FOR_REVIEW, finish_reason="测试"
    )
    listed = client.get("/api/runs").json()["runs"][0]
    assert listed["status"] == "WAITING_FOR_REVIEW"
    assert listed["active_node"] == ""


# ---------------------------------------------------------------- elapsed_ms


def test_elapsed_is_none_before_the_run_starts():
    assert _elapsed_ms({"started_at": None, "ended_at": None}) is None
    assert _elapsed_ms({}) is None


def test_elapsed_measures_wall_clock_between_start_and_end():
    assert _elapsed_ms(
        {"started_at": "2026-12-06T15:43:19Z", "ended_at": "2026-12-07T00:07:58Z"}
    ) == 30279 * 1000


def test_elapsed_keeps_counting_while_the_run_is_open():
    """没结束就记到此刻 —— 否则进行中的 run 永远显示不出「已用」。"""
    from datetime import datetime

    now = datetime(2026, 12, 6, 16, 0, 0)
    assert _elapsed_ms({"started_at": "2026-12-06T15:43:19Z", "ended_at": None}, now) == (16 * 60 + 41) * 1000


def test_elapsed_survives_a_malformed_timestamp():
    """库里一条脏时间不该把整个列表打挂。"""
    assert _elapsed_ms({"started_at": "2026-12-06 15:43:19", "ended_at": None}) is None


def test_detail_carries_elapsed_ms(env):
    client, runtime = env
    run_id = _run_with_running_node(runtime)
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["elapsed_ms"] is not None
    assert detail["elapsed_ms"] >= 0


def test_list_carries_elapsed_ms(env):
    """列表也要有：进行中的 run 靠它在侧栏显示「已用 3 小时」。"""
    client, runtime = env
    _run_with_running_node(runtime)
    assert client.get("/api/runs").json()["runs"][0]["elapsed_ms"] is not None


# ---------------------------------------------------------------- 前端消费


def test_page_shows_wall_clock_and_node_sum(env):
    """两个数要并排出现，否则「加起来很少」这个疑问还是没人回答。"""
    client, _ = env
    html = client.get("/").text
    assert "run.elapsed_ms" in html
    assert "已用 " in html
    assert "节点合计" in html
