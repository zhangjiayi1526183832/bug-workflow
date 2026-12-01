"""锁住：.env 在 build_parser 之前加载，命令行默认值从 .env 读。"""
import sys
from pathlib import Path

import pytest

from bugfix.mcp import server as server_mod


def test_main_loads_env_before_building_the_parser(tmp_path, monkeypatch):
    """`python -m bugfix.mcp.server` 这条入口也必须吃 .env。

    `build_parser()` 的每个 `--xxx` 默认值都是 `env_str(...)`，它在构造 parser
    那一刻取值。若 `load_env_files()` 放在 `parse_args` 之后，默认值早就定死成
    硬编码值了——用户「明明配了 .env」却整条链路不生效，而且没有任何报错。
    """
    env_file = tmp_path / ".env"
    env_file.write_text(
        "BUGFIX_DB=from-env.db\n"
        "BUGFIX_DEFINITIONS=env-defs\n"
        "BUGFIX_ARTIFACTS=env-arts\n"
        "BUGFIX_LOG_LEVEL=WARNING\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BUGFIX_ENV_FILE", str(env_file))

    captured: dict[str, object] = {}
    monkeypatch.setattr(
        server_mod, "run_stdio", lambda rt: captured.setdefault("rt", rt)
    )
    server_mod.main(["--transport", "stdio"])

    rt = captured["rt"]
    assert "env-defs" in str(rt.definitions_dir)
    assert "env-arts" in str(rt.artifact_root)


def test_build_parser_alone_still_reads_ambient_env(monkeypatch):
    """不经 main() 直接调 build_parser() 时，只能用真实环境变量（这是既有契约）。"""
    monkeypatch.setenv("BUGFIX_DB", "ambient.db")
    args = server_mod.build_parser().parse_args([])
    assert args.db == "ambient.db"
