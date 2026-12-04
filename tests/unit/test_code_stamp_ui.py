"""控制台头部的「代码版本戳」真的接到了渲染路径上。

后端已经在 ``/api/health`` 的 ``code`` 字段给了 ``loaded_at`` / ``code_mtime`` /
``stale``（ISSUE-SERVICE-STALE-CODE-1），但如果前端只是把这个对象接住了、没渲染，
用户看到的仍然是一个「什么都没说」的页面——这正是那个事故的形态：跑完一整轮
build 才发现服务是两天前启动的旧代码。

分两层锁：

1. 结构断言（不依赖 node）：节点、样式类、refresh 调用都在。
2. 行为断言（有 node 才跑）：把 ``renderCodeStamp`` 从真页里抠出来，用最小 DOM
   桩执行，检查 stale / 正常 / 非 git / 缺字段四个分支的实际输出。

为什么抠函数而不是起浏览器：控制台是单文件静态页 + 原生 JS，没有构建期检查；
起 e2e 造价过高。抠出来执行既跑的是**上线的那份源码**，又能在单元测试里秒级完成。
没有 node 就跳过行为层（不把 node 变成跑测试的前置依赖），结构层仍然守着。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[2] / "bugfix" / "api" / "static" / "index.html"

#: 真正接线：``renderCodeStamp(h.code)`` / ``renderCodeStamp(body.code)``。
#: 只匹配名字不够 —— 改成 ``renderCodeStamp(null)`` 名字还在，页面却永远藏着戳。
_RE_WIRED = re.compile(r"renderCodeStamp\(\s*[\w.$]*\.code\s*\)")


def _src() -> str:
    return HTML.read_text(encoding="utf-8")


def test_stamp_node_and_style_exist() -> None:
    """节点、样式类与两种状态都得在静态页里。"""
    src = _src()
    assert 'id="code-stamp"' in src
    assert ".code-stamp {" in src
    assert ".code-stamp.stale {" in src


def test_health_refresh_feeds_the_stamp() -> None:
    """``/api/health`` 的 code 字段要真的喂给渲染函数，不能只写在 fetch 里。

    这里必须锁「传的是什么」：只断言 ``renderCodeStamp`` 这个名字出现过是不够的，
    把它改成 ``renderCodeStamp(null)`` 名字还在、页面却永远藏着版本戳。
    """
    src = _src()
    assert "renderCodeStamp" in src
    assert "refreshCodeStamp" in src
    assert '"/api/health"' in src
    # 轮询入口里要调到，否则页面首屏之后永远不更新
    assert "refreshCodeStamp()" in src
    # 真正接线：health 的 code 字段必须被传进去
    assert _RE_WIRED.search(src), "refreshCodeStamp 没有把 h.code 交给 renderCodeStamp"


# ---------------------------------------------------------------- 行为层


def _node_js() -> str:
    return shutil.which("node") or ""


needs_node = pytest.mark.skipif(not _node_js(), reason="没有 node，跳过前端行为断言")


_JS_RUNNER = r"""
import fs from 'node:fs';
const html = fs.readFileSync(process.argv[2], 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][0][1];
const pick = (re, label) => {
  const m = js.match(re);
  if (!m) throw new Error('没有找到 ' + label + '，页面结构变了');
  return m[0];
};
// 只抠这三个：$ 是 getElementById 的别名，其余两个是要验的渲染逻辑。
const src = [
  pick(/const \$ = \(id\) => document\.getElementById\(id\);/, '$'),
  pick(/function fmtTime\(s\)[\s\S]*?\n}/, 'fmtTime'),
  pick(/function renderCodeStamp\(code\)[\s\S]*?\n}/, 'renderCodeStamp'),
].join('\n');

const nodes = {};
const document = {
  getElementById: (id) => (nodes[id] ||= { id, textContent: '', className: '', hidden: false, title: '' }),
};
const { renderCodeStamp } = new Function('document', src + '\nreturn {renderCodeStamp};')(document);
const node = () => nodes['code-stamp'];
const out = [];
const snap = (tag) => out.push({
  tag,
  hidden: node().hidden,
  cls: node().className,
  text: node().textContent,
  title: node().title,
});

// 1) 正常：磁盘代码没被动过，只显示 HEAD
renderCodeStamp({
  loaded_at: '2026-12-04T04:34:58Z',
  code_mtime: '2026-12-04T04:32:27Z',
  git_head: '98235ab',
  stale: false,
});
snap('clean');

// 2) 脏：改了代码没重启 —— 必须标红、带警告词、tooltip 给出两个时间
renderCodeStamp({
  loaded_at: '2026-12-04T04:34:58Z',
  code_mtime: '2026-12-04T04:36:01Z',
  git_head: '98235ab',
  stale: true,
});
snap('stale');

// 3) 非 git 检出：没有 sha 时退化成 non-git，不能留空
renderCodeStamp({
  loaded_at: '2026-12-04T04:34:58Z',
  code_mtime: '2026-12-04T04:36:01Z',
  git_head: '',
  stale: true,
});
snap('nogit');

// 4) 后端没给这一块（老版本服务）：整块藏起来，不留空壳
renderCodeStamp(null);
snap('null');

console.log(JSON.stringify(out));
"""


@needs_node
def test_stamp_renders_all_branches() -> None:
    """四个分支的实际输出（跑的是页面上线的那段源码）。"""
    with tempfile.TemporaryDirectory() as tmp:
        runner = Path(tmp) / "run.mjs"
        runner.write_text(_JS_RUNNER, encoding="utf-8")
        proc = subprocess.run(
            [_node_js(), str(runner), str(HTML)],
            capture_output=True,
            text=True,
            # 必须显式 utf-8：Windows 上 text=True 默认用本地代码页（GBK），
            # 而 node 输出的是 UTF-8 —— 中文一变就 UnicodeDecodeError，
            # 表现为 stdout 为 None 加一个 reader 线程异常，看不出是编码问题。
            encoding="utf-8",
            timeout=60,
        )
    assert proc.returncode == 0, proc.stderr
    rows = {row["tag"]: row for row in json.loads(proc.stdout)}

    clean = rows["clean"]
    assert clean["hidden"] is False
    assert clean["cls"] == "code-stamp"
    assert clean["text"] == "98235ab", "正常态不要把时间糊在头部"
    assert "未变更" in clean["title"]

    stale = rows["stale"]
    assert stale["cls"] == "code-stamp stale", "stale 必须换样式类才标得红"
    assert "未重启" in stale["text"] and "98235ab" in stale["text"]
    assert "旧逻辑" in stale["title"], "tooltip 要说清后果，不只是报个时间"

    assert "non-git" in rows["nogit"]["text"], "没有 sha 时要有明确占位"

    assert rows["null"]["hidden"] is True, "后端没给就得藏起来，不能留空壳"
