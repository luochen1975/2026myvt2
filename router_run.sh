#!/bin/sh
# CRLF 自愈: 用 Windows 编辑器改过之后文件可能变成 CRLF, busybox ash 会直接报错。
# 检测到就原地转回 LF 再重新执行。
if [ "$(tr -d '\r' < "$0" 2>/dev/null | wc -c)" -lt "$(wc -c < "$0" 2>/dev/null)" ]; then
  echo "[自愈] 检测到 Windows 换行(CRLF), 正在原地转成 LF: $0"
  if tr -d '\r' < "$0" > "$0.lf" 2>/dev/null && [ -s "$0.lf" ]; then
    cat "$0.lf" > "$0" && rm -f "$0.lf"
    exec sh "$0" "$@"
  fi
  rm -f "$0.lf" 2>/dev/null
  echo "[自愈] 转换失败(文件只读?), 先执行 chmod +w $0 再跑" >&2
  exit 1
fi
# router_run.sh —— 路由器端：拉 GitHub 的 iptv.txt → 测速 → 推送
#
# 不去重、不生成菜单，那些是 GitHub 端 iptv_menu.py 的事。
# 跳过与否由测速脚本的增量缓存按"分组+名称+URL 三者全同 且 距上次实测 ≤ TTL"逐条判定：
#   命中且上次可用 → 直接进列表；命中且上次失效 → 不进列表（不重测）
#   三者任一变了 / 缓存里没有 → 本轮实测
#   清单里已被删掉的条目 → 不在本轮输入里，自然不测（缓存行 60 天后自动清理）
#   距上次实测超过 TTL → 即使完全没变也重测一次
#
# 放在仓库根，与 iptv_speedtest_final_v10.sh、publish_cloudflare.sh、publish.conf 同级。
# 依赖：curl（OpenWrt: opkg install curl / apk add curl）

BASE=$(cd "$(dirname "$0")" && pwd)
OUT="$BASE/output"
RUNNER="$BASE/iptv_speedtest_final_v10.sh"
PUBLISH="$BASE/publish_cloudflare.sh"

export IPTV_CACHE_TTL="${IPTV_CACHE_TTL:-10}"

log() { echo "[router $(date '+%F %T')] $*"; }

[ -f "$RUNNER" ] || { log "缺少 $RUNNER"; exit 1; }
[ -f "$PUBLISH" ] || { log "缺少 $PUBLISH"; exit 1; }

log "开始测速（TTL ${IPTV_CACHE_TTL} 天，未变化的条目直接沿用上次结论）"
sh "$RUNNER" || { log "测速失败，保留上次已推送的清单"; exit 1; }

[ -s "$OUT/iptv_fast.m3u" ] || { log "没有产出 iptv_fast.m3u，跳过推送"; exit 1; }

log "开始推送"
sh "$PUBLISH" || { log "推送失败，下次重跑会再试"; exit 1; }

log "完成"
