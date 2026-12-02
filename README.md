# IPTV 清单整合器

只做 **读取 → 合并 → 去重 → 按模板组装两级菜单 → 输出 txt / m3u**，默认不测速。

## 依赖

```bash
pip install pyyaml aiohttp
# 路由上：opkg update && opkg install python3-yaml python3-aiohttp
```

## 目录

```
iptv_menu.py            主脚本
config/sources.txt      订阅地址（一行一个，m3u / txt 均可）
config/menu.yaml        两级菜单模板（改这个调菜单，不动代码）
config/rules.yaml       重命名 / 分组 / 运行参数
config/blacklist.txt    黑名单关键词
output/                 输出目录（iptv.txt / iptv.m3u）
```

## 命令

```bash
python3 iptv_menu.py                              跑主流程
python3 iptv_menu.py --dump-menu                  从内置模板导出 config/menu.yaml
python3 iptv_menu.py --convert in.txt              同级目录生成 in.m3u
python3 iptv_menu.py --convert in.m3u --out out.txt
python3 iptv_menu.py --check-proxy                 代理体检
```

## 菜单结构

一级固定顺序（`config/menu.yaml` 的 `menus` 从上到下）：

```
❤️精彩 → ❤️央视 → ❤️卫视 → ❤️港澳台 → ❤️地方 → ❤️NewTviHOT → ❤️其他
```

- `❤️央视`：CCTV-1…17 按台号，之后 CCTV-4K / 8K / CGTN 按拼音，直接排，不设二级
- `❤️卫视`：省级卫视按拼音直接排，不设二级
- `❤️地方`：每个省 / 市 / 区一个二级，按拼音排；`地方2>X县市区` 一律并入 `X`
- 地方二级内排序：省台 → 省会 → 副省级市 → 其它（拼音）
- `❤️其他`：二级固定为 `直播`、`音乐`、`广播`，其余类别按拼音跟在后面，`未分类` 永远最后
- 二级前缀 `☘️` / `🐎` 在每个一级内从 `☘️` 开始交替

## 格式

- `output/iptv.txt`：两级菜单，`一级,#group#` + `二级,#genre#` + `频道,URL`
- `output/iptv.m3u`：`group-title` 存 `一级>二级`，与 txt 可互相还原
- 同一地址（大小写、默认端口、重复斜杠、末尾斜杠、`#` / `$` 尾巴等书写差异）只保留**最先出现**的一条

## 想改菜单

只改 `config/menu.yaml`：

| 需求 | 怎么改 |
| --- | --- |
| 调一级顺序 | 移动 `menus` 里的条目 |
| 加一级 | 增加一项，填 `name` / `group` / `mode` |
| 去掉 ❤️ 前缀 | `prefix: ""` |
| 二级不分上下级 | `symbol_scope: per_menu` 保持不变即可 |
| 固定某类二级顺序 | `sub_order: [直播, 音乐, 广播]` |
| 未分类排最后 | `last: 未分类` |
| 县市区不并入省 | 目前是全局并入，需要拆开请说一声 |

匹配优先级：**group 优先，台名只做兜底**，所以「广东卫视」不会被 `name_any: [卫视]` 抢到 `❤️卫视`，会留在 `❤️地方 > 广东`。
