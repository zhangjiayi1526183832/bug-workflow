---
name: picos-build-params
description: >
  给定 PicOS/pica8 交换机型号，查出执行 pica8/run.sh 与 pica8/build.sh 时要传的参数。
  输入可以是市场型号（S5870-48T6S、S6860-24CD8D、Z9100-ON）、硬件短名（AS4630-54PE、
  as7326_56x、n9550）、平台名（x86、x86h、x86DCN、x86EC1、as4610、s3410、mips）或
  架构名（arm、armv、x86v），输出 run.sh 参数、build.sh 参数、docker 镜像、
  以及派生的 ARCH / PRODUCT / CROSS_COMPILE / 内核分支 / 产物名。
  触发关键词：编译、编译参数、怎么编、build.sh、run.sh、run.sh 传什么、build.sh 传什么、
  镜像用哪个、docker 镜像、build_command、NOT supported model、supported builds、
  PLATFORM、PF_TYPE、PRODUCT、x86h、x86EC1、x86DCN、as4610、s3410、s3270、s5810、s5860、
  s5580-48s、n3048、mips、armv、x86v、交叉编译工具链。
  只要用户提到"某个交换机型号要编译/要传什么参数"，或需要给 bug 修复工作流
  （bug-workflow）的 build 节点填 build_command，就应该使用此 skill。
---

# PicOS 编译参数查询

**职责单一**：输入一个交换机型号或平台名，输出 `run.sh` / `build.sh` 各自该传什么，
以及这两个参数在仓库里会派生出的编译变量。本 skill 不解释业务逻辑、不指导改代码。

---

## 核心原则

1. **以脚本为准，不以文档为准。** 飞书文档《Docker容器与Picos编译流程》和仓库里的
   `pica8/build.md`（标注 To be updated）、`pica8/make-image` 的 supported 数组都已过时
   （仍写着 `arm64`、`s5470`、`aarch64`）。现行真值只有两个文件：
   `pica8/run.sh`（镜像分派）和 `pica8/build.sh`（平台分派）。
2. **一个字符串同时决定两件事。** `run.sh` 的参数和 `build.sh` 的参数是**同一个平台名**。
   run.sh 只看前缀挑镜像、**不校验合法性**；build.sh 用 `case` 精确匹配、非法值直接报错。
   所以"该传什么"只有一个答案，区别只是 run.sh 会默默接受错值。
3. **build.sh 不认识市场型号。** 传 `S5870-48T6S` 必失败。市场型号要先经
   `oem/*/etc/rc.sh` / `machine_common*.conf` 落成硬件短名（`as4625`、`as4630`…），
   再落成平台名（`x86h`）。见 `references/model-to-platform.md`。
4. **平台名同时决定 ARCH、交叉工具链、内核分支、CLI 模板和产物名。** 平台传错不一定立刻
   报错，常见表现是"编到后段才失败"或"能编出来但装不上/CLI 模板不对"。派生关系见
   `references/platform-matrix.md`。
5. **必须在容器里编。** `build.sh:339` 有 `which docker && error "NOT working in a container"`，
   宿主机上直接跑会被拦。正确顺序永远是先 `run.sh` 进容器、再在容器里 `build.sh`。

---

## 最快路径

用户给了型号，按下面三步走，不要展开成教程：

**第 1 步 — 归一化型号。** 去掉品牌前后缀，统一成硬件短名：

| 用户可能说 | 真实硬件名 | 平台 | 依据 |
|---|---|---|---|
| `S5870-48T6S`、`S5870-48T6S-U` | `AS4625-54T` / `AS4625-54P` | `x86h` | `pica8/oem/fs/etc/rc.sh` 的 case |
| `N8550-24CD8D` | `LS9855-24B8D` | `x86h` | 同上 |
| `S6860-24CD8D`、`S5890-32C` | 无单独 AS 短名（FS 专有型号） | `x86h` | `sh os-dev/get_allowed_models.sh x86h os-dev` 输出 |
| `AS4630-54PE`、`as4630_54pe` | `as4630` | `x86h` | `machine_common_h.conf` |
| `N9550-64D` | `n9550` | `x86h` | 同上 |
| `z9100`、`Z9100-ON` | `z9100` | `x86` | `machine_common.conf` |

判断 x86 还是 x86h 的**权威依据**是 `sh os-dev/get_allowed_models.sh <x86|x86h> os-dev`
的实际输出（两套白名单互不重叠：x86 20 项、x86h 77 项）。完整快照见
`references/model-to-platform.md`，原始输出存于 `references/supported-models.raw.txt`。

`scripts/lookup_model.py` 内置了这张表，直接跑它比手查快：

```bash
python scripts/lookup_model.py S5870-48T6S          # Windows 用 python
python3 scripts/lookup_model.py as7326_56x --json   # Linux/远端用 python3
```

（`python3` 在 Windows 上会命中 Microsoft Store 的占位程序，直接报错；Windows 侧统一用 `python`。
脚本只依赖标准库，Python 3.6+ 均可。）

**第 2 步 — 出参数。** 由上一步得到平台名后：

```bash
./run.sh <PLATFORM>          # 进容器，例：./run.sh x86h
./build.sh <PLATFORM>        # 容器内执行，例：./build.sh x86h
```

需要 campus / DC 业务区分时（只对 x86 与 x86h 家族有意义）：

```bash
./build.sh x86EC1    # 或 x86hEC1 —— campus 模板
./build.sh x86DCN    # 或 x86hDCN —— DC 模板
```

`-EC1` = campus（`pica/etc/common_campus/templates`），`-DCN` = DC
（`pica/etc/common_dc/templates`），不带后缀 = 用默认模板集。见
`references/platform-matrix.md` 的 PRODUCT 一节。

**第 3 步 — 报派生值给用户。** 至少给这五项，缺一项用户后面就会踩坑：

- run.sh 参数 → 落到哪个 docker 镜像
- build.sh 参数 → `PLATFORM` / `PF_TYPE` / `IMAGE` / `PRODUCT` / `ARCH`
- 交叉工具链前缀（`CROSS_COMPILE`）
- 内核分支（`LINUX_BRANCH`）
- 产物文件名（`PicOS-<RELEASE><PRODUCT>-<COMMIT>-<IMAGE>.bin`）

---

## 合法参数全集

`build.sh` 精确接受的 **16 个**值（`.gitlab-pipelines/build.yml` 的 job 名集合与这 16 个
逐一相同，CI 侧 `prepare-dynamic-build.sh` 是第二道校验）：

```
x86  x86DCN  x86EC1  x86h  x86hDCN  x86hEC1  x86v
armv  as4610  n3048  s5810  s5860  s3270  s3410  mips  s5580-48s
```

即 `supported builds` 报错文案列的那 16 个。**第 17 个 case 分支是 `armvl`**：它在 case
里有分支、但不在报错文案里、也不在 CI job 名里，属于内部用的 buildroot-lite 变体，
正常业务不要用。

**单参数（全量构建）时不在上表的值一定会失败**，包括历史上存在过的 `n3132`、`as4625`、
`s4000`、`s5470`、`arm64`、`aarch64`。报错原因和替代写法见 `references/troubleshooting.md`。

⚠️ 但**非全量形态（≥2 个参数）不会校验平台名**：`build.sh:298-299` 两条 `error` 都带
`[[ -n "${OPT_ALL-}" ]]` 前置条件，而 `OPT_ALL` 只在 `[[ "$#" -eq 1 ]]` 时置位。
所以 `./build.sh --driver n3132` 会静默继续，`KERNEL_TYPE`/`CROSS_COMPILE`/`LINUX_BRANCH`
全为空 —— 这是编错的常见来源，别用它检验平台名合法性。

---

## 常用组合速查

| 型号/家族 | run.sh | build.sh | 备注 |
|---|---|---|---|
| AG5648 / AG7648 / AG9032 / AS5712-54X / AS5812-54T/X / AS6812-32X / AS7312-54X / AS7712-32X / N22xx-ON / S4048-ON / S41xx-ON / Z9100-ON | `x86` | `x86` | 不带业务后缀 |
| 同一批 x86 型号的 campus / DC 版本 | `x86` | `x86EC1` / `x86DCN` | PRODUCT 换模板 |
| AS4625-54P/T、AS4630-54PE/NPE/TE、AS5835-54T/X、AS7326-56X、AS7726-32X、AS7816-64X、AS9716-32D、AS9726-32DB、AS9737-32DB、AS9817-32O/64O、N32xx-ON、N5580、N8510、N8550、N8560、N8560-64C、N8610、N9550、N9600-64OD、S52xx-ON、Z9264F-ON、以及 FS/OEM 品牌型号（S5870*、N5850*、S6860、S5890、T55xx…） | `x86h` | `x86h` | 绝大多数是 x86h 家族 |
| 同上家族的 campus / DC 版本 | `x86h` | `x86hEC1` / `x86hDCN` | |
| S6860 系列（EC1 x86h） | `x86h` | `x86hEC1` | `build.sh:279` 注释点名 S6860 |
| AS4610-30P/30T/54P/54T/54T-B | `as4610` | `as4610` | |
| N3024EP/ET-ON、N3048EP/ET-ON | `n3048` | `n3048` | build.sh 内部改写 PLATFORM=n3048、IMAGE=N3000 |
| N3132PX-ON | `n3048` | 无全量路径 | `n3048` 能编但白名单不含 N3132PX-ON；只能 `--driver n3132` 单编 |
| S3270-* | `s3270` | `s3270` | buildroot 镜像 |
| S3410-*、**S3100-\***、**S3910-\***、**S3410L-\***、**S3410C-\*** | `s3410` | `s3410` | 共用一份镜像，必须传 s3410；S3410L/S3410C 是运行时改名的市场名，仓库里没有同名目录 |
| S5810-* | `s5810` | `s5810` | |
| S5860-* | `s5860` | `s5860` | |
| S5580-48S | `s5580-48s` | `s5580-48s` | mips64 镜像，IMAGE=S5580-48S |
| N5860-48SC、mips 平台 | `mips` | `mips` | mips64 镜像 |
| 虚拟化 / 无硬件（qemu） | `armv` | `armv` | 生成 qcow2 用 |
| KVM 虚拟机 x86 | `x86v` | `x86v` | |

---

## 分步工作流

### 1. 判断用户给的是哪一层名字

三层，从外到内：**市场型号 → 硬件短名 → 平台名**。

- 长得像 `S5870-48T6S`、`N8550-24CD8D`、`S6860-24CD8D` 这种"字母+数字+短横线"的
  是市场型号，必须查表往下落。
- 长得像 `as4630`、`n9550`、`as7326_56x`（小写、下划线）的是硬件短名，
  往往可以直接用（如果它本身也是 os-dev 目录名）或映射到平台名。
- 长得像 `x86h`、`s3410`、`mips` 的是平台名，直接进第 2 步。

一次拿不准就用脚本：`python scripts/lookup_model.py <输入>`，它会一次吐出所有候选层。

### 2. 确定 build.sh 参数

查"合法参数全集"或 `references/platform-matrix.md`。要点：

- 型号属于 x86h 家族 → `x86h`；属于老 x86 家族 → `x86`。
- 型号是 s3100/s3910 → 传 `s3410`（脚本会明确报 `please build s3410!`）。
- 型号是 `S3410L-*` / `S3410C-*` → **一样传 `s3410`**。这类名字在 `pica/etc/` 下
  没有同名目录，也不在任何 `SUPPORTED_MODELS` 里，是运行时由
  `os-dev/rootfs-bb/etc/init.d/S05nos_init` 的 `rename_box_name()` 把底层 product_name
  改写出来的市场名（如 S3410L-48TF 的底层硬件是 `S3910-48TF-V2`）。映射表见
  `references/model-to-platform.md` 第五节第 4 条。
- 绝对不要自己拼一个新名字（如把 `n3132` 直接传进去）。单参数全量构建时 case 里没有
  就必失败；但**多参数形态不校验**（见上节 ⚠️），会静默编出错的产物。
- 例外：`N3132` 目前**没有可用的全量构建路径** —— `n3048` 能编但 bin 白名单里没有
  `N3132PX-ON`；要白名单对只能 `./build.sh --driver n3132` 单编 driver。详见
  `references/model-to-platform.md` 第四节末。

### 3. 确定 run.sh 参数

**直接用同一个平台名。** run.sh 的分派规则（`pica8/run.sh:4-12`，注意正则没有括号，
是 `^mips|s5580-48s` 这种写法）：

| 平台名匹配 | 拉取的镜像 |
|---|---|
| `mips`、任意含 `s5580-48s` | `picos-build:debian-bookworm-mips64` |
| 以 `arm` 开头、`as4610`、`n30*`、`n31*`、`s58*` | `picos-build:debian-bookworm-arm` |
| `s3..0`（s3 开头、第 5 位是 0：s3270/s3410/s3100/s3910） | `picos-buildroot-arm:v0` |
| 其他（含 x86 / x86h / x86v / 空） | `picos-build:debian-bookworm` |

注意 `^s58` 会让 `s5810`/`s5860` 走 arm 镜像，而 `s5580-48s` 因第一条先命中走 mips64。

### 4. 说明派生值

从 `references/platform-matrix.md` 抄对应行：`ARCH`、`CROSS_COMPILE`、`LINUX_BRANCH`、
`KERNEL_TYPE`/`KERNEL_DEFCONFIG`、`BUILD_LITE`、`IMAGE`、`PRODUCT`，以及
driver 阶段实际被编的 `BOX` 列表。

### 5. 给出可执行命令

一次给全，别让用户来回问：

```bash
# 宿主机，仓库根目录（pica8/ 的上一级或 pica8/ 内，视 run.sh 位置）
./run.sh x86h

# 进入容器后，工作目录与宿主机一致（run.sh 用 -v $BUILD:$BUILD 挂载）
./build.sh x86h
```

只编一个阶段时（调试用，不要用于出包）：

```bash
./build.sh --driver x86h        # 只重编 driver
./build.sh --kernel x86h        # 只重编内核（非 x86 会连带 KERNEL_IMAGE）
./build.sh --sdk x86h           # 只重编 SDK
./build.sh --target utils x86h  # 只跑某个 make 目标
./build.sh --asan x86h          # 全量 ASAN 构建，只支持 x86 / x86h
```

`--target` 的合法值是 `os-dev/Makefile` 的目标名：`PICOS_IMAGE`、`utils`、`KERNEL`、
`SDK`、`DRIVER`、`ROOTFS`、`PICOS_ONIE`、`debs`、`image`、`all`、`clean` 等。

---

## 与 bug 修复工作流（bug-workflow）对接

`bugfix/capabilities/build.py` 的设计约束是**命令必须来自 `bug_input.build_command`**，
能力层不硬编码 `make`/`cmake`（`bugfix/capabilities/build.py` 模块 docstring，
对应设计 §1.7）。所以本 skill 的产出就是那个字段的值：

```json
{
  "build_command": "./build.sh x86h",
  "build_artifact_globs": ["build/*.bin"]
}
```

（超时不用单独填：`definitions/bug_fix.yaml:216` 的 build 节点已固定
`timeout_sec: 3600`，命令在 `:220` 的 `command: "{{ inputs.build_command }}"`；
`build_artifact_globs` 的样例见 `examples/bug_input_22012.json:14`。
`build_command` 是 `schemas/bug_fix_input.json:74` 里的 `string` 字段，没有 enum 约束，
写错平台名不会被 schema 挡下 —— 只能靠本 skill 保证。）

填法规则：

- 只填 `build.sh` 的那一行，**不要**把 `run.sh` 拼进 `build_command`。
  run.sh 是交互式的（`docker exec -it ... su - $USER`，最后 `docker attach`），
  不适合作非交互命令；而且它每跑一次就新建一个容器且不带 `--rm`。
- 编译节点**必须已经在一个容器里**，否则 `build.sh:339` 的
  `which docker && error "NOT working in a container"` 会拦住。工作流的执行层
  （`bugfix/capabilities/_exec.py`）只是把命令字符串交给本地 bash 或 ssh 到目标机，
  **不会自己进容器**，所以要显式 `docker exec` 进去。按可靠性排序：
  - **复用已有容器（推荐，与仓库 skill `docker-last-arch-make` 同款）**：
    ```bash
    C=$(scripts/find_container.sh <repo>)          # 必须是挂载了 <repo> 的那个
    docker start "$C" 2>/dev/null || true
    docker exec -u "$USER" -w <repo>/pica8 "$C" bash -lc './build.sh x86h'
    ```
    ⚠️ **不要只取 `~/.container.run` 的最后一行**。那一行只代表「最后一次 `run.sh` 建的
    容器」，挂的是那次 `run.sh` 所在目录，不一定是你现在要编的仓库。实测踩过：
    取到最后一行拿到的是挂 `.../code/arm/pica8` 的容器，`docker exec -w <x86h 仓库>`
    直接报
    `OCI runtime exec failed: chdir to cwd (...) set in config.json failed: no such file or directory`。
    `scripts/find_container.sh <repo>` 按 `docker inspect` 的 Mounts 校验 `Destination ==
    <repo>`，并对 `~/.container.run` / `~/.docker.run` 与 `docker ps -a` 两路候选去重；
    `--image` 直接打印该容器的镜像名，可用来核对架构。仓库自带的
    `docker-last-arch-make/scripts/docker_last_arch_make.sh` 是同款逻辑，正式验证优先用它。
    **没有命中就说明该仓库还没建过容器**，先在仓库里跑一次 `./run.sh <PLATFORM>`。
  - **镜像必须与平台匹配。** 容器是用某次 `run.sh` 的镜像建的，里面只有那套工具链；
    拿 `picos-buildroot-arm:v0` 的容器去 `./build.sh x86h` 会缺工具链。
    用 `scripts/find_container.sh <repo> --image` 拿到镜像，和本 skill 的 run.sh
    分派表对照，不一致就重开容器。
  - **一次性容器（不依赖已有容器，每次全量重编，镜像要本地已有）**：
    ```bash
    docker run --rm --privileged=true -v <repo>:<repo> -w <repo>/pica8 \
      picos-build:debian-bookworm ./build.sh x86h
    ```
    镜像名按本 skill 的 run.sh 分派表选（见「第 3 步」/ `lookup_model.py`）。
    注意这条路会丢掉 `run.sh` 建的用户、`docker_files/` 和 `~/.ssh`，
    需要 git/ssh 拉子模块时可能失败。
- 平台名必须来自本 skill 的查表结果，不要从 bug 标题里猜。`build.sh:334` 的
  `NOT supported model` 和 `:339` 的 `NOT working in a container` 是最常见的两类失败。
- 产物路径由 `build.sh:483` 决定：
  `build/PicOS-<RELEASE><PRODUCT>-<COMMIT>-<IMAGE>.bin`，`RELEASE` 来自当前分支名
  （`build.sh:126-130`），`COMMIT` 是 `git rev-parse --short=10 HEAD`。
  要给产物做 sha256 校验就在这个路径取。
- ⚠️ **超时不够用。** `definitions/bug_fix.yaml:216` 的 `timeout_sec: 3600` 对全量
  `build.sh` 是**不足的** —— `dsh-bundle/README.md:39` 明确写「`build` 节点跑真实构建
  是 3~4 小时」。所以全量编译要么把 `build_command` 换成快速验证命令（见下一条），
  要么先用 `bugfix_pause_run` 停在 build 前、人工在容器里编。
  超时可用 `BUGFIX_BUILD_TIMEOUT_SEC` 覆盖（`bugfix/capabilities/build.py:77`，
  默认取 `DEFAULT_TIMEOUT_SEC = 3600`），但节点层 `timeout_sec` 也要一起改才生效。
  只跑 `--driver` / `--kernel` / `--sdk` 时通常几分钟到几十分钟，一小时内可完成。
- 同一份代码目录只有一个 `build/`（`BUILD_DIR=$(dirname $(realpath $0))/build`），
  切架构必须换代码目录，否则前面架构的中间产物会被复用。bug-workflow 里对应
  `/srv/build/code/{x86,x86h,arm}/pica8` 这种按 arch 隔离的布局。
- **worktree 不用单独建容器。** `git.prepare_workspace` 把隔离工作区建在
  `<repo>/.worktrees/<wt_name>`（`bugfix/capabilities/git.py:233`），它在容器挂载点
  之内，所以按仓库根找容器即可；`scripts/find_container.sh <worktree 路径>` 也认
  「repo 在挂载点之内」这种情况，两种传法都能命中。此时 `BUILD_DIR` 是这个 worktree
  下的 `build/`，产物就落在 worktree 里，与 `build_artifact_globs` 的相对路径一致。

改完代码只做"能不能编过"的验证时，用仓库自带的
`pica8/.agents/skills/docker-last-arch-make`（跑 `make -C os-dev DRIVER`），
不要为此跑全量 `build.sh`。

---

## 参考资源

| 文件 | 内容 |
|---|---|
| `references/platform-matrix.md` | 16 个合法参数 + `armvl` 逐行的派生变量、driver BOX 列表、PRODUCT 语义 |
| `references/model-to-platform.md` | 市场型号 / 硬件短名 / OEM 品牌名 → 平台名的完整映射与出处 |
| `references/supported-models.raw.txt` | 两套 `SUPPORTED_MODELS` 白名单的原始输出（x86 20 项 / x86h 77 项） |
| `references/troubleshooting.md` | 各条报错原文 → 原因 → 正确处理；易踩的坑清单 |
| `scripts/lookup_model.py` | 离线查表脚本，`--json` 输出可直接喂给 bug-workflow |
| `scripts/find_container.sh` | 按仓库路径找出真正挂载它的 picos-build 容器（`--image` 看镜像） |

---

## 输出模板

回答用户时用这个结构，简洁且证据齐全：

```
型号：AS4630-54PE（FS 品牌名 S5870-48T6BC-U）
平台：x86h
run.sh：./run.sh x86h   → picos-build:debian-bookworm
build.sh：./build.sh x86h
  派生：ARCH=x86  PF_TYPE=x86h  IMAGE=x86h  PRODUCT=(默认模板)
       CROSS_COMPILE=(空，x86 用宿主工具链)  LINUX_BRANCH=5.10.y-picos-main
  产物：build/PicOS-9.8.7-main-<COMMIT>-x86h.bin
依据：build.sh:267-271（x86h 分支）、run.sh:4-12（镜像分派）、
     oem/fs/etc/rc.sh:68-69（AS4630*54PE*→S5870-48T6BC-U）
```
