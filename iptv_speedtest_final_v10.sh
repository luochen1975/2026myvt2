#!/bin/sh
# CRLF 自愈: 用 Windows 记事本/WinSCP 编辑过之后, 文件可能变成 CRLF 换行,
# busybox ash 会直接报 "xxx: not found" / "syntax error"。
# 这里先检测一次, 有 \r 就原地转回 LF 再重新执行, 以后随便用什么编辑器都不用管。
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
# iptv_speedtest_final.sh  v11（文件名不变，路由器不用改调用路径）
# 用法: sh iptv_speedtest_final.sh [条数=0全部] [并发=8] [抖动上限ms=500]
# 环境变量:
#   IPTV_MAX_TO=20        单跳总超时(秒)
#   IPTV_CONN_TO=12       连接超时(秒)
#   IPTV_BYTES=65535      直连流(非 m3u8)取样字节数
#   IPTV_SEG_BYTES=131072 HLS 切片取样字节数(越大码率越准, 流量越大)
#   IPTV_FAIL_BREAK=5     同站连续失败 N 次后熔断跳过
#   IPTV_MINRATE=102400   低于该速率(字节/秒)且持续 5 秒判死; 0=关闭
#   IPTV_MINRATE_AUDIO=20480 广播/音乐等纯音频频道的门槛(100KB/s 会全灭)
#   IPTV_FUSE_DATES=3     连续 N 次测速都熔断的站点自动进黑名单
#   IPTV_AUTOBL=1         1=启用自动黑名单(剔除被拉黑的站点); 0=只记录不剔除
#   IPTV_SORT=lat         m3u 排序: lat=首字节升序 / rate=码率降序 / idx=输入顺序
#   IPTV_MC_KEEP=1        组播(rtp/udp/igmp)免测保留
#   IPTV_PROGRESS=20      进度刷新间隔(秒)
#   IPTV_M3U_EVERY=5      每 N 次心跳回写一次 m3u
#   IPTV_KEEP_TMP=0       1=保留临时目录
#   IPTV_DRYRUN=0         1=不实测, 全部当可用, 只验输出结构(几秒跑完, 不写缓存)
# 日志列: 状态|序号|站点|首字节ms|总耗时ms|HTTP码|KB/s|URL
#   m3u8 的首字节/耗时/码率取"首个切片"那一跳, 播放列表跳不计入
# 状态说明: OK=可取到媒体数据 / FAILSEG=播列表可读但首个切片取不到
#           FAIL=其他失败 / MC=组播免测 / SKIP_HOST=熔断跳过

BASE=$(cd "$(dirname "$0")" && pwd)
OUT_DIR="$BASE/output"
SRC="$BASE/config/sources.txt"
OUT="$OUT_DIR/iptv_fast.m3u"
OUTTXT="$OUT_DIR/iptv_fast.txt"   # 继承源菜单: 一级,#group# / 二级,#genre# / 名称,URL
CACHE="$OUT_DIR/speedtest_cache.tsv"   # 增量测速缓存: 时间|状态|首字节ms|KB/s|分组|名称|URL
RAW="$OUT_DIR/speedtest_raw.log"
FUSE_DB="$OUT_DIR/fuse_history.tsv"     # 日期|站点键, 每次运行追加一次熔断记录
RUNDB="$OUT_DIR/run_dates.txt"          # 每次运行的日期, 用于判断"连续 N 次"
AUTOBL="$OUT_DIR/auto_blacklist.txt"    # 连续 N 次熔断的站点, 下次直接剔除

mkdir -p "$OUT_DIR" "$BASE/tmp" 2>/dev/null
T="$BASE/tmp/sp.$$"
mkdir -p "$T" || { echo "无法创建临时目录: $T" >&2; exit 1; }

HB=""
_pids=""
_on_exit() {
  _k=0
  [ -n "$HB" ] && { kill "$HB" 2>/dev/null && _k=1; }
  for _p in $_pids; do kill "$_p" 2>/dev/null && _k=1; done
  [ "$_k" = 1 ] && sleep 0.2 2>/dev/null
  case "$KEEP_TMP" in 1) ;; *) rm -rf "$T" ;; esac
}
trap '_on_exit' EXIT
trap 'echo "[中断] 收到信号, 清理退出"; exit 130' INT
trap 'echo "[中断] 收到信号, 清理退出"; exit 143' TERM HUP

# 数字参数统一校验(非法值回落到默认, 并夹在区间内)
num() {
  _v="$1"; _d="$2"; _lo="$3"; _hi="$4"
  case "$_v" in ''|*[!0-9]*) _v="$_d" ;; esac
  [ "$_v" -lt "$_lo" ] && _v="$_lo"
  [ "$_v" -gt "$_hi" ] && _v="$_hi"
  echo "$_v"
}

KEEP_TMP=$(num "${IPTV_KEEP_TMP:-0}" 0 0 1)
N_LIMIT=$(num "${1:-0}" 0 0 999999999)
CONC=$(num "${2:-8}" 8 1 32)
JITTER=$(num "${3:-500}" 500 0 5000)
MAX_TO=$(num "${IPTV_MAX_TO:-20}" 20 1 120)
CONN_TO=$(num "${IPTV_CONN_TO:-12}" 12 1 60)
BYTES=$(num "${IPTV_BYTES:-65535}" 65535 1024 4194304)
SEG_BYTES=$(num "${IPTV_SEG_BYTES:-131072}" 131072 1024 4194304)
FAIL_BREAK=$(num "${IPTV_FAIL_BREAK:-5}" 5 1 100)
MC_KEEP=$(num "${IPTV_MC_KEEP:-1}" 1 0 1)
PROGRESS=$(num "${IPTV_PROGRESS:-20}" 20 5 600)
M3U_EVERY=$(num "${IPTV_M3U_EVERY:-5}" 5 1 1000)
MINRATE=$(num "${IPTV_MINRATE:-102400}" 102400 0 100000000)
# 广播/音乐多是 64~128kbps 的纯音频, 套 100KB/s 会全灭, 单独给一个低门槛
MINRATE_AUDIO=$(num "${IPTV_MINRATE_AUDIO:-20480}" 20480 0 100000000)
FUSE_DATES=$(num "${IPTV_FUSE_DATES:-3}" 3 1 20)
AUTOBL_ON=$(num "${IPTV_AUTOBL:-1}" 1 0 1)
CACHE_TTL=$(num "${IPTV_CACHE_TTL:-10}" 10 0 3650)   # 天内未变则复用上次结果; 0=关闭缓存
DRYRUN=$(num "${IPTV_DRYRUN:-0}" 0 0 1)   # 1=不测速, 全部当可用, 只验输出结构

# ---------- 睡眠能力 ----------
SLEEP_MODE=none
if sleep 0.1 2>/dev/null; then SLEEP_MODE=float
elif usleep 100000 2>/dev/null; then SLEEP_MODE=usleep
elif busybox usleep 100000 2>/dev/null; then SLEEP_MODE=bbusleep
fi
nap() {
  _ms="$1"
  case "$_ms" in ''|*[!0-9]*) _ms=0 ;; esac
  [ "$_ms" -le 0 ] && return 0
  case "$SLEEP_MODE" in
    float) sleep "$((_ms/1000)).$((_ms%1000/10))" 2>/dev/null || sleep 1 ;;
    usleep) usleep "$((_ms*1000))" 2>/dev/null || sleep 1 ;;
    bbusleep) busybox usleep "$((_ms*1000))" 2>/dev/null || sleep 1 ;;
    *) sleep "$(( (_ms + 999) / 1000 ))" 2>/dev/null || sleep 1 ;;
  esac
  return 0
}
_seed=$$
rnd() {
  _seed=$(( (_seed * 1103515245 + 12345) % 2147483648 ))
  echo $(( _seed % ($1 + 1) ))
}

# ---------- 源识别与拉取 ----------
[ -f "$SRC" ] || { echo "缺少源文件: $SRC" >&2; exit 1; }

# sources.txt 也可能是记事本存的 CRLF: 段名会变成 "直连\r"、URL 尾部带 \r,
# 先把 CR 去掉再解析, 否则一律匹配不上(报 "直连/加速/router 段都为空")
if [ "$(tr -d '\r' < "$SRC" 2>/dev/null | wc -c)" -lt "$(wc -c < "$SRC" 2>/dev/null)" ]; then
  tr -d '\r' < "$SRC" > "$T/src.lf" && SRC="$T/src.lf"
  echo "[源] sources.txt 是 CRLF 换行, 已自动转成 LF 再解析"
fi

# sources.txt 分段:
#   #@group 直连  —— 直连地址(如 raw.githubusercontent.com), 每条最多连 3 次
#   #@group 加速  —— 加速地址(如 cdn.jsdelivr.net), 与直连段按"行序"一一配对
#   直连成功就不再碰对应的加速地址; 直连 3 次都失败才试加速 3 次;
#   两边都不成功就舍弃该行, 并写入 output/source_fetch.log
# 兼容旧写法: 只有 #@group router 段时, 该段全部当直连处理
DIRECT_LIST="$T/src.direct"; FAST_LIST="$T/src.fast"
: > "$DIRECT_LIST"; : > "$FAST_LIST"

if grep -q '^#@group' "$SRC" 2>/dev/null; then
  awk '/^#@group/{g=$2; next}
       g=="直连"||g=="direct" { if ($0 !~ /^[[:space:]]*#/ && $0 !~ /^[[:space:]]*$/) print }
  ' "$SRC" > "$DIRECT_LIST"
  awk '/^#@group/{g=$2; next}
       g=="加速"||g=="fast"||g=="proxy"||g=="accelerate" { if ($0 !~ /^[[:space:]]*#/ && $0 !~ /^[[:space:]]*$/) print }
  ' "$SRC" > "$FAST_LIST"
  if [ -s "$DIRECT_LIST" ] || [ -s "$FAST_LIST" ]; then
    echo "[源] 直连段 $(wc -l < "$DIRECT_LIST" | tr -d ' ') 条 / 加速段 $(wc -l < "$FAST_LIST" | tr -d ' ') 条"
    SRC="$DIRECT_LIST"
  else
    awk '/^#@group/{g=$2; next} g=="router" && $0 !~ /^[[:space:]]*#/' "$SRC" > "$DIRECT_LIST"
    if [ -s "$DIRECT_LIST" ]; then
      echo "[源] 使用旧写法 #@group router 段 ($(wc -l < "$DIRECT_LIST" | tr -d ' ') 行), 全部按直连处理"
      SRC="$DIRECT_LIST"
    else
      echo "[源] sources.txt 有分段标记但直连/加速/router 段都为空, 请填入 GitHub 产出的 iptv.txt 地址" >&2
      exit 1
    fi
  fi
fi

M3U="$T/all.m3u"
: > "$M3U"

if grep -Eq '^[[:space:]]*#EXTM3U' "$SRC" || grep -Eq '^[[:space:]]*#EXTINF' "$SRC"; then
  echo "[源] 识别为播放列表内容, 直接解析"
  cat "$SRC" > "$M3U"
else
  _urllike=0; _other=0
  while IFS= read -r _l; do
    case "$_l" in ''|\#*) continue ;; esac
    case "$_l" in
      http://*|https://*)
        case "$_l" in *,*) _other=$((_other+1)) ;; *) _urllike=$((_urllike+1)) ;; esac ;;
      *) _other=$((_other+1)) ;;
    esac
  done < "$SRC"
  if [ "$_urllike" -gt 0 ] && [ "$_other" -eq 0 ]; then
    echo "[源] 识别为订阅URL列表, 开始拉取(直连优先, 每条最多 3 次)..."
    FLOG="$OUT_DIR/source_fetch.log"
    _okd=0; _okf=0; _drop=0
    _n=$(wc -l < "$DIRECT_LIST" | tr -d ' '); _n=${_n:-0}
    _m=$(wc -l < "$FAST_LIST" | tr -d ' '); _m=${_m:-0}
    _max=$_n; [ "$_m" -gt "$_max" ] && _max=$_m
    _i=0
    while [ "$_i" -lt "$_max" ]; do
      _i=$((_i+1))
      _d=$(sed -n "${_i}p" "$DIRECT_LIST" 2>/dev/null)
      _f=$(sed -n "${_i}p" "$FAST_LIST" 2>/dev/null)
      _got=""
      # 1) 直连最多 3 次
      if [ -n "$_d" ]; then
        _k=0
        while [ "$_k" -lt 3 ]; do
          _k=$((_k+1))
          if curl -fsSL --connect-timeout "$CONN_TO" --max-time 60 -o "$T/dl.tmp" "$_d" </dev/null >/dev/null 2>&1 \
             && [ -s "$T/dl.tmp" ] && grep -q ',' "$T/dl.tmp"; then
            echo "  [直连OK] 第${_k}次 $_d ($(wc -l < "$T/dl.tmp" | tr -d ' ') 行)"
            cat "$T/dl.tmp" >> "$M3U"; _got=1; _okd=$((_okd+1)); break
          fi
          if [ "$_k" -lt 3 ]; then
            echo "  [直连失败] 第${_k}次 $_d, 重试中" >&2
            nap 3000
          fi
        done
      fi
      # 2) 直连不通才用加速, 同样最多 3 次
      if [ -z "$_got" ] && [ -n "$_f" ]; then
        _k=0
        while [ "$_k" -lt 3 ]; do
          _k=$((_k+1))
          if curl -fsSL --connect-timeout "$CONN_TO" --max-time 60 -o "$T/dl.tmp" "$_f" </dev/null >/dev/null 2>&1 \
             && [ -s "$T/dl.tmp" ] && grep -q ',' "$T/dl.tmp"; then
            echo "  [加速OK] 第${_k}次 $_f ($(wc -l < "$T/dl.tmp" | tr -d ' ') 行)"
            cat "$T/dl.tmp" >> "$M3U"; _got=1; _okf=$((_okf+1)); break
          fi
          if [ "$_k" -lt 3 ]; then
            echo "  [加速失败] 第${_k}次 $_f, 重试中" >&2
            nap 3000
          fi
        done
      fi
      # 3) 都不通: 舍弃 + 记日志
      if [ -z "$_got" ]; then
        _drop=$((_drop+1))
        printf '%s\t舍弃\t直连=%s\t加速=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${_d:--}" "${_f:--}" >> "$FLOG"
        echo "  [舍弃] 直连与加速均失败: ${_d:--} | ${_f:--}" >&2
      fi
      rm -f "$T/dl.tmp"
    done
    [ "$_drop" -gt 0 ] && echo "[源] 直连成功 $_okd 条 / 加速兜底 $_okf 条 / 舍弃 $_drop 条（详见 $FLOG）"
    [ "$_drop" -eq 0 ] && echo "[源] 直连成功 $_okd 条 / 加速兜底 $_okf 条 / 舍弃 0 条"
  else
    echo "[源] 识别为条目列表(含标题/逗号), 直接解析"
    cat "$SRC" > "$M3U"
  fi
fi

# ---------- 解析条目: idx|url|title|group|hostkey ----------
ENT="$T/ent.tsv"
awk '
function trim(s){ sub(/^[ \t]+/,"",s); sub(/[ \t]+$/,"",s); return s }
function clean(s){ gsub(/[|\t\r"]/," ",s); return trim(s) }
function hostkey(u,   h,p){
  h=u
  sub(/^[A-Za-z][A-Za-z0-9+.-]*:\/\//,"",h)
  sub(/[\/?#].*$/,"",h)
  p="-"
  if (match(h,/:[0-9]+$/)) { p=substr(h,RSTART+1); sub(/:[0-9]+$/,"",h) }
  if (h=="") h="-"
  return h ":" p
}
BEGIN{ OFS="|"; idx=0; grp=""; have=0; pt=""; pg=""; cur1=""; cur2="" }
{
  line=$0
  sub(/\r$/,"",line)
  line=trim(line)
  if (line=="") next

  # 两级菜单标题行: "一级,#group#" / "二级,#genre#"
  if (line ~ /,#group#/) {
    cur1=line; sub(/,#group#.*/,"",cur1); cur1=trim(cur1)
    cur2=""; grp=cur1; have=0; pt=""; pg=""
    next
  }
  if (line ~ /,#genre#/) {
    cur2=line; sub(/,#genre#.*/,"",cur2); cur2=trim(cur2)
    grp=(cur1!="" ? cur1 ">" cur2 : cur2); have=0; pt=""; pg=""
    next
  }

  if (line ~ /^#EXTINF/) {
    g=""
    if (match(line, /group-title="[^"]*"/)) g=substr(line, RSTART+13, RLENGTH-14)
    t=""; tl=line
    if (sub(/^#EXTINF[^,]*,/,"",tl)) t=tl
    pt=trim(t)
    pg=(g!="" ? g : grp)
    have=1
    next
  }

  if (line ~ /^#/) {
    if (line ~ /^#[[:space:]]/) next
    x=line
    sub(/^#+/,"",x)
    x=trim(x)
    sub(/^genre#/,"",x); x=trim(x)
    if (x ~ /^EXT/ || x ~ /^PLAYLIST/ || x ~ /^KODIPROP/) next
    if (have==0 && x!="") grp=x
    next
  }

  u=line; t2=""
  if (u ~ /,/) {
    p=index(u,","); a=substr(u,1,p-1); b=substr(u,p+1)
    if (a ~ /^[A-Za-z][A-Za-z0-9+.-]*:\/\//) { u=a; t2=b }
    else if (b ~ /^[A-Za-z][A-Za-z0-9+.-]*:\/\//) { u=b; t2=a }
    else { u=a; t2=b }
  }
  u=trim(u); t2=trim(t2)
  if (u=="") { have=0; next }

  if (have) { t=pt; g=pg } else { t=t2; g=grp }
  if (t=="") {
    n=u
    sub(/[?#].*$/,"",n); sub(/.*\//,"",n)
    if (n=="") { n=u; sub(/^[A-Za-z][A-Za-z0-9+.-]*:\/\//,"",n); sub(/[:\/?#].*$/,"",n) }
    t=n
  }
  idx++
  print idx, u, clean(t), clean(g), hostkey(u)
  have=0
}
' "$M3U" > "$ENT"

# ---------- 自动黑名单: 连续多次熔断的站点, 直接不测 ----------
AUTOBL_N=0
if [ "$AUTOBL_ON" = 1 ] && [ -s "$AUTOBL" ] && [ -s "$ENT" ]; then
  _bl_before=$(wc -l < "$ENT" | tr -d ' ')
  awk -F'|' '
    FNR==NR { x=$0; sub(/#.*/,"",x); gsub(/^[ \t]+|[ \t]+$/,"",x); if (x!="") bl[x]=1; next }
    !($5 in bl)
  ' "$AUTOBL" "$ENT" > "$T/ent.bl"
  mv -f "$T/ent.bl" "$ENT"
  _bl_after=$(wc -l < "$ENT" | tr -d ' ')
  AUTOBL_N=$(( _bl_before - _bl_after ))
  [ "$AUTOBL_N" -gt 0 ] && echo "自动黑名单: 剔除 $AUTOBL_N 条(连续 $FUSE_DATES 次熔断的站点)"
fi

TOTAL=$(wc -l < "$ENT" | tr -d ' ')
if [ "$N_LIMIT" -gt 0 ] && [ "$N_LIMIT" -lt "$TOTAL" ]; then
  head -n "$N_LIMIT" "$ENT" > "$T/ent2" && mv "$T/ent2" "$ENT"
  TOTAL=$(wc -l < "$ENT" | tr -d ' ')
fi
[ "$TOTAL" -eq 0 ] && { echo "未解析到任何条目, 检查 $SRC" >&2; exit 1; }
HOSTS=$(awk -F'|' '{h=$5; sub(/:[^:]*$/,"",h); if (!(h in _s)) { _s[h]=1; _n++ }} END{ print _n+0 }' "$ENT")

# ---------- 增量测速: 条目未变(TTL 内)则复用上次结果, 变了才实测 ----------
: > "$T/ent.test"; : > "$T/ok.cache"; : > "$T/sh.cache"
TEST_ENT="$ENT"
CACHE_HIT=0
if [ "$CACHE_TTL" -gt 0 ] && [ -s "$CACHE" ]; then
  NOW=$(date +%s)
  awk -F'|' -v now="$NOW" -v ttl=$((CACHE_TTL * 86400)) \
      -v TST="$T/ent.test" -v OKC="$T/ok.cache" -v LGC="$T/sh.cache" '
    # 文件1: 缓存  时间|状态|首字节ms|KB/s|分组|名称|URL
    # 只有"上次可用(OK)"才复用; 上次失效的一律当未命中, 本轮重新实测
    NR==FNR {
      if ($1+0 >= now-ttl && $2 == "OK") {
        k = $5 "|" $6 "|" $7
        st[k] = $2; ms[k] = $3; kb[k] = $4
      }
      next
    }
    # 文件2: 待测  序号|URL|名称|分组|站点键
    {
      n = split($0, a, "|")
      k = a[4] "|" a[3] "|" a[2]
      if (k in st) {
        if (st[k] == "OK") {
          # 上次可用 -> 直接进列表, 状态记为 CACHE
          print a[1] "|" a[2] "|" a[3] "|" a[4] "|" ms[k] "|" kb[k] > OKC
          print "CACHE|" a[1] "|" a[5] "|" ms[k] "|0|-|" kb[k] "|" a[2] > LGC
        } else {
          # 上次失效/切片失败 -> 不重测, 状态记为 CACHEF(不进列表)
          print "CACHEF|" a[1] "|" a[5] "|" ms[k] "|0|-|" kb[k] "|" a[2] > LGC
        }
      } else {
        print $0 > TST
      }
    }
  ' "$CACHE" "$ENT"
  TEST_ENT="$T/ent.test"
  CACHE_HIT=$(( $(wc -l < "$ENT" | tr -d ' ') - $(wc -l < "$T/ent.test" | tr -d ' ') ))
fi
TEST_CNT=$(wc -l < "$TEST_ENT" | tr -d ' ')
TOTAL_ALL=$TOTAL
TOTAL=$TEST_CNT      # 进度与通道按"实测条数"统计

# ---------- 按站点整组分桶(同域同通道, 组间轮转; 纯 awk, 不依赖 sort) ----------
_c=0
while [ "$_c" -lt "$CONC" ]; do : > "$T/ch.$_c"; _c=$((_c+1)); done
awk -F'|' -v CONC="$CONC" -v TD="$T" '
  { h=$5
    if (!(h in hn)) hn[h] = ++n
    buf[hn[h]] = buf[hn[h]] $0 "\n"
  }
  END{
    c=-1
    for (i=1; i<=n; i++) {
      c++; if (c >= CONC) c=0
      f = TD "/ch." c
      printf "%s", buf[i] >> f
    }
  }
' "$TEST_ENT"

# ---------- 预建分片文件 ----------
IDX=0
while [ "$IDX" -lt "$CONC" ]; do
  : > "$T/sh.$IDX"
  : > "$T/ok.$IDX"
  IDX=$((IDX+1))
done

# ---------- 生成 m3u / txt ----------
# 严格继承拉取到的 iptv.txt 的菜单：分组名、层级、先后顺序一律照抄源文件，
# 只剔除测速没通过的行，不做重排、不合并组、不改名称。空组（全失败）整段不输出。
gen_m3u() {
  _m3u="$1"; _txt="$2"
  awk -F'|' 'NF >= 2 && $2 != "" { print $2 }' "$T"/ok.* 2>/dev/null > "$T/okurl.list"
  _n=$(wc -l < "$T/okurl.list" 2>/dev/null | tr -d ' ')
  [ "${_n:-0}" -eq 0 ] && echo "[警告] 本轮没有任何可用条目, 已原样输出全部条目(未做过滤)" >&2

  awk -v LIST="$T/okurl.list" -v M3UF="$_m3u" -v TXTF="$_txt" '
    function trim(s){ sub(/^[ \t]+/,"",s); sub(/[ \t]+$/,"",s); return s }
    BEGIN{
      while ((getline u < LIST) > 0) if (u != "") { ok[u] = 1; NOK++ }
      close(LIST)
      printf "" > TXTF
      print "#EXTM3U" > M3UF
      tdone=0; ext=""; nm=""; tl1=""; tl2=""
    }
    {
      raw=$0; sub(/\r$/,"",raw)
      l=trim(raw)
      if (l=="") next
      if (l ~ /^#EXTM3U/) next
      if (l ~ /^#[ \t]/) next                 # "# 生成时间" 之类注释丢掉
      if (l ~ /,#group#/) {                   # 一级标题
        x=l; sub(/,#group#.*/,"",x); g1=trim(x); g2=""; gcur=g1
        tl1 = raw "\n"; tl2=""; tdone=0; l1done=0; next
      }
      if (l ~ /,#genre#/) {                   # 二级标题
        x=l; sub(/,#genre#.*/,"",x); g2=trim(x)
        gcur = (g1 != "" ? g1 ">" g2 : g2)
        tl2 = raw "\n"; tdone=0; next
      }
      if (l ~ /^#EXTINF/) {                   # 源是 m3u 时用原 EXTINF
        ext=l; nm=""
        if (match(l, /group-title="[^"]*"/)) gcur=substr(l,RSTART+13,RLENGTH-14)
        if (match(l, /,[^,]*$/)) nm=substr(l,RSTART+1)
        next
      }
      if (l ~ /^#/) next

      if (ext != "") {                        # m3u 源: EXTINF + URL 成对判定
        if (NOK == 0 || (l in ok)) { print ext > M3UF; print l > M3UF; print nm "," l > TXTF }
        ext=""; next
      }

      m=match(l, ",(http|https|rtsp|rtmp|rtp|udp|igmp|mms)://")
      if (m>0) { nm=substr(l,1,m-1); u=substr(l,m+1) } else { nm=l; u=l }
      if (NOK > 0 && !(u in ok)) next
      if (!tdone) {
        if (!l1done) { printf "%s", tl1 > TXTF; l1done=1 }   # 一级标题只在有可用条目时出一次
        printf "%s", tl2 > TXTF; tdone=1
      }
      print raw > TXTF
      printf "#EXTINF:-1 group-title=\"%s\",%s\n%s\n", gcur, nm, u > M3UF
    }
  ' "$M3U"
}

{
  echo "# speedtest_raw.log  v10  生成于 $(date '+%Y-%m-%d %H:%M:%S')"
  echo "# 列: 状态|序号|站点|首字节ms|总耗时ms|HTTP码|KB/s|URL"
} > "$RAW"
printf '#EXTM3U\n' > "$OUT"
: > "$OUTTXT"

echo "[源] 解析完成"
echo "解析条目 : $TOTAL_ALL  (未去重)"
echo "源站数量 : $HOSTS"
echo "增量缓存 : TTL ${CACHE_TTL} 天   缓存复用: $CACHE_HIT 条   本次实测: $TEST_CNT 条"
echo "并发通道 : $CONC  (同域串行)   抖动上限: ${JITTER}ms"
case "$SLEEP_MODE" in
  none) echo "睡眠能力 : none  (无浮点 sleep, 抖动降级为整数秒: 每条至少 sleep 1s)" ;;
  *)    echo "睡眠能力 : $SLEEP_MODE  (每条随机抖动 0-${JITTER}ms)" ;;
esac
echo "超时     : 连接 ${CONN_TO}s / 单跳 ${MAX_TO}s   取样: 直连 ${BYTES}B / 切片 ${SEG_BYTES}B"
echo "最低速率 : ${MINRATE}B/s  (0=不判)   排序: 继承源文件顺序(不重排)"
echo "组播     : MC_KEEP=$MC_KEEP"
echo "输出     : $OUT"
echo "明细     : $RAW"
echo "开始时间 : $(date '+%Y-%m-%d %H:%M:%S')"
echo "----------------------------------------"

# ---------- 单通道: 任务文件 / 结果文件 / 成功文件 / 通道号 ----------
run_channel() {
  _tf="$1"; _sf="$2"; _of="$3"; _cn="$4"
  _body="$T/p.$_cn"
  _prevkey=""; _fails=0; _skip=0
  while IFS='|' read -r idx url title grp key; do
    [ -z "$url" ] && continue
    if [ "$DRYRUN" = 1 ]; then          # 结构验证模式: 不实测, 全部当可用
      printf 'OK|%s|%s|0|0|200|0|%s\n' "$idx" "$key" "$url" >> "$_sf"
      printf '%s|%s|%s|%s|0|0\n' "$idx" "$url" "$title" "$grp" >> "$_of"
      continue
    fi
    case "$url" in
      rtp://*|udp://*|igmp://*)
        if [ "$MC_KEEP" = 1 ]; then
          printf 'MC|%s|%s|0|0|-|0|%s\n' "$idx" "$key" "$url" >> "$_sf"
          printf '%s|%s|%s|%s|999999|0\n' "$idx" "$url" "$title" "$grp" >> "$_of"
          continue
        fi ;;
    esac
    if [ "$key" = "$_prevkey" ]; then
      if [ "$_skip" = 1 ]; then
        printf 'SKIP_HOST|%s|%s|0|0|-|0|%s\n' "$idx" "$key" "$url" >> "$_sf"
        continue
      fi
    else
      _prevkey="$key"; _fails=0; _skip=0
    fi

    # 纯音频频道(广播/音乐)用低门槛, 视频频道用 100KB/s
    _minr="$MINRATE"
    case "$grp" in
      *广播*|*音乐*|*radio*|*Radio*) _minr="$MINRATE_AUDIO" ;;
    esac

    # 逐跳跟进: 原始 URL -> (变体播列表) -> 切片, 最多 3 跳
    cur="$url"; hop=0; ispl=1; code="000"; ms=0; tm=0; kb=0; firstok=0
    while [ "$hop" -lt 3 ]; do
      cap=$BYTES
      [ "$hop" -gt 0 ] && cap=$SEG_BYTES
      _w=$(curl -g -sS -o "$_body" \
           -w '%{http_code} %{time_starttransfer} %{time_total} %{size_download}' \
           --connect-timeout "$CONN_TO" --max-time "$MAX_TO" \
           --speed-limit "$_minr" --speed-time 5 \
           -r "0-$((cap-1))" "$cur" </dev/null 2>/dev/null)
      code="000"; tst="0"; ttl="0"; sz="0"
      set -- $_w
      [ $# -ge 1 ] && code="$1"
      [ $# -ge 2 ] && tst="$2"
      [ $# -ge 3 ] && ttl="$3"
      [ $# -ge 4 ] && sz="$4"
      if [ "$hop" -eq 0 ]; then
        case "$code" in
          200|206|301|302) firstok=1 ;;
          *) firstok=0 ;;
        esac
      fi

      ms=0; tm=0; kb=0
      eval "$(awk -v a="$tst" -v b="$ttl" -v s="$sz" 'BEGIN{
        aa=(a+0>0?a+0:0); bb=(b+0>0?b+0:0); ss=(s+0>0?s+0:0)
        w=(bb-aa>0 ? bb-aa : bb)
        printf "ms=%d; tm=%d; kb=%d;\n", aa*1000, bb*1000, (w>0 ? ss/1024/w : 0)}')"

      _l1=""
      [ -s "$_body" ] && IFS= read -r _l1 < "$_body" 2>/dev/null
      case "$_l1" in
        '#EXTM3U'*) ;;
        *) ispl=0; break ;;
      esac

      # 播放列表: 取第一条非注释行作为下一跳
      _seg=$(awk '{ l=$0; sub(/\r$/,"",l); sub(/^[ \t]+/,"",l);
                    if (l!="" && l !~ /^#/) { print l; exit } }' "$_body")
      if [ -z "$_seg" ]; then ispl=1; break; fi
      cur=$(awk -v b="$cur" -v s="$_seg" '
        function scheme(u,  x){ x=u; if (x ~ /^[A-Za-z][A-Za-z0-9+.-]*:\/\//) { sub(/:\/\/.*/,"",x); return x } return "" }
        function origin(u){ if (match(u, /^[A-Za-z][A-Za-z0-9+.-]*:\/\/[^\/?#]*/)) return substr(u, RSTART, RLENGTH); return u }
        function dirp(u,  o,p){ o=origin(u); p=substr(u, length(o)+1); sub(/[?#].*/,"",p);
                                if (p=="" || p !~ /\//) return "/";
                                sub(/[^\/]*$/,"",p); if (p=="") p="/"; return p }
        function rslv(b, s){
          if (s ~ /^[A-Za-z][A-Za-z0-9+.-]*:\/\//) return s
          if (s ~ /^\/\//) return scheme(b) ":" s
          if (s ~ /^\//) return origin(b) s
          return origin(b) dirp(b) s
        }
        BEGIN{ print rslv(b, s) }')
      hop=$((hop+1))
    done
    rm -f "$_body"

    case "$code" in
      200|206|301|302) _okc=1 ;;
      *) _okc=0 ;;
    esac
    if [ "$_okc" = 1 ] && [ "$ispl" = 0 ]; then
      printf 'OK|%s|%s|%s|%s|%s|%s|%s\n' "$idx" "$key" "$ms" "$tm" "$code" "$kb" "$url" >> "$_sf"
      printf '%s|%s|%s|%s|%s|%s\n' "$idx" "$url" "$title" "$grp" "$ms" "$kb" >> "$_of"
      _fails=0
    elif [ "$firstok" = 1 ]; then
      printf 'FAILSEG|%s|%s|%s|%s|%s|%s|%s\n' "$idx" "$key" "$ms" "$tm" "${code:-000}" "$kb" "$url" >> "$_sf"
      _fails=0
    else
      case "$code" in
        403|404|410)
          printf 'FAIL|%s|%s|%s|%s|%s|%s|%s\n' "$idx" "$key" "$ms" "$tm" "$code" "$kb" "$url" >> "$_sf"
          _fails=0 ;;
        *)
          printf 'FAIL|%s|%s|%s|%s|%s|%s|%s\n' "$idx" "$key" "$ms" "$tm" "${code:-000}" "$kb" "$url" >> "$_sf"
          _fails=$((_fails+1))
          [ "$_fails" -ge "$FAIL_BREAK" ] && _skip=1 ;;
      esac
    fi
    nap "$(rnd "$JITTER")"
  done < "$_tf"
}

# ---------- 心跳 ----------
heartbeat() {
  _n=0
  while :; do
    _n=$((_n+1))
    { echo "# speedtest_raw.log  v10  快照 $(date '+%Y-%m-%d %H:%M:%S')"
      echo "# 列: 状态|序号|站点|首字节ms|总耗时ms|HTTP码|KB/s|URL"
      cat "$T"/sh.* 2>/dev/null
    } > "$T/raw.snap"
    mv -f "$T/raw.snap" "$RAW" 2>/dev/null
    _done=$(grep -c '^[A-Z][A-Z_]*|' "$RAW" 2>/dev/null)
    echo "[进度] $(date '+%T')  已测 ${_done:-0} / $TOTAL 条"
    if [ $((_n % M3U_EVERY)) -eq 0 ]; then
      gen_m3u "$T/out.snap" "$T/txt.snap"
      mv -f "$T/out.snap" "$OUT" 2>/dev/null
      mv -f "$T/txt.snap" "$OUTTXT" 2>/dev/null
    fi
    sleep "$PROGRESS"
  done
}
heartbeat &
HB=$!

# ---------- 启动 ----------
IDX=0
while [ "$IDX" -lt "$CONC" ]; do
  if [ -s "$T/ch.$IDX" ]; then
    run_channel "$T/ch.$IDX" "$T/sh.$IDX" "$T/ok.$IDX" "$IDX" &
    _pids="$_pids $!"
  fi
  IDX=$((IDX+1))
done

for _p in $_pids; do wait "$_p" 2>/dev/null; done
kill "$HB" 2>/dev/null; wait "$HB" 2>/dev/null
HB=""

# ---------- 收尾 ----------
{ echo "# speedtest_raw.log  v10  完成于 $(date '+%Y-%m-%d %H:%M:%S')"
  echo "# 列: 状态|序号|站点|首字节ms|总耗时ms|HTTP码|KB/s|URL"
  cat "$T"/sh.* 2>/dev/null
} > "$T/raw.final"
mv -f "$T/raw.final" "$RAW"

# ---------- 更新增量缓存 ----------
if [ "$CACHE_TTL" -gt 0 ] && [ "$DRYRUN" != 1 ]; then
  NOWC=$(date +%s)
  : > "$T/cache.new"
  # 用 ENT 补齐 名称/分组; 只记"实测通过"的条目。
  # 失败/切片失败一律不入缓存 —— 下次测速必须重新验证, 避免一次抽风锁死一批源
  awk -F'|' -v now="$NOWC" -v OUTF="$T/cache.new" '
    FNR==NR { g[$1]=$4; t[$1]=$3; next }
    /^OK\|/ {
      printf "%s|%s|%s|%s|%s|%s|%s\n", now, $1, $4, $7, g[$2], t[$2], $8 > OUTF
    }
  ' "$ENT" "$RAW"
  : > "$T/cache.merged"
  { [ -f "$CACHE" ] && cat "$CACHE"; cat "$T/cache.new"; } | awk -F'|' -v now="$NOWC" -v prune=$((60 * 86400)) '
    { ts = $1 + 0
      if (ts < now - prune) next
      k = $5 "|" $6 "|" $7
      if (!(k in bt) || ts > bt[k]) { bt[k] = ts; row[k] = $0 }
    }
    END { for (k in row) print row[k] }
  ' > "$T/cache.merged"
  [ -s "$T/cache.merged" ] && mv -f "$T/cache.merged" "$CACHE"
fi

# ---------- 熔断记账: 连续 FUSE_DATES 次测速都熔断的站点 -> 自动黑名单 ----------
FUSE_TODAY=0
NEWBL=0
if [ "$DRYRUN" != 1 ]; then
  _today=$(date '+%Y-%m-%d')
  awk -F'|' '/^SKIP_HOST\|/ { print $3 }' "$RAW" 2>/dev/null | sort -u > "$T/fuse.today"
  FUSE_TODAY=$(awk -v n=0 'END{print NR+0}' "$T/fuse.today")
  if [ "$FUSE_TODAY" -gt 0 ]; then
    # 本次运行日期只记一次
    grep -qxF "$_today" "$RUNDB" 2>/dev/null || echo "$_today" >> "$RUNDB"
    # 今天熔断的站点逐个登记(同一天不重复写)
    while IFS= read -r _k; do
      [ -z "$_k" ] && continue
      grep -qxF "$_today|$_k" "$FUSE_DB" 2>/dev/null || echo "$_today|$_k" >> "$FUSE_DB"
    done < "$T/fuse.today"
    # 只留最近 2000 行, 防止无限增长
    [ -s "$FUSE_DB" ] && tail -n 2000 "$FUSE_DB" > "$T/fuse.db" && mv -f "$T/fuse.db" "$FUSE_DB"
  fi
  # 最近 N 次运行日期
  tail -n "$FUSE_DATES" "$RUNDB" 2>/dev/null > "$T/last.dates"
  _nd=$(awk 'END{print NR+0}' "$T/last.dates")
  if [ "$_nd" -ge "$FUSE_DATES" ] && [ -s "$FUSE_DB" ]; then
    awk -F'|' -v N="$_nd" '
      FNR==NR { d[$0]=1; next }
      { if ($1 in d) c[$2]++ }
      END { for (k in c) if (c[k] >= N) print k }
    ' "$T/last.dates" "$FUSE_DB" | sort -u > "$T/newbl"
    NEWBL=$(awk 'END{print NR+0}' "$T/newbl")
    if [ "$NEWBL" -gt 0 ]; then
      if [ ! -s "$AUTOBL" ]; then
        echo "# 自动黑名单: 连续 $FUSE_DATES 次测速熔断的站点, 由测速脚本自动维护" > "$AUTOBL"
        echo "# 格式: 每行一个站点键 host:port(- 表示默认端口); 想恢复就删掉对应行" >> "$AUTOBL"
      fi
      while IFS= read -r _k; do
        [ -z "$_k" ] && continue
        grep -qxF "$_k" "$AUTOBL" 2>/dev/null || echo "$_k" >> "$AUTOBL"
      done < "$T/newbl"
    fi
  fi
fi

gen_m3u "$T/out.final" "$T/txt.final"
mv -f "$T/out.final" "$OUT"
mv -f "$T/txt.final" "$OUTTXT"

_ok=$(grep -c '^OK|' "$RAW")
_fs=$(grep -c '^FAILSEG|' "$RAW")
_mc=$(grep -c '^MC|' "$RAW")
_fl=$(grep -c '^FAIL|' "$RAW")
_sk=$(grep -c '^SKIP_HOST|' "$RAW")
_ch=$(grep -c '^CACHE|' "$RAW")
_cf=$(grep -c '^CACHEF|' "$RAW")
echo "----------------------------------------"
echo "完成时间 : $(date '+%Y-%m-%d %H:%M:%S')"
echo "可用(实测): $_ok"
echo "缓存复用 : $_ch  (条目未变, 沿用上次可用结果, 已入列表)"
echo "缓存失效 : $_cf  (条目未变, 沿用上次失效结论, 未重测)"
echo "可用合计 : $(( _ok + _ch ))"
echo "切片失败 : $_fs  (播列表可读, 首个切片取不到)"
echo "组播免测 : $_mc"
echo "失效     : $_fl"
echo "熔断跳过 : $_sk"
echo "本次熔断站点 : $FUSE_TODAY   新增黑名单 : $NEWBL   黑名单剔除 : $AUTOBL_N"
echo "合计     : $(( _ok + _fs + _mc + _fl + _sk + _ch + _cf )) / $TOTAL_ALL"
echo "输出     : $OUT"
echo "输出txt  : $OUTTXT"
if [ "$KEEP_TMP" = 1 ]; then echo "临时目录 : $T (已保留)"
else rm -rf "$T"; fi

