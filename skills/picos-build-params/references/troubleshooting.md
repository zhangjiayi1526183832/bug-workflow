# 报错与坑

每条都是实测或脚本原文，附来源行号。对不上时先看脚本，本文件可能落后。

---

## 一、build.sh 报错

### `NOT supported model: <X>`

来源：`build.sh:334`

```bash
[[ $PLATFORM =~ x86 ]] || [[ $PLATFORM =~ mips ]] || [[ -d os-dev/$PLATFORM ]] \
  || error "NOT supported model: $PLATFORM"
```

两条通路：`x86*` / `mips*` 直接放行（子串匹配），其余必须 `os-dev/<X>` 是真实目录。

**所以这个报错有两种含义**：

1. 传的是市场型号（`S5870-48T6S`）→ 归一化成硬件短名，再落平台名。
2. 传的是存在 `os-dev/` 目录但 case 无分支的名字（`n3132`、`as4625`、`s4000`、
   `ag5648`…）→ 过了这道校验，但会在下一步掉进 `case *)` 报另一条错。

**注意 `=~ x86` 是子串匹配**，不是前缀。`x86h`、`x86v`、任何含 `x86` 的字符串都放行。

### `supported builds:\n\tarmv mips s5580-48s as4610 n3048 n3132 s3270 s3410 s5810 s5860 x86 x86DCN x86EC1 x86h x86hDCN x86v`

来源：`build.sh:299`

只在 `OPT_ALL`（单参数全量构建）时触发。清单与 `case` 分支的差异：

- 列了 `n3132` —— **但 case 里没有这个分支**（见下条）。
- 没列 `armvl` —— 但 case 里有。
- 没列 `x86v` 之外……实际 `x86v` 有列。

**关键：`build.sh:65` 的 `[[ "$#" -eq 1 ]] && OPT_ALL=1`，两条 `error`（`:298` 与
`:299`）都带 `[[ -n "${OPT_ALL-}" ]]` 前置条件。** 所以：

- `./build.sh n3132`（1 个参数）→ 报这条错。
- `./build.sh --driver n3132`（2 个参数）→ **不报错，静默继续**，PLATFORM 保留
  `n3132` 但 `KERNEL_TYPE`/`CROSS_COMPILE`/`LINUX_BRANCH` 全空。
- `./build.sh --target utils n3132` 同理静默通过。

**对策**：把文案当"大致范围"，真值看 `references/platform-matrix.md` 的表或直接读
`build.sh:142-301` 的 case。多参数形态没有平台校验，别拿它来"验证平台名是否合法"。

### `One image for all(s3910/s3410/s3100), please build s3410!`

来源：`build.sh:298`

传了 `s3100` 或 `s3910`。改成 `s3410` —— 一份镜像覆盖三个家族，driver 阶段会自动
依次编 s3910 → s3100 → s3410。

### `NOT working in a container, please check.`

来源：`build.sh:339`

```bash
which docker && error "NOT working in a container, please check."
```

反了 —— 意思是"检测到 docker 命令，说明你在宿主机上"，必须在容器内执行。
正确顺序：宿主机 `./run.sh <PLATFORM>` 进容器，然后在容器里 `./build.sh <PLATFORM>`。

### `--asan is only supported for x86 and x86h platforms`

来源：`build.sh:115-117`

`--asan` 只支持 `x86` 和 `x86h` 两个值（以及其变体）。用在 arm/mips 上直接拒。
`--asan` 单独出现（不带 `--kernel`/`--sdk`/`--driver`/`--target`）时 `OPT_ALL=1`，
即全量 ASAN 构建（`build.sh:111-113`）。

### getopt 拒绝 `--openflow` / `--ovs` / `--sdk-lib`

`build.sh:46-62` 的 usage 里写了这三个选项，但 `build.sh:72` 的 getopt 长选项列表
只有 `kernel, kernel_clean, driver, driver_clean, sdk, sdk_clean, target:, asan, help`。
**这三个是遗留文案，传了会 getopt 报错。** 需要指定路径就改脚本或改环境变量，
不要指望命令行。

### 参数个数超限

`build.sh:64`：`[[ "$#" -eq 0 || "$#" -gt 3 || "$@" = "-h" || "$*" = "--help" ]] && usage`。
**最多 3 个参数**，且 `[[ "$#" -eq 1 ]] && OPT_ALL=1`（单参数=全量）。
所以 `./build.sh --driver x86h` 是 2 个参数，走非全量分支；`./build.sh x86h` 是
1 个参数，全量。

---

## 二、run.sh 相关

### 传了非法平台名却"成功"起容器

run.sh **不校验参数**，只按前缀挑镜像（`run.sh:4-12`）。传 `as4625` 或任何不认识的名字
都会安静地用默认镜像 `picos-build:debian-bookworm` 起容器，然后在容器里
`./build.sh as4625` 才失败。**先确认 build.sh 参数合法，再 run.sh。**

### 空参数

`./run.sh` 不带参数 → `$1` 为空 → 三个 `=~` 都不匹配 → 走 else →
`picos-build:debian-bookworm`。能起容器，但里面的工具链只够编 x86。

### 容器堆积

`run.sh:38` 的 `docker container run` **没有 `--rm`**，退出交互后容器只停止不删除。
名字格式是 `$USER-$(date +%F-%H-%M-%s)`。反复执行会越堆越多（飞书文档也提过这点）。

清理：

```bash
docker ps -a --filter "name=$USER-" --format '{{.Names}}'
docker rm -f <name>       # 或批量：docker ps -aq --filter "name=$USER-" | xargs -r docker rm -f
```

### `docker exec` 报 `chdir to cwd (...) set in config.json failed`

原文：

```
OCI runtime exec failed: exec failed: unable to start container process:
chdir to cwd ("/home/builder/repos/your-repo") set in config.json failed:
no such file or directory: unknown
```

**原因不是路径写错，是容器选错。** 容器里只挂载了建它那次 `run.sh` 所在的那个目录
（`run.sh:38` 的 `-v $BUILD:$BUILD`），`~/.container.run` 的**最后一行只代表最后一次
`run.sh`**，不一定是你要编的仓库。实测：最后一行是挂 `.../code/arm/pica8` 的容器，
拿它去 `-w .../code/x86h/pica8` 就会报上面这条。

正确做法是按挂载点选容器：

```bash
scripts/find_container.sh <repo>            # 打印容器名，找不到则退出码 1
scripts/find_container.sh <repo> --image    # 打印镜像名，用来核对架构
docker exec -u "$USER" -w <repo>/pica8 "$C" bash -lc './build.sh x86h'
```

找不到命中说明该仓库还没建过容器 —— 先在仓库里跑一次 `./run.sh <PLATFORM>`。
另外注意镜像要和平台匹配：`picos-buildroot-arm:v0` 的容器里没有 x86 工具链。

### 镜像拉取慢
`run.sh:15` 每次 `./docker_registry.sh pull $IMAGE`，注释写明 "may take few minutes"。
`docker_registry.sh` 里有 flock 防并发，但**内含明文 registry 凭据**——不要把它复制到
报告、文档或其他仓库。

### 同一代码目录不能并行编两个架构

根因不是 docker，是 `build.sh:28` 的
`BUILD_DIR=$(dirname "$(realpath "$BUILDER")")/build`——固定单一 `build/`，
`build.sh:331` 的 `ROOTFS_BUILD=${BUILD_DIR}/${ARCH:-}/rootfs` 会互相覆盖。
要并行就 `cp -a` 整个代码目录（并把 `.git` 带上，`build.sh:126/327` 依赖 git 取 RELEASE/COMMIT）。

### `artifacts/` 被清空

`build.sh:341-343` 每次都 `rm -rf ${SRC_DIR}/artifacts` 再重建。多人共用一个代码目录时，
别人的 build log 会被删掉。

---

## 三、编译成功但结果不对

### 能编过，装不上 / `SUPPORTED_MODELS` 不含该型号

bin header 的型号白名单来自 `os-dev/Makefile:113`：

```make
ALLOWED_MODELS:=$(shell sh ${TOP_DIR}/get_allowed_models.sh ${PF_TYPE} ${TOP_DIR})
```

`get_allowed_models.sh` 只认 `x86` 和 `x86h`（以及非 x86 的平台目录）：
传 `x86EC1` / `x86hEC1` / `x86DCN` / `x86hDCN` 会得到**空**白名单。
因为 `build.sh:303-320` 的 OEM_TYPE 二次分派已经把 `PF_TYPE` 归一成 `x86`/`x86h`，
所以正常路径没问题；**自己手改 `PF_TYPE` 或直接调 `make` 时要记住这一点**。

### 能编过，CLI 命令集不对

`PRODUCT` 选错。`-EC1` → campus 模板（`common_campus/templates/xorpsh.cmds`，808 行），
`-DCN` → DC 模板（`common_dc/templates/xorpsh.cmds`，765 行），空 → 默认。
见 `references/platform-matrix.md` 第三节。

### 能编过，`VENDOR_MACHINE` 不对

`os-dev/Makefile:422` 把 `${PLATFORM}` 写进 `etc/picos/branding` 的 `VENDOR_MACHINE=`。
平台名 = 设备认为自己是哪个型号族。写错会影响升级包的匹配。

### 内核 checkout 失败

`build.sh:401-406` 按 `ARCH` / `PF_TYPE` 选 `LINUX_BRANCH`，然后
`git remote set-branches origin $LINUX_BRANCH && git fetch --depth 1`。分支名不存在
或网络不通都会在 KERNEL 阶段失败。分支对照表见 `references/platform-matrix.md` 第四节。

---

## 四、不要信这三处

| 位置 | 问题 |
|---|---|
| 飞书文档《Docker容器与Picos编译流程》 | 镜像名是 `picos-build-all:debian-bullseye` / `debian-bullseye-arm`，现行是 `debian-bookworm*`；写了 `./run.sh arm64` 和 `./build.sh s5470`，现行脚本里都没有（`git log -S` 查不到） |
| `pica8/build.md` | 开头标注 "To be updated"（2024-03-06），只列 as4610/as4625/s5810/s5860/x86 五个型号 |
| `pica8/make-image` 第 48-57 行的 `supported` 数组 | 还含 `aarch64`、`arm64`、`s5470`，与 `build.sh` 不一致 |

真值只有两个文件：`pica8/run.sh` 和 `pica8/build.sh`。

---

## 五、快速自检清单

在给用户答案前过一遍：

- [ ] 平台名在 16 个合法值里（或 `armvl` 这个内部变体）
- [ ] 如果用户给的是市场型号，已确认它属于 x86 还是 x86h 家族
- [ ] if 是 S3100/S3910，已改成 `s3410`
- [ ] if 是 N3132，已说明「`n3048` 能编但白名单不含 N3132PX-ON，只能 `--driver n3132` 单编 driver」
- [ ] 说明了 PRODUCT（campus/DC/默认）—— 用户没提就别猜，但要点出这个开关存在
- [ ] 说明了必须先 `run.sh` 进容器
- [ ] 给 `build_command` 时只填 build.sh 那一行，不含 run.sh
- [ ] 若要复用容器，用 `scripts/find_container.sh <repo>` 按挂载点选，别取 `~/.container.run` 最后一行
- [ ] 没把 `docker_registry.sh` 的凭据写进回答
