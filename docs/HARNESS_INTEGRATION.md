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
cp .env.example .env        # 地址、账号、超时都在这里，见 docs/CONFIG.md
python -m bugfix --mcp
```

启动参数全部有 `.env` 兜底（`BUGFIX_HOST` / `BUGFIX_PORT` / `BUGFIX_DB` /
`BUGFIX_DEFINITIONS` / `BUGFIX_ARTIFACTS` / `BUGFIX_LOG_LEVEL`），命令行给的值优先。
`.env` 会在 `parse_args` **之前**加载 —— argparse 的默认值在构造 parser 时就取了，
晚加载等于白配。

`--mcp` 会把 MCP Server 挂在 `http://127.0.0.1:8080/mcp`（streamable-HTTP），
和 HTTP API、Web UI **同端口**（设计 §1.3：单进程部署）。不给值默认就是 `/mcp`
（也可用 `BUGFIX_MCP_PATH` 指定）；整个参数缺省则只起 HTTP API + Web UI，不挂 MCP。

> **改了 `definitions/*.yaml` 要重启进程。** 工作流定义、`schemas/*.json`、
> `definitions/targets.local.yaml` 都在 `Runtime.__init__` 里一次性装载，
> 之后不会再读盘。正因为这样，Harness 侧调整节点时的症状是「我改了它没反应」，
> 而不是报错 —— 先怀疑没重启，再怀疑配置。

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

### 不把内网地址写进仓库：targets 本地覆盖

`definitions/bug_fix.yaml` 里三个 target 的地址是 RFC 2606 占位符
（`build-host.example.internal` / `dut.example.internal`）。要真跑，**不要手改
那份 YAML**——它要进公开仓库，改完一个 `git commit -a` 就把内网拓扑推出去。
改用同目录的覆盖文件：

```bash
cp definitions/targets.local.yaml.example definitions/targets.local.yaml
# 只写要改的字段，其余保留定义里的值
```

```yaml
targets:
  code_linux:
    host: 192.0.2.16          # 换成真实编译机
    user: dev
  device_picos:
    host: 192.0.2.22          # 换成真实设备管理口
    extra:
      login_shell: plain      # extra 是浅合并，不会丢别的键
```

`definitions/targets.local.yaml` 已被 `.gitignore` 排除。放别处也行：

```bash
export BUGFIX_TARGETS_OVERLAY=/etc/bugfix/targets.yaml   # 优先级最高
```

也可以用 `.env` 里的 `BUGFIX_BUILD_*` / `BUGFIX_DEVICE_*` 直接给地址与账号
（见 [docs/CONFIG.md](CONFIG.md)）。三个来源最终合并成一份覆盖，**后者覆盖前者**：

```
.env 的 BUGFIX_BUILD_*/BUGFIX_DEVICE_*
  → definitions/targets.local.yaml
    → $BUGFIX_TARGETS_OVERLAY（整份覆盖文件）
```

典型用法：地址与账号放 `.env`（所有 run 共用），只有 `extra` 里的细节
（`device_credentials` 之类）放 `targets.local.yaml`，两份各管一半，合并后都生效。

三条约定（都是刻意的，见 ISSUE-TARGETS-OVERLAY-1）：

- **只能覆盖 `targets`**。写 `nodes`/`gates`/`loops` 会直接报错——那些是工作流
  逻辑，不该因环境而变，否则同一份 bug 换台机器跑出来的流程都不一样。
- **target key 必须已声明**。拼错（`code_linx`）会报错并列出可选项，不静默忽略：
  「配置写了却没作用」比报错难查得多。
- **配了却读不懂 = 报错**，不回落占位符。静默回落的后果是拿
  `build-host.example.internal` 去连设备，报出来的是 DNS 失败，离真正原因很远。

## 1. 建运行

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

## 能力（capability）为什么没有 MCP 工具

你只能看到 14 个工具，全部是**运行管理 / 任务交接 / 产物读取**。像 `build.run`、
`switch.configure`、`inventory.for_arch` 这些能力，**故意没有对应的 MCP 工具**。

原因是设备锁。设备独占在 `bugfix/engine/engine.py:573` 的 `_run_capability` 里抢：
引擎拿到节点的 `params["device"]` 后调 `Store.acquire_device`，跑完在 `finally` 里释放。
这条链路依赖「有 run、有 node_run」这个前提——锁要挂在 run 上，才能做到
「run 进 FAILED/CANCELLED 时强制释放该 run 的全部锁」（设计 §1.8 规则 3）。

MCP 工具的函数签名只吃 `Runtime`（`bugfix/mcp/tools.py` 全部如此），没有 run 上下文。
如果给 `switch.configure` 开一个 MCP 工具，外部 agent 调它时就**绕过了引擎，也就绕过了锁**。
实测（同一份参数，两个入口对比）：

```
经引擎（YAML 节点，params 里带 device）
  acquire: [('SW1',), ('SW1',)]   release: [('SW1',), ('SW1',)]   锁表最终: []

绕过引擎（直接调能力，同样带 device="SW1"）
  能力结果 ok=True  applied=True  applied_count=1   真发出去的 set 命令: 1 条
  device_lock 表内容: []          ← 没有任何锁
```

两个 agent 同时改同一台交换机，配置会互相覆盖，而事后从审计文件里看不出有并发。
配置下发是**破坏性**操作（`switch.configure` 默认 `dry_run=true` 就是为此），
不配锁就开个网络入口，风险与收益不成比例。

所以能力只经 YAML 节点被引擎执行。要让外部触发能力，正确做法是
**建一个 run**，让工作流里的节点去调——锁、审计、证据、门禁全部自动到位。

（如果将来确实需要「外部按需拍快照 / 查拓扑」这类只读能力，可以单独给只读能力开
MCP 工具——只读不违反设备独占。这条需要先改 `bugfix/mcp/tools.py`，属平台侧决策。）

## 与平台的边界

Agent **不要**做的事：

- 不要自己 commit / push / merge。平台建的是 worktree，改动留在工作区，等人审查。
- 不要绕过 `result_schema` 交自由文本。自然语言「已修复」不作为判定依据。
- 不要修改平台文件（`bugfix/` 下的冻结文件）。
- 不要试图直接调用能力（capability）。你只经 `claim_agent_task` 拿任务、交结果；
  能力由引擎执行。

Agent **要**做的事：

- 每个结论给出处。改哪个文件、哪一行、依据是什么。
- 判断不确定就说 `confidence` 低，别说满。
- 需要更多信息 → `needs_repro: true`，而不是猜。

## 碰真机设备的四条硬约束

这几条来自实战教训，不是理论洁癖。**违反其中任何一条的「验证通过」都不算数。**

### 1. 设备操作只能经引擎，不能自己写脚本直连

设备独占锁在 `bugfix/engine/engine.py` 的 `_acquire_device` 里抢，锁挂在 **run** 上，
所以只有「引擎跑节点」这条路径才有锁和审计链。你手写一个 `ssh` / `sshpass` 脚本去改设备：

- **不加锁** ⇒ 两个 agent 同时改同一台机器会互相覆盖，事后从审计文件里看不出来；
- **不留审计** ⇒ 没有 `run_id` / `node_run_id`，出了事无法回答「这条命令是谁发的」；
- **不进证据链** ⇒ 门禁看不到你做了什么，报告只能引用你的自述。

正确做法：写进 YAML 节点，`params.device` 填设备名，让引擎去执行。

### 2. 动手前必须留基线回显

任何写操作（`switch.configure`、`switch.picos` 带写命令、`switch.gdb action=install`）
在执行前都必须先取一次 `show | display set`（或等价的当前配置回显）并作为证据落盘。
理由：**没有基线的「已恢复干净」无法验证**。实测发生过一次——agent 在设备上做了写操作
并声称「已清回空配置」，但没有留清理前的回显，事后无法复核到底改了什么、是否真清干净。

回退方案同理：说不清怎么退回去的，就不要开始。

### 3. 目标设备与环境属性必须先确认

下发前要能回答：哪台设备、实验环境还是生产、影响哪些链路/业务、回退方法。
确认不了就问人，不要按「应该是实验机」自己判断。设备清单见拓扑文件
（`inventory.load` 可查 `role` / `tags` / `mgmt_ip`），但「这台现在归谁用」要问。

**「有 mgmt_ip」不等于「能 ssh 上去」。** 真机里存在地址配了但只有串口通的机器。
这类机器必须在拓扑里写成 `extra.access: console`，`inventory.for_arch` 才会在挑
机器时按 `no_ssh` 排除它。漏写这个字段的机器按 `ssh` 处理（老拓扑照旧可用），
代价是它会出现在候选里——所以「新发现的、连不上的机器」第一件事是补 `access`，
而不是每次调用记得手写 `exclude_devices`：后者靠人记，忘了就在下发阶段超时。

串口本身不是平台的下发通道。`switch.*` 走 ssh；只有 console 的机器**不能**作为
`deploy` / `switch` 的目标，只能由人手工操作。

**「能连」和「允许自动化用」是两件事，别写成一个字段。** 拓扑里有三个相关键：

| 键 | 回答什么 | 性质 |
| --- | --- | --- |
| `extra.access: ssh` / `console` / `none` | 能不能连、用什么连 | **事实** |
| `extra.mgmt_reachable: true` / `false` | 上次实测管理地址通不通 | **事实** |
| `extra.available: false` | 要不要拿它跑自动化 | **策略** |

典型场景：某台机器 ssh 确实通，但最近连接名额紧张、用户决定先不用它。正确写法是
保留 `access: ssh` + 加 `available: false`；**不是**改成 `access: console`。
后者会在资产库里留一条假事实——明明 ssh 通，却记成只能串口，下一个人照着去找
串口线；而且 `notes` 里往往同时写着「实测 ssh 登录成功」，自相矛盾。

`for_arch` 对 `available: false` 记 `unavailable` 排除，且**不受** `require_mgmt_ip`
影响：`require_mgmt_ip: false` 说的是「串口也行」（可达方式的偏好），`available: false`
说的是「这台不许跑自动化」。把停用的机器选给调用方，等于让它在几十秒后才超时失败，
比直接报错更糟。缺省 `available` 为 `true`，老拓扑不受影响。

### 下发配置前会先查物理口是否 up

`switch.picos` 在真正下发写命令前，会先跑一次 `show interface brief`，确认这些
命令**直接点名**的物理口都是 `up`，否则拒绝下发（`PORT_NOT_UP`，不可重试）。

理由：物理层没通时，任何配置引起的现象都没法与链路问题区分，最后往往变成「改了
半天配置，其实是线没插」。在源头挡住，比事后从一堆配置噪声里分辨便宜得多。

边界（都是刻意的）：

- 只看 `ge-/xe-/te-/ce-/et-/fa-/gi-N/N/N` 形状的物理口。VLAN、聚合口（`ae1`）、
  回环口没有物理链路状态，硬要求 up 只会制造假失败，反而促使人把闸关掉。
- 只看**写命令**点名的口。`show interface ge-1/1/1` 这类只读命令不触发检查。
- 拿不到状态（命令失败、没有 CLI 回显、表格解析不出任何行）一律算失败：
  「不知道」不能当「全部 up」。
- 需要「口确实 down 但我先配别的东西」时显式传 `require_ports_up: false` 关掉，
  代价自负；`port_check_command` 可换检查命令（默认 `show interface brief`）。

### 4. 只读操作不必抢锁，写操作必须抢

`switch.snapshot`、`inventory.*`、`net.show` 这类只读能力不带 `device` 参数就不加锁——
看一眼状态不该因为别人在跑回归而被 `DEVICE_BUSY` 挡住。反过来说，**写操作没有
`device` 参数就直接失败**（`switch.configure` 的 `INVALID_PARAMS`），这不是配置遗漏，
是故意的：不知道改哪台机器还能改，才是真危险。

### 附：设备占用怎么看

能力拿到的 `ctx.context["device_locks"]` 是引擎注入的只读快照
（`{device_id: {run_id, node_run_id, acquired_at, expires_at}}`），它回答
「现在哪台被谁占着、占到几点」。这是平台自己记的账，比去设备上 `show users` 可靠——
后者看不到「已抢锁但还没登录」的窗口，也分不清「另一个 run 在跑回归」与「同事手工登录看日志」。
过期条目引擎已经排除，所以看到的就是有效占用。

## PicOS 设备的 `login_shell` 必须是 `plain`

**这一条会让「验证通过」变成假象，所以单列。**

PicOS 的 `/etc/profile.d/picos.sh` 在 `xorp_defaultcli=true` 且 `xorp_rtrmgr` 在跑时，
会**直接 exec `/pica/bin/pica_sh` 然后退出**。因此 `bash -lc <cmd>` 下真正的命令
一行都不会执行，但 **ssh 仍返回 0**。

真机对照（`admin@192.0.2.22`，命令 `echo MARK_<MODE>; uname -m`）：

| `extra.login_shell` | 远端 argv | exit | stdout | 命令执行了吗 |
| --- | --- | --- | --- | --- |
| `login`（默认） | `bash -lc '...'` | 0 | `Synchronizing configuration...OK.` + `Welcome to PICOS` + 提示符 | **没有** |
| `plain` | `bash -c '...'` | 0 | `MARK_PLAIN` + `armv7l` | 有 |

两种都退出 0 —— 所以**不能靠退出码判断**。后果是 `switch.gdb action=check` 检查一个
根本不存在的二进制也会报 `ok=True`。

配法（`definitions/bug_fix.yaml` 已有 `device_picos` 示例）：

```yaml
targets:
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra:
      login_shell: plain      # bash -c，不读 /etc/profile
      # 若账号登录 shell 本身就是 pica_sh（例如 guest），改成 none
```

三种取值的区别见 `bugfix/capabilities/_exec.py` 的 `ShellRunner` docstring，
成因与取证见 `docs/ISSUES.md` 的 ISSUE-EXEC-LOGIN-1。

**不要在 PicOS 上用 `login`**，也不要为了让它能用而把全局默认改成 `bash -c`——
编译服务器依赖 `-l` 加载的交叉编译链 PATH，而且它的 `/etc/profile.d/pica8.sh`
装的是同款钩子，哪天装了 `xorp_rtrmgr` 会一起中招。

## 只给密码的机器：在 target 里写 `extra.password`

平台的 ssh 原来写死 `-o BatchMode=yes`，那等于**关掉一切交互式认证**，
包括 `SSH_ASKPASS`。实验室里的编译机与交换机常常只有密码、又不方便改
`authorized_keys`，所以现在支持显式配密码：

```yaml
targets:
  code_linux:
    kind: ssh
    host: build-host.example.internal
    user: dev
    workdir: /srv/repos/your-repo
    # 密码不要写进仓库里的 bug_fix.yaml，用 targets.local.yaml 覆盖（见下节）
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra:
      login_shell: plain
      password: "***"          # 别名：ssh_password
```

配套的本地覆盖文件（已 gitignore）：

```yaml
# definitions/targets.local.yaml
targets:
  code_linux:
    host: 192.0.2.16
    user: your-user
    workdir: /srv/code/x86h/pica8
    extra:
      password: "***"
  device_picos:
    host: 192.0.2.22
    extra:
      password: "***"
```

安全边界（实现见 `ShellRunner._password_env`）：密码只进**子进程环境变量**
（`BUGFIX_ASKPASS_SECRET`），askpass 脚本本身只 `echo` 这个名字，argv 里没有密码、
`ExecResult` 里也没有。Windows 上 `SSH_ASKPASS` **必须**指向 `.bat`——指向 `.sh`
会报 `ssh_askpass: posix_spawnp: No such file or directory`。

`local` 类型的 target 配密码会直接报错：本地执行没有登录这回事，配了说明配置错了。

## 部署：默认让设备自己拉包（`deploy_method: pull`）

`build.run` 只在编译机上算 sha256，**不把产物搬回控制机**（几百 MB）。
而 `deploy` 与 `build` 的 target 不同（`control_local` vs `code_linux`），
所以「控制机推送」这条路走不通：

```
# 旧默认（tftp 推送）在控制机上执行的结果
curl -sS --fail --tftp-blksize 512 -T /home/dev/.../build/PicOS-x86h.bin tftp://192.0.2.22/
-> exit=26  curl: cannot open 'C:/Users\dev\...\build\PicOS-x86h.bin'
```

现在默认 `pull`：**设备自己**去源站下载，命令跑在设备通道上。

```yaml
# bug_fix_input
{
  "deploy_method": "pull",
  "source_url": "http://192.0.2.16/vic/PicOS-x86h.bin",
  "deploy_dest": "/data/PicOS-x86h.bin",
  "deploy_verify_cmd": "show version",
  "expect_version": "9.8.7"
}
```

编译机的 http 与 tftp 是**同一个目录**，所以两种地址都能用：

| 方式 | 地址写法 | 编译机侧配置 |
| --- | --- | --- |
| http | `http://<build-host>/vic/PicOS.bin` | Apache `DocumentRoot /srv` |
| tftp | `tftp://<build-host>/vic/PicOS.bin` | `TFTP_DIRECTORY=/home/tftp` 且 `/home/tftp -> /srv` |

文件放在 `/srv/vic/x` 时，http 路径是 `/vic/x`，tftp 路径是 `vic/x`。

**编译机上没有 ftp 服务端**（21 端口 `Connection refused`，`vsftpd`/`proftpd`/
`pure-ftpd` 都没装），所以 `curl -u ftp://` 目前无服务端可连；要用就得先在编译机
装一个，属环境变更。设备侧 curl 的 `Protocols:` 同时含 http/https/ftp/tftp，
换协议不用换工具。

**pull 必须有设备通道**：没有 `verify_target` 时报 `MISSING_DEVICE_CHANNEL`，
而不是退化成在控制机上执行。理由是通道错了比报错更危险——`curl` 在控制机上会
成功（文件确实下到了控制机），`verify_cmd` 读到的是**设备当前版本**，若设备恰好
已是目标版本，整条流程会显示「部署成功」而设备一个新字节都没变。

## 刷机：用 `sudo upgrade <镜像>`，不要调脚本

设备（PicOS Linux 侧，`admin` 账号）刷机**不需要**调 `/pica/bin/upgrade.sh` 之类的
包装脚本，系统自带 `/usr/sbin/upgrade`：

```
sudo upgrade /data/PicOS-9.8.7-....bin
sudo upgrade /data/PicOS-9.8.7-....bin factory-default   # 顺带恢复出厂配置
```

官方用法（在 dut3 上 `sudo -n /usr/sbin/upgrade` 无参执行得到，rc=1）：

```
USAGE
    Upgrade system with local new image
SYNOPSIS
    upgrade [image_name] [factory-default]
DESCRIPTION
    image_name - Image with bin format file(*.bin)
    factory-default - Recovery configuration to factory default
```

实测环境事实（PicOS 9.8.7 / S5860-48XMG-U / armv7l）：

| 事实 | 值 | 意义 |
| --- | --- | --- |
| `admin` 的 `PATH` | `/usr/local/bin:/usr/bin:/bin:/usr/games` | **`upgrade` 不在 PATH 里**，直接敲 `upgrade` 报 command not found |
| `sudo` 的 `secure_path` | 含 `/usr/sbin` | 所以必须写成 `sudo upgrade ...`；或写全路径 `/usr/sbin/upgrade` |
| `sudo -n -l` | `(ALL : ALL) NOPASSWD: ALL` | `admin` 免密 sudo，不需要交互输入密码 |
| 脚本实体 | `/usr/sbin/upgrade` 与 `/sbin/upgrade` 两个 381 字节普通文件（不是软链） | 都在，改哪个都一样 |

### 三个必须知道的坑

**一、`sudo upgrade` 不接受 `--help`。** 脚本只判 `[ -z "$1" ]`：给了参数就当镜像名。
`sudo upgrade --help` 会被当成包名 `--help` 走完整个升级流程（找不到文件 →
报错 → **仍然重启**）。想看用法就不带任何参数执行。

**二、在 ssh 会话里执行会立刻断开，且设备会自动重启。** armv7l + 有 `systemctl`
且当前不是串口（`tty` 返回 `not a tty`）时，`upgrade` 走 `upgrade_by_inband_serial`
的 ssh 分支，它把真正的升级丢到后台：

```bash
sudo nohup bash -c '
    . /usr/sbin/upgrade-functions
    stop_picos_service && (check_stop_service || true) && (run_bin "$@" || true);
    sync; sudo reboot -f
' >nohup.out 2>&1 &
sleep 1800
```

后果链条（每一条都实测过）：

1. 立即 `set_lock_file` → `/run/reboot.lock`，`check_reboot_required` 之后会拒绝新升级。
2. ssh 连接马上被重置（`client_loop: send disconnect: Connection reset`），随后一段时间
   `Connection refused`；设备重启完成后恢复（实测：15:04 断开，15:08 恢复，约 3 分钟）。
3. **升级失败也会重启**：`(run_bin "$@" || true)` 吞掉退出码，`sync; sudo reboot -f`
   无条件执行。镜像不存在/格式不对，设备照样重启。
4. `upgrade` 进程本身在前台 `sleep 1800`（30 分钟），天真的实现会等到超时。

**三、平台侧不能把「版本回读」放在同一个节点里。** 因为连接会断、设备会重启，
`deploy.run` 的 `verify_cmd` 必然失败。正确做法是把刷机当成「提交」而不是「完成」：

| 阶段 | 做什么 | 判据 |
| --- | --- | --- |
| 提交 | 设备上执行 `sudo upgrade <dest>` | 命令已被接受（退出码/回显），**不代表升级成功** |
| 等待 | 轮询设备 ssh 恢复 | 能连上且 `System Uptime` 明显变小 |
| 确认 | `cli -c 'show version'` 比对期望版本 | 版本串匹配 `expect_version` |

### 与 `deploy_method: pull` 的关系

`pull` 只负责把包拉到设备（`curl -o /data/PicOS.bin <url>`），**不负责刷机**。
两者串起来才是完整部署：

```yaml
deploy_method: pull
source_url: http://<build-host>/vic/PicOS-9.8.7-....bin
deploy_dest: /data/PicOS-9.8.7-....bin
deploy_verify_cmd: "cli -c 'show version'"
expect_version: "9.8.7"
```

注意 `deploy_verify_cmd` 要写 `cli -c 'show version'`：写 `uname -m` 只会得到
`armv7l`，与版本号比对必然 `VERSION_MISMATCH`。

### 刷机已接入 `deploy.run`：给 `upgrade_cmd` 就会「提交 → 等回来 → 回读」

不填 `upgrade_cmd` 时行为与以前完全一样（只拉包）。填了就有三段：

```yaml
deploy_method: pull
source_url: http://<build-host>/vic/PicOS-9.8.7-....bin
deploy_dest: /data/PicOS-9.8.7-....bin
upgrade_cmd: "sudo upgrade /data/PicOS-9.8.7-....bin"   # 新增
reconnect_wait_sec: 300    # 可选，默认 300
reconnect_attempts: 6      # 可选，默认 6
deploy_verify_cmd: "cli -c 'show version'"
expect_version: "9.8.7"
```

1. **提交**：在设备通道上执行 `upgrade_cmd`。退出码 0 算已提交；退出码非 0 但
   stderr 像「连接断开」（`client_loop` / `banner exchange` / `Connection reset`
   / `Connection refused` / `kex_exchange_identification` 等）**也算已提交**——
   设备重启本来就会掐断这条 ssh。其余非零退出报 `UPGRADE_FAILED`（不可重试），
   且**不会**进入探测循环。
2. **等回来**：每 `reconnect_wait_sec` 秒发一次 `echo __bugfix_ready__`，最多
   `reconnect_attempts` 次。判据是「退出码 0 **且** 回显里有 `__bugfix_ready__`」，
   只看退出码会把「ssh 通了但 shell 还没起好」误判成恢复。6 次都没回来报
   `DEVICE_NOT_BACK`（不可重试），details 里带用了几次、等了多少秒。
3. **回读**：设备回来之后才执行 `deploy_verify_cmd`，再走原来的版本比对。

为什么探测命令这么轻：设备刚启动时 CPU 很紧，`show version` 要拉起整个 CLI，
把「还在启动」误判成「没回来」，于是白等一轮 5 分钟。

`deploy` 的输出因此新增：`upgrade_command` / `upgrade_submitted` /
`reconnect_wait_sec` / `reconnect_attempts_used` / `reconnect_waited_sec` /
`reconnected`。日志里每次探测都会写 `(reconnect 2/6)` 这样的行，事后能复盘
「第几次才回来」。

### 刷机前置检查

- `/data` 空间：实测 863M 总、516M 可用，放得下 327MB 镜像；空间不足时脚本报
  `Disk space is not enough!` 并退出。
- 镜像格式：`check_bin_format` 会在文件头部找 `upgrade` 字样，找不到报
  `The image format is wrong. Upgrade aborts.`。**非 `.bin` 文件当场被拒，不会重启**。
- 同目录若存在 `<镜像>.md5`，会校验 MD5，不匹配报 `MD5 mismatch!` 并退出。
- `/run/reboot.lock` 或 `/run/.bootmode.lock` 存在时拒绝开工（上一次升级/回滚还没
  重启完成）。
