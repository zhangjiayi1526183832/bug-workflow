"""``/api/input-schema`` 与新建运行表单（ISSUE-API-SCHEMA-1）。

新建运行原来是让人手写一段 JSON，字段名、类型全靠记忆。这里锁三件事：
端点真的把定义的 ``inputs_schema`` 交出来、缺定义时报错而不是静默返回空、
页面里的表单生成器与 JSON 兼容逻辑都在。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import create_app
from bugfix.runtime import Runtime

SCHEMA = {
    "type": "object",
    "required": ["bug_id", "title"],
    "properties": {
        "bug_id": {"type": "string", "description": "Bugzilla 缺陷号"},
        "title": {"type": "string", "description": "缺陷标题"},
        "build_jobs": {"type": ["integer", "null"], "minimum": 1, "default": 1},
        "docker_env": {"type": ["string", "null"], "enum": ["auto", "off", None]},
        "comments": {"type": "array", "items": {"type": "object"}},
    },
}


@pytest.fixture()
def env(tmp_path: Path):
    """一个声明了 inputs_schema 的定义 + 一个没声明的。"""
    defs = tmp_path / "definitions"
    defs.mkdir()
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "flow_input.json").write_text(
        json.dumps(SCHEMA, ensure_ascii=False), encoding="utf-8"
    )
    (defs / "with_schema.yaml").write_text(
        "id: with_schema\nversion: 1\ninputs_schema: schemas/flow_input.json\n"
        "nodes:\n  prepare:\n    type: noop\norder: [prepare]\n",
        encoding="utf-8",
    )
    (defs / "bare.yaml").write_text(
        "id: bare\nversion: 1\nnodes:\n  prepare:\n    type: noop\norder: [prepare]\n",
        encoding="utf-8",
    )
    runtime = Runtime(tmp_path / "api.db", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    with TestClient(app) as client:
        yield client, runtime


def test_schema_endpoint_returns_the_declared_schema(env):
    client, _ = env
    r = client.get("/api/input-schema", params={"def_id": "with_schema"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_schema"] is True
    assert body["def_id"] == "with_schema"
    props = body["schema"]["properties"]
    assert set(props) == set(SCHEMA["properties"])
    assert props["build_jobs"]["default"] == 1
    assert props["docker_env"]["enum"] == ["auto", "off", None]


def test_schema_endpoint_reports_absent_schema_as_empty(env):
    """没声明 inputs_schema 不是错误：前端据此退回 JSON 模式。"""
    client, _ = env
    r = client.get("/api/input-schema", params={"def_id": "bare"})
    assert r.status_code == 200
    assert r.json() == {"def_id": "bare", "schema": {}, "has_schema": False}


def test_schema_endpoint_unknown_definition_is_404(env):
    client, _ = env
    r = client.get("/api/input-schema", params={"def_id": "nope"})
    assert r.status_code == 404
    assert "nope" in r.json()["detail"]


def test_schema_endpoint_defaults_to_the_default_definition(env):
    """不给 def_id 时跟 create_run 一致：用默认定义（这里是先加载的 bare）。"""
    client, runtime = env
    r = client.get("/api/input-schema")
    assert r.status_code == 200
    assert r.json()["def_id"] == ""
    assert r.json()["has_schema"] == (runtime.get_definition().id == "with_schema")


def test_page_ships_a_form_mode_next_to_json(env):
    """表单是 schema 的投影，必须能切回 JSON —— 字段没进表单时还有退路。"""
    client, _ = env
    html = client.get("/").text
    assert 'id="pane-form"' in html
    assert 'id="pane-json"' in html
    assert 'id="tab-form"' in html and 'id="tab-json"' in html
    # 生成器要认这几种类型，否则 enum 会退化成自由文本框
    for t in ('"enum"', '"boolean"', '"array"', '"object"', '"integer"'):
        assert t in html
    assert "createForm" in html and "collectFormValues" in html
    # 切模式时把值搬过去，别让用户重填
    assert "JSON.stringify(values" in html
    assert "renderCreateForm(parsed)" in html
