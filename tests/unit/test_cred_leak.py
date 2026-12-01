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
from bugfix.engine.redact import REDACTED, is_sensitive_key, redact_params, redacted_keys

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
