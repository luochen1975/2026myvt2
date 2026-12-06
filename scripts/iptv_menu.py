#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPTV 清单整合器 v5.0

职责：读取 sources.txt → 合并 → 剔黑名单 → 套用 rules.yaml → 按 menu.yaml 组装两级菜单
      （#group# / #genre#）→ 按地址去重 → 输出 txt / m3u。
      默认不测速（force_mode: skip），需要测速时在 rules.yaml 里改成 smart / direct。

关键文件：
  config/sources.txt   订阅地址
  config/rules.yaml    重命名 / 分组 / 运行参数
  config/blacklist.txt 黑名单关键词
  config/menu.yaml     两级菜单模板（用 --dump-menu 生成，改这个即可）

命令：
  python3 iptv_menu.py                             正常生成
  python3 iptv_menu.py --dump-menu                  导出菜单模板 config/menu.yaml
  python3 iptv_menu.py --convert a.txt              转成同名 .m3u
  python3 iptv_menu.py --convert a.m3u --out b.txt  指定输出
  python3 iptv_menu.py --check-proxy                代理体检
"""
import asyncio
import copy
import importlib
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit


def _die(msg, code=1):
    print("\n[FATAL] " + msg, file=sys.stderr)
    sys.exit(code)


# ====================== 依赖自举 ======================
# (模块名, opkg 包名, pip 包名, 是否必需)
DEPS = [
    ("aiohttp", "python3-aiohttp", "aiohttp>=3.9.0", True),
    ("yaml", "python3-yaml", "PyYAML>=6.0", True),
    ("pypinyin", "python3-pypinyin", "pypinyin>=0.49.0", False),
]


def env_hint():
    """轻量环境判断，供依赖安装选择安装路径（正式判断见 detect_environment）。"""
    if os.getenv("GITHUB_ACTIONS") == "true":
        return "github"
    if Path("/etc/openwrt_release").exists():
        return "router"
    uname_info = (platform.uname().release + " " + platform.uname().version).lower()
    if any(x in uname_info for x in ["openwrt", "istoreos", "immortalwrt", "lede", "pandora"]):
        return "router"
    return "pc"


def _run_cmd(cmd, timeout=180):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        return r.returncode == 0, out[-500:]
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def _has_module(name):
    try:
        importlib.invalidate_caches()
        importlib.import_module(name)
        return True
    except Exception:
        return False


def _pip_install(spec):
    base = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    msg = ""
    for extra in ([], ["--user"], ["--break-system-packages"]):
        ok, msg = _run_cmd(base + extra + [spec], timeout=240)
        if ok:
            return True, msg
    ok, msg = _run_cmd(["pip3", "install", "--quiet", spec], timeout=240)
    return ok, msg


def _opkg_install(pkg):
    _run_cmd(["opkg", "update"], timeout=120)
    return _run_cmd(["opkg", "install", pkg], timeout=180)


def _install_dep(mod, opkg_pkg, pip_spec):
    env = env_hint()
    print("[DEPS] 缺少 %s（环境 %s），开始自动安装..." % (mod, env))
    if env == "router":
        ok, _msg = _opkg_install(opkg_pkg)
        if ok and _has_module(mod):
            print("[DEPS] opkg 安装成功: %s" % opkg_pkg)
            return True
        print("[DEPS] opkg 未成功，改用 pip")
    ok, msg = _pip_install(pip_spec)
    if ok and _has_module(mod):
        print("[DEPS] pip 安装成功: %s" % pip_spec)
        return True
    print("[DEPS] 自动安装 %s 失败: %s" % (mod, msg))
    return False


def bootstrap_deps():
    env = env_hint()
    for mod, opkg_pkg, pip_spec, required in DEPS:
        if _has_module(mod):
            continue
        if _install_dep(mod, opkg_pkg, pip_spec):
            continue
        if required:
            hint = {
                "github": "pip install -r requirements.txt",
                "router": "opkg install %s" % opkg_pkg,
                "pc": "pip install %s" % pip_spec,
            }.get(env, "pip install %s" % pip_spec)
            _die("缺少必需依赖 %s 且自动安装失败。\n手动执行：%s" % (mod, hint))
        print("[DEPS] 可选依赖 %s 未安装，排序退化为字符序（不影响生成）" % mod)


bootstrap_deps()


try:
    import aiohttp
except Exception as e:
    _die("无法 import aiohttp（%s）。\n路由上执行：opkg update && opkg install python3-aiohttp" % e)

try:
    import yaml
except Exception as e:
    _die("无法 import yaml（%s）。\n路由上执行：opkg update && opkg install python3-yaml" % e)


# ====================== 排序基础 ======================
def _natural_key(text):
    return tuple(
        int(p) if p.isdigit() else p.lower()
        for p in re.split(r"(\d+)", str(text))
    )


try:
    from pypinyin import lazy_pinyin, Style

    def pinyin_key(text: str):
        return tuple(lazy_pinyin(str(text), style=Style.NORMAL))
except ImportError:
    def pinyin_key(text: str):
        return _natural_key(text)


PROVINCE_CAPITAL = {
    "北京": "北京", "天津": "天津", "上海": "上海", "重庆": "重庆",
    "河北": "石家庄", "山西": "太原", "辽宁": "沈阳", "吉林": "长春",
    "黑龙江": "哈尔滨", "江苏": "南京", "浙江": "杭州", "安徽": "合肥",
    "福建": "福州", "江西": "南昌", "山东": "济南", "河南": "郑州",
    "湖北": "武汉", "湖南": "长沙", "广东": "广州", "海南": "海口",
    "四川": "成都", "贵州": "贵阳", "云南": "昆明", "陕西": "西安",
    "甘肃": "兰州", "青海": "西宁", "台湾": "台北",
    "内蒙古": "呼和浩特", "广西": "南宁", "西藏": "拉萨",
    "宁夏": "银川", "新疆": "乌鲁木齐",
}

PROVINCIAL_STATION_KW = (
    "卫视", "省级", "新闻综合", "综合频道",
    "钱江", "经视", "民生休闲", "之江纪录", "教科影视",
)

# 副省级市：排在省会之后、普通地市之前
SUBNATIONAL_CITIES = (
    "哈尔滨", "长春", "沈阳", "大连", "济南", "青岛", "南京", "宁波",
    "杭州", "厦门", "武汉", "广州", "深圳", "成都", "西安",
)

PINYIN_MAP = {
    "北京": "beijing", "天津": "tianjin", "河北": "hebei", "山西": "shanxi",
    "内蒙古": "neimenggu", "辽宁": "liaoning", "吉林": "jilin", "黑龙江": "heilongjiang",
    "上海": "shanghai", "江苏": "jiangsu", "浙江": "zhejiang", "安徽": "anhui",
    "福建": "fujian", "江西": "jiangxi", "山东": "shandong", "河南": "henan",
    "湖北": "hubei", "湖南": "hunan", "广东": "guangdong", "广西": "guangxi",
    "海南": "hainan", "重庆": "chongqing", "四川": "sichuan", "贵州": "guizhou",
    "云南": "yunnan", "西藏": "xizang", "陕西": "shaanxi", "甘肃": "gansu",
    "青海": "qinghai", "宁夏": "ningxia", "新疆": "xinjiang",
    "台湾": "taiwan", "香港": "xianggang", "澳门": "aomen", "港澳台": "gangaotai",
    "体育": "tiyu", "纪录": "jilu", "少儿": "shaoer", "音乐": "yinyue",
    "广播": "guangbo", "影视": "yingshi", "新闻": "xinwen", "戏曲": "xiqu",
    "生活": "shenghuo", "教育": "jiaoyu", "军事": "junshi", "精彩": "jingcai",
    "直播": "zhibo", "未分类": "weifenlei", "其他": "qita",
    "其他卫视": "qitaweishi", "NewTviHOT": "newtvihot",
}


def _is_provincial_station(name: str, prov: str) -> bool:
    n = str(name)
    if any(kw in n for kw in PROVINCIAL_STATION_KW):
        return True
    if prov and n.startswith(prov):
        capital = PROVINCE_CAPITAL.get(prov, "")
        if capital and capital in n and prov not in ("北京", "上海", "天津", "重庆"):
            return False
        return True
    return False


def _local_name_rank(group: str, name: str):
    """地方二级内排序：省台(0) → 省会(1) → 副省级市(2) → 其它拼音(3)。"""
    g = str(group)
    n = str(name)
    if ">" not in g:
        return (0,)  # 不抢在央视台号排序前面
    prov = g.split(">", 1)[1].replace("县市区", "").strip()
    if _is_provincial_station(n, prov):
        return (0, pinyin_key(n))
    capital = PROVINCE_CAPITAL.get(prov, "")
    if capital and capital in n:
        return (1, pinyin_key(n))
    if any(c in n for c in SUBNATIONAL_CITIES):
        return (2, pinyin_key(n))
    return (3, pinyin_key(n))


# ====================== 内置地理关键词表 ======================
GEO_PROV_CITY = {
    "浙江省": {
        "alias": ["浙江"],
        "city_alias": ["杭州", "宁波", "温州", "嘉兴", "湖州", "绍兴", "金华", "衢州", "舟山", "台州", "丽水"],
    },
    "江苏省": {
        "alias": ["江苏"],
        "city_alias": ["南京", "无锡", "徐州", "常州", "苏州", "南通", "连云港", "淮安", "盐城", "扬州", "镇江", "泰州", "宿迁"],
    },
    "上海市": {"alias": ["上海"], "city_alias": []},
    "北京市": {"alias": ["北京"], "city_alias": []},
    "广东省": {
        "alias": ["广东"],
        "city_alias": [
            "广州", "深圳", "珠海", "汕头", "佛山", "韶关", "湛江", "肇庆", "江门", "茂名",
            "惠州", "梅州", "汕尾", "河源", "阳江", "清远", "东莞", "中山", "潮州", "揭阳", "云浮",
        ],
    },
    "山东省": {
        "alias": ["山东"],
        "city_alias": [
            "济南", "青岛", "淄博", "枣庄", "东营", "烟台", "潍坊", "济宁", "泰安", "威海",
            "日照", "临沂", "德州", "聊城", "滨州", "菏泽",
        ],
    },
    "河南省": {
        "alias": ["河南"],
        "city_alias": [
            "郑州", "开封", "洛阳", "平顶山", "安阳", "鹤壁", "新乡", "焦作", "濮阳", "许昌",
            "漯河", "三门峡", "南阳", "商丘", "信阳", "周口", "驻马店",
        ],
    },
    "四川省": {
        "alias": ["四川"],
        "city_alias": [
            "成都", "自贡", "攀枝花", "泸州", "德阳", "绵阳", "广元", "遂宁", "内江", "乐山",
            "南充", "眉山", "宜宾", "广安", "达州", "雅安", "巴中", "资阳",
        ],
    },
    "内蒙古自治区": {
        "alias": ["内蒙", "内蒙古"],
        "city_alias": ["呼和浩特", "包头", "乌海", "赤峰", "通辽", "鄂尔多斯", "呼伦贝尔", "巴彦淖尔", "乌兰察布"],
    },
    "新疆维吾尔自治区": {
        "alias": ["新疆"],
        "city_alias": ["乌鲁木齐", "克拉玛依", "吐鲁番", "哈密"],
    },
    "安徽省": {
        "alias": ["安徽"],
        "city_alias": [
            "合肥", "芜湖", "蚌埠", "淮南", "马鞍山", "淮北", "铜陵", "安庆", "黄山", "滁州",
            "阜阳", "宿州", "六安", "亳州", "池州", "宣城",
        ],
    },
    "陕西省": {
        "alias": ["陕西"],
        "city_alias": ["西安", "宝鸡", "咸阳", "铜川", "渭南", "延安", "汉中", "榆林", "安康", "商洛"],
    },
    "河北省": {
        "alias": ["河北"],
        "city_alias": ["石家庄", "唐山", "秦皇岛", "邯郸", "邢台", "保定", "张家口", "承德", "沧州", "廊坊", "衡水"],
    },
    "辽宁省": {
        "alias": ["辽宁"],
        "city_alias": [
            "沈阳", "大连", "鞍山", "抚顺", "本溪", "丹东", "锦州", "营口", "阜新", "辽阳",
            "盘锦", "铁岭", "朝阳", "葫芦岛",
        ],
    },
    "湖北省": {
        "alias": ["湖北"],
        "city_alias": ["武汉", "黄石", "十堰", "宜昌", "襄阳", "鄂州", "荆门", "孝感", "荆州", "黄冈", "咸宁", "随州"],
    },
    "吉林省": {
        "alias": ["吉林"],
        "city_alias": ["长春", "吉林市", "四平", "辽源", "通化", "白山", "松原", "白城"],
    },
    "广西壮族自治区": {
        "alias": ["广西"],
        "city_alias": [
            "南宁", "柳州", "桂林", "梧州", "北海", "防城港", "钦州", "贵港", "玉林", "百色",
            "贺州", "河池", "来宾", "崇左",
        ],
    },
    "海南省": {"alias": ["海南"], "city_alias": ["海口", "三亚", "三沙", "儋州"]},
    "云南省": {
        "alias": ["云南"],
        "city_alias": [
            "昆明", "曲靖", "玉溪", "保山", "昭通", "丽江", "普洱", "临沧", "楚雄", "红河",
            "文山", "西双版纳", "大理", "德宏", "怒江", "迪庆",
        ],
    },
    "天津市": {"alias": ["天津"], "city_alias": []},
    "湖南省": {
        "alias": ["湖南"],
        "city_alias": [
            "长沙", "株洲", "湘潭", "衡阳", "邵阳", "岳阳", "常德", "张家界", "益阳", "郴州",
            "永州", "怀化", "娄底",
        ],
    },
    "山西省": {
        "alias": ["山西"],
        "city_alias": ["太原", "大同", "阳泉", "长治", "晋城", "朔州", "晋中", "运城", "忻州", "临汾", "吕梁"],
    },
    "宁夏回族自治区": {
        "alias": ["宁夏"],
        "city_alias": ["银川", "石嘴山", "吴忠", "固原", "中卫"],
    },
    "甘肃省": {
        "alias": ["甘肃"],
        "city_alias": [
            "兰州", "嘉峪关", "金昌", "白银", "天水", "武威", "张掖", "平凉", "酒泉", "庆阳",
            "定西", "陇南",
        ],
    },
    "福建省": {
        "alias": ["福建"],
        "city_alias": ["福州", "厦门", "莆田", "三明", "泉州", "漳州", "南平", "龙岩", "宁德"],
    },
    "江西省": {
        "alias": ["江西"],
        "city_alias": ["南昌", "景德镇", "萍乡", "九江", "新余", "鹰潭", "赣州", "吉安", "宜春", "抚州", "上饶"],
    },
    "贵州省": {
        "alias": ["贵州"],
        "city_alias": ["贵阳", "六盘水", "遵义", "安顺", "毕节", "铜仁", "黔东南", "黔南", "黔西南"],
    },
    "黑龙江省": {
        "alias": ["黑龙江"],
        "city_alias": [
            "哈尔滨", "齐齐哈尔", "鸡西", "鹤岗", "双鸭山", "大庆", "伊春", "佳木斯", "七台河",
            "牡丹江", "黑河", "绥化",
        ],
    },
    "青海省": {"alias": ["青海"], "city_alias": ["西宁"]},
    "西藏自治区": {"alias": ["西藏"], "city_alias": ["拉萨"]},
    "重庆市": {"alias": ["重庆"], "city_alias": []},
}

COUNTY_MARK = ("区", "县", "自治县", "县级市", "特区", "林区", "旗", "自治旗")
geo_debug = False


def _short_prov(prov_full: str) -> str:
    s = str(prov_full)
    for suffix in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "省", "市"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    return s


def classify_geo_channel(channel_name: str) -> str:
    name = str(channel_name)
    hit_prov_full = None
    has_city_hit = False
    has_county_hit = any(k in name for k in COUNTY_MARK)
    for prov_full, info in GEO_PROV_CITY.items():
        aliases = info.get("alias") or []
        cities = info.get("city_alias") or []
        if any(a in name for a in aliases):
            hit_prov_full = prov_full
            has_city_hit = any(c in name for c in cities)
            break
        if any(c in name for c in cities):
            hit_prov_full = prov_full
            has_city_hit = True
            break
    if hit_prov_full is None:
        return "未分类"
    short = _short_prov(hit_prov_full)
    if has_county_hit and not has_city_hit:
        return "地方2>%s县市区" % short
    return "地方>%s" % short


def load_geo_overrides():
    """把 config/geo.yaml 叠加到内置地理表上：provinces 覆盖/新增，remove 删省，
    county_mark 整体替换。文件不存在就纯用内置表。"""
    if not GEO_FILE.exists():
        return 0
    try:
        with open(GEO_FILE, encoding="utf-8", errors="ignore") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        print("[WARN] 解析 %s 失败，地理表按内置值：%s" % (GEO_FILE, e))
        return 0
    if not isinstance(data, dict):
        print("[WARN] %s 顶层应为字典，忽略" % GEO_FILE)
        return 0

    changed = 0
    provs = data.get("provinces") or {}
    if isinstance(provs, dict):
        for prov, info in provs.items():
            if not isinstance(info, dict):
                continue
            prov = str(prov).strip()
            if not prov:
                continue
            GEO_PROV_CITY[prov] = {
                "alias": [str(x) for x in (info.get("alias") or []) if str(x).strip()],
                "city_alias": [str(x) for x in (info.get("city_alias") or []) if str(x).strip()],
            }
            changed += 1

    for prov in (data.get("remove") or []):
        if GEO_PROV_CITY.pop(str(prov).strip(), None) is not None:
            changed += 1

    marks = data.get("county_mark")
    if isinstance(marks, list) and any(str(x).strip() for x in marks):
        global COUNTY_MARK
        COUNTY_MARK = tuple(str(x).strip() for x in marks if str(x).strip())
        changed += 1

    return changed


def init_geo_auto_group(debug=False) -> bool:
    global geo_debug
    geo_debug = debug
    n = load_geo_overrides()
    if n:
        print("[GEO-INFO] 内置关键词地理分组 + %s 覆盖 %d 项（共 %d 个省）"
              % (GEO_FILE.name, n, len(GEO_PROV_CITY)))
    else:
        print("[GEO-INFO] 使用内置关键词地理分组（共 %d 个省），无外部覆盖" % len(GEO_PROV_CITY))
    return True


def apply_auto_geo_group(channels, enabled: bool):
    if not enabled:
        print("[GEO-INFO] 自动地理分组配置关闭，跳过")
        return
    for ch in channels:
        g_orig = ch.get("group", "")
        if g_orig != "未分类":
            if geo_debug:
                print("[GEO-SKIP] %s 已有分组 %s，不覆盖" % (ch["name"], g_orig))
            continue
        new_group = classify_geo_channel(ch["name"])
        ch["group"] = new_group
        if geo_debug:
            print("[GEO-MATCH] %s → %s" % (ch["name"], new_group))


# ====================== 两级菜单模板 ======================
GROUP_L1 = "#group#"
GROUP_L2 = "#genre#"
SYM_RE = re.compile(r"[☘🍀🐎]\ufe0f?")
# 源分组名前的装饰标记：❤️📺🔥⭐▶ 等 emoji/符号，整合前先剥掉
MARK_RE = re.compile(
    "[\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff"
    "\U0001f000-\U0001faff\ufe0e\ufe0f\u200d]"
)


def strip_sym(text) -> str:
    return SYM_RE.sub("", str(text or "")).strip()


def strip_marks(text) -> str:
    """去掉分组名里的 ❤️📺 等装饰标记，只留文字与 > 层级。"""
    s = MARK_RE.sub("", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _menu_group(text) -> str:
    """菜单项清洗：去逗号/引号/标记/换行，空值归 未分类。"""
    s = str(text or "").replace(",", " ").replace("，", " ")
    s = s.replace('"', " ")
    s = re.sub(r"(?i)#group#|#genre#", " ", s)
    s = re.sub(r"[#\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or "未分类"


DEFAULT_MENU = {
    "prefix": "❤️",
    "symbols": ["☘️", "🐎"],
    "symbol_scope": "per_menu",
    "fallback": "其他",
    "flat_l2": True,
    "menus": [
        {"name": "精彩", "group": ["精彩"], "mode": "flat"},
        {"name": "央视", "group": ["央视"],
         "name_any": ["CCTV", "央视", "CGTN", "中央电视"],
         "mode": "flat", "sort": "cctv"},
        {"name": "卫视", "group": ["卫视"], "name_any": ["卫视"], "mode": "flat"},
        {"name": "港澳台", "group": ["港澳台"],
         "name_any": ["香港", "澳门", "台湾", "港台", "凤凰", "翡翠", "TVB",
                      "中天", "东森", "三立", "民视", "台视", "华视", "中视", "ViuTV"],
         "mode": "flat"},
        {"name": "地方", "group": ["地方>", "地方2>"], "mode": "region", "last": "未分类"},
        {"name": "NewTviHOT", "group": ["NewTviHOT", "其他>NewTviHOT"], "mode": "flat"},
        {"name": "其他", "group": ["其他"], "mode": "pick",
         "sub_order": ["直播", "音乐", "广播"], "last": "未分类"},
    ],
}

MENU_CONF = None


def dump_menu_cmd(argv):
    if MENU_FILE.exists() and "--force" not in argv:
        print("模板已存在: %s\n要覆盖请加 --force" % MENU_FILE)
        return
    MENU_FILE.parent.mkdir(parents=True, exist_ok=True)
    MENU_FILE.write_text(
        yaml.safe_dump(DEFAULT_MENU, allow_unicode=True, sort_keys=False, indent=2),
        encoding="utf-8",
    )
    print("已导出菜单模板: %s" % MENU_FILE)


def load_menu():
    global MENU_CONF
    if MENU_CONF is not None:
        return MENU_CONF
    data = None
    if MENU_FILE.exists():
        try:
            data = yaml.safe_load(MENU_FILE.read_text(encoding="utf-8", errors="ignore")) or {}
            print("[MENU] 读取模板: %s" % MENU_FILE)
        except Exception as e:
            print("[WARN] menu.yaml 解析失败(%s)，改用内置模板" % e)
            data = None
    else:
        print("[MENU] 未找到 %s，使用内置模板（执行 --dump-menu 可生成可编辑文件）" % MENU_FILE)
    if not isinstance(data, dict) or not data.get("menus"):
        data = copy.deepcopy(DEFAULT_MENU)
    menus = [m for m in data.get("menus", []) if isinstance(m, dict) and m.get("name")]
    if not menus:
        _die("menu.yaml 里没有有效的 menus 项")
    MENU_CONF = {
        "prefix": str(data.get("prefix") or ""),
        "symbols": [str(s) for s in (data.get("symbols") or ["☘️", "🐎"])],
        "symbol_scope": str(data.get("symbol_scope") or "per_menu").lower(),
        "fallback": str(data.get("fallback") or "其他"),
        "flat_l2": bool(data.get("flat_l2", True)),
        "menus": menus,
    }
    print("[MENU] 一级顺序: %s" % " → ".join(MENU_CONF["prefix"] + str(m["name"]) for m in menus))
    return MENU_CONF


def _hit_group(group, key):
    return bool(key) and (group == key or group.startswith(key))


def _sub_of(m, ch):
    g = str(ch.get("group", "")).strip()
    mode = str(m.get("mode") or "flat").lower()
    last = str(m.get("last") or "") or None
    if mode == "region":
        for pfx in ("地方2>", "地方>"):
            if g.startswith(pfx):
                r = strip_sym(g.split(">", 1)[1]).replace("县市区", "").strip()
                return r or last
        return last
    if mode == "pick":
        if ">" in g:
            sub = strip_sym(g.split(">", 1)[1]).strip()
            if sub:
                return sub
        return last
    return None


def menu_of(ch):
    """单条频道 → (一级菜单, 二级菜单或 None)。模板顺序即归属优先级。"""
    mc = load_menu()
    prefix = mc["prefix"]
    g = str(ch.get("group", "")).strip()
    raw_g = str(ch.get("origin_group", "") or g).strip()
    n = str(ch.get("name", ""))
    n_low = n.lower()

    # ① 已是成品层级（互转回读），直接拆，不再重映射
    #    用原始分组判断：源里的 ❤️ 已被剥掉，只有回读自家产物时才带 prefix
    for m in mc["menus"]:
        full = prefix + str(m["name"])
        if raw_g == full or raw_g.startswith(full + ">"):
            l1, _, l2 = raw_g.partition(">")
            sub = strip_marks(strip_sym(l2)).strip()
            if sub and sub != strip_marks(strip_sym(l1)).strip():
                return l1.strip(), sub
            return l1.strip(), None

    # ② 先按 group 匹配（group 明确的优先，避免「广东卫视」被台名抢进卫视）
    for m in mc["menus"]:
        if any(_hit_group(g, str(k)) for k in (m.get("group") or [])):
            return prefix + str(m["name"]), _sub_of(m, ch)

    # ③ group 匹配不到时，再按台名匹配
    for m in mc["menus"]:
        if any(str(k).lower() in n_low for k in (m.get("name_any") or [])):
            return prefix + str(m["name"]), _sub_of(m, ch)

    # ④ 兜底：按台名推断地方省份，其余进 fallback
    region = next((m for m in mc["menus"] if str(m.get("mode") or "").lower() == "region"), None)
    if region is not None:
        geo = classify_geo_channel(n)
        if ">" in geo:
            r = geo.split(">", 1)[1].replace("县市区", "").strip()
            if r:
                return prefix + str(region["name"]), r
    return prefix + mc["fallback"], "未分类"


def _cctv_key(name):
    """CCTV-1…17 按台号；4K/8K/CGTN 等归后面按拼音。"""
    n = str(name)
    if re.search(r"(?i)(4K|8K|超高清)", n):
        return (1, 0, 0, pinyin_key(n))
    m = re.search(r"(?i)(?:CCTV|央视|中央电视台)[\s\-]*(\d+)(\+)?", n)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 17:
            if "欧洲" in n:
                var = 1
            elif "美洲" in n or "北美" in n:
                var = 2
            elif "亚洲" in n:
                var = 3
            else:
                var = 0
            return (0, num, var, 1 if m.group(2) else 0)
    return (1, 0, 0, pinyin_key(n))


def _sub_sort_key(name, m):
    if str(m.get("mode") or "").lower() == "region":
        base = name.replace("县市区", "")
        return (PINYIN_MAP.get(base, "zzz"), 1 if "县市区" in name else 0, name)
    order = [str(x) for x in (m.get("sub_order") or [])]
    last = str(m.get("last") or "")
    if last and name == last:
        return (9, 0, name)
    if name in order:
        return (1, order.index(name), name)
    return (2, PINYIN_MAP.get(name, "zzz"), name)


def build_menu(channels):
    """→ [(一级, 直属频道, [(二级裸名, 二级显示名, 频道列表), ...]), ...]"""
    mc = load_menu()
    prefix = mc["prefix"]
    order = [prefix + str(m["name"]) for m in mc["menus"]]
    by_name = dict(zip(order, mc["menus"]))

    tree = {}
    for ch in channels:
        l1, l2 = menu_of(ch)
        tree.setdefault(l1, {}).setdefault(l2, []).append(ch)
    for l1 in tree:
        if l1 not in order:
            order.append(l1)

    syms = mc["symbols"] or ["☘️", "🐎"]
    per_menu = mc["symbol_scope"] != "global"
    counter = 0
    result = []
    for l1 in order:
        subs = tree.get(l1)
        if not subs:
            continue
        m = by_name.get(l1) or {}
        subs = dict(subs)
        direct = subs.pop(None, [])
        direct.sort(key=lambda c: _cctv_key(c["name"]) if str(m.get("sort") or "") == "cctv"
                    else pinyin_key(c["name"]))
        items = []
        for bare, chs in subs.items():
            if str(m.get("mode") or "").lower() == "region":
                chs.sort(key=lambda c: (_local_name_rank("地方>" + bare.replace("县市区", ""), c["name"]),
                                        pinyin_key(c["name"])))
            else:
                chs.sort(key=lambda c: pinyin_key(c["name"]))
            items.append((bare, chs, _sub_sort_key(bare, m)))
        items.sort(key=lambda x: x[2])
        decorated = []
        for i, (bare, chs, _k) in enumerate(items):
            if per_menu:
                sym = syms[i % len(syms)]
            else:
                sym = syms[counter % len(syms)]
                counter += 1
            decorated.append((bare, sym + bare, chs))
        # 只有一级、没有二级的菜单：补一条同名二级并带上轮换符号，
        # 否则部分播放器（DIYP 类 txt）会整组不显示。
        if not decorated and direct and _flat_l2_on(m, mc):
            bare = _flat_l2_bare(l1)
            if bare:
                if per_menu:
                    sym = syms[0]
                else:
                    sym = syms[counter % len(syms)]
                    counter += 1
                decorated.append((bare, sym + bare, direct))
                direct = []
        result.append((l1, direct, decorated))
    return result


def _flat_l2_on(m, mc):
    """该一级是否要补同名二级：全局开关 + 单级开关。"""
    if not mc.get("flat_l2", True):
        return False
    v = m.get("flat_l2") if isinstance(m, dict) else None
    return not (v is not None and not v)


def _flat_l2_bare(l1):
    """一级名去掉 ❤️ 等标记后的裸名。"""
    bare = strip_marks(_menu_group(l1)).strip()
    return bare or _menu_group(l1)


def iter_menu(channels):
    for l1, direct, subs in build_menu(channels):
        yield l1, None, direct
        for bare, disp, chs in subs:
            yield l1, bare, chs


# ====================== 不测速直接保留 ======================
SPECIAL_KEEP_PREFIXES = [
    "http://[2409:8087:",
    "http://hwltc.tv.cdn.zj.chinamobile.com",
    "https://hwltc.tv.cdn.zj.chinamobile.com",
    "https://cdn6.cc.cd",
    "https://cdn.qd.je",
    "https://8.fast.hidns.vip",
    "https://cdn3.indevs.in",
    "http://cdn6.123.rr.kg",
    "https://cdn.123.rr.kg",
    "http://cdn3.123.rr.kg",
    "https://fast.hidns.vip",
    "http://38.64.72",
]
SKIP_SPEED_KEYWORDS = [
    "rtp://",
    "udp://",
    "cdn.qd.je",
    "cdn3.123.rr.kg",
    "cdn6.cc.cd",
    "cdn3.indevs.in",
    "211.72.174",
    "8.fast.hidns.vip",
    "my5353.com",
    "111.0.115.",
    "lotus.stingray.com",
    "38.64.72",
    "d2jc41c1shgcol.cloudfront.net",
    "b27a6dd8a86c3e4ba93fbae22aaaac64",
    "the-pet-collective-international",
    "81d1c38525014f39a1705b01e04d91c2",
    "ntd02.akamaized.net",
    "f13h.mine.nu",
    "live.wcetv.com",
]
STATS = {
    "done": 0,
    "direct_ok": 0,
    "proxy_only": 0,
    "dead": 0,
    "proxy_auth": 0,
    "special": 0,
}


def is_special_keep(url):
    url_lower = url.lower()
    return any(url_lower.startswith(prefix.lower()) for prefix in SPECIAL_KEEP_PREFIXES)


def is_skip_keyword(url):
    url_lower = url.lower()
    return any(kw in url_lower for kw in SKIP_SPEED_KEYWORDS)


def is_multicast(url):
    url_lower = url.lower()
    if url_lower.startswith(("rtp://", "udp://")):
        return True
    if "2409:8087" in url_lower or "[2409:" in url_lower:
        return True
    if "hwltc.tv.cdn.zj.chinamobile.com" in url_lower:
        return True
    return False


def should_skip_speed_test(url):
    return is_special_keep(url) or is_skip_keyword(url) or is_multicast(url)


# ====================== 路径 ======================
def locate_root():
    try:
        here = Path(__file__).resolve()
    except NameError:
        _die("检测不到 __file__，请把脚本存成文件再执行")
    for c in (here.parent, here.parent.parent, Path.cwd()):
        if (c / "config").is_dir():
            return c
    return here.parent


ROOT = locate_root()
CONFIG_DIR = ROOT / "config"
OUTPUT_DIR = ROOT / "output"
SOURCES_FILE = CONFIG_DIR / "sources.txt"
RULES_FILE = CONFIG_DIR / "rules.yaml"
BLACKLIST_FILE = CONFIG_DIR / "blacklist.txt"
WHITELIST_FILE = CONFIG_DIR / "keywords.txt"
GEO_FILE = CONFIG_DIR / "geo.yaml"
MENU_FILE = CONFIG_DIR / "menu.yaml"


SECTION_RE = re.compile(r"^#\s*@group\s+([A-Za-z0-9_-]+)", re.I)


def load_sources(path, section="github"):
    """sources.txt 可分成两段：#@group github（订阅源）与 #@group router（GitHub 产出）。

    没有分段标记时整份都算 github 段，旧文件不用改。
    """
    if not path.exists():
        return []
    sections = {}
    cur = None
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        m = SECTION_RE.match(s)
        if m:
            cur = m.group(1).lower()
            sections.setdefault(cur, [])
            continue
        if not s or s.startswith("#"):
            continue
        sections.setdefault(cur or "_default", []).append(s)
    if not sections:
        return []
    if all(k == "_default" for k in sections):
        return sections["_default"]
    return sections.get(section, [])


def load_list(path):
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def load_rules():
    if not RULES_FILE.exists():
        print("[WARN] 未找到 %s，按空规则继续" % RULES_FILE)
        return [], {}
    try:
        with open(RULES_FILE, encoding="utf-8", errors="ignore") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        print("[ERROR] 解析 rules.yaml 失败：%s，按空规则继续" % e)
        traceback.print_exc()
        return [], {}
    if not isinstance(data, dict):
        print("[ERROR] rules.yaml 顶层应为字典（rules: / settings:）")
        return [], {}
    rules = []
    for idx, r in enumerate(data.get("rules") or []):
        if not isinstance(r, dict) or "filter" not in r:
            print("[WARN] rules[%d] 缺 filter 字段，跳过：%r" % (idx, r))
            continue
        try:
            rules.append({
                "pattern": re.compile(r["filter"]),
                "exclude": re.compile(r["exclude"]) if r.get("exclude") else None,
                # url_filter：只看地址判断，比如 ls.qingting.fm 必然是电台
                "url_filter": re.compile(r["url_filter"]) if r.get("url_filter") else None,
                "rename": r.get("rename"),
                "replace": r.get("replace"),
                "group": r.get("group", "未分类"),
                "action": (r.get("action") or "").strip().lower(),
            })
        except re.error as e:
            print("[WARN] rules[%d] 正则 %r 编译失败：%s，跳过" % (idx, r.get("filter"), e))
    settings = data.get("settings") or {}
    if not isinstance(settings, dict):
        settings = {}
    if "force_mode" not in settings and data.get("force_mode") is not None:
        settings["force_mode"] = data.get("force_mode")
    return rules, settings


# ====================== 环境 ======================
def detect_environment():
    if os.getenv("GITHUB_ACTIONS") == "true":
        return "github"
    if Path("/etc/openwrt_release").exists():
        return "router"
    uname_info = (platform.uname().release + " " + platform.uname().version).lower()
    if any(x in uname_info for x in ["openwrt", "istoreos", "immortalwrt", "lede", "pandora"]):
        return "router"
    return "pc"


ENV_DEFAULTS = {
    "github": {
        "mode": "skip", "concurrency": 20, "timeout": 8, "enable_ffprobe": False,
        "request_delay": 0.05, "keep_unicast": 8, "keep_multicast": 5,
        "keep_skip_speed": 8, "auto_geo_group": False, "debug_geo": False,
    },
    "router": {
        "mode": "smart", "concurrency": 6, "timeout": 8, "enable_ffprobe": False,
        "request_delay": 0.25, "keep_unicast": 5, "keep_multicast": 3,
        "keep_skip_speed": 8, "auto_geo_group": False, "debug_geo": False,
    },
    "pc": {
        "mode": "smart", "concurrency": 16, "timeout": 6, "enable_ffprobe": True,
        "request_delay": 0.1, "keep_unicast": 6, "keep_multicast": 4,
        "keep_skip_speed": 8, "auto_geo_group": False, "debug_geo": False,
    },
}


def _clean_proxy(value):
    v = str(value or "").strip()
    if not v:
        return None
    if not v.lower().startswith(("http://", "https://")):
        print("[WARN] 代理 %r 不是 http:// 或 https:// 开头，已忽略" % v)
        return None
    return v


def get_runtime_config(user_settings):
    env = detect_environment()
    print("检测到运行环境: %s" % env)
    force_mode = str(user_settings.get("force_mode", "")).strip().lower()
    conf = ENV_DEFAULTS[env].copy()
    for k, v in user_settings.items():
        if v is not None and v != "":
            conf[k] = v
    if force_mode in ("skip", "direct", "smart"):
        conf["mode"] = force_mode
    elif force_mode:
        print("[WARN] 未知 force_mode: %r，按环境默认" % force_mode)
    probe_proxy = _clean_proxy(conf.get("proxy", ""))
    if conf["mode"] in ("direct", "skip"):
        probe_proxy = None
    conf["proxy"] = probe_proxy
    fetch_proxy = None
    if bool(conf.get("fetch_via_proxy", False)):
        fetch_proxy = probe_proxy
    conf["proxy_fetch"] = fetch_proxy
    conf["env"] = env
    conf.setdefault("mark_proxy_only", True)
    conf.setdefault("prefer_direct", True)
    conf.setdefault("keep_proxy_only", True)
    conf.setdefault("auto_geo_group", False)
    conf.setdefault("debug_geo", False)
    conf.setdefault("keep_skip_speed", 8)
    conf.setdefault("dedup_url", True)
    mode_desc = {
        "skip": "跳过测速（只做合并去重整合）",
        "direct": "纯直连测速",
        "smart": "智能测速（先直连，不足再代理）",
    }
    print("运行模式: %s → %s" % (conf["mode"], mode_desc.get(conf["mode"], conf["mode"])))
    print("拉取订阅: %s" % ("经代理 %s" % fetch_proxy if fetch_proxy else "直连"))
    print("测速补测代理: %s" % (probe_proxy if probe_proxy else "无"))
    print("自动地理分组: %s | geo调试: %s" % (
        "开启" if conf.get("auto_geo_group") else "关闭",
        "开启" if conf.get("debug_geo") else "关闭",
    ))
    print("按URL去重: %s" % ("开启" if conf.get("dedup_url") else "关闭"))
    return conf


# ====================== 解析 ======================
def parse_content(content):
    """同时支持两级菜单 txt（#group# / #genre#）与 M3U。"""
    channels = []
    cur_l1 = ""
    cur_l2 = ""
    lines = content.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        low = line.lower()
        head = line.split(",", 1)[0].strip()
        # ① 一级菜单：大分组
        if GROUP_L1 in low:
            cur_l1 = _menu_group(head) if head else ""
            cur_l2 = ""
            i += 1
            continue
        # ② 二级菜单：大分组下的分类（首行可能带 EPG，如 央视,#genre#,http://...）
        if GROUP_L2 in low:
            cur_l2 = _menu_group(head) if head else ""
            i += 1
            continue
        # ③ M3U 的 EXTINF 块
        if line.startswith("#EXTINF:"):
            name = line.split(",", 1)[1].strip() if "," in line else "Unknown"
            gm = re.search(r'group-title="([^"]*)"', line)
            raw_grp = gm.group(1).strip() if gm else ""
            if not raw_grp:
                raw_grp = combine_menu(cur_l1, cur_l2)
            grp = strip_marks(raw_grp) or raw_grp
            i += 1
            while i < len(lines):
                cand = lines[i].strip()
                if not cand or cand.startswith("#"):
                    i += 1
                    continue
                url = cand.split("#", 1)[0].split("$", 1)[0].strip()
                if re.match(r"(?i)^(https?|rtp|udp|igmp|rtsp|rtmp|mms):", url):
                    channels.append({"name": name, "url": url,
                                     "group": grp, "origin_group": raw_grp})
                i += 1
                break
            continue
        if line.startswith("#"):
            i += 1
            continue
        # ④ 频道行，归属当前二级分类
        if "," in line:
            parts = line.split(",", 1)
            if len(parts) == 2 and re.match(r"(?i)^(https?|rtp|udp|igmp|rtsp|rtmp|mms):", parts[1].strip()):
                raw_grp = combine_menu(cur_l1, cur_l2, keep_marks=True)
                grp = strip_marks(raw_grp) or raw_grp
                channels.append({
                    "name": parts[0].strip(),
                    "url": parts[1].strip().split("#", 1)[0].split("$", 1)[0].strip(),
                    "group": grp,
                    "origin_group": raw_grp,
                })
        i += 1
    return channels


def combine_menu(l1, l2, keep_marks=False):
    a = _menu_group(l1) if str(l1 or "").strip() else ""
    b = _menu_group(l2) if str(l2 or "").strip() else ""
    if not keep_marks:
        a = strip_marks(a)
        b = strip_marks(b)
    if not a:
        return b or "未分类"
    if not b or strip_marks(a) == strip_marks(b):
        return a
    return a + ">" + b


def _hit_any(text, words):
    if not words:
        return False
    low = str(text).lower()
    return any(str(w).lower() in low for w in words if str(w).strip())


def filter_by_blacklist(channels, blacklist, whitelist=None):
    """黑名单优先剔除；白名单命中的频道豁免（白名单只做保护，从不用于"只保留"）。"""
    if not blacklist:
        return channels
    result = []
    for ch in channels:
        text = ch["name"] + " " + ch["url"]
        if _hit_any(text, whitelist) or not _hit_any(text, blacklist):
            result.append(ch)
    return result


def _keep_res(origin, new):
    """改名时保留 4K/8K 标记：北京卫视4K 不能变成北京卫视。"""
    mres = re.search(r"(?i)\b([48])\s*[kｋ]", origin) or re.search(r"(?i)([48])\s*[kｋ]", origin)
    if not mres:
        return new
    tag = mres.group(1) + "K"
    if re.search(r"(?i)[48]\s*[kｋ]", new):
        return new
    sep = " " if new and new[-1].isdigit() else ""
    return new + sep + tag


def apply_rules(channels, rules, whitelist=None):
    result = []
    for ch in channels:
        name = ch["name"]
        matched = False
        for rule in rules:
            if not rule["pattern"].search(name):
                continue
            uf = rule.get("url_filter")
            if uf is not None and not uf.search(str(ch.get("url") or "")):
                # 这条规则要求地址也匹配，地址不对就不算命中
                continue
            exc = rule.get("exclude")
            if exc is not None and exc.search(name):
                # 命中了排除项（通常是带地名的频道），本条规则不生效，继续交给后面的规则
                continue
            if rule.get("action") == "reject":
                if _hit_any(name, whitelist):
                    # 白名单命中：不执行 reject，继续看后面的重命名/分组规则
                    continue
                matched = True
                break
            rep = rule.get("replace")
            new_name = name
            if rep is not None:
                if isinstance(rep, dict):
                    new_name = name
                    for a, b in rep.items():
                        new_name = new_name.replace(str(a), str(b))
                    new_name = new_name.strip() or name
                elif isinstance(rep, (list, tuple)) and len(rep) == 2:
                    new_name = name.replace(str(rep[0]), str(rep[1])).strip() or name
                else:
                    new_name = rule["pattern"].sub(str(rep), name).strip() or name
            elif rule.get("rename"):
                new_name = rule["rename"]
            # rename 会把 "北京卫视4K" 写成 "北京卫视"，分辨率是频道身份，必须带回来
            new_name = _keep_res(name, new_name)
            result.append({
                "name": new_name,
                "url": ch["url"],
                "group": rule["group"],
                "origin_name": name,
            })
            matched = True
            break
        if not matched:
            origin_g = strip_marks(ch.get("origin_group", "").strip())
            final_g = origin_g if origin_g else "未分类"
            result.append({
                "name": name,
                "url": ch["url"],
                "group": final_g,
                "origin_name": name,
            })
    return result


# ====================== 测速 ======================
def _fail(reason):
    return {"ok": False, "reason": reason}


def _http_fail(status, proxy=None):
    if status == 407 and proxy:
        return _fail("proxy_auth")
    return _fail("http_%d" % status)


def _classify_error(e):
    status = getattr(e, "status", None)
    if status == 407:
        return "proxy_auth"
    if status:
        return "http_%s" % status
    return "err:%s" % type(e).__name__


SAMPLE_BYTES = 64 * 1024
SAMPLE_SECONDS = 1.0
MIN_BYTES = 1024


async def _read_window(resp, max_bytes, max_seconds):
    buf = b""
    deadline = time.perf_counter() + max_seconds
    while len(buf) < max_bytes:
        remain = deadline - time.perf_counter()
        if remain <= 0:
            break
        try:
            part = await asyncio.wait_for(resp.content.read(8192), timeout=remain)
        except asyncio.TimeoutError:
            break
        if not part:
            break
        buf += part
    return buf


async def hls_check(session, url, timeout, ua, proxy=None, depth=0):
    try:
        async with session.get(
            url, headers={"User-Agent": ua},
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True, ssl=False, proxy=proxy,
        ) as resp:
            if resp.status >= 400:
                return _http_fail(resp.status, proxy)
            base = str(resp.url)
            text = await resp.text(errors="ignore")
        seg = None
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            seg = s if s.startswith(("http://", "https://")) else urljoin(base, s)
            break
        if not seg:
            return _fail("no_segment")
        t0 = time.perf_counter()
        async with session.get(
            seg, headers={"User-Agent": ua, "Referer": base},
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True, ssl=False, proxy=proxy,
        ) as r2:
            if r2.status >= 400:
                return _http_fail(r2.status, proxy)
            data = await _read_window(r2, SAMPLE_BYTES, SAMPLE_SECONDS)
        if depth == 0 and data.lstrip().startswith(b"#EXTM3U"):
            return await hls_check(session, seg, timeout, ua, proxy, depth=1)
        elapsed = time.perf_counter() - t0
        if elapsed <= 0 or len(data) < 1024:
            return _fail("seg_too_small")
        return {
            "ok": True,
            "latency_ms": round(elapsed * 1000, 1),
            "speed_kbps": round(len(data) * 8 / elapsed / 1000, 1),
        }
    except Exception as e:
        return _fail(_classify_error(e))


async def light_check(session, url, timeout, ua, proxy=None):
    if ".m3u8" in url.lower():
        return await hls_check(session, url, timeout, ua, proxy)
    start = time.perf_counter()
    try:
        async with session.get(
            url,
            headers={"User-Agent": ua},
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
            ssl=False,
            proxy=proxy,
        ) as resp:
            if resp.status >= 400:
                return _http_fail(resp.status, proxy)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "mpegurl" in ctype:
                return await hls_check(session, str(resp.url), timeout, ua, proxy)
            chunk = await _read_window(resp, SAMPLE_BYTES, SAMPLE_SECONDS)
            elapsed = time.perf_counter() - start
            if elapsed <= 0 or len(chunk) < MIN_BYTES:
                return _fail("too_small_or_slow")
            head = chunk[:200].decode("utf-8", errors="ignore")
            if "#EXTM3U" in head or "#EXTINF" in head:
                return await hls_check(session, str(resp.url), timeout, ua, proxy)
            return {
                "ok": True,
                "latency_ms": round(elapsed * 1000, 1),
                "speed_kbps": round(len(chunk) * 8 / elapsed / 1000, 1),
            }
    except Exception as e:
        return _fail(_classify_error(e))


def ffprobe_check(url, timeout=10, proxy=None):
    if not shutil.which("ffprobe"):
        return {"ok": True, "skipped": True}
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,width,height,codec_name",
        "-of", "csv=p=0",
        "-timeout", str(timeout * 1000000),
        "-user_agent", "Mozilla/5.0",
    ]
    if proxy:
        cmd.extend(["-http_proxy", proxy])
    cmd.append(url)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2)
        if result.returncode != 0:
            return None
        has_video = has_audio = False
        width = height = 0
        video_codec = audio_codec = "unknown"
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if not parts:
                continue
            codec_type = parts[0].lower()
            if codec_type == "video":
                has_video = True
                if len(parts) >= 4 and parts[1].isdigit() and parts[2].isdigit():
                    width, height = int(parts[1]), int(parts[2])
                    video_codec = parts[3] if len(parts) > 3 else "unknown"
            elif codec_type == "audio":
                has_audio = True
                if len(parts) >= 2:
                    audio_codec = parts[-1]
        if not has_video and not has_audio:
            return None
        return {
            "ok": True,
            "has_video": has_video,
            "has_audio": has_audio,
            "resolution": "%dx%d" % (width, height) if width and height else "unknown",
            "codec": video_codec if has_video else audio_codec,
            "width": width,
            "height": height,
        }
    except Exception:
        return None


async def two_stage_test(channels, conf):
    mode = conf["mode"]
    if mode == "skip":
        print("已开启跳过测速模式，直接保留全部源")
        for ch in channels:
            if should_skip_speed_test(ch["url"]):
                ch["special_keep"] = True
            ch["speed_kbps"] = 99999
            ch["latency_ms"] = 0
            ch["ok"] = True
        return channels
    timeout = conf.get("timeout", 6)
    concurrency = conf.get("concurrency", 8)
    ua = conf.get("user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
    min_speed = conf.get("min_speed_kbps", 100)
    enable_ffprobe = conf.get("enable_ffprobe", False)
    ffprobe_timeout = conf.get("ffprobe_timeout", 10)
    audio_only_group = (conf.get("audio_only_group") or "").strip()
    proxy = conf.get("proxy")
    request_delay = conf.get("request_delay", 0.2)
    total = len(channels)
    print("测速参数 → 并发:%s | 超时:%ss | 最低速度:%skbps | 间隔:%ss" % (
        concurrency, timeout, min_speed, request_delay))
    print("FFprobe: %s" % ("开启" if enable_ffprobe else "关闭"))
    if mode == "smart":
        print("策略: 直连不足 %skbps 时，再用代理补测一次" % min_speed)
    sem = asyncio.Semaphore(concurrency)
    light_passed = []

    async def light_worker(ch):
        if should_skip_speed_test(ch["url"]):
            ch.update({
                "latency_ms": 0, "speed_kbps": 99999, "ok": True,
                "special_keep": True, "via_proxy": False,
            })
            light_passed.append(ch)
            STATS["special"] += 1
            STATS["done"] += 1
            return
        async with sem:
            res = await light_check(session, ch["url"], timeout, ua, proxy=None)
            if not res.get("ok") and str(res.get("reason", "")).startswith(("err:", "too_small")):
                await asyncio.sleep(0.15)
                res = await light_check(session, ch["url"], timeout, ua, proxy=None)
            if res.get("ok") and res.get("speed_kbps", 0) >= min_speed:
                ch.update(res)
                ch["via_proxy"] = False
                ch["direct_kbps"] = res["speed_kbps"]
                light_passed.append(ch)
                STATS["direct_ok"] += 1
            else:
                ch["direct_kbps"] = res.get("speed_kbps", 0) if res.get("ok") else 0
                if mode == "smart" and proxy:
                    await asyncio.sleep(request_delay)
                    rp = await light_check(session, ch["url"], timeout, ua, proxy=proxy)
                    if rp.get("ok") and rp.get("speed_kbps", 0) >= min_speed:
                        ch.update(rp)
                        ch["via_proxy"] = True
                        ch["proxy_kbps"] = rp["speed_kbps"]
                        light_passed.append(ch)
                        STATS["proxy_only"] += 1
                    else:
                        if rp.get("reason") == "proxy_auth":
                            STATS["proxy_auth"] += 1
                        STATS["dead"] += 1
                else:
                    STATS["dead"] += 1
            STATS["done"] += 1
            if STATS["done"] % 200 == 0 or STATS["done"] == total:
                print("  进度 %d/%d | 直连 %d | 仅代理 %d | 跳过测速 %d | 不通 %d" % (
                    STATS["done"], total, STATS["direct_ok"], STATS["proxy_only"],
                    STATS["special"], STATS["dead"]))

    connector = aiohttp.TCPConnector(
        limit=concurrency * 2, ssl=False, ttl_dns_cache=300,
        force_close=True, enable_cleanup_closed=True,
    )
    async with aiohttp.ClientSession(connector=connector, trust_env=False) as session:
        await asyncio.gather(*(light_worker(ch) for ch in channels))
    print("初筛通过: %d / %d （直连 %d | 仅代理 %d | 跳过测速 %d | 不通 %d）" % (
        len(light_passed), total, STATS["direct_ok"], STATS["proxy_only"],
        STATS["special"], STATS["dead"]))
    if not enable_ffprobe or not light_passed:
        return light_passed
    if not shutil.which("ffprobe"):
        print("[WARN] 未找到 ffprobe，深度检测跳过")
        return light_passed
    print("开始 FFprobe 深度检测...")
    deep_passed = []
    deep_sem = asyncio.Semaphore(max(3, concurrency // 2))

    async def deep_worker(ch):
        if ch.get("special_keep"):
            deep_passed.append(ch)
            return
        async with deep_sem:
            await asyncio.sleep(0.1)
            loop = asyncio.get_running_loop()
            use_proxy = proxy if ch.get("via_proxy") else None
            res = await loop.run_in_executor(
                None, ffprobe_check, ch["url"], ffprobe_timeout, use_proxy)
            if res and res.get("ok"):
                ch.update(res)
                if not res.get("has_video") and res.get("has_audio") and audio_only_group:
                    ch["group"] = audio_only_group
                deep_passed.append(ch)

    await asyncio.gather(*(deep_worker(ch) for ch in light_passed))
    print("深度检测通过: %d / %d" % (len(deep_passed), len(light_passed)))
    return deep_passed


# ====================== 去重与输出 ======================
BRACKET_RE = re.compile(r"[（(【\[][^)）】\]]{0,20}[)）】\]]")
# 名字里不影响频道的装饰符号：括号残片、引号、@ # * ? 等。
# 注意保留 +（CCTV-5+ 与 CCTV-5 是两个台）和所有文字数字。
JUNK_RE = re.compile(r"[\[\]【】()（）{}<>《》\"'“”‘’`~!?？*#@/\\|·•_\-．.、,，;；:：\s]+")
NOISE_RE = re.compile(
    r"(?i)(?:ipv6|hevc|h\.?265|h\.?264|hdr|uhd|fhd|超高清|高清|超清|标清|\d{3,4}[pP]"
    r"|(?<![a-z])(?:hd|sd)(?![a-z]))"
)
# 4K / 8K 不删：CCTV-4K 和 CCTV-1 是两个不同的台，分辨率是频道身份的一部分。
# 全角 ４Ｋ、中间带空格的 4 K，经 NFKC + 去空格后都会归到 4k。
KEEP_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff+]")
# 名字末尾可省略的台别后缀："翡翠台" = "翡翠"，"东森新闻台" = "东森新闻"
# 注意 "电台"（香港电台）不能被削成 "香港电"，所以单字 台 前面不能是 电
TAIL_RE = re.compile(r"(?:电视台|电视频道|频道|电视)$")
TAIL_TAI_RE = re.compile(r"(?<!电)台$")

_T2S = None


def _nfkc(text):
    try:
        import unicodedata
        return unicodedata.normalize("NFKC", text)
    except Exception:
        return text


def _t2s(text):
    """繁体转简体；opencc 没装时原样返回，不影响流程。"""
    global _T2S
    if _T2S is None:
        try:
            from opencc import OpenCC
            _T2S = OpenCC("t2s")
        except Exception:
            _T2S = False
    if _T2S:
        try:
            return _T2S.convert(text)
        except Exception:
            return text
    return text


def _strip_tail(s):
    """去掉末尾的 电视台/频道/电视/台，至少保留 2 个字；"电台" 保持原样。
    末尾是 4K/8K 时，先把它摘下来，削完前面的台别再拼回去（翡翠台4K = 翡翠4K）。"""
    res = ""
    m = re.search(r"(?i)[48]k$", s)
    if m:
        res = m.group(0)
        s = s[:m.start()]
    core = s
    prev = None
    while prev != core:
        prev = core
        for pat in (TAIL_RE, TAIL_TAI_RE):
            mm = pat.search(core)
            if mm and len(core) - len(mm.group(0)) >= 2:
                core = core[:mm.start()]
                break
    if len(core) < 2:
        core = s
    return core + res


def _clean_display(name):
    """输出用的显示名：折半角 + 繁体转简体 + 去掉 HD/SD/FHD/高清/1080p 这类画质标记。
    4K/8K 保留（是不同的台）。"""
    s = _t2s(_nfkc(str(name)))
    s = BRACKET_RE.sub("", s)
    s = NOISE_RE.sub("", s)
    s = re.sub(r"(?i)([48][kｋ])\s*[超高清]+$", r"\1", s)   # 4K超 / 4K超清 这类截断残留
    s = re.sub(r"(?<=[0-9kK])\s*[超高清]+$", "", s)          # CCTV16超 → CCTV16
    s = re.sub(r"\s{2,}", " ", s).strip(" -_·.")
    return s or str(name).strip()


def dedup_key(name):
    s = _nfkc(str(name))          # 全角 ＋［（） 等先折成半角
    s = _t2s(s)                   # 繁体折简体（TVBS新聞 = TVBS新闻）
    s = BRACKET_RE.sub("", s)
    s = NOISE_RE.sub("", s)
    s = JUNK_RE.sub("", s)
    s = re.sub(r"(?i)([48]k)[超高清]+$", r"\1", s)   # 4K超 与 4K 视为同一个台
    s = re.sub(r"(?<=[0-9k])\s*[超高清]+$", "", s)    # CCTV16超 → CCTV16
    s = _strip_tail(s)
    return s.lower() or _nfkc(str(name)).lower()


DEFAULT_PORTS = {"http": "80", "https": "443"}


def url_dedup_key(url):
    """把同一地址的各种书写形式归一到同一个比较键（只用于比较，不改动原始 URL）。"""
    s = str(url or "").strip()
    if not s:
        return ""
    s = s.split("#", 1)[0].split("$", 1)[0].strip()
    s = re.sub(r"\s+", "", s)
    if not s:
        return ""
    try:
        parts = urlsplit(s)
    except ValueError:
        return s.lower()
    scheme = (parts.scheme or "").lower()
    if not scheme or not parts.netloc:
        return s.lower()
    userinfo, at, hostport = parts.netloc.rpartition("@")
    host, port = hostport, ""
    if hostport.startswith("[") and "]" in hostport:          # IPv6 字面地址
        end = hostport.index("]") + 1
        host, tail = hostport[:end], hostport[end:]
        if tail.startswith(":"):
            port = tail[1:]
    elif ":" in hostport:
        host, _, port = hostport.rpartition(":")
        if not port.isdigit():
            host, port = hostport, ""
    host = host.lower()
    if port.isdigit() and port == DEFAULT_PORTS.get(scheme):
        port = ""
    new_netloc = host + (":" + port if port else "")
    if at:
        new_netloc = userinfo + "@" + new_netloc
    path = parts.path or "/"
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1:
        path = path.rstrip("/")
    query = parts.query.strip("&")
    return urlunsplit((scheme, new_netloc, path, query, ""))


def dedup_by_url(channels, stage="URL去重", prefer_direct=True):
    """同一地址只保留最先出现的一条（严格按输入顺序，靠前优先）。"""
    seen = set()
    result = []
    dup = 0
    for ch in channels:
        key = url_dedup_key(ch.get("url", ""))
        if not key:
            continue
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        result.append(ch)
    print("[%s] 重复地址 %d 条，%d → %d" % (stage, dup, len(channels), len(result)))
    return result


def dedup_and_select(channels, keep_unicast=6, keep_multicast=4, keep_skip_speed=8,
                     prefer_direct=True, keep_proxy_only=True, url_dedup=True):
    """先按频道名分桶优选，最后再按 URL 兜底去重，保证同一地址只出现一次。"""
    groups = defaultdict(list)
    for ch in channels:
        # 显示名统一：折简体 + 去画质标记（TVBS新聞台 → TVBS新闻台，CCTV-5HD → CCTV-5）
        ch["name"] = _clean_display(ch["name"]) or ch["name"]
        groups[dedup_key(ch["name"])].append(ch)

    # 同一频道（名称归一后相同）统一显示名：优先带大写的写法（AMC电影 优于 amc电影），
    # 其次取出现次数最多的，再相同则取最先出现的。
    # 避免 "TVB Plus" 与 "TVB plus" 同时在列表里。
    for items in groups.values():
        if len(items) > 1:
            first = {}
            for i, ch in enumerate(items):
                first.setdefault(str(ch["name"]), i)
            cnt = {k: 0 for k in first}
            for ch in items:
                cnt[str(ch["name"])] += 1
            if len(first) > 1:
                # 依次比较：装饰符号少的优先（"TVB Plus" 优于 "?TVB Plus"），
                # 带大写的优先（AMC电影 优于 amc电影），出现次数多的优先，最后取先出现的
                def _score(k):
                    # 空格和连字符不算装饰（CCTV-4K 比 CCTV4K 好看，优先保留）
                    t = _nfkc(k)
                    junk = len(t) - len("".join(re.findall(r"[0-9A-Za-z\u4e00-\u9fff+\-\s]", t)))
                    has_trad = 1 if _t2s(t) != t else 0   # 简化字优先
                    has_upper = 1 if any(c.isupper() for c in k) else 0
                    return (junk, has_trad, -has_upper, -len(k), -cnt[k], first[k])
                best = min(first, key=_score)
                best = _clean_display(best) or best
                for ch in items:
                    ch["name"] = best

    def rank(x):
        return (
            0 if not x.get("via_proxy") else 1 if prefer_direct else 0,
            -x.get("speed_kbps", 0),
            x.get("latency_ms", 9999),
        )

    final = []
    for items in groups.values():
        unicast, multicast, forced = [], [], []
        for ch in items:
            if not keep_proxy_only and ch.get("via_proxy"):
                continue
            url = ch.get("url", "")
            if is_multicast(url):
                multicast.append(ch)
            elif ch.get("special_keep"):
                forced.append(ch)
            else:
                unicast.append(ch)
        unicast.sort(key=rank)
        multicast.sort(key=rank)
        forced.sort(key=rank)
        final.extend(forced[:keep_skip_speed])
        final.extend(unicast[:keep_unicast])
        final.extend(multicast[:keep_multicast])
    if url_dedup:
        final = dedup_by_url(final, stage="输出前URL兜底", prefer_direct=prefer_direct)
    return final


def _safe_text(text):
    s = str(text).replace(",", " ").replace("，", " ").strip()
    return s if s else "未分类"


def _display_name(ch, conf):
    name = str(ch["name"])
    if ch.get("via_proxy") and conf.get("mark_proxy_only", True):
        return name + "〔需代理〕"
    return name


def _group_rank(group):
    g = str(group)
    for i, kw in enumerate(GROUP_ORDER):
        if kw in g:
            return i
    return len(GROUP_ORDER)


GROUP_ORDER = [
    "精彩",
    "央视",
    "卫视",
    "港澳台",
    "地方>",
    "地方2>",
    "NewTviHOT",
    "其他>体育",
    "其他>纪录",
    "其他>少儿",
    "其他>音乐",
    "其他>广播",
    "其他>精彩",
    "其他>影视",
    "其他>新闻",
    "其他>戏曲",
    "其他>生活",
    "其他>教育",
    "其他>军事",
    "其他>直播",
    "其他",
    "未分类",
]


def _name_rank(name):
    """央视：CCTV-1 … 17（含 4 欧洲/美洲/亚洲、5+），再 CGTN 等。"""
    n = str(name)
    m = re.search(r"(?i)(?:CCTV|央视|中央电视台)[\s\-]*(\d+)(\+)?", n)
    if m:
        num = int(m.group(1))
        is_plus = 1 if m.group(2) else 0
        if re.search(r"4K|超高清", n, re.I):
            variant = 4
        elif "欧洲" in n:
            variant = 1
        elif "美洲" in n or "北美" in n:
            variant = 2
        elif "亚洲" in n:
            variant = 3
        else:
            variant = 0
        return (0, num, is_plus, variant)
    if re.search(r"(?i)CGTN", n):
        return (1, 0, 0, 0) + _natural_key(n)
    if re.search(r"(?i)(?:CCTV|央视|中央电视台|CETV|中国教育|中央新影)", n):
        return (1, 1, 0, 0) + _natural_key(n)
    return (2, 0, 0, 0) + pinyin_key(n)


def channel_sort_key(ch):
    group = _safe_text(ch.get("group", ""))
    name = ch.get("name", "")
    return (
        _group_rank(group),
        group,
        _local_name_rank(group, name),
        _name_rank(name),
    )


def generate_m3u(channels, conf=None):
    conf = conf or {}
    lines = [
        "#EXTM3U",
        "# 生成时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "# 条目数: %d" % len(channels),
    ]
    for l1, direct, subs in build_menu(channels):
        for ch in direct:
            lines.append('#EXTINF:-1 group-title="%s",%s'
                         % (_menu_group(l1), _safe_text(_display_name(ch, conf))))
            lines.append(ch["url"])
        for bare, disp, chs in subs:
            g = l1 + ">" + disp
            for ch in chs:
                lines.append('#EXTINF:-1 group-title="%s",%s'
                             % (_menu_group(g), _safe_text(_display_name(ch, conf))))
                lines.append(ch["url"])
    return "\n".join(lines)


def flat_l2_name(l1):
    """没有二级的一级菜单的同名二级裸名（不带符号）；不需要则返回空串。"""
    mc = load_menu()
    if not mc.get("flat_l2", True):
        return ""
    for m in mc["menus"]:
        if mc["prefix"] + str(m["name"]) == l1:
            if not _flat_l2_on(m, mc):
                return ""
            break
    return _flat_l2_bare(l1)


def generate_txt(channels, conf=None):
    conf = conf or {}
    lines = [
        "# 生成时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "# 条目数: %d" % len(channels),
        "# 频道数(去重名): %d" % len({dedup_key(c["name"]) for c in channels}),
        "# 地址数(去重URL): %d" % len({url_dedup_key(c["url"]) for c in channels}),
    ]
    for l1, direct, subs in build_menu(channels):
        lines.append("%s,%s" % (_menu_group(l1), GROUP_L1))
        if direct:
            # flat_l2 关闭时的兜底：一级直排，不补二级
            for ch in direct:
                lines.append("%s,%s" % (_safe_text(_display_name(ch, conf)), ch["url"]))
        for bare, disp, chs in subs:
            lines.append("%s,%s" % (_menu_group(disp), GROUP_L2))
            for ch in chs:
                lines.append("%s,%s" % (_safe_text(_display_name(ch, conf)), ch["url"]))
    return "\n".join(lines)


def write_proxy_report(channels, path):
    rows = [ch for ch in channels if ch.get("via_proxy")]
    lines = [
        "# 仅代理可通的源",
        "# 频道名 | 直连kbps | 代理kbps | URL",
    ]
    for ch in sorted(rows, key=lambda x: x["name"]):
        lines.append("%s | %s | %s | %s" % (
            ch["name"], ch.get("direct_kbps", 0), ch.get("proxy_kbps", 0), ch["url"]))
    atomic_write(path, "\n".join(lines) + "\n")
    return len(rows)


def atomic_write(path, text):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


# ====================== 互转 ======================
def _read_text_any(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _detect_kind(text, path):
    head = text[:4096].lower()
    if "#extm3u" in head or "#extinf" in head:
        return "m3u"
    if "#genre#" in head or "#group#" in head:
        return "txt"
    return "m3u" if Path(path).suffix.lower() in (".m3u", ".m3u8") else "txt"


def convert_cmd(argv):
    src = _arg_value(argv, "--convert") or _arg_value(argv, "--in")
    if not src:
        _die("用法: --convert input.m3u  或  --convert input.txt")
    src_path = Path(src)
    if not src_path.exists():
        _die("输入文件不存在: %s" % src_path)
    load_menu()
    text = _read_text_any(src_path)
    src_kind = _detect_kind(text, src_path)
    dst_kind = "txt" if src_kind == "m3u" else "m3u"
    dst_arg = _arg_value(argv, "--out")
    if dst_arg:
        dst_path = Path(dst_arg)
        dst_kind = "m3u" if dst_path.suffix.lower() in (".m3u", ".m3u8") else "txt"
    else:
        dst_path = src_path.with_suffix(".txt" if dst_kind == "txt" else ".m3u")
    if dst_path.resolve() == src_path.resolve():
        _die("输入输出同一个文件，请用 --out 指定其他路径")
    chs = parse_content(text)
    if not chs:
        _die("没解析出频道，请检查文件格式")
    chs = dedup_by_url(chs, stage="互转URL去重")
    out = [{
        "name": _safe_text(c["name"]),
        "url": c["url"],
        "group": c.get("origin_group") or "未分类",
    } for c in chs]
    body = generate_m3u(out) if dst_kind == "m3u" else generate_txt(out)
    atomic_write(dst_path, body + "\n")
    print("已转换: %s → %s（%s）" % (
        src_path, dst_path, "两级菜单 txt" if dst_kind == "txt" else "M3U"))


# ====================== 代理体检 ======================
TEST_URL = "https://cdn.jsdelivr.net/gh/luochen1975/2026myvt2@main/output/iptv.txt"


async def check_proxy_cmd(conf):
    proxy = conf.get("proxy")
    print("=== 代理体检 ===")
    print("目标: %s" % TEST_URL)
    print("代理: %s" % (proxy if proxy else "未配置"))
    async with aiohttp.ClientSession(trust_env=False) as session:
        try:
            t0 = time.perf_counter()
            async with session.get(
                TEST_URL, timeout=aiohttp.ClientTimeout(total=15), ssl=False, proxy=None
            ) as r:
                n = len(await r.read())
            print("[直连] HTTP %d，%d 字节，%.2fs" % (r.status, n, time.perf_counter() - t0))
        except Exception as e:
            print("[直连] %s: %s" % (type(e).__name__, e))
        if not proxy:
            print("\n结论: 未配置代理。")
            return
        try:
            t0 = time.perf_counter()
            async with session.get(
                TEST_URL, timeout=aiohttp.ClientTimeout(total=15), ssl=False, proxy=proxy
            ) as r:
                n = len(await r.read())
            print("[代理] HTTP %d，%d 字节，%.2fs" % (r.status, n, time.perf_counter() - t0))
            if r.status == 407:
                print("结论: 代理需要账号密码。")
            elif r.status == 200:
                print("结论: 代理可用。")
        except Exception as e:
            print("[代理] %s: %s" % (type(e).__name__, e))


# ====================== 拉取 ======================
async def fetch_sources(urls, conf):
    all_channels = []
    proxy = conf.get("proxy_fetch")
    print("拉取方式: %s" % ("代理 %s" % proxy if proxy else "直连"))
    async with aiohttp.ClientSession(trust_env=False) as session:
        for url in urls:
            print("拉取: %s" % url)
            content = None
            for attempt in (1, 2):
                ssl_opt = True
                for _try in range(2):
                    try:
                        async with session.get(
                            url,
                            timeout=aiohttp.ClientTimeout(total=20),
                            proxy=proxy,
                            ssl=ssl_opt,
                            allow_redirects=True,
                        ) as resp:
                            if resp.status >= 400:
                                if resp.status == 407 and proxy:
                                    print("  [代理需要认证] 407")
                                    return all_channels
                                print("  HTTP %d" % resp.status)
                                break
                            raw = await resp.read()
                        for enc in ("utf-8", "gb18030"):
                            try:
                                content = raw.decode(enc)
                                break
                            except UnicodeDecodeError:
                                content = None
                        break
                    except Exception as e:
                        status = getattr(e, "status", None)
                        if status == 407:
                            print("  [代理需要认证] 407")
                            return all_channels
                        if ssl_opt and ("SSL" in type(e).__name__ or "Certificate" in str(e)):
                            ssl_opt = False
                            continue
                        print("  第 %d 次失败: %s: %s" % (attempt, type(e).__name__, e))
                        break
                if content:
                    break
                if attempt == 1:
                    await asyncio.sleep(1)
            if not content:
                print("  → 放弃该源")
                continue
            chs = parse_content(content)
            print("  → %d 个" % len(chs))
            all_channels.extend(chs)
    return all_channels


# ====================== 主流程 ======================
def _arg_value(argv, key, default=None):
    if key in argv:
        i = argv.index(key)
        if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            return argv[i + 1]
    return default


async def main():
    print("=== 加载配置 ===")
    load_menu()
    rules, user_settings = load_rules()
    blacklist = load_list(BLACKLIST_FILE)
    whitelist = load_list(WHITELIST_FILE)
    conf = get_runtime_config(user_settings)
    geo_enabled = bool(conf.get("auto_geo_group", False))
    geo_debug_flag = bool(conf.get("debug_geo", False))
    if geo_enabled:
        init_geo_auto_group(debug=geo_debug_flag)

    print("\n=== 拉取源 ===")
    urls = load_sources(SOURCES_FILE, "github")
    if not urls:
        _die("%s 的 #@group github 段为空或文件不存在" % SOURCES_FILE)
    all_channels = await fetch_sources(urls, conf)
    print("原始总计: %d" % len(all_channels))
    if not all_channels:
        _die("一条源都没拉到")

    print("\n=== 黑名单剔除 ===")
    all_channels = filter_by_blacklist(all_channels, blacklist, whitelist)
    print("黑名单后: %d" % len(all_channels))

    print("\n=== 应用重命名/分组规则 ===")
    all_channels = apply_rules(all_channels, rules, whitelist)

    print("\n=== 执行地理分组 ===")
    apply_auto_geo_group(all_channels, geo_enabled)

    url_dedup_enabled = bool(conf.get("dedup_url", True))
    if url_dedup_enabled:
        print("\n=== 按 URL 去重（测速前） ===")
        all_channels = dedup_by_url(
            all_channels,
            stage="测速前URL去重",
            prefer_direct=bool(conf.get("prefer_direct", True)),
        )
        print("去重后: %d" % len(all_channels))

    if geo_debug_flag:
        print("\n=== 分组汇总（调试） ===")
        cnt_map = defaultdict(int)
        for c in all_channels:
            cnt_map[c["group"]] += 1
        for g, n in sorted(cnt_map.items(), key=lambda x: (_group_rank(x[0]), x[0])):
            print("  %s : %d 条" % (g, n))

    group_kw = _arg_value(sys.argv[1:], "--group", "") or ""
    limit = 0
    _lim = _arg_value(sys.argv[1:], "--limit")
    if _lim:
        try:
            limit = max(0, int(_lim))
        except ValueError:
            print("[WARN] --limit 需为整数")
    if group_kw:
        all_channels = [c for c in all_channels if group_kw in str(c.get("group", ""))]
        print("按分组筛选「%s」后: %d" % (group_kw, len(all_channels)))
        if not all_channels:
            _die("分组筛选结果为 0")
    sample_mode = bool(limit or group_kw)
    if limit and limit < len(all_channels):
        all_channels = random.Random(0).sample(all_channels, limit)
        print("抽样: %d 条" % limit)

    print("\n=== 测速阶段 ===")
    tested = await two_stage_test(all_channels, conf)
    keep_unicast = int(conf.get("keep_unicast", 6))
    keep_multicast = int(conf.get("keep_multicast", 4))
    keep_skip_speed = int(conf.get("keep_skip_speed", 8))
    print("\n=== 去重优选（单播≤%s，组播≤%s，跳过测速≤%s，同一URL只留1条） ===" % (
        keep_unicast, keep_multicast, keep_skip_speed))
    final = dedup_and_select(
        tested,
        keep_unicast=keep_unicast,
        keep_multicast=keep_multicast,
        keep_skip_speed=keep_skip_speed,
        prefer_direct=bool(conf.get("prefer_direct", True)),
        keep_proxy_only=bool(conf.get("keep_proxy_only", True)),
        url_dedup=url_dedup_enabled,
    )
    print("最终保留: %d" % len(final))
    n_proxy_only = len([c for c in final if c.get("via_proxy")])
    if n_proxy_only:
        print("其中仅代理可通: %d" % n_proxy_only)
    if not final:
        _die("最终 0 条，拒绝覆盖输出", code=3)

    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _die("输出目录不可写: %s" % e)

    # GitHub 端固定产出 iptv.*；路由器端的 iptv_fast.* 由 router_run.sh 的测速脚本生成
    m3u_path, txt_path = OUTPUT_DIR / "iptv.m3u", OUTPUT_DIR / "iptv.txt"
    report_path = OUTPUT_DIR / "仅代理可用.txt"
    if sample_mode:
        m3u_path = m3u_path.with_name(m3u_path.stem + "_抽样" + m3u_path.suffix)
        txt_path = txt_path.with_name(txt_path.stem + "_抽样" + txt_path.suffix)
        report_path = report_path.with_name(report_path.stem + "_抽样" + report_path.suffix)
    try:
        atomic_write(m3u_path, generate_m3u(final, conf) + "\n")
        atomic_write(txt_path, generate_txt(final, conf) + "\n")
        if n_proxy_only:
            write_proxy_report(final, report_path)
            print("已生成: %s" % report_path)
        elif report_path.exists():
            report_path.unlink()
    except PermissionError as e:
        _die("没有写权限: %s" % e)

    print("\n已生成: %s" % m3u_path)
    print("已生成: %s" % txt_path)


if __name__ == "__main__":
    try:
        argv = sys.argv[1:]
        if "--check-proxy" in argv:
            _rules, user_settings = load_rules()
            conf = get_runtime_config(user_settings)
            asyncio.run(check_proxy_cmd(conf))
        elif "--dump-menu" in argv:
            dump_menu_cmd(argv)
        elif "--convert" in argv or "--in" in argv:
            convert_cmd(argv)
        else:
            asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已中断")
    except SystemExit:
        raise
    except Exception:
        print("\n[FATAL] 未捕获异常：", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
