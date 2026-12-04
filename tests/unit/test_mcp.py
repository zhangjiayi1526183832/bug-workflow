"""MCP 工具层单测：15 个工具的签名/返回值、claim→submit 全流程、STALE_CLAIM、人工动作映射。

只测 ``bugfix/mcp/`` 这一层：不碰 Engine/Store 的内部规则（那些由
``test_foundation.py`` / ``test_loop_exit.py`` 覆盖），这里验证的是
「设计 §7 的接口契约在 MCP 层是否被正确实现」。
"""

from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path

import anyio
import pytest
from starlette.testclient import TestClient

from bugfix.contracts import RunStatus
from bugfix.mcp import server as mcp_server
from bugfix.mcp import tools
from bugfix.runtime import Runtime

# --------------------------------------------------------------------------
# 测试夹具
# --------------------------------------------------------------------------

#: 最小可用定义：noop → agent → noop，用于跑通「领任务 → 回传 → 终态」。
DEMO_YAML = """
id: mcp_demo
version: 1
order: [intake, analyze, wrap_up]
final_status: WAITING_FOR_REVIEW
nodes:
  intake:
    type: noop
  analyze:
    type: agent
    task: bug.analyze
    instructions: "分析这个 bug 的根因，不确定就设 needs_repro=true。"
    result_schema:
      type: object
      required: [summary, needs_repro]
      properties:
        summary: {type: string}
        needs_repro: {type: boolean}
  wrap_up:
    type: noop
"""

#: 带门禁的定义：门禁不过就停到 WAITING_FOR_HUMAN，用于人工介入相关工具。
GATE_YAML = """
id: mcp_gate
version: 1
order: [analyze, done_gate]
gates:
  done:
    accept_when: ["true"]
nodes:
  analyze:
    type: agent
    task: bug.analyze
    instructions: "给出结论。"
    result_schema:
      type: object
      required: [summary]
      properties:
        summary: {type: string}
  done_gate:
    type: gate
    gate: done
"""


#: 能力缺失导致节点失败的定义：用于验证 node_failed / retry_node 路径。
#: 能力名故意不存在，引擎会以 CAPABILITY_MISSING 失败并转人工。
CAPFAIL_YAML = """
id: mcp_capfail
version: 1
order: [run_suite, done]
nodes:
  run_suite:
    type: capability
    capability: no.such.capability
    params: {}
    on_exhausted: pause_for_human
  done:
    type: noop
"""


def _build_runtime(tmp_path: Path) -> Runtime:
    """在临时目录里造 Runtime（定义走临时 YAML，不依赖 lead 的 definitions/）。"""
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "01_mcp_demo.yaml").write_text(DEMO_YAML, encoding="utf-8")
    (defs / "02_mcp_gate.yaml").write_text(GATE_YAML, encoding="utf-8")
    (defs / "03_mcp_capfail.yaml").write_text(CAPFAIL_YAML, encoding="utf-8")
    return Runtime(tmp_path / "bugfix.db", defs, tmp_path / "artifacts")


@pytest.fixture()
def runtime(tmp_path: Path):
    rt = _build_runtime(tmp_path)
    try:
        yield rt
    finally:
        rt.close()


def _start_demo(runtime: Runtime) -> dict:
    """建一个跑到 agent 节点停下的 run，返回 create_run 的结果。"""
    return tools.bugfix_create_run(
        runtime, {"bug_id": "B-1", "title": "t"}, workflow_id="mcp_demo"
    )


def _force_running(runtime: Runtime, run_id: str) -> None:
    """把 run 直接置为 RUNNING。

    用于测 pause：引擎是同步跑到底的，从 MCP 侧看到的状态通常已经不在 RUNNING，
    而 Runtime 只允许 ``RUNNING → PAUSED``。这是 Runtime 的能力缺口，
    不能靠工具层绕过，只能在测试里造出前置状态。
    """
    runtime.store.set_run_status(run_id, RunStatus.RUNNING)


# --------------------------------------------------------------------------
# 1. 签名与注册
# --------------------------------------------------------------------------


def test_tool_registry_has_15_functions_in_design_order() -> None:
    """15 个工具都在，且顺序与设计 §7 一致（第 15 个是 ISSUE-DEF-RELOAD-1 的重载入口）。"""
    expected = [
        "bugfix_create_run",
        "bugfix_get_run",
        "bugfix_get_logs",
        "bugfix_pause_run",
        "bugfix_resume_run",
        "bugfix_cancel_run",
        "bugfix_list_runs",
        "bugfix_claim_agent_task",
        "bugfix_heartbeat",
        "bugfix_submit_agent_result",
        "bugfix_get_pending_human",
        "bugfix_submit_human_action",
        "bugfix_list_artifacts",
        "bugfix_read_artifact",
        "bugfix_reload_definitions",
    ]
    assert list(mcp_server.TOOL_REGISTRY) == expected
    # 每个函数第一个参数都是 runtime（TOOL_REGISTRY 存的是原函数，带 runtime 入参）
    for name, fn in mcp_server.TOOL_REGISTRY.items():
        first = next(iter(inspect.signature(fn).parameters))
        assert first == "runtime", name


def test_server_registers_tools_without_runtime_param(runtime: Runtime) -> None:
    """MCP 侧看到的 input_schema 必须不含 runtime —— Harness 不该知道 Runtime 存在。"""
    srv = mcp_server.create_server(runtime)
    listed = anyio.run(srv.list_tools)
    assert len(listed) == 15
    names = {t.name for t in listed}
    assert names == set(mcp_server.MCP_TOOL_NAMES)

    by_name = {t.name: t for t in listed}
    for t in listed:
        assert "runtime" not in (t.input_schema.get("properties") or {})
        assert t.description, f"{t.name} 缺少描述"

    create_schema = by_name["bugfix_create_run"].input_schema
    assert create_schema["required"] == ["bug_input"]
    assert create_schema["properties"]["workflow_id"]["default"] == "bug_fix"
    assert create_schema["properties"]["version"]["default"] == "latest"

    submit_schema = by_name["bugfix_submit_agent_result"].input_schema
    assert set(submit_schema["required"]) == {"task_id", "claim_token", "result"}

    read_schema = by_name["bugfix_read_artifact"].input_schema
    assert read_schema["properties"]["max_bytes"]["default"] == 65536


# --------------------------------------------------------------------------
# 2. 15 个工具都能调用且返回可序列化
# --------------------------------------------------------------------------


def test_all_15_tools_callable_and_json_serializable(runtime: Runtime, tmp_path: Path) -> None:
    """逐个调用 15 个工具，返回值都必须能 ``json.dumps``。"""
    results: dict[str, object] = {}

    # --- 运行管理（create 内部已经 start）
    created = _start_demo(runtime)
    assert created["status"] == RunStatus.WAITING_FOR_AGENT.value
    assert created["current_node"] == "analyze"
    run_id = created["run_id"]
    results["bugfix_create_run"] = created

    results["bugfix_get_run"] = tools.bugfix_get_run(runtime, run_id)
    results["bugfix_get_logs"] = tools.bugfix_get_logs(runtime, run_id, limit=50)
    results["bugfix_list_runs"] = tools.bugfix_list_runs(runtime)

    # --- Agent 任务：claim → heartbeat → 先交个不合规的结果 → 再交合规结果
    task = tools.bugfix_claim_agent_task(runtime, "worker-1")
    assert task is not None
    results["bugfix_claim_agent_task"] = task

    hb = tools.bugfix_heartbeat(runtime, task["task_id"], task["claim_token"])
    assert isinstance(hb["lease_expires_at"], str), "心跳必须解出字符串时间戳（Runtime 会多包一层 dict）"
    results["bugfix_heartbeat"] = hb

    rejected = tools.bugfix_submit_agent_result(
        runtime, task["task_id"], task["claim_token"], {"summary": "缺 needs_repro"}
    )
    assert rejected["accepted"] is False
    assert rejected["errors"][0]["code"] == "INVALID_RESULT"
    assert rejected["lease_consumed"] is False

    accepted = tools.bugfix_submit_agent_result(
        runtime, task["task_id"], task["claim_token"],
        {"summary": "根因是计时器未重启", "needs_repro": False},
    )
    assert accepted["accepted"] is True
    assert accepted["next"]["status"] == RunStatus.WAITING_FOR_REVIEW.value
    results["bugfix_submit_agent_result"] = accepted

    # --- 人工介入（用带门禁的 run 造出 WAITING_FOR_HUMAN）
    gate_run = tools.bugfix_create_run(runtime, {"bug_id": "B-2"}, workflow_id="mcp_gate")
    gate_task = tools.bugfix_claim_agent_task(runtime, "worker-2", run_id=gate_run["run_id"])
    tools.bugfix_submit_agent_result(
        runtime, gate_task["task_id"], gate_task["claim_token"], {"summary": "无 verdict"}
    )
    assert tools.bugfix_get_run(runtime, gate_run["run_id"])["status"] == RunStatus.WAITING_FOR_HUMAN.value

    pending = tools.bugfix_get_pending_human(runtime, gate_run["run_id"])
    assert len(pending) == 1
    assert pending[0]["action"] == "gate_failed"
    assert isinstance(pending[0]["payload"], dict), "payload 必须从 JSON 字符串解码成对象"
    results["bugfix_get_pending_human"] = pending

    human = tools.bugfix_submit_human_action(
        runtime, gate_run["run_id"], pending[0]["node_run_id"], "approve",
        reason="证据已人工核对", payload={"by": "tester"},
    )
    assert human["runtime_action"] == "resume"
    results["bugfix_submit_human_action"] = human

    # --- pause / resume：Runtime 只允许 RUNNING→PAUSED，先造前置状态
    pause_run = tools.bugfix_create_run(runtime, {"bug_id": "B-3"}, workflow_id="mcp_demo")
    _force_running(runtime, pause_run["run_id"])
    paused = tools.bugfix_pause_run(runtime, pause_run["run_id"], reason="人工暂停")
    assert paused["status"] == RunStatus.PAUSED.value
    results["bugfix_pause_run"] = paused

    results["bugfix_resume_run"] = tools.bugfix_resume_run(runtime, pause_run["run_id"], reason="继续")

    # --- cancel
    cancel_run = tools.bugfix_create_run(runtime, {"bug_id": "B-4"}, workflow_id="mcp_demo")
    cancelled = tools.bugfix_cancel_run(runtime, cancel_run["run_id"], reason="不需要了")
    assert cancelled["status"] == RunStatus.CANCELLED.value
    results["bugfix_cancel_run"] = cancelled

    # --- 产物：手工落一个文件 + 一条 artifact 记录（等价于能力节点写过证据）
    art_dir = Path(runtime.artifact_root) / "artifacts" / run_id / "nr_demo"
    art_dir.mkdir(parents=True, exist_ok=True)
    payload = "回归日志：全部通过\n"
    # 必须按字节写：Windows 上 write_text 会把 \n 翻译成 \r\n，
    # 那样 sha256 与读回来的内容都和 payload 对不上。
    (art_dir / "regression.log").write_bytes(payload.encode("utf-8"))
    sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    art_id = runtime.store.add_artifact(
        run_id, None, "regression.log", f"artifacts/{run_id}/nr_demo/regression.log",
        sha, len(payload.encode("utf-8")), "text/plain",
    )

    listed = tools.bugfix_list_artifacts(runtime, run_id)
    assert listed["count"] == 1
    assert Path(listed["artifacts"][0]["path"]).is_file()
    results["bugfix_list_artifacts"] = listed

    read = tools.bugfix_read_artifact(runtime, art_id)
    assert read["content"] == payload
    assert read["truncated"] is False
    assert read["sha256"] == sha
    results["bugfix_read_artifact"] = read

    # --- 定义重载（ISSUE-DEF-RELOAD-1）
    reloaded = tools.bugfix_reload_definitions(runtime)
    assert reloaded["errors"] == []
    assert reloaded["definitions"] > 0
    assert reloaded["definitions"] == len(reloaded["definitions_detail"])
    results["bugfix_reload_definitions"] = reloaded

    # --- 全部返回值必须 JSON 可序列化
    assert len(results) == 15
    for name, value in results.items():
        json.dumps(value, ensure_ascii=False)  # 抛 TypeError 就说明混进了不可序列化对象


# --------------------------------------------------------------------------
# 3. claim → submit 全流程与租约
# --------------------------------------------------------------------------


def test_claim_returns_null_when_nothing_pending(runtime: Runtime) -> None:
    """没有待办任务时返回 None（MCP 侧是 null），不是空 dict。"""
    assert tools.bugfix_claim_agent_task(runtime, "worker-idle") is None


def test_claim_then_submit_full_flow(runtime: Runtime) -> None:
    """完整三步：create → claim → submit，且 claim 返回设计 §7.2 规定的字段。"""
    created = _start_demo(runtime)
    task = tools.bugfix_claim_agent_task(runtime, "harness-win-01")
    assert task is not None

    for key in ("task_id", "claim_token", "lease_expires_at", "node_key",
                "iteration", "inputs", "instructions", "result_schema"):
        assert key in task, f"claim 返回缺字段 {key}"
    assert task["node_key"] == "analyze"
    assert task["iteration"] == 0
    assert "根因" in task["instructions"]
    assert task["result_schema"]["required"] == ["summary", "needs_repro"]
    assert task["run_id"] == created["run_id"]

    # 领走之后同一 run 不该再被别的 worker 领到（同 run 同时只有一个活跃 Agent 任务）
    assert tools.bugfix_claim_agent_task(runtime, "harness-win-02") is None

    outcome = tools.bugfix_submit_agent_result(
        runtime, task["task_id"], task["claim_token"], {"summary": "ok", "needs_repro": False}
    )
    assert outcome["accepted"] is True
    final = tools.bugfix_get_run(runtime, created["run_id"])
    assert final["status"] == RunStatus.WAITING_FOR_REVIEW.value
    assert final["ended_at"]


def test_stale_claim_after_lease_expiry(runtime: Runtime) -> None:
    """租约过期后原 claim_token 作废：迟到提交必须返回 STALE_CLAIM（§5.3）。"""
    _start_demo(runtime)
    first = tools.bugfix_claim_agent_task(runtime, "worker-old")
    assert first is not None

    # 把租约打到过去（模拟 30 分钟无人心跳）。用 store 直接改是测试手段，
    # 生产上由 Scheduler / claim 时的回收逻辑完成。
    with runtime.store.tx() as cur:
        cur.execute(
            "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00Z", first["task_id"]),
        )

    second = tools.bugfix_claim_agent_task(runtime, "worker-new")
    assert second is not None
    assert second["task_id"] == first["task_id"], "过期任务应被回收后重新派发"
    assert second["claim_token"] != first["claim_token"]

    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_submit_agent_result(
            runtime, first["task_id"], first["claim_token"],
            {"summary": "迟到的结果", "needs_repro": False},
        )
    assert excinfo.value.code == "STALE_CLAIM"

    # 新 token 仍可正常提交
    ok = tools.bugfix_submit_agent_result(
        runtime, second["task_id"], second["claim_token"],
        {"summary": "新 worker 的结果", "needs_repro": False},
    )
    assert ok["accepted"] is True


def test_heartbeat_with_bad_token_is_stale_claim(runtime: Runtime) -> None:
    """心跳凭据不匹配同样按 STALE_CLAIM 处理。"""
    _start_demo(runtime)
    task = tools.bugfix_claim_agent_task(runtime, "worker-hb")
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_heartbeat(runtime, task["task_id"], "bogus-token")
    assert excinfo.value.code == "STALE_CLAIM"


# --------------------------------------------------------------------------
# 4. 人工动作枚举映射
# --------------------------------------------------------------------------


def test_action_map_matches_design_enum() -> None:
    """§7.3 的五个枚举必须全部有映射，且 reject→abort、retry_node→retry。"""
    assert set(tools.ACTION_MAP) == {
        "approve", "reject", "provide_info", "skip_node", "retry_node",
    }
    assert tools.ACTION_MAP["reject"] == "abort"
    assert tools.ACTION_MAP["retry_node"] == "retry"
    # skip 是独立动作（把失败节点置 SKIPPED 后从后继继续），
    # 不能塌缩成 retry（会重跑同一节点）或 resume（会忽略失败）。
    assert tools.ACTION_MAP["skip_node"] == "skip"
    # provide_info 是「补充信息后继续」：只回 resume 的话它等于空动作
    # （节点已 FAILED，resume 什么也不做），见 ISSUE-PROVIDE-INFO-EMPTY-1。
    assert tools.ACTION_MAP["provide_info"] == "amend"
    assert set(tools.ACTION_MAP.values()) <= {"resume", "retry", "abort", "skip", "amend"}


def test_reject_maps_to_abort_and_cancels_run(runtime: Runtime) -> None:
    """``reject`` 必须真的走到 Runtime 的 abort 分支（run 变 CANCELLED）。"""
    gate_run = _make_waiting_human(runtime)
    result = tools.bugfix_submit_human_action(
        runtime, gate_run["run_id"], gate_run["node_run_id"], "reject", reason="结论不成立"
    )
    assert result["runtime_action"] == "abort"
    assert result["status"] == RunStatus.CANCELLED.value


def test_retry_node_maps_to_retry(runtime: Runtime) -> None:
    """``retry_node`` 走 Runtime 的 retry 分支（失败节点置 SKIPPED，指针回退后重跑）。

    ``_run_gate`` 曾因固定 ``attempt=0`` 在重试时撞 UNIQUE 约束
    （ISSUE-MCP-1），lead 已修（attempt 由调用方按已有记录数传入）。
    这里用「能力缺失」场景覆盖 Runtime→Store 的重试链路；
    门禁节点本身的重入路径由 ``test_retry_node_on_gate_failure_creates_new_attempt``
    专门回归。
    """
    created = tools.bugfix_create_run(
        runtime, {"bug_id": "B-RETRY"}, workflow_id="mcp_capfail"
    )
    assert created["status"] == RunStatus.WAITING_FOR_HUMAN.value
    pending = tools.bugfix_get_pending_human(runtime, created["run_id"])
    assert pending and pending[0]["action"] == "node_failed"

    result = tools.bugfix_submit_human_action(
        runtime, created["run_id"], pending[0]["node_run_id"], "retry_node", reason="重跑"
    )
    assert result["runtime_action"] == "retry"
    events = tools.bugfix_get_logs(runtime, created["run_id"], limit=200)["events"]
    assert any(e["type"] == "human.node_reset" for e in events)
    # 失败节点被人工放弃后置 SKIPPED，重跑产生 attempt=1 的新记录
    nodes = tools.bugfix_get_run(runtime, created["run_id"])["nodes"]
    assert [n["status"] for n in nodes] == ["SKIPPED", "FAILED"]
    assert [n["attempt"] for n in nodes] == [0, 1]


def test_retry_node_on_gate_failure_creates_new_attempt(runtime: Runtime) -> None:
    """门禁失败后 ``retry_node`` 重入 gate 节点：旧记录 SKIPPED、新记录 attempt=1。

    这是 ISSUE-MCP-1 的原始触发场景：``_run_gate`` 旧实现硬编码 ``attempt=0``，
    门禁重入时第二条记录撞 UNIQUE(run_id, node_key, iteration, attempt)。
    修复后 attempt 由 ``_execute`` 按 ``len(existing)`` 算出——旧 FAILED 记录
    被 retry 置为 SKIPPED 后仍非 SUCCEEDED，参与计数，于是新记录拿到 attempt=1。

    重入后 analyze 不会被重跑（``_rewind_to`` 把指针放在 analyze，即
    done_gate 的前驱），引擎直接重执行 done_gate；因 submit 的 summary 不含
    verdict 且该 gate 默认 require_verdict=True，门禁再次判定 undetermined，
    run 再次停在 WAITING_FOR_HUMAN——这正是可断言的稳定终点。
    """
    gate_run = _make_waiting_human(runtime)
    run_id = gate_run["run_id"]

    result = tools.bugfix_submit_human_action(
        runtime, run_id, gate_run["node_run_id"], "retry_node", reason="补齐 verdict 后重判"
    )
    assert result["runtime_action"] == "retry"
    # 没有撞 UNIQUE 约束、没有抛异常，就是本测试要抓的回归。
    assert result["status"] == RunStatus.WAITING_FOR_HUMAN.value

    nodes = tools.bugfix_get_run(runtime, run_id)["nodes"]
    gate_records = [n for n in nodes if n["node_key"] == "done_gate"]
    assert [r["status"] for r in gate_records] == ["SKIPPED", "FAILED"]
    assert [r["attempt"] for r in gate_records] == [0, 1]
    new_err = gate_records[1]["error"]
    assert new_err["code"] == "GATE_FAILED"
    assert not new_err.get("superseded_by_human")

    pending = tools.bugfix_get_pending_human(runtime, run_id)
    assert pending and pending[0]["action"] == "gate_failed"


def test_skip_node_maps_to_skip_and_says_no_evidence(runtime: Runtime) -> None:
    """``skip_node`` 现在是真的跳过：失败节点置 SKIPPED，从后继继续。

    同时必须如实告知「该节点没有产出证据」——跳过不是成功，
    下游拿不到原本应有的测试结果。
    """
    gate_run = _make_waiting_human(runtime)
    result = tools.bugfix_submit_human_action(
        runtime, gate_run["run_id"], gate_run["node_run_id"], "skip_node", reason="跳过"
    )
    assert result["runtime_action"] == "skip"
    assert result["note"] == tools.SKIP_NODE_NOTE
    assert "SKIPPED" in result["note"]


def test_approve_maps_to_resume(runtime: Runtime) -> None:
    """``approve`` 是纯放行：不改参数、不重跑失败节点。"""
    gate_run = _make_waiting_human(runtime)
    result = tools.bugfix_submit_human_action(
        runtime, gate_run["run_id"], gate_run["node_run_id"], "approve"
    )
    assert result["runtime_action"] == "resume"
    assert result["note"] == ""


def test_provide_info_can_carry_an_input_patch(runtime: Runtime) -> None:
    """``provide_info`` 落成 ``amend``：带 inputs 就改参数，并给出提示。"""
    gate_run = _make_waiting_human(runtime)
    result = tools.bugfix_submit_human_action(
        runtime,
        gate_run["run_id"],
        gate_run["node_run_id"],
        "provide_info",
        payload={"inputs": {"source_url": "http://h/real.bin"}},
    )
    assert result["runtime_action"] == "amend"
    assert "浅合并" in result["note"]


def test_unknown_human_action_is_rejected(runtime: Runtime) -> None:
    """枚举外的动作必须在工具层就拒掉，不能透传给 Runtime（它会当成 resume 静默放行）。"""
    created = _start_demo(runtime)
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_submit_human_action(runtime, created["run_id"], None, "looks_good")
    assert excinfo.value.code == "INVALID_ACTION"
    assert "looks_good" in excinfo.value.message


def _make_waiting_human(runtime: Runtime) -> dict:
    """造一个停在门禁失败、等待人工的 run。"""
    created = tools.bugfix_create_run(runtime, {"bug_id": "B-GATE"}, workflow_id="mcp_gate")
    task = tools.bugfix_claim_agent_task(runtime, "worker-gate", run_id=created["run_id"])
    tools.bugfix_submit_agent_result(
        runtime, task["task_id"], task["claim_token"], {"summary": "没有 verdict，门禁无法判定"}
    )
    pending = tools.bugfix_get_pending_human(runtime, created["run_id"])
    assert pending, "门禁未通过应产生一条待人工处理事项"
    return {"run_id": created["run_id"], "node_run_id": pending[0]["node_run_id"]}


# --------------------------------------------------------------------------
# 5. 错误约定与边界
# --------------------------------------------------------------------------


def test_missing_run_raises_run_not_found(runtime: Runtime) -> None:
    for call in (
        lambda: tools.bugfix_get_run(runtime, "run_does_not_exist"),
        lambda: tools.bugfix_pause_run(runtime, "run_does_not_exist"),
        lambda: tools.bugfix_cancel_run(runtime, "run_does_not_exist"),
        lambda: tools.bugfix_get_logs(runtime, "run_does_not_exist"),
        lambda: tools.bugfix_list_artifacts(runtime, "run_does_not_exist"),
    ):
        with pytest.raises(tools.MCPToolError) as excinfo:
            call()
        assert excinfo.value.code == "RUN_NOT_FOUND"


def test_get_logs_incremental_pagination(runtime: Runtime) -> None:
    """``next_seq`` 能用于增量拉取，不重复也不丢事件。"""
    created = _start_demo(runtime)
    first = tools.bugfix_get_logs(runtime, created["run_id"], limit=2)
    assert len(first["events"]) <= 2
    second = tools.bugfix_get_logs(runtime, created["run_id"], since_seq=first["next_seq"], limit=50)
    seqs = [e["seq"] for e in first["events"]] + [e["seq"] for e in second["events"]]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs)), "增量拉取不应重复"


def test_get_logs_filters_by_node_run(runtime: Runtime) -> None:
    """``node_run_id`` 过滤在工具层做（Runtime.get_logs 不支持按节点过滤）。"""
    created = _start_demo(runtime)
    task = tools.bugfix_claim_agent_task(runtime, "worker-nf")
    out = tools.bugfix_get_logs(runtime, created["run_id"], node_run_id=task["task_id"], limit=100)
    assert out["filtered_by_node"] == task["task_id"]
    assert out["events"], "该节点至少应留下 node.entered 事件"
    assert {e["node_key"] for e in out["events"]} == {"analyze"}


def test_read_artifact_truncates(runtime: Runtime) -> None:
    """超过 ``max_bytes`` 时截断并标记 truncated，同时给出文件全量 sha256。"""
    created = _start_demo(runtime)
    run_id = created["run_id"]
    art_dir = Path(runtime.artifact_root) / "artifacts" / run_id
    art_dir.mkdir(parents=True, exist_ok=True)
    body = "x" * 5000
    (art_dir / "big.log").write_bytes(body.encode("utf-8"))
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    art_id = runtime.store.add_artifact(
        run_id, None, "big.log", f"artifacts/{run_id}/big.log", sha, 5000, "text/plain"
    )
    out = tools.bugfix_read_artifact(runtime, art_id, max_bytes=100)
    assert out["truncated"] is True
    assert out["returned_bytes"] == 100
    assert len(out["content"]) == 100
    assert out["sha256"] == sha, "全量 sha256 必须保持数据库记录值"
    assert out["sha256_content"] != sha


def test_read_artifact_rejects_oversize_request(runtime: Runtime) -> None:
    """``max_bytes`` 超过上限时拒绝，避免一次调用把超大文件塞进 Harness。"""
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_read_artifact(runtime, "art_whatever", max_bytes=tools.MAX_READ_BYTES + 1)
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_read_artifact_rejects_path_traversal(runtime: Runtime) -> None:
    """产物 rel_path 来自数据库，仍需挡目录穿越。"""
    created = _start_demo(runtime)
    art_id = runtime.store.add_artifact(
        created["run_id"], None, "evil.log", "../../etc/passwd", "0" * 64, 1, "text/plain"
    )
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_read_artifact(runtime, art_id)
    assert excinfo.value.code == "ARTIFACT_UNREADABLE"


def test_invalid_status_filter(runtime: Runtime) -> None:
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_list_runs(runtime, status="NOT_A_STATUS")
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_create_run_unknown_workflow(runtime: Runtime) -> None:
    with pytest.raises(tools.MCPToolError) as excinfo:
        tools.bugfix_create_run(runtime, {"bug_id": "x"}, workflow_id="nope")
    assert excinfo.value.code in ("NOT_FOUND", "RUNTIME_ERROR", "STORE_ERROR")


# --------------------------------------------------------------------------
# 6. streamable-HTTP 传输真的能跑通（MCP 客户端视角）
# --------------------------------------------------------------------------


def test_streamable_http_transport_end_to_end(runtime: Runtime) -> None:
    """按设计 §1.3 的方式挂到 FastAPI 上，走 /mcp 做一次 initialize + tools/list + tools/call。

    这条用例的价值：证明 ``mount_mcp`` 的 lifespan 接线是对的——只挂 ASGI 子应用
    而不跑 session manager 的 ``run()``，第一个请求就会报
    「Task group is not initialized」。
    """
    from fastapi import FastAPI

    app = FastAPI()
    mcp_server.mount_mcp(app, runtime, path="/mcp")

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True}

    accept = {"accept": "application/json, text/event-stream"}
    init = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # 宿主应用自己的路由仍在（同端口部署的关键约束）
        assert client.get("/api/health").json() == {"ok": True}

        resp = client.post("/mcp", json=init, headers=accept)
        assert resp.status_code == 200, resp.text
        sid = resp.headers.get("mcp-session-id")
        assert sid

        headers = {**accept, "mcp-session-id": sid}
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=headers)

        listed = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=headers,
        )
        assert listed.status_code == 200, listed.text
        names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert names == set(mcp_server.MCP_TOOL_NAMES)

        called = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "bugfix_list_runs", "arguments": {"limit": 5}},
            },
            headers=headers,
        )
        assert called.status_code == 200, called.text
        result = called.json()["result"]
        assert not result.get("isError"), result
        payload = json.loads(result["content"][0]["text"])
        assert payload["count"] == 0

        # 工具抛业务错误时必须是 isError=True 且文本带错误码，而不是协议级报错
        bad = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "bugfix_get_run", "arguments": {"run_id": "run_nope"}},
            },
            headers=headers,
        )
        bad_result = bad.json()["result"]
        assert bad_result.get("isError") is True
        assert "RUN_NOT_FOUND" in bad_result["content"][0]["text"]


def test_get_mcp_app_and_stdio_entrypoints_exist(runtime: Runtime) -> None:
    """两条传输入口都要能构造/可调用（stdio 只验函数存在，不真跑阻塞循环）。"""
    sub = mcp_server.get_mcp_app(runtime)
    assert hasattr(sub, "router")
    assert callable(mcp_server.run_stdio)
    assert callable(mcp_server.run_streamable_http)
    parser = mcp_server.build_parser()
    args = parser.parse_args(["--transport", "streamable-http", "--port", "9999"])
    assert args.transport == "streamable-http"
    assert args.port == 9999


# --------------------------------------------------------------------------
# 7. MCP 与 StaticFiles 同进程共存（ISSUE-MCP-MOUNT-1 回归）
# --------------------------------------------------------------------------


def _init_request() -> dict:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }


def test_mount_mcp_uses_exact_route_not_mount(runtime: Runtime) -> None:
    """挂载方式必须是精确路径 Route。

    ``app.mount("/mcp", sub_app)`` 编译出的正则是 ``/mcp/{path:path}``，它匹配
    **不到**不带结尾斜杠的 ``/mcp``。没有 StaticFiles 时靠 307 重定向盖住；
    一旦有静态目录挂在 ``/``，``/{path:path}`` 会先吃掉 ``POST /mcp`` 并返回 405。
    """
    from fastapi import FastAPI

    app = FastAPI()
    mcp_server.mount_mcp(app, runtime, path="/mcp")

    mount_paths = [
        r.path for r in app.routes if type(r).__name__ == "Mount"
    ]
    assert "/mcp" not in mount_paths
    route_paths = [r.path for r in app.routes if type(r).__name__ == "Route"]
    assert "/mcp" in route_paths


def test_mcp_post_works_with_static_files_at_root(runtime: Runtime, tmp_path: Path) -> None:
    """静态目录挂在 ``/`` 时，``POST /mcp`` 仍必须返回 200（实测曾 405）。"""
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles

    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html><body>ui</body></html>", encoding="utf-8")

    app = FastAPI()
    mcp_server.mount_mcp(app, runtime, path="/mcp")
    # 与生产顺序一致：静态目录最后挂
    app.mount("/", StaticFiles(directory=str(static), html=True), name="static")

    accept = {"accept": "application/json, text/event-stream"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.get("/").status_code == 200
        resp = client.post("/mcp", json=_init_request(), headers=accept)
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("mcp-session-id")


def test_create_app_mounts_mcp_before_static(runtime: Runtime) -> None:
    """``create_app(mcp_path=...)`` 要自己按正确顺序挂 MCP，调用方不用管顺序。"""
    from bugfix.api.app import create_app

    app = create_app(runtime, scheduler_interval=None, mcp_path="/mcp")

    accept = {"accept": "application/json, text/event-stream"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # 静态页用生产目录（存在），确认 /api 与 /mcp 都没被吃掉
        assert client.get("/api/health").status_code == 200
        resp = client.post("/mcp", json=_init_request(), headers=accept)
        assert resp.status_code == 200, resp.text


def test_create_app_without_mcp_path_has_no_mcp_route(runtime: Runtime) -> None:
    """不给 ``mcp_path`` 时不应挂 MCP（只用 HTTP API 的部署形态）。"""
    from bugfix.api.app import create_app

    app = create_app(runtime, scheduler_interval=None)
    paths = [getattr(r, "path", None) for r in app.routes]
    assert "/mcp" not in paths


def test_cli_exposes_mcp_flag() -> None:
    """``python -m bugfix --mcp`` 要能开 MCP；不给值用默认 ``/mcp``。"""
    from bugfix.__main__ import build_parser

    parser = build_parser()
    assert parser.parse_args([]).mcp is None
    assert parser.parse_args(["--mcp"]).mcp == mcp_server.DEFAULT_MOUNT_PATH
    assert parser.parse_args(["--mcp", "/rpc"]).mcp == "/rpc"
