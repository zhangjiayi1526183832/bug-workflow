#!/usr/bin/env python3
"""
从 Bugzilla 抓取 Bug 页面 HTML（支持登录认证）。

用法:
    python fetch_bug.py <BUG_ID> [--base-url URL]
    python fetch_bug.py 22012

认证信息通过环境变量 BUGZILLA_USER / BUGZILLA_PASS 或脚本内置默认值提供。
输出: 原始 HTML 到 stdout（供 parse_bugzilla.py 管道接收）
"""

import sys
import os
import argparse
import urllib.request
import urllib.parse
import http.cookiejar
import ssl
import re


# 账号密码不写进仓库：从环境变量读（见 SKILL.md「认证信息」）。
DEFAULT_USER = ""
DEFAULT_PASS = ""
DEFAULT_BASE_URL = os.environ.get("BUGZILLA_BASE_URL", "http://bugzilla.example.internal/bugs/")


def create_opener():
    """创建带 SSL 忽略和 Cookie 管理的 opener。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPRedirectHandler(),
    )


def login(opener, bug_url: str, user: str, password: str) -> bool:
    """登录 Bugzilla，返回是否成功。"""
    # Step 1: GET login page（获取 cookie 和 CSRF token）
    req = urllib.request.Request(bug_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    })
    resp = opener.open(req, timeout=30)
    login_html = resp.read().decode("utf-8", errors="replace")

    # 检查是否已经登录或无需登录
    if "Bugzilla needs a legitimate login" not in login_html:
        return True  # 无需登录

    # Step 2: 解析登录表单获取 token
    token = ""
    token_m = re.search(r'name="Bugzilla_login_token"\s+value="([^"]*)"', login_html)
    if token_m:
        token = token_m.group(1)

    # Step 3: POST 登录
    form_data = {
        "Bugzilla_login": user,
        "Bugzilla_password": password,
        "GoAheadAndLogIn": "Log in",
        "id": re.search(r"id=(\d+)", bug_url).group(1) if "id=" in bug_url else "",
        "Bugzilla_login_token": token,
        "Bugzilla_restrictlogin": "on",
    }
    data = urllib.parse.urlencode(form_data).encode()

    action_url = re.search(
        r'action="([^"]+)"',
        login_html[login_html.find("login_form"):],
    )
    action = action_url.group(1) if action_url else bug_url.split("?")[0]
    if action.startswith("http"):
        pass
    elif action.startswith("/"):
        action = DEFAULT_BASE_URL.rstrip("/").rsplit("/", 1)[0] + action
    else:
        action = DEFAULT_BASE_URL.rstrip("/") + "/" + action

    req2 = urllib.request.Request(action, data=data, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": bug_url,
        "Origin": DEFAULT_BASE_URL.rstrip("/").rsplit("/", 1)[0],
    })

    try:
        resp2 = opener.open(req2, timeout=30)
        final_html = resp2.read().decode("utf-8", errors="replace")
        if "Invalid Login" in final_html:
            print("错误: Bugzilla 登录失败 - 用户名或密码不正确", file=sys.stderr)
            sys.exit(1)
        if "Untrusted" in final_html:
            print("错误: Bugzilla CSRF 验证失败，请重试", file=sys.stderr)
            sys.exit(1)
        return True
    except urllib.error.HTTPError as e:
        print(f"错误: 登录请求失败 HTTP {e.code}", file=sys.stderr)
        sys.exit(1)


def fetch_bug(bug_id: int, base_url: str = DEFAULT_BASE_URL,
              user: str = "", password: str = "") -> str:
    user = user or os.environ.get("BUGZILLA_USER", DEFAULT_USER)
    password = password or os.environ.get("BUGZILLA_PASS", DEFAULT_PASS)

    bug_url = f"{base_url.rstrip('/')}/show_bug.cgi?id={bug_id}"
    opener = create_opener()

    login(opener, bug_url, user, password)

    # Fetch the bug page (已登录)
    req = urllib.request.Request(bug_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    })
    try:
        resp = opener.open(req, timeout=30)
        raw = resp.read()
        for encoding in ["utf-8", "gbk", "gb2312", "latin-1"]:
            try:
                return raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        print(f"连接错误: {e.reason}", file=sys.stderr)
        print("请检查: 1) 网络连接 2) VPN 是否已连接 3) Bugzilla 服务是否运行", file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Fetch Bugzilla bug page HTML")
    parser.add_argument("bug_id", type=int, help="Bug ID number")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help=f"Bugzilla base URL (default: {DEFAULT_BASE_URL})")
    parser.add_argument("--user", default="", help="Bugzilla login email")
    parser.add_argument("--password", default="", help="Bugzilla login password")
    args = parser.parse_args()

    html = fetch_bug(args.bug_id, args.base_url, args.user, args.password)
    print(html)


if __name__ == "__main__":
    main()
