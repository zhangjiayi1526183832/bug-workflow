"""示例里的交付地址不能指向公共下载目录。

`/srv` 是 Apache 的 DocumentRoot，`/srv/vic` 又是 777 可写，示例一旦这么写，
照抄的人就会把未发布的镜像放到内网任何人不鉴权可下的地方。依据：ISSUE-SRV-VIC-1。
"""

from __future__ import annotations

import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

GUIDES = (
    "docs/HARNESS_INTEGRATION.md",
    "docs/CONFIG.md",
    "README.md",
    "schemas/bug_fix_input.json",
    "tools/gen_env_docs.py",
)


@pytest.mark.parametrize("rel", GUIDES)
def test_no_example_points_at_the_public_directory(rel: str) -> None:
    text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    assert "/vic/" not in text, f"{rel} 里还有 /vic/ 示例地址，换成 sftp:// 家目录"
    assert "http://build-host/vic" not in text
    assert "tftp://build-host/vic" not in text


def test_the_guidance_names_sftp_as_the_preferred_channel() -> None:
    text = (ROOT / "docs/HARNESS_INTEGRATION.md").read_text(encoding="utf-8")
    assert "sftp://" in text
    assert "不要用 `/srv`" in text
