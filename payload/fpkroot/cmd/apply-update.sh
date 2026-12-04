#!/bin/bash
# fnOS 一键自更新：由后端 /api/apply-update 以 detached 方式调用。
# 参数: $1 = 已下载到数据目录的新版 .fpk 绝对路径
# 流程：等本进程退出 -> 停服务 -> uninstall 旧版(保留 @appdata 数据) -> 清旧代码残留 -> install 新版 -> 启动。
# 注意：重装会杀掉调用方 Node 进程，所以本脚本必须独立、不依赖父进程环境。
set -u

APP_ID="com.hleiz.iptv"
FPK="${1:-}"
LOG="${TRIM_TEMP_LOGFILE:-/tmp/fnos_iptv.log}"
UPDATE_LOG="${TRIM_PKGVAR:-/tmp}/${APP_ID}-update.log"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$UPDATE_LOG" 2>/dev/null || true
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG" 2>/dev/null || true
}

log "==== 开始一键自更新 ===="
if [ -z "$FPK" ] || [ ! -f "$FPK" ]; then
  log "FATAL: 新版 fpk 不存在: $FPK"
  exit 1
fi

# appcenter-cli 路径（fnOS 1.2.x 实测在 /usr/local/bin，且在 PATH 上）
CLI="$(command -v appcenter-cli 2>/dev/null || true)"
[ -z "$CLI" ] && [ -x /usr/local/bin/appcenter-cli ] && CLI="/usr/local/bin/appcenter-cli"
if [ -z "$CLI" ]; then
  log "FATAL: 找不到 appcenter-cli，无法重装"
  exit 1
fi
log "appcenter-cli: $CLI"

# 等后端把 HTTP 响应发完、进程安全退出
sleep 4

# 停掉当前服务（幂等）
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -x "$HERE/main" ]; then
  "$HERE/main" stop >>"$UPDATE_LOG" 2>&1 || true
fi

# 卸载旧版：@appdata 数据目录独立保留，配置/账号/订阅/我的频道不丢
log "uninstall 旧版..."
"$CLI" uninstall "$APP_ID" >>"$UPDATE_LOG" 2>&1 || log "uninstall 返回非 0（可能未安装），继续"

# fnOS uninstall 不一定清空 @appcenter / /var/apps 残留，手动清掉避免新代码被旧文件挡住
for d in /vol*/@appcenter/"$APP_ID" /var/apps/"$APP_ID" /vol*/@appcenter/"$APP_ID"/target; do
  if [ -d "$d" ]; then
    log "清理残留目录: $d"
    rm -rf "$d" >>"$UPDATE_LOG" 2>&1 || log "清理失败(忽略): $d"
  fi
done

# 安装新版
log "install-fpk: $FPK"
if ! "$CLI" install-fpk "$FPK" >>"$UPDATE_LOG" 2>&1; then
  log "FATAL: install-fpk 失败，详见 $UPDATE_LOG"
  exit 1
fi

# 启动
log "start 新版..."
"$CLI" start "$APP_ID" >>"$UPDATE_LOG" 2>&1 || log "start 返回非 0，详见 $UPDATE_LOG"

# 等待端口起来，写结果标记
sleep 3
if "$HERE/main" status >/dev/null 2>&1; then
  log "==== 自更新完成：新版运行中 ===="
else
  log "==== 自更新完成但服务未运行，请手动在应用中心启用 ===="
fi
exit 0
