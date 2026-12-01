"""``resolve_device`` 节点（设备地址查库）的回归用例。

为什么单独一个文件而不是塞进 ``test_e2e.py``：那个文件被测对象是「13 个业务
节点跑完全程」，而这里要钉的是**一个节点在四种输入组合下的处置**——跳过还是
失败、跳过算不算错、查不到设备时报什么码。把它混进 e2e 会让两类断言互相牵制
（e2e 的 FakeShell 路由表要覆盖全部节点，而这里只需要让 resolve_device 之外
的节点别挡路）。

被测对象仍是**生产定义**（``definitions/bug_fix.yaml``）与**真实能力**
（``inventory.get``）。被替换的只有 shell 执行通道，原因同 ``test_e2e.py``：
本机 ``bash -lc`` 的 argv 路径会把多语句脚本的变量展开掉（见
``ISSUE-EXEC-ARGV-1``），跑真 shell 会得到与生产无关的假结果。

四条用例对应设计上的四种输入：

* 给了 device + topology → 真查库，``mgmt_ip`` 进 ``outputs``，可被下游插值取到；
* 只给 device → **跳过**（不是失败：这次本来就没打算用资产库）；
* 都没给 → 同样跳过；
* device 名写错 → **失败且不可重试**（``DEVICE_NOT_FOUND``），不能当「跳过」放过去。

最后一条是重点：如果把「查不到这台设备」也按跳过处理，工作流会带着一个空地址
继续往下跑到 deploy，那时候的报错（连不上 / 刷错机器）离根因已经很远了。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import bugfix.capabilities  # noqa: F401  —— 导入即注册全部能力（否则 RegistryError）
import bugfix.capabilities._exec as exec_mod
from bugfix.capabilities._exec import ExecResult
from bugfix.runtime import Runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFINITIONS_DIR = REPO_ROOT / "definitions"

#: 拓扑里只有 dut1 / dut2，用来验证「查得到」与「查不到」两侧。
TOPOLOGY = """\
name: resolve-unit
devices:
  - name: dut1
    arch: arm
    model: S3410L-48TF
    mgmt_ip: 192.0.2.21
  - name: dut2
    arch: arm
    model: S3410-48TS-P
    mgmt_ip: 192.0.2.22
links: []
"""

#: 能让 workflow 跑到 resolve_device 之后并停在 analyze 的最小输入。
BASE_INPUT: dict[str, Any] = {
    "bug_id": "B-RESOLVE-1",
    "title": "设备地址解析",
    "repo": "/repo/demo",
    "base_ref": "HEAD",
}


class _QuietShell:
    """只满足 git.prepare_workspace，其余一律返回成功空输出。

    resolve_device 本身不执行任何命令（它读文件），所以这个假通道只需要让
    前一个节点 ``prepare_repo`` 跑过去。只要不匹配成 UNMATCHED 就算合格——
    本文件不关心 build/deploy 的行为（run 会停在 analyze，走不到那里）。
    """

    def __init__(self, target: Any = None, default_timeout: int = 1800) -> None:
        self.target = target
        self.default_timeout = default_timeout

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        check_ssh: bool = True,
    ) -> ExecResult:
        if "^{commit}" in command:
            return _res(command, stdout="b" * 40 + "\n")
        if "test -d" in command:
            return _res(command, stdout="no\n")
        return _res(command)


def _res(command: str, *, exit_code: int = 0, stdout: str = "", stderr: str = "") -> ExecResult:
    return ExecResult(
        command=command,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=1,
    )


@pytest.fixture
def shell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exec_mod, "ShellRunner", _QuietShell)


def _topology_file(tmp_path: Path) -> Path:
    path = tmp_path / "topo.yaml"
    path.write_text(TOPOLOGY, encoding="utf-8")
    return path


def _start(tmp_path: Path, extra: dict[str, Any]) -> tuple[Runtime, dict[str, Any]]:
    """建 run 并推进到第一次停下（正常是 WAITING_FOR_AGENT / analyze）。"""
    rt = Runtime(
        tmp_path / "bugfix.sqlite3", DEFINITIONS_DIR, tmp_path / "artifacts",
        targets_overlay={},
    )
    run_id = rt.create_run({**BASE_INPUT, **extra})["id"]
    rt.start_run(run_id)
    return rt, rt.get_run(run_id)


def _resolve_run(detail: dict[str, Any]) -> dict[str, Any]:
    rows = [r for r in detail["node_runs"] if r["node_key"] == "resolve_device"]
    assert rows, f"没有 resolve_device 的 node_run：{[r['node_key'] for r in detail['node_runs']]}"
    return rows[-1]


def test_device_and_topology_resolve_to_mgmt_ip(tmp_path: Path, shell: None) -> None:
    """两个输入都给 → 真查库，地址进 outputs，下游能插值取到。"""
    topo = _topology_file(tmp_path)
    rt, detail = _start(tmp_path, {"device": "dut2", "topology": str(topo)})
    try:
        nr = _resolve_run(detail)
        assert nr["status"] == "SUCCEEDED", nr.get("error")
        out = nr["output"] or {}
        # 顶层稳定字段：下游写 {{ nodes.resolve_device.output.mgmt_ip }} 靠它
        assert out["mgmt_ip"] == "192.0.2.22", out
        assert out["name"] == "dut2", out
        assert out["arch"] == "arm", out
        assert out["model"] == "S3410-48TS-P", out
        assert out["found"] is True, out
        # 全量设备对象仍在，便于人工核对
        assert out["device"]["mgmt_ip"] == "192.0.2.22"
    finally:
        rt.close()


def test_device_without_topology_is_skipped_not_failed(tmp_path: Path, shell: None) -> None:
    """只给 device 不给 topology → 跳过。

    这条锁的是 ``when`` 的第二个条件。少了它，节点会去查一个不存在的拓扑路径
    并报 ``BAD_PARAMS``——那是把「这次没打算用资产库」误报成「拓扑缺失」，
    处置动作完全不同（继续跑 vs 停下来补文件）。
    """
    rt, detail = _start(tmp_path, {"device": "dut2"})
    try:
        nr = _resolve_run(detail)
        assert nr["status"] == "SKIPPED", (
            f"只给 device 时应当跳过，实际 {nr['status']}（error={nr.get('error')}）"
        )
        assert (nr.get("output") or {}).get("mgmt_ip") is None
        # run 本身不受影响，照常推进到 analyze
        assert detail["status"] == "WAITING_FOR_AGENT", detail["status"]
        assert detail["current_node"] == "analyze", detail["current_node"]
    finally:
        rt.close()


def test_no_device_no_topology_is_skipped(tmp_path: Path, shell: None) -> None:
    """两个都不给 → 跳过（老的 device_host 手填路径继续可用）。"""
    rt, detail = _start(tmp_path, {})
    try:
        nr = _resolve_run(detail)
        assert nr["status"] == "SKIPPED", nr.get("error")
        assert detail["status"] == "WAITING_FOR_AGENT", detail["status"]
    finally:
        rt.close()


def test_unknown_device_fails_loudly_and_does_not_advance(tmp_path: Path, shell: None) -> None:
    """device 名写错 → 失败且不可重试，run 停在人工处置。

    不能当跳过：带着空地址往下跑到 deploy，报错会变成「连不上」或「刷错机器」，
    离根因（名字拼错）已经很远。
    """
    topo = _topology_file(tmp_path)
    rt, detail = _start(tmp_path, {"device": "dut9", "topology": str(topo)})
    try:
        nr = _resolve_run(detail)
        assert nr["status"] == "FAILED", nr["status"]
        err = nr.get("error") or {}
        assert err.get("code") == "DEVICE_NOT_FOUND", err
        assert "dut9" in err.get("message", ""), err
        assert err.get("retryable") is False, err
        # 失败的节点不能把 run 推到下一个节点
        assert detail["current_node"] == "resolve_device", detail["current_node"]
        assert detail["status"] == "WAITING_FOR_HUMAN", detail["status"]
    finally:
        rt.close()


def test_verify_env_carries_resolved_address(tmp_path: Path, shell: None) -> None:
    """verify_fix / regression 的 env 用解析出的地址，而不是人手填的。

    这两个节点在控制机跑，由测试脚本自己连设备，所以地址只以环境变量形式出现。
    """
    from bugfix.engine.expr import interpolate
    from bugfix.engine.loader import load_workflow_def

    loaded = load_workflow_def(DEFINITIONS_DIR / "bug_fix.yaml")
    wf = loaded[0]
    scope = {
        "nodes": {"resolve_device": {"output": {"mgmt_ip": "192.0.2.22"}}},
        "inputs": {"bug_id": "1", "title": "t", "device": "dut2"},
        "run": {"id": "r"},
        "config": {},
    }
    for key in ("verify_fix", "regression"):
        env = interpolate(wf.nodes[key].params["env"], scope)
        assert env == {
            "BUGFIX_DEVICE": "dut2",
            "BUGFIX_DEVICE_HOST": "192.0.2.22",
        }, (key, env)

    # resolve_device 被跳过时两项都是 None，test.run 会把它们丢掉，
    # 因此不会在设备端看到字符串 "None"。
    empty_scope = {**scope, "nodes": {}, "inputs": {"bug_id": "1", "title": "t"}}
    env = interpolate(wf.nodes["verify_fix"].params["env"], empty_scope)
    assert env == {"BUGFIX_DEVICE": None, "BUGFIX_DEVICE_HOST": None}, env
