#!/bin/bash
# =============================================================================
# SGME 主机侧自动更新代理（ST-34 T-94）
#
# 职责：WebUI「立即更新」确认后，自动完成 SGME 容器更新。
#   1. 轮询意图文件 $SGME_DATA/update/request.json（WebUI 经 POST /v1/admin/update/request 写入）
#   2. 检测到 status=pending → 执行 runbook 16.4 链：
#      git pull → docker build 新镜像 → 备份 compose → 换 tag → compose up -d → 健康验证
#   3. 成功 → status=done + 清空请求；失败 → 回滚旧镜像 + status=failed + 写失败原因
#
# 部署：NAS 主机 cron 每 5 分钟执行（与 nas_watchdog.sh 同模式）。
#   ⚠️ 必须以「src 仓库属主」(LEO) 身份运行，不可用 root——否则 git pull 撞
#      `fatal: detected dubious ownership`，且 root 写入会导致 src 属主漂移。
#   */5 * * * * LEO /vol1/1000/Docker/sgme/scripts/sgme-host-updater.sh >> /vol1/1000/Docker/sgme/logs/updater.log 2>&1
#   前置：data/update 目录须属主为 LEO（容器 root 写 request.json 后需 chown 回去），
#        否则 mark_failed 重写失败状态 / 成功时 rm 会权限拒绝。
#
# 依赖：
#   - NAS 主机：git / docker / docker compose
#   - src 目录 /vol1/1000/Docker/sgme/src（git clone，origin=NAS 本地 bare 仓）
#   - 数据目录 /vol1/1000/Docker/sgme/data（SGME_HOME=/data 挂载点）
#
# 安全设计：
#   - 容器保持无特权（不挂 docker.sock）；更新由主机侧脚本执行
#   - 意图文件校验 target_version 格式（^v?[0-9.]+[a-z0-9]*$），防注入
#   - 锁文件防止并发执行（上一次未完成则跳过本轮）
#   - 失败自动回滚旧镜像 tag（原件不删：旧镜像保留，仅回滚 compose 引用）
# =============================================================================
set -u

# ⚠️ cron 最小环境下 HOME 可能缺失或异常，导致 git 读不到 ~/.gitconfig 的
#    safe.directory 白名单（2026-09-04 1.1.5 连续两次更新失败的成因链之一）。
#    显式钉死为 /etc/passwd 中 LEO 的 home，保证全局配置可见。
export HOME=/home/LEO

# 运行身份自检（T-437）：root 运行会产出 root 属主文件（锁/构建产物），
# 与 LEO 侧 cron 争锁——2026-11-19 的 root:root 700 锁即由此而来。
if [ "$(id -u)" -eq 0 ]; then
  # 此处 log() 尚未定义（在下方 TS/log 段落），用 echo 直写 stderr。
  echo "$(date '+%Y-%m-%d %H:%M:%S') ⚠️ 以 root 运行：将产出 root 属主文件，建议改由 src 属主 LEO 的 crontab 执行" >&2
fi

# ---- 可配置路径（与部署 runbook 对齐）----
SRC=/vol1/1000/Docker/sgme/src
COMPOSE_DIR=/vol1/1000/Docker/sgme
DATA_DIR=/vol1/1000/Docker/sgme/data
LOG=/vol1/1000/Docker/sgme/logs/updater.log
LOCK=/vol1/1000/Docker/sgme/logs/updater.lock
REQUEST_FILE="$DATA_DIR/update/request.json"
UPSTREAM=origin
BRANCH=main
# 裸仓兜底：remote get-url 解析失败时仍保证白名单覆盖（见第 1 步）
BARE_REPO_FALLBACK=/vol1/1000/git/sgme.git

# ⚠️ docker 配置目录隔离（2026-09-04 1.1.6 首次更新失败实证）：
#    ERROR: open /home/LEO/.docker/buildx/activity/default: permission denied
#    该文件属 root（root cron 的 nas_watchdog.sh / 群晖 Container Manager 等以 root
#    调 docker CLI 时会重建它），本脚本以 LEO 运行 → 写不进 → buildx 初始化失败。
#    改用 LEO 专属、位于持久卷下的独立目录，与 root 侧彻底不交叉。
#    cli-plugins 位于 /usr/libexec/docker/cli-plugins，不受 DOCKER_CONFIG 影响。
export DOCKER_CONFIG="$DATA_DIR/.docker"
mkdir -p "$DOCKER_CONFIG" 2>/dev/null

TS() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "$(TS) $*" >> "$LOG"; }

# ---- 意图文件读取（JSON 解析：无 jq 依赖的极简提取）----
get_json_field() { # $1=file $2=field
  # 用 grep 提取 "field": "value"（不依赖 jq，NAS 可能未装）
  sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$1" 2>/dev/null | head -1
}

# ---- 权限自检（T-437，2026-11-23）----
# 背景：2026-11-19 起 logs/updater.lock 变成 root:root 700，LEO 侧 `exec 200>>` 打不开，
# 每轮 flock 失败却被记成「已有实例在运行」→ 自动更新静默停摆 3 天（2026-11-22 发现）。
# 规则：① 日志目录不可写 → stderr 报错退出；② 锁不可写 → 查 /proc/locks 判断是否真被
# 持有：被持有则明确记录属主并跳过（不制造并发），无人持有则重建（自愈）。
if [ ! -w "$(dirname "$LOG")" ]; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') 日志目录不可写: $(dirname "$LOG")" >&2
  exit 1
fi

lock_held_by_anyone() {
  local ino
  ino=$(stat -c '%i' "$LOCK" 2>/dev/null) || return 1
  grep -qE ":[0-9]+:${ino} " /proc/locks 2>/dev/null
}

ensure_lock_writable() {
  [ -e "$LOCK" ] || return 0
  [ -w "$LOCK" ] && return 0
  local owner
  owner=$(stat -c '%U:%G %a' "$LOCK" 2>/dev/null || echo unknown)
  if lock_held_by_anyone; then
    log "锁文件被其他用户进程持有（$owner），本轮跳过；请 chown $(id -un) 后恢复自动更新"
    exit 0
  fi
  log "锁文件不可写（$owner，当前 $(id -un)）且无人持有 → 重建"
  rm -f "$LOCK" 2>/dev/null || { log "锁文件重建失败（目录不可写？），本轮跳过"; exit 1; }
}
ensure_lock_writable

# ---- 原子自锁（T-309，2026-10-30 实测修订）----
# 原实现是「[ -f "$LOCK" ] 检查 → touch」两步，检查与置锁之间存在竞态窗口：
# 同一分钟两个实例会同时通过（实测 10:15/10:20 各出现双实例 —— 一方 compose up
# 失败自动回滚、另一方成功，容器被重建两次）。改用 flock -n 原子锁，
# 无论多少调用方（多处 cron 配置 / 手工执行）都只允许一个实例。
exec 200>>"$LOCK"
if ! flock -n 200; then
  log "已有实例在运行（flock 未获取），跳过本轮"
  exit 0
fi

# ---- 无请求则退出 ----
if [ ! -f "$REQUEST_FILE" ]; then
  exit 0
fi
TARGET_VERSION=$(get_json_field "$REQUEST_FILE" target_version)
STATUS=$(get_json_field "$REQUEST_FILE" status)
REQUESTED_AT=$(get_json_field "$REQUEST_FILE" requested_at)
if [ "$STATUS" != "pending" ]; then
  exit 0
fi
if [ -z "$TARGET_VERSION" ]; then
  log "意图文件缺 target_version，忽略"
  exit 0
fi
# 版本号格式校验（防注入：仅允许 v?数字.数字.数字[字母数字]）
if ! echo "$TARGET_VERSION" | grep -qE '^v?[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9]*$'; then
  log "target_version 格式非法: $TARGET_VERSION，忽略"
  exit 0
fi

# 已是最新（当前镜像 tag == 目标版本）则直接完成
# ⚠️ 重要副作用（2026-09-03 实证）：版本号是唯一的更新触发器。
#    **同一版本号内的 hotfix 提交不会触发任何重建** —— 镜像 tag 相同即短路退出，
#    git pull / docker build 完全不执行，热修代码不会生效。
#    ⇒ 发布 hotfix 必须 bump patch 版本号（1.1.3 → 1.1.4），否则更新请求会被静默"完成"。
CURRENT_IMAGE=$(docker ps --format '{{.Image}}' --filter name=^/sgme$ 2>/dev/null | head -1)
TARGET_NO_V="${TARGET_VERSION#v}"
if echo "$CURRENT_IMAGE" | grep -qE ":${TARGET_NO_V}(-|:|$)" ; then
  log "当前已是 ${TARGET_VERSION}（$CURRENT_IMAGE），标记完成"
  rm -f "$REQUEST_FILE"
  exit 0
fi

# ============ 开始执行更新 ============
log "=== 开始自动更新 → ${TARGET_VERSION}（当前镜像 $CURRENT_IMAGE）==="
OLD_IMAGE="$CURRENT_IMAGE"
NEW_TAG="${TARGET_NO_V}-nas-autoupd"
NEW_IMAGE="sgme:${NEW_TAG}"

mark_failed() { # $1=原因
  log "更新失败: $1"
  # 回滚：compose 换回旧镜像 + 重启
  if [ -n "$OLD_IMAGE" ] && [ "$OLD_IMAGE" != "<none>" ]; then
    cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml.bak-rollback-$(date +%Y%m%d%H%M%S)"
    sed -i "s|image:.*sgme:.*|image: $OLD_IMAGE|" "$COMPOSE_DIR/docker-compose.yml"
    (cd "$COMPOSE_DIR" && docker compose up -d) >> "$LOG" 2>&1
    log "已回滚到旧镜像 $OLD_IMAGE"
  fi
  # 写失败状态（保留请求文件，标记 failed + 原因）
  # 先 rm 再写：request.json 可能由容器 root 创建（root-owned 644），
  # 非 root 身份（LEO）无法直接 truncate，rm 后重建即可由当前用户持有。
  rm -f "$REQUEST_FILE"
  cat > "$REQUEST_FILE" <<EOF
{"target_version": "$TARGET_VERSION", "requested_at": "$REQUESTED_AT", "status": "failed", "error": "$1"}
EOF
  exit 1
}

# 1. git pull（src 落后可能不止本次）
# ⚠️ 必须带命令行级 -c safe.directory（protected config，优先级最高且必生效）：
#    仓库级 / 全局配置在 cron 最小环境下可能读不到，会复现
#    `fatal: detected dubious ownership`（2026-09-03 1.1.4 首次更新失败实证）
# ⚠️ 2026-09-04 复发（新形态，1.1.5 首次更新失败）：报错对象是**裸仓**而非 src。
#    src 已在白名单，但 pull 经本地路径远端拉起 upload-pack 子进程打开裸仓时仍被拒
#    （fatal: detected dubious ownership in repository at '/vol1/1000/git/sgme.git'）。
#    ⇒ 远端为本地路径（绝对路径或 file://）时，必须把裸仓一并加入白名单。
#    -c 通过 GIT_CONFIG_PARAMETERS 传递给子进程，故对 upload-pack 同样生效。
SAFE_ARGS=(-c "safe.directory=$SRC")
# ⚠️ remote get-url 自身也会触发属主校验：失败时 stdout 为空、错误在 stderr。
#    必须给它也带 -c，且把 stderr 记进日志（此前的 2>/dev/null 把根因吞掉了）。
UPSTREAM_URL=$(cd "$SRC" && git "${SAFE_ARGS[@]}" remote get-url "$UPSTREAM" 2>>"$LOG")
case "$UPSTREAM_URL" in
  /*)       SAFE_ARGS+=(-c "safe.directory=$UPSTREAM_URL") ;;
  file://*) SAFE_ARGS+=(-c "safe.directory=${UPSTREAM_URL#file://}") ;;
  *)        log "⚠️ remote get-url 返回空/异常，兜底使用 $BARE_REPO_FALLBACK"
            SAFE_ARGS+=(-c "safe.directory=$BARE_REPO_FALLBACK") ;;
esac

# 0.5 裸仓同步（T-154 根治，B157）：Gitee → 裸仓自身 main + tags。
# 背景（B154 实锤）：src 的 origin 是 NAS 本地裸仓，updater 只做 `git pull 裸仓`，
# 而裸仓自身 refs/heads/main 只在人工 fetch 时才推进——Gitee 有新提交时
# pull 到的是旧代码 → build 出旧版本 → 版本一致性校验失败 → 回滚，反复空转。
# 修法：每次执行更新前，先把裸仓从 Gitee 快进到最新（merge-base FF 校验，
# 非快进只告警不硬写，人工介入）；tags 一并 fetch。裸仓缺 gitee remote 时
# 回退 github remote，两者都缺则跳过（维持人工流程，不阻断更新）。
BARE="${UPSTREAM_URL#file://}"
case "$UPSTREAM_URL" in
  /*|file://*) : ;;
  *) BARE="$BARE_REPO_FALLBACK" ;;
esac
BARE_GIT() { git -C "$BARE" -c "safe.directory=$BARE" "$@"; }
if BARE_GIT remote get-url gitee >/dev/null 2>&1; then
  BARE_REMOTE=gitee
elif BARE_GIT remote get-url github >/dev/null 2>&1; then
  BARE_REMOTE=github
else
  BARE_REMOTE=""
  log "⚠️ 裸仓 $BARE 无 gitee/github remote，跳过裸仓同步（维持人工流程）"
fi
if [ -n "$BARE_REMOTE" ]; then
  log "裸仓同步：fetch $BARE_REMOTE ($BARE)"
  if BARE_GIT fetch "$BARE_REMOTE" main >> "$LOG" 2>&1 \
     && BARE_GIT merge-base --is-ancestor refs/heads/main FETCH_HEAD; then
    BARE_GIT update-ref refs/heads/main FETCH_HEAD
    BARE_GIT fetch "$BARE_REMOTE" --tags >> "$LOG" 2>&1
    log "裸仓 main 已快进至 $(BARE_GIT rev-parse --short refs/heads/main)（remote=$BARE_REMOTE）"
  else
    log "⚠️ 裸仓同步未快进（fetch 失败或非 FF），refs/heads/main 保持原值，后续 git pull 按裸仓现状执行"
  fi
fi

log "git pull ($SRC) upstream=$UPSTREAM_URL safe=[${SAFE_ARGS[*]}]"
PULL_OK=0
for attempt in 1 2; do
  if (cd "$SRC" && git "${SAFE_ARGS[@]}" pull "$UPSTREAM" "$BRANCH" >> "$LOG" 2>&1); then
    PULL_OK=1
    break
  fi
  log "git pull 第 $attempt 次失败，10s 后重试（推送后瞬时属主态多可自愈）"
  sleep 10
done
if [ "$PULL_OK" -ne 1 ]; then
  mark_failed "git pull 失败（已重试 1 次）"
fi

# 2. docker build 新镜像（后台可能 3-5 分钟，重试一次网络抖动）
log "docker build $NEW_IMAGE（$SRC）"
if ! (cd "$SRC" && docker build -t "$NEW_IMAGE" . >> "$LOG" 2>&1); then
  log "首次 build 失败（可能网络抖动），重试一次"
  if ! (cd "$SRC" && docker build -t "$NEW_IMAGE" . >> "$LOG" 2>&1); then
    mark_failed "docker build 失败"
  fi
fi

# 3. 备份 compose + 换 tag
cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml.bak-autoupd-$(date +%Y%m%d%H%M%S)"
if ! (cd "$COMPOSE_DIR" && sed -i "s|image:.*sgme:.*|image: $NEW_IMAGE|" docker-compose.yml); then
  mark_failed "compose 换 tag 失败"
fi
grep 'image:' "$COMPOSE_DIR/docker-compose.yml" >> "$LOG" 2>&1

# 4. compose up -d
# 2026-11-19（B327）：群晖 Docker 存在**容器替换竞态** —— `container_name: sgme` 固定时，
#   compose 的删除是异步的，新容器在旧容器真正移除前尝试占用同名即报
#   "The container name \"/sgme\" is already in use by container <id>"，
#   整轮更新失败并回滚（2.0.27 首次自动部署即踩中：日志可见 `Container sgme Removed`
#   紧接 name conflict，重试又变成 "No such container <id>_sgme"）。
#   对策：显式删同名容器（容器≠数据，卷是 bind mount 不受影响）+ 短暂等待，再 up。
CONTAINER_NAME="$(sed -n 's/^[[:space:]]*container_name:[[:space:]]*\(.*\)$/\1/p' "$COMPOSE_DIR/docker-compose.yml" | head -1 | tr -d '\r')"
CONTAINER_NAME="${CONTAINER_NAME:-sgme}"
log "docker compose up -d（先显式移除同名容器 $CONTAINER_NAME，绕开替换竞态）"
docker rm -f "$CONTAINER_NAME" >> "$LOG" 2>&1 || true
sleep 3
if ! (cd "$COMPOSE_DIR" && docker compose up -d >> "$LOG" 2>&1); then
  # 竞态可能仍命中（删除尚未落盘）——重试一次，仍失败才判失败
  log "compose up 首次失败，清理同名容器后重试一次"
  docker rm -f "$CONTAINER_NAME" >> "$LOG" 2>&1 || true
  sleep 5
  if ! (cd "$COMPOSE_DIR" && docker compose up -d >> "$LOG" 2>&1); then
    mark_failed "compose up 失败"
  fi
fi

# 5. 健康验证（最多等 60s，每 5s 一次）
HEALTHY=0
for i in $(seq 1 12); do
  sleep 5
  ST=$(curl -s -m 5 http://127.0.0.1:9910/v1/health 2>/dev/null | sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
  if [ "$ST" = "ok" ]; then
    HEALTHY=1
    break
  fi
done
if [ "$HEALTHY" != "1" ]; then
  mark_failed "健康验证失败（服务未就绪）"
fi

# 5.1 版本一致性校验（防止 tag 与代码不符的假更新）
RUNNING_VERSION=$(curl -s -m 5 http://127.0.0.1:9910/v1/health 2>/dev/null | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
if [ "$RUNNING_VERSION" != "$TARGET_NO_V" ]; then
  mark_failed "版本不一致（运行 $RUNNING_VERSION ≠ 目标 $TARGET_NO_V）"
fi
log "版本确认：$RUNNING_VERSION"

# 6. 成功：标记 done + 清请求
log "=== 更新成功 → ${TARGET_VERSION} ==="
rm -f "$REQUEST_FILE"
exit 0
