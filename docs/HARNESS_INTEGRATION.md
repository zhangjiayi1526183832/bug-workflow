# Harness 接入说明

平台不主动调用你的 Agent。反过来：**你的 Agent 主动来平台领任务，处理完再回传结果。**
这样 Agent 断线、重启、换机器都不影响工作流 —— 状态都在平台里。

## 为什么是「拉」不是「推」

主流工作流引擎（Airflow / Prefect / Temporal）都是引擎把任务推给在线的 worker。
这个项目反过来，因为：

1. Harness 侧的 Agent 可能一整天不在线（人不在、机器关机、在别的任务上）。
2. V1 §13 明确要求「Harness 断连后状态不丢、恢复后能继续」。

所以设计成**引擎把节点挂在 WAITING_FOR_AGENT，等人来领**。没人领就一直等，不会超时失败。

## 0. 先把服务起来

```bash
python -m bugfix --port 8080 --mcp
```

`--mcp` 会把 MCP Server 挂在 `http://127.0.0.1:8080/mcp`（streamable-HTTP），
和 HTTP API、Web UI **同端口**（设计 §1.3：单进程部署）。不给值默认就是 `/mcp`；
整个参数缺省则只起 HTTP API + Web UI，不挂 MCP。

用官方 SDK 的 Harness 这样连（`mcp >= 2.0`）：

```python
from mcp import Client
from mcp.types import Implementation

async with Client(
    "http://127.0.0.1:8080/mcp",
    client_info=Implementation(name="my-harness", version="0.1"),
) as client:
    tools = await client.list_tools()      # 14 个工具
```

> 不要用 `app.mount("/mcp", ...)` 自己挂：Starlette 的 `Mount` 匹配不到不带尾斜杠
> 的 `/mcp`，而 `StaticFiles` 挂在 `/` 时会先把它吃掉，`POST /mcp` 直接 405。
> `create_app(mcp_path="/mcp")` 已用精确路由处理（ISSUE-MCP-MOUNT-1）。

### 1. 建运行

```python
bugfix_create_run({
    "bug_input": {                      # 结构见 schemas/bug_fix_input.json
        "bug_id": "22012",
        "title": "[STP] TC 报文处理后 forward delay 计时器未重启",
        "repo": "/home/dev/repos/your-repo",
        "base_ref": "release/4.6",
        "build_command": "make -j8",
        "build_artifact_globs": ["build/*.bin"],   # 数组，不是字符串
        "verify_suite": "tests/stp/tc_forward_delay.tcl"
    }
})
# → {"run_id": "run_9f3a...", "status": "PENDING"}
```

`bug_input` 在**建 run 之前**就按定义里的 `inputs_schema` 校验，不合规直接抛错，
不产生 run。所以上面这段如果漏了 `title`、或把 `build_artifact_globs` 写成字符串，
你拿到的是错误信息而不是一个跑不动的 `run_id`——报错比事后翻日志便宜。

### 2. 领任务

```python
bugfix_claim_agent_task({"worker_id": "harness-win-01"})
# 有任务 → 返回 task 对象
# 没任务 → 返回 null，等一会儿再来
```

返回的 task 长这样：

```json
{
  "task_id": "nr_a1b2c3",
  "claim_token": "9f8e7d...",
  "node_key": "analyze",
  "iteration": 0,
  "inputs": { "bug": {...}, "repo": {...} },
  "instructions": "分析这个 bug 的根因。如果判断需要上机复现才能确认，把 needs_repro 置为 true 并给出 repro_steps。",
  "result_schema": { ... },
  "lease_expires_at": "2026-11-24T18:30:00Z"
}
```

`result_schema` 是这个任务要求的结果结构，**必须按它填**。不是建议，是校验。

没有待办时工具返回 `null`，SDK 这边表现为**空 `content` 列表**（不是字符串 `"null"`），
所以解包必须显式处理。两个实测过的坑：

1. SDK 的 pydantic 模型字段是 **snake_case**（`is_error` / `structured_content`），
   不是协议里的 camelCase。写 `result.isError` 会抛 `AttributeError`；
   用 `getattr(result, "isError", False)` 更糟——永远拿到默认 `False`，错误检测静默失效。
2. 本平台的工具走文本通道，`structured_content` 是 `None`，值都在 `content[0].text` 的 JSON 里。

```python
def payload(result):
    if result.is_error:                      # snake_case！
        raise RuntimeError(result.content[0].text)
    return json.loads(result.content[0].text) if result.content else None
```

业务错误不会变成协议级异常：SDK 那边是 `is_error=True` + 文本 `"Error executing
tool bugfix_get_run: RUN_NOT_FOUND: 运行实例不存在: <run_id>"`，错误码永远在文本里。

### 3. 回传结果

```python
bugfix_submit_agent_result({
    "task_id": "nr_a1b2c3",
    "claim_token": "9f8e7d...",
    "result": {
        "root_cause": "...",
        "confidence": 0.82,
        "needs_repro": true,
        "repro_steps": ["..."]
    }
})
```

过了 Schema 校验才算数。**校验不过不抛异常**，返回带 `accepted: false` 的对象：

```jsonc
{"accepted": false, "lease_consumed": false, "task_id": "nr_a1b2c3",
 "errors": [{"code": "INVALID_RESULT", "message": "结果不符合 result_schema: $.needs_repro: 缺少必填字段"}]}
```

`lease_consumed: false` 的意思是这个失败**不消耗租约**，你用同一个
`claim_token` 就地改好再提一次即可，不用重新领任务。通过时返回：

```jsonc
{"accepted": true, "task_id": "nr_a1b2c3",
 "next": {"run_id": "run_9f3a...", "status": "WAITING_FOR_AGENT",
          "current_node": "plan", "stopped_at": null, "reason": "", "waiting_task_id": null}}
```

注意 `next` 是从这里读的：`submit` 的返回**没有**顶层 `status`。

## 断线怎么办

领到任务后开始干活，中途机器断了、Agent 崩了、人去开会了 —— 都不用管。

- 租约默认 1800 秒。
- 到期没回传，任务自动回到队列，**别的 worker 能领走**。
- 原来那个 worker 手里的 `claim_token` 就作废了。它要是事后醒来提交，会被拒：

```
{"error": "STALE_CLAIM", "message": "claim_token 已失效，任务已重新分配给其他 worker"}
```

这是故意的。不然两个 worker 都提交，结果谁覆盖谁说不清。

**连续被过期 3 次**，说明这个 Agent 靠不住或有系统性问题，任务转人工判断，不再自动重派。

## 长任务要心跳

如果一次分析要超过 30 分钟，干活中间续一下租约：

```python
bugfix_heartbeat({"task_id": "nr_a1b2c3", "claim_token": "9f8e7d..."})
# → {"lease_expires_at": "2026-11-24T19:00:00Z"}
```

不续也行，就是断了之后要重新领、重新开始。

## 分析 ↔ 复现循环

这是这一版最需要 Agent 配合的地方。

**第 1 轮分析**，Agent 如果觉得「光看代码定不了，得上机看一眼」，就：

```json
{ "needs_repro": true, "repro_steps": ["...具体命令..."] }
```

平台会：
1. 执行你给的复现步骤（跑测试、抓包、采样 CLI 输出）
2. 把观察结果作为 `nodes.reproduce.output` 放进上下文
3. **再派一个 analyze 任务给你**，这次 `iteration = 1`

**第 2 轮分析**，你能看到上一轮的复现结果：

```json
"inputs": {
  "bug": {...},
  "previous_analysis": { "root_cause": "...", "confidence": 0.82 },
  "repro_evidence": {
    "observed": "收敛耗时 34.2s",
    "reproduced": true,
    "log_excerpt": "..."
  }
}
```

这时候你大概率能确认根因了，返回 `needs_repro: false` + 较高的 confidence，循环就退出去定方案。

**轮次上限默认 3。** 到第 3 轮还说要复现，平台就停下来等人，不会无限循环。停下来的时候你会看到：

```json
{ "status": "WAITING_FOR_HUMAN", "reason": "分析↔复现循环已达上限 3 轮，根因仍未确认" }
```

这个设计是有意的：循环跑满说明**根因还没被证据确认**，这时候自动去改代码就是猜。宁可停下来问人。

## 与平台的边界

Agent **不要**做的事：

- 不要自己 commit / push / merge。平台建的是 worktree，改动留在工作区，等人审查。
- 不要绕过 `result_schema` 交自由文本。自然语言「已修复」不作为判定依据。
- 不要修改平台文件（`bugfix/` 下的冻结文件）。

Agent **要**做的事：

- 每个结论给出处。改哪个文件、哪一行、依据是什么。
- 判断不确定就说 `confidence` 低，别说满。
- 需要更多信息 → `needs_repro: true`，而不是猜。
