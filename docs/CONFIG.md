# 配置与输入参数

这份文档回答两个问题：

1. **运维参数**（地址、账号、超时、重试）配在哪 —— 一份 `.env`，见第一节；
2. **每次运行要给它什么**（bug 号、仓库、用哪台机器）—— `bug_input`，见第二节。

两者边界很重要：把 `device` 这类「这次用哪台机器」的参数做成 `.env` 兜底值，
会带来「忘了传就默默刷到默认那台」的事故（`docs/ISSUES.md` 的
ISSUE-VERIFY-CRED-1 就是这个形态）。所以 `.env` 只放**同一套部署里不变
的东西**，剩下的必须显式传。

---

## 1. 运维参数：`.env`

```bash
cp .env.example .env      # 按实际环境填
python -m bugfix --mcp    # 启动时自动加载 .env
```

`.env` 已被 `.gitignore` 排除（真实地址、密码不进仓库）；仓库里只有
`.env.example` 模板，由 `tools/gen_env_docs.py` 从
`bugfix/envfile.py` 的 `PARAM_SPECS` 生成。

生效规则：

- **已存在的环境变量优先**。`BUGFIX_BUILD_HOST=x python -m bugfix` 里的 `x`
  会赢过 `.env`，临时改一个值不用动文件；
- 文件位置：`$BUGFIX_ENV_FILE`（显式指定；**指向不存在的文件会直接报错**，
  静默忽略等于拿占位符去连机器）→ 否则当前工作目录的 `.env`；
- **空值 = 没配**。`BUGFIX_BUILD_HOST=` 不会把 host 覆盖成空字符串，
  定义里的占位符继续生效；
- 拼错的键（`BUGFIX_DEPLY_TIMEOUT_SEC`）启动时会告警一次 —— 没有任何代码
  读它，配置会静默不生效，事后很难查。

### 部署形态

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_HOST` | str | `127.0.0.1` | HTTP 监听地址 |
| `BUGFIX_PORT` | int | `8080` | HTTP 监听端口 |
| `BUGFIX_DB` | str | `./bugfix.db` | SQLite 数据库路径 |
| `BUGFIX_DEFINITIONS` | str | `./definitions` | 工作流定义（YAML）目录 |
| `BUGFIX_ARTIFACTS` | str | `./artifacts` | 产物根目录 |
| `BUGFIX_DEFAULT_DEF` | str | （空） | 默认工作流定义 id；空则取目录里第一个 |
| `BUGFIX_SCHEDULER_INTERVAL` | float | `5.0` | 后台调度心跳间隔秒；<=0 关闭 |
| `BUGFIX_MCP_PATH` | str | （空） | MCP 挂载路径；空则不挂载（如 /mcp） |
| `BUGFIX_LOG_LEVEL` | str | `info` | 日志级别 |
| `BUGFIX_REMOTE_DIR` | str | （空） | 远端落盘目录（抓包、刷机后台日志都写这里）。空 = $HOME/bugfix-logs。必须落在登录用户自己名下，不要指向 /tmp 或系统目录 |

### 编译机（prepare_repo / build / collect_diff 连的那台）

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_BUILD_HOST` | str | （空） | 编译机地址（prepare_repo/build/collect_diff） |
| `BUGFIX_BUILD_USER` | str | （空） | 编译机登录用户 |
| `BUGFIX_BUILD_PORT` | int | `22` | 编译机 ssh 端口 |
| `BUGFIX_BUILD_WORKDIR` | str | （空） | 编译机上的仓库目录 |
| `BUGFIX_BUILD_PASSWORD` | str | （空） | 编译机密码；留空则走公钥 |

### 被测设备（deploy / verify_fix / regression 用的那类机器）

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_DEVICE_HOST` | str | （空） | 设备默认地址（不写 verify_host 时的回落） |
| `BUGFIX_DEVICE_USER` | str | （空） | 设备登录用户 |
| `BUGFIX_DEVICE_PORT` | int | `22` | 设备 ssh 端口 |
| `BUGFIX_DEVICE_PASSWORD` | str | （空） | 设备通用密码（单机型实验室只写这条） |
| `BUGFIX_DEVICE_LOGIN_SHELL` | str | `plain` | 设备 login_shell：plain | login | none（PicOS 必须 plain） |
| `BUGFIX_DEVICE_CREDENTIALS` | str | （空） | 按设备名区分的密码，逗号分隔：dut3=pw-b,dut4=pw-b |

### 资产库

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_TOPOLOGY` | str | （空） | 拓扑库路径；给了它就允许 resolve_device 把设备名换成管理地址 |
| `BUGFIX_TARGETS_OVERLAY` | str | （空） | 额外的 target 覆盖文件路径（优先级高于 .env 里的 BUGFIX_BUILD_*/DEVICE_*） |

### 超时（秒）

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_NODE_TIMEOUT_SEC` | int | `1800` | 节点默认超时；节点自己写了 timeout_sec 时以节点为准 |
| `BUGFIX_BUILD_TIMEOUT_SEC` | int | `21600` | 编译超时；s5860 从零全量编译实测 2-5 小时，给 6 小时。节点 timeout_sec 优先 |
| `BUGFIX_DEPLOY_TIMEOUT_SEC` | int | `1800` | 部署/刷机单命令超时；节点 timeout_sec 优先 |
| `BUGFIX_NET_TIMEOUT_SEC` | int | `60` | net.* 单命令超时 |
| `BUGFIX_REPRO_TIMEOUT_SEC` | int | `120` | 单条复现命令超时 |
| `BUGFIX_SWITCH_TIMEOUT_SEC` | int | `60` | switch.* 单命令超时 |

### 重试与等待

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_MAX_ATTEMPTS` | int | `2` | 节点失败最大尝试次数 |
| `BUGFIX_BACKOFF_SEC` | str | `5,30` | 重试退避秒数，逗号分隔 |
| `BUGFIX_AGENT_LEASE_SEC` | int | `1800` | agent 任务租约时长 |
| `BUGFIX_DEVICE_LOCK_TTL_SEC` | int | `1800` | 设备锁 TTL |
| `BUGFIX_RUN_LOCK_TTL_SEC` | int | `300` | 推进租约 TTL；进程被杀后最多这么久，那个 run 就能被别的进程接手 |
| `BUGFIX_RUN_LOCK_WAIT_SEC` | int | `30` | 交付 agent 结果时最多等多久让正在推进的进程让路；等不到就报错可重试 |
| `BUGFIX_MAX_LEASE_EXPIRIES` | int | `3` | agent 租约最多过期几次 |
| `BUGFIX_MAX_ADVANCE_FAILURES` | int | `3` | 同一 run 连续推进失败几次后判 FAILED；设为 1 表示一次失败即认命。这不是重试次数——每次失败本身已经由调度心跳在下一轮自动重试 |
| `BUGFIX_RECONNECT_WAIT_SEC` | int | `300` | 刷机后每次探测 ssh 的间隔秒（默认 5 分钟） |
| `BUGFIX_RECONNECT_ATTEMPTS` | int | `6` | 刷机后最多探测几次 |

### 上限

| 变量 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BUGFIX_MAX_PICOS_COMMANDS` | int | `200` | switch.picos 单批最大命令数 |
| `BUGFIX_MAX_CAPTURE_SEC` | int | `1800` | 抓包最长时长 |

### 常规做法：只配 `.env`

```ini
# 编译机
BUGFIX_BUILD_HOST=192.0.2.16
BUGFIX_BUILD_USER=your-user
BUGFIX_BUILD_WORKDIR=/srv/repos/your-repo

# 设备（同类设备共用账号，逐台密码见下一节）
BUGFIX_DEVICE_USER=admin
BUGFIX_DEVICE_LOGIN_SHELL=plain

# 拓扑库：给了它，device 就能反查出管理地址
BUGFIX_TOPOLOGY=./lab_topology.yaml
```

`BUGFIX_DEVICE_HOST` 只在「没有拓扑库、只想连一台」时才需要。配了
`BUGFIX_TOPOLOGY` 之后，`bug_input.device` 由 `resolve_device` 节点查出
地址，`BUGFIX_DEVICE_HOST` 只作为查不到时的回落。

### 多台设备密码不一样

同类设备（同型号、同账号、同 `login_shell`）只是地址和密码不同，不要为每台
写一个 target —— 靠 `BUGFIX_DEVICE_CREDENTIALS` 一张表区分：

```ini
BUGFIX_DEVICE_CREDENTIALS=dut1=pw-a,dut2=pw-a,dut3=pw-b,dut4=pw-b
# 需要区分用户名时：dut3=root:toor
```

这张表由引擎使用：`deploy` 节点的 `verify_device` 取 `bug_input.device`，
按名字换密码。**表里没有这台机器会直接报错**，不会回落到那个共用密码 ——
回落会拿别台的密码去连，报出来的却是「认证失败」，查起来毫无线索。

### 与 `definitions/targets.local.yaml` 的关系

两者都表达「真实地址」，可以只配一边：

| 方式 | 适合 |
| --- | --- |
| `.env` | 改一个文件就够；地址、密码、超时都在一处 |
| `targets.local.yaml` | 要表达结构（逐台凭据、每台不同的 `port`/`workdir`） |

两边都配时，**`targets.local.yaml` 与 `$BUGFIX_TARGETS_OVERLAY` 覆盖 `.env`**。
顺序是 `.env` → `targets.local.yaml` → `$BUGFIX_TARGETS_OVERLAY`，后者赢。

> 测试里用 `Runtime(..., targets_overlay={})` 显式说「不要任何覆盖」，
> 否则开发机上的 `.env` 会让用例连到真机器上。

---

## 2. 每次运行要输入的参数：`bug_input`

`create_run` 收一个 `bug_input` 对象，字段定义在
`schemas/bug_fix_input.json`。校验只要求 `bug_id` + `title`，
但**只给这两项跑不出结果** —— 下面的分级说的是「跑通需要什么」。

### 2.1 必填（缺了在 `intake` 节点就失败）

| 字段 | 说明 | 从哪来 |
| --- | --- | --- |
| `bug_id` | Bugzilla 缺陷号，例如 "22012" | Harness 侧从 Bugzilla 取 |
| `title` | 缺陷标题 | Harness 侧从 Bugzilla 取 |

### 2.2 强烈建议（不给会跑出门禁过不了的结果）

| 字段 | 说明 | 从哪来 |
| --- | --- | --- |
| `repo` | 代码仓库路径（远程 Linux 侧），**必须是该架构专属的那份代码**。不给则按 arch 从本地映射表里选；两者都不给才会失败转人工。 | 人填：内网仓库路径 |
| `base_ref` | 基于哪个 ref 建 worktree，例如 "origin/main" | 人填或默认 `HEAD` |
| `topology` | 拓扑库文件路径（YAML/JSON）。resolve_device 用它把 device 换成管理地址；也可内联整个拓扑对象。 | 人填：实验室拓扑文件 |
| `device` | 复现/验证用的实验室交换机标识，必须与拓扑库 devices[].name 完全一致（如 "dut2"）。给出后由 resolve_device 节点从拓扑查出管理地址与架构，无需再手填 device_host。 | 人填：从拓扑里挑一台 |
| `build_command` | 编译命令。不硬编码，必须由输入或定义提供（设计 §1.7）。 | 人填：该项目真实构建命令 |
| `build_artifact_globs` | 编译产物的 glob，例如 ["build/*.bin"] | 人填：与构建命令配套 |
| `verify_suite` | 验证修复用的测试套件/TCL 脚本 | 人填：针对该 bug 的验证命令。脚本自己连设备，并把真实的设备交互原样打印到 stdout（提示符 + 敲的命令 + 设备回显）——报告第五节的「自测过程」会把这些会话贴成一个代码块。想分段就在脚本里夹 `===== CLI SESSION <设备> =====` 与 `===== END CLI SESSION =====`；不打标记也行，平台靠 `admin@<设备>>` 提示符同样能切段。判定仍以退出码为准 |
| `regression_suite` | 回归测试命令（必须是可执行命令，不是套件别名；不填则节点报 MISSING_SUITE） | 人填：回归测试命令 |

> `regression_suite` 曾经有个 `default: "smoke"`，已删除：平台会把裸词当
> 命令执行，`smoke` 得到 exit 127，错因看起来像环境问题。现在缺省直接报
> `MISSING_SUITE`，指向真正原因。

### 2.3 条件必填（按部署方式）

| 字段 | 说明 | 从哪来 |
| --- | --- | --- |
| `deploy_method` | 部署方式。pull = 设备自己从 source_url 下载（推荐：产物在编译机上，控制机看不到它）；tftp/scp = 由控制机推送到设备；usb/local = 拷到 U 盘挂载点 / 控制机本地目录（不经过设备通道）；manual = 人工刷机。无论哪种，落点都由 deploy_dest 给出（tftp 可省略）（取值：`pull` / `tftp` / `scp` / `usb` / `local` / `manual`） | 通常用默认 `pull` |
| `source_url` | deploy_method=pull 时的下载地址，必须是设备能访问到的源。首选 sftp://<user>@<build-host>/home/<user>/pkgs/PicOS.bin（设备自带 libssh2，包放在自己家目录）；http/tftp 指向 /srv 时虽然能下，但 /srv 是公共下载目录，不要往那里放包 | 人填：编译机产物 URL |
| `deploy_dest` | 部署落点，所有推送类方式都读它，含义随 deploy_method 变：pull = 设备上的落地路径（如 /data/PicOS.bin）；scp = 设备上的目标路径；tftp = 设备上的远端文件名（相对 TFTP 根，可省略）；usb = U 盘挂载点下的目标路径；local = 控制机本地目标路径。除 tftp 外必填，缺了节点报 MISSING_DEPLOY_PARAM | 人填：设备上的落地路径 |
| `upgrade_cmd` | 包下载完之后在设备上执行的刷机命令，例如 "sudo upgrade /data/PicOS.bin"。不填则只拉包不刷机。命令本身会因设备重启而断开连接，这属于预期。 | 人填：只在真要刷机时给 |
| `reconnect_wait_sec` | 刷机后每次探测 ssh 是否恢复的间隔秒数，默认 300（五分钟）。仅在给了 upgrade_cmd 时有意义。 | 一般用默认 |
| `reconnect_attempts` | 刷机后最多探测几次，默认 6。与 reconnect_wait_sec 一起决定最多等多久（默认 6 × 5 分钟 = 30 分钟）。 | 一般用默认 |
| `deploy_verify_cmd` | 部署后回读版本的命令，例如 'show version'。不提供则部署判为 unverified（不算成功）。 | 人填：该设备查版本的命令 |
| `expect_version` | 期望部署上去的版本串，按 show version 里 `Software Version :` 标签后的值按段比较。写完整串（如 9.8.7-fixbug-18897-EC1/bdc7bfe9b1）才能核到产品码和 commit；只写 9.8.7 时部署仍会通过，但证据里 version_match 记为 prefix，摘要会写明产品码/commit 未核到；只写 commit 缩写也认。不写则不做版本判定。 | 人填：期望版本串 |

### 2.4 可选（有默认行为）

| 字段 | 说明 |
| --- | --- |
| `description` | 缺陷描述正文 |
| `product` | （无说明） |
| `component` | Bugzilla Component，用于路由到负责模块 |
| `severity` | （无说明） |
| `priority` | （无说明） |
| `version` | 软件版本，影响复现环境搭建 |
| `status` | （无说明） |
| `reporter` | （无说明） |
| `assignee` | （无说明） |
| `comments` | 缺陷评论，按时间正序 |
| `arch` | 目标交换机的 CPU 架构。给了它，git.prepare_workspace 就从 code_linux.extra.repo_by_arch 里挑该架构专属代码目录（一架构一份代码，见 docs/V2_ARCH_ISOLATION_PLAN.md §4.1）。设备的架构可由 resolve_device 从拓扑库读出后自动填；四条路优先级：显式 repo > arch 查表 > target.workdir。填了表里没有的架构会直接报 ARCH_REPO_UNMAPPED，不回落 workdir（那会编错架构）。 |
| `workspace_key` | 同一 bug 反复跑时复用的 worktree 名，建议 "bug号-v版本"（如 "21422-v1"）。传了它就固定复用同一棵树（保住 pica8 7.6G 的 build/ 缓存，省下 3~4 小时重编）；不传则按本次 run.id 每次新建一棵树。 |
| `workspace_mode` | 代码工作区形态。auto（默认）= 走了 arch 映射就用 inplace，显式给了 repo 就开 worktree。pica8 那套代码必须 inplace：build/ 被 .gitignore 排除，新建的 worktree 里没有 7.6G 编译缓存，每次都要从零编 3~4 小时，且子模块在 worktree 里是空目录（见 docs/V2_ARCH_ISOLATION_PLAN.md §5.1）。inplace 的代价是同一目录不能并发，由编译目录锁保证。 |
| `platform` | build.sh 的平台名（s3410/s5810/s5860/x86h/...）。填了它（或 model）且没填 build_command 时，build_params 节点会查 picos-build-params skill 的表把 build_command 补出来。可查不可猜：平台名写错不会在 create_run 被拒，要等编译几小时或刷错机器才发现。合法值见 skill 的 16 个参数全集。 |
| `model` | 设备市场型号（如 S5860-48XMG-U），可替代 platform：查表脚本会自己映射到 build.sh 平台名。与 platform 同时给时 platform 优先。查不到会判 PLATFORM_NOT_FOUND 并给出候选与建议，不会瞎猜一个。 |
| `extra` | 平台不读取此字段，仅原样存进输入快照供外部参考（调用方自己的标记/关联单号之类）。 |
| `unverified` | 结论层面的未验证项，逐条写进报告第 9 节。有别于字段缺失：这里写的是「验证到了什么程度、哪些结论仍不成立」，例如实验室拓扑复现不出该缺陷、根因仅静态收敛未上机取证。不填则报告第 9 节只列字段缺失项。 |
| `device_host` | 设备管理 IP 或主机名（ssh/tftp 目标）。仅在没有 topology 可查时手填；提供了 topology + device 时以资产库解析结果为准。 |
| `platform_cache` | 编译缓存策略，控制 build/ 里跨平台共用的子目录（sdk/arm/linux/…）何时清理。auto（默认）= 构建命令或产物 glob 变化时清理——同一个 worktree 换平台编译会踩到上一个平台留下的 .d 依赖（里面写着 sysroot 绝对路径），不清就会在编了几十分钟后报找不到头文件；always = 无条件清理，人确认缓存脏了时用；never = 从不清，共享缓存且确认同平台复用时用。不填等同 auto。 |
| `build_jobs` | 编译并行度，写成顶层 make 的 -jN（默认 1，即不并行）。注意 os-dev/Makefile 的 kernel/SDK/EPDM 三处子 make 硬编码了 -j8，顶层给了 -j40 反而会被子 make 压回 8 并告警 `-j8 forced in submake`；本字段只保证顶层生效。 |
| `build_env` | 编译时要带进目标机的额外环境变量（键值对），例如 {"CCACHE_DIR": "<共享缓存目录>"}。与 build_jobs 同时给时，这里的 MAKEFLAGS 优先。 |
| `docker_env` | build_env/build_jobs 怎么送进容器。auto（默认）= 平台自动给命令里的 `docker exec`/`docker run` 补不带值的 `-e KEY`（从当前环境继承）；off = 不改命令，只在明显送不进去时告警。export 只影响宿主机这一层，docker exec 不继承，不补 -e 的话容器里读不到（实测容器内 $MAKEFLAGS 为空）。 |
| `preflight_busy` | 起编译前是否检查这棵 worktree 上已有别的编译在跑。auto（默认）= 用 `ps -eo pid,ppid,etime,args` 看有没有 `build.sh`，看见就报 WORKSPACE_BUSY 且不自动重试——两个 attempt 并发写同一个 `build/`，报出来的错却是 `git clone` 到非空目录，离真实原因隔了整整一个节点；off = 跳过探测，确认占用者是别人的编译且不打算等时用。探测不到（ps 失败/目标不可达）只告警放行，不会把编译永久卡死。不填等同 auto。 |
| `branch_mode` | 修复分支模式。per_bug（默认）= 在代码目录里检出（或重置）一条「从问题分支迁出」的本地分支，名字是 bugfix-<bug号>，起点是 base_ref 指向的分支（main / origin/main / bug22236 都行）——这样改完可以直接 rebase 回问题分支。keep = 不动当前分支，沿用目录原来的 HEAD（调试或临时验证时用）。只在 mode=inplace 时生效：worktree 模式本来就每次新开工作树，不改分支。 |
| `commit_prefix` | 本地提交信息的前缀，只接受 Fix bug / Add feat / Ref 三个值（团队规范），默认 Fix bug。最终信息是「<prefix>#<bug_id>,<一句话说明>」，例如 `Fix bug#12345,fix user authentication issue`。只影响提交信息措辞，不影响分支与文件范围。 |

### 2.5 一个能跑通的 `bug_input`

```json
{
  "bug_id": "22012",
  "title": "示例缺陷",
  "repo": "/srv/repos/your-repo",
  "base_ref": "origin/main",
  "topology": "./lab_topology.yaml",
  "device": "dut3",
  "build_command": "./build.sh x86h",
  "build_artifact_globs": [
    "build/*.bin"
  ],
  "source_url": "sftp://user@build-host/home/user/pkgs/PicOS.bin",
  "deploy_dest": "/data/PicOS.bin",
  "deploy_verify_cmd": "cli -c 'show version'",
  "expect_version": "9.8.7",
  "verify_suite": "python3 /srv/tests/verify_22012.py",
  "regression_suite": "python3 /srv/tests/regression_smoke.py"
}
```

### 2.6 不要放进 `bug_input` 的东西

- **密码**。它们走 `.env`（`BUGFIX_BUILD_PASSWORD` /
  `BUGFIX_DEVICE_CREDENTIALS`）。`bug_input` 会原样写进
  `workflow_run.bug_input_json` 并经 `GET /api/runs/{id}` 返回，而那个
  接口没有鉴权。
- **每次运行都会变的东西**（时间戳、临时目录）。用节点参数或环境变量
  表达，写进 `bug_input` 会被当成输入的标识参与版本追踪。

---

## 3. 参数在哪读（实现视角）

| 位置 | 读的是 |
| --- | --- |
| `bugfix/envfile.py` | `.env` 解析、参数目录、类型化读取、从 env 合成 target 覆盖 |
| `bugfix/__main__.py` | `--host/--port/--db/...` 的默认值全部来自 env |
| `bugfix/api/app.py` | `create_app_from_env()` 读 env 建 Runtime |
| `bugfix/mcp/server.py` | `runtime_from_env()` 与 CLI 参数默认值读 env |
| `bugfix/runtime.py` | `_load_targets_overlay()` 合并三个覆盖来源 |
| `bugfix/capabilities/*.py` | 各能力超时用 `env_int(...)` 读，模块常量只是兜底 |

**不要在模块级写 `TIMEOUT = env_int(...)`**：模块级只在 import 时求值一次，
之后 `load_env_files()` 就不生效了，测试也没法逐例覆盖。
