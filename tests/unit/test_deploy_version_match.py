"""部署后版本比对：必须是「跑的那个镜像」对，不是「输出里出现过这个串」。

缺陷来源（ISSUE-DEPLOY-EXPECT-VERSION-1）：
  ``deploy.run`` 原来用 ``expect not in verify_output`` 判版本。设备打的是整段
  文本，里面除 ``Software Version`` 之外还有镜像文件名、上次启动的版本、升级
  日志路径等等。于是「期望值出现在输出的某个角落」就判部署成功——刷错平台的包
  （EC1 vs EC2）完全能过，因为包里那个是对的、跑的却是不对的。

修法：先按 ``Software Version :`` 标签取**权威版本串**，再按段比较。只匹配到
前缀时照常成功但把程度记进证据（人常常只知道 ``9.8.7``），匹配不到才是失败。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities.deploy import (
    DeployRunCapability,
    _version_candidates,
    _version_match,
)
from bugfix.contracts import CapabilityContext
from bugfix.capabilities._exec import ExecResult

deploy_cap = DeployRunCapability()

#: 设备真的在跑 EC2 的包，但输出里另一行提到了 EC1 的镜像文件名。
#:
#: 这个形状不是我编的：PicOS 的 ``show version`` 会同时打 ``Software Version``
#: 与装载的镜像名，而镜像名里恰恰带着平台码。
RAN_EC2_MENTIONS_EC1 = (
    "Software Version : 9.8.7-fixbug-18897-EC2/bdc7bfe9b1\n"
    "Software Image   : /data/PicOS-9.8.7-fixbug-18897-EC1-bdc7bfe9b1.bin\n"
)


class _VerifyRunner:
    """只回答 verify 命令；其余命令空成功。"""

    def __init__(self, version_output: str) -> None:
        self.calls: list[str] = []
        self._out = version_output

    def run(self, command: str, **kw):  # noqa: ANN001, ANN003, ANN201
        self.calls.append(command)
        out = self._out if "show version" in command else ""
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


def _ctx(tmp_path) -> CapabilityContext:  # noqa: ANN001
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


def _run(tmp_path, version_output: str, expect: str):  # noqa: ANN001, ANN202
    runner = _VerifyRunner(version_output)
    return deploy_cap.run(
        _ctx(tmp_path),
        {
            "device": "dut3",
            "method": "local",
            "source": "/build/picos.bin",
            "dest": "/target/picos.bin",
            "verify_cmd": "show version",
            "expect_version": expect,
            "__runner__": runner,
        },
    )


# ---------------------------------------------------------------- 纯函数先锁死


def test_candidates_prefer_the_labelled_version_over_other_lines() -> None:
    """有 ``Software Version`` 标签时只认它，不去输出别处捡数字。"""
    assert _version_candidates(RAN_EC2_MENTIONS_EC1) == [
        "9.8.7-fixbug-18897-EC2/bdc7bfe9b1"
    ]


def test_candidates_fall_back_to_version_tokens_without_a_label() -> None:
    """没有标签时退到版本形状的串（有些平台首行是 ``PicOS 4.6.1 build ...``）。"""
    assert _version_candidates("PicOS 4.6.1 build 20260101") == ["4.6.1"]


def test_candidates_are_empty_for_output_without_any_version() -> None:
    assert _version_candidates("Login incorrect\n") == []


@pytest.mark.parametrize(
    "expect,candidate,kind",
    [
        # 整串对上
        ("9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "exact"),
        # 只写版本号前缀：匹配，但产品码/commit 没核到
        ("9.8.7", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "prefix"),
        ("9.8.7-fixbug", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "prefix"),
        # 平台码写全了就必须对：EC1 不匹配 EC2
        ("9.8.7-fixbug-18897-EC1", "9.8.7-fixbug-18897-EC2/bdc7bfe9b1", ""),
        # 只写 commit 也算核到了（它在串中间，不是开头）
        ("bdc7bfe9b1", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "contained"),
        # 大小写不敏感（产品码大小写在各平台不一致）
        ("9.8.7-FIXBUG-18897-ec1", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "prefix"),
        ("9.8.7-FIXBUG-18897-ec1/bdc7bfe9b1", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "exact"),
        # 短串不能靠字符边界蒙过去：8.7 不能「包含」进 9.8.7
        ("9.8", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", "prefix"),
        ("8.7", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", ""),
        # 只有 commit 形状的串才允许包含匹配，普通数字串不行
        ("18897", "9.8.7-fixbug-18897-EC1/bdc7bfe9b1", ""),
    ],
)
def test_match_kinds(expect: str, candidate: str, kind: str) -> None:
    assert _version_match(expect, candidate) == kind


# ------------------------------------------------------- 端到端：这才是缺陷本体


def test_image_name_in_the_output_does_not_prove_the_running_version(tmp_path) -> None:  # noqa: ANN001
    """输出里出现 EC1 不等于设备在跑 EC1 —— 旧的子串判定会放行，所以这里是失败。"""
    result = _run(tmp_path, RAN_EC2_MENTIONS_EC1, "9.8.7-fixbug-18897-EC1")

    assert not result.ok, "跑的是 EC2，期望 EC1，不能判成功"
    assert result.error.code == "VERSION_MISMATCH"
    # 错误信息要把「实际读到什么」说清楚，不能只说「不含期望值」
    assert "9.8.7-fixbug-18897-EC2" in result.error.message
    assert result.error.details["version_candidates"] == [
        "9.8.7-fixbug-18897-EC2/bdc7bfe9b1"
    ]


def test_exact_version_passes(tmp_path) -> None:  # noqa: ANN001
    output = "Software Version : 9.8.7-fixbug-18897-EC1/bdc7bfe9b1\n"
    result = _run(tmp_path, output, "9.8.7-fixbug-18897-EC1/bdc7bfe9b1")

    assert result.ok, (result.error and result.error.message) or result.summary
    assert result.outputs["version_match"] == "exact"
    assert result.outputs["version_value"] == "9.8.7-fixbug-18897-EC1/bdc7bfe9b1"


def test_the_version_field_is_not_named_like_a_secret() -> None:
    """版本串的字段名不能含 `token`——它会在 API 层被抹成 `***`。

    2026-12-01 真机踩到的：`deploy` 的 outputs 里字段原本叫 `version_token`，
    而 `redact.py` 的 `SENSITIVE_KEY_PATTERN` 是按**键名**判敏感的（含 `token`
    就抹）。结果是「部署明明成功、版本也对上了」，但 `GET /api/runs/{id}`
    返回的 `version_token` 是 `***` —— 恰恰是排查版本不符时最该读的字段。

    修法是改字段名，不是放宽脱敏规则：放宽 `token` 会让真正的
    `claim_token` / `access_token` 一起漏出来。
    """
    from bugfix.engine.redact import is_sensitive_key

    assert is_sensitive_key("version_value") is False
    # 这条不是在夸旧名字好，而是钉住「为什么当初会被抹」这个前提；
    # 哪天匹配规则变了，这里会红，提醒重新评估改名是否还必要。
    assert is_sensitive_key("version_token") is True


def test_prefix_only_match_passes_but_says_so(tmp_path) -> None:  # noqa: ANN001
    """只写 ``9.8.7`` 时仍算部署成功（人常常只知道版本号），但不能装作全核过。"""
    output = "Software Version : 9.8.7-fixbug-18897-EC2/bdc7bfe9b1\n"
    result = _run(tmp_path, output, "9.8.7")

    assert result.ok
    assert result.outputs["version_match"] == "prefix"
    # 产品码不在期望值里，摘要必须点明
    assert "只匹配到 prefix" in result.summary, result.summary


def test_no_version_in_output_is_a_mismatch_not_a_pass(tmp_path) -> None:  # noqa: ANN001
    result = _run(tmp_path, "Login incorrect\n", "9.8.7")

    assert not result.ok
    assert result.error.code == "VERSION_MISMATCH"
    assert "没读到任何版本串" in result.error.message


def test_expectation_is_still_optional(tmp_path) -> None:  # noqa: ANN001
    """不给 expect_version 时不做版本判定（兼容手动部署场景）。"""
    result = _run(tmp_path, "Software Version : 9.8.7-x\n", "")

    assert result.ok
    assert result.outputs["version_match"] == ""
