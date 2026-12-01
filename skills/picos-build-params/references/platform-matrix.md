# 平台参数矩阵（build.sh / run.sh 派生值）

来源：`pica8/build.sh` commit `04385b26`（main 分支，2026-08-26）、`pica8/run.sh`。
所有行号对应该 commit。**改动脚本后本文件会失真，以脚本为准。**

## 术语（build.sh:132-140 注释原文）

```
# PLATFORM: such as x86 for all x86 models, as4610 for all as4610 series
# PF_TYPE:  models sharing same PLATFORM, such as x86h/x86v/x86DCN/x86EC1
# IMAGE:    image naming, such as S3410 for s3410, s39xx, N3000 for all n3024, n3048, etc.
# BOX:      models of same ARCH/PLATFORM, such as HW of x86 models
# PRODUCT:  build variants
```

初始值（build.sh:138-140）：`PF_TYPE=$PLATFORM`、`IMAGE=$PF_TYPE`、`PRODUCT=`（空）。

---

## 一、主分派表（case $PF_TYPE，build.sh:142-301）

`ARCH` / `CROSS_COMPILE` 是导出给 `os-dev/Makefile` 的核心变量；`PRODUCT` 决定 CLI 模板；
`BUILD_LITE=1` 表示用 buildroot 精简根文件系统（`/opt/rootfs.tar`）。

| build.sh 参数 | 行号 | ARCH | PRODUCT | IMAGE | CROSS_COMPILE | 其他 |
|---|---|---|---|---|---|---|
| `as4610` | 143 | arm | — | as4610 | `arm-linux-gnueabi-` | |
| `armv` | 147 | arm | — | armv | `arm-linux-gnueabi-` | KERNEL_TYPE=armv, defconfig=`qemu_virt_defconfig`, ITS=`uImage-arm-virt.its`, IMAGE_TYPE=arm_flash_gzip, MKSQUASHFS=1 |
| `armvl` | 157 | arm | — | armvl | `arm-buildroot-linux-gnueabi-` | 同 armv + **BUILD_LITE=1** |
| `n30*`（→ n3048） | 168 | arm | — | **N3000** | `arm-linux-gnueabi-` | **PLATFORM 被改写为 n3048**，KERNEL_TYPE=arm, IMAGE_TYPE=arm_flash, MKSQUASHFS=1 |
| `s3270` | 177 | arm | **-EC2** | S3270 | `arm-buildroot-linux-gnueabi-` | KERNEL_TYPE=arm_hr3, defconfig=`iproc_hr3_s3270_defconfig`, ITS=`uImage-arm-hr3-s3270.its`, arm_flash, MKSQUASHFS=1, BUILD_LITE=1 |
| `s3410` | 189 | arm | **-EC2** | S3410 | `arm-buildroot-linux-gnueabi-` | KERNEL_TYPE=arm_hr2, defconfig=`iproc_hr2_defconfig`, ITS=`uImage-arm-hr2.its`, arm_flash, MKSQUASHFS=1, BUILD_LITE=1 |
| `s5810` | 201 | arm | **-EC1** | S5810 | `arm-linux-gnueabi-` | KERNEL_TYPE=arm_gh2, defconfig=`iproc_helix4_s5810_defconfig`, ITS=`uImage-arm-hl4-s5810.its`, arm_flash_gzip, MKSQUASHFS=1 |
| `s5580-48s` | 213 | mips | **-EC1** | **S5580-48S** | `mips64-linux-gnuabi64-` | KERNEL_TYPE=mips, defconfig=`s5580_48s_defconfig`, ITS=`uImage-mips-s5580-48s.its`, ROOTFS_TYPE=debian12, ROOTFS_ARCH=mips64, IMAGE_TYPE=mips, BUILD_LITE=1 |
| `mips` | 226 | mips | — | **MIPS** | `mips64-linux-gnuabi64-` | KERNEL_TYPE=mips_dc, defconfig=`rg_cavium_octeon_defconfig`, ROOTFS_TYPE=debian12, ROOTFS_ARCH=mips64, IMAGE_TYPE=mips, BUILD_LITE=1 |
| `s5860` | 239 | arm | **-EC1** | S5860 | `arm-linux-gnueabi-` | KERNEL_TYPE=arm_gh2, defconfig=`iproc_gh2_defconfig`, ITS=`uImage-arm-gh2.its`, arm_flash_gzip, MKSQUASHFS=1 |
| `x86DCN` | 251 | x86 | **-DCN** | x86 | 空 | **PLATFORM 被改写为 x86**；注释「Now x86EC1/x86DCN is reusing default」/「TH2/TH3」 |
| `x86EC1` | 259 | x86 | **-EC1** | x86 | 空 | PLATFORM→x86；注释点名 TD3x3 / S5870 |
| `x86h` | 267 | x86 | — | x86h | 空 | PLATFORM→x86；注释「x86h, non DCN, such as AS4625」 |
| `x86hDCN` | 272 | x86 | **-DCN** | x86h | 空 | PLATFORM→x86；注释「most x86h belong to DCN now」 |
| `x86hEC1` | 279 | x86 | **-EC1** | x86h | 空 | PLATFORM→x86；注释「EC1 x86h, such as S6860 series」 |
| `x86` | 286 | x86 | — | x86 | 空 | |
| `x86v` | 291 | x86 | — | x86v | 空 | PLATFORM 保持 x86v |
| 其他 | 296 | — | — | — | — | 见下方报错 |

**IMAGE 大写化规则**：s3270/s3410/s5810/s5580-48s/mips/s5860 都执行
`IMAGE=$(echo $PLATFORM | tr '[:lower:]' '[:upper:]')`，所以 `s3410`→`S3410`。
x86 家族直接硬写（x86/x86h/x86v），n3048 硬写成 `N3000`。

### `*)` 分支的两条报错（build.sh:296-300）

```bash
*) # 注意：这里没有无条件 exit
  [[ -n "${OPT_ALL-}" ]] && [[ "$PLATFORM" == "s3910" || "$PLATFORM" == "s3100" ]] \
    && error "One image for all(s3910/s3410/s3100), please build s3410!\n"
  [[ -n "${OPT_ALL:-}" ]] && error "supported builds:\n\tarmv mips s5580-48s as4610 n3048 n3132 s3270 s3410 s5810 s5860 x86 x86DCN x86EC1 x86h x86hDCN x86v"
  ;;
```

两个细节：

1. 报错文案里列了 **`n3132`**，但 case 里**没有 n3132 分支** → 照文案传 `n3132` 会掉进
   `*)` 又被同一条文案拒绝（自相矛盾）。传 `n3048` 能编（走 `n30*` → PLATFORM=n3048、
   IMAGE=N3000），但 `ALLOWED_MODELS` 用 n3048 算出来只有 `N3024*/N3048*`，**bin header
   白名单不含 `N3132PX-ON`**。N3132 详见 `model-to-platform.md` 第四节末。
2. 文案里**没有 `armvl`**，但 case 有 armvl 分支 → armvl 可用，属于内部 buildroot-lite 变体。
3. **两条 `error` 都带 `[[ -n "${OPT_ALL-}" ]]` 前置条件**：`build.sh:65` 单参数才置
   `OPT_ALL=1`。所以 `./build.sh n3132`（1 个参数）必报错，而 `./build.sh --driver n3132`
   （2 个参数）**未知平台静默通过** —— PLATFORM 原样保留，但 `KERNEL_TYPE` /
   `KERNEL_DEFCONFIG` / `CROSS_COMPILE` / `LINUX_BRANCH` 等都没被赋值。**多参数形态
   是绕过「supported builds」校验的后门，也是静默编错的最大来源。**

---

## 二、OEM_TYPE 二次分派（build.sh:303-320）

```bash
OEM_TYPE=
case $PF_TYPE in
  x86h*)  OEM_TYPE=$PF_TYPE; PF_TYPE=x86h ;;
  x86v*)  OEM_TYPE=$PF_TYPE; PF_TYPE=x86v ;;
  x86*)   OEM_TYPE=$PF_TYPE; PF_TYPE=x86  ;;
  *)      OEM_TYPE=$PF_TYPE ;;
esac
```

含义：**`PLATFORM` 是给用户/CI 的参数名，`PF_TYPE` 才是内部真正用的类型**。
`x86hEC1` 传进来后 `OEM_TYPE=x86hEC1`、`PF_TYPE=x86h`。这一点很关键：

- `os-dev/Makefile:113` 的 `get_allowed_models.sh ${PF_TYPE}` 拿到的是 **x86h**，不是
  x86hEC1 → 型号白名单才不为空。（实测直接跑 `get_allowed_models.sh x86hEC1` 输出空。）
- `os-dev/Makefile:135` 的 `ifeq (x86h,${PF_TYPE})` → `--enable CONFIG_HSDK`。
- `os-dev/Makefile:458` 的 `ifeq (${PF_TYPE},x86h)` → 拷 `machine_common_h.conf`。

---

## 三、PRODUCT 与 CLI 模板

`PRODUCT` 只有三个值：`-EC1`、`-DCN`、`-EC2`、空。

`os-dev/Makefile:370-388`：

```make
ifeq (${PRODUCT},-EC1)
	cp -f ${TOP_DIR}/../pica/etc/common_campus/templates/*  ${RAM_DISK}/pica/etc/common/templates/
ifeq (x86,${ARCH})
	rm -rf ${RAM_DISK}/pica/etc/as7326_56x/as7326_56x/*
	rm -rf ${RAM_DISK}/pica/etc/n8560/N8560-32C/*
	cp -a ${TOP_DIR}/../pica/etc/x86/as7326_56x/as7326_campus/* ${RAM_DISK}/pica/etc/as7326_56x/as7326_56x/
	cp -a ${TOP_DIR}/../pica/etc/x86/n8560/N8560_campus/* ${RAM_DISK}/pica/etc/n8560/N8560-32C/
endif
endif
ifeq (${PRODUCT},-DCN)
	... common_dc/templates + as7326_dc + N8560_dc ...
endif
```

| PRODUCT | CLI 模板来源 | 语义 |
|---|---|---|
| `-EC1` | `pica/etc/common_campus/templates/` | campus（园区） |
| `-DCN` | `pica/etc/common_dc/templates/` | DC（数据中心） |
| `-EC2` | 无特殊处理 | s3270/s3410 用的老分类，模板走默认 |
| 空 | 默认模板集 | x86/x86h/x86v/armv/as4610/n3048/s5810/s5860/mips |

**选错 PRODUCT 不会编译失败，只会装错 CLI 模板。** 这是本表最容易被忽略的一列。
`pica/etc/common_campus/templates/xorpsh.cmds` 808 行、`common_dc/templates/xorpsh.cmds`
765 行，两套命令集不同。

另外 x86 架构下 PRODUCT 还会额外覆盖两个型号目录的内容（`as7326_campus` vs `as7326_dc`、
`N8560_campus` vs `N8560_dc`）；`diff -r` 实测差异主要是 `pica_default.boot` 里的带内管理口
（`inband-mgmt` 的 l3-interface/vlan-interface）、`web { http {} https {} }` 段。

---

## 四、内核分支（build.sh:401-406）

| 条件 | LINUX_BRANCH |
|---|---|
| 默认 | `5.10.y-picos-main` |
| `ARCH != x86` | `4.19.y-picos-main` |
| `PF_TYPE` 是 `armv` 或 `armvl` | `4.19.y-armv-main` |
| `PF_TYPE` 是 `x86v` | `5.10.y-x86v-main` |
| `PF_TYPE` 是 `mips` | `linux-5.4.y-mips-dc` |
| `PF_TYPE` 是 `s5580-48s` | `linux-5.4.y-mips-cc` |

执行方式是 `cd linux && git remote set-branches origin $LINUX_BRANCH && git fetch --depth 1 &&
git checkout ...`。分支名写错会在 KERNEL 阶段才失败。

---

## 五、driver 阶段实际编哪些 BOX（build.sh:432-466）

| PLATFORM | BOX 取值 | 说明 |
|---|---|---|
| `x86v` / `armv` / `armvl` | 单个 `$PF_TYPE` | |
| `x86` | 遍历 `os-dev/*/installer_conf/machine.conf` 中含 `GRUB` 且目录名 != `x86v` 的全部 | 35 个，见下 |
| `s3410` | `s3910` `s3100` `s3410` 依次 | 三个共用一份镜像 |
| `mips` | `n8560_64c_mips` `n8560_48bc_mips` `n5860_48sc_mips` | |
| 其他 | 单个 `$PLATFORM` | |

`x86` 平台 driver 循环命中的 35 个目录（远端实跑 `grep -q GRUB` + 有 `driver/Makefile`
+ 排除 `os-dev/x86v`）：
ag5648 ag7648 ag9032 as4625 as4630 as5712_54x as5812_54t as5812_54x as5835 as6812_32x
as7312_54x as7326_56x as7712_32x as7726_32x as7816_64x as9716_32d as9726_32db as9737_32db
as9817_32o as9817_64o n2200 n3200 n5580 n8510 n8550 n8560 n8560_64c n8610 n9550 n9600_64od
s4000 s4100 s5200 z9100 z9264。
（`os-dev/x86` 自己有 GRUB 但没有 `driver/Makefile`，跳过；`x86v` 被 `[ "$i" != "os-dev/x86v" ]` 显式排除。）

---

## 六、其他派生

| 变量/行为 | 位置 | 说明 |
|---|---|---|
| `BUILD_DIR` | build.sh:28 | `$(dirname $(realpath $0))/build`，**固定单一目录** |
| `ROOTFS_BUILD` | build.sh:331 | `${BUILD_DIR}/${ARCH:-}/rootfs` |
| `RELEASE` | build.sh:126-130 | 由分支名 `git rev-parse --abbrev-ref=strict HEAD` + `sed` 生成，如 `9.8.7-main`；`--asan` 追加 `-asan` |
| `COMMIT` | build.sh:327 | `git rev-parse --short=10 HEAD` |
| `COMMIT_DATE`/`BUILD_DATE` | build.sh:328-329 | |
| `HOST` | build.sh:321-322 | `CROSS_COMPILE` 去掉结尾 `-` |
| 导出变量 | build.sh:325 | `PICOS_BUILD_TYPE RELEASE HOST CROSS_COMPILE ARCH KERNEL_TYPE KERNEL_DEFCONFIG ITS_FILE ROOTFS_TYPE ROOTFS_ARCH IMAGE_TYPE MKSQUASHFS PLATFORM PF_TYPE` |
| 产物名 | build.sh:483 | `PicOS-${RELEASE}${PRODUCT}-${COMMIT}-${IMAGE}.bin` |
| 产物目录 | build.sh:341-343 | `artifacts/` 每次先 `rm -rf`，多人共用代码目录会互删 |
| VENDOR_MACHINE | os-dev/Makefile:422 | 写 `${PLATFORM}` 进 `etc/picos/branding`（升级/安装用） |
| 硬件识别表 | os-dev/Makefile:458 | `PF_TYPE=x86h` → `machine_common_h.conf`，否则 `machine_common.conf` |
| 型号白名单 | os-dev/Makefile:113 | `get_allowed_models.sh ${PF_TYPE}`，写进 bin header 的 `SUPPORTED_MODELS` |

---

## 七、run.sh 镜像分派（pica8/run.sh:4-12）

```bash
if   [[ "$1" =~ ^mips|s5580-48s ]]; then IMAGE=picos-build:debian-bookworm-mips64
elif [[ "$1" =~ ^arm|^as4610|^n30|^n31|^s58 ]]; then IMAGE=picos-build:debian-bookworm-arm
elif [[ "$1" =~ ^s3..0 ]]; then IMAGE=picos-buildroot-arm:v0
else IMAGE=picos-build:debian-bookworm
fi
```

| 平台名 | 匹配条件 | 镜像 |
|---|---|---|
| `mips`、`s5580-48s` | `^mips` 或含 `s5580-48s` | `picos-build:debian-bookworm-mips64` |
| `armv`、`armvl`、`as4610`、`n3048`、`s5810`、`s5860` | `^arm` / `^as4610` / `^n30` / `^n31` / `^s58` | `picos-build:debian-bookworm-arm` |
| `s3270`、`s3410`、`s3100`、`s3910` | `^s3..0` | `picos-buildroot-arm:v0` |
| `x86`、`x86h`、`x86v`、`x86EC1`、`x86DCN`、`x86hEC1`、`x86hDCN`、空参数 | 其余 | `picos-build:debian-bookworm` |

**关键点**：

- run.sh **不做合法性校验**，只按前缀挑镜像。传 `as4625` 不会报错，会安静地用
  `debian-bookworm`（默认镜像）起容器，然后在容器里 `build.sh as4625` 才失败。
- 正则没加括号：`[[ "$1" =~ ^mips|s5580-48s ]]` 语义是「以 mips 开头 **或** 含
  s5580-48s」，不是「以 (mips|s5580-48s) 开头」。同理 `^s58` 匹配 s5810/s5860/s5580。
- `s5580-48s` 同时满足第一条和第三条，但第一条先命中 → mips64 镜像。

### run.sh 的副作用（写自动化时必须知道）

| 行为 | 位置 | 影响 |
|---|---|---|
| `./docker_registry.sh pull $IMAGE` | 15 | 每次拉镜像，可能数分钟；`docker_registry.sh` 内含明文凭据，**不要复制到任何交付物** |
| `docker container run -d -it --privileged=true --name $USER-<时间戳> -v $BUILD:$BUILD -w $BUILD` | 38 | **没有 `--rm`**，容器退出后残留，反复执行会堆积 |
| 容器内建同名用户 + sudo + 拷 `docker_files/usr` 与 `etc` + 拷 `~/.ssh` | 40-54 | 容器是"拟态宿主机"环境 |
| 写 `$BUILD/.build-image-id`（`<manifest_id>-<config_id>`） | 57-70 | 后续被打进 rootfs 的 `etc/`（`os-dev/Makefile:367-369`），镜像失败时填 `756e6b6e6f77` |
| 结尾 `docker exec -it -e BOX $NAME su - $USER` 后 `docker attach "$NAME"` | 75、78 | **交互式**，不能直接塞进非交互 CI/工作流 |

清理残留容器：`docker ps -a --filter "name=$USER-" ` → `docker rm -f <name>`。
同一个代码目录只能有一个架构在编（`BUILD_DIR` 固定），要并行就复制代码目录。
