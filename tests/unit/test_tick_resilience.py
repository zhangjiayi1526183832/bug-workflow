"""``Runtime.tick()`` 对推进失败的处置（ISSUE-TICK-SILENT-1）。

背景：``tick()`` 原来对 ``advance_run`` 抛出的任何异常都只 ``log.exception``
然后等下一轮。这在「SQLite 忙一下」这种瞬时抖动上是对的，但对**不可恢复**的
错误（唯一约束冲突、字段缺失）就是把故障变成症状——run 永远停在 RUNNING，
界面上只显示「运行中」，用户既等不到结果也看不到错误。真实事故见
ISSUE-RETRY-ATTEMPT-1：每 5 秒刷同一条栈，卡了十几分钟没人知道。

本文件锁住三件事：

1. 单次失败**不能**杀掉 run（瞬时抖动必须还有重试机会）；
2. 连续失败到上限必须把 run 置 FAILED，并把异常原文写进 ``error``——
   让用户能看见、能贴给别人，而不是对着一台转圈的 run 干等；
3. 放弃时要释放该 run 的设备锁（否则别的 run 会被一条死锁永久挡住）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bugfix.contracts import RunStatus
from bugfix.runtime import DEFAULT_MAX_ADVANCE_FAILURES, Runtime

DEF_TEXT = """
id: tick_flow
version: 1
nodes:
  only:
    type: noop
order: [only]
"""


@pytest.fixture()
def rt(tmp_path: Path):
    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "tick_flow.yaml").write_text(DEF_TEXT, encoding="utf-8")
    runtime = Runtime(tmp_path / "tick.db", defs, tmp_path / "artifacts")
    yield runtime
    runtime.close()


def _running_run(runtime: Runtime) -> str:
    """建一个停在 RUNNING 的 run（``tick()`` 只扫这个状态）。"""
    run = runtime.create_run({"bug_id": "B-TICK", "title": "t"}, def_id="tick_flow")
    runtime.store.set_run_status(run["id"], RunStatus.RUNNING)
    return run["id"]


def _boom(_run_id: str):
    raise sqlite_error()


def sqlite_error() -> Exception:
    import sqlite3

    return sqlite3.IntegrityError(
        "UNIQUE constraint failed: node_run.run_id, node_run.node_key,"
        " node_run.iteration, node_run.attempt"
    )


def test_a_single_failure_does_not_kill_the_run(rt: Runtime, monkeypatch) -> None:
    """一次失败只记日志，run 还是 RUNNING（瞬时抖动必须留重试机会）。"""
    run_id = _running_run(rt)
    calls: list[str] = []

    def flaky(rid: str):
        calls.append(rid)
        raise sqlite_error()

    monkeypatch.setattr(rt, "advance_run", flaky)
    rt.tick()

    assert calls == [run_id]
    assert rt.store.get_run(run_id)["status"] == RunStatus.RUNNING.value
    assert rt._advance_failures[run_id] == 1


def test_persistent_failure_marks_the_run_failed(rt: Runtime, monkeypatch) -> None:
    """连续失败到上限：run 必须 FAILED，且 error 里带异常原文。"""
    run_id = _running_run(rt)
    monkeypatch.setattr(rt, "advance_run", _boom)

    for _ in range(DEFAULT_MAX_ADVANCE_FAILURES):
        rt.tick()

    run = rt.store.get_run(run_id)
    assert run["status"] == RunStatus.FAILED.value
    assert run["error"]["code"] == "ADVANCE_FAILED"
    # 原文必须能看见：用户拿这句话就能去查，而不是只看到「运行中」
    assert "UNIQUE constraint failed" in run["error"]["message"]
    assert run["error"]["attempts"] == DEFAULT_MAX_ADVANCE_FAILURES
    assert run["finish_reason"] == "advance_failed"
    # 判死之后不再占着计数表
    assert run_id not in rt._advance_failures


def test_a_success_resets_the_failure_counter(rt: Runtime, monkeypatch) -> None:
    """失败、成功、再失败：计数器必须从 1 重新数，不能累加成 2。"""
    run_id = _running_run(rt)
    mode = {"fail": True}

    def sometimes(rid: str):
        if mode["fail"]:
            raise sqlite_error()
        return None

    monkeypatch.setattr(rt, "advance_run", sometimes)

    rt.tick()                      # 1 次失败
    assert rt._advance_failures[run_id] == 1
    mode["fail"] = False
    rt.tick()                      # 成功 → 清零
    assert run_id not in rt._advance_failures
    mode["fail"] = True
    rt.tick()                      # 再失败应从 1 数起
    assert rt._advance_failures[run_id] == 1
    assert rt.store.get_run(run_id)["status"] == RunStatus.RUNNING.value


def test_limit_is_configurable_by_env(rt: Runtime, monkeypatch) -> None:
    """``BUGFIX_MAX_ADVANCE_FAILURES=1`` 时第一次失败就判死。"""
    monkeypatch.setenv("BUGFIX_MAX_ADVANCE_FAILURES", "1")
    run_id = _running_run(rt)
    monkeypatch.setattr(rt, "advance_run", _boom)

    rt.tick()

    assert rt.store.get_run(run_id)["status"] == RunStatus.FAILED.value


def test_bogus_limit_falls_back_to_one_not_zero(rt: Runtime, monkeypatch) -> None:
    """``0`` / 空格等非法值不能变成「无限重试」，钳到 1。"""
    monkeypatch.setenv("BUGFIX_MAX_ADVANCE_FAILURES", "0")
    run_id = _running_run(rt)
    monkeypatch.setattr(rt, "advance_run", _boom)

    rt.tick()

    assert rt.store.get_run(run_id)["status"] == RunStatus.FAILED.value


def test_device_locks_are_released_when_giving_up(rt: Runtime, monkeypatch) -> None:
    """判 FAILED 前必须还设备：否则一条死锁会挡住所有后续 run。"""
    run_id = _running_run(rt)
    assert rt.store.acquire_device("SW1", run_id, "nr_x", 600) is True
    monkeypatch.setattr(rt, "advance_run", _boom)

    for _ in range(DEFAULT_MAX_ADVANCE_FAILURES):
        rt.tick()

    assert rt.store.list_device_locks() == {}
