"""守卫的通用规则要真的拦得住内网地址与明文密码。

这些规则是事故的复盘产物：仓库曾经把真实构建机地址、设备管理地址、账号和
密码一起推到了 GitHub，当时 docstring 里写着「本仓库只在内网用，地址按实际
写是刻意的」。规则一改就没人验证过，所以这里直接对着正则断言。
"""
# 样本地址一律用与本机无关的私网段：这个文件本身也在守卫的跳过名单里，
# 但它仍然是仓库可见的源码，写真实地址就是把扫描器变成泄漏源。

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

_GUARD = Path(__file__).resolve().parents[2] / "tools" / "check_no_internal_ids.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("_guard_under_test", _GUARD)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _compiled(guard, name_fragment: str) -> re.Pattern[str]:
    for name, pattern in guard._GENERIC_PATTERNS:
        if name_fragment in name:
            return re.compile(pattern)
    raise AssertionError(f"没有名为 {name_fragment!r} 的通用规则")


@pytest.mark.parametrize(
    "text",
    [
        "host: 10.123.45.67",
        "mgmt_ip: 10.99.1.2",
        "http://10.55.66.77:51/repo",
        "    host: 172.16.5.4",
        "  172.31.255.1",
        " 192.168.100.1",
    ],
)
def test_private_ipv4_is_caught(guard, text):
    pattern = _compiled(guard, "内网 IPv4")
    assert pattern.search(text), text


@pytest.mark.parametrize(
    "text",
    [
        "host: 192.0.2.10",          # RFC5737 文档地址，占位符专用
        "mgmt_ip: 198.51.100.23",
        "http://203.0.113.7/x",
        "build-host.example.internal",
        "version 9.8.7-fixbug-18897-EC1/bdc7bfe9b1",
        "port 1721",
        "8.8.8.8",
    ],
)
def test_documentation_and_public_addresses_are_allowed(guard, text):
    pattern = _compiled(guard, "内网 IPv4")
    assert not pattern.search(text), text


@pytest.mark.parametrize(
    "text",
    [
        'password: "pica8"',
        'PASSWORD="not-a-real-pw"',
        "password: 'hunter2'",
        'scp_password: "abc123"',
    ],
)
def test_quoted_password_is_caught_in_any_file(guard, text):
    pattern = _compiled(guard, "带引号")
    assert pattern.search(text), text


@pytest.mark.parametrize(
    "text",
    [
        'password: "***"',
        'password: "<设备密码>"',
        'password: "${DEVICE_PASSWORD}"',
        'password: ""',
        'password: "change-me"',
    ],
)
def test_placeholders_are_not_flagged(guard, text):
    pattern = _compiled(guard, "带引号")
    assert not pattern.search(text), text


def test_source_code_assignments_are_not_treated_as_literals(guard):
    """源码里 `password = value.partition(":")[2]` 是代码，不是配置。"""
    pattern = _compiled(guard, "带引号")
    assert not pattern.search('password = value.partition(":")[2]')
    assert not pattern.search("password=password")
    assert not pattern.search("password = _prompt()")


def test_guard_skips_itself(guard):
    """扫描器的正则在源码里就是那些字面量，扫自己会永远命中。"""
    assert guard._SELF.name == "check_no_internal_ids.py"


def test_non_source_rule_only_applies_outside_source_files(guard):
    """不带引号的赋值只对配置文件生效，源码后缀走通用规则。"""
    assert guard._NON_SOURCE_PATTERNS
    assert ".py" in guard.SOURCE_SUFFIXES
    assert ".yaml" not in guard.SOURCE_SUFFIXES
