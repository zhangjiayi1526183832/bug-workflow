# Bug Fix workflow MCP bridge

把 `D:\dsh-workspace\bug-workflow` 那套 bug 修复工作流接进 DSH。装上之后
agent 手里会多出 14 个 `bugfix_*` 工具。

## 它做什么

平台跑一条 14 节点的流水线：`intake → resolve_device → prepare_repo → analyze
⇄ reproduce → plan_fix → apply_fix → collect_diff → build → deploy → verify_fix
→ regression → report → handoff`。其中 `analyze`/`plan_fix`/`apply_fix` 三个
节点要**由 agent 干活**，其余节点由平台自己的能力执行。

这个 bundle 只做一件事：把平台的 MCP 端点接到 DSH，让 agent 能建运行、领任务、
交结果、拿报告。

## 用之前必须有的

- `D:\dsh-workspace\bug-workflow\definitions\targets.local.yaml` 里配好编译机
  与设备的真实地址（这个文件已 gitignore）。
- 仓库根的 `.env`（从 `.env.example` 复制）里配好 `BUGFIX_*` 运维参数。
  没配也能起来，但会连到占位符主机名上，跑起来是连不上的。

## 典型流程

1. `bugfix_create_run` 给 `bug_id` + `title` + `repo`；要指定设备就再给
   `device` 与 `topology`，平台自己去拓扑库查管理地址。
2. 运行会停在 `WAITING_FOR_AGENT`，用 `bugfix_claim_agent_task` 领任务。
   返回体里的 `result_schema` 是**真的 schema**，照它写结果，别猜字段类型。
3. `bugfix_submit_agent_result` 交结果，平台继续往下推进。
4. 卡在门禁或需要人拍板时，`bugfix_get_pending_human` 能看到待办，
   `bugfix_submit_human_action` 用 `approve` / `reject` / `retry_node` 等处置。
5. 最后 `bugfix_get_run` 看状态，`bugfix_list_artifacts` +
   `bugfix_read_artifact` 取报告与补丁。

## 限制

- **不会真刷机**：`deploy` 默认 `pull`（设备自己从编译机拉包），要刷机得显式给
  `upgrade_cmd`，而刷机会重启设备、断开 ssh，平台最多等 6 轮 × 5 分钟。
- **真编译很慢**：`build` 节点跑真实构建是 3~4 小时，远超工具调用超时。要么把
  `build_command` 换成快速验证命令，要么先用 `bugfix_pause_run` 停在 build 前。
- **一次只跑一个 bug**：设备锁是全局的，同一条设备不能被两个运行同时占。
