# V2 方案：外部参数契约 与 多架构编译隔离

> 状态：**V2-0 / V2-1 / V2-2 / V2-3 已落地；V2-4 未跑（等真实 x86h 编译）；V2-5 未做。**
> 触发：用户 2026-11-25 提出「外部参数在哪填」「一份代码只能编一个架构」「三个架构的代码已备好」三个问题，并要求「只写方案不执行，等两个 P0 和一个 P1 全部解决之后再迭代」。
> 本文档前半部分保留当时的现状取证（历史记录，不要当现状读）；§6 实施表已按实际落地情况更新。
> 落地细节与边界见 `docs/ISSUES.md` 的 `ISSUE-PICA8-MULTI-ARCH-1`、`ISSUE-BUILD-ENV-LOST-1`。

---

## 0. 这份方案要解决什么

三个问题，两个层面：

| 层面 | 问题 | 归属章节 |
| --- | --- | --- |
| 输入契约 | 代码位置、设备 IP、架构、拓扑这些外部参数，调用方现在能填在哪？填不满的怎么办？ | §1 §2 §3 |
| 执行环境 | 一份代码只能编一个架构，跨架构会污染；`git clean -dfx` 又要重付 3-4 小时。多个架构的代码怎么调度？ | §4 |

另外发现三处「当前工作流直接跑 pica8 会失败」的硬伤，一并写进 §5，因为它们是 V2 落地前必须先解决的问题。

---

## 1. 现状：外部参数填在哪里

输入契约是 `schemas/bug_fix_input.json`（117 行，`additionalProperties: true`，必填只有 `bug_id` + `title`）。逐字段核对「用户问的四类参数」：

| 用户关心的参数 | 契约里有没有 | 字段名 | 现状评价 |
| --- | --- | --- | --- |
| 代码位置 | **有** | `repo`（"代码仓库路径（远程 Linux 侧）"）、`base_ref`（"例如 origin/main"） | 能填，但目前只支持**一个**仓库路径，且 YAML 里 `prepare_repo` 硬绑 `target: code_linux` |
| 实体机器 IP | **有** | `device_host`（"设备管理 IP 或主机名（ssh/tftp 目标）"）、`device`（"实验室交换机标识，例如 lab-sw-01"） | 能填，`deploy.run` / `test.run` 都读它 |
| 架构 | **没有** | — | `grep -rn "arch" schemas/` 零命中；只能塞进 `extra`，而 `extra` **没有任何能力消费** |
| 拓扑 topo | **没有** | — | `grep -rn "topo" schemas/ bugfix/` 零命中；同上，只能塞 `extra` |

补充两个已存在但没被用起来的字段：

- `build_command` / `build_artifact_globs`：能填，且 `examples/bug_input_22012.json:14` 的默认值 `["build/*.bin"]` 与「包在 pica8/build 目录下」一致，这一点契约是对的。
- `extra`（object）：`bugfix/capabilities/intake.py:230-231` 会原样收下并透传，但全仓只有 `loader.py:99`、`intake.py:230/231/243` 三处提到它，**没有一个能力读它**。所以「把架构塞进 extra」目前等于丢弃。

还有一处影子字段：`repro_config` 出现在 `examples/bug_input_22012.json:24`、被 `bugfix/capabilities/intake.py:214-215` 规范化，但 **schema 里没有定义**（靠 `additionalProperties: true` 兜住），而 `definitions/bug_fix.yaml` 的 `reproduce` 节点用的是 `steps: "{{ nodes.analyze.output.repro_steps }}"`，不读 `repro_config`。V2 应该顺手裁决：转正或删除。

### 1.1 一个关键限制：target 只能选，不能生成

`bugfix/engine/engine.py:675-684` 的 `_resolve_target` 解析顺序是：

```
params["target"]（插值后的字符串，可以写 "{{ inputs.build_target }}"）
  → wf.defaults["target"]
  → wf.targets 里的第一个
```

`TargetDef`（`bugfix/contracts.py:334-344`）字段是 `key / kind / host / user / port / workdir / extra`，`extra: dict` 存在但**全仓无消费点**。

结论：**让 target 由输入选是可行的（插值支持），但 `targets` 段本身是 YAML 静态写的**——不能为「任意主机 + 任意架构」动态生成 target。所以要支持多编译机，只能预先在 YAML 里列全，或者让 `repo` / `workdir` 这类可变部分由 inputs 提供、target 只保留「登录方式」。

---

## 2. 缺口：架构与拓扑没有位置，且塞不进去

三个具体障碍：

1. **没有字段。** `arch` 和 `topo` 在 schema、YAML、能力层都不存在。
2. **`extra` 是死信箱。** 详见 §1，透了但没人读。
3. **`TargetDef.extra` 也是死信箱。** 想用 target 携带架构信息同样走不通。

所以 V2 必须新增**一等字段**，不能靠 `extra` 糊。

---

## 3. 方案一：输入契约扩展

### 3.1 新增字段（建议）

在 `schemas/bug_fix_input.json` 的 `properties` 里加：

```jsonc
"arch": {
  "type": "string",
  "enum": ["x86", "x86h", "arm", "mips"],
  "description": "目标包架构。必填。必须与 repo 指向的代码目录架构一致（平台校验一致性，不替你拼路径）。"
},
// 2026-11-26 实测确认（见 §3.6）：arm 不需要拆成 arm/arm64。
// pica8 的 build.sh 只有 32 位 ARM 工具链（arm-linux-gnueabi- / arm-buildroot-linux-gnueabi-），
// 全仓 build.sh / run.sh / build_frr.sh / build_gnmi.sh / os-dev/Makefile 里
// grep "aarch64|arm64|gnueabihf" 零命中。ARCH_ENUM 保持四值。
"topo": {
  "type": "object",
  "description": "复现/验证拓扑。devices 必须是结构化对象（字符串列表无法携带 arch/mgmt_ip，会让按架构选机失效）。",
  "properties": {
    "devices": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["name", "arch"],
        "properties": {
          "name":      { "type": "string", "description": "设备标识，全拓扑唯一，链路用它引用" },
          "arch":      { "type": "string", "enum": ["x86", "x86h", "arm", "mips"] },
          "model":     { "type": "string" },
          "mgmt_ip":   { "type": "string", "description": "仅 IPv4" },
          "console":   { "type": "string" },
          "os_version":{ "type": "string" },
          "role":      { "type": "string" },
          "site":      { "type": "string" },
          "rack":      { "type": "string" },
          "u":         { "type": "string" },
          "tags":      { "type": "array", "items": { "type": "string" } },
          "ports":     { "type": "array", "items": { "type": "string" } }
        }
      }
    },
    "links": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["a", "b"],
        "properties": {
          "a":    { "type": "object", "required": ["device", "port"],
                    "properties": { "device": { "type": "string" }, "port": { "type": "string" } } },
          "b":    { "type": "object", "required": ["device", "port"],
                    "properties": { "device": { "type": "string" }, "port": { "type": "string" } } },
          "speed":{ "type": "string" },
          "media":{ "type": "string" },
          "note": { "type": "string" }
        }
      }
    },
    "notes":   { "type": "string" },
    "version": { "type": "string" }
  }
}
```

`build_host`（编译服务器地址）**暂不加**——如果编译机固定是 `192.0.2.16` 一台，继续用 YAML 里 `code_linux.host` 写死即可；等多编译机成为现实再加。见 §7.1 第 2 条。

### 3.2 三个设计决定及理由

**决定 A：`arch` 用 enum，不用自由字符串；`arch` 与 `repo` 都必填，平台只校验两者一致。**
理由：`build.sh` 的平台分派是 `case $PLATFORM`（`build.sh:139` 附近的 `case $PF_TYPE in`），平台名同时决定 `ARCH`、`CROSS_COMPILE`、内核分支（`build.sh:401-407` 五个 `LINUX_BRANCH` 分支）。写错一个字母会在编译 40 分钟后才报 `NOT supported model`（`build.sh:334`）。用 enum 在入口就拦住。

**已定（用户 2026-11-25 决定）：调用方同时提供 `arch` 和 `repo`，平台校验两者一致；平台不替调用方拼目录路径。** 这样以后换目录命名规则（或一个架构多份代码、或多架构共用一份代码的例外场景）不需要改平台代码。

校验方式不做成「读 pica8 的构建脚本」，而是做**低成本交叉验证**：跑编译前先确认 `<repo>/build/{arch}/rootfs` 或 `<repo>/build/{x86|arm|...}/` 是否存在/可创建，并在日志里记录实际使用的 `ARCH`。第一版甚至可以只做「`repo` 路径里是否含 `/code/{arch}/`」这种弱校验 + 警告，不阻塞。

**决定 B：`build_host` 暂不加入（推迟到多编译机成为现实）。**
理由：现在是单编译机（`192.0.2.16`），YAML 里 `code_linux.host` 写死就够用。硬加一个字段会让调用方多填一个当前恒定的值，收益为负。等真的出现「x86 编译机、arm 编译机分开」时再加，届时 `prepare_repo`/`build`/`collect_diff` 三个节点的 target 才能由输入选（`_resolve_target` 已支持 `params.target` 插值，改动只在这些节点的 YAML params）。

**决定 C：`topo` 第一版的 `devices` 就直接做成结构化对象（不是字符串列表），`links` 第一版也结构化到「设备+端口」两端。**
落地时修正（2026-11-26，`bugfix/capabilities/inventory.py` 实现后回灌）：原草案写的是 `devices: array of string`，但字符串列表**装不下 `arch`/`mgmt_ip`/`ports`**，`inventory.for_arch` 这种「按架构选机」的查询就无法实现——这是 blocking 级缺陷，不是风格问题。同理 `links` 若用自由文本，端口引用无法校验（切错的结果是「校验通过但连错机器」）。因此第一版即采用结构化对象；`notes`/`version` 仍保留自由文本。端口用 `{device, port}` 而不是 `"SW1:eth1/1"`：Junos 通道化端口写作 `xe-0/0/0:0`，PicOS 拆分局端口也带 `:`，字符串切分不再唯一。
理由（用户 2026-11-25 决定）：先做列表够用；后续还是需要结构化端口链路，**而且 topo 本身会变**。所以 schema 设计要留扩展余地：

```jsonc
"topo": {
  "type": "object",
  "description": "复现/验证拓扑。devices 为结构化对象（见 §3.1 的完整字段表）。",
  "properties": {
    "devices": { "type": "array", "items": { "type": "object" } },
    "links":   { "type": "array", "items": { "type": "object" } },
    "notes":   { "type": "string" },
    "version": { "type": "string", "description": "拓扑描述版本。topo 会变，记录版本便于追溯当时用的是哪版。" }
  }
}
```

因为 topo 会变，**每次 run 必须把当时用的 topo 快照存进证据**（`intake.normalize` 已经会把输入规范化成 `bug_input_normalized.json`，只要 topo 进了 schema 就自动有快照）。报告里也要引用这份快照，否则事后无法复现。

### 3.3 与现有字段的关系

- `repo` 语义要收窄：从「代码仓库路径」改成「**该架构专属的代码目录**」，并在 docstring 里明确「不同 arch 不要指向同一个目录」（理由见 §4）。当前以用户已备好的三份目录为准：`/srv/build/code/{x86,x86h,arm}/pica8`。
- `base_ref` 保留。
- `device` / `device_host` 保留不变。
- `extra`：见 §3.5。

### 3.4 校验位置

`Runtime.create_run` 已经在 `bugfix/runtime.py:131` 调 `self._validate_input(wf, bug_input)`，用自研的 `validate_schema`（`bugfix/engine/engine.py:158-217`，支持 `type/properties/required/additionalProperties/items/enum/const/oneOf/minimum/maximum/minLength/maxLength`）。新增字段只要写进 schema，**入口校验自动生效**，不需要额外代码。

但 `arch` 与 `repo` 的**一致性**校验（repo 目录的 `BOX` 或 `.container.run` 记录的架构是否等于 `arch`）需要新代码。按用户约束（§4.3 方案 B 的排除理由），**不能去读或改 pica8 的构建脚本**，所以一致性校验的第一版做成**平台侧弱校验**：只检查 `repo` 路径是否形如 `.../code/{arch}/...`，不匹配就记 warning 并通过；后续要做强校验时，可以在 `git.prepare_workspace` 里用 `git -C <repo> rev-parse` 之外的方式（例如读 `.container.run` 的 `BOX`）确认，但那需要用户确认「读这些文件算不算碰 pica8」。

### 3.5 `extra` 的处理（用户追问「5 啥意思」）

**先说这个字段是干嘛的。** `schemas/bug_fix_input.json` 里有一个 `extra` 字段，类型是 object，描述是「调用方附加的自由字段，原样透传给能力层」。意思是：schema 里没定义的参数，调用方可以塞进 `extra`，平台不检查内容。

**问题在哪。** 我查过了：`extra` 被收下（`bugfix/capabilities/intake.py:230-231`）之后，**全仓没有任何一个能力去读它**。也就是说塞进去的东西进了黑洞——写的人以为平台会用，实际谁也没用。

**用户 m03285：「都可以」** ⇒ 两个选项都接受，由本方案定。

**本方案决定：保留，但把 description 改成大白话「平台不读取此字段，仅原样存进快照供外部参考」**。理由：删掉会打破已有调用方（`additionalProperties: true` 虽然还允许传，但 schema 里没这个名字就没法在文档里解释），而保留 + 说清「平台不读取」既诚实又零成本。这一条不影响任何行为，纯文档修正，可以和 V2-0 一起做。

---

### 3.6 `arm` 不拆成 `arm`/`arm64`（实测确认，2026-11-26）

`agent-g` 在把 6 台 DUT 入库时提出一个风险：这批机器（S3410L-48TF / S3410-48TS-P / S5860-48XMG-U / S5810-48TS-P）用的都是 **ARM Cortex-A9，即 32 位 ARMv7**，不是 aarch64；如果平台把 `arm` 当作 64 位工具链，编出来的包刷不上去。

**实测结论：pica8 只有 32 位 ARM 工具链，`ARCH_ENUM` 保持四个值不动。**

证据（全部在编译服务器 `192.0.2.16` 的 `/srv/build/code/x86h/pica8`，HEAD `0123456789`）：

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 全仓是否有 64 位 ARM 工具链 | `grep -rn 'aarch64\|arm64\|gnueabihf' build.sh run.sh build_frr.sh build_gnmi.sh os-dev/Makefile` | **零命中** |
| `build.sh` 里 arm 系列用过哪些 `CROSS_COMPILE` | `grep -n 'CROSS_COMPILE=' build.sh` | 只有 `arm-linux-gnueabi-` 与 `arm-buildroot-linux-gnueabi-`（共 8 处），全是 32 位 gnueabi |
| `build.sh` 的 case 分支有哪些 arm 平台 | `grep -nE '^  [a-z0-9_.|-]+\)$' build.sh` | `as4610` / `armv` / `armvl` / `s3270` / `s3410` / `s5810` / `s5860` / `s5580-48s` / `mips` / `x86` / `x86v` / `x86DCN` / `x86EC1` / `x86h` / `x86hDCN` —— **没有任何 aarch64/arm64 分支** |
| `run.sh` 的镜像分派 | `sed -n '1,60p' run.sh` | `^arm\|^as4610\|^n30\|^n31\|^s58` → `picos-build:debian-bookworm-arm`（单一 arm 镜像，不区分 32/64） |

因此：

- 用户已备好的 `/srv/build/code/{x86,x86h,arm}/pica8` 三份目录里，`arm` 就是 32 位 ARMv7，与 6 台 DUT 的 Cortex-A9 一致，**不存在「arm 其实是 arm64」的情况**。
- `ARCH_ENUM = ("x86", "x86h", "arm", "mips")` 保持不变（`bugfix/capabilities/inventory.py:179`）。
- **不需要**在 6 台上跑 `uname -m` 来验证架构——工具链事实已经确定架构是 32 位，真机 `uname -m` 只会得到 `armv7l`，不会改变结论。
- 真正需要 `uname -m` 的是另一件事：确认设备上跑的是不是 PicOS，以及 PicOS 的 `uname -m` 输出长什么样（用于 `switch.picos` 的 linux 模式判定），这属于 V2 之后的话题。

> 注：`agent-g` 的建议是把 `arm` 拆成 `arm`/`arm64`。按实测，这个拆分在 pica8 上没有对应工具链支撑，拆了反而会让调用方填一个恒不可用的值。所以**不拆**。

## 4. 方案二：架构隔离与缓存复用

这是本次真正棘手的地方。用户的判断完全正确，下面给出实测证据。

### 4.1 为什么「一份代码只能编一个架构」

`build.sh:28` 把构建根目录写死：

```
BUILD_DIR=$(dirname "$(realpath "$BUILDER")")/build
```

即**永远是 `<repo>/build`**，不按架构分。而 build 下面的子目录分两类：

| 子目录 | 是否按架构分 | 实测证据 |
| --- | --- | --- |
| `build/{x86,x86h,...}/rootfs`、`stage` | 是 | `build/x86/rootfs`、`build/x86/stage` |
| `build/linux/{ARCH}` | 是 | `os-dev/Makefile:46` `BUILD_KERNDIR?=${BUILD_DIR}/linux/${ARCH}`；实测 `build/linux/x86/` |
| `build/sdk/{ARCH}_*` | 是 | `os-dev/Makefile:75-76`；实测 `build/sdk/x86_hsdk_6.5.30h/`、`build/sdk/x86_epdm/` |
| `build/exlib/{ARCH}_*` | 是 | 实测 `build/exlib/x86_hsdk_6.5.30h/` |
| **`build/frr`** | **否** | `build_frr.sh:44` `ROOTFS=$SRC_DIR/build/$ARCH/rootfs`，但包目录不是按 arch 建的；实测 `build/frr` 下已有 **852 个 `.o/.lo`**，路径如 `build/frr/isisd/isisd.o` |
| **`build/gnmi`** | **否** | `build_gnmi.sh:61` `PKG_DIR=$SRC_DIR/build/$PKG`（`PKG=gnmi`，无 ARCH）；`:71` `PKG_BUILD_DIR=$SRC_DIR/build/$ARCH/.$PKG-build` 只有 build 目录带 ARCH |
| **`build/gnmi-frr`** | **否** | 同上模式 |
| **`build/pcre2`** | **否** | 同上模式 |

结论：**用户说得对，而且比他说的更严重**——不只是「会有问题」，而是 `build/frr` / `build/gnmi` / `build/pcre2` 这三棵源码树一旦用 x86 编过，改成 arm 会直接踩到「x86 的 `.o` 被 arm 的链接器吃」，报的错通常是 `file format not recognized` 或莫名其妙的符号缺失，很难定位到「其实是缓存污染」。

### 4.2 为什么 `git clean -dfx` 代价那么大

实测 `build/` 各子目录体积（`du -sh build/*`）：

```
4.2G  build/sdk        ← 最贵，Broadcom SDK
1.9G  build/linux      ← 内核（实测编了约 1 小时，16:14 完成）
529M  build/frr
457M  build/gnmi
448M  build/gnmi-frr
136M  build/x86
 15M  build/pcre2
8.0K  build/exlib
```

合计 7.6G。而 `build` 在 `.gitignore:51` 里（`build/`），所以 `git clean -dfx` **会把这 7.6G 全删**。实测确认：

```
build/frr          IGNORED_WILL_BE_DELETED
build/pcre2        IGNORED_WILL_BE_DELETED
build/gnmi-frr     IGNORED_WILL_BE_DELETED
build/linux        IGNORED_WILL_BE_DELETED
build/sdk          IGNORED_WILL_BE_DELETED
```

这就是用户说的「相当于初始化代码，编译时间又拉长」。首次 3-4 小时，主要就是 sdk + linux 两段。

### 4.3 三个候选方案

**方案 A（推荐）：一架构一代码目录，缓存永久常驻。**

前提：用户已经准备好了 `/srv/build/code/{x86,x86h,arm}/pica8` 三份代码。实测：

```
x86    HEAD=0123456789  build=          artifacts=
x86h   HEAD=0123456789  build=7.6G      artifacts=78M
arm    HEAD=0123456789  build=          artifacts=
```

三份都是 `main` 分支、互不干扰，且**只有 x86h 有 build/**（说明它已经被编过一轮，缓存是热的）。

工作流侧要做的事：
1. 输入里 `arch` 与 `repo` **都必填**，平台只校验两者一致（用户 2026-11-25 决定：`两者都给吧…目前先以我的为准`）。**平台不替调用方拼目录路径。**
2. **永不执行 `git clean -dfx`**。清理只在人工确认后进行。
3. 缓存复用靠「同一目录反复用」，不做任何 worktree 隔离（原因见 §5.1）。

优点：零侵入（**完全不改 pica8 任何代码**，符合用户「pica8 代码中只改业务代码」的红线）；缓存命中率最高（x86h 的 sdk/linux 已经编好，后续只需增量）；架构隔离是文件系统级的，不可能串。
缺点：同一架构并发跑多个 run 会抢同一份 `build/`；需要额外的互斥（正好可以复用现有的设备锁机制，见 §4.4）。

**方案 B（已排除）：同目录 + build 按架构分目录。**

原设想是改 `build.sh:28` 为 `BUILD_DIR=.../build/${ARCH}`，同时改 `build_frr.sh` / `build_gnmi.sh` / `build-xorplus` / `os-dev/Makefile` 里所有硬编码的 `build/`。

**排除理由（用户 2026-11-25 明确约束）：「pica8 代码中只改业务代码。不允许为了解决目前问题而更改其他非业务代码。」** `build.sh` / `os-dev/Makefile` / `build_frr.sh` 都是构建基础设施，不属于业务代码，一律不动。这条约束同时否掉了任何「给 pica8 打补丁绕过问题」的思路（包括 §5.2 里「改构建脚本」那种选项）。

⇒ **长期路线固定为「一架构一代码目录 + 平台侧隔离」，pica8 侧零改动。**

**方案 C：每次 `git clean -dfx`。**

等于放弃缓存，每次 3-4 小时。**只有在前两个方案都不可行时才考虑**（现在方案 A 可行且不碰 pica8，所以 C 不采用）。

### 4.4 编译目录互斥（防御性约束，不是主流程）

**用户 m03285 已明确：「一般情况下不会让你同时解决多个 bug」。** 所以这一节不是要设计排队调度，而是**防止误操作把正在跑的编译搞坏**——成本很高（3-4 小时），出一次事故比加一把锁贵得多。

**风险本身（问题 2 的答案）。** `<arch>/pica8/build` 这一个目录是**独占资源**。如果两个 run 都指向 `code/x86h/pica8` 并同时跑 `build.sh`：

- 两边同时往同一个 `build/` 写 `.o`，互相踩踏；
- 更硬的是 `build.sh:339` 开头就 `rm -rf ${SRC_DIR}/artifacts && mkdir ${SRC_DIR}/artifacts`——**后启动的会把先启动的日志和产物全删掉**，产物归属说不清。

**结论：加一把锁，抢不到就报错，不做排队。**

| 处理方式 | 行为 | 采用？ |
| --- | --- | --- |
| 排队（`wait_sec` > 0） | 第二个 run 挂着等，每隔几秒重试抢锁 | **不采用**。引擎同步执行能力节点（`engine.py` 模块 docstring：「能力节点在本进程内同步执行…代价是单 run 的能力执行会占用调度线程」），等待会堵住整个调度循环；且等 4 小时没有意义 |
| 直接拒绝（`DEVICE_BUSY`） | 抢不到立刻失败，`retryable=False`，转 `WAITING_FOR_HUMAN` | **采用**。不堵线程，错误文案直接说清「x86h 编译目录被 run_xxx 占用」 |

**实现方式（复用现有设备锁，零新增机制）**：`device_id = f"build-dir:{arch}:{repo_path}"`，走 `bugfix/db/store.py:778-820` 的 `acquire_device`/`renew_device`/`release_device`，由引擎 `bugfix/engine/engine.py:573/597/603` 的 `DeviceLease` 负责心跳（`interval = ttl/3`）。编译 3-4 小时远超默认 TTL 1800s，**必须靠心跳续租**——现有实现已经覆盖，不用改。

因为默认不并发，`wait_sec` 保持 0（引擎 `_wait_sec` 的默认值，见 `bugfix/engine/engine.py:665`）即可，不需要配置项。

**副产品（顺带成立的收益）**：不同架构的 run 天然并行（`build-dir:x86:*` 和 `build-dir:x86h:*` 是两把锁），同一架构的 run 互斥——正好对上用户说的「最好用同一个架构的机器」。

**将来若真要排队**：不是加大 `wait_sec`，而是把 build 改成**提交式**（起进程立刻返回、调度器异步轮询产物），那样等待才不占线程。留作 V2-5 的可选项。

---

## 5. 当前工作流跑 pica8 的三处硬伤（V2 必须先修）

这三条不是「优化」，是「现在就跑不通」。逐条给证据和修法。

### 5.1 `git.prepare_workspace` 的 worktree 方案对 pica8 不成立

`bugfix/capabilities/git.py:208` 建的是 `git worktree add -b bugfix/<run_id> <repo>/.worktrees/bugfix-<run_id>`。实测三个问题：

1. **`build/` 不在 worktree 里。** `git worktree add -f /tmp/wt_probe HEAD` 之后 `worktree 里有 build/ 吗: NO`（因为 `.gitignore:51` 忽略 `build/`，worktree 只检出被跟踪的文件，193307 个）。⇒ 每个 run 从零编译 3-4 小时，缓存完全不复用。
2. **子模块是空目录。** `wt3/linux` 条目数 = 0。而 `build.sh:407` 要 `cd linux && git remote set-branches ...`。
3. **git 会向上找到主仓库。** 在 worktree 的空 `linux/` 目录里跑 `git rev-parse --git-dir` → `/srv/build/code/x86h/pica8/.git/worktrees/wt3`（rc=0）。即 git 把空目录当成 worktree 根的一部分，`build.sh:407` 的 `git remote set-branches` **改的是主仓库/worktree 的 config**，仍然拿不到内核源码，而且会污染配置（本席在调试时踩过一次，改了父仓库的 `remote.origin.fetch`，已恢复）。

**修法建议（V2）：** 给 `git.prepare_workspace` 加一个 `mode: inplace | worktree` 参数。pica8 这类带未初始化子模块、且缓存 7.6G 的项目，只用 `inplace`——直接在 `<arch>/pica8` 里改，靠 `git stash` / 临时分支做回滚，不建 worktree。代价是同一目录不能并发（正好由 §4.4 的锁保证）。

### 5.2 分支名 `bugfix/<run>` 会破坏镜像文件名

`build.sh:129`：

```bash
RELEASE=$(git -C $SRC_DIR rev-parse --abbrev-ref=strict HEAD | sed "s+\(^[^[:digit:]]\)+9.8.7-\1+")
```

`os-dev/Makefile:584`：

```make
cp -f ${TOP_DIR}/installer_common/sharch_body.sh ${BUILD_DIR}/${ONIE}
```

其中 `ONIE="$PICOS_IMAGE"`、`PICOS_IMAGE=PicOS-${RELEASE}...`（`build.sh:483`）。

实测两种分支名的 RELEASE：

```
branch=main                     RELEASE=9.8.7-main                     PICOS_IMAGE=PicOS-9.8.7-main-0123456789-x86h.bin
branch=bugfix/run_1a2b3c4d5e6f  RELEASE=9.8.7-bugfix/run_1a2b3c4d5e6f  PICOS_IMAGE=PicOS-9.8.7-bugfix/run_1a2b3c4d5e6f-0123456789-x86h.bin
```

第二种路径里带 `/`，`build/PicOS-9.8.7-bugfix/` 这个目录不存在 → `cp` 失败。⇒ **只要在 `bugfix/*` 分支上跑 `build.sh`，最后一步打包必挂**（而且要等编完 3-4 小时才发现）。

**修法建议（V2）——只改平台侧，绝不改 pica8：**

按用户约束「pica8 代码中只改业务代码，不允许为了解决目前问题而更改其他非业务代码」，**不能去动 `build.sh` 或 `os-dev/Makefile`**。所以只能在平台侧绕开：

1. **首选：分支名不含 `/`。** 改 `bugfix/capabilities/git.py:208` 一处：`branch = f"bugfix/{_branch_safe(run_id)}"` → `f"bugfix-{_branch_safe(run_id)}"`。这样 `RELEASE=9.8.7-bugfix-run_xxx`，镜像名里没有 `/`，`cp` 正常。属于冻结层，要 lead 决策，但改动极小、语义不变。
2. **备选：编译前临时切分支。** `build.run` 执行前 `git checkout -B tmp-build-<run_id>`（分支名无 `/`），编完切回。缺点是会改 `pica8` 的工作区状态，且如果 `build.sh` 中途被打断，分支就留在临时态，需要人工收拾。

**推荐 1**，因为它是纯平台侧改动，对 pica8 零侵入，且不改变构建语义。

### 5.3 build 节点超时 3600s < 首次编译 3-4 小时

`definitions/bug_fix.yaml:157` build 节点 `timeout_sec: 3600`。而 `build.run` 的 `_resolve_timeout`（`bugfix/capabilities/build.py:61-74`）优先读 `params["timeout_sec"]`，`params` 里没有就用 `DEFAULT_TIMEOUT_SEC = 3600`。`ShellRunner.run` 超时会 `code = 124` → `status="timeout"` → `BUILD_TIMEOUT` retryable=True → 重试 1 次（`max_attempts: 2`）→ 再超时 → `on_exhausted: pause_for_human`。

⇒ **当前配置下首次编译必定被判超时**，即使机器正常在编。

**修法建议（V2）：**
1. `timeout_sec` 提到 4-5 小时（首次）或按 `arch` 分级（`x86h` 首次 4h、增量 1h）。
2. 更好的做法：**改成「提交式」编译**——`build.run` 只负责 `nohup build.sh &` 起进程并返回 PID，`verify_fix` 之前用一个 `build.wait` 能力轮询产物出现（`build/*.bin`）。这样超时不再卡在单次 subprocess 上，也符合「执行后挂起即可」的操作习惯。这个改造量比较大，建议 V2 单独排期。
3. 短期折中：`timeout_sec` 调大 + 把 `max_attempts` 保持 1（避免重复编译堆叠）。

---

## 6. 实施顺序建议（V2）

按「先能跑通、再谈优化」排序：

| 阶段 | 内容 | 依赖 | 预计改动面 |
| --- | --- | --- | --- |
| V2-0 | 分支名已由 `_branch_safe` 拦住 `/`（`ISSUE-GIT-BRANCH-1`）；`build` 节点 `timeout_sec: 21600`、能力默认 `DEFAULT_TIMEOUT_SEC = 21600`；`extra` 的 description 改成「平台不读取此字段，仅原样存进输入快照供外部参考」 | 无 | **已完成** |
| V2-1 | `git.prepare_workspace` 加 `mode: worktree / inplace / auto`，auto 判据是目录来源而非目录名 | V2-0 | **已完成**（`git.py` 的 `_inplace`） |
| V2-2 | 输入契约加 `arch`（可选，`x86/x86h/arm/mips`）；`repo` 语义收窄 + 与 `arch` 的弱一致性校验（只警告） | 无 | **已完成** |
| V2-3 | 「编译目录」纳入设备锁 `build-dir:{arch}:{path}`，抢不到直接 `DEVICE_BUSY` | V2-2 | **已完成**（`engine.py` 的 `_resource_lock_id`） |
| V2-4 | 一次真实 x86h 编译接入 `build.run`，验证 ssh 分支 + 远端 `compgen -G` + 远端 `sha256sum` | V2-1 V2-3 | **未跑**（纯验证，无代码改动） |
| V2-5 | 提交式编译（`build.start` + `build.wait`），彻底摆脱单次 subprocess 超时，也让「同架构排队」变得可行 | V2-4 | **未做**（新能力 + YAML 节点拆分） |

> `topo` 字段（devices 列表 + version）未随 V2-2 落地：本轮只做了 `arch`。原因见
> `ISSUE-TOPO-ACCESS-1`——拓扑库的读取路径还没定，先加字段等于给一个没人消费的契约。

**全程不做的事**：不改 pica8 的任何构建脚本（`build.sh` / `run.sh` / `build_frr.sh` / `build_gnmi.sh` / `os-dev/Makefile` / `build-xorplus`），不执行 `git clean -dfx`。所有问题都在平台侧解决。

其中 V2-4 就是当前 P0-1 的验收，建议**即使 V2 其他项都没做，也先把 V2-0 的两处小改 + V2-4 的验证做完**——否则真实链路永远没有证据。

---

## 7. 决策记录（用户 2026-11-25 已拍板）

| # | 问题 | 用户决定 | 本方案落点 |
| --- | --- | --- | --- |
| 1 | `arch` 与 `repo` 的绑定关系 | **两者都给。** 平台只校验一致，不替调用方拼路径；以后再做「按 arch 自动推断」这类便利功能 | §3.2 决定 A、§4.3 方案 A 第 1 条 |
| 2 | 同一架构的并发 | **「一般情况下不会让你同时解决多个 bug」** ⇒ 不做排队调度；但仍保留一把锁做防御（抢不到立刻 `DEVICE_BUSY` 交人工），避免误操作把正在跑的 3-4 小时编译搞坏 | §4.4 |
| 3 | `topo` 的粒度 | **第一版只做 `devices` 列表**；后续仍要结构化到端口↔链路，**且 topo 会变**，故 schema 留 `version` 字段、每次 run 存快照 | §3.2 决定 C |
| 4 | 是否改 pica8 构建脚本（方案 B） | **不允许。** 「pica8 代码中只改业务代码，不允许为了解决目前问题而更改其他非业务代码」⇒ 方案 B 永久排除，长期路线固定为「一架构一目录 + 平台侧隔离」 | §4.3 方案 B 排除理由、§5.2 修法限定平台侧 |
| 5 | `extra` 去留 | **「都可以」** ⇒ 由方案定：保留 + description 改大白话「平台不读取此字段，仅原样存进快照供外部参考」 | §3.5 |

### 7.1 仍待确认（V2 实施前）

1. **V2-0 的两处小改谁来批**：`bugfix/capabilities/git.py:208` 分支名（冻结层）与 `definitions/bug_fix.yaml:157` 超时值（lead 拥有）。这两处不改，真实编译永远跑不通。
2. **`build_host` 是否需要**：如果编译机固定是 `192.0.2.16` 一台，可以先不加这个字段，继续用 YAML 里写死的 `code_linux.host`；等多编译机成为现实再加。
3. **topo 快照存哪里**：`intake.normalize` 已经产出 `bug_input_normalized.json` 证据，topo 进 schema 后自动有快照。但如果 topo 在 run 中途变更（人工改配置），是否要额外记录一次？

---

## 附录：本文档用到的实测命令与输出

```text
# build/ 各子目录体积（4.2G sdk 最贵）
du -sh build/*  →  sdk 4.2G / linux 1.9G / frr 529M / gnmi 457M / gnmi-frr 448M / x86 136M / pcre2 15M

# 哪些目录跨架构共享（不按 ARCH 分）
build/frr/isisd/isisd.o 等 852 个 .o/.lo  → git check-ignore 全部 IGNORED_WILL_BE_DELETED
build_gnmi.sh:61  PKG_DIR=$SRC_DIR/build/$PKG      （无 ARCH）
build_frr.sh:44   ROOTFS=$SRC_DIR/build/$ARCH/rootfs（只有 rootfs 带 ARCH）

# 三份代码现状
x86   HEAD=0123456789  build=（空）  artifacts=（空）
x86h  HEAD=0123456789  build=7.6G    artifacts=78M
arm   HEAD=0123456789  build=（空）  artifacts=（空）

# worktree 不带缓存
git worktree add -f /tmp/wt_probe HEAD  →  worktree 里有 build/ 吗: NO
( cd /tmp/wt3/linux; git rev-parse --git-dir )  →  .../pica8/.git/worktrees/wt3   rc=0

# 分支名破坏镜像路径
branch=main                     → PICOS-9.8.7-main-0123456789-x86h.bin
branch=bugfix/run_1a2b3c4d5e6f  → PicOS-9.8.7-bugfix/run_1a2b3c4d5e6f-0123456789-x86h.bin

# 容器内编译环境
gcc (Debian 12.2.0-14) 12.2.0 / GNU Make 4.3 / NO_DOCKER
```
