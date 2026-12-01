"""列表接口与自动拉起控制台的接线。

为什么这条链路要单独测
----------------------
用户提的两件事都落在「看一眼才知道对不对」的位置：

* **自动起控制台**挂错地方 —— 比如接在 ``Runtime.start_run`` 上而不只是建运行，
  或者测试里真把 uvicorn 拉起来，症状分别是「跑一次起一堆进程」和「CI 卡住」；
* **列表接口的字段** —— ``/api/runs`` 原先直接回 store 的原始行，
  ``bug_input`` 藏在 ``bug_input_json`` 这个 JSON 字符串列里、``node_titles``
  压根没有。前端于是显示「(无 bug 输入)」和英文节点键名，**不报错**。

两条都只能靠断言形状来锁。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bugfix import webconsole
from bugfix.api.app import build_runtime, create_app
from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult
from bugfix.mcp import tools

MINI_YAML = """
id: brief_demo
version: 1
targets:
  local: {kind: local}
nodes:
  first:
    type: capability
    capability: t.brief
    title: "第一步"
  second:
    type: capability
    capability: t.brief
    title: "第二步"
order: [first, second]
"""


class _Brief:
    name = "t.brief"

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        return CapabilityResult(ok=True, summary="ok", outputs={})


@pytest.fixture()
def runtime(tmp_path: Path):
    registry.register(_Brief())
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "brief.yaml").write_text(MINI_YAML, encoding="utf-8")
    rt = build_runtime(tmp_path / "brief.sqlite3", defs, tmp_path / "arts")
    yield rt
    rt.close()


# ------------------------------------------------------------------ API 形状


def test_list_runs_returns_parsed_bug_input_and_titles(runtime: Any) -> None:
    """列表要能直接显示「#20861 标题」和中文节点名，而不是 JSON 字符串和英文键。"""
    client = TestClient(create_app(runtime, scheduler_interval=None))
    created = client.post(
        "/api/runs",
        json={"bug_input": {"bug_id": "20861", "title": "MLAG design: packet loss"}},
    )
    assert created.status_code == 201, created.text

    body = client.get("/api/runs").json()
    row = body["runs"][0]

    assert row["bug_input"]["bug_id"] == "20861"
    assert row["bug_input"]["title"] == "MLAG design: packet loss"
    assert "bug_input_json" not in row, "原始 JSON 字符串列不该再透出去"
    assert row["node_titles"]["first"] == "第一步"


def test_list_runs_without_bug_input_still_carries_titles(runtime: Any) -> None:
    """没有 bug_input 时也要有 node_titles —— 否则前端两个洞都不显示。"""
    client = TestClient(create_app(runtime, scheduler_interval=None))
    client.post("/api/runs", json={"bug_input": {}})
    row = client.get("/api/runs").json()["runs"][0]
    assert row["bug_input"] == {}
    assert row["node_titles"] == {"first": "第一步", "second": "第二步"}


def test_list_runs_tolerates_a_corrupt_bug_input_json(runtime: Any) -> None:
    """库里万一存了坏 JSON，列表整页不该 500。"""
    client = TestClient(create_app(runtime, scheduler_interval=None))
    client.post("/api/runs", json={"bug_input": {"bug_id": "B-1"}})
    with runtime.store.tx() as cur:
        cur.execute("UPDATE workflow_run SET bug_input_json = ?", ("{not json",))
    resp = client.get("/api/runs")
    assert resp.status_code == 200, resp.text
    assert resp.json()["runs"][0]["bug_input"] == {}


def test_mcp_list_runs_carries_the_current_node_title(runtime: Any) -> None:
    """MCP 侧同理：拿到 current_node 还得再查一次才知道那是哪一步，纯属浪费。"""
    run = runtime.create_run({"bug_id": "B-1"}, def_id="brief_demo")
    runtime.start_run(run["id"])

    payload = tools.bugfix_list_runs(runtime)
    row = payload["runs"][0]
    assert row["current_node"] == "second"
    assert row["current_node_title"] == "第二步"


# ------------------------------------------------------------------ 自动拉起


def test_create_run_starts_the_console(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """建运行必须顺手把控制台拉起来——用户明确要求「不要我自己手动运行」。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    calls: list[str] = []
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)

    class _Proc:
        pid = 999

        def poll(self):
            return None

    def fake_spawn(args, *, cwd, log_path):
        calls.append(" ".join(args))
        return _Proc()

    monkeypatch.setattr(webconsole, "_spawn", fake_spawn)

    out = tools.bugfix_create_run(runtime, {"bug_id": "B-1"}, workflow_id="brief_demo")

    assert len(calls) == 1, "应当只拉起一次"
    assert "-m bugfix" in calls[0]
    # 返回体里要带地址，agent 才能告诉用户去哪个页面看
    assert out["console"]["url"].startswith("http://")
    assert out["console"]["started"] is True


def test_create_run_survives_a_broken_console(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """控制台起不来不能让建运行失败——两件事的重要性不对等。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)

    def boom(*a, **k):
        raise OSError("模拟起不来")

    monkeypatch.setattr(webconsole, "_spawn", boom)

    out = tools.bugfix_create_run(runtime, {"bug_id": "B-1"}, workflow_id="brief_demo")

    assert out["run_id"].startswith("run_")
    assert out["console"]["started"] is False
    assert "模拟起不来" in out["console"]["reason"]
