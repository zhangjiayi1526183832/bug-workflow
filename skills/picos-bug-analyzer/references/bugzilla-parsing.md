# Bugzilla 页面解析指南

## Bugzilla 版本识别

内部 Bugzilla 版本为标准 Bugzilla（基于 URL 模式 `show_bug.cgi`），可能为 4.x 或 5.x 版本。

## HTML 结构

Bugzilla 的 bug 详情页 HTML 通常包含以下关键区域：

### 主表格：bug 字段

字段以 `<table>` 内的 `<th>/<td>` 对呈现：

```html
<table>
  <tr>
    <th>Product:</th>
    <td>MyProduct</td>
    <th>Component:</th>
    <td>MyComponent</td>
  </tr>
  <tr>
    <th>Status:</th>
    <td>NEW</td>
    <th>Resolution:</th>
    <td>---</td>
  </tr>
  ...
</table>
```

### 中文字段名映射

Bugzilla 可能使用中文界面，以下是中英文字段名对应表：

| 中文标签 | 英文标签 | 字段 Key |
|----------|---------|-----------|
| 产品 | Product | product |
| 组件 | Component | component |
| 版本 | Version | version |
| 平台 | Platform | platform / rep_platform |
| 操作系统 | OS | op_sys |
| 优先级 | Priority | priority |
| 严重程度 / 严重性 | Severity | bug_severity |
| 状态 | Status | bug_status |
| 处理结果 / 解决 | Resolution | resolution |
| 报告人 / 提交者 | Reporter | reporter |
| 指派给 / 分配给 | Assigned To | assigned_to |
| 抄送 | CC | cc |
| 报告时间 | Reported | creation_ts |
| 修改时间 | Modified | delta_ts |
| 概要 / 标题 | Summary | short_desc |
| 描述 | Description | comment 0 |
| 评论 / 注释 | Comments | longdescs |
| 附件 | Attachments | attachments |

### 描述与评论区域

描述（Description）通常是第一个评论（comment #0），位于独立区域：

```html
<pre id="comment_text_0" class="bz_comment_text">
  这里是描述的文本内容...
</pre>
```

后续评论通常有类似结构：

```html
<div class="bz_comment">
  <div class="bz_comment_head">
    <span class="bz_comment_number">Comment 1</span>
    <span class="bz_comment_user">User Name</span>
    <span class="bz_comment_time">2024-01-15 10:30:00 CST</span>
  </div>
  <pre class="bz_comment_text" id="comment_text_1">
    评论内容...
  </pre>
</div>
```

### 附件区域

```html
<table class="bz_attachment">
  <tr>
    <td><a href="attachment.cgi?id=XXXXX">filename.ext</a></td>
    <td>application/octet-stream</td>
    <td>1024 bytes</td>
    <td>附件描述</td>
  </tr>
</table>
```

## 解析策略优先级

1. **结构化提取**：优先使用已知的 `<th>/<td>` 模式匹配字段
2. **CSS class 匹配**：查找 `.bz_*` 类的元素获取评论、附件
3. **文本搜索**：对于难以定位的字段，在整个页面中搜索关键词
4. **推断补全**：如果某个字段无法找到，标记为"未找到"而非猜测

## 常见问题

### 编码问题
Bugzilla 可能返回 GBK/GB2312 编码的页面。如果出现乱码，尝试：
```python
response.read().decode('gbk', errors='replace')
# 或者
response.read().decode('gb2312', errors='replace')
```

### 动态加载内容
部分 Bugzilla 版本可能使用 JavaScript 动态加载内容。如果关键内容缺失：
1. 检查 curl 响应中是否有 `<noscript>` 标签的备选内容
2. 考虑使用 `agent-browser` skill 通过浏览器渲染获取
