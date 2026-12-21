---
name: picos-bug-analyzer
description: >
  从内部 Bugzilla（`$BUGZILLA_BASE_URL`，默认 http://bugzilla.example.internal/bugs/）获取 Bug 信息，深度分析 bug 根因、
  定位可疑代码区域、提出修复假设，生成结构化的 bug 分析报告并上传飞书云文档。
  当用户提到"分析 bug"、"bug 分析"、给出 Bug ID（如 #22012、bug 22012）、
  或贴出 Bugzilla URL（show_bug.cgi?id=XXXXX）时应触发此 skill。
  也适用于"帮我看看这个 bug"、"定位一下这个问题"等表述。
---

# Picos Bug 分析器

从 Bugzilla 拉取 bug，进行深度分析和根因推断，产出可供 AI 智能体
直接结合代码仓库定位修复的分析报告。

## 核心原则

**不做数据搬运工，做 bug 分析师。** 文档的意义在于让读者（人或 AI）读完就能
大致知道问题在哪里、该去哪里改。单纯把 Bugzilla 字段列出来没有价值 ——
要有推断、有判断、有指向。

**不要搜索当前工作目录中的代码。** 本 skill 的职责是生成分析报告，不是现场查代码。
报告是给后续会话（有代码仓库访问权限的智能体）使用的。元信息中已有组件名、
推测的模块和搜索关键词，足以指引后续排查。在当前工作目录中 grep 代码是浪费时间
且大概率找不到正确代码。

## 认证信息

- **Bugzilla 地址**: 从环境变量 `BUGZILLA_BASE_URL` 读（默认 `http://bugzilla.example.internal/bugs/`）
- **用户名**: 留空，从环境变量 `BUGZILLA_USER` 读
- **密码**: 留空，从环境变量 `BUGZILLA_PASS` 读

> 账号密码不写进仓库。第一次用之前 export 这两个变量，或写进 `~/.bashrc`：
> ```bash
> export BUGZILLA_USER='你的 Bugzilla 账号'
> export BUGZILLA_PASS='你的密码'
> ```

## 参考资源

编写"代码定位指引"章节时，参考以下文件：

- `references/owned-modules-map.md` — **负责模块专用定位映射**。命中 Recovery Procedures、CLI/aes256、Ping、L2 trace、NQM、MPLS 时必须优先使用；未命中时继续使用通用 `references/codebase-map.md`。
- `references/codebase-map.md` — **代码结构档案**（由代码 agent 生成），包含组件→路径映射、架构层次、命名约定。**未命中上述六模块时，编写"代码定位指引"必须继续优先参考此文件，不要凭空猜测路径。**
- `references/bugzilla-components.md` — 完整 Bugzilla Component 列表
- `references/bugzilla-parsing.md` — Bugzilla HTML 解析指南
- `references/code-structure-prompt.md` — 给代码 agent 的提示词，用于更新代码结构档案

## 飞书目标目录

- **目录**: bug管理文档
- **folder_token**: `IZsOfPOwIl2TaQdVLJScVHhYn3e`
- MCP 工具: `docx_builtin_import`

## 工作流程

### 步骤 1：提取 Bug ID 并抓取数据

从用户消息中识别 Bug ID（数字、`#22012`、完整 URL 等），然后使用内置脚本抓取：

```bash
python <skill-path>/scripts/fetch_bug.py <BUG_ID> | \
python <skill-path>/scripts/parse_bugzilla.py --bug-id <BUG_ID> --output-json
```

`--output-json` 输出 JSON 格式的原始数据，供 AI 分析使用。

### 步骤 2：深度分析（核心步骤）

**这是最重要的一步。** 必须仔细阅读 bug 描述、评论、复现步骤中的所有信息，
然后产出以下分析内容：

#### 负责模块路由与范围收敛

- 联合 Bugzilla Component、标题、描述、评论、CLI 命令和日志识别模块，不按单个关键词判断。
- Recovery Procedures 需识别 `rollback`、`commit confirmed`、`config history` 等配置恢复信号，不能因 `recovery` 误入 ERPS；L2 trace 同时识别 `tracemac`/`l2trace`；明确区分 Ping 与 NQM；MPLS 先区分 control plane/data plane。
- 命中 Recovery Procedures、CLI/aes256、Ping、L2 trace、NQM、MPLS 时，从 `references/owned-modules-map.md` 按主症状只选一条完整主链；默认 1 个主假设，证据确有歧义时最多增加 2 个备选假设。
- 输出 2–6 个按 bullet 或编号计数的优先代码点；每项只列一个主文件、类、函数、field、XRL 或 CLI node，并说明其链路角色。相邻模块只有满足专用映射中的扩大条件才列出，并说明原因；信息不足时列证据缺口，不以扩大目录代替证据。
- 未命中上述六模块时，回退现有 `references/codebase-map.md` 通用分析，行为不变。

#### 2.1 问题概述

用 2-3 句话描述 bug 的本质：
- 什么现象（用户看到了什么）
- 什么场景（什么操作/配置下触发）
- 影响范围（影响了什么功能/版本）

#### 2.2 复现路径

从描述中提取或重建复现步骤，格式化为清晰的 step-by-step。
包含环境信息（设备型号、软件版本、拓扑）。

#### 2.3 症状分析

从描述中提取关键证据：

- **错误信息/输出**: 实际观察到的异常输出、错误提示、日志
- **预期行为**: bug 报告中提到的或隐含的预期行为
- **实际行为**: bug 报告中实际观察到的行为
- **差异点**: 预期和实际的差距在哪里

#### 2.4 根因推断（Hypothesis）

基于可用的证据，推断可能的原因。负责模块默认给出 1 个主假设，证据确有歧义时最多增加 2 个备选假设；其他模块仍可给出 1-3 个假设，均按可能性排序：

对每个假设说明：
- **假设描述**: 一句话说明
- **证据支撑**: 哪些观察支持这个假设
- **可疑模块/文件**: 给出来源猜想（如 `lcmgr_rtl` 组件、`system-diag` 脚本等）；负责模块必须具体到 `references/owned-modules-map.md` 中的精确代码点，避免指向整个大目录
- **可能性评级**: 高/中/低

#### 2.5 代码定位指引

根据推断，给出具体的方向供后续结合代码仓库排查：

- **关键组件/模块**: Bugzilla 中记录的 Component、从描述中推断的相关模块
- **精确代码点（负责模块）**: 按专用映射定位到具体主文件、类、函数、field、XRL 或 CLI node，不得仅列整个大目录
- **可疑入口点**: 命令行入口、API 入口、配置加载点等
- **相关数据结构**: 涉及的配置项、状态字段、数据表等
- **搜索关键词**: 帮你在代码仓库中 grep 的关键词列表

#### 2.6 补充调查建议

如果信息不足，列出需要进一步确认的事项：
- 需要看哪些日志
- 需要确认什么配置
- 需要什么环境才能复现

### 步骤 3：生成分析报告

按以下模板生成最终 Markdown 文档（**不用保留原始 Bugzilla 信息**）：

```markdown
# Bug #<ID> 分析报告

> 创建时间: <YYYY-MM-DD HH:MM>

## 元信息

| 字段 | 值 |
|------|-----|
| Bug ID | #<ID> |
| URL | `$BUGZILLA_BASE_URL`/show_bug.cgi?id=<ID> |
| 产品 / 分类 | <Product> / <Classification> |
| 组件 | <Component> |
| 版本 | <Version> / <Milestone> |
| 设备型号 | <从描述中提取> |
| 软件版本 | <从描述中提取> |

## 问题概述

<2-3 句话描述 bug 的本质：现象、场景、影响范围>

## 复现路径

### 环境信息
- 设备型号: <...>
- 软件版本: <...>
- 拓扑: <...>

### 操作步骤
1. ...
2. ...
3. ...

## 症状分析

- **错误信息/输出**: 实际观察到的异常输出、错误提示、日志
- **预期行为**: bug 报告中提到的或隐含的预期行为
- **实际行为**: bug 报告中实际观察到的行为
- **差异点**: 预期和实际的差距在哪里

### 关键证据

**证据 1 — <标题>**:
```
<实际的错误信息或异常输出>
```

**证据 2 — <标题>**:
```
<信息>
```

### 预期 vs 实际

| | 预期行为 | 实际行为 |
|---|---------|---------|
| **<通道1>** | ... | ... |
| **<通道2>** | ... | ... |

### 核心矛盾

<一句话总结预期与实际的核心矛盾，点明 bug 的本质>

## 根因推断

### 假设 1（可能性：高/中/低）: <一句话描述>

**描述**: <详细说明>

**证据支撑**:
- <观察1>
- <观察2>

**可疑代码区域**:
- 模块: <xxx>
- 文件猜测: <xxx>
- 入口函数猜测: <xxx>

**修复方向**: <建议的修复方法>

### 假设 2（可能性：高/中/低）: ...

## 代码定位指引

### 关键组件

| 组件 | 说明 | 来源 |
|------|------|------|
| ... | ... | ... |

### 搜索关键词

| 关键词 | 用途 |
|--------|------|
| `<keyword1>` | 用于查找 <目的> |
| `<keyword2>` | 用于查找 <目的> |

### 建议排查路径

1. 第一步 — <说明>
2. 第二步 — <说明>
3. ...

## 补充调查建议

- [ ] 确认 <...>
- [ ] 检查 <...>
- [ ] 在 <环境> 上复现

```


### 步骤 4：保存本地

**保存路径**: VSCode 当前打开的工作区根目录。如果未打开任何工作区，则保存到桌面。

```bash
# 工作区根目录通常是 Codex 的当前工作目录（cwd）
# 先确认: 执行 pwd 查看当前路径
# 然后:
mkdir -p ./bug-reports
# 将报告写入 ./bug-reports/bug-<ID>-analysis.md

# 如果 pwd 显示 home 目录（无工作区）:
mkdir -p ~/Desktop/bug-reports
# 将报告写入 ~/Desktop/bug-reports/bug-<ID>-analysis.md
```

### 步骤 5：上传飞书

`docx_builtin_import` 工具**不支持指定文件夹**（源码硬编码了 `parent_node: '/'`），
因此需要两步操作：

**第一步 — 创建文档**（使用 `docx_builtin_import`）:

- **文档标题**: `Bug #<ID> 分析报告`
- **内容**: 读取 `bug-reports/bug-<ID>-analysis.md` 的原始内容，**直接作为 `markdown` 参数传入，不要做任何编码转换或转义**
- **重要**: 飞书会渲染 Markdown 格式（标题、表格、代码块等），如果传入的是转义后的字符串（如 `分析`），格式会全部丢失
- **重要**: 从返回结果中提取 `file_token`，这是后续移动操作需要的文档标识

**第二步 — 移动到 bug管理文档**（使用 `drive.v1.file.move`）:

- `path.file_token`: 第一步返回的 `file_token`
- `data.type`: `docx`
- `data.folder_token`: `IZsOfPOwIl2TaQdVLJScVHhYn3e`

**如果 MCP 工具不可用**：告知用户本地路径，请用户手动上传。

### 步骤 6：呈现结果

向用户展示：
1. **一句话结论** + 最可能的根因假设
2. **可疑代码区域** Top 3
3. **本地文件路径和飞书链接**
