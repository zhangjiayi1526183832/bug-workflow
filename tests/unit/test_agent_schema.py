"""领任务时要能把 ``result_schema`` 一起交出去（ISSUE-AGENT-SCHEMA-1）。

这条链上有一个不对称：引擎在 ``submit_agent_result`` 里会**读文件**校验结果，
而 ``claim_agent_task`` 交付的那份只判了 ``isinstance(..., dict)``。定义里写的是
文件名（``schemas/analyze_result.json``），于是交付侧永远是 ``None``：校验方手里
有 schema，被校验方看不到，只能照 ``instructions`` 里的自然语言猜类型。

真实踩到过：照着提示写了 ``{"confidence": "high"}``，提交回来才是
``$.confidence: 类型应为 number，实际 str``。错误出现在**提交之后**，
而正确的写法本来应该在**领取任务时**就能看到。

这组用例锁两件事：
1. 交付的 schema 就是引擎校验用的那一份（同一个文件，同一种解析）；
2. 「照 schema 写就过、不照就报出字段级错误」——把上面那个坑钉成断言。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bugfix.contracts import RunStatus
from bugfix.mcp import tools as mcp_tools
from bugfix.runtime import Runtime

# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------

#: ``result_schema`` 写成文件名（生产定义的写法）。
FILE_SCHEMA_YAML = """
id: schema_file_demo
version: 1
order: [analyze, wrap_up]
nodes:
  analyze:
    type: agent
    task: bug.analyze
    instructions: "分析这个 bug 的根因。"
    result_schema: schemas/probe_analyze_result.json
  wrap_up:
    type: noop
"""

#: ``result_schema`` 内联成映射，用来确认那条路径没被破坏。
INLINE_SCHEMA_YAML = """
id: schema_inline_demo
version: 1
order: [analyze, wrap_up]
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
  wrap_up:
    type: noop
"""

#: 不声明 schema。
NO_SCHEMA_YAML = """
id: schema_absent_demo
version: 1
order: [analyze, wrap_up]
nodes:
  analyze:
    type: agent
    task: bug.analyze
    instructions: "随便说说。"
  wrap_up:
    type: noop
"""

#: 声明的文件不存在（部署时漏拷 schemas/ 目录的形状）。
MISSING_SCHEMA_YAML = """
id: schema_missing_demo
version: 1
order: [analyze, wrap_up]
nodes:
  analyze:
    type: agent
    task: bug.analyze
    instructions: "分析。"
    result_schema: schemas/no_such_file.json
  wrap_up:
    type: noop
"""

ANALYZE_SCHEMA = {
    "type": "object",
    "required": ["root_cause", "confidence", "needs_repro"],
    "properties": {
        "root_cause": {"type": "string", "minLength": 1},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "needs_repro": {"type": "boolean"},
    },
}


def _runtime(tmp_path: Path, yaml_text: str, *, schema: dict | None = None) -> Runtime:
    """造一个 Runtime；``schema`` 会写成 ``schemas/probe_analyze_result.json``。

    文件名故意不用仓库里真实存在的 ``analyze_result.json``：``_load_schema_file``
    的候选顺序里 ``Path(ref)`` 是最先的（相对当前工作目录，即仓库根），
    撞名会让用例读到 lead 那份 schema 而看不出本目录的数据有没有被读到。
    """
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "01_demo.yaml").write_text(yaml_text, encoding="utf-8")
    if schema is not None:
        schemas = tmp_path / "schemas"
        schemas.mkdir()
        (schemas / "probe_analyze_result.json").write_text(
            json.dumps(schema), encoding="utf-8"
        )
    return Runtime(
        tmp_path / "bugfix.db", defs, tmp_path / "artifacts", targets_overlay={}
    )


def _start(rt: Runtime, def_id: str) -> str:
    run = rt.create_run({"bug_id": "B-1", "title": "t"}, def_id=def_id)
    rt.start_run(run["id"])
    return run["id"]


@pytest.fixture()
def file_schema_rt(tmp_path: Path):
    rt = _runtime(tmp_path, FILE_SCHEMA_YAML, schema=ANALYZE_SCHEMA)
    try:
        yield rt
    finally:
        rt.close()


@pytest.fixture()
def inline_schema_rt(tmp_path: Path):
    rt = _runtime(tmp_path, INLINE_SCHEMA_YAML)
    try:
        yield rt
    finally:
        rt.close()


# --------------------------------------------------------------------------
# 交付侧：schema 必须真的到得了领任务的一方
# --------------------------------------------------------------------------


def test_claim_delivers_the_file_schema_as_a_mapping(file_schema_rt: Runtime) -> None:
    """定义里写文件名时，领取任务要拿到读完的那份 schema，而不是 ``None``。"""
    run_id = _start(file_schema_rt, "schema_file_demo")
    task = file_schema_rt.claim_agent_task("w1", run_id=run_id)

    assert task is not None
    schema = task["result_schema"]
    assert isinstance(schema, dict), f"result_schema 应为映射，实际 {schema!r}"
    assert schema["required"] == ["root_cause", "confidence", "needs_repro"]
    assert schema["properties"]["confidence"]["type"] == "number"


def test_definition_load_resolves_the_schema_ref_once(tmp_path: Path) -> None:
    """定义装载时就把文件读成 dict——这是唯一解析点（ISSUE-AGENT-SCHEMA-1）。

    只锁 ``claim`` 侧不够：``Runtime._load_schema_file`` 自己也能按候选目录
    找到文件，能替装载阶段**掩盖**没解析的事实。但引擎的
    ``submit_agent_result`` 用的是 ``node.result_schema``，装载阶段没解析它
    就只剩字符串，引擎会当「没有 schema」而跳过校验。所以这里直接断装载结果。
    """
    rt = _runtime(tmp_path, FILE_SCHEMA_YAML, schema=ANALYZE_SCHEMA)
    try:
        node = rt.get_definition("schema_file_demo").node("analyze")
        assert isinstance(node.result_schema, dict), (
            f"装载后 result_schema 应为映射，实际 {node.result_schema!r}"
        )
        assert node.result_schema["required"] == [
            "root_cause",
            "confidence",
            "needs_repro",
        ]
    finally:
        rt.close()


def test_engine_rejects_wrong_type_regardless_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换到别的工作目录启动也必须校验——曾经只在 cwd 下读得到 schema。

    ``submit_agent_result`` 原来只试 ``Path(ref)``（相对进程 cwd）。从 ``/tmp``
    启动服务时它读不到 ``schemas/xxx.json``，于是**静默跳过校验**：任何形状的
    结果都被接受。这条用例把 cwd 挪走再提交一个错类型的结果，必须被拒。
    """
    rt = _runtime(tmp_path, FILE_SCHEMA_YAML, schema=ANALYZE_SCHEMA)
    try:
        run_id = _start(rt, "schema_file_demo")
        task = rt.claim_agent_task("w1", run_id=run_id)
        assert task is not None

        monkeypatch.chdir(tmp_path)  # 离开仓库根
        with pytest.raises(Exception) as excinfo:
            rt.submit_agent_result(
                task["task_id"],
                task["claim_token"],
                {"root_cause": "x", "confidence": "high", "needs_repro": False},
            )
        assert "confidence" in str(excinfo.value)
    finally:
        rt.close()


def test_claim_delivers_the_same_schema_the_engine_validates_with(
    file_schema_rt: Runtime,
) -> None:
    """交付的那份与校验用的那份必须一致——同源，不是各写一份。"""
    run_id = _start(file_schema_rt, "schema_file_demo")
    task = file_schema_rt.claim_agent_task("w1", run_id=run_id)
    assert task is not None

    on_disk = json.loads(
        (
            file_schema_rt.definitions_dir.parent
            / "schemas/probe_analyze_result.json"
        ).read_text(encoding="utf-8")
    )
    assert task["result_schema"] == on_disk


def test_claim_keeps_an_inline_schema_as_is(inline_schema_rt: Runtime) -> None:
    """内联映射不该被改动或丢弃。"""
    run_id = _start(inline_schema_rt, "schema_inline_demo")
    task = inline_schema_rt.claim_agent_task("w1", run_id=run_id)

    assert task is not None
    assert task["result_schema"]["required"] == ["summary"]
    assert task["result_schema"]["properties"]["summary"]["type"] == "string"


def test_claim_returns_none_without_a_declared_schema(tmp_path: Path) -> None:
    """没声明 schema 就是 ``None``，不要伪造一个空 schema 出来。"""
    rt = _runtime(tmp_path, NO_SCHEMA_YAML)
    try:
        run_id = _start(rt, "schema_absent_demo")
        task = rt.claim_agent_task("w1", run_id=run_id)
        assert task is not None
        assert task["result_schema"] is None
    finally:
        rt.close()


def test_claim_tolerates_a_missing_schema_file(tmp_path: Path) -> None:
    """schema 文件被漏拷时按「没声明」处理，不能把领任务这一步搞崩。

    与引擎侧 ``submit_agent_result`` 的既有行为一致（文件不存在就不校验），
    否则同一种部署缺失会在两个地方表现成两种错误。
    """
    rt = _runtime(tmp_path, MISSING_SCHEMA_YAML)
    try:
        run_id = _start(rt, "schema_missing_demo")
        task = rt.claim_agent_task("w1", run_id=run_id)
        assert task is not None
        assert task["result_schema"] is None
    finally:
        rt.close()


def test_mcp_claim_tool_exposes_the_schema(file_schema_rt: Runtime) -> None:
    """MCP 层不能再把它吞掉——Harness 只看这一层的返回值。"""
    run_id = _start(file_schema_rt, "schema_file_demo")
    task = mcp_tools.bugfix_claim_agent_task(file_schema_rt, "w1", run_id=run_id)

    assert task is not None
    assert isinstance(task["result_schema"], dict)
    assert "confidence" in task["result_schema"]["properties"]


# --------------------------------------------------------------------------
# 使用侧：照交付的 schema 写就过，不照写要报出字段级错误
# --------------------------------------------------------------------------


def test_result_shaped_by_delivered_schema_is_accepted(file_schema_rt: Runtime) -> None:
    """按 schema 里声明的类型写，提交一次就过。"""
    run_id = _start(file_schema_rt, "schema_file_demo")
    task = file_schema_rt.claim_agent_task("w1", run_id=run_id)
    assert task is not None

    result = {"root_cause": "报文在解析前被丢弃", "confidence": 0.9, "needs_repro": False}
    outcome = file_schema_rt.submit_agent_result(
        task["task_id"], task["claim_token"], result
    )
    assert outcome.status != RunStatus.FAILED


def test_wrong_type_is_rejected_with_the_field_name(file_schema_rt: Runtime) -> None:
    """把 ``confidence`` 写成字符串要被点名拒绝——这正是当初踩的坑。"""
    run_id = _start(file_schema_rt, "schema_file_demo")
    task = file_schema_rt.claim_agent_task("w1", run_id=run_id)
    assert task is not None

    with pytest.raises(Exception) as excinfo:
        file_schema_rt.submit_agent_result(
            task["task_id"],
            task["claim_token"],
            {"root_cause": "x", "confidence": "high", "needs_repro": False},
        )
    message = str(excinfo.value)
    assert "confidence" in message
    assert "number" in message
