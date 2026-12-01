"""冻结层缺陷的回归测试。

来源：`docs/ISSUES.md` 里 api-ui 报的 ISSUE-API-1..5。这些是冻结文件
（runtime.py / store.py）里的真实 bug，由 lead 修、由这里守住不回退。

每条测试对应一个 issue 编号，修复后不删，防止将来重构时又踩回去。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from bugfix.contracts import NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.runtime import Runtime


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "bugfix.db"))
    s.init_schema()
    yield s
    s.close()


@pytest.fixture
def runtime(tmp_path: Path) -> Runtime:
    rt = Runtime(
        str(tmp_path / "rt.db"),
        str(Path(__file__).resolve().parents[2] / "definitions"),
        str(tmp_path / "artifacts"),
        # 不读本地覆盖：用例不该随开发机的 targets.local.yaml 改变行为
        targets_overlay={},
    )
    yield rt
    rt.close()


# ---------------------------------------------------------------- ISSUE-API-1/2


def test_list_runs_accepts_enum(store: Store) -> None:
    """ISSUE-API-1/2 的根因：传枚举必须能工作。"""
    run = store.create_run("bug_fix", 1, {"bug_id": "1", "title": "t"})
    assert [r["id"] for r in store.list_runs(status=RunStatus.PENDING)] == [run["id"]]


def test_list_runs_accepts_raw_string(store: Store) -> None:
    """传字符串也要能工作 —— 调用方手里常常只有 DB 里读出来的字符串。"""
    run = store.create_run("bug_fix", 1, {"bug_id": "1", "title": "t"})
    assert [r["id"] for r in store.list_runs(status="PENDING")] == [run["id"]]


def test_pending_human_does_not_raise(runtime: Runtime) -> None:
    """ISSUE-API-1：无参调用曾直接 500（str 没有 .value）。"""
    assert runtime.pending_human() == []


def test_tick_does_not_raise(runtime: Runtime) -> None:
    """ISSUE-API-2：调度器每 5s 抛一次异常，推进逻辑完全失效。"""
    assert runtime.tick() == []


# ---------------------------------------------------------------- ISSUE-API-3/4


def _to_waiting_human(store: Store, run_id: str) -> None:
    """把 run 推到 WAITING_FOR_HUMAN：状态机要求先经过 RUNNING。"""
    store.set_run_status(run_id, RunStatus.RUNNING)
    store.set_run_status(run_id, RunStatus.WAITING_FOR_HUMAN)


def test_pending_human_only_covers_waiting_runs(runtime: Runtime) -> None:
    """ISSUE-API-3：pending 的语义是「正在等人工」，不是「历史动作」。"""
    run = runtime.create_run({"bug_id": "1", "title": "t"})
    run_id = run["id"]
    runtime.store.add_human_action(
        run_id, None, "loop_exhausted", reason="循环耗尽", payload={"round": 3}
    )

    # 还在 PENDING，没在等人工 → 不该出现在 pending 里
    assert runtime.pending_human() == []

    _to_waiting_human(runtime.store, run_id)
    pending = runtime.pending_human()
    assert len(pending) == 1
    assert pending[0]["run_id"] == run_id


def test_pending_human_run_id_branch_has_run_id_key(runtime: Runtime) -> None:
    """ISSUE-API-4：两条分支返回结构必须一致，都带 run_id。"""
    run = runtime.create_run({"bug_id": "1", "title": "t"})
    run_id = run["id"]
    runtime.store.add_human_action(run_id, None, "loop_exhausted", reason="r")
    _to_waiting_human(runtime.store, run_id)

    scoped = runtime.pending_human(run_id)
    global_ = runtime.pending_human()
    assert scoped and global_
    # 同一个 key 必须两边都在，否则调用方按 run_id 查时会 KeyError
    assert scoped[0]["run_id"] == run_id
    assert global_[0]["run_id"] == run_id


def test_list_human_actions_returns_history(runtime: Runtime) -> None:
    """历史动作用 list_human_actions，不受 pending 语义限制。"""
    run = runtime.create_run({"bug_id": "1", "title": "t"})
    run_id = run["id"]
    runtime.store.add_human_action(run_id, None, "approve", reason="看过了")
    _to_waiting_human(runtime.store, run_id)
    runtime.store.set_run_status(run_id, RunStatus.RUNNING)
    runtime.store.set_run_status(run_id, RunStatus.WAITING_FOR_REVIEW)

    # 已经不是 WAITING_FOR_HUMAN，但历史还在
    assert runtime.pending_human(run_id) == []
    assert len(runtime.list_human_actions(run_id)) == 1


# ---------------------------------------------------------------- ISSUE-API-5


def test_human_action_payload_is_deserialized(store: Store) -> None:
    """ISSUE-API-5：写进去 json.dumps，读出来就该 json.loads，不能双重编码。"""
    run = store.create_run("bug_fix", 1, {"bug_id": "1", "title": "t"})
    store.add_human_action(
        run["id"], None, "loop_exhausted", reason="r", payload={"round": 3}
    )
    rows = store.list_human_actions(run["id"])
    assert isinstance(rows[0]["payload"], dict), "payload 必须是对象，不能是 JSON 字符串"
    assert rows[0]["payload"] == {"round": 3}


def test_human_action_payload_defaults_to_empty_dict(store: Store) -> None:
    """没传 payload 时读出来是 {}，不是 None 也不是 '{}'。"""
    run = store.create_run("bug_fix", 1, {"bug_id": "1", "title": "t"})
    store.add_human_action(run["id"], None, "approve")
    assert store.list_human_actions(run["id"])[0]["payload"] == {}


def test_human_action_payload_survives_nested_structures(store: Store) -> None:
    """嵌套结构也要原样往返。"""
    run = store.create_run("bug_fix", 1, {"bug_id": "1", "title": "t"})
    payload = {"rounds": 3, "nodes": ["analyze", "reproduce"], "detail": {"a": [1, 2]}}
    store.add_human_action(run["id"], None, "provide_info", payload=payload)
    assert store.list_human_actions(run["id"])[0]["payload"] == payload


# ---------------------------------------------------------------- ISSUE-GATE-1


def test_gate_preserves_undetermined_verdict(tmp_path: Path) -> None:
    """ISSUE-GATE-1：上游判不了时，门禁 verdict 必须是 undetermined，不能退化成 fail。

    区别很重要：fail 意味着「违反了某条规则」→ 去改代码；
    undetermined 意味着「证据不够」→ 去补采集。处置动作相反的两种结论不能混淆。
    """
    import hashlib

    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/run_x/nr_y/out.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    body = b"evidence"
    path.write_bytes(body)
    sha = hashlib.sha256(body).hexdigest()

    ev = [{"type": "test_report", "rel_path": rel, "sha256": sha, "artifact_id": "a1"}]
    gate = GateDef(key="g", required=True, required_evidence_types=["test_report"])

    d = evaluate_gate(gate, scope={}, evidence=ev, artifact_root=tmp_path,
                      verdict_value="undetermined")
    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED, f"三值语义丢失: {d.verdict}"


def test_gate_pass_and_fail_still_correct(tmp_path: Path) -> None:
    """修正 undetermined 之后，pass / fail 两条不能一起坏掉。"""
    import hashlib

    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/run_x/nr_y/out.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    body = b"evidence"
    path.write_bytes(body)
    ev = [{"type": "test_report", "rel_path": rel,
           "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a1"}]
    gate = GateDef(key="g", required=True, required_evidence_types=["test_report"])

    ok = evaluate_gate(gate, scope={}, evidence=ev, artifact_root=tmp_path,
                       verdict_value="pass")
    assert ok.passed is True and ok.verdict is Verdict.PASS

    bad = evaluate_gate(gate, scope={}, evidence=ev, artifact_root=tmp_path,
                        verdict_value="fail")
    assert bad.passed is False and bad.verdict is Verdict.FAIL


def test_gate_missing_evidence_type_is_undetermined(tmp_path: Path) -> None:
    """缺必需证据类型 → undetermined（不是 fail）。"""
    import hashlib

    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/run_x/nr_y/out.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    body = b"evidence"
    path.write_bytes(body)
    ev = [{"type": "test_report", "rel_path": rel,
           "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a1"}]
    # 门禁要求 log，但只给了 test_report
    gate = GateDef(key="g", required=True,
                   required_evidence_types=["test_report", "log"])

    d = evaluate_gate(gate, scope={}, evidence=ev, artifact_root=tmp_path,
                      verdict_value="pass")
    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED
    assert "log" in d.missing_types


def test_gate_tampered_evidence_is_undetermined(tmp_path: Path) -> None:
    """证据哈希对不上（文件被改过）→ undetermined，不能当成通过也不能当成违规。"""
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/run_x/nr_y/out.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(b"actual content")
    # 故意给一个不匹配的 sha256
    ev = [{"type": "test_report", "rel_path": rel,
           "sha256": "0" * 64, "artifact_id": "a1"}]
    gate = GateDef(key="g", required=True, required_evidence_types=["test_report"])

    d = evaluate_gate(gate, scope={}, evidence=ev, artifact_root=tmp_path,
                      verdict_value="pass")
    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED
    assert d.integrity_failures


# ------------------------------------------------- BUILD-EXIT-1 / GATE-REASONS-1


def test_build_outputs_exit_code_zero_on_success(tmp_path: Path) -> None:
    """BUILD-EXIT-1：构建成功时 outputs.exit_code 必须是 0，不能是 None。

    原实现变量叫 failed_exit，只在失败分支赋值，成功时输出 None。
    门禁 build_result 的 accept_when 写 ``nodes.build.output.exit_code == 0``，
    恒为假 → 门禁永远过不去，整个工作流卡在 build。
    """
    from bugfix.capabilities._exec import ExecResult
    from bugfix.capabilities.build import BuildRunCapability
    from bugfix.contracts import CapabilityContext

    class _Runner:
        def run(self, command, *, timeout=None, workdir=None, env=None):
            return ExecResult(command=command, exit_code=0, stdout="ok\n",
                              stderr="", duration_ms=10)

    ctx = CapabilityContext(
        run_id="r", node_run_id="n", node_key="build", iteration=0, attempt=0,
        idempotency_key="k", artifact_dir=tmp_path, log=lambda lv, m: None,
    )
    res = BuildRunCapability().run(ctx, {"command": "make", "__runner__": _Runner()})
    assert res.ok, res.summary
    assert res.outputs["exit_code"] == 0, f"成功时应为 0，实际 {res.outputs['exit_code']!r}"


def test_gate_decision_reports_reasons(tmp_path: Path) -> None:
    """GATE-REASONS-1：门禁判定依据必须挂到 decision.reasons。

    原实现只在局部 list 里攒 reasons，从未赋给 decision.reasons，
    于是 gate.evaluated 事件与人工待办里的 reasons 永远是 []，
    人只被告知「没过」不知道「为什么」——违反「每个结论都要有出处」。
    """
    import hashlib

    from bugfix.contracts import GateDef
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/r/n/x.log"
    p = tmp_path / rel
    p.parent.mkdir(parents=True)
    body = b"log"
    p.write_bytes(body)
    ev = [{"type": "log", "rel_path": rel,
           "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a1"}]

    gate = GateDef(key="g", required=True, required_evidence_types=["log"],
                   accept_when=["nodes.build.output.exit_code == 0"],
                   require_verdict=False)
    d = evaluate_gate(gate, scope={"nodes": {"build": {"output": {"exit_code": 3}}}},
                      evidence=ev, artifact_root=tmp_path)
    assert d.passed is False
    assert d.reasons, "判定依据为空，人工无法知道为什么没过"
    assert any("exit_code" in r for r in d.reasons), d.reasons


def test_build_style_gate_passes_on_zero_exit(tmp_path: Path) -> None:
    """require_verdict=false 的门禁：exit_code=0 就该过，不因为「没有 verdict」判 undetermined。"""
    import hashlib

    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    rel = "artifacts/r/n/x.log"
    p = tmp_path / rel
    p.parent.mkdir(parents=True)
    body = b"log"
    p.write_bytes(body)
    ev = [{"type": "log", "rel_path": rel,
           "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a1"}]

    gate = GateDef(key="g", required=True, required_evidence_types=["log"],
                   accept_when=["nodes.build.output.exit_code == 0"],
                   require_verdict=False)

    ok = evaluate_gate(gate, scope={"nodes": {"build": {"output": {"exit_code": 0}}}},
                       evidence=ev, artifact_root=tmp_path)
    assert ok.passed is True and ok.verdict is Verdict.PASS, ok.reasons

    bad = evaluate_gate(gate, scope={"nodes": {"build": {"output": {"exit_code": 3}}}},
                        evidence=ev, artifact_root=tmp_path)
    assert bad.passed is False and bad.verdict is Verdict.FAIL, bad.reasons


# ------------------------------------------------------------- ISSUE-LEASE-1


def test_claim_agent_task_honours_max_expiries(store: Store) -> None:
    """ISSUE-LEASE-1：连续过期上限必须是参数，不能像原来那样硬编码 3。

    设计 §5.3 要求上限可配（``agent_defaults.max_lease_expiries``）；
    原实现写死 ``if expiries > 3``，定义里改成任何值都不生效。
    """
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = store.create_node_run(run["id"], "analyze")
    store.dispatch_agent_task(nr["id"], lease_sec=1800)

    def expire() -> None:
        with store.tx() as cur:
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00Z", nr["id"]),
            )

    # 语义是 ``expiries > max_expiries`` 才判失败：max_expiries=1 时，
    # 第一次过期回收后 expiries=1 仍在允许范围内，可重派；第二次才 FAILED。
    assert store.claim_agent_task("w1", 1800, max_expiries=1) is not None
    expire()
    assert store.claim_agent_task("w2", 1800, max_expiries=1) is not None
    expire()
    assert store.claim_agent_task("w3", 1800, max_expiries=1) is None

    row = store.get_node_run(nr["id"])
    assert row["status"] == NodeStatus.FAILED.value
    assert row["error"]["code"] == "LEASE_EXPIRED"


def test_claim_agent_task_default_expiries_is_three(store: Store) -> None:
    """不传 max_expiries 时保持设计默认值 3，别把默认行为一起改了。"""
    run = store.create_run("wfdemo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    nr = store.create_node_run(run["id"], "analyze")
    store.dispatch_agent_task(nr["id"], lease_sec=1800)

    def expire() -> None:
        with store.tx() as cur:
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00Z", nr["id"]),
            )

    assert store.claim_agent_task("w1", 1800) is not None
    expire()
    assert store.claim_agent_task("w2", 1800) is not None  # 回收 → 1
    expire()
    assert store.claim_agent_task("w3", 1800) is not None  # 回收 → 2
    expire()
    assert store.claim_agent_task("w4", 1800) is not None  # 回收 → 3
    expire()
    assert store.claim_agent_task("w5", 1800) is None  # 回收 → 4 > 3


YAML_LEASE = """
id: lease_cfg
version: 1
order: [analyze]
agent_defaults:
  claim_lease_sec: 60
  max_lease_expiries: 1
nodes:
  analyze:
    type: agent
    task: bug.analyze
"""


def test_runtime_forwards_definition_max_expiries(tmp_path: Path) -> None:
    """Runtime 必须把定义里的 max_lease_expiries 传给 store（原来的漏洞在这一环）。

    定义写 1，Runtime 领任务时就该按 1 判；写死 3 的实现在这里会多派发两次。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "lease.yaml").write_text(YAML_LEASE, encoding="utf-8")
    rt = Runtime(str(tmp_path / "lease.db"), str(defs), str(tmp_path / "art"))
    try:
        run = rt.create_run({"bug_id": "B-1"})
        rt.start_run(run["id"])
        assert rt._agent_max_expiries() == 1
        assert rt.claim_agent_task("w1") is not None

        with rt.store.tx() as cur:
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE run_id = ?",
                ("2000-01-01T00:00:00Z", run["id"]),
            )
        # 上限 1：这次领取时先回收（expiries=1 > 1? 不是，等于 1 时是「不超过」）
        # 设计语义是 expiries > max 才失败，所以 expiries=1 仍可重派，再过期一次才失败。
        assert rt.claim_agent_task("w2") is not None
        with rt.store.tx() as cur:
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE run_id = ?",
                ("2000-01-01T00:00:00Z", run["id"]),
            )
        assert rt.claim_agent_task("w3") is None
    finally:
        rt.close()


def test_runtime_max_expiries_falls_back_to_three(tmp_path: Path) -> None:
    """定义里没写或写成非法值时，回落到默认 3，不能崩也不能变成 0（0 会立刻判失败）。"""
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "plain.yaml").write_text(
        "id: plain\nversion: 1\norder: [a]\nnodes:\n  a:\n    type: noop\n",
        encoding="utf-8",
    )
    rt = Runtime(str(tmp_path / "plain.db"), str(defs), str(tmp_path / "art"))
    try:
        assert rt._agent_max_expiries() == 3
    finally:
        rt.close()


# ------------------------------------------------------- ISSUE-GATE-SKIP-1


def _gate_evidence(tmp_path: Path) -> list[dict]:
    import hashlib

    rel = "artifacts/r/n/test.log"
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    body = b"1 passed, 1 skipped"
    p.write_bytes(body)
    return [
        {"type": "log", "rel_path": rel,
         "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a1"},
        {"type": "test_report", "rel_path": rel,
         "sha256": hashlib.sha256(body).hexdigest(), "artifact_id": "a2"},
    ]


def test_gate_blocks_skipped_cases_without_reason(tmp_path: Path) -> None:
    """ISSUE-GATE-SKIP-1：设计 §9.3 要求 regression 的跳过用例必须有 reason。

    原实现完全不看 skipped_cases。跳过了却不说为什么，事后无法区分
    「本来就不适用」和「跑挂了被藏起来」，回归门禁等于形同虚设。
    这种情况按 undetermined 处理（处置动作是补原因），不是 fail（改代码）。
    """
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    gate = GateDef(key="regression", required=True,
                   required_evidence_types=["test_report", "log"],
                   require_skip_reason=True)
    scope = {"nodes": {"regression": {"output": {
        "verdict": "pass",
        "skipped_cases": [{"name": "test_stp_2", "reason": ""}],
    }}}}

    d = evaluate_gate(gate, scope=scope, evidence=_gate_evidence(tmp_path),
                      artifact_root=tmp_path, verdict_value="pass")
    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED, d.verdict
    assert any("跳过用例" in r and "test_stp_2" in r for r in d.reasons), d.reasons


def test_gate_passes_when_skip_reasons_present(tmp_path: Path) -> None:
    """写了原因就该照常通过——不能因为加了这条校验把正常路径也卡住。"""
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    gate = GateDef(key="regression", required=True,
                   required_evidence_types=["test_report", "log"],
                   require_skip_reason=True)
    scope = {"nodes": {"regression": {"output": {
        "verdict": "pass",
        "skipped_cases": [{"name": "test_stp_2", "reason": "本平台不支持 PVST"}],
    }}}}

    d = evaluate_gate(gate, scope=scope, evidence=_gate_evidence(tmp_path),
                      artifact_root=tmp_path, verdict_value="pass")
    assert d.passed is True, d.reasons
    assert d.verdict is Verdict.PASS


def test_gate_ignores_skip_reason_when_disabled(tmp_path: Path) -> None:
    """默认 require_skip_reason=False：其他门禁不受这条规则影响（向后兼容）。"""
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    gate = GateDef(key="g", required=True,
                   required_evidence_types=["test_report", "log"])
    scope = {"nodes": {"regression": {"output": {
        "verdict": "pass",
        "skipped_cases": [{"name": "test_stp_2", "reason": ""}],
    }}}}

    d = evaluate_gate(gate, scope=scope, evidence=_gate_evidence(tmp_path),
                      artifact_root=tmp_path, verdict_value="pass")
    assert d.passed is True, d.reasons
    assert d.verdict is Verdict.PASS


def test_loader_parses_require_skip_reason() -> None:
    """YAML 里的 require_skip_reason 必须真被解析进 GateDef，否则开关是摆设。"""
    from bugfix.engine.loader import load_workflow_def_text

    wf = load_workflow_def_text(
        """
id: g
version: 1
order: [a]
nodes:
  a:
    type: capability
    capability: test.run
    gate: regression
gates:
  regression:
    required_evidence_types: [test_report, log]
    require_skip_reason: true
""",
        source="<test>",
    )
    assert wf.gates["regression"].require_skip_reason is True


def test_production_regression_gate_requires_skip_reason() -> None:
    """生产定义里 regression 必须开这条校验（设计 §9.3 明确要求）。"""
    from bugfix.engine.loader import load_workflow_def

    defs = Path(__file__).resolve().parents[2] / "definitions" / "bug_fix.yaml"
    wf, _ = load_workflow_def(defs)
    assert wf.gates["regression"].require_skip_reason is True
    # verify_fix 不要求：它是针对单个缺陷的验证，不是全量回归
    assert wf.gates["fix_verification"].require_skip_reason is False


# ------------------------------------------------------- ISSUE-GATE-SHA-1


def _no_sha_evidence(tmp_path: Path, *, sha_value: str | None = None) -> list[dict]:
    """造一条有真实文件、但摘要缺失或为空串的证据。"""
    import hashlib

    rel = "artifacts/r/n/test.log"
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    body = b"1 passed"
    p.write_bytes(body)
    ev: dict = {"type": "log", "rel_path": rel, "artifact_id": "a1"}
    if sha_value is not None:
        ev["sha256"] = sha_value
    else:
        # 连字段都没有：模拟能力层「按真实字节算不出摘要」时的降级
        ev["_note"] = hashlib.sha256(body).hexdigest()
    return [ev]


def test_gate_rejects_evidence_without_sha256(tmp_path: Path) -> None:
    """ISSUE-GATE-SHA-1：没有 sha256 的证据不能算通过。

    设计 §9.2 原文：「否则『证据』只是一个字符串，Harness 写个
    {"type":"log","artifact_id":"fake"} 就能骗过门禁。」原实现
    `if expected_sha256 and actual != expected_sha256` 在摘要为空时跳过比对，
    等于给假证据开了后门；V1 §13-9 要求证据不足时不能判成功。
    """
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    gate = GateDef(key="g", required=True, required_evidence_types=["log"])
    d = evaluate_gate(gate, scope={}, evidence=_no_sha_evidence(tmp_path),
                      artifact_root=tmp_path, verdict_value="pass")

    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED, d.verdict
    assert any("sha256" in r for r in d.integrity_failures), d.integrity_failures


def test_gate_rejects_evidence_with_empty_sha256(tmp_path: Path) -> None:
    """空串摘要（能力层降级路径真实会产出）同样必须拦下。"""
    from bugfix.contracts import GateDef, Verdict
    from bugfix.engine.gates import evaluate_gate

    gate = GateDef(key="g", required=True, required_evidence_types=["log"])
    d = evaluate_gate(gate, scope={}, evidence=_no_sha_evidence(tmp_path, sha_value=""),
                      artifact_root=tmp_path, verdict_value="pass")

    assert d.passed is False
    assert d.verdict is Verdict.UNDETERMINED
    assert any("sha256" in r for r in d.integrity_failures)


def test_gate_and_validation_agree_on_missing_sha256(tmp_path: Path) -> None:
    """两套门禁实现（gates.py 与 capabilities/validation.py）判法必须一致。

    ISSUE-GATE-SHA-1 的起因就是两边分叉：gate 放过、validation 判 undetermined。
    这里直接把同一份证据喂给两条路径，断言结论相同——将来谁再改松/改严都会红。
    """
    from bugfix.capabilities import validation
    from bugfix.contracts import CapabilityContext, GateDef, Verdict, make_idempotency_key
    from bugfix.engine.gates import evaluate_gate

    evidence = _no_sha_evidence(tmp_path, sha_value="")

    gate = GateDef(key="g", required=True, required_evidence_types=["log"])
    d = evaluate_gate(gate, scope={}, evidence=evidence, artifact_root=tmp_path,
                      verdict_value="pass")

    ctx = CapabilityContext(
        run_id="r", node_run_id="n", node_key="validate", iteration=0, attempt=0,
        idempotency_key=make_idempotency_key("r", "validate", 0, 0),
        artifact_dir=tmp_path, log=lambda *a, **k: None, context={},
    )
    result = validation.ValidationEvaluateCap().run(ctx, {
        "gate_key": "g",
        "result": {"verdict": "pass"},
        "evidence": evidence,
        "required_evidence_types": ["log"],
    })

    assert result.ok is True
    assert result.outputs["verdict"] == Verdict.UNDETERMINED.value, result.outputs
    # 两边都必须「不通过」且都归 undetermined（证据不足，不是违规）
    assert d.passed is False and d.verdict is Verdict.UNDETERMINED
    assert result.outputs["passed"] is False


# ---------------------------------------------------- ISSUE-INPUT-SCHEMA-1

#: 一个声明了 inputs_schema 的最小定义；schema 文件与定义同目录。
YAML_INPUT_SCHEMA = """
id: input_schema_flow
version: 1
order: [intake]
inputs_schema: schema.json
nodes:
  intake:
    type: noop
"""

INPUT_SCHEMA_JSON = """{
  "type": "object",
  "required": ["bug_id", "title"],
  "properties": {
    "bug_id": {"type": "string", "minLength": 1},
    "title": {"type": "string", "minLength": 1},
    "build_artifact_globs": {"type": "array", "items": {"type": "string"}}
  },
  "additionalProperties": true
}"""


def _input_schema_runtime(tmp_path: Path) -> Runtime:
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "flow.yaml").write_text(YAML_INPUT_SCHEMA, encoding="utf-8")
    (defs / "schema.json").write_text(INPUT_SCHEMA_JSON, encoding="utf-8")
    return Runtime(str(tmp_path / "in.db"), str(defs), str(tmp_path / "art"))


def test_create_run_rejects_input_missing_required_field(tmp_path: Path) -> None:
    """ISSUE-INPUT-SCHEMA-1：V1 §11-2 要求 create_run 按 inputs_schema 校验。

    原实现只查 ``isinstance(dict)``，缺 title 也能一路建出 run，错误要等到第 1 个
    节点 ``intake.normalize`` 才暴露——那时 run 已落库，调用方拿到的是 run_id
    而不是「你少传了字段」。
    """
    from bugfix.runtime import InputValidationError

    rt = _input_schema_runtime(tmp_path)
    try:
        with pytest.raises(InputValidationError) as exc:
            rt.create_run({"bug_id": "B-1"})
        msg = str(exc.value)
        assert "inputs_schema" in msg
        assert "title" in msg
        # 建 run 失败不能留下半成品记录
        assert rt.store.list_runs() == []
    finally:
        rt.close()


def test_create_run_rejects_wrong_field_type(tmp_path: Path) -> None:
    """类型不符也要在入口拦下（build_artifact_globs 契约是 array）。"""
    from bugfix.runtime import InputValidationError

    rt = _input_schema_runtime(tmp_path)
    try:
        with pytest.raises(InputValidationError) as exc:
            rt.create_run(
                {"bug_id": "B-1", "title": "t", "build_artifact_globs": "*.bin"}
            )
        assert "build_artifact_globs" in str(exc.value)
    finally:
        rt.close()


def test_create_run_accepts_valid_input(tmp_path: Path) -> None:
    """合规输入照常建 run（校验不能误伤）。"""
    rt = _input_schema_runtime(tmp_path)
    try:
        run = rt.create_run(
            {"bug_id": "B-1", "title": "t", "build_artifact_globs": ["*.bin"]}
        )
        assert run["id"].startswith("run_")
        assert run["bug_input"]["bug_id"] == "B-1"
    finally:
        rt.close()


def test_create_run_without_inputs_schema_is_unaffected(tmp_path: Path) -> None:
    """定义没声明 inputs_schema 时行为不变（向后兼容所有手写定义）。"""
    defs = tmp_path / "plain"
    defs.mkdir()
    (defs / "plain.yaml").write_text(
        "id: plain\nversion: 1\norder: [a]\nnodes:\n  a:\n    type: noop\n",
        encoding="utf-8",
    )
    rt = Runtime(str(tmp_path / "plain.db"), str(defs), str(tmp_path / "art"))
    try:
        assert rt.create_run({"bug_id": "x"})["id"].startswith("run_")
    finally:
        rt.close()


def test_missing_inputs_schema_file_is_reported_not_ignored(tmp_path: Path) -> None:
    """声明了 schema 却找不到文件时必须报错，不能静默跳过（静默跳过=没校验）。"""
    defs = tmp_path / "broken"
    defs.mkdir()
    (defs / "flow.yaml").write_text(YAML_INPUT_SCHEMA, encoding="utf-8")  # 不写 schema.json
    rt = Runtime(str(tmp_path / "broken.db"), str(defs), str(tmp_path / "art"))
    try:
        with pytest.raises(Exception) as exc:
            rt.create_run({"bug_id": "B-1", "title": "t"})
        assert "inputs_schema" in str(exc.value)
        assert "schema.json" in str(exc.value)
    finally:
        rt.close()


# ------------------------------------------------------ ISSUE-GATE-DIAG-1

#: 能力节点只产 log 证据，门禁却要求 test_report → 必然不过。
YAML_GATE_NODE = """
id: gate_diag
version: 1
order: [produce, verify]
gates:
  strict:
    required: true
    required_evidence_types: [test_report]
    on_fail: pause_for_human
targets:
  local: {kind: local}
nodes:
  produce:
    type: capability
    capability: t.evidence
    params: {target: local}
  verify:
    type: gate
    gate: strict
"""


class _EvidenceProducer:
    """产出一条真实落盘的 log 证据。"""

    name = "t.evidence"

    def run(self, ctx, params):
        from bugfix.capabilities.registry import BaseCapability
        from bugfix.contracts import CapabilityResult, EvidenceType

        ev = BaseCapability.save_text(
            self, ctx, "produce.log", "produced", EvidenceType.LOG, summary="产出日志"
        )
        return CapabilityResult(ok=True, summary="产出一条日志", outputs={},
                                evidence=[ev])


def test_gate_node_failure_keeps_evidence_diagnostics(tmp_path: Path) -> None:
    """ISSUE-GATE-DIAG-1：独立的 gate 节点失败时，输出要能看出「门禁看了哪些证据」。

    门禁节点没有能力层输出可继承（这点与 ISSUE-ENGINE-3 修的能力节点不同），
    如果只写 verdict/gate，人工翻 node_run 时无法区分「证据根本没采到」和
    「证据采到了但类型不对」——两种情况的处置完全不同。
    """
    from bugfix.capabilities import registry
    from bugfix.contracts import RunStatus
    from bugfix.db.store import Store
    from bugfix.engine.engine import Engine
    from bugfix.engine.loader import load_workflow_def_text

    cap = _EvidenceProducer()
    registry.register(cap)
    try:
        store = Store(str(tmp_path / "g.db"))
        store.init_schema()
        wf = load_workflow_def_text(YAML_GATE_NODE, source="<test>")
        root = tmp_path / "art"
        root.mkdir()
        eng = Engine(store, wf, root, sleep_fn=lambda s: None)

        run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
        store.set_run_status(run["id"], RunStatus.RUNNING)
        eng.start(run["id"])

        assert store.get_run(run["id"])["status"] == RunStatus.WAITING_FOR_HUMAN.value
        rows = [r for r in store.list_node_runs(run["id"]) if r["node_key"] == "verify"]
        assert rows, "gate 节点没有留下执行记录"
        out = rows[-1]["output"]
        assert out["verdict"] == "undetermined", out
        assert out["gate"]["missing_types"] == ["test_report"], out["gate"]
        # 这两条是本次修复的核心：诊断字段必须在
        assert out["checked_evidence"] == 1, out
        assert out["evidence"][0]["type"] == "log", out
        assert out["evidence"][0]["rel_path"].endswith("produce.log"), out
        store.close()
    finally:
        registry.register(_EvidenceProducer())  # 保持注册表里有同名同类型桩，避免影响其它用例


def test_mcp_create_run_maps_input_validation_to_invalid_argument() -> None:
    """ISSUE-INPUT-SCHEMA-1 的 MCP 侧：输入不合规必须报 INVALID_ARGUMENT。

    这条单独测，因为错误码决定 Harness 的行为：``INVALID_ARGUMENT`` 会让它去改
    请求参数（加 title / 把 globs 改成数组）；如果被归成 ``RUNTIME_ERROR``，
    Harness 会以为是平台内部故障，重试同样的错误请求，永远不成功。
    实现顺序上也容易踩：``InputValidationError`` 继承 ``RuntimeError_``，
    判断必须写在前面，否则先命中父类分支。
    """
    from bugfix.mcp import tools

    defs = Path(__file__).resolve().parents[2] / "definitions"
    rt = Runtime(str(Path(tempfile.mkdtemp()) / "mcp_in.db"), str(defs),
                 str(Path(tempfile.mkdtemp()) / "art"))
    try:
        with pytest.raises(tools.MCPToolError) as excinfo:
            tools.bugfix_create_run(rt, {"bug_id": "B-22012"}, workflow_id="bug_fix")
        assert excinfo.value.code == "INVALID_ARGUMENT", excinfo.value.code
        assert "title" in excinfo.value.message
        # 失败不能留下 run
        assert rt.store.list_runs() == []
    finally:
        rt.close()


def test_production_definition_validates_input_at_entry() -> None:
    """生产定义也必须接上校验：缺 title 在 create_run 就红，而不是等到 nodes.intake。"""
    from bugfix.runtime import InputValidationError

    defs = Path(__file__).resolve().parents[2] / "definitions"
    rt = Runtime(str(Path(tempfile.mkdtemp()) / "prod.db"), str(defs),
                 str(Path(tempfile.mkdtemp()) / "art"))
    try:
        with pytest.raises(InputValidationError):
            rt.create_run({"bug_id": "B-22012"})
        # 合法输入（含 array 形式的 globs，见 examples/bug_input_22012.json）能过
        run = rt.create_run(
            {"bug_id": "B-22012", "title": "t", "build_artifact_globs": ["*.bin"]}
        )
        assert run["def_id"] == "bug_fix"
    finally:
        rt.close()
