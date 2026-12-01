"""ISSUE-DEPLOY-DEST-1 的回归测试：部署落点要能用语义正确的字段表达。

## 问题是什么

``bugfix/capabilities/deploy.py`` 支持 6 种部署方式，其中 ``scp`` / ``usb`` /
``local`` / ``pull`` 都要 ``dest``（落点）。但 ``schemas/bug_fix_input.json``：

- ``deploy_method`` 的 ``enum`` 只有 ``["pull", "tftp", "scp", "manual"]``
  —— ``usb`` / ``local`` **根本进不来**：``create_run`` 校验会先拒掉。
- ``deploy_dest`` 的描述写死「``deploy_method=pull`` 时设备上的落地路径；
  pull 必填，tftp 可省略」——按字面，scp/usb/local 时人没有正确的字段可填，
  只能借用这个语义不符的字段，或者撞 ``MISSING_DEPLOY_PARAM``。

## 修法

1. ``enum`` 补上 ``usb`` / ``local``（能力早就支持，只是入口不放行）。
2. ``deploy_dest`` 改成「所有推送类方式都读它，含义随 method 变」，
   逐种方式写清它是什么。字段名不变 —— 改名的收益抵不上破坏既有调用方。
3. ``definitions/bug_fix.yaml`` 的 deploy 节点本来就把它接到 ``dest`` 上
   （``dest: "{{ inputs.deploy_dest }}"``），所以只要入口放行、语义讲清，
   四种方式就都能拿到落点。

## 这里锁什么

- schema 真的放行了 ``usb`` / ``local``（走 ``Runtime.create_run``，
  不是只读 JSON 文件 —— 校验器才是真正拒人的那一道）；
- ``deploy_dest`` 的描述覆盖了 scp/usb/local，不再只写 pull；
- 生产定义的 deploy 节点确实把 ``deploy_dest`` 接到 ``dest``；
- 落点真的缺席时，报错要**点名 dest**，而不是含糊地说「缺参数」。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities import deploy as deploy_cap
from bugfix.capabilities._exec import ExecResult
from bugfix.contracts import CapabilityContext
from bugfix.engine.loader import load_workflow_def
from bugfix.runtime import InputValidationError, Runtime

REPO = Path(__file__).resolve().parents[2]
SCHEMA = REPO / "schemas" / "bug_fix_input.json"


def _props() -> dict[str, Any]:
    return json.loads(SCHEMA.read_text(encoding="utf-8"))["properties"]


# ------------------------------------------------------------------ schema


@pytest.mark.parametrize("method", ["usb", "local"])
def test_schema_enum_admits_push_methods_the_capability_supports(method: str) -> None:
    """``usb`` / ``local`` 必须在 enum 里。

    能力层早就支持这两种（``_build_command`` 里有分支），但入口不放行等于
    这个分支永远走不到 —— 「实现了但不可达」是比「没实现」更难发现的形态：
    看代码觉得支持，一跑就报输入非法。
    """
    enum = _props()["deploy_method"]["enum"]
    assert method in enum, f"{method} 不在 deploy_method 枚举里：{enum}"
    # 能力层的支持集合必须被枚举完整覆盖（反过来不要求：manual 不产生命令）
    missing = set(deploy_cap._METHODS) - set(enum)
    assert not missing, f"能力支持但入口不放行的部署方式：{sorted(missing)}"


def test_deploy_dest_documents_every_method_that_needs_it() -> None:
    """``deploy_dest`` 的说明必须覆盖所有需要落点的方式。

    之前只写「pull 时设备上的落地路径」，于是 scp/usb/local 的使用者只能猜。
    这里按方法名逐个查描述，少一个就红。
    """
    desc = _props()["deploy_dest"]["description"]
    for method in ("pull", "scp", "usb", "local"):
        assert method in desc, f"deploy_dest 的说明没提到 {method}：{desc}"
    # tftp 可省略这事仍要说，否则会被当成「必须填」
    assert "tftp" in desc, desc


@pytest.mark.parametrize(
    "method", ["pull", "tftp", "scp", "usb", "local", "manual"]
)
def test_create_run_accepts_every_supported_method(tmp_path: Path, method: str) -> None:
    """走真正的校验入口，逐个确认放行。

    只读 JSON 文件不算数：拦人的是 ``Runtime._validate_input``。
    """
    rt = Runtime(
        str(tmp_path / "rt.db"),
        str(REPO / "definitions"),
        str(tmp_path / "artifacts"),
        targets_overlay={},
    )
    try:
        run = rt.create_run(
            {"bug_id": "22012", "title": "t", "deploy_method": method}
        )
        assert run["bug_input"]["deploy_method"] == method
    finally:
        rt.close()


def test_create_run_still_rejects_an_unknown_method(tmp_path: Path) -> None:
    """放行 usb/local 不能变成「什么都放行」。

    枚举的价值就在这里：写错一个字（``scp+``）应当在建 run 时就被拒绝，
    而不是跑到 deploy 节点才报 UNSUPPORTED_METHOD。
    """
    rt = Runtime(
        str(tmp_path / "rt.db"),
        str(REPO / "definitions"),
        str(tmp_path / "artifacts"),
        targets_overlay={},
    )
    try:
        with pytest.raises(InputValidationError) as ei:
            rt.create_run(
                {"bug_id": "22012", "title": "t", "deploy_method": "tftp2"}
            )
        assert "deploy_method" in str(ei.value), str(ei.value)
    finally:
        rt.close()


# ------------------------------------------------------------- 生产定义


def test_production_deploy_node_wires_dest_from_deploy_dest() -> None:
    """生产定义必须把 ``inputs.deploy_dest`` 接到 ``dest``。

    这条断的是「接线」而不是「字段存在」：字段在 schema 里、定义里不接，
    能力收到的 ``dest`` 就是 None，最后还是 MISSING_DEPLOY_PARAM。
    """
    wf, _text = load_workflow_def(REPO / "definitions" / "bug_fix.yaml")
    params = wf.node("deploy").params
    assert params.get("dest") == "{{ inputs.deploy_dest }}", params.get("dest")
    # method 与 dest 必须来自同一份输入，否则「说什么方式」和「落到哪」会脱节
    assert params.get("method") == "{{ inputs.deploy_method }}"


# --------------------------------------------------------------- 能力层


class _Runner:
    """记录收到的命令；``verify`` 那条命令返回带版本号的输出，其余空成功。"""

    def __init__(self, *, version: str = "9.8.7") -> None:
        self.calls: list[str] = []
        self._version = version

    def run(self, command: str, **kw: Any) -> ExecResult:
        self.calls.append(command)
        # 回读版本那条命令只有设备/CLI 能回答；给个含期望版本的输出，
        # 免得用例被 VERSION_MISMATCH 挡在半路（那不是本用例要验的事）。
        out = "Software Version : " + self._version if "show version" in command else ""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=out,
            stderr="",
            duration_ms=1,
            timed_out=False,
            truncated=False,
            target_key="t",
        )


def _ctx(tmp_path: Path) -> CapabilityContext:
    root = tmp_path / "arts"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id="r",
        node_run_id="nr",
        node_key="deploy",
        iteration=0,
        attempt=0,
        idempotency_key="i",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context={},
    )


@pytest.mark.parametrize("method", ["usb", "local"])
def test_push_methods_build_a_command_with_the_given_dest(
    tmp_path: Path, method: str
) -> None:
    """usb/local 真的产出 ``cp -f <source> <dest>``，落点就是给的那个。"""
    runner = _Runner()
    result = deploy_cap.DeployRunCapability().run(
        _ctx(tmp_path),
        {
            "device": "sw1",
            "method": method,
            "source": "/build/picos.bin",
            "dest": "/target/picos.bin",
            "verify_cmd": "show version",
            "expect_version": "9.8.7",
            "__runner__": runner,
        },
    )
    assert any("cp -f /build/picos.bin /target/picos.bin" in c for c in runner.calls), (
        runner.calls
    )
    # 部署命令本身必须成功（VERSION_MISMATCH / 通道问题都不是本用例要验的）
    assert result.ok, (result.error and result.error.message) or result.summary
    assert result.outputs["status"] == "success"
    # deployed_version 存的是回读的整段文本（报告要照原文引用），不是剥出来的版本号
    assert "9.8.7" in result.outputs["deployed_version"], result.outputs[
        "deployed_version"
    ]


def test_missing_dest_names_the_field_instead_of_a_vague_message(
    tmp_path: Path,
) -> None:
    """落点缺席时错误信息必须点名 ``dest``。

    含糊的「缺参数」会让人去翻 schema 猜是哪个参数；这条要求错误本身
    能直接指向要补的字段。
    """
    result = deploy_cap.DeployRunCapability().run(
        _ctx(tmp_path),
        {
            "device": "sw1",
            "method": "local",
            "source": "/build/picos.bin",
            "__runner__": _Runner(),
        },
    )
    assert not result.ok
    assert result.error is not None
    assert result.error.code == "MISSING_DEPLOY_PARAM"
    assert "dest" in result.error.message, result.error.message
