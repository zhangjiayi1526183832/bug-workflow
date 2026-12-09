# Bug 修复报告 · #{{ inputs.bug_id }}

> 本报告由 Bug Fix 工作流自动生成，内容全部来自各节点产出的结构化结果与证据。
> **未提交、未推送、未合并** —— 改动保留在工作区内，等待人工审查。

---

## 1. 缺陷信息

| 项 | 内容 |
|---|---|
| 缺陷号 | {{ inputs.bug_id }} |
| 标题 | {{ inputs.title }} |
| 组件 | {{ inputs.component or '缺失：需补充 Bugzilla Component' }} |
| 严重程度 | {{ inputs.severity or '缺失' }} |
| 优先级 | {{ inputs.priority or '缺失' }} |
| 软件版本 | {{ inputs.version or '缺失：需补充版本信息' }} |
| 复现设备 | {{ inputs.device or '缺失：需补充设备标识' }} |
| 报告人 | {{ inputs.reporter or '缺失' }} |

{% if inputs.description %}
### 缺陷描述

{{ inputs.description }}
{% endif %}

{% if inputs.comments %}
### 关键评论

{% for c in inputs.comments %}
- {{ c }}
{% endfor %}
{% endif %}

---

## 2. 问题根本原因

{% if analysis and analysis.root_cause %}
{{ analysis.root_cause }}

- **置信度**：{{ analysis.confidence if analysis.confidence is not none else '缺失' }}
- **是否需要上机复现**：{{ '是' if analysis.needs_repro else '否' }}
{% if analysis.conclusive is defined %}- **是否已确认收敛**：{{ '是' if analysis.conclusive else '否' }}{% endif %}

{% if analysis.suspected_files %}
**可疑代码位置**

{% for f in analysis.suspected_files %}
- `{{ f }}`
{% endfor %}
{% endif %}

{% if analysis.suspected_functions %}
**可疑函数/类**

{% for f in analysis.suspected_functions %}
- `{{ f }}`
{% endfor %}
{% endif %}
{% else %}
**缺失**：分析节点未产出根因结论。需要补充：重新运行 analyze 节点或人工确认根因。
{% endif %}

---

## 3. 复现结果

{% if repro and repro.reproduced is not none %}
- **是否复现**：{{ '已复现' if repro.reproduced else '未复现' }}
{% if repro.round is defined %}- **循环轮次**：第 {{ repro.round }} 轮{% endif %}
{% if repro.observed %}
**观察到的现象**

```
{{ repro.observed }}
```
{% endif %}
{% else %}
本缺陷未执行上机复现（分析节点判断不需要，或复现节点被跳过）。
{% endif %}

---

## 4. 问题影响范围

{% if plan and plan.affected_modules %}
{% for m in plan.affected_modules %}
- {{ m }}
{% endfor %}
{% else %}
**缺失**：修复方案未标注影响模块。需要补充：确认受影响的协议模块与功能面。
{% endif %}

{% if plan and plan.regression_scope %}
**建议回归覆盖**

{% for s in plan.regression_scope %}
- {{ s }}
{% endfor %}
{% endif %}

{% if plan and plan.risk %}
- **改动风险等级**：{{ plan.risk }}
{% endif %}

---

## 5. 修复方案

{% if plan and plan.rationale %}
{{ plan.rationale }}

{% if plan.changes %}
### 改动清单

| # | 文件 | 函数 | 改动意图 |
|---|---|---|---|
{% for c in plan.changes %}
| {{ loop.index }} | `{{ c.file }}` | {{ c.function or '—' }} | {{ c.intent }} |
{% endfor %}
{% endif %}

{% if plan.changes | selectattr('before') | list %}
### 改前 / 改后对照

{% for c in plan.changes if c.before %}
**`{{ c.file }}`{{ (' · ' ~ c.function) if c.function else '' }}**

- 改前：{{ c.before }}
- 改后：{{ c.after or '（未说明）' }}

{% endfor %}
{% endif %}

{% if plan.alternatives_rejected %}
### 考虑过但否决的方案

{% for a in plan.alternatives_rejected %}
- {{ a }}
{% endfor %}
{% endif %}
{% else %}
**缺失**：修复方案节点未产出方案。需要补充：重新运行 plan_fix 或人工制定方案。
{% endif %}

---

## 6. 修复代码引入的影响范围

{% if diff and not diff.empty %}
本节数据来自 Git 实算（`git diff {{ diff.since }}`），不是 Agent 自述。

- **改动规模**：{{ diff.files_changed }} 个文件，+{{ diff.insertions }} / -{{ diff.deletions }}
- **补丁**：`{{ diff.patch_artifact }}`（sha256 `{{ diff.patch_sha256[:12] }}…`，{{ diff.patch_bytes }} 字节）
- **统计**：`{{ diff.stat_artifact }}`

```
{{ diff.stat or '（git diff --stat 无输出）' }}
```
{% elif diff and diff.empty %}
Git 实算结果：相对 `{{ diff.since }}` **无改动**。若 Agent 声称改过代码，说明改动没落到 worktree 里，需人工核查。
{% endif %}
{% if applied and applied.applied %}
{% if not (diff and not diff.empty) %}
### Agent 自述的改动

{{ applied.diff_summary or '（无整体摘要）' }}
{% endif %}

| 文件 | 改动摘要 | +行 | -行 |
|---|---|---|---|
{% for f in applied.files_changed %}
| `{{ f.path }}` | {{ f.summary or '—' }} | {{ f.lines_added if f.lines_added is defined and f.lines_added is not none else '—' }} | {{ f.lines_removed if f.lines_removed is defined and f.lines_removed is not none else '—' }} |
{% endfor %}

- **是否已提交**：{{ '已提交（违反 V1 §14，需核查）' if applied.committed else '未提交，改动保留在 worktree 内' }}

{% if applied.notes %}
**给审查者的备注**

{{ applied.notes }}
{% endif %}
{% elif not (diff and not diff.empty) %}
**未产生代码改动**{% if applied and applied.reason %}：{{ applied.reason }}{% endif %}。需要补充：确认是否要人工修改。
{% endif %}

{% if plan.side_effects %}
### 副作用评估

修复根因之外，这次改动可能波及的其它行为（含「确认无影响」的判断）：

{% for s in plan.side_effects %}
- **{{ s.behavior }}** · 影响：{{ s.impact }} — {{ s.reason }}{% if s.check %}
  - 验证：{{ s.check }}{% endif %}
{% endfor %}
{% endif %}

---

## 7. 验证与回归

### 7.1 初始配置

{% if initial_config %}
自测开始前设备上的配置（`show | display set`）：

```text
{{ initial_config }}
```
{% else %}
**缺失**：本次没有取到设备初始配置。需要补充：确认 bug_input 给了 device 或 device_host
后重跑 capture_initial_config 节点，或手工贴上 `show | display set` 的输出。
{% endif %}

### 7.2 修复验证

{% if verify %}
- **判定**：{{ verify.verdict or '缺失' }}
{% if verify.summary %}- **说明**：{{ verify.summary }}{% endif %}
{% if verify.reason %}- **说明**：{{ verify.reason }}{% endif %}
{% if verify.total is defined %}- **用例**：{{ verify.passed or 0 }} / {{ verify.total }}{% endif %}
{% if verify.failed_cases %}
- **失败用例**：{% for c in verify.failed_cases %}{{ c }}{% if not loop.last %}；{% endif %}{% endfor %}
{% endif %}
{% else %}
**缺失**：未取得验证结果。按 V1 §9，验证未通过或无法判定时本缺陷**不得**进入待审查状态。
{% endif %}

### 7.3 回归

{% if regression %}
- **判定**：{{ regression.verdict or '缺失' }}
{% if regression.summary %}- **说明**：{{ regression.summary }}{% endif %}
{% if regression.reason %}- **说明**：{{ regression.reason }}{% endif %}
{% if regression.total is defined %}- **用例**：{{ regression.passed or 0 }} / {{ regression.total }}{% endif %}
{% if regression.skipped_cases %}
- **跳过用例**：{% for s in regression.skipped_cases %}{{ s.reason or s.name }}；{% endfor %}
{% endif %}
{% else %}
**缺失**：未取得回归结果。需要补充：回归节点未执行或结果未回传。
{% endif %}

---

## 8. 交付状态

- 改动位置：`{{ nodes.prepare_repo.output.workspace if nodes and nodes.prepare_repo else '缺失' }}`
- 提交状态：**未 commit / 未 push / 未 merge**
- 等待：人工审查
- 证据清单：{% if evidence_total is defined %}{{ evidence_total }} 件{% else %}见运行详情页的产物列表{% endif %}

---

## 9. 未验证项

{% if unverified %}
{% for u in unverified %}
- {{ u }}
{% endfor %}
{% else %}
无。
{% endif %}

---

*报告生成时间：{{ generated_at or '缺失' }}*
