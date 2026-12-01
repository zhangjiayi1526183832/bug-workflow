"""引擎注入执行通道的回归测试（ISSUE-DEPLOY-VERIFY-TARGET-1）。

`deploy.run` 一次要做两件发生在**两台不同机器**上的事：

1. 把固件推出去（`scp`/`curl`）——必须从控制机发起，因为产物在编译机上、
   控制机才有到设备的通路；
2. 回读设备版本（`show version`）——只能由设备自己回答。

旧实现把这两条命令交给同一个 runner，于是 `show version` 被发到控制机的
bash 上：要嘛 `command not found`，要嘛控制机碰巧有同名命令、返回一个看起来
正常却与设备无关的输出，再被当成「部署后版本校验通过」。

本文件锁住引擎侧的四条行为：

1. 节点写 `verify_target` 时，引擎除了 `__runner__` 还会注入 `__verify_runner__`；
2. `verify_target` 指向未声明的 target 时直接报错，不静默忽略；
3. 不写 `verify_target` 时只注入 `__runner__`，不凭空造第二条通道；
4. `verify_target` 是空串/空白时按「没写」处理。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, NodeStatus, RunStatus
from bugfix.db.store import Store
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text


class _RunnerProbe:
    """能力桩：记录引擎注入了哪几条执行通道，以及它们各自指向哪个 target。"""

    name = "t.runners"

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        runner = params.get("__runner__")
        verify = params.get("__verify_runner__")
        verify_pw = (getattr(getattr(verify, "target", None), "extra", None) or {}).get(
            "password"
        )
        self.seen.append(
            {
                "runner_target": getattr(getattr(runner, "target", None), "key", None),
                "verify_target": getattr(getattr(verify, "target", None), "key", None),
                "verify_host": getattr(getattr(verify, "target", None), "host", None),
                "verify_password": verify_pw,
                "verify_login_shell": (
                    getattr(getattr(verify, "target", None), "extra", None) or {}
                ).get("login_shell"),
                "has_verify": verify is not None,
            }
        )
        return CapabilityResult(ok=True, summary="ok", outputs={"done": True})


YAML_WITH_VERIFY = """
id: inj_with_verify
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra: {login_shell: plain}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: device_picos
"""

YAML_NO_VERIFY = """
id: inj_no_verify
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra: {login_shell: plain}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params: {}
"""

YAML_BAD_VERIFY = """
id: inj_bad_verify
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: no_such_target
"""

YAML_BLANK_VERIFY = """
id: inj_blank_verify
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: "   "
"""


@pytest.fixture()
def probe() -> _RunnerProbe:
    p = _RunnerProbe()
    registry.register(p)
    return p


def _run(tmp_path: Path, yaml_text: str) -> Store:
    store = Store(tmp_path / "db.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    root = tmp_path / "artifacts"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    _assert_node_succeeded(store, run["id"])
    return store


def _assert_node_succeeded(store: Store, run_id: str) -> None:
    """确认节点真的成功了，而不只是「能力被调用过」。

    桩在 ``return`` 之前就 append 了 `seen`，所以即便返回语句本身抛异常
    （例如调了一个不存在的方法），断言 `probe.seen` 依然成立、用例依然绿，
    而真实节点是 ``CAPABILITY_CRASH``。这类假绿比没有断言更危险：它让
    「注入生效了」这个结论建立在一次崩溃之上。
    """
    nodes = store.list_node_runs(run_id)
    assert nodes, "没有节点执行记录"
    for n in nodes:
        assert n["status"] == NodeStatus.SUCCEEDED, (
            f"节点 {n['node_key']} 没成功：{n['status']} / {n.get('error')}"
        )


def test_verify_target_injects_a_second_runner(tmp_path: Path, probe: _RunnerProbe) -> None:
    """写了 verify_target，就必须有第二条通道，且它指向设备而不是控制机。"""
    store = _run(tmp_path, YAML_WITH_VERIFY)
    try:
        assert probe.seen, "能力没有被调用"
        assert probe.seen[0]["has_verify"] is True
        assert probe.seen[0]["verify_target"] == "device_picos"
    finally:
        store.close()


def test_undeclared_verify_target_fails_loudly(tmp_path: Path, probe: _RunnerProbe) -> None:
    """指向未声明的 target 必须报错：静默忽略等于让设备校验悄悄跑在控制机上。

    注意这里断言的是**节点失败且错误文本里点出 target 名**，不是 ``EngineError``
    冒泡：`_run_capability` 会把任何未捕获异常包成 `CAPABILITY_CRASH`（与既有的
    「target 未在定义中声明」同一处理路径）。关键是别静默——调用方要能从
    `node_run.error` 里看出是配置写错了。
    """
    store = Store(tmp_path / "db2.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_BAD_VERIFY, source="<test>")
    root = tmp_path / "artifacts2"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t"})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        nodes = store.list_node_runs(run["id"])
        assert nodes
        assert nodes[-1]["status"] == NodeStatus.FAILED
        err = nodes[-1]["error"] or {}
        assert "no_such_target" in err.get("message", ""), err
        # 能力根本没跑起来：配置错就不该往下执行
        assert probe.seen == []
    finally:
        store.close()


def test_without_verify_target_only_one_runner(tmp_path: Path, probe: _RunnerProbe) -> None:
    """没写 verify_target 时不要凭空造第二条通道。"""
    store = _run(tmp_path, YAML_NO_VERIFY)
    try:
        assert probe.seen
        assert probe.seen[0]["has_verify"] is False
    finally:
        store.close()


def test_blank_verify_target_is_treated_as_absent(tmp_path: Path, probe: _RunnerProbe) -> None:
    """空格串要按「没写」处理，不能拿去查 targets 然后报未声明。"""
    store = _run(tmp_path, YAML_BLANK_VERIFY)
    try:
        assert probe.seen
        assert probe.seen[0]["has_verify"] is False
    finally:
        store.close()


# --------------------------------------------------------------------- verify_host
#
# 实验室有 6 台同型号设备（dut1..dut6），登录方式/账号/login_shell 完全一样，
# 只有地址不同。若为每台写一个 target，加一台机器就要改工作流定义；而只写
# `verify_target: device_picos` 则永远连定义的 host——调用方填的 device 名
# 根本到不了执行通道，报告说「在 dut3 上验证过」、实际连的是 dut2。

YAML_WITH_VERIFY_HOST = """
id: inj_verify_host
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    port: 2222
    extra: {login_shell: plain}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: device_picos
      verify_host: "{{ inputs.device_host }}"
"""

YAML_BLANK_VERIFY_HOST = """
id: inj_blank_verify_host
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra: {login_shell: plain}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: device_picos
      verify_host: "{{ inputs.missing_key }}"
"""


def test_verify_host_overrides_target_host(tmp_path: Path, probe: _RunnerProbe) -> None:
    """给了 verify_host，第二条通道就连那台机器，而不是 target 里的 host。"""
    store = Store(tmp_path / "db3.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_WITH_VERIFY_HOST, source="<test>")
    root = tmp_path / "artifacts3"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(
        wf.id, wf.version, {"bug_id": "B-1", "title": "t", "device_host": "192.0.2.33"}
    )
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        assert probe.seen
        assert probe.seen[0]["verify_host"] == "192.0.2.33"
        # 其余字段必须原样保留：凭据与登录方式属于「这类设备怎么连」，
        # 不是「这次连哪台」。只换 host 才不用为每台机器重配一遍账号。
        assert probe.seen[0]["verify_target"] == "device_picos"
    finally:
        store.close()


def test_verify_host_does_not_mutate_the_definition(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """覆盖只发生在本次注入，不能改到 wf.targets 上（同进程后续节点还要用）。"""
    store = Store(tmp_path / "db4.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_WITH_VERIFY_HOST, source="<test>")
    root = tmp_path / "artifacts4"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(
        wf.id, wf.version, {"bug_id": "B-1", "title": "t", "device_host": "192.0.2.33"}
    )
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        assert wf.targets["device_picos"].host == "dut.example.internal"
        assert wf.targets["device_picos"].port == 2222
    finally:
        store.close()


def test_blank_verify_host_falls_back_to_target_host(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """插值成 None（键不存在）时保持原行为，不能把 host 变成字符串 "None"。"""
    store = _run(tmp_path, YAML_BLANK_VERIFY_HOST)
    try:
        assert probe.seen
        assert probe.seen[0]["has_verify"] is True
        assert probe.seen[0]["verify_host"] == "dut.example.internal"
    finally:
        store.close()


# --- verify_device：按机器取凭据（ISSUE-VERIFY-CRED-1） ---------------------
#
# 实验室 6 台同型号机器的账号一样、密码不一样（实测 dut1/dut2/dut5 是 pica8，
# dut3/dut4/dut6 是 admin123）。只换 host 会拿 A 机的密码去连 B 机，最终报出来
# 只是一个 Permission denied —— 看起来像「网络问题」或「部署失败」，很难想到
# 是凭据串了。所以 verify_host 之外还要有 verify_device，按设备名挑凭据。

YAML_WITH_DEVICE_CREDENTIALS = """
id: inj_verify_device
version: 1
order: [deploy]
targets:
  control_local: {kind: local}
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra:
      login_shell: plain
      password: shared-fallback
      device_credentials:
        dut1: {password: pw-one}
        dut3: {password: pw-three}
nodes:
  deploy:
    type: capability
    capability: t.runners
    params:
      verify_target: device_picos
      verify_host: "{{ inputs.device_host }}"
      verify_device: "{{ inputs.device }}"
"""


def _run_with(tmp_path: Path, yaml_text: str, payload: dict[str, Any]) -> Store:
    store = Store(tmp_path / "dbv.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    root = tmp_path / "artifactsv"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(wf.id, wf.version, {"bug_id": "B-1", "title": "t", **payload})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    _assert_node_succeeded(store, run["id"])
    return store


def test_verify_device_swaps_in_that_machines_password(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """按设备名换密码：连 dut3 时用的必须是 dut3 那份，不是共享的那份。"""
    store = Store(tmp_path / "db5.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_WITH_DEVICE_CREDENTIALS, source="<test>")
    root = tmp_path / "artifacts5"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(
        wf.id,
        wf.version,
        {"bug_id": "B-1", "title": "t", "device": "dut3", "device_host": "192.0.2.23"},
    )
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        assert probe.seen
        assert probe.seen[0]["verify_host"] == "192.0.2.23"
        assert probe.seen[0]["verify_password"] == "pw-three"
        # login_shell 属于「这类设备怎么连」，不能因为换密码丢掉
        assert probe.seen[0]["verify_login_shell"] == "plain"
    finally:
        store.close()


def test_verify_device_picks_a_different_password_for_a_different_machine(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """同一份定义、换一台机器，密码跟着换——这正是旧实现做不到的。"""
    store = _run_with(
        tmp_path, YAML_WITH_DEVICE_CREDENTIALS, {"device": "dut1", "device_host": "192.0.2.21"}
    )
    try:
        assert probe.seen[0]["verify_host"] == "192.0.2.21"
        assert probe.seen[0]["verify_password"] == "pw-one"
    finally:
        store.close()


def test_verify_device_does_not_mutate_the_definition(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """按机器换凭据只发生在本次注入，不能改到 wf.targets 上。"""
    store = Store(tmp_path / "db6.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_WITH_DEVICE_CREDENTIALS, source="<test>")
    root = tmp_path / "artifacts6"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(
        wf.id,
        wf.version,
        {"bug_id": "B-1", "title": "t", "device": "dut3", "device_host": "192.0.2.23"},
    )
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        assert wf.targets["device_picos"].extra["password"] == "shared-fallback"
        assert wf.targets["device_picos"].host == "dut.example.internal"
    finally:
        store.close()


def test_unknown_verify_device_fails_instead_of_falling_back(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """配置了凭据表却没有这台机器时，必须报错而不是回落到共享密码。

    回落的后果就是本 ISSUE 描述的那个 bug：拿 A 机的密码连 B 机，报出来却是
    Permission denied，排查方向会被带到网络或部署命令上去。
    """
    store = Store(tmp_path / "db7.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(YAML_WITH_DEVICE_CREDENTIALS, source="<test>")
    root = tmp_path / "artifacts7"
    root.mkdir(exist_ok=True)
    eng = Engine(store, wf, root, sleep_fn=lambda _s: None)
    run = store.create_run(
        wf.id,
        wf.version,
        {"bug_id": "B-1", "title": "t", "device": "dut9", "device_host": "192.0.2.29"},
    )
    store.set_run_status(run["id"], RunStatus.RUNNING)
    try:
        eng.start(run["id"])
        nodes = store.list_node_runs(run["id"])
        assert nodes[-1]["status"] == NodeStatus.FAILED
        err = nodes[-1].get("error") or {}
        assert "dut9" in str(err.get("message", ""))
        assert probe.seen == []
    finally:
        store.close()


def test_without_device_credentials_the_shared_password_still_works(
    tmp_path: Path, probe: _RunnerProbe
) -> None:
    """没有配凭据表时保持原行为：单机型实验室只写一个 password 就够。"""
    store = _run_with(
        tmp_path, YAML_WITH_VERIFY_HOST, {"device": "dut3", "device_host": "192.0.2.23"}
    )
    try:
        assert probe.seen[0]["verify_host"] == "192.0.2.23"
        # YAML_WITH_VERIFY_HOST 里没有 password，也没有 device_credentials
        assert probe.seen[0]["verify_password"] is None
    finally:
        store.close()
