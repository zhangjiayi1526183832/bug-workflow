"""节点中文名（``title``）从定义一路走到 MCP / HTTP 的链路。

为什么要有这一层断言
--------------------
中文名只是「给人看」的字段，丢了不影响执行——所以任何一处接漏都**不会报错**，
只会让界面又退回英文键名，而且只有真去看界面才能发现。这类「静默降级」必须
用用例把每一段都钉住。

另外两条硬要求：
  * 定义里没写 ``title`` 的节点必须回落成键名，不能显示 ``undefined``；
  * 名字走读路径（``run["node_titles"]``）而不是落库，改定义后老 run 也要立刻生效。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import create_app
from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult
from bugfix.engine.loader import DefinitionError, load_workflow_def, load_workflow_def_text
from bugfix.mcp import tools
from bugfix.runtime import Runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_YAML = REPO_ROOT / "definitions" / "bug_fix.yaml"

#: 生产定义里 18 个节点的中文名。写死是故意的：这是给用户看的文案，
#: 改动应该是显式决定，不该被「跟着实现一起改」的断言放过。
EXPECTED_TITLES = {
    "intake": "接收 Bug 信息",
    "resolve_device": "解析验证设备",
    "prepare_repo": "准备代码工作区",
    "analyze": "分析根因",
    "reproduce": "上机复现",
    "plan_fix": "制定修复方案",
    "apply_fix": "应用代码修改",
    "collect_diff": "收集代码差异",
    "build_params": "查询编译参数",
    "build": "编译镜像",
    "deploy": "部署到设备",
    "capture_initial_config": "抓初始配置",
    "verify_fix": "验证修复",
    "regression": "回归测试",
    "commit": "本地提交",
    "report": "生成过程报告",
    "summary": "生成修复总结",
    "handoff": "交付与收尾",
}

#: 别用 str.format 拼 YAML：``{kind: local}`` 会被当占位符。
MINI_YAML = """
id: titles_demo
version: 1
targets:
  local: {kind: local}
nodes:
  first:
    type: capability
    capability: t.echo
    title: "第一个节点"
    params:
      v: "{{ inputs.v }}"
  second:
    type: capability
    capability: t.echo
    title: "第二个节点"
  untitled:
    type: capability
    capability: t.echo
order: [first, second, untitled]
"""


class _Echo:
    """最小能力：把 params 原样回显，够节点跑成功就行。"""

    name = "t.echo"

    def run(self, ctx: Any, params: dict[str, Any]) -> CapabilityResult:
        return CapabilityResult(ok=True, summary="echo", outputs={"echoed": params.get("v")})


# ------------------------------------------------------------------ 生产定义


def _production_wf():
    return load_workflow_def(PRODUCTION_YAML)[0]


def test_every_production_node_has_a_chinese_title():
    """17 个节点一个都不能漏——漏一个界面上就出现一个英文格。"""
    wf = _production_wf()
    missing = [k for k in wf.node_order if not wf.nodes[k].title]
    assert missing == [], f"这些节点没有中文名: {missing}"
    assert {k: wf.nodes[k].title for k in wf.node_order} == EXPECTED_TITLES


def test_titles_are_chinese_not_english_keys():
    """防止用英文键名充数（那样等于没做）。"""
    wf = _production_wf()
    for key, node in wf.nodes.items():
        assert any("\u4e00" <= ch <= "\u9fff" for ch in node.title), (
            f"{key} 的 title 不是中文: {node.title!r}"
        )


# ------------------------------------------------------------------ 装载


def test_title_is_stripped_while_loading():
    wf = load_workflow_def_text(MINI_YAML.replace('"第一个节点"', '"  第一个节点  "'), source="<inline>")
    assert wf.nodes["first"].title == "第一个节点"


def test_non_string_title_is_a_definition_error():
    """写成数字/列表是定义写错了，早点报，别让它悄悄变成字符串。"""
    bad = MINI_YAML.replace('title: "第一个节点"', "title: 123")
    with pytest.raises(DefinitionError, match="title"):
        load_workflow_def_text(bad, source="<inline>")


def test_missing_title_is_allowed_and_empty():
    """可选字段：不写就是空串，展示层回落键名，不影响执行。"""
    wf = load_workflow_def_text(MINI_YAML, source="<inline>")
    assert wf.nodes["untitled"].title == ""


# ------------------------------------------------------------------ 运行期


@pytest.fixture()
def runtime(tmp_path: Path):
    registry.register(_Echo())
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "titles.yaml").write_text(MINI_YAML, encoding="utf-8")
    rt = Runtime(
        db_path=tmp_path / "bugfix.db",
        definitions_dir=defs,
        artifact_root=tmp_path / "arts",
        targets_overlay={},
    )
    yield rt
    rt.close()


def test_get_run_exposes_titles_and_the_full_node_order(runtime: Runtime):
    run = runtime.create_run({"v": "1"}, def_id="titles_demo")
    view = runtime.get_run(run["id"])

    assert view["node_titles"]["first"] == "第一个节点"
    assert "untitled" not in view["node_titles"], "没起名的节点不该出现在映射里（展示层回落键名）"
    # 完整顺序要带上还没跑的节点，界面靠它给未执行节点占位
    assert view["definition_nodes"] == ["first", "second", "untitled"]


def test_list_definitions_carries_titles(runtime: Runtime):
    entry = [d for d in runtime.list_definitions() if d["id"] == "titles_demo"][0]
    assert entry["titles"]["second"] == "第二个节点"


def test_mcp_node_view_falls_back_to_the_key(runtime: Runtime):
    run = runtime.create_run({"v": "1"}, def_id="titles_demo")
    runtime.start_run(run["id"])  # 要先跑起来才有 node_runs
    payload = tools.bugfix_get_run(runtime, run["id"])

    by_key = {n["node_key"]: n for n in payload["nodes"]}
    assert by_key["first"]["title"] == "第一个节点"
    # 没起名的回落成空串，界面负责退到 node_key（不能是 undefined）
    assert by_key["untitled"]["title"] == ""
    assert payload["nodes"] and all("title" in n for n in payload["nodes"])


def test_http_run_views_carry_the_current_node_title(runtime: Runtime):
    """HTTP 侧也要补 ``current_node_title``（ISSUE-ACTIVE-NODE-1 的残留）。

    界面已改读 ``active_node``，但脚本/导出仍读 ``current_node`` 再自己查名字；
    以前只有 MCP 的 ``_run_brief`` 补这个键，HTTP 侧恒为 null。
    """
    # 另起一份只用有名字节点的定义：跑完停在 ``second``，才验得到真标题。
    # 顺手走 reload_definitions，避免测试去改 Runtime 私有缓存。
    (Path(runtime.definitions_dir) / "titles_brief.yaml").write_text(
        """
id: titles_brief
version: 1
targets:
  local: {kind: local}
nodes:
  first:
    type: capability
    capability: t.echo
    title: "第一个节点"
  second:
    type: capability
    capability: t.echo
    title: "第二个节点"
order: [first, second]
""",
        encoding="utf-8",
    )
    runtime.reload_definitions()

    run = runtime.create_run({"v": "1"}, def_id="titles_brief")
    runtime.start_run(run["id"])

    client = TestClient(create_app(runtime, scheduler_interval=None))
    listed = client.get("/api/runs").json()["runs"][0]
    assert listed["current_node"] == "second"
    assert listed["current_node_title"] == "第二个节点"

    detail = client.get(f"/api/runs/{run['id']}").json()
    assert detail["current_node_title"] == "第二个节点"


def test_renaming_in_the_definition_shows_up_without_rerunning(runtime: Runtime):
    """名字走读路径：改定义后，历史 run 立刻看到新名字。"""
    import importlib

    run = runtime.create_run({"v": "1"}, def_id="titles_demo")
    assert runtime.get_run(run["id"])["node_titles"]["first"] == "第一个节点"

    path = Path(runtime.definitions_dir) / "titles.yaml"
    path.write_text(MINI_YAML.replace('"第一个节点"', '"改过的名字"'), encoding="utf-8")
    Runtime._load_definitions(runtime)

    assert runtime.get_run(run["id"])["node_titles"]["first"] == "改过的名字"
