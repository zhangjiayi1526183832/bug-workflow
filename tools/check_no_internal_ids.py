#!/usr/bin/env python3
r"""提交前扫描：仓库里不许出现凭据。

为什么需要这个脚本
------------------
把令牌 / 私钥误提交进仓库是**不可逆**的：GitHub 上即便
``git push --force`` 覆盖了历史，旧提交仍可按完整 SHA 直接读取（强推不删
对象），要彻底消除只能删库重建。所以把「检查」从人的记忆里挪到脚本里。

地址也算凭据
------------
早先这里写着「本仓库只在内网用，地址按实际写是刻意的」——那条策略错了：
仓库后来要给外部同事 clone，真实构建机地址、设备管理地址、账号、密码一起
被推上去了。地址泄露的直接后果是别人能用你的设备和编译资源。
所以内网 IPv4（RFC1918）现在**也在拦截范围**里。RFC5737 的文档地址
（192.0.2.0/24、198.51.100.0/24、203.0.113.0/24）与 *.example.internal
是唯一允许的写法。

两层规则
--------
1. **通用规则**（写在本文件里，可公开）：GitLab/GitHub 令牌格式、私钥头、
   AWS 风格 access key、RFC1918 内网 IPv4。
2. **站点规则**（写在 ``.githooks/internal_ids.local``，**该文件被
   gitignore，不进仓库**）：本单位的主机名、内网域名、人员账号、内网目录
   等字面量。

为什么站点规则必须放在仓库外
----------------------------
扫描器要把「要抓的东西」写成字面量。如果这些字面量本身就在仓库里，那扫描
器自己就成了泄漏源——它在源码里列出了全部内网主机名。所以站点规则单独放
本地文件，仓库里只留一份 ``internal_ids.example`` 占位示例。

用法
----
    python tools/check_no_internal_ids.py            # 扫 git 已跟踪的文件
    python tools/check_no_internal_ids.py --staged   # 只扫暂存区（pre-commit 用）

退出码：0 = 干净，1 = 有命中（打印 文件:行:匹配），2 = 环境/规则文件有问题。

站点规则文件格式（每行 ``名字<TAB>正则``，``#`` 开头为注释）::

    内部主机名\tpicos-[a-z]+
    内部人员\tmy\.name

路径可用环境变量 ``INTERNAL_ID_PATTERNS`` 覆盖。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

# 通用规则：凭据 + 内网地址。
# RFC1918 三段都拦；RFC5737 文档地址（192.0.2.x / 198.51.100.x / 203.0.113.x）
# 是官方占位符，允许出现，所以不匹配。
_GENERIC_PATTERNS: tuple[tuple[str, str], ...] = (
    ("GitLab / GitHub 凭据", r"\bglpat-[A-Za-z0-9_\-]{8,}|\bgh[pousr]_[A-Za-z0-9]{20,}"),
    ("私钥", r"BEGIN [A-Z ]*PRIVATE KEY"),
    ("AWS 风格 access key", r"\bAKIA[0-9A-Z]{16}\b"),
    (
        "内网 IPv4（RFC1918）",
        r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])",
    ),
    # 明文密码赋值。拆两条是因为源码里的 ``password = value.partition(...)``
    # 和测试里的 ``password=SECRET`` 都是代码而不是配置——按「源码只认带引号的
    # 字面量」区分，不靠维护一份函数名白名单。
    (
        "明文密码赋值（带引号）",
        r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9_]*password|passwd|passphrase)\s*[:=]\s*[\"']"
        r"(?!<|\$|\*\*\*|\{|change-me)[^\"']{3,}",
    ),
)

#: 只在非源码文件里生效的规则。源码里 ``password = getpass()`` 之类是正常写法，
#: 只有写成带引号的字面量才算泄漏（那条在上面）。
_NON_SOURCE_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "明文密码赋值（不带引号）",
        r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9_]*password|passwd|passphrase)\s*[:=]\s*"
        r"(?!<|\$|\*\*\*|\{|change-me|[\"']|[A-Za-z_]+\()"
        r"(?![A-Za-z_]+\.[A-Za-z_])\S{3,}",
    ),
)

_DEFAULT_RULES = Path(".githooks/internal_ids.local")

#: 按后缀区分「源码」与「配置/文档」：源码里 password 赋值是代码，配置里是真凭据。
SOURCE_SUFFIXES = frozenset({".py", ".js", ".ts", ".sh", ".ps1", ".bat"})

# 本脚本自己必须跳过：通用规则的正则里写着它要抓的字面量，扫自己会永远命中。
# 这是扫描器的固有自指问题，不是漏检。
_SELF = Path(__file__).resolve()

#: 守卫自己的用例文件也必须跳过：它要断言「带引号的密码会被抓」，就得在源码里
#: 写出 `password: "hacker2"` 这种样本。不跳过的话守卫永远拦自己，改规则的人
#: 只好把它加进白名单——那比在这里点明一句更糟。
_SELF_TESTS = {Path("tests/unit/test_guard_patterns.py").resolve()}

# 明显不该被扫描的二进制/生成物（正常也进不了 git，保险起见仍排除）。
_SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar",
    ".bin", ".qcow2", ".sqsh", ".sqlite3", ".db", ".pyc",
}


def _git(*args: str) -> str:
    """调 git 拿文件列表；失败抛 RuntimeError（含原始 stderr）。"""
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} 失败: {out.stderr.strip()}")
    return out.stdout


def _tracked_files(staged: bool) -> list[Path]:
    """已跟踪文件（staged=True 时只取暂存区新增/修改的）。"""
    if staged:
        raw = _git("git", "diff", "--cached", "--name-only", "--diff-filter=ACMR")
    else:
        raw = _git("git", "ls-files")
    files: list[Path] = []
    for line in raw.splitlines():
        name = line.strip()
        if not name:
            continue
        path = Path(name)
        if path.suffix.lower() in _SKIP_SUFFIXES:
            continue
        if not path.is_file():
            continue
        if path.resolve() == _SELF or path.resolve() in _SELF_TESTS:
            continue
        files.append(path)
    return files


class _SiteRuleError(RuntimeError):
    """站点规则文件存在但写错了——不能静默降级成「只跑通用规则」。"""


def _load_site_patterns() -> tuple[list[tuple[str, str]], str | None]:
    """读站点规则，返回 (规则列表, 提示)。

    文件不存在 → 返回空规则 + 一句「只跑了通用规则」的提示（不算错误）。
    文件存在但格式/正则写错 → 抛 ``_SiteRuleError``，让调用方以 2 退出：
    配错了却静默通过，比不配更危险。
    """
    raw_path = os.environ.get("INTERNAL_ID_PATTERNS") or str(_DEFAULT_RULES)
    path = Path(raw_path)
    if not path.is_file():
        return [], (
            f"未找到站点规则 {path}，本次只跑了通用规则（令牌/私钥/access key）。"
            f"\n  需要额外守住某些字面量时，复制 {path.with_name('internal_ids.example')}"
            f"\n  为该路径并填入。该文件不进仓库。"
        )

    rules: list[tuple[str, str]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" not in line:
            raise _SiteRuleError(f"{path}:{lineno}: 每行必须是「名字<TAB>正则」，实际是 {line!r}")
        name, pattern = line.split("\t", 1)
        try:
            re.compile(pattern)
        except re.error as exc:
            raise _SiteRuleError(f"{path}:{lineno}: 正则写错了（{exc}）：{pattern!r}") from exc
        rules.append((name.strip(), pattern))
    return rules, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="只扫暂存区（pre-commit 用）")
    args = parser.parse_args()

    try:
        files = _tracked_files(args.staged)
    except RuntimeError as exc:
        print(f"[check] 拿不到文件列表：{exc}", file=sys.stderr)
        return 2

    try:
        site_rules, note = _load_site_patterns()
    except _SiteRuleError as exc:
        print(f"[check] 站点规则有问题：{exc}", file=sys.stderr)
        return 2

    generic = [(name, re.compile(pattern)) for name, pattern in (*_GENERIC_PATTERNS, *site_rules)]
    non_source = [(name, re.compile(pattern)) for name, pattern in _NON_SOURCE_PATTERNS]
    hits: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # 二进制或读不了，跳过
        rules = generic if path.suffix.lower() in SOURCE_SUFFIXES else generic + non_source
        for lineno, line in enumerate(text.splitlines(), start=1):
            for name, pattern in rules:
                match = pattern.search(line)
                if match:
                    hits.append(f"{path}:{lineno}: [{name}] {match.group(0)}")
                    break

    if hits:
        print(f"[check] 发现 {len(hits)} 处凭据：", file=sys.stderr)
        for hit in hits:
            print(f"  {hit}", file=sys.stderr)
        print(
            "\n凭据不该进仓库：换成环境变量引用（.env 已被 gitignore）或删掉。",
            file=sys.stderr,
        )
        print(
            "已提交的历史不会因此消失——强推不删对象，旧提交仍可按 SHA 读取。",
            file=sys.stderr,
        )
        return 1

    if note:
        print(f"[check] {note}", file=sys.stderr)
    scope = "暂存区" if args.staged else "已跟踪"
    print(f"[check] 干净：扫了 {scope} {len(files)} 个文件，无凭据。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
