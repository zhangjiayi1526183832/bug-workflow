"""端到端集成测试：**真实 MCP 客户端**驱动真实服务进程内实例。

与 ``test_e2e.py`` 的分工：

* ``test_e2e.py`` 用真实引擎/能力跑 13 节点生产定义，只替换 shell 执行通道；
* 本文件替换的是**另一边**——它模拟一个外部 Harness：不 import 任何
  ``bugfix.*`` 内部模块，只通过 MCP 协议（``mcp`` 官方客户端 SDK +
  streamable-HTTP）与平台交互。

为什么需要这一层（对应 V1 验收点 §11-5「Agent 交接 + 租约 + Schema 校验」
与 P0-2「用真实 Harness 跑通 create→claim→submit→终态」）：

    此前所有「Agent 结果」都是测试里直接构造的 dict，从未走过
    MCP 传输、工具函数签名绑定、``result_schema`` 校验、租约校验这些真实链路。
    而 ``POST /mcp`` 曾经因为 ``StaticFiles`` 挂在 ``/`` 抢先匹配而恒返回 405
    （ISSUE-MCP-MOUNT-1）——单测里用裸 ``FastAPI()`` 是测不出来的。

服务用 uvicorn 真起在回环端口上（不是 ASGITransport），因此 socket、HTTP、
SSE 分块、lifespan 组合（宿主 lifespan + MCP session manager）都是真的。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
import uvicorn

from bugfix.api.app import create_app
from bugfix.runtime import Runtime

# --------------------------------------------------------------------------
# 被测定义：一个最小的 agent 工作流，与生产 13 节点定义解耦
# --------------------------------------------------------------------------

DEMO_YAML = """\
id: harness_demo
version: 1
order: [intake, analyze, plan, wrap_up]
final_status: WAITING_FOR_REVIEW
nodes:
  intake:
    # 真实能力节点：让「MCP 驱动」这一路也走一遍能力层（不只是 agent 节点）
    type: capability
    capability: intake.normalize
    params:
      bug: "{{ inputs }}"
  analyze:
    type: agent
    task: bug.analyze
    instructions: "分析这个 bug 的根因；不确定就把 needs_repro 设成 true。"
    result_schema:
      type: object
      required: [summary, needs_repro]
      properties:
        summary: {type: string}
        needs_repro: {type: boolean}
  plan:
    type: agent
    task: bug.plan_fix
    instructions: "给出修复方案。"
    result_schema:
      type: object
      required: [rationale]
      properties:
        rationale: {type: string}
  wrap_up:
    type: noop
    params:
      note: "等人工审查"
"""

#: 每个 agent 节点回传什么（模拟 LLM 产出）
RESULTS: dict[str, dict[str, Any]] = {
    "analyze": {"summary": "siftree.cc 删调用没删定义，-Werror 撞未使用函数。", "needs_repro": False},
    "plan": {"rationale": "删掉无用的 format_macaddr 静态函数。"},
}


# --------------------------------------------------------------------------
# 起一个真 uvicorn（回环端口，线程里跑）
# --------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _serve(app: Any) -> Iterator[str]:
    """在后台线程起 uvicorn，yield MCP endpoint URL。"""
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)

    # uvicorn.Server.serve() 会装信号处理器，非主线程里不允许；直接跑 _serve。
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20.0
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("uvicorn 线程提前退出")
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn 20 秒内没起来")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=20.0)


@pytest.fixture()
def live_server(tmp_path: Path) -> Iterator[tuple[str, Runtime, str]]:
    """起服务，返回 (mcp_url, runtime, base_url)。"""
    definitions = tmp_path / "definitions"
    definitions.mkdir()
    (definitions / "harness_demo.yaml").write_text(DEMO_YAML, encoding="utf-8")

    runtime = Runtime(
        tmp_path / "bugfix.sqlite3",
        definitions,
        tmp_path / "artifacts",
        default_definition="harness_demo",
    )
    app = create_app(runtime, scheduler_interval=None, mcp_path="/mcp")
    with _serve(app) as url:
        base = url[: -len("/mcp")]
        yield url, runtime, base


# --------------------------------------------------------------------------
# Harness 侧的 MCP 客户端封装（不碰 bugfix 内部）
# --------------------------------------------------------------------------


def _payload(result: Any) -> Any:
    """把 ``CallToolResult`` 还原成 Python 值。

    两个坑（都实测过）：

    * SDK 的 pydantic 模型字段是 snake_case（``is_error`` / ``structured_content``），
      不是协议里的 camelCase —— 按 camelCase 取会永远拿到默认值，错误检测静默失效；
    * 工具返回 ``null``（例如没有待办任务）时 ``content`` 是**空列表**而不是
      ``"null"`` 文本，必须显式当成 ``None``。
    """
    if getattr(result, "is_error", False):
        raise AssertionError(f"tool error: {result.content[0].text}")
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and "result" in structured:
        return structured["result"]
    if not result.content:
        return None
    return json.loads(result.content[0].text)


async def _drive(url: str) -> dict[str, Any]:
    """跑完一次 create → claim → submit 循环，返回观测到的事实。"""
    from mcp import Client
    from mcp.types import Implementation

    facts: dict[str, Any] = {"submitted": []}
    async with Client(
        url, client_info=Implementation(name="fake-harness", version="0.1")
    ) as client:
        tools = await client.list_tools()
        facts["tool_count"] = len(tools.tools)

        created = _payload(
            await client.call_tool(
                "bugfix_create_run",
                {
                    "bug_input": {"bug_id": "B-22012", "title": "STP role 计算错误"},
                    "workflow_id": "harness_demo",
                },
            )
        )
        run_id = created["run_id"]
        facts["run_id"] = run_id
        facts["create_status"] = created["status"]

        for _ in range(20):
            claimed = _payload(
                await client.call_tool(
                    "bugfix_claim_agent_task", {"worker_id": "fake-harness-01"}
                )
            )
            if not claimed:
                detail = _payload(
                    await client.call_tool("bugfix_get_run", {"run_id": run_id})
                )
                facts["final_status"] = detail["status"]
                facts["final_current_node"] = detail["current_node"]
                facts["nodes"] = [(n["node_key"], n["status"]) for n in detail["nodes"]]
                facts["artifacts"] = [(a["name"], a["rel_path"]) for a in detail["artifacts"]]
                break

            node_key = claimed["node_key"]
            facts["submitted"].append(node_key)
            facts.setdefault("schemas", {})[node_key] = claimed.get("result_schema")
            facts.setdefault("instructions", {})[node_key] = claimed.get("instructions")
            out = _payload(
                await client.call_tool(
                    "bugfix_submit_agent_result",
                    {
                        "task_id": claimed["task_id"],
                        "claim_token": claimed["claim_token"],
                        "result": RESULTS[node_key],
                    },
                )
            )
            assert out["accepted"] is True, out
        else:  # pragma: no cover - 循环没有收敛说明交接卡住了
            raise AssertionError("claim/submit 循环 20 次没结束")

        return facts


# --------------------------------------------------------------------------
# 用例
# --------------------------------------------------------------------------


def test_real_mcp_client_drives_workflow_to_final_state(
    live_server: tuple[str, Runtime, str],
) -> None:
    """真实 MCP 客户端把 run 从 create 推到 WAITING_FOR_REVIEW。"""
    url, runtime, _base = live_server
    facts = asyncio.run(_drive(url))

    assert facts["tool_count"] == 14
    assert facts["create_status"] == "WAITING_FOR_AGENT"
    assert facts["submitted"] == ["analyze", "plan"]
    assert facts["final_status"] == "WAITING_FOR_REVIEW"
    assert facts["final_current_node"] == "wrap_up"
    assert facts["nodes"] == [
        ("intake", "SUCCEEDED"),
        ("analyze", "SUCCEEDED"),
        ("plan", "SUCCEEDED"),
        ("wrap_up", "SUCCEEDED"),
    ]
    # 能力层也真的在这条链路上跑了（intake.normalize 产出了归一化快照证据）
    names = [name for name, _rel in facts["artifacts"]]
    assert "bug_input_normalized.json" in names, names

    # 每个 agent 节点的 result_schema 都真的下发给 Harness 了（§11-5）
    assert set(facts["schemas"]) == {"analyze", "plan"}
    assert facts["schemas"]["analyze"]["required"] == ["summary", "needs_repro"]
    assert facts["schemas"]["plan"]["required"] == ["rationale"]
    # 节点 instructions 也要一起给，Harness 不需要理解工作流结构（§7.2）
    assert "根因" in facts["instructions"]["analyze"]
    assert "修复方案" in facts["instructions"]["plan"]


def test_mcp_endpoint_and_static_ui_share_one_port(
    live_server: tuple[str, Runtime, str],
) -> None:
    """ISSUE-MCP-MOUNT-1 回归：MCP 与 StaticFiles 同端口，都不能被对方吃掉。"""
    import httpx

    url, _runtime, base = live_server
    with httpx.Client(base_url=base, timeout=10.0) as http:
        assert http.get("/api/health").status_code == 200
        assert http.get("/").status_code == 200
        resp = http.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0"},
                },
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert resp.status_code == 200, resp.text
        assert "mcp-session-id" in resp.headers


def test_result_schema_rejection_is_reported_not_raised(
    live_server: tuple[str, Runtime, str],
) -> None:
    """不符合 result_schema 的提交返回 accepted=false，不是抛异常。

    设计 §5.4：这种失败不消耗租约，Harness 可以就地修正后重提。
    """
    from mcp import Client
    from mcp.types import Implementation

    url, _runtime, _base = live_server

    async def scenario() -> dict[str, Any]:
        async with Client(
            url, client_info=Implementation(name="fake-harness", version="0.1")
        ) as client:
            created = _payload(
                await client.call_tool(
                    "bugfix_create_run",
                    {
                        "bug_input": {"bug_id": "B-1", "title": "schema 反例"},
                        "workflow_id": "harness_demo",
                    },
                )
            )
            claimed = _payload(
                await client.call_tool(
                    "bugfix_claim_agent_task", {"worker_id": "w-bad"}
                )
            )
            assert claimed["node_key"] == "analyze"
            # 故意漏掉必填的 needs_repro
            rejected = _payload(
                await client.call_tool(
                    "bugfix_submit_agent_result",
                    {
                        "task_id": claimed["task_id"],
                        "claim_token": claimed["claim_token"],
                        "result": {"summary": "只有摘要"},
                    },
                )
            )
            # 同一个 claim_token 还能重提（不消耗租约）
            accepted = _payload(
                await client.call_tool(
                    "bugfix_submit_agent_result",
                    {
                        "task_id": claimed["task_id"],
                        "claim_token": claimed["claim_token"],
                        "result": RESULTS["analyze"],
                    },
                )
            )
            # 业务错误必须走 is_error=True + 文本带错误码，而不是协议级异常
            bad = await client.call_tool("bugfix_get_run", {"run_id": "run_nope"})
            return {
                "run_id": created["run_id"],
                "rejected": rejected,
                "accepted": accepted,
                "bad_error_flag": bad.is_error,
                "bad_text": bad.content[0].text,
            }

    out = asyncio.run(scenario())
    assert out["rejected"]["accepted"] is False
    assert out["rejected"]["lease_consumed"] is False
    assert out["rejected"]["errors"][0]["code"] == "INVALID_RESULT"
    assert "needs_repro" in out["rejected"]["errors"][0]["message"]
    assert out["accepted"]["accepted"] is True
    assert out["bad_error_flag"] is True
    assert "RUN_NOT_FOUND" in out["bad_text"]


def test_stale_claim_over_mcp_is_tool_error_not_protocol_error(
    live_server: tuple[str, Runtime, str],
) -> None:
    """租约过期后迟到提交，经真实 MCP 传输必须是 ``is_error`` + ``STALE_CLAIM``。

    这条与 ``tests/unit/test_mcp.py::test_stale_claim_after_lease_expiry`` 的区别：
    那边直接调工具函数（``pytest.raises(MCPToolError)``），这边走完整 HTTP + SSE
    传输，验证的是「错误被 SDK 正确翻成 ``is_error``、错误码留在文本里」——
    也就是 Harness 实际能看到的样子。§5.3 把「迟到提交必须拒绝」列为分布式系统的
    基本约束，所以两种层面都要钉住。
    """
    from mcp import Client
    from mcp.types import Implementation

    url, runtime, _base = live_server

    async def scenario() -> dict[str, Any]:
        async with Client(
            url, client_info=Implementation(name="fake-harness", version="0.1")
        ) as client:
            await client.call_tool(
                "bugfix_create_run",
                {
                    "bug_input": {"bug_id": "B-2", "title": "租约过期"},
                    "workflow_id": "harness_demo",
                },
            )
            first = _payload(
                await client.call_tool(
                    "bugfix_claim_agent_task", {"worker_id": "worker-old"}
                )
            )
            # 模拟 30 分钟没人心跳：把租约打到过去（测试手段，生产由回收逻辑完成）
            with runtime.store.tx() as cur:
                cur.execute(
                    "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
                    ("2000-01-01T00:00:00Z", first["task_id"]),
                )
            second = _payload(
                await client.call_tool(
                    "bugfix_claim_agent_task", {"worker_id": "worker-new"}
                )
            )
            late = await client.call_tool(
                "bugfix_submit_agent_result",
                {
                    "task_id": first["task_id"],
                    "claim_token": first["claim_token"],
                    "result": RESULTS["analyze"],
                },
            )
            good = _payload(
                await client.call_tool(
                    "bugfix_submit_agent_result",
                    {
                        "task_id": second["task_id"],
                        "claim_token": second["claim_token"],
                        "result": RESULTS["analyze"],
                    },
                )
            )
            return {
                "reclaimed_same_task": second["task_id"] == first["task_id"],
                "token_changed": second["claim_token"] != first["claim_token"],
                "late_error": late.is_error,
                "late_text": late.content[0].text,
                "good": good,
            }

    out = asyncio.run(scenario())
    assert out["reclaimed_same_task"] is True, "过期任务应被回收后重新派发"
    assert out["token_changed"] is True
    assert out["late_error"] is True
    assert "STALE_CLAIM" in out["late_text"], out["late_text"]
    assert out["good"]["accepted"] is True
