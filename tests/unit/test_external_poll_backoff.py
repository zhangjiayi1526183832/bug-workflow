"""回探节奏与失联上限（ISSUE-BUILD-LONG-TASK-1）。

三小时的编译如果每 5 秒问一次目标机，就是两千多次 ssh；而完全不问又会让
run 停在 ``WAITING_FOR_EXTERNAL`` 没人管。这里锁住两头：
  1. 间隔按次数翻倍到上限，跑得越久问得越稀；
  2. 连不上单独计数，**单次失败不是任务失败**，连续失联到上限才停人工。
"""

from __future__ import annotations

import pytest

from bugfix.capabilities import registry
from bugfix.contracts import CapabilityResult, RunStatus
from bugfix.db.store import Store, future, utcnow
from bugfix.engine.engine import Engine
from bugfix.engine.loader import load_workflow_def_text

YAML = """
id: poll_demo
version: 1
defaults:
  external_poll_initial_sec: 5
  external_poll_max_sec: 60
  external_poll_max_errors: 2
  backoff_sec: [0, 0]
targets:
  local: {kind: local}
nodes:
  slow:
    type: capability
    capability: t.poll_slow
    background: true
order: [slow]
"""

HANDLE = {
    "log_path": "$HOME/bugfix-logs/p.log",
    "exit_path": "$HOME/bugfix-logs/p.exit",
    "pid_path": "$HOME/bugfix-logs/p.pid",
    "workdir": "/wt",
    "commands": ["bash ./build.sh s5860"],
}


def _engine(tmp_path, yaml_text: str = YAML) -> tuple[Store, Engine]:
    store = Store(tmp_path / "poll.sqlite3")
    store.init_schema()
    wf = load_workflow_def_text(yaml_text, source="<test>")
    return store, Engine(store, wf, tmp_path / "arts", sleep_fn=lambda _s: None)


def _external(**extra):
    return {**HANDLE, "poll_count": 0, "external_errors": 0, "next_poll_at": "", **extra}


# ------------------------------------------------------------------ 间隔


def test_interval_doubles_from_the_initial_value(tmp_path):
    _, eng = _engine(tmp_path)
    extern = _external()
    seen = []
    for _ in range(6):
        extern = eng._next_poll(extern, probe_state="running")
        seen.append(extern["poll_interval_sec"])
    assert seen == [5, 10, 20, 40, 60, 60], "翻倍到上限后必须停在上限"


def test_interval_never_exceeds_the_ceiling(tmp_path):
    _, eng = _engine(tmp_path)
    extern = _external(poll_count=40)
    assert eng._next_poll(extern)["poll_interval_sec"] == 60


def test_zero_interval_means_poll_every_time(tmp_path):
    """0 是合法值（测试与排障要把退避关掉），不能被 `or 默认值` 吃掉。"""
    yaml = YAML.replace("external_poll_initial_sec: 5", "external_poll_initial_sec: 0")
    yaml = yaml.replace("external_poll_max_sec: 60", "external_poll_max_sec: 0")
    _, eng = _engine(tmp_path, yaml)
    assert eng._next_poll(_external())["poll_interval_sec"] == 0


# ------------------------------------------------------------------ 到点才问


def test_poll_is_not_due_before_next_poll_at(tmp_path):
    _, eng = _engine(tmp_path)
    assert eng._poll_due(_external()) is True, "首探没有 next_poll_at，立刻问"
    assert eng._poll_due(_external(next_poll_at=future(60))) is False
    assert eng._poll_due(_external(next_poll_at=utcnow())) is True


# ------------------------------------------------------------------ 失联计数


def test_a_good_probe_clears_the_error_streak(tmp_path):
    _, eng = _engine(tmp_path)
    extern = eng._next_poll(_external(), probe_state="unknown")
    assert extern["external_errors"] == 1
    extern = eng._next_poll(extern, probe_state="running")
    assert extern["external_errors"] == 0, "探到一次就说明通道通了，计数要归零"


class _Flaky:
    """collect 一定抛异常：验的是「连不上」这条路径，不是任务失败。"""

    name = "t.poll_slow"

    def __init__(self) -> None:
        self.submits = 0

    def run(self, ctx, params):
        action = params.get("action")
        if action == "submit":
            self.submits += 1
            return CapabilityResult(
                ok=True, summary="ok", outputs={"status": "submitted", "handle": dict(HANDLE)}
            )
        raise RuntimeError("ssh 断开")


@pytest.fixture()
def flaky():
    cap = _Flaky()
    registry.register(cap)
    yield cap


def _run(tmp_path, yaml_text: str = YAML):
    store, eng = _engine(tmp_path, yaml_text)
    run = store.create_run("poll_demo", 1, {})
    store.set_run_status(run["id"], RunStatus.RUNNING)
    eng.start(run["id"])
    return store, eng, run["id"]


def test_one_poll_error_keeps_waiting(tmp_path, flaky):
    store, eng, run_id = _run(tmp_path)
    outcome = eng.poll_external(run_id)

    assert outcome.status == RunStatus.WAITING_FOR_EXTERNAL.value
    assert "1/2" in outcome.reason
    assert store.get_run(run_id)["status"] == RunStatus.WAITING_FOR_EXTERNAL.value


def test_poll_errors_park_the_run_after_the_limit(tmp_path, flaky):
    """目标机彻底失联时不能永远静默等：停人工，把日志路径交出来。"""
    store, eng, run_id = _run(tmp_path)

    eng.poll_external(run_id)
    store.set_node_external(
        store.list_external_node_runs()[0]["id"],
        {**store.list_external_node_runs()[0]["external"], "next_poll_at": ""},
    )
    outcome = eng.poll_external(run_id)

    assert outcome.status == RunStatus.WAITING_FOR_HUMAN.value
    view = store.get_run(run_id)
    assert view["status"] == RunStatus.WAITING_FOR_HUMAN.value
    assert view["current_node"] == "slow"
    actions = store.list_human_actions(run_id)
    assert [a["action"] for a in actions] == ["node_failed"]
    payload = actions[0]["payload"]
    assert payload["code"] == "EXTERNAL_POLL_LOST"
    assert payload["errors"] == 2
    assert "ssh 断开" in payload["last_error"]
    assert payload["log_path"].endswith("p.log"), "日志路径要交出来，人得知道去哪儿看"


def test_parked_run_loses_its_handle(tmp_path, flaky):
    """停人工后句柄必须清掉：留着会让重启恢复以为任务还在跑。"""
    store, eng, run_id = _run(tmp_path)
    for _ in range(2):
        rows = store.list_external_node_runs()
        if rows:
            store.set_node_external(rows[0]["id"], {**rows[0]["external"], "next_poll_at": ""})
        eng.poll_external(run_id)

    assert store.list_external_node_runs() == []
