"""HTTP API 单测（FastAPI TestClient）。

覆盖范围：健康检查、运行实例增删改查、生命周期控制、日志增量、
产物下载（含目录穿越拒绝）、人工介入枚举映射、元信息接口、静态页托管。

约定：
  * 一律用 ``tmp_path`` 建临时 db / definitions / artifacts，不碰项目里的真实文件；
  * ``scheduler_interval=None`` 关掉后台线程，避免调度线程在断言中途改状态；
  * 工作流定义只用 ``noop`` 节点 —— 能力层尚未全部落地，
    依赖具体能力会让本测试变成别人的测试的镜像。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bugfix.api.app import ACTION_MAP, _active_node_key, create_app
from bugfix.contracts import RunStatus
from bugfix.runtime import Runtime

# 最小可加载定义：两个 noop 节点，start 一次就跑完 → WAITING_FOR_REVIEW
DEF_TEXT = """
id: test_flow
version: 1
nodes:
  prepare:
    type: noop
  cleanup:
    type: noop
order: [prepare, cleanup]
"""


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path: Path):
    """返回 (TestClient, Runtime)，生命周期与 TestClient 的 with 块对齐。"""
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "test_flow.yaml").write_text(DEF_TEXT, encoding="utf-8")

    runtime = Runtime(tmp_path / "api.db", defs, tmp_path / "artifacts")
    app = create_app(runtime, scheduler_interval=None)  # 关掉后台 tick
    with TestClient(app) as client:
        yield client, runtime


def _new_run(client: TestClient, **bug_input) -> dict:
    body = {"bug_input": bug_input or {"bug_id": "22012", "title": "测试缺陷"}}
    r = client.post("/api/runs", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def runtime_of(env) -> Runtime:
    """从 env fixture 里取 Runtime（有 2 元组与 3 元组两种形态）。"""
    return env[-1]


def _force_status(runtime: Runtime, run_id: str, *chain: RunStatus) -> None:
    """按状态机逐跳推进（不能跳跃，否则 Store 抛 InvalidTransition）。"""
    for st in chain:
        runtime.store.set_run_status(run_id, st)


# --------------------------------------------------------------------------
# 健康检查与元信息
# --------------------------------------------------------------------------


def test_health(env):
    client, runtime = env
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["definitions"] == 1
    assert body["runs_running"] == 0
    assert Path(body["db_path"]).name == "api.db"


def test_capabilities_and_definitions(env):
    client, _ = env
    r = client.get("/api/capabilities")
    assert r.status_code == 200
    assert isinstance(r.json()["capabilities"], list)

    r = client.get("/api/definitions")
    assert r.status_code == 200
    defs = r.json()["definitions"]
    assert [d["id"] for d in defs] == ["test_flow"]
    assert defs[0]["nodes"] == ["prepare", "cleanup"]


def test_reload_definitions_picks_up_yaml_change(env):
    """ISSUE-DEF-RELOAD-1：改完 YAML 不重启进程也要生效。"""
    client, runtime = env
    yaml_path = Path(runtime.definitions_dir) / "test_flow.yaml"
    yaml_path.write_text(
        DEF_TEXT.replace("  cleanup:", "  verify:").replace("prepare, cleanup", "prepare, verify"),
        encoding="utf-8",
    )

    r = client.post("/api/definitions/reload")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["errors"] == []
    assert body["definitions"] == 1
    assert body["changed"] == ["test_flow"]
    assert body["added"] == [] and body["removed"] == []
    assert body["definitions_detail"][0]["nodes"] == ["prepare", "verify"]

def test_reload_definitions_reports_broken_yaml_without_losing_cache(env):
    """一个 YAML 写坏时：坏的那个进 errors，其它照常重载，服务不失忆。"""
    client, runtime = env
    (Path(runtime.definitions_dir) / "test_flow.yaml").write_text(
        "id: test_flow\nnodes:\n  - this is not a mapping\n", encoding="utf-8"
    )
    r = client.post("/api/definitions/reload")
    # 目录里只剩一个坏定义 → 保留旧缓存并报 400（而不是把服务清空）
    assert r.status_code == 400
    assert client.get("/api/definitions").json()["definitions"][0]["nodes"] == [
        "prepare",
        "cleanup",
    ]


# --------------------------------------------------------------------------
# 创建 / 列表 / 详情
# --------------------------------------------------------------------------


def test_create_run_with_and_without_def_id(env):
    client, _ = env
    run = _new_run(client)
    assert run["status"] == RunStatus.PENDING.value
    assert run["def_id"] == "test_flow"
    assert run["bug_input"]["bug_id"] == "22012"

    # 显式指定 def_id
    r = client.post("/api/runs", json={"bug_input": {"bug_id": "1"}, "def_id": "test_flow"})
    assert r.status_code == 201

    # 定义不存在 → 400 而不是 404（是请求参数问题）
    r = client.post("/api/runs", json={"bug_input": {}, "def_id": "nope"})
    assert r.status_code == 400
    assert "nope" in r.json()["detail"]


def test_list_runs_and_status_filter(env):
    client, runtime = env
    a = _new_run(client, bug_id="a")
    b = _new_run(client, bug_id="b")
    _force_status(runtime, b["id"], RunStatus.RUNNING)

    r = client.get("/api/runs")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert {x["id"] for x in body["runs"]} == {a["id"], b["id"]}

    r = client.get("/api/runs?status=running")
    assert [x["id"] for x in r.json()["runs"]] == [b["id"]]

    # 非法状态 → 400
    r = client.get("/api/runs?status=bogus")
    assert r.status_code == 400

    # limit 校验
    assert client.get("/api/runs?limit=0").status_code == 422


def test_get_run_detail_includes_nodes_and_artifacts(env):
    client, _ = env
    run = _new_run(client)
    r = client.get(f"/api/runs/{run['id']}")
    assert r.status_code == 200
    detail = r.json()
    assert detail["id"] == run["id"]
    assert detail["node_runs"] == []
    assert detail["artifacts"] == []

    # 跑完后节点记录落库
    assert client.post(f"/api/runs/{run['id']}/start").status_code == 200
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert [nr["node_key"] for nr in detail["node_runs"]] == ["prepare", "cleanup"]
    assert all(nr["status"] == "SUCCEEDED" for nr in detail["node_runs"])

    # 不存在 → 404
    r = client.get("/api/runs/run_nope")
    assert r.status_code == 404


# --------------------------------------------------------------------------
# 生命周期：start / pause / resume / cancel
# --------------------------------------------------------------------------


def test_start_run_to_completion(env):
    client, _ = env
    run = _new_run(client)
    r = client.post(f"/api/runs/{run['id']}/start")
    assert r.status_code == 200
    body = r.json()
    assert body["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value
    assert body["outcome"]["reason"] == "工作流全部节点完成"


def test_pause_and_resume(env):
    client, runtime = env
    run = _new_run(client)
    _force_status(runtime, run["id"], RunStatus.RUNNING)

    r = client.post(f"/api/runs/{run['id']}/pause", params={"reason": "人工暂停"})
    assert r.status_code == 200
    assert r.json()["run"]["status"] == RunStatus.PAUSED.value

    # 已暂停再暂停：状态相同，Store 直接 return，不报错
    assert client.post(f"/api/runs/{run['id']}/pause").status_code == 200

    r = client.post(f"/api/runs/{run['id']}/resume")
    assert r.status_code == 200
    assert r.json()["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_cancel_pending_run(env):
    client, _ = env
    run = _new_run(client)
    r = client.post(f"/api/runs/{run['id']}/cancel", params={"reason": "不要了"})
    assert r.status_code == 200
    assert r.json()["run"]["status"] == RunStatus.CANCELLED.value

    # 终态不可再 start → 引擎发现不在 RUNNING，原样返回，不抛
    r = client.post(f"/api/runs/{run['id']}/start")
    assert r.status_code == 200

    # 终态 cancel 幂等（同状态直接返回）
    assert client.post(f"/api/runs/{run['id']}/cancel").status_code == 200


def test_lifecycle_on_missing_run_returns_404(env):
    client, _ = env
    for action in ("start", "pause", "resume", "cancel"):
        r = client.post(f"/api/runs/run_nope/{action}")
        assert r.status_code == 404, action


# --------------------------------------------------------------------------
# 日志增量
# --------------------------------------------------------------------------


def test_logs_incremental(env):
    client, _ = env
    run = _new_run(client)

    r = client.get(f"/api/runs/{run['id']}/logs")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] >= 1
    assert body["events"][0]["type"] == "run.created"
    first_cursor = body["cursor"]
    assert first_cursor > 0
    assert body["next_since_seq"] == first_cursor

    # 用游标续拉：不应重复
    r = client.get(f"/api/runs/{run['id']}/logs", params={"since_seq": first_cursor})
    body2 = r.json()
    assert body2["events"] == []
    assert body2["next_since_seq"] == first_cursor

    # 跑一轮后应新增事件，且全部 seq > first_cursor
    client.post(f"/api/runs/{run['id']}/start")
    r = client.get(f"/api/runs/{run['id']}/logs", params={"since_seq": first_cursor})
    body3 = r.json()
    assert body3["count"] >= 1
    assert all(ev["seq"] > first_cursor for ev in body3["events"])
    assert body3["next_since_seq"] > first_cursor

    # limit 生效
    r = client.get(f"/api/runs/{run['id']}/logs", params={"limit": 1})
    assert r.json()["count"] == 1

    assert client.get("/api/runs/run_nope/logs").status_code == 404


# --------------------------------------------------------------------------
# 产物
# --------------------------------------------------------------------------


def _put_artifact(
    runtime: Runtime,
    run_id: str,
    name: str,
    content: str,
    *,
    rel: str | None = None,
    mime: str | None = "text/plain",
):
    """在 artifact_root 下写文件并登记一行 artifact，返回 (artifact_id, rel_path)。"""
    rel_path = rel if rel is not None else f"artifacts/{run_id}/nr_test/{name}"
    data = content.encode("utf-8")
    if rel is None:  # 只有正常路径才真的落盘，穿越用例不需要
        path = runtime.artifact_root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    aid = runtime.store.add_artifact(
        run_id,
        "nr_test",
        name,
        rel_path,
        hashlib.sha256(data).hexdigest(),
        len(data),
        mime,
    )
    return aid, rel_path


def test_artifact_list_and_download(env):
    client, runtime = env
    run = _new_run(client)
    aid, rel = _put_artifact(runtime, run["id"], "report.md", "# 修复报告\n结论：已修复\n", mime=None)

    r = client.get(f"/api/runs/{run['id']}/artifacts")
    assert r.status_code == 200
    arts = r.json()["artifacts"]
    assert [a["id"] for a in arts] == [aid]
    assert arts[0]["download_url"] == f"/api/runs/{run['id']}/artifacts/{aid}"

    # 详情里也带上 download_url
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert detail["artifacts"][0]["download_url"].endswith(aid)

    r = client.get(arts[0]["download_url"])
    assert r.status_code == 200
    assert "已修复" in r.text
    assert r.headers["content-type"].startswith("text/markdown")

    # 产物不属于该 run → 404
    other = _new_run(client, bug_id="other")
    assert client.get(f"/api/runs/{other['id']}/artifacts/{aid}").status_code == 404

    # 记录存在但文件被删 → 404（而不是 500）
    (runtime.artifact_root / rel).unlink()
    r = client.get(f"/api/runs/{run['id']}/artifacts/{aid}")
    assert r.status_code == 404
    assert "文件缺失" in r.json()["detail"]


@pytest.mark.parametrize(
    "bad_rel",
    [
        "../../etc/passwd",                      # 相对穿越
        "artifacts/../../../Windows/win.ini",    # 多层穿越
        "/etc/passwd",                           # POSIX 绝对
        "C:/Windows/win.ini",                    # Windows 绝对
        "C:\\Windows\\win.ini",                  # Windows 反斜杠绝对
    ],
)
def test_artifact_download_rejects_traversal(env, bad_rel):
    """目录穿越必须被拒（硬性要求），且不能读到 root 之外的内容。"""
    client, runtime = env
    run = _new_run(client)
    aid, _ = _put_artifact(runtime, run["id"], "evil.txt", "x", rel=bad_rel)

    r = client.get(f"/api/runs/{run['id']}/artifacts/{aid}")
    assert r.status_code in (400, 403), f"{bad_rel!r} 竟然没被拒: {r.status_code} {r.text}"
    assert "root:" not in r.text


def test_artifact_download_rejects_empty_rel_path(env):
    client, runtime = env
    run = _new_run(client)
    aid, _ = _put_artifact(runtime, run["id"], "empty.txt", "", rel="")
    r = client.get(f"/api/runs/{run['id']}/artifacts/{aid}")
    assert r.status_code == 400


def test_artifact_unknown_id(env):
    client, _ = env
    run = _new_run(client)
    assert client.get(f"/api/runs/{run['id']}/artifacts/art_nope").status_code == 404


# --------------------------------------------------------------------------
# 人工介入
# --------------------------------------------------------------------------


def _waiting_run(env) -> tuple[TestClient, Runtime, str]:
    client, runtime = env
    run = _new_run(client)
    _force_status(
        runtime, run["id"], RunStatus.RUNNING, RunStatus.WAITING_FOR_HUMAN
    )
    runtime.store.add_human_action(run["id"], None, "node_failed", "节点重试耗尽", {}, "system")
    return client, runtime, run["id"]


def test_action_map_covers_design_enum():
    """§7.3 的五个枚举必须全部有映射（防止漏项）。"""
    assert set(ACTION_MAP) == {"approve", "reject", "provide_info", "skip_node", "retry_node"}
    # skip 是独立动作：真正把失败节点置 SKIPPED 并从后继继续，
    # 不能退化成 retry（那会重跑同一节点）或 resume（那会忽略失败）。
    assert set(ACTION_MAP.values()) <= {"resume", "retry", "abort", "skip", "amend"}


def test_pending_human_queue(env):
    client, _runtime, run_id = _waiting_run(env)

    r = client.get("/api/pending-human")
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["run_id"] == run_id          # Runtime 按 run_id 查询不回填，API 层补齐
    assert item["run_status"] == RunStatus.WAITING_FOR_HUMAN.value
    assert item["current_node"] is None
    assert item["actions"] == sorted(ACTION_MAP)

    # 按 run_id 过滤
    assert len(client.get("/api/pending-human", params={"run_id": run_id}).json()["items"]) == 1

    # 已处理的历史默认不返回：另一个 run 已到 WAITING_FOR_REVIEW，不该出现在待人工队列里
    other = _new_run(client, bug_id="done")
    client.post(f"/api/runs/{other['id']}/start")   # → WAITING_FOR_REVIEW
    pending_ids = [i["run_id"] for i in client.get("/api/pending-human").json()["items"]]
    assert pending_ids == [run_id]                  # 只剩还在等人工的那一个
    assert other["id"] not in pending_ids
    # 显式 include_history 才能查到该 run 的历史动作（本例没登记过，仍是空）
    with_history = client.get(
        "/api/pending-human", params={"run_id": other["id"], "include_history": "true"}
    ).json()["items"]
    assert with_history == []  # 没登记过 human_action，历史也是空


def test_human_action_approve_resumes(env):
    client, runtime, run_id = _waiting_run(env)

    r = client.post(
        f"/api/runs/{run_id}/human-action",
        json={"action": "approve", "reason": "同意继续", "payload": {"note": "ok"}},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["requested_action"] == "approve"
    assert body["mapped_action"] == "resume"
    assert body["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value

    # 审计：库里记的是映射后的 action，原始枚举留在 payload 里
    # （Store.list_human_actions 已把 payload 反序列化成对象，见 ISSUE-API-5 的修复）
    last = runtime.store.list_human_actions(run_id)[-1]
    assert last["action"] == "resume"
    assert last["reason"] == "同意继续"
    assert last["payload"]["_requested_action"] == "approve"
    assert last["payload"]["note"] == "ok"
    assert last["actor"] == "human"


def test_human_action_reject_cancels(env):
    client, _, run_id = _waiting_run(env)
    r = client.post(f"/api/runs/{run_id}/human-action", json={"action": "reject"})
    assert r.status_code == 200
    assert r.json()["mapped_action"] == "abort"
    assert r.json()["run"]["status"] == RunStatus.CANCELLED.value


def test_human_action_provide_info_maps_to_amend(env):
    """``provide_info`` 是「补充信息后继续」，落成 ``amend``。

    原先映射到 ``resume`` 时它等于空动作：节点已 FAILED，resume 什么也不做，
    补进去的信息既不进 ``bug_input`` 也不触发重跑（见 ISSUE-PROVIDE-INFO-EMPTY-1）。
    只贴信息不给 ``payload.inputs`` 时仍退化为 resume 继续跑，这是设计里
    「补充信息供后续参考」的正常用法。
    """
    client, _, run_id = _waiting_run(env)
    r = client.post(
        f"/api/runs/{run_id}/human-action",
        json={"action": "provide_info", "payload": {"log": "补充日志"}},
    )
    assert r.status_code == 200
    assert r.json()["mapped_action"] == "amend"
    # 没给 inputs ⇒ 不改参数，直接继续
    assert r.json()["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_human_action_retry_node_maps_to_retry(env):
    client, _, run_id = _waiting_run(env)
    r = client.post(f"/api/runs/{run_id}/human-action", json={"action": "retry_node"})
    assert r.status_code == 200
    assert r.json()["mapped_action"] == "retry"
    # 没有 FAILED 节点可重置，retry 退化为 resume，仍应跑完
    assert r.json()["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_human_action_skip_node_maps_to_skip(env):
    """skip_node 是独立动作，不是 retry 的别名。

    skip 把失败节点置 SKIPPED 并从后继继续；retry 会回退到前驱重跑同一节点。
    两者语义相反，映射成同一个值会让「跳过」变成「重跑」。
    """
    client, _, run_id = _waiting_run(env)
    r = client.post(f"/api/runs/{run_id}/human-action", json={"action": "skip_node"})
    assert r.status_code == 200
    assert r.json()["mapped_action"] == "skip"
    assert r.json()["run"]["status"] == RunStatus.WAITING_FOR_REVIEW.value


def test_human_action_invalid_and_case_insensitive(env):
    client, _, run_id = _waiting_run(env)

    r = client.post(f"/api/runs/{run_id}/human-action", json={"action": "banana"})
    assert r.status_code == 400
    assert "banana" in r.json()["detail"]

    # 大小写/空格容错
    r = client.post(f"/api/runs/{run_id}/human-action", json={"action": " APPROVE "})
    assert r.status_code == 200
    assert r.json()["requested_action"] == "approve"

    assert client.post("/api/runs/run_nope/human-action", json={"action": "approve"}).status_code == 404


def test_approve_on_review_records_only_without_status_change(env):
    """§9.4：WAITING_FOR_REVIEW 下的人工批准只记动作，不改状态名。"""
    client, runtime = env
    run = _new_run(client)
    client.post(f"/api/runs/{run['id']}/start")
    assert client.get(f"/api/runs/{run['id']}").json()["status"] == "WAITING_FOR_REVIEW"

    r = client.post(
        f"/api/runs/{run['id']}/human-action",
        json={"action": "approve", "reason": "审查通过"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["mapped_action"] == "record_only"
    assert body["outcome"] is None
    assert body["run"]["status"] == "WAITING_FOR_REVIEW"   # 状态不变

    acts = runtime.store.list_human_actions(run["id"])
    assert [a["action"] for a in acts] == ["approve"]


# --------------------------------------------------------------------------
# 静态页
# --------------------------------------------------------------------------


def test_static_index_served_at_root(env):
    client, _ = env
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    # 关键结构断言：零依赖 + 中文字体 + 暗色适配 + 轮询
    assert "Bug Fix 工作流" in html
    assert "Microsoft YaHei" in html
    assert "prefers-color-scheme" in html
    assert "fetch(" in html
    assert "cdn." not in html.lower()
    assert "<script src=" not in html.lower()


def test_sidebar_width_is_draggable_and_remembered(env):
    """侧栏宽度必须是可拖的，不能写死像素（用户反馈：330px 把标题挤成省略号）。

    只断「结构存在」不做 DOM 单测：这个页面零依赖、没有测试框架，能用
    node --check 保证语法，剩下的行为靠人眼看一眼。这里锁三件容易回退的事：
    —— 宽度走 CSS 变量（写死 px 就再也改不了）；
    —— 分隔条元素和 mousedown 绑定都在；
    —— 宽度存进 localStorage（否则每次刷新都回到 330px）。
    """
    client, _ = env
    html = client.get("/").text
    assert "var(--sidebar-w" in html
    assert 'id="splitter"' in html
    assert "splitter.addEventListener(\"mousedown\"" in html
    assert "localStorage" in html and "bugfix.sidebarW" in html
    # min-width 仍在：拖到 0 宽会让侧栏彻底消失，用户找不回来
    assert "min-width: 240px" in html


def test_truncated_sidebar_text_carries_a_tooltip(env):
    """被省略号截断的摘要必须挂 title，否则拖不宽就只能猜。"""
    client, _ = env
    html = client.get("/").text
    assert "sumNode.title = summary" in html
    assert "nodeNode.title" in html


def test_active_node_prefers_the_one_that_is_actually_running(env):
    """有 RUNNING/WAITING_AGENT 的节点就用它 —— 那才是「正在发生」的。"""
    runtime = runtime_of(env)
    run = {
        "def_id": "test_flow",
        "status": "RUNNING",
        "current_node": "prepare",
        "node_runs": [
            {"node_key": "prepare", "status": "SUCCEEDED"},
            {"node_key": "cleanup", "status": "RUNNING"},
        ],
    }
    assert _active_node_key(runtime, run) == "cleanup"


def test_active_node_walks_past_the_cursor_when_waiting_for_an_agent(env):
    """等 agent 时列表拿不到 node_runs，要按定义顺序取 current_node 的下一个。

    这是用户实际遇到的场景：run 在等 analyze，``current_node`` 却停在
    prepare_repo（游标语义是「已完成」），界面就写着「准备代码工作区」。
    """
    runtime = runtime_of(env)
    run = {"def_id": "test_flow", "status": "WAITING_FOR_AGENT", "current_node": "prepare"}
    assert _active_node_key(runtime, run) == "cleanup"


def test_active_node_is_empty_when_nothing_is_in_flight(env):
    """跑完了就不该再标一个「等待/进行中」，界面会退回显示上一步。"""
    runtime = runtime_of(env)
    done = {"def_id": "test_flow", "status": "WAITING_FOR_HUMAN", "current_node": "cleanup"}
    assert _active_node_key(runtime, done) == ""
    # 边界：等待 agent 但 current_node 已经是最后一个节点时不能越界
    tail = {"def_id": "test_flow", "status": "WAITING_FOR_AGENT", "current_node": "cleanup"}
    assert _active_node_key(runtime, tail) == ""


def test_run_views_carry_active_node(env):
    """列表和详情都要带这个键，否则前端只能自己去猜（两端会各猜一套）。"""
    client, _ = env
    run = _new_run(client)
    listed = client.get("/api/runs").json()["runs"]
    assert listed[0]["active_node"] == ""  # 还没 start，没有节点在跑
    assert "active_node" in client.get(f"/api/runs/{run['id']}").json()


def test_sidebar_labels_the_waiting_node_not_the_finished_one(env):
    """界面必须读 ``active_node``，不能拿 ``current_node`` 当进度条。

    ``current_node`` 是引擎游标（已完成的节点）。直接显示它，run 在等 analyze
    时列表写着「准备代码工作区」——用户看到的就是「明明在分析却显示上一步」。
    """
    client, _ = env
    html = client.get("/").text
    assert "run.active_node" in html
    # 三个展示点都要走新键：列表行、详情头部、等待人工横幅
    assert html.count("run.active_node") >= 3
    # 兜底文案要区分「等待/进行中」和「上一步」，不能都叫「当前节点」
    assert "上一步" in html


def test_api_routes_not_shadowed_by_static_mount(env):
    """静态页挂载在 "/" 之后仍不能吃掉 /api 前缀（路由顺序回归测试）。"""
    client, _ = env
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/runs").status_code == 200
    # 静态页不存在的路径：由 StaticFiles 兜 404，而不是 500
    assert client.get("/no-such-page").status_code == 404


# --------------------------------------------------------------------------
# 后台调度心跳
# --------------------------------------------------------------------------


def test_detail_pane_never_collapses_under_the_sidebar(env):
    """详情区必须有保底宽度并按自身宽度自适应，否则侧栏一拖宽就压住右半边。

    用户反馈：侧栏拉长后「直接覆盖右边部分的上半部分」。根因不是层级，
    而是详情区被压到几十像素后，里面写死 320px 的产物列和不肯换行的日志行
    仍按原尺寸排版，溢出压到相邻区域。锁四件事：
    —— CSS 给侧栏加上限，给详情区留出保底宽度；
    —— JS 的 clamp 与 CSS 用同一个保底值，否则两处会各让一步；
    —— 判定自适应要看详情区自身宽度，不是窗口宽度（窗口没变，侧栏在变）；
    —— 变窄时上下堆叠，且产物列不再写死像素。
    """
    client, _ = env
    html = client.get("/").text
    assert "max-width: min(70vw, 100vw - 440px)" in html
    assert "const MIN_DETAIL = 440;" in html
    assert "window.innerWidth - MIN_DETAIL" in html
    assert "new ResizeObserver(fit).observe(detail)" in html
    assert ".detail.compact .lower { flex-direction: column; }" in html
    assert "width: 320px" not in html


def test_tick_advances_running_run_and_tolerates_empty_store(env):
    """后台心跳 ``runtime.tick()``：空库不炸，端点链路随之可用。

    ISSUE-API-2 修复前 ``tick()`` 每次必抛 AttributeError；冻结层已修，
    这里守住「API 层依赖的 tick 能正常跑完」这条线。
    """
    client, _ = env
    runtime = runtime_of(env)
    assert runtime.tick() == []                  # 空库：不抛，返回空列表

    run = _new_run(client)
    assert run["status"] == "PENDING"
    client.post(f"/api/runs/{run['id']}/start")  # noop 定义一次跑完
    # 已到终态，没有 RUNNING 的 run，心跳同样安全
    assert runtime.tick() == []


def test_scheduler_thread_starts_and_stops_cleanly(tmp_path):
    """后台调度线程随 lifespan 启停，且能被打断退出（不留守护线程泄漏）。"""
    import time

    from bugfix.api.app import SchedulerThread, build_runtime

    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "wf.yaml").write_text(DEF_TEXT, encoding="utf-8")
    runtime = build_runtime(tmp_path / "sched.db", defs, tmp_path / "artifacts")

    app = create_app(runtime, scheduler_interval=0.05)
    try:
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            thread = app.state.scheduler
            assert thread is not None and thread.is_alive()
            time.sleep(0.2)
    finally:
        pass
    # lifespan 退出后线程必须已经停止
    assert not thread.is_alive()
    assert isinstance(thread, SchedulerThread)
    runtime.close()
