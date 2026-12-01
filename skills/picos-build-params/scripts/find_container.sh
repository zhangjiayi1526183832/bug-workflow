#!/usr/bin/env bash
# find_container.sh — 找出「挂载了指定仓库路径」的 picos-build 容器。
#
# 用法：
#   find_container.sh <repo_path>           # 打印容器名；找不到则退出码 1
#   find_container.sh <repo_path> --image   # 只打印该容器的镜像名（用于选 build.sh 参数）
#
# 为什么不能只取 ~/.container.run 的最后一行：
#   run.sh:25 把 "Container ID: <name>" 追加进 $HOME/.container.run，但那一行只代表
#   「最后一次 run.sh 建的容器」，它挂的是那次 run.sh 所在目录，**不一定是你要编的仓库**。
#   ~/.container.run 里可能有上百个历史容器，绝大多数已被删除。
#   实测：在本机取最后一行拿到的是挂 .../arm/pica8 的容器，用它去 docker exec
#   -w <x86h 仓库> 会直接失败：
#     OCI runtime exec failed: chdir to cwd (...) set in config.json failed:
#     no such file or directory
#   所以必须按 mount 校验。
#
# 判定顺序：
#   1. ~/.container.run / ~/.docker.run 里出现过的容器（取新到旧）
#   2. docker ps -a 里镜像名以 picos-build 开头的容器
#   都要求 docker inspect 到的 Mounts 里 Destination 等于 repo_path。
#
# 逻辑与仓库内 pica8/.agents/skills/docker-last-arch-make/scripts/docker_last_arch_make.sh
# 的选容器部分一致；那个脚本是仓库自带的，正式编译验证优先用它。

set -uo pipefail

usage() {
  sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//' >&2
  echo >&2
  echo "Usage: $0 <repo_path> [--image]" >&2
}

repo_arg=
want_image=0
for a in "$@"; do
  case "$a" in
    -h|--help) usage; exit 0 ;;
    --image) want_image=1 ;;
    -*) echo "unknown option: $a" >&2; usage; exit 2 ;;
    *) repo_arg=$a ;;
  esac
done

[[ -n "$repo_arg" ]] || { usage; exit 2; }

if ! command -v docker >/dev/null 2>&1; then
  echo "docker not found on this host" >&2
  exit 1
fi

repo_path=$(realpath "$repo_arg" 2>/dev/null || echo "$repo_arg")

strip_ansi() { sed -E 's/\x1B\[[0-9;]*[A-Za-z]//g'; }

declare -a candidates=()
add_candidate() {
  local item=$1 existing
  [[ -n "$item" ]] || return 0
  for existing in "${candidates[@]:-}"; do
    [[ "$existing" == "$item" ]] && return 0
  done
  candidates+=("$item")
}

# 1. 日志里出现过的容器，新→旧
for log_file in "$HOME/.container.run" "$HOME/.docker.run"; do
  [[ -f "$log_file" ]] || continue
  while IFS= read -r name; do
    add_candidate "$name"
  done < <(strip_ansi < "$log_file" \
             | awk -F'Container ID: ' '/Container ID:/ {print $2}' \
             | awk '{print $1}' \
             | tac)
done

# 2. 还在的 picos-build 容器（补充日志里没有的老容器）
while IFS= read -r name; do
  add_candidate "$name"
done < <(docker ps -a --format '{{.Names}}\t{{.Image}}' \
           | awk -F'\t' '$2 ~ /^picos-build/ {print $1}')

if [[ ${#candidates[@]} -eq 0 ]]; then
  echo "no candidate container; run  ./run.sh <PLATFORM>  first" >&2
  exit 1
fi

for candidate in "${candidates[@]}"; do
  docker inspect "$candidate" >/dev/null 2>&1 || continue
  # 命中条件：挂载点正好是 repo，或 repo 在挂载点之内（git worktree 这种子目录）
  hit=$(docker inspect -f "{{range .Mounts}}{{.Destination}}{{println}}{{end}}" \
          "$candidate" 2>/dev/null \
        | while IFS= read -r dest; do
            [[ -n "$dest" ]] || continue
            if [[ "$dest" == "$repo_path" || "$repo_path" == "$dest"/* ]]; then
              echo yes
              break
            fi
          done)
  if [[ "$hit" == "yes" ]]; then
    if [[ $want_image -eq 1 ]]; then
      docker inspect -f '{{.Config.Image}}' "$candidate"
    else
      echo "$candidate"
    fi
    exit 0
  fi
done

echo "no container mounts $repo_path" >&2
echo "该仓库还没有容器：先在仓库里执行  ./run.sh <PLATFORM>  " >&2
echo "（容器不带 --rm，建一次可以长期复用；换架构必须换代码目录）" >&2
exit 1
