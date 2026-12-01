"""switch 四个能力的设备锁抄本校验：别人占着就不许下发。

全部用 ``tmp_path`` + 假 ShellRunner，**不连真机**（TEAM_SPEC 硬性规则 8）。
这里的核心断言不是「有没有报 DEVICE_BUSY」，而是「被挡住时有没有真的连过设备」：
``runner.calls == []`` 才算真的没动。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bugfix.capabilities import switch
from bugfix.contracts import CapabilityContext

from tests.unit.switch_test_helpers import (  # noqa: F401  （夹具重导出）
    AFTER,
    BEFORE,
    FakeRunner,
    _cli_stdout,
    _configure_params,
    _ctx,
    _ctx_with_locks,
    _exec,
    _other_run_lock,
    _picos_params,
    _picos_snapshot_script,
)


# --------------------------------------------------------------------------
# 设备锁抄本：别人占着就不许下发
# --------------------------------------------------------------------------






def test_snapshot_reports_device_busy_without_running_anything(tmp_path: Path) -> None:
    """别人占着设备时，一条命令都不该发出去。

    快照虽然只读，但它是写操作的**基线**：在别人的变更中间取基线，后续 diff
    会把别人刚改的东西算成我改的，证据链就再也理不清了。
    """
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show", stdout=BEFORE)})

    result = switch.SwitchSnapshotCap().run(
        ctx, {"__runner__": runner, "device": "lab-sw1"}
    )

    assert result.ok is False
    assert result.error.code == "DEVICE_BUSY"
    # 配置命令不幂等：自动重试会在对方松手之后突然补发一条，更危险
    assert result.error.retryable is False
    assert runner.calls == []
    # 占用者信息要带出来，否则人工排查时只能看到一句「忙」
    assert result.error.details["holder_run_id"] == "run_other"
    assert result.error.details["holder_node_run_id"] == "nr_other"
    assert result.error.details["expires_at"] == "2099-01-01T00:00:00Z"


def test_snapshot_allows_when_lock_held_by_same_run(tmp_path: Path) -> None:
    """自己持有的锁也在抄本里，不能把自己判成别人。"""
    own = _other_run_lock()
    own["lab-sw1"]["run_id"] = "run1"
    ctx = _ctx_with_locks(tmp_path, own, run_id="run1")
    runner = FakeRunner({switch.DEFAULT_SNAPSHOT_COMMAND: _exec("show", stdout=BEFORE)})

    result = switch.SwitchSnapshotCap().run(
        ctx, {"__runner__": runner, "device": "lab-sw1"}
    )

    assert result.ok is True
    assert len(runner.calls) == 1


def test_configure_reports_device_busy_without_running_anything(tmp_path: Path) -> None:
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    runner = FakeRunner(default=_exec("x"))

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner))

    assert result.ok is False
    assert result.error.code == "DEVICE_BUSY"
    assert result.error.retryable is False
    assert runner.calls == []


def test_configure_allows_when_lock_held_by_same_run(tmp_path: Path) -> None:
    own = _other_run_lock()
    own["lab-sw1"]["run_id"] = "run1"
    ctx = _ctx_with_locks(tmp_path, own, run_id="run1")
    runner = FakeRunner(
        {
            switch.DEFAULT_SNAPSHOT_COMMAND: [
                _exec("show", stdout=BEFORE),
                _exec("show", stdout=AFTER),
            ],
            "set vlan 10 description new": _exec("set vlan 10 description new"),
        }
    )

    result = switch.SwitchConfigureCap().run(ctx, _configure_params(runner))

    assert result.ok is True
    assert result.outputs["applied_count"] == 1


def test_picos_readonly_ignores_lock_held_by_other_run(tmp_path: Path) -> None:
    """只读不查锁：别人在跑回归时，「看一眼配置」仍必须可用。"""
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    script = switch.build_picos_script("config", ["show | display set"])
    runner = FakeRunner({script: _exec(script, stdout=_cli_stdout("    set vlans vlan-id 10"))})

    result = switch.SwitchPicosCap().run(
        ctx,
        {"__runner__": runner, "device": "lab-sw1", "commands": ["show | display set"]},
    )

    assert result.ok is True
    assert result.outputs["state"] == "observed"
    assert len(runner.calls) == 1


def test_picos_write_reports_device_busy_without_running_anything(tmp_path: Path) -> None:
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    runner = FakeRunner(default=_exec("x"))

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is False
    assert result.error.code == "DEVICE_BUSY"
    assert result.error.retryable is False
    assert runner.calls == []


def test_picos_write_allows_when_lock_held_by_same_run(tmp_path: Path) -> None:
    own = _other_run_lock()
    own["lab-sw1"]["run_id"] = "run1"
    ctx = _ctx_with_locks(tmp_path, own, run_id="run1")
    snap = _picos_snapshot_script()
    block = switch.build_picos_script("config", ["set vlans vlan10 vlan-id 10", "commit"])
    runner = FakeRunner(
        {
            snap: [
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 20")),
                _exec(snap, stdout=_cli_stdout("    set vlans vlan10 vlan-id 10")),
            ],
            block: _exec(block),
        }
    )

    result = switch.SwitchPicosCap().run(ctx, _picos_params(runner))

    assert result.ok is True
    assert result.outputs["state"] == "applied"


def test_gdb_check_ignores_lock_held_by_other_run(tmp_path: Path) -> None:
    """「有没有装 gdb」是只读查询，不该被别人的回归挡住。"""
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    runner = FakeRunner(default=_exec("gdb", stdout="GNU gdb 10.1\n"))

    result = switch.SwitchGdbCap().run(
        ctx, {"__runner__": runner, "action": "check", "device": "lab-sw1"}
    )

    assert result.ok is True
    assert len(runner.calls) == 1


def test_gdb_install_reports_device_busy_without_running_anything(tmp_path: Path) -> None:
    """装东西会写目标机文件系统，是写操作，必须让路。"""
    ctx = _ctx_with_locks(tmp_path, _other_run_lock())
    runner = FakeRunner(default=_exec("x"))

    result = switch.SwitchGdbCap().run(
        ctx,
        {
            "__runner__": runner,
            "action": "install",
            "device": "lab-sw1",
            "install_dir": "/data/gdbtest",
            "download_url": "https://example.invalid/gdb.pkg",
        },
    )

    assert result.ok is False
    assert result.error.code == "DEVICE_BUSY"
    assert result.error.retryable is False
    assert runner.calls == []


def test_lock_is_expired_compares_iso_strings_lexicographically() -> None:
    """``%Y-%m-%dT%H:%M:%SZ`` 定长且补零，字典序等价于时间序，不必解析。

    这条单测是在钉住「不引入 datetime」这个决定：格式一变（比如带毫秒或换时区），
    字典序比较就不再等价于时间序，那时这条会红，提醒必须改成真解析。
    """
    now = "2026-11-26T08:36:14Z"
    assert switch._lock_is_expired("2026-11-26T08:46:14Z", now=now) is False
    assert switch._lock_is_expired("2026-11-26T08:26:14Z", now=now) is True
    # 恰好等于 now 不算过期：引擎的过滤条件是 expires_at > now，等于应当仍被排除
    assert switch._lock_is_expired(now, now=now) is False


def test_lock_is_expired_treats_unknown_as_occupied() -> None:
    """格式不明时按「仍占用」处理：放行一次写操作比多挡一次危险得多。"""
    assert switch._lock_is_expired("") is False
    assert switch._lock_is_expired("   ") is False
    assert switch._lock_is_expired("not-a-timestamp") is False


def test_expired_lock_is_treated_as_free_but_logs_a_warning(
    tmp_path: Path, caplog: Any
) -> None:
    """过期锁当空闲放行——但必须留痕，否则事后无法解释「为什么这次没被挡」。"""
    stale = _other_run_lock()
    stale["lab-sw1"]["expires_at"] = "2020-01-01T00:00:00Z"
    logged: list[tuple[str, str]] = []

    base = _ctx(tmp_path)
    ctx = CapabilityContext(
        run_id=base.run_id,
        node_run_id=base.node_run_id,
        node_key=base.node_key,
        iteration=base.iteration,
        attempt=base.attempt,
        idempotency_key=base.idempotency_key,
        artifact_dir=base.artifact_dir,
        workdir=None,
        log=lambda level, msg: logged.append((level, msg)),
        context={"device_locks": stale},
    )

    conflict = switch._device_lock_conflict(ctx, "lab-sw1")

    assert conflict is None
    assert any(level == "warn" and "已过期" in msg for level, msg in logged)


def test_device_name_is_not_normalised_on_our_side(tmp_path: Path) -> None:
    """设备名只 strip，不做小写化等单方面归一化。

    如果引擎存的键是 ``SW1`` 而我把它小写成 ``sw1`` 再查表，会**永远查不到**
    ——那看起来像在查、实际永远放行，是比不查更危险的假安全。归一化规则只能有
    一处（引擎），两侧必须逐字一致。
    """
    locks = {
        "SW1": {
            "run_id": "run_other",
            "node_run_id": "nr_other",
            "acquired_at": "2026-11-26T08:36:14Z",
            "expires_at": "2099-01-01T00:00:00Z",
        }
    }
    ctx = _ctx_with_locks(tmp_path, locks)

    # 大小写不同 = 不同的键，我们不擅自把它们当同一台
    assert switch._device_lock_conflict(ctx, "sw1") is None
    # 逐字相同才挡
    conflict = switch._device_lock_conflict(ctx, "SW1")
    assert conflict is not None and conflict.error.code == "DEVICE_BUSY"
