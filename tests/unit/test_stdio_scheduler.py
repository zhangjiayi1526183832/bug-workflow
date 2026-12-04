"""stdio 部署也要有调度心跳（否则后台节点永远没人回探）。

HTTP 部署由 FastAPI 的 lifespan 起 ``SchedulerThread``，stdio 没有 lifespan。
漏掉这一步的表现极其隐蔽：``build`` 提交成功、run 停在 ``WAITING_FOR_EXTERNAL``、
编译真的编完了，但没有任何一方会去回探——run 一直停在那儿，日志里一条错都没有。
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from bugfix.mcp import server as server_mod


class _FakeRuntime:
    def __init__(self) -> None:
        self.recovered = 0
        self.ticks = 0

    def recover(self) -> dict[str, int]:
        self.recovered += 1
        return {"failed_nodes": 0, "requeued_agents": 0, "resumed_external": 0}

    def tick(self) -> list[Any]:
        self.ticks += 1
        return []

    def close(self) -> None:
        pass


class _FakeServer:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def run(self, *, transport: str) -> None:
        assert transport == "stdio"
        # 真的 stdio 通道会一直阻塞到 stdin 关闭；这里睡几个心跳周期，
        # 让调度线程有机会跑起来。
        time.sleep(0.25)


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeRuntime:
    rt = _FakeRuntime()
    monkeypatch.setattr(server_mod, "create_server", _FakeServer)
    monkeypatch.setenv("BUGFIX_SCHEDULER_INTERVAL", "0.05")
    return rt


def test_stdio_runs_startup_recovery(fake: _FakeRuntime):
    server_mod.run_stdio(fake)  # type: ignore[arg-type]
    assert fake.recovered == 1, "上次进程留下的 RUNNING 节点与过期租约要回收"


def test_stdio_ticks_while_the_transport_is_open(fake: _FakeRuntime):
    server_mod.run_stdio(fake)  # type: ignore[arg-type]
    assert fake.ticks > 0, "没有心跳，WAITING_FOR_EXTERNAL 的 run 就没人回探"


def test_stdio_can_turn_the_scheduler_off(fake: _FakeRuntime, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BUGFIX_SCHEDULER_INTERVAL", "0")
    server_mod.run_stdio(fake)  # type: ignore[arg-type]
    assert fake.ticks == 0
    assert fake.recovered == 1, "恢复与心跳是两件事，关掉心跳不该连恢复一起关"
