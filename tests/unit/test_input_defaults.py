"""ISSUE-INPUT-DEFAULTS-1 的回归测试：schema 里的 default 必须真的生效。

问题背景：``schemas/bug_fix_input.json`` 给 ``deploy_method`` 声明了
``default``，但 ``Runtime.create_run`` 只做校验、从不补默认值。
``intake.normalize`` 倒是补了，却补在自己的节点输出里，而生产定义里没有任何
节点读那个输出 ⇒ ``{{ inputs.deploy_method }}`` 一直插值成 ``None``，
``deploy`` 节点带着 ``method=None`` 进场。

``regression_suite`` 的 ``default: "smoke"`` 已按产品决定删除（平台没有
「套件名 → 命令」的映射表，凭空填 ``smoke`` 只会让 ``test.run`` 把它当命令
下发、拿 exit 127，错因指向环境而不是配置）。这里改为断言它**保持缺失**。

这里锁三件事：
1. 缺失的键会被默认值补上，而且补进的是 ``run["bug_input"]``
   （``{{ inputs.* }}`` 读的那一份），不是某个节点的输出；
2. 调用方显式传了值就不覆盖，传了 ``None`` 也不覆盖；
3. 不修改调用方传进来的 dict。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.runtime import Runtime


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


def _scope(bug_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodes": {},
        "inputs": bug_input,
        "loop": {},
        "run": {},
        "config": {},
        "env": {},
    }


def test_defaults_land_in_bug_input(runtime: Runtime) -> None:
    """默认值必须落在 ``run["bug_input"]`` 里。

    这是本 issue 的核心：默认值只要没进 ``bug_input``，下游 ``{{ inputs.* }}``
    就永远拿不到它，而默认值明明写在 schema 里。
    """
    run = runtime.create_run({"bug_id": "22012", "title": "t"})
    bi = run["bug_input"]
    # 默认 pull：产物在编译机上，只有设备自己能拉到它（ISSUE-DEPLOY-PULL-1）
    assert bi["deploy_method"] == "pull"
    # 回归套件没有默认值：缺省必须保持缺失，由 test.run 报 MISSING_SUITE
    assert "regression_suite" not in bi


def test_defaults_are_visible_through_interpolation(runtime: Runtime) -> None:
    """补齐后的默认值必须能通过 ``{{ inputs.x }}`` 插值读到。

    只断言 ``bug_input`` 有值还不够——若插值层读的是另一份数据，默认值照样
    等于没配。这里直接跑生产的 ``deploy`` 节点参数。
    """
    from bugfix.engine.expr import interpolate

    wf = runtime.get_definition("bug_fix")
    run = runtime.create_run({"bug_id": "22012", "title": "t", "device": "dut2"})
    scope = _scope(run["bug_input"])

    deploy = wf.nodes["deploy"].params
    assert interpolate(deploy["method"], scope) == "pull"

    # 回归套件没默认值 ⇒ 没配就插值成 None，test.run 会据此报 MISSING_SUITE
    regression = wf.nodes["regression"].params
    assert interpolate(regression["suite"], scope) is None


def test_explicit_value_is_not_overwritten(runtime: Runtime) -> None:
    """调用方显式传了值，默认值不能覆盖它。"""
    run = runtime.create_run(
        {"bug_id": "22012", "title": "t", "deploy_method": "scp"}
    )
    assert run["bug_input"]["deploy_method"] == "scp"


def test_explicit_none_is_not_overwritten(runtime: Runtime) -> None:
    """显式传 ``None`` 也不算缺失。

    ``None`` 在本套定义里有明确语义（``resolve_path`` 用它表示「没配」）。
    若把调用方写的 ``None`` 悄悄换成默认值，等于替他做了一个他没做的决定。
    校验层随后会因为 enum 不含 ``None`` 而拒绝——这是调用方该收到的错误，
    不是我们该替他猜的。
    """
    from bugfix.runtime import InputValidationError

    with pytest.raises(InputValidationError):
        runtime.create_run(
            {"bug_id": "22012", "title": "t", "deploy_method": None}
        )


def test_callers_dict_is_not_mutated(runtime: Runtime) -> None:
    """补齐默认值必须返回新 dict，不能改调用方手里那份。"""
    original = {"bug_id": "22012", "title": "t"}
    runtime.create_run(original)
    assert "deploy_method" not in original


def test_no_schema_means_no_defaults(tmp_path: Path) -> None:
    """定义没有 ``inputs_schema`` 时不能凭空造默认值。"""
    from bugfix.contracts import WorkflowDef

    rt = Runtime(
        str(tmp_path / "rt2.db"),
        str(tmp_path / "empty_defs"),
        str(tmp_path / "artifacts"),
    )
    try:
        wf = WorkflowDef(
            id="x",
            version=1,
            nodes={},
            node_order=[],
            targets={},
            loops={},
            gates={},
            defaults={},
            agent_defaults={},
        )
        assert rt._apply_schema_defaults(wf, {"a": 1}) == {"a": 1}
    finally:
        rt.close()
