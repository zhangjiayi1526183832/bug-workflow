"""本地 target 覆盖机制的回归用例（ISSUE-TARGETS-OVERLAY-1）。

背景：`definitions/bug_fix.yaml` 要进公开仓库，targets 的 host/user 只能是
占位符；真实地址通过 `targets.local.yaml`（已 gitignore）在加载时合并进来。
这些用例锁住三件事：

1. 覆盖真的生效（否则部署时连的是占位符主机名，报错还看不出原因）；
2. 覆盖只能动 targets，且 key 必须已声明（否则改错了地方/拼错 key 会静默失效，
   表现为「配置写了却没作用」）；
3. 覆盖文件不存在时行为完全不变（不能因为没配就把工作流跑不起来）。
"""

from __future__ import annotations

import textwrap

import pytest

from bugfix.engine.loader import (
    DefinitionError,
    load_targets_overlay,
    load_workflow_def_text,
    merge_targets_overlay,
)
from bugfix.runtime import Runtime

BASE_YAML = textwrap.dedent(
    """
    id: overlay_demo
    version: 1
    nodes:
      only:
        type: noop
        next: null
    order: [only]
    targets:
      code_linux:
        kind: ssh
        host: build-host.example.internal
        user: dev
      device_picos:
        kind: ssh
        host: dut.example.internal
        user: admin
        extra:
          login_shell: plain
          keep_me: untouched
    """
)


def _wf(overlay: dict | None = None):
    return load_workflow_def_text(BASE_YAML, source="<demo>", overlay=overlay)


# ---------------------------------------------------------------- 纯函数


def test_overlay_replaces_host_but_keeps_other_fields() -> None:
    wf = _wf({"targets": {"code_linux": {"host": "192.0.2.16"}}})
    t = wf.targets["code_linux"]
    assert t.host == "192.0.2.16"
    # 覆盖文件没提的字段必须保留，否则「只写 host 两行」的用法就不成立
    assert t.kind == "ssh"
    assert t.user == "dev"


def test_overlay_merges_extra_instead_of_replacing_it() -> None:
    """只改 login_shell 时，extra 里其他键不能被丢掉。"""
    wf = _wf({"targets": {"device_picos": {"extra": {"login_shell": "none"}}}})
    extra = wf.targets["device_picos"].extra
    assert extra["login_shell"] == "none"
    assert extra["keep_me"] == "untouched"


def test_overlay_does_not_touch_unlisted_targets() -> None:
    wf = _wf({"targets": {"code_linux": {"host": "192.0.2.16"}}})
    assert wf.targets["device_picos"].host == "dut.example.internal"


def test_overlay_with_unknown_target_key_fails_loudly() -> None:
    """key 拼错必须报错：静默失效会让人以为配了、其实还在用占位符。"""
    with pytest.raises(DefinitionError) as ei:
        _wf({"targets": {"code_linx": {"host": "192.0.2.16"}}})
    msg = str(ei.value)
    assert "code_linx" in msg
    assert "code_linux" in msg  # 报错要列出可选项


def test_overlay_rejects_non_target_keys() -> None:
    """nodes/gates/loops 属于工作流逻辑，不因环境而变。"""
    with pytest.raises(DefinitionError) as ei:
        _wf({"nodes": {"only": {"capability": "other"}}})
    assert "nodes" in str(ei.value)


def test_overlay_with_non_mapping_target_patch_fails() -> None:
    with pytest.raises(DefinitionError):
        _wf({"targets": {"code_linux": "192.0.2.16"}})


def test_empty_overlay_leaves_definition_untouched() -> None:
    wf = _wf({})
    assert wf.targets["code_linux"].host == "build-host.example.internal"


def test_merge_returns_new_dict_and_does_not_mutate_input() -> None:
    import yaml

    raw = yaml.safe_load(BASE_YAML)
    before = raw["targets"]["code_linux"]["host"]
    merge_targets_overlay(raw, {"targets": {"code_linux": {"host": "x"}}}, where="t")
    assert raw["targets"]["code_linux"]["host"] == before


def test_load_targets_overlay_missing_file_is_empty(tmp_path) -> None:
    assert load_targets_overlay(tmp_path / "nope.yaml") == {}


def test_load_targets_overlay_rejects_broken_yaml(tmp_path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_text("targets: [unclosed\n", encoding="utf-8")
    with pytest.raises(DefinitionError):
        load_targets_overlay(p)


# ---------------------------------------------------------------- Runtime


def _runtime(tmp_path, defs_yaml: str = BASE_YAML) -> Runtime:
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "bug_fix.yaml").write_text(defs_yaml, encoding="utf-8")
    return Runtime(
        tmp_path / "t.sqlite3", defs, tmp_path / "artifacts", default_definition="overlay_demo"
    )


def test_runtime_picks_up_local_overlay(tmp_path) -> None:
    rt = _runtime(tmp_path)
    (tmp_path / "defs" / "targets.local.yaml").write_text(
        "targets:\n  code_linux:\n    host: 192.0.2.16\n", encoding="utf-8"
    )
    rt2 = Runtime(
        tmp_path / "t2.sqlite3",
        tmp_path / "defs",
        tmp_path / "artifacts",
        default_definition="overlay_demo",
    )
    assert rt2.get_definition().targets["code_linux"].host == "192.0.2.16"
    # 第一次没覆盖文件时是占位符，证明改动确实来自覆盖
    assert rt.get_definition().targets["code_linux"].host == "build-host.example.internal"


def test_runtime_skips_overlay_file_as_definition(tmp_path, caplog) -> None:
    """覆盖文件也在 definitions/ 下，不能被当成工作流定义加载。

    只断言 id 集合不够：加载失败会被 ``log.error`` 吞掉并 continue，于是
    「没跳过」和「跳过了」都能通过。真正的差别是每次都打一条「定义加载失败」
    的错误日志——那条日志会让人以为仓库里的定义坏了，所以必须一起锁住。
    """
    _runtime(tmp_path)
    (tmp_path / "defs" / "targets.local.yaml").write_text(
        "targets:\n  code_linux:\n    host: 192.0.2.16\n", encoding="utf-8"
    )
    with caplog.at_level("ERROR", logger="bugfix.runtime"):
        rt2 = Runtime(
            tmp_path / "t2.sqlite3",
            tmp_path / "defs",
            tmp_path / "artifacts",
            default_definition="overlay_demo",
        )
    ids = {w.id for w, _ in rt2._defs.values()}
    assert ids == {"overlay_demo"}
    assert not [r for r in caplog.records if "定义加载失败" in r.getMessage()]


def test_runtime_env_var_overlay_wins(tmp_path, monkeypatch) -> None:
    _runtime(tmp_path)
    env_file = tmp_path / "elsewhere.yaml"
    env_file.write_text("targets:\n  code_linux:\n    host: 198.51.100.9\n", encoding="utf-8")
    (tmp_path / "defs" / "targets.local.yaml").write_text(
        "targets:\n  code_linux:\n    host: 192.0.2.16\n", encoding="utf-8"
    )
    monkeypatch.setenv("BUGFIX_TARGETS_OVERLAY", str(env_file))
    rt = Runtime(
        tmp_path / "t2.sqlite3",
        tmp_path / "defs",
        tmp_path / "artifacts",
        default_definition="overlay_demo",
    )
    assert rt.get_definition().targets["code_linux"].host == "198.51.100.9"


def test_runtime_raises_on_broken_overlay(tmp_path) -> None:
    """配了却读不懂必须报错，不能静默回落到占位符。"""
    _runtime(tmp_path)
    (tmp_path / "defs" / "targets.local.yaml").write_text(
        "targets: [oops\n", encoding="utf-8"
    )
    with pytest.raises(Exception) as ei:
        Runtime(
            tmp_path / "t2.sqlite3",
            tmp_path / "defs",
            tmp_path / "artifacts",
            default_definition="overlay_demo",
        )
    assert "覆盖" in str(ei.value)


def test_runtime_without_overlay_behaves_as_before(tmp_path) -> None:
    rt = _runtime(tmp_path)
    assert rt.get_definition().targets["device_picos"].host == "dut.example.internal"
