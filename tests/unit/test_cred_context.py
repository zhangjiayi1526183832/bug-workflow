"""凭据经 ``ctx.context["target"]`` 的落库路径必须有回归用例锁住（ISSUE-CRED-CTX-1）。

## 为什么要单独一个文件

``test_cred_leak.py`` 锁的是**节点参数**那条出口（``node_run.input_json``）。
但引擎在 ``_run_capability`` 里还会把整个 ``TargetDef`` 放进
``CapabilityContext.context["target"]``——能力靠它拿 ``extra.password`` /
``extra.device_credentials`` 去连设备。这份 target 里就有明文密码。

于是存在第二条潜在的落库出口：

```python
ctx = CapabilityContext(..., context={
    "nodes": run["context"],
    "inputs": run["bug_input"],
    "target": target,          # 含 extra.password
    "device_locks": ...,
})
```

只要某个能力把 ``target`` 顺手写进 ``outputs``（调试时很容易这么干），
``_merge_output`` 就会把它整份写进 ``workflow_run.context_json`` 和
``node_run.output_json``——两个字段都会经 ``GET /api/runs/{id}`` 原样返回。
2026-11-30 用探针实测确认过这条路径：回显 target 后 ``workflow_run.context_json``
与 ``node_run.output_json`` 都命中了明文密码。

## 这组用例锁的四件事

1. **能力确实拿得到真密码**——不能为了安全把功能改坏。脱敏必须发生在
   「落库的副本」上，而不是执行用的那一份。
2. **正常能力跑完后，全库每个表每个列都扫不到明文**（不能只断 API：
   备份、拷 DB、直连 sqlite 都能读到库里的东西）。
3. **``run["context"]`` 只装节点输出，不装 target**——否则每个节点都会
   把 target 复制一份进库。
4. API 响应里同样看不到明文，也看不到 ``device_credentials`` 这个键名。

## 已知且刻意不锁的一条

能力若主动把 ``target`` 原样放进 ``outputs``，密码仍会随之落库。引擎拦不了：
``target`` 里既有密码也有 host/user/``login_shell``，整份替换成 ``***``
会让 ``build``/``git``/``test`` 里「自建 runner」的回落分支失去 target；
按字段挑着抹又等于在引擎里维护一份「哪些 extra 字段是凭据」的清单。
这条记在 ``docs/ISSUES.md`` 的 ISSUE-CRED-CTX-1「仍未覆盖」下，属于能力侧责任。
"""

from __future__ import annotations

import json
import sqlite3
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

SECRET = "CTXPWSECRET-do-not-store-xyz"

#: 探针能力看到的「它被允许知道的事实」，不含密码本身。
_PROBE_OUT = {"saw_password": True, "saw_credentials": True}


class _ContextProbe:
    """读 ``ctx.context["target"].extra``，只回报布尔，不回显密码。"""

    name = "t.ctxprobe"

    def __init__(self) -> None:
        self.seen_password: str | None = None
        self.seen_creds: Any = None
        self.target_in_context = False

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        target = ctx.context.get("target")
        self.target_in_context = target is not None
        extra = (target.extra or {}) if target is not None else {}
        self.seen_password = extra.get("password")
        self.seen_creds = extra.get("device_credentials")
        # 刻意的「正常能力」行为：密码只用来连设备，不进输出。
        out = dict(_PROBE_OUT)
        out["saw_password"] = self.seen_password == SECRET
        out["saw_credentials"] = bool(self.seen_creds)
        return CapabilityResult(ok=True, summary="ok", outputs=out)


# 注意别用 str.format 拼：{kind: ssh} 会被当成占位符。
PROBE_YAML = (
    """
id: ctxprobe
version: 1
order: [probe]
targets:
  devbox:
    kind: ssh
    host: devbox.example.internal
    user: dev
    extra:
      password: \""""
    + SECRET
    + """\"
      device_credentials:
        dut1:
          password: \""""
    + SECRET
    + """\"
          login_shell: plain
nodes:
  probe:
    type: capability
    capability: t.ctxprobe
"""
)


@pytest.fixture()
def probe() -> _ContextProbe:
    p = _ContextProbe()
    registry.register(p)
    return p


def _run(tmp_path: Path) -> tuple[Store, str, Path]:
    db = tmp_path / "ctx.sqlite3"
    store = Store(db)
    store.init_schema()
    wf = load_workflow_def_text(PROBE_YAML, source="<test>")
    eng = Engine(store, wf, tmp_path / "artifacts", sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    return store, run["id"], db


def _scan_every_column(db: Path, needle: str) -> list[tuple[str, str, int]]:
    """扫全库每个表的每个文本列，返回命中 ``(table, column, rowid)``。"""
    hits: list[tuple[str, str, int]] = []
    con = sqlite3.connect(db)
    try:
        tables = [
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        for table in tables:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            for col in cols:
                for rowid, value in con.execute(
                    f"SELECT rowid, {col} FROM {table}"
                ):
                    if value is None:
                        continue
                    text = value if isinstance(value, str) else str(value)
                    if needle in text:
                        hits.append((table, col, int(rowid)))
    finally:
        con.close()
    return hits


def test_capability_receives_the_real_password(tmp_path: Path, probe: _ContextProbe) -> None:
    """脱敏只能发生在落库副本上；执行那一份必须仍是真密码，否则等于把功能改坏。"""
    store, _run_id, _db = _run(tmp_path)
    try:
        assert probe.target_in_context, "引擎没有把 target 放进 ctx.context"
        assert probe.seen_password == SECRET
        assert isinstance(probe.seen_creds, dict) and "dut1" in probe.seen_creds
    finally:
        store.close()


def test_password_never_reaches_the_database(tmp_path: Path, probe: _ContextProbe) -> None:
    """全库扫描：不能只断 API，备份与直连 sqlite 都能读到库里的东西。"""
    store, _run_id, db = _run(tmp_path)
    try:
        assert _scan_every_column(db, SECRET) == []
    finally:
        store.close()


def test_run_context_holds_node_outputs_but_not_the_target(
    tmp_path: Path, probe: _ContextProbe
) -> None:
    """``context`` 只该装节点输出；每个节点都塞一份 target 等于把密码复制 N 份。"""
    store, run_id, _db = _run(tmp_path)
    try:
        run = store.get_run(run_id)
        ctx = run["context"]
        assert set(ctx) == {"probe"}, ctx
        assert "device_credentials" not in json.dumps(ctx, ensure_ascii=False)
        assert SECRET not in json.dumps(ctx, ensure_ascii=False)
    finally:
        store.close()


def test_api_run_detail_never_exposes_target_credentials(
    tmp_path: Path, probe: _ContextProbe
) -> None:
    """第三条出口：``GET /api/runs/{id}`` 没有鉴权。"""
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "ctx_flow.yaml").write_text(PROBE_YAML, encoding="utf-8")

    runtime = build_runtime(tmp_path / "api.sqlite3", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)
    client = TestClient(app)

    created = client.post(
        "/api/runs",
        json={
            "definition": "ctxprobe",
            "version": 1,
            "inputs": {"bug_id": "B-1", "title": "t"},
        },
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    runtime.start_run(run_id)

    resp = client.get(f"/api/runs/{run_id}")
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert SECRET not in body, "API 响应里仍有明文密码"
    assert "device_credentials" not in body, "连凭据表结构都不该往外返回"
