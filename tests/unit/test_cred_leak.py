"""凭据不得明文落库、不得经 API 明文返回（ISSUE-CRED-LEAK-1 的回归用例）。

## 这个文件锁的是什么

引擎在节点开跑时会把插值后的完整 params 写进 ``node_run.input_json``，
而这份数据会经 ``Runtime.get_run`` → ``GET /api/runs/{run_id}`` 原样返回
（该 API 没有鉴权）。所以一旦能力参数里带密码，密码就会以明文躺在 SQLite
里、并以明文出现在 HTTP 响应里。

2026-11-26 实测确认过这条路径（``scp_password`` → DB 明文 → API 明文）。
这组用例把「修好之后的行为」钉住：

1. 落库的 ``node_run.input`` 里凭据被替换成 ``***``；
2. ``GET /api/runs/{id}`` 的响应体里查不到明文；
3. **能力本身仍拿到真密码**——脱敏的是落库的副本，不是执行用的那份，
   否则就变成「为了安全把功能改坏」；
4. 脱敏在嵌套结构里也生效（``steps: [{password: ...}]``）；
5. 记了一条只含键路径、不含值的 ``node.params_redacted`` 事件。

## 为什么单测要直接读 DB 而不是只断言 API

API 层加个过滤也能让响应变干净，但库里还是明文——备份、复制 DB 文件、
直连 sqlite 都能读到。所以必须断言**库里**也没有。两条出口各断一次。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import build_runtime, create_app
from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text
from bugfix.engine.redact import (
    REDACTED,
    is_sensitive_key,
    redact_params,
    redact_text,
    redacted_keys,
)

SECRET = "SUPERSECRET-do-not-store-me"


# ------------------------------------------------------------------ 纯函数


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "scp_password",
        "db_passwd",
        "passphrase",
        "client_secret",
        "claim_token",
        "api_key",
        "apiKey",
        "access_key",
        "private_key",
        "aws_credential",
    ],
)
def test_sensitive_key_pattern_matches_credential_names(key: str) -> None:
    assert is_sensitive_key(key), key


@pytest.mark.parametrize(
    "key",
    ["device", "install_dir", "scp_source", "commands", "workspace", "since"],
)
def test_sensitive_key_pattern_leaves_ordinary_params_alone(key: str) -> None:
    assert not is_sensitive_key(key), key


def test_redact_params_returns_copy_and_does_not_mutate_input() -> None:
    """必须返回副本：入参是引擎还要继续用的那份，改它等于把功能改坏。"""
    original = {"device": "SW1", "scp_password": SECRET}
    out = redact_params(original)

    assert out == {"device": "SW1", "scp_password": REDACTED}
    assert original["scp_password"] == SECRET, "入参不能被就地改写"
    assert out is not original


def test_redact_params_reaches_nested_structures() -> None:
    """参数里嵌一层 ``steps``/``checks`` 是常态，深层凭据同样要抹。"""
    out = redact_params(
        {
            "steps": [
                {"set": "vlan 10"},
                {"Password": SECRET},
            ],
            "nested": {"deep": {"token": SECRET}},
        }
    )

    assert out["steps"][0] == {"set": "vlan 10"}
    assert out["steps"][1]["Password"] == REDACTED
    assert out["nested"]["deep"]["token"] == REDACTED


def test_redacted_keys_reports_paths_but_never_values() -> None:
    paths = redacted_keys(
        {"scp_password": SECRET, "steps": [{"set": "a"}, {"Password": SECRET}]}
    )

    assert paths == ["scp_password", "steps[1].Password"], paths
    assert all(SECRET not in p for p in paths)


# ------------------------------------------------------------------ 引擎层


class _SecretProbe:
    """记录能力实际收到的 params，用来证明「执行那份没被脱敏」。"""

    name = "t.secret"

    def __init__(self) -> None:
        self.seen: dict[str, Any] = {}

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        self.seen = dict(params)
        return CapabilityResult(ok=True, summary="ok", outputs={})


class _EchoProbe:  # 名字带 _cred 后缀：与 test_node_titles.py 的 t.echo 区分
    """把输入原样回吐成输出，模拟 ``intake.normalize`` 那类「回显型」节点。

    这类节点最容易被脱敏漏掉：凭据从 ``bug_input`` 抄进 ``context``，
    再抄进 ``node_run.output_json``，三份副本全是明文。
    """

    name = "t.echo_cred"

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        bug = dict(params.get("bug") or {})
        return CapabilityResult(
            ok=True, summary="echo", outputs={"normalized_inputs": bug, "normalized": bug}
        )


# 注意别用 str.format 拼这段 YAML：里面的 {kind: local} 会被当成占位符。
SECRET_YAML = (
    """
id: secret_flow
version: 1
order: [install]
targets:
  local: {kind: local}
nodes:
  install:
    type: capability
    capability: t.secret
    params:
      device: "SW1"
      install_dir: /data/gdb
      scp_source: "u@h:/pkg.tar.gz"
      scp_password: \""""
    + SECRET
    + """\"
"""
)


@pytest.fixture()
def probe() -> _SecretProbe:
    p = _SecretProbe()
    registry.register(p)
    return p


def _run_engine(tmp_path: Path, yaml_text: str) -> tuple[Store, str]:
    store = Store(tmp_path / "leak.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    return store, run["id"]


def test_secret_is_redacted_in_persisted_node_input(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    store, run_id = _run_engine(tmp_path, SECRET_YAML)
    try:
        node = store.list_node_runs(run_id)[0]
        assert node["input"]["scp_password"] == REDACTED, node["input"]
        # 非凭据键原样保留——抹太狠会让「这条记录到底干了什么」也查不出来
        assert node["input"]["device"] == "SW1"
        assert node["input"]["scp_source"] == "u@h:/pkg.tar.gz"
        # 整块 JSON 里也不该出现明文（防止别的列把它带出来）
        raw = json.dumps(node, ensure_ascii=False, default=str)
        assert SECRET not in raw, "node_run 整行序列化后仍含明文"
    finally:
        store.close()


def test_secret_still_reaches_the_capability(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    """脱敏只能影响落库副本；执行时能力必须拿到真正的密码，否则功能就废了。"""
    store, _run_id = _run_engine(tmp_path, SECRET_YAML)
    try:
        assert probe.seen["scp_password"] == SECRET, probe.seen
    finally:
        store.close()


def test_redaction_is_recorded_as_paths_without_values(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    """要留一条说明「抹了什么」的事件，否则排查时只看到一堆 *** 无从下手。"""
    store, run_id = _run_engine(tmp_path, SECRET_YAML)
    try:
        events = store.list_events(run_id)[0]
        hits = [e for e in events if e["type"] == "node.params_redacted"]
        assert len(hits) == 1, [e["type"] for e in events]
        payload = hits[0]["payload"]
        assert payload["paths"] == ["scp_password"], payload
        assert SECRET not in json.dumps(payload, ensure_ascii=False)
    finally:
        store.close()


def test_no_redaction_event_when_nothing_sensitive(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    """没有凭据参数时不该凭空多一条事件，否则事件流会被噪声填满。"""
    yaml_text = """
id: clean_flow
version: 1
order: [install]
targets:
  local: {kind: local}
nodes:
  install:
    type: capability
    capability: t.secret
    params:
      device: "SW1"
"""
    store, run_id = _run_engine(tmp_path, yaml_text)
    try:
        events = store.list_events(run_id)[0]
        assert not [e for e in events if e["type"] == "node.params_redacted"]
    finally:
        store.close()


# ------------------------------------------------------------------ API 层


def test_api_run_detail_never_returns_plaintext_secret(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    """``GET /api/runs/{id}`` 是第二条泄漏出口（且该接口没有鉴权）。"""
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "secret_flow.yaml").write_text(SECRET_YAML, encoding="utf-8")

    runtime = build_runtime(tmp_path / "api.sqlite3", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    client = TestClient(app)

    created = client.post(
        "/api/runs",
        json={"definition": "secret_flow", "version": 1,
              "inputs": {"bug_id": "B-1", "title": "t"}},
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    runtime.start_run(run_id)

    resp = client.get(f"/api/runs/{run_id}")
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert SECRET not in body, "API 响应里仍有明文密码"
    assert resp.json()["node_runs"][0]["input"]["scp_password"] == REDACTED


# ------------------------------------------------------------------ URL 里的凭据

#: 键名完全无辜、口令藏在值里的那类泄漏。2026-12-01 实测：
#: ``run_37d58bbb9c544605`` 的 ``bug_input_json`` 里就有这样一条
#: ``source_url``（``sftp://用户:口令@主机/...``），键名不含任何敏感词，
#: 旧实现整套脱敏对它零效果。
#: URL 里那一段口令单独取出来，断言时按「口令」而不是按「整串」找：
#: 整串匹配会漏掉「口令被搬到另一个字段」的情况。
URL_CRED = "hunter2-do-not-store"
URL_WITH_SECRET = f"sftp://buildbot:{URL_CRED}@example.internal/srv/pkg.bin"

#: 把输入原样回吐一趟的能力定义：模拟 ``intake.normalize`` 的 ``normalized`` 输出。
#: 这类「回显型」节点会把凭据从 ``bug_input`` 再抄一份进 ``context`` 与
#: ``node_run.output_json``，是脱敏最容易漏掉的一批出口。
ECHO_YAML = """
id: echo_flow
version: 1
order: [echo]
targets:
  control_local:
    kind: local
nodes:
  echo:
    type: capability
    capability: t.echo_cred
    params:
      bug: "{{ inputs }}"
"""


def test_plain_url_credentials_are_removed_from_any_string() -> None:
    """纯函数层：只认 URL userinfo 语法，不猜别的。"""
    assert SECRET not in redact_text(URL_WITH_SECRET)
    assert redact_text(URL_WITH_SECRET) == (
        "sftp://buildbot:***@example.internal/srv/pkg.bin"
    )


@pytest.mark.parametrize(
    "text",
    [
        # 没有口令的 userinfo 不该被动（``git@host:repo`` 是日常写法）
        "ssh://git@example.internal/repo.git",
        "https://example.internal/vic/pkg.bin",
        "git@example.internal:pub/pcre2",
        # 已经被抹过的不要二次处理，否则每次读都改一遍字符串
        "sftp://buildbot:***@example.internal/srv/pkg.bin",
        "没有 URL 的普通文本",
    ],
)
def test_redact_text_leaves_harmless_strings_alone(text: str) -> None:
    assert redact_text(text) == text


def test_redact_params_reaches_url_credentials_under_an_innocent_key() -> None:
    """键名不是凭据、值是 URL —— 必须靠值扫描兜住。"""
    out = redact_params({"source_url": URL_WITH_SECRET})
    assert "hunter2-do-not-store" not in out["source_url"]
    assert out["source_url"].startswith("sftp://buildbot:***@")


def test_redacted_keys_reports_url_credentials_too() -> None:
    """日志里要能解释「这次抹了什么」，否则排查看不出参数被改过。"""
    keys = redacted_keys({"source_url": URL_WITH_SECRET})
    assert "source_url.(url)" in keys


def test_url_credentials_in_bug_input_never_reach_the_api(
    tmp_path: Path, probe: _SecretProbe
) -> None:
    """``bug_input`` 是第三处出口：库里有原值，浏览器不许看到。

    注意这里断的是**两个不同的问题**：
    1. 库里保留原值（能力还要用它去下载，抹掉就下载不了了）；
    2. 出站视图（列表与详情）必须抹掉。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "url_flow.yaml").write_text(SECRET_YAML, encoding="utf-8")

    runtime = build_runtime(tmp_path / "url.sqlite3", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    client = TestClient(app)
    created = client.post(
        "/api/runs",
        json={"bug_input": {"bug_id": "B-1", "title": "t",
                            "source_url": URL_WITH_SECRET}},
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]

    # 1) 库里仍是原值 —— 能力要靠它
    stored = runtime.store.get_run(run_id)
    assert stored["bug_input"]["source_url"] == URL_WITH_SECRET

    # 2) 列表与详情都不许带口令
    listed = client.get("/api/runs").text
    assert "hunter2-do-not-store" not in listed, "列表视图泄漏了 URL 里的口令"
    detail = client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200, detail.text
    assert "hunter2-do-not-store" not in detail.text, "详情视图泄漏了 URL 里的口令"
    assert detail.json()["bug_input"]["source_url"].startswith("sftp://buildbot:***@")


def test_run_created_event_does_not_carry_url_credentials(tmp_path: Path) -> None:
    """``run.created`` 事件里塞的是 ``bug_input`` 的整份副本。

    它是第四处出口：``GET /api/runs/{id}/logs`` 会把这些 payload 原样返回，
    而事件一旦写下就不再脱敏。所以写入端必须先抹——
    ``bug_input_json`` 保留原值是另一回事（能力要用）。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "secret_flow.yaml").write_text(SECRET_YAML, encoding="utf-8")
    runtime = build_runtime(tmp_path / "ev.sqlite3", defs, tmp_path / "artifacts")
    run = runtime.create_run(
        {"bug_id": "B-1", "title": "t", "source_url": URL_WITH_SECRET},
        def_id="secret_flow",
    )
    events, _ = runtime.store.list_events(run["id"])
    # 有两条 run.created：store 那条只记 ``def_id``，runtime 那条带整份 input。
    # 要检的是带 input 的那条，按 payload 内容挑而不是按下标——
    # 下标会随事件写入顺序变化而静默失效。
    created = [
        e for e in events
        if e["type"] == "run.created" and "input" in (e["payload"] or {})
    ]
    assert created, "没有带 input 的 run.created 事件，用例本身失效了"
    blob = json.dumps(created[0]["payload"], ensure_ascii=False)
    assert "hunter2-do-not-store" not in blob, "事件日志泄漏了 URL 里的口令"
    assert "buildbot:***@" in blob

    # 库里仍是原值 —— 能力要靠它下载
    assert runtime.store.get_run(run["id"])["bug_input"]["source_url"] == URL_WITH_SECRET


def test_context_and_node_output_are_redacted_too(tmp_path: Path) -> None:
    """``context`` / ``node_runs[].output`` 是同一串凭据的另两个副本。

    2026-12-01 实测：只抹 ``bug_input`` 之后，``GET /api/runs/{id}`` 仍从
    ``context.intake.output.normalized_inputs.source_url``、
    ``node_runs[*].output_json`` 与 ``node_runs[*].input_json`` 三处
    原样返回明文。抹一半比不抹更难查——列表干净、点进去就有。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    # 一个把输入原样回吐的能力：模拟 intake.normalize 的 normalized 输出
    (defs / "echo_flow.yaml").write_text(ECHO_YAML, encoding="utf-8")
    registry.register(_EchoProbe())
    runtime = build_runtime(tmp_path / "ctx.sqlite3", defs, tmp_path / "artifacts")
    run = runtime.create_run(
        {"bug_id": "B-2", "title": "t", "source_url": URL_WITH_SECRET},
        def_id="echo_flow",
    )
    runtime.start_run(run["id"])

    client = TestClient(create_app(runtime, scheduler_interval=None))
    detail = client.get(f"/api/runs/{run['id']}").json()
    blob = json.dumps(detail, ensure_ascii=False)
    assert URL_CRED not in blob, "API 详情里仍有明文口令（context 或 node output）"
    # 库里仍是原值 —— 能力要靠它
    assert runtime.store.get_run(run["id"])["bug_input"]["source_url"] == URL_WITH_SECRET


def test_mcp_get_run_does_not_leak_either(tmp_path: Path) -> None:
    """MCP 的 ``bugfix_get_run`` 与 HTTP 详情是两条出口，必须各自抹。

    历史教训：``bug_input`` 抹了、``context`` 忘了，于是「用 HTTP 看是干净的，
    用 MCP 看是明文的」。两条出口共用同一份 run 视图才不会再分叉，但断言要
    各写一遍——将来有人只改其中一条，用例得能红。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "echo_flow.yaml").write_text(ECHO_YAML, encoding="utf-8")
    registry.register(_EchoProbe())
    runtime = build_runtime(tmp_path / "mcp.sqlite3", defs, tmp_path / "artifacts")
    run = runtime.create_run(
        {"bug_id": "B-3", "title": "t", "source_url": URL_WITH_SECRET},
        def_id="echo_flow",
    )
    runtime.start_run(run["id"])

    from bugfix.mcp import tools

    view = tools.bugfix_get_run(runtime, run["id"])
    blob = json.dumps(view, ensure_ascii=False)
    assert URL_CRED not in blob, "MCP get_run 泄漏了 URL 里的口令"
    assert ":***@" in json.dumps(view["bug_input"], ensure_ascii=False)


def test_run_list_is_redacted_as_well(tmp_path: Path) -> None:
    """列表出口最容易被忘：它返回的 ``context_json`` 是第三份副本。

    2026-12-01 实测：详情抹干净之后，``GET /api/runs`` 仍从 ``context_json``
    （整串 JSON）返回明文 —— 而列表恰恰是打开界面第一眼就看的东西。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "echo_flow.yaml").write_text(ECHO_YAML, encoding="utf-8")
    registry.register(_EchoProbe())
    runtime = build_runtime(tmp_path / "list.sqlite3", defs, tmp_path / "artifacts")
    run = runtime.create_run(
        {"bug_id": "B-4", "title": "t", "source_url": URL_WITH_SECRET},
        def_id="echo_flow",
    )
    runtime.start_run(run["id"])

    client = TestClient(create_app(runtime, scheduler_interval=None))
    body = client.get("/api/runs").json()
    assert body["runs"], "列表空，用例本身失效"
    blob = json.dumps(body, ensure_ascii=False)
    assert URL_CRED not in blob, "列表视图泄漏了 URL 里的口令"


def test_logs_endpoint_redacts_historical_events(tmp_path: Path) -> None:
    """事件是**写入时定格**的，历史 run 的载荷永远带着当时的明文。

    只改写入端救不了已经落库的那些，所以读出口也必须再抹一遍 ——
    诊断代码跑过、库里已经脏了，是这类缺陷的常态而不是例外。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "echo_flow.yaml").write_text(ECHO_YAML, encoding="utf-8")
    registry.register(_EchoProbe())
    runtime = build_runtime(tmp_path / "logs.sqlite3", defs, tmp_path / "artifacts")
    run = runtime.create_run(
        {"bug_id": "B-5", "title": "t", "source_url": URL_WITH_SECRET},
        def_id="echo_flow",
    )
    runtime.start_run(run["id"])

    client = TestClient(create_app(runtime, scheduler_interval=None))
    body = client.get(f"/api/runs/{run['id']}/logs").json()
    blob = json.dumps(body, ensure_ascii=False)
    assert URL_CRED not in blob, "日志出口泄漏了口令"

    from bugfix.mcp import tools

    mcp_blob = json.dumps(tools.bugfix_get_logs(runtime, run["id"]), ensure_ascii=False)
    assert URL_CRED not in mcp_blob, "MCP 日志出口泄漏了口令"
