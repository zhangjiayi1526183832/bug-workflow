#!/usr/bin/env python3
"""
解析 Bugzilla HTML 页面，提取结构化 bug 数据。

支持两种输出模式:
  --output-json  输出 JSON 格式的原始数据（供 AI 分析）
  --output-md    输出 Markdown 格式（传统模式，默认）

用法:
    python fetch_bug.py 22012 | python parse_bugzilla.py --bug-id 22012 --output-json
"""

import sys
import os
import re
import json
import argparse
from datetime import datetime


def parse_field_id(html: str, field_id: str) -> str:
    """从 select/input 元素中按 id 提取当前值。"""
    p = rf'<select[^>]*id="{field_id}"[^>]*>.*?<option[^>]*selected[^>]*>\s*(.*?)\s*</option>'
    m = re.search(p, html, re.DOTALL)
    if m:
        return m.group(1).strip()
    p = rf'<input[^>]*id="{field_id}"[^>]*value="([^"]*)"'
    m = re.search(p, html)
    if m:
        return m.group(1).strip()
    p = rf'<span[^>]*id="(?:field_label_)?{field_id}"[^>]*>(.*?)</span>'
    m = re.search(p, html, re.DOTALL)
    if m:
        return re.sub(r"<[^>]+>", "", m.group(1)).strip()
    return ""


def parse_comment_text(html: str, comment_num: int) -> str:
    """提取指定编号的评论内容（纯文本）。"""
    p = rf'id="comment_text_{comment_num}"[^>]*>(.*?)(?:</pre>|</div>)'
    m = re.search(p, html, re.DOTALL)
    if not m:
        return ""
    t = m.group(1)
    t = t.replace("&quot;", '"').replace("&amp;", "&")
    t = t.replace("&lt;", "<").replace("&gt;", ">")
    t = t.replace("&#39;", "'").replace("&#64;", "@")
    t = re.sub(r"<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    # 去掉尾部 UI 残留: 单独的 [tag] [reply] 行
    lines = t.split("\n")
    while lines and lines[-1].strip() in ("[tag]", "[reply]", "", " "):
        lines.pop()
    t = "\n".join(lines).strip()
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def parse_reported_modified(html: str) -> dict:
    """提取报告人、报告时间、修改时间。"""
    result = {"reporter": "", "reported_time": "", "modified_time": ""}

    m = re.search(r"Reported:\s*</th>\s*<td[^>]*>(.*?)</td>", html, re.DOTALL)
    if m:
        raw = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        parts = raw.split(" by ", 1)
        if len(parts) == 2:
            result["reported_time"] = parts[0].strip()
            result["reporter"] = parts[1].strip()
        else:
            result["reported_time"] = raw

    m = re.search(r"Modified:\s*</th>\s*<td[^>]*>(.*?)</td>", html, re.DOTALL)
    if m:
        result["modified_time"] = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        result["modified_time"] = re.sub(r"\s*\(History\)\s*", "", result["modified_time"])

    return result


def parse_comments_with_authors(html: str) -> list:
    """提取带作者和时间的评论列表。"""
    comments = []
    p = r'<div[^>]*class="bz_comment(?=[\s"])[^>]*>(.*?)(?=<div[^>]*class="bz_comment(?=[\s"])|\Z)'
    for i, m in enumerate(re.finditer(p, html, re.DOTALL)):
        div = m.group(1)

        am = re.search(r'<span[^>]*class="[^"]*bz_comment_user[^"]*"[^>]*>\s*(.*?)\s*</span>', div, re.DOTALL)
        author = re.sub(r"<[^>]+>", "", am.group(1)).strip() if am else ""

        tm = re.search(r'<span[^>]*class="[^"]*bz_comment_time[^"]*"[^>]*>\s*(.*?)\s*</span>', div, re.DOTALL)
        time_str = re.sub(r"<[^>]+>", "", tm.group(1)).strip() if tm else ""

        text_m = re.search(r'<(?:pre|div)[^>]*id="comment_text_\d+"[^>]*>(.*?)(?:</pre>|</div>)', div, re.DOTALL)
        text = text_m.group(1) if text_m else ""
        text = text.replace("&quot;", '"').replace("&amp;", "&")
        text = text.replace("&lt;", "<").replace("&gt;", ">")
        text = text.replace("&#39;", "'").replace("&#64;", "@")
        text = re.sub(r"<br\s*/?>", "\n", text)
        text = re.sub(r"<[^>]+>", "", text).strip()

        # 去掉尾部 UI 残留
        lines = text.split("\n")
        while lines and lines[-1].strip() in ("[tag]", "[reply]", "", " "):
            lines.pop()
        text = "\n".join(lines).strip()

        comments.append({"num": str(i), "author": author, "time": time_str, "text": text})

    return comments


def parse_attachments(html: str) -> list:
    """提取附件列表。"""
    attachments = []
    p = r'<a[^>]*href="(attachment\.cgi\?id=\d+)"[^>]*>\s*(.*?)\s*</a>'
    for m in re.finditer(p, html):
        href = m.group(1)
        name = m.group(2).strip()
        tail = html[m.end():m.end() + 500]
        tds = re.findall(r"<td[^>]*>\s*(.*?)\s*</td>", tail, re.DOTALL)
        mime_type = re.sub(r"<[^>]+>", "", tds[0]).strip() if len(tds) > 0 else ""
        size_str = re.sub(r"<[^>]+>", "", tds[1]).strip() if len(tds) > 1 else ""
        desc = re.sub(r"<[^>]+>", "", tds[3]).strip() if len(tds) > 3 else ""
        attachments.append({"name": name, "url": href, "type": mime_type, "size": size_str, "desc": desc})
    return attachments


def extract_all_fields(html: str) -> dict:
    """提取所有 Bugzilla 字段。"""
    field_ids = [
        "short_desc", "product", "classification", "component",
        "version", "target_milestone", "rep_platform", "op_sys",
        "priority", "bug_severity", "bug_status", "resolution",
        "assigned_to", "qa_contact", "newcc",
        "cf_regression_bug", "cf_verification_failed", "cf_introduce_by",
        "cf_internaltype",
    ]
    fields = {}
    for fid in field_ids:
        val = parse_field_id(html, fid)
        if val:
            fields[fid] = val
    return fields


def extract_metadata(html: str) -> dict:
    """生成 JSON 格式的完整结构化数据。"""
    fields = extract_all_fields(html)
    rpt = parse_reported_modified(html)
    description = parse_comment_text(html, 0)
    comments = [c for c in parse_comments_with_authors(html) if c.get("num") != "0"]
    attachments = parse_attachments(html)

    title_m = re.search(r"<title>(.*?)</title>", html)
    title = title_m.group(1).strip() if title_m else ""

    html_decode = (lambda s: (s or "").replace("&#64;", "@").replace("&#39;", "'")
                   .replace("&quot;", '"').replace("&amp;", "&"))

    return {
        "id": fields.get("id", 0),
        "url": "",
        "title": title,
        "fields": {k: html_decode(v) for k, v in fields.items()},
        "reporter": rpt["reporter"],
        "reported_time": rpt["reported_time"],
        "modified_time": rpt["modified_time"],
        "description": description,
        "comments": comments,
        "attachments": attachments,
    }


def generate_markdown(data: dict, bug_id: int, base_url: str) -> str:
    """从 JSON 数据生成 Markdown 文档。"""
    f = data["fields"]

    def g(k, d="未提供"):
        return f.get(k, d) or d

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    bug_url = f"{base_url.rstrip('/')}/show_bug.cgi?id={bug_id}"

    md = f"""# Bug #{bug_id}: {g('short_desc', '未知')}

## 元信息

| 字段 | 值 |
|------|-----|
| **Bug ID** | #{bug_id} |
| **URL** | {bug_url} |
| **产品** | {g('product')} |
| **分类** | {g('classification')} |
| **组件** | {g('component')} |
| **版本** | {g('version')} |
| **目标里程碑** | {g('target_milestone')} |
| **平台** | {g('rep_platform')} / {g('op_sys')} |
| **严重程度** | {g('bug_severity')} |
| **优先级** | {g('priority')} |
| **状态** | {g('bug_status')} |
| **指派给** | {g('assigned_to')} |
| **QA 联系人** | {g('qa_contact')} |
| **报告人** | {data.get('reporter', '未提供')} |
| **报告时间** | {data.get('reported_time', '未提供')} |
| **最后修改** | {data.get('modified_time', '未提供')} |
| **回归Bug** | {g('cf_regression_bug')} |
| **引入者** | {g('cf_introduce_by')} |

## 原始描述

{data.get('description', '（未提供）')}

## 评论记录

"""
    for c in data.get("comments", []):
        author = c.get("author", "?")
        time_str = c.get("time", "")
        text = c.get("text", "")
        if text.strip():
            md += f"### 评论 #{c['num']} — {author} ({time_str})\n\n{text}\n\n"

    if not data.get("comments"):
        md += "（无评论）\n\n"

    md += "## 附件\n\n"
    atts = data.get("attachments", [])
    if atts:
        md += "| 文件名 | 类型 | 大小 | 描述 |\n"
        md += "|--------|------|------|------|\n"
        for a in atts:
            md += f"| [{a['name']}]({a['url']}) | {a['type']} | {a['size']} | {a['desc']} |\n"
    else:
        md += "（无附件）\n"

    md += f"\n---\n\n*此文档由 Picos Bug Analyzer 生成于 {now}*\n"
    return md


def main():
    p = argparse.ArgumentParser(description="Parse Bugzilla HTML")
    p.add_argument("--bug-id", type=int, required=True)
    p.add_argument("--base-url", default=os.environ.get("BUGZILLA_BASE_URL", "http://bugzilla.example.internal/bugs/"))
    p.add_argument("--output-json", action="store_true", help="Output JSON (for AI analysis)")
    p.add_argument("--output-md", action="store_true", default=True, help="Output Markdown")
    args = p.parse_args()

    try:
        html = sys.stdin.read()
    except UnicodeDecodeError:
        html = sys.stdin.buffer.read().decode("utf-8", errors="replace")

    if not html.strip():
        print("错误：未收到 HTML 内容", file=sys.stderr)
        sys.exit(1)

    data = extract_metadata(html)
    data["id"] = args.bug_id
    data["url"] = f"{args.base_url.rstrip('/')}/show_bug.cgi?id={args.bug_id}"

    if args.output_json:
        json.dump(data, sys.stdout, ensure_ascii=False, indent=2)
    else:
        print(generate_markdown(data, args.bug_id, args.base_url))


if __name__ == "__main__":
    main()
