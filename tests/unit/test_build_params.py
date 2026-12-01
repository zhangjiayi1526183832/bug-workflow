"""``build.params``：编译参数必须查表得到，不能猜。

为什么这些用例必须存在：

1. **平台名写错不会在 create_run 被挡下。** `schemas/bug_fix_input.json` 的
   `build_command` 是自由字符串，没有 enum。给 S5860 写 `./build.sh s3410`
   会被接受，然后编几小时、编出一个能刷但跑在错误硬件上的包。这个能力存在的
   唯一理由就是把这个「可查而不可猜」的事变成一次查询。
2. **查询失败必须停下来。** 如果 skill 没装就回落成默认平台名，等于把
   「配置缺失」伪装成「查过了」——那比不查更糟，因为调用方看不出区别。
3. **回答要能被工作流直接用。** `build_command` / `build_artifact_globs`
   必须是可以原样写进 `bug_input` 的值，不是给人读的一段话。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bugfix.capabilities.buildparams import BuildParamsCapability, _find_script
from bugfix.contracts import CapabilityContext

# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


class _Ctx(CapabilityContext):
    pass


def _ctx(tmp_path: Path) -> _Ctx:
    return _Ctx(
        run_id="run1",
        node_run_id="nr1",
        node_key="build_params",
        iteration=0,
        attempt=0,
        idempotency_key="k",
        artifact_dir=tmp_path,
        workdir=None,
        log=lambda level, message: None,
        context={},
    )


def _run(tmp_path: Path, **params: Any):
    return BuildParamsCapability().run(_ctx(tmp_path), params)


pytestmark = pytest.mark.skipif(
    _find_script()[0] is None,
    reason="picos-build-params skill 未安装，查表用例无从验证",
)


# --------------------------------------------------------------------------
# 正常查询：真实 skill 表
# --------------------------------------------------------------------------


def test_model_name_resolves_to_a_usable_build_command(tmp_path: Path) -> None:
    """型号 → 平台 → build_command，三者都要对得上。"""
    result = _run(tmp_path, model="S5860-48XMG-U")

    assert result.ok, result.error
    out = result.outputs
    assert out["resolved"] is True
    assert out["platform"] == "s5860"
    # 这个字段要能原样填进 bug_input.build_command
    assert out["build_command"] == "./build.sh s5860"
    assert out["build_artifact_globs"] == ["build/*.bin"]


def test_platform_name_is_accepted_directly(tmp_path: Path) -> None:
    """已经知道平台名时也能查，结果与用型号查一致。"""
    by_model = _run(tmp_path, model="S5860-48XMG-U")
    by_platform = _run(tmp_path, platform="s5860")

    assert by_model.ok and by_platform.ok
    assert by_model.outputs["platform"] == by_platform.outputs["platform"]
    assert by_model.outputs["build_command"] == by_platform.outputs["build_command"]


def test_derived_values_are_exposed_for_the_caller(tmp_path: Path) -> None:
    """架构、产物名这些派生值要一起给出——刷机时要用来判断包对不对。"""
    result = _run(tmp_path, model="S5860-48XMG-U")

    assert result.ok
    build_sh = result.outputs["build_sh"]
    assert build_sh["arch"] == "arm"
    assert build_sh["cross_compile"] == "arm-linux-gnueabi-"
    assert result.outputs["run_sh"]["image"] == "picos-build:debian-bookworm-arm"
    assert "S5860" in result.outputs["artifact"]


def test_arm_and_x86_are_told_apart(tmp_path: Path) -> None:
    """同一个能力必须能区分架构：编错架构的包刷上去等于变砖。"""
    arm = _run(tmp_path, platform="s5860")
    x86 = _run(tmp_path, platform="x86h")

    assert arm.ok and x86.ok
    assert arm.outputs["build_sh"]["arch"] == "arm"
    assert x86.outputs["build_sh"]["arch"] == "x86"
    assert arm.outputs["run_sh"]["image"] != x86.outputs["run_sh"]["image"]


# --------------------------------------------------------------------------
# 查不到：必须说清楚，不能瞎给一个
# --------------------------------------------------------------------------


#: 一个**不可能**出现在 skill 表里的型号。
#:
#: 不要拿「真实但暂未收录」的型号做这个断言 —— 第一版用的是
#: `S3410L-48TF`，后来 skill 更新收录了它，用例就红了。那种失败不是代码坏了，
#: 是夹具依赖了别人数据里的一个偶然空缺，修起来还不知道该怪谁。
#: 用一个明显虚构的名字，语义就只与「查不到时怎么办」有关。
_ABSENT_MODEL = "ZZZ-9999-XYZ"


def test_unknown_model_fails_with_reason_not_a_guess(tmp_path: Path) -> None:
    """查不到时判失败，并带上原因与下一步建议。

    为什么是失败而不是「成功但没答案」：这个节点存在的意义就是产出
    build_command，交不出来就是没完成。若返回 ok=True，下游 build 节点只会
    报「缺少 build_command」，人就会去查 build 能力而不是改输入。
    """
    result = _run(tmp_path, model=_ABSENT_MODEL)

    assert not result.ok
    assert result.error.code == "PLATFORM_NOT_FOUND"
    # 重试不会让表里长出这个型号
    assert result.error.retryable is False
    details = result.error.details
    assert details["reason"], "必须说明为什么查不到"
    assert details["hint"], "必须给出下一步怎么做"


def test_missing_token_is_rejected_before_running_anything(tmp_path: Path) -> None:
    """没给型号/平台名就直接拒，不要拿空串去查。"""
    result = _run(tmp_path)

    assert not result.ok
    assert result.error.code == "MISSING_PARAM"


def test_missing_skill_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """skill 没装时必须报失败，不能回落成默认值。"""
    monkeypatch.setenv("BUGFIX_SKILLS_DIR", str(tmp_path / "nowhere"))
    monkeypatch.setattr(
        "bugfix.capabilities.buildparams._skill_candidates",
        lambda: [tmp_path / "nowhere" / "picos-build-params"],
    )

    result = _run(tmp_path, model="S5860-48XMG-U")

    assert not result.ok
    assert result.error.code == "SKILL_NOT_FOUND"
    # 错误信息要能指导人去装 skill，而不是只说「找不到」
    assert "BUGFIX_SKILLS_DIR" in result.error.message


# --------------------------------------------------------------------------
# 接入工作流的那一步：字段形状要对
# --------------------------------------------------------------------------


def test_output_keys_match_the_bug_input_field_names(tmp_path: Path) -> None:
    """输出的键名必须与 schemas/bug_fix_input.json 的字段同名，才能直接拼进去。"""
    result = _run(tmp_path, model="S5860-48XMG-U")

    assert result.ok
    out = result.outputs
    # build_command / build_artifact_globs 都是 bug_input 的真实字段名
    assert "build_command" in out
    assert "build_artifact_globs" in out

    import json

    schema = json.loads(
        (Path(__file__).resolve().parents[2] / "schemas" / "bug_fix_input.json")
        .read_text(encoding="utf-8")
    )
    props = schema["properties"]
    assert "build_command" in props
    assert "build_artifact_globs" in props


def test_platform_wins_when_both_are_given(tmp_path: Path) -> None:
    """两者同时给时用 platform。

    平台名是直接对着 build.sh 的那个维度，型号还要再映射一层。用户显式写了
    平台名，就没有理由绕回型号去猜 —— 猜错的表现是「我明明指定了 s5860，
    它却按型号编了别的」。
    """
    result = _run(tmp_path, platform="x86h", model="S5860-48XMG-U")

    assert result.ok
    assert result.outputs["platform"] == "x86h"
    assert result.outputs["build_command"] == "./build.sh x86h"


def test_build_resolved_carries_exactly_what_input_from_writes_back(
    tmp_path: Path,
) -> None:
    """`build_resolved` 只有两个键，正好是写回 inputs 的那两项。

    写回是把整份 dict 覆盖进 bug_input。如果这里混进了 `raw`（整张平台表）
    或 `run_sh`/`build_sh`（派生值），后面每个节点的 scope 都会背着几百行
    没人读的数据，`{{ inputs }}` 的快照也再难核对。
    """
    result = _run(tmp_path, model="S5860-48XMG-U")

    assert result.ok
    writeback = result.outputs["build_resolved"]
    assert set(writeback) == {"build_command", "build_artifact_globs"}
    # 必须与顶层同名键一致，否则写回后 inputs 里的值会与节点输出对不上
    assert writeback["build_command"] == result.outputs["build_command"]
    assert (
        writeback["build_artifact_globs"] == result.outputs["build_artifact_globs"]
    )
    # 大块派生值不能进写回
    assert "raw" not in writeback
    assert "run_sh" not in writeback
    assert "build_sh" not in writeback
