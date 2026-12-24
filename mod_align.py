# -*- coding: utf-8 -*-
"""
MCOn-line ·「Mod 对齐」模块（独立新增，只读审计）
=================================================
作用：扫描双方的《环世界》Mod 目录与 ModsConfig.xml，通过 OpenP2P 隧道
      只交换「清单 JSON（含哈希，不含任何 Mod 文件）」，在本地比出差异，
      生成 HTML / TXT 报告。

硬性边界（本模块永不越线）：
  * 只读：不写 ModsConfig.xml、不写 Mods/、不写 workshop/
  * 不下载、不上传、不传输任何 Mod 文件
  * 不删除、不复制、不安装、不改加载顺序
  * 唯一可写目录：%LOCALAPPDATA%\\MCOn-line\\mod_align* 与报告目录

与原有联机功能的隔离方式：
  * 本文件不被 main.py 的联机逻辑引用；只在 _build() 里挂一个面板
  * 自带 openp2p 子进程与独立工作目录（mod_align_node），不共用联机实例
  * 自带日志队列与线程，不碰 MCApp.log_q / P2PTunnel
"""

import base64
import concurrent.futures
import hashlib
import html as _html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import zlib
import xml.etree.ElementTree as ET

import flet as ft

# ---- 统一设计规范 V2（纯 UI 组件库；导入失败时回退到下方 COLORS_FALLBACK）----
import ui_kit as UIK

# ------------------------------------------------------------------ 常量

MANIFEST_SCHEMA = 1
APP_TAG = "MCOn-line/ModAlign"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# OpenP2P 子进程真实就绪信号（与 main.py 联机模式解析的日志格式一致）
LOGIN_RE = re.compile(r"login ok\.\s*user=[^,]*,\s*node=([A-Za-z0-9_\-]+)")
LISTEN_RE = re.compile(r"LISTEN ON PORT tcp:(\d+) START")
# 分两段计时：① start → login ok（登录）；② 加入方 login ok → 本地代理 LISTEN ON（建连）。
# OpenP2P 在部分网络只是登录就要 15～20 秒，如果两段共用一个 20 秒总超时，
# 登录刚完成就已到期，加入方永远等不到 LISTEN ON（表现为“本地代理超时”）。
TUNNEL_LOGIN_TIMEOUT = 30.0
TUNNEL_CONNECT_TIMEOUT = 30.0
# 单次握手尝试的超时上限：本地 OpenP2P 代理可能提前接受 TCP，握手等待过久会拖慢打洞；
# 早失败、早重试，总连接超时仍由外层 timeout 控制。
HANDSHAKE_ATTEMPT_TIMEOUT = 8.0
# 传输能力协商：仅当双方都在握手 hello 中声明时才启用 V2 并行传输；旧版本自动回退旧协议
TRANSFER_CAPS = ["parallel_v2"]
# 仅在 OpenP2P 日志出现明确措辞时判定链路类型，否则保持 unknown，避免伪造直连/中继
TUNNEL_RELAY_RE = re.compile(r"(?i)\b(?:using|via|over)\s+relay\b|\brelay\s+(?:mode|connection|tunnel)\b|中继")
TUNNEL_DIRECT_RE = re.compile(r"(?i)\b(?:using|via)\s+direct\b|\bdirect\s+(?:mode|connection|tunnel)\b|直连")
MAX_FRAME = 24 * 1024 * 1024          # 单帧上限（解压后）
MANIFEST_CHUNK = 900 * 1024           # 清单分片（解压后每片）
FRAME_HANDSHAKE_TIMEOUT = 30.0        # 握手阶段单次等待上限（秒）
FRAME_SEND_TIMEOUT = 60.0             # 发送无进展超时（秒）
FRAME_RECV_TIMEOUT = 60.0             # 接收无进展超时（秒）
WORKSHOP_APPID = "294100"             # RimWorld 的创意工坊 AppID
PAIR_CHARS = "ACDEFGHJKLMNPQRTUVWXY34679"
JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini", ".gitignore", ".gitkeep"}
JUNK_DIRS = {".git", ".svn", ".vs", "__pycache__", "obj"}
# V4.1：扫描发现相关常量（只影响“发现/统计”，不降低 Mod 识别标准）
SKIP_DIRS = set(JUNK_DIRS) | {"__macosx", "$recycle.bin", "system volume information",
                             "node_modules", ".idea", ".vscode"}
TEMP_DIR_NAMES = {"tmp", "temp", "cache", ".cache", "logs"}
MOD_SIGNAL_DIRS = {"about", "defs", "assemblies", "patches", "textures",
                   "languages", "sounds", "source", "common"}
MAX_NEST_DEPTH = 5          # 兼容复制文件夹后多套 1~5 层目录
# 并行扫描/哈希使用有界线程池（I/O 型任务，不按 CPU 核心数无限扩张）
try:
    SCAN_WORKERS = max(1, min(8, int(os.environ.get("MCON_SCAN_WORKERS", "4") or 4)))
except Exception:
    SCAN_WORKERS = 4
HASH_BUFFER_SIZE = 1024 * 1024
SCAN_CACHE_SCHEMA = 2       # v2：使用纳秒 mtime，避免同秒替换造成假缓存命中

# 官方 DLC 的 packageId 前缀（只用于识别「官方内容」，不判定玩家是否该有）
OFFICIAL_PREFIX = "ludeon.rimworld"
DLC_INFO_NOTE = ("双方拥有的官方 DLC 不完全一致。官方 DLC 需要各自购买并安装，"
                 "MCON 不会同步或安装付费 DLC。双方仍可继续进行 Mod 对齐，"
                 "但部分 Mod 可能因缺少对应 DLC 而无法正常运行。")


def is_official_pkg(pkg) -> bool:
    """是否为官方游戏内容（Core 或官方 DLC）。"""
    p = str(pkg or "").strip().lower()
    return p == OFFICIAL_PREFIX or p.startswith(OFFICIAL_PREFIX + ".")


def is_official_dlc(pkg) -> bool:
    """是否为官方 DLC（不含游戏本体 Core）。"""
    p = str(pkg or "").strip().lower()
    return p.startswith(OFFICIAL_PREFIX + ".")


def is_dlc_only_item(item) -> bool:
    """是否为「官方 DLC 差异」本身产生的条目（不是 Mod 依赖问题）。"""
    if not isinstance(item, dict):
        return False
    kind = str(item.get("kind") or "").strip().lower()
    pkg = str(item.get("pkg") or "").strip().lower()
    name = str(item.get("name") or "").strip().lower()
    if kind == "dlc":
        return True
    if pkg and is_official_dlc(pkg):
        return True
    if kind == "official" and not pkg and ("dlc" in name or "官方 dlc" in name):
        return True
    return False

# 深色调色板回退值（正常运行时由 main.py 传入 ui_kit.DARK 覆盖；键名保持一致）
COLORS_FALLBACK = dict(UIK.DARK)
FONT_MONO = "Consolas"

# ---- 新增：界面展示模块（只读展示，导入失败不影响扫描 / 比对 / 报告逻辑）----
try:
    import mod_table as MT
except Exception:          # pragma: no cover
    MT = None

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_display_name(s) -> str:
    """Mod 显示名清洗（去掉 RichText 标签 / 多余空白），仅用于进度与界面展示"""
    s = _TAG_RE.sub("", str(s or ""))
    return _WS_RE.sub(" ", s).strip()


# ---- 对齐流程的五个阶段（纯界面展示状态；不代表新的业务步骤）----
STAGE_DEFS = [
    ("scan", "扫描本机 Mod"),
    ("exchange", "交换好友清单"),
    ("compare", "比较 Mod 信息"),
    ("analyze", "分析文件差异、加载顺序与依赖"),
    ("report", "生成比对结果"),
]
STAGE_STATE = {
    "waiting": ("等待中", "text3"),
    "running": ("进行中", "primary"),
    "done": ("已完成", "green"),
    "warning": ("有异常", "orange"),
    "failed": ("失败", "red"),
    "cancelled": ("已取消", "orange"),
    "skipped": ("未执行", "text3"),
}


# ================================================================== 路径探测


def _reg_steam_path() -> str:
    """从注册表取 Steam 安装目录（读不到就返回空串）"""
    if os.name != "nt":
        return ""
    try:
        import winreg
    except Exception:
        return ""
    keys = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ]
    for root, sub, name in keys:
        try:
            with winreg.OpenKey(root, sub) as k:
                v, _ = winreg.QueryValueEx(k, name)
                if v and os.path.isdir(v):
                    return str(v)
        except Exception:
            continue
    return ""


def _parse_library_vdf(text: str) -> list:
    """从 libraryfolders.vdf 里抠出所有库目录"""
    out = []
    for m in re.finditer(r'"path"\s+"([^"]+)"', text):
        p = m.group(1).replace("\\\\", "\\")
        if p and p not in out:
            out.append(p)
    # 老格式： "1"  "D:\\SteamLibrary"（没有 path 键时兜底）
    if not out:
        for m in re.finditer(r'^\s*"\d+"\s+"([^"]+)"\s*$', text, re.M):
            p = m.group(1).replace("\\\\", "\\")
            if p not in out:
                out.append(p)
    return out


def steam_libraries(steam_root: str = "") -> list:
    root = steam_root or _reg_steam_path()
    libs = []
    if root:
        libs.append(root)
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        try:
            with open(vdf, "r", encoding="utf-8", errors="replace") as f:
                for p in _parse_library_vdf(f.read()):
                    if p not in libs:
                        libs.append(p)
        except Exception:
            pass
    # 常见盘符兜底（只在前面都没取到时用）
    if not libs:
        for d in "CDEFGH":
            p = "{}:\\SteamLibrary".format(d)
            if os.path.isdir(p):
                libs.append(p)
    return [p for p in libs if os.path.isdir(p)]


def local_low_dir() -> str:
    """%USERPROFILE%\\AppData\\LocalLow\\Ludeon Studios\\RimWorld by Ludeon Studios"""
    base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(base, "AppData", "LocalLow", "Ludeon Studios",
                        "RimWorld by Ludeon Studios")


def default_modsconfig() -> str:
    return os.path.join(local_low_dir(), "Config", "ModsConfig.xml")


def _dedup_paths(items) -> list:
    out, seen = [], set()
    for p in items or []:
        if not p:
            continue
        ap = os.path.normpath(os.path.abspath(p))
        k = os.path.normcase(ap)
        if k not in seen:
            seen.add(k)
            out.append(ap)
    return out


def _dir_has_subdir(path: str) -> bool:
    try:
        for nm in os.listdir(path):
            if os.path.isdir(os.path.join(path, nm)):
                return True
    except OSError:
        pass
    return False


def derive_game_dir(paths: dict) -> str:
    """从 workshop / Mods 路径推导 RimWorld 游戏安装目录（不依赖注册表）"""
    ws = (paths.get("workshop") or "").strip()
    if ws:
        try:
            ap = os.path.normpath(os.path.abspath(ws))
            m = re.search(r"^(.*)[\\/]steamapps[\\/]workshop[\\/]content[\\/]" +
                          re.escape(WORKSHOP_APPID) + r"$", ap, re.I)
            if m:
                cand = os.path.join(m.group(1), "steamapps", "common", "RimWorld")
                if os.path.isdir(cand):
                    return cand
        except Exception:
            pass
    mods = (paths.get("mods") or "").strip()
    if mods:
        try:
            ap = os.path.normpath(os.path.abspath(mods))
            m = re.search(r"^(.*)[\\/]steamapps[\\/]common[\\/]RimWorld[\\/]Mods$",
                          ap, re.I)
            if m:
                cand = os.path.join(m.group(1), "steamapps", "common", "RimWorld")
                if os.path.isdir(cand):
                    return cand
            if (os.path.basename(ap).lower() == "mods"
                    and os.path.basename(os.path.dirname(ap)).lower() == "rimworld"):
                cand = os.path.dirname(ap)
                if os.path.isdir(os.path.join(cand, "Data")):
                    return cand
        except Exception:
            pass
    return ""


def resolve_game_dir(paths: dict) -> str:
    """优先使用明确传入且存在的 game_dir；否则从其它路径推导"""
    gd = (paths.get("game_dir") or "").strip()
    if gd and os.path.isdir(gd):
        return gd
    return derive_game_dir(paths)


def _find_appworkshop_acf(workshop_root: str) -> str:
    """从 .../steamapps/workshop/content/294100 向上查找 Steam 的工坊记录文件"""
    try:
        cur = os.path.normpath(os.path.abspath(workshop_root))
    except Exception:
        return ""
    for _ in range(5):
        cand = os.path.join(cur, "appworkshop_{}.acf".format(WORKSHOP_APPID))
        if os.path.isfile(cand):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def _vdf_section_text(text: str, name: str) -> str:
    m = re.search(r'"' + re.escape(name) + r'"\s*\{', text or "")
    if not m:
        return ""
    start = m.end() - 1
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:i]
    return ""


def read_workshop_subscribed_ids(workshop_root: str):
    """RimWorld 只加载 Steam 已订阅的工坊条目；返回 ACF 中已订阅/已安装的 ID 集合。

    ACF 不存在或无法解析时返回 None（回退为扫描整个工坊目录，兼容非标准环境）；
    能读取时返回 set，调用方只保留其中 ID 的目录，避免把游戏不会加载的残留目录
    当成已安装 Mod（会导致 MCON 写入了启用列表但游戏里看不到）。
    """
    acf = _find_appworkshop_acf(workshop_root)
    if not acf:
        return None
    try:
        with open(acf, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:
        return None
    body = _vdf_section_text(txt, "WorkshopItemsInstalled")
    if not body.strip():
        if re.search(r'"WorkshopItemsInstalled"\s*\{\s*\}', txt):
            return set()
        return None
    ids = set(re.findall(r'"(\d+)"\s*\{', body))
    return ids if ids else None


def detect_paths() -> dict:
    """自动探测：返回候选路径（不保证存在，调用方自行判断）"""
    info = {"modsconfig": "", "workshop": "", "workshop_extra": [], "mods": "",
            "mods_extra": [], "steam_libs": [], "game_dir": "", "notes": []}
    mc = default_modsconfig()
    if os.path.isfile(mc):
        info["modsconfig"] = mc
    else:
        # 有些机器上账号目录不同，扫一遍 AppData\LocalLow 下的同级 Config
        ll = os.path.dirname(os.path.dirname(mc))
        try:
            for name in os.listdir(ll):
                cand = os.path.join(ll, name, "Config", "ModsConfig.xml")
                if os.path.isfile(cand):
                    info["modsconfig"] = cand
                    break
        except Exception:
            pass
    libs = _dedup_paths(steam_libraries())
    info["steam_libs"] = libs
    ws_cands, gd_cands = [], []
    for lib in libs:
        ws = os.path.join(lib, "steamapps", "workshop", "content", WORKSHOP_APPID)
        if os.path.isdir(ws):
            ws_cands.append(ws)
        gd = os.path.join(lib, "steamapps", "common", "RimWorld")
        if os.path.isdir(gd):
            gd_cands.append(gd)
    if ws_cands:
        # 多库时优先选真正有内容的 Workshop 目录，避免选中同名的空目录；
        # 其余有内容的工坊目录也保留在 workshop_extra 中一起扫描。
        non_empty = [p for p in ws_cands if _dir_has_subdir(p)]
        info["workshop"] = (non_empty or ws_cands)[0]
        info["workshop_extra"] = [p for p in ws_cands
                                  if os.path.normcase(p) != os.path.normcase(info["workshop"])]
        if len(ws_cands) > 1:
            info["notes"].append("发现 {} 个创意工坊候选目录，使用：{}；其余一并参与扫描".format(
                len(ws_cands), info["workshop"]))
    if gd_cands:
        info["game_dir"] = gd_cands[0]
    # 本地 Mods：同时考虑游戏目录 Mods 与 LocalLow\Mods，尽量都纳入扫描
    local_cands = []
    if info["game_dir"]:
        local_cands.append(os.path.join(info["game_dir"], "Mods"))
    local_cands.append(os.path.join(local_low_dir(), "Mods"))
    local_cands = [p for p in _dedup_paths(local_cands) if os.path.isdir(p)]
    non_empty = [p for p in local_cands if _dir_has_subdir(p)]
    if local_cands:
        info["mods"] = (non_empty or local_cands)[0]
    info["mods_extra"] = [p for p in local_cands
                          if os.path.normcase(p) != os.path.normcase(info["mods"])]
    if len(local_cands) > 1:
        info["notes"].append("检测到多个本地 Mods 目录，都会参与扫描：{}".format(
            "；".join(local_cands)))
    return info


# ================================================================== XML 读写


def _read_text(path: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
        except OSError:
            return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def parse_modsconfig(path: str) -> dict:
    """只读解析 ModsConfig.xml：activeMods 顺序即加载顺序"""
    out = {"path": path, "active": [], "known": [], "tag": "activeMods",
           "error": "", "mtime": 0}
    if not path or not os.path.isfile(path):
        out["error"] = "文件不存在"
        return out
    try:
        out["mtime"] = int(os.path.getmtime(path))
    except OSError:
        pass
    try:
        root = ET.fromstring(_read_text(path).encode("utf-8"))
    except Exception as e:
        out["error"] = "XML 解析失败：{}".format(e)
        return out
    node = root.find("activeMods")
    tag = "activeMods"
    if node is None:
        for alt in ("mods", "activeModsByVersion"):   # 旧版/异常格式兜底
            node = root.find(alt)
            if node is not None:
                tag = alt
                break
    out["tag"] = tag
    if node is not None:
        for li in node.findall("li"):
            v = (li.text or "").strip()
            if v and v not in out["active"]:      # 极端情况下的重复条目只留一次
                out["active"].append(v)
    kn = root.find("knownExpansions")
    if kn is not None:
        for li in kn.findall("li"):
            v = (li.text or "").strip()
            if v and v not in out["known"]:
                out["known"].append(v)
    if not out["active"]:
        out["error"] = out["error"] or "没有找到任何启用的 Mod"
    return out


def _local_tag(tag) -> str:
    return str(tag or "").split("}", 1)[-1]


def _child_local(el, name: str):
    if el is None:
        return None
    for c in el:
        if _local_tag(c.tag) == name:
            return c
    return None


def _node_text(el) -> str:
    if el is None or el.text is None:
        return ""
    return el.text.strip()


def read_about(mod_dir: str) -> dict:
    """读 About/About.xml（兼容根目录 About.xml）；缺失/损坏/解析失败均有明确字段"""
    res = {"pkg": "", "name": "", "ver": "", "supported": [], "deps": [],
           "loadAfter": [], "loadBefore": [], "forceLoadAfter": [],
           "forceLoadBefore": [], "incompatibleWith": [],
           "missing": True, "url": "", "found": False, "parseOk": False,
           "error": "", "aboutPath": "", "notes": []}
    p = ""
    for cand in (os.path.join(mod_dir, "About", "About.xml"),
                 os.path.join(mod_dir, "About.xml")):
        try:
            if os.path.isfile(cand):
                p = cand
                break
        except OSError:
            continue
    if not p:
        res["error"] = "缺少 About/About.xml"
        return res
    res["found"] = True
    res["aboutPath"] = p
    try:
        with open(p, "rb") as f:
            raw = f.read()
    except OSError as e:
        res["error"] = "读取 About.xml 失败：{}".format(e)
        return res
    txt = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            txt = raw.decode(enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if txt is None:
        txt = raw.decode("utf-8", errors="replace")
        res["notes"].append("About.xml 编码无法识别，已按 UTF-8 替换字符读取")
    if not txt.strip():
        res["error"] = "About.xml 为空"
        return res
    res["missing"] = False
    try:
        xml_txt = re.sub(r"^\s*<\?xml[^>]*\?>", "", txt, count=1)
        root = ET.fromstring(xml_txt.encode("utf-8"))
    except Exception as e:
        # 有些 mod 的 About.xml 带 BOM/非法字符，退化成正则兜底（只取简单字段）
        res["parseOk"] = False
        res["error"] = "About.xml 解析失败：{}".format(e)
        m = re.search(r"<packageId>\s*([^<]+?)\s*</packageId>", txt, re.I)
        res["pkg"] = m.group(1).strip() if m else ""
        m = re.search(r"<name>\s*([^<]+?)\s*</name>", txt, re.I)
        res["name"] = m.group(1).strip() if m else ""
        m = re.search(r"<modVersion>\s*([^<]*?)\s*</modVersion>", txt, re.I)
        res["ver"] = m.group(1).strip() if m else ""
        if res["pkg"]:
            res["notes"].append("About.xml 解析失败，已用正则兜底提取 PackageId")
        return res
    res["parseOk"] = True
    res["pkg"] = _node_text(_child_local(root, "packageId"))
    res["name"] = (_node_text(_child_local(root, "name"))
                   or _node_text(_child_local(root, "modName")))
    res["ver"] = _node_text(_child_local(root, "modVersion"))
    res["url"] = _node_text(_child_local(root, "url"))
    sv = _child_local(root, "supportedVersions")
    if sv is not None:
        for li in sv:
            if _local_tag(li.tag) != "li":
                continue
            v = _node_text(li)
            if v:
                res["supported"].append(v)
    for dep_node in root:
        if _local_tag(dep_node.tag) != "modDependencies":
            continue
        for li in dep_node:
            if _local_tag(li.tag) != "li":
                continue
            d = {"pkg": "", "name": "", "ver": "", "minVer": ""}
            for cn in li:
                ct = _local_tag(cn.tag)
                if ct == "packageId":
                    d["pkg"] = (_node_text(cn) or "").strip().lower()
                elif ct in ("displayName", "name"):
                    d["name"] = _node_text(cn)
                elif ct in ("version", "requiredVersion"):
                    d["ver"] = _node_text(cn)
                elif ct in ("minVersion", "minimumVersion"):
                    d["minVer"] = _node_text(cn)
            if d["pkg"]:
                res["deps"].append(d)
    # V4.6：额外读取加载顺序约束与不兼容声明（用于自动配置/加载顺序校验）
    for tag in ("loadAfter", "loadBefore", "forceLoadAfter",
                "forceLoadBefore", "incompatibleWith"):
        node = _child_local(root, tag)
        if node is None:
            continue
        for li in node:
            if _local_tag(li.tag) != "li":
                continue
            v = (_node_text(li) or "").strip().lower()
            if v and v not in res[tag]:
                res[tag].append(v)
    return res


# ================================================================== 扫描 + 指纹


class ScanError(Exception):
    pass


class TaskCancelled(Exception):
    """用户点击「停止」取消了当前后台任务：后台线程在安全点抛出它并退出"""
    pass


def _check_cancel(cancel) -> None:
    """cancel 为 threading.Event（或 None）；已置位则抛出 TaskCancelled"""
    if cancel is not None and cancel.is_set():
        raise TaskCancelled("用户手动停止")


class Scanner:
    """只读扫描：ModsConfig + 创意工坊 + 本地 Mods → 清单"""

    def __init__(self, paths: dict, cache_path: str = "", on_progress=None, role="A",
                 on_detail=None, cancel=None, fresh_dirs=None):
        self.paths = paths
        self.cache_path = cache_path
        self.on_progress = on_progress or (lambda *a, **k: None)
        self.on_detail = on_detail or (lambda *a, **k: None)
        self.cancel = cancel          # 可选取消信号（只读检查，不改变任何扫描/哈希结果）
        self.role = role
        self.fresh_dirs = [os.path.normcase(os.path.abspath(d)) for d in (fresh_dirs or []) if d]
        self.cache = {"v": SCAN_CACHE_SCHEMA, "mods": {}}
        self.cache_dirty = False
        self.cache_hit = 0
        self.cache_miss = 0
        self._discovery = None
        self._workshop_allowed_cache = {}
        self._active_packages = set()
        self._fp_ctx = {}
        self.scan_report = None
        self._load_cache()
        # V4：同步写入过的目录强制重新计算指纹，避免替换目录后 mtime/size 碰巧相同导致缓存假命中
        if self.fresh_dirs and self.cache.get("mods"):
            for d in self.fresh_dirs:
                if d in self.cache["mods"]:
                    self.cache["mods"].pop(d, None)
                    self.cache_dirty = True

    # ---------- 缓存 ----------
    def _load_cache(self) -> None:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and d.get("v") in (1, SCAN_CACHE_SCHEMA) \
                    and isinstance(d.get("mods"), dict):
                d["v"] = SCAN_CACHE_SCHEMA
                self.cache = d
        except Exception:
            self.cache = {"v": SCAN_CACHE_SCHEMA, "mods": {}}

    def save_cache(self) -> None:
        if not self.cache_path or not self.cache_dirty:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            self.cache["v"] = SCAN_CACHE_SCHEMA
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cache, f, ensure_ascii=False)
            os.replace(tmp, self.cache_path)
            self.cache_dirty = False
        except Exception:
            pass

    def _workshop_allowed_ids(self, root: str):
        try:
            key = os.path.normcase(os.path.normpath(os.path.abspath(root)))
        except Exception:
            key = root
        if key not in self._workshop_allowed_cache:
            self._workshop_allowed_cache[key] = read_workshop_subscribed_ids(root)
        return self._workshop_allowed_cache[key]

    # ---------- 目录发现（V4.1：多根目录 + 递归层级 + 诊断） ----------
    def _has_about_file(self, d: str) -> bool:
        try:
            return (os.path.isfile(os.path.join(d, "About", "About.xml"))
                    or os.path.isfile(os.path.join(d, "About.xml")))
        except OSError:
            return False

    def _looks_like_mod(self, d: str) -> bool:
        try:
            entries = os.listdir(d)
        except OSError:
            return False
        for nm in entries:
            low = nm.lower()
            if low in MOD_SIGNAL_DIRS:
                return True
            if low.endswith(".dll"):
                return True
        return False

    def _effective_roots(self) -> list:
        """收集全部有效扫描根（去重，保留来源类型）"""
        roots = []
        seen = set()

        def add(kind, path):
            if not path:
                return
            try:
                ap = os.path.normpath(os.path.abspath(path))
            except Exception:
                return
            k = os.path.normcase(ap)
            if k in seen:
                return
            seen.add(k)
            roots.append({"kind": kind, "path": ap})

        add("workshop", self.paths.get("workshop"))
        for extra in self.paths.get("workshop_extra") or []:
            add("workshop", extra)
        add("mods", self.paths.get("mods"))
        gd = resolve_game_dir(self.paths)
        if gd:
            gm = os.path.join(gd, "Mods")
            if os.path.isdir(gm):
                add("mods", gm)
        for extra in self.paths.get("mods_extra") or []:
            add("mods", extra)
        if gd:
            add("data", os.path.join(gd, "Data"))
        return roots

    def _make_discovered(self, d, kind, folder, wid, depth, root, wrapper,
                         errors, warnings):
        about = read_about(d)
        pkg_raw = (about.get("pkg") or "").strip()
        pkg = pkg_raw.lower()
        notes = list(about.get("notes") or [])
        if wrapper:
            notes.append("位于嵌套容器目录：{}".format(wrapper))
        if about.get("aboutPath"):
            ap = about["aboutPath"].replace("\\", "/").lower()
            if not ap.endswith("/about/about.xml"):
                notes.append("使用非标准位置 About.xml（根目录）")
        valid = bool(about.get("found") and not about.get("missing") and pkg)
        reason = ""
        if not valid:
            if not about.get("found"):
                reason = "缺少 About/About.xml"
            elif about.get("missing"):
                reason = about.get("error") or "About.xml 为空或无法读取"
            else:
                reason = "About.xml 缺少 PackageId"
        # 解析失败 / 读取失败：记录到 errors（即使正则兜底提取成功也明确留痕）
        aerr = about.get("error") or ""
        if aerr:
            if about.get("found") and not about.get("missing"):
                errors.append({"path": d, "root": root, "root_kind": kind,
                               "reason": aerr, "kind": "about"})
        if notes:
            for nt in notes:
                warnings.append({"path": d, "root": root, "root_kind": kind,
                                 "note": nt})
        return {
            "pkg": pkg, "pkgRaw": pkg_raw,
            "name": about.get("name") or folder,
            "ver": about.get("ver") or "",
            "about": about,
            "src": kind, "dir": d, "workshopId": wid or "",
            "folder": folder, "root": root, "root_kind": kind, "depth": depth,
            "wrapper": wrapper or "",
            "valid": valid, "reason": reason, "notes": notes,
            "aboutError": aerr, "parseOk": bool(about.get("parseOk")) if about.get("found") else False,
            "enabled": False,
        }

    def _scan_dir_recursive(self, d, depth, info, root, kind, wid_hint, top_name,
                            discovered, invalid_entries, errors, warnings, skipped):
        """深度优先发现 Mod 目录；找到有效/含 About 的目录后停止向内部递归"""
        _check_cancel(self.cancel)
        info["traversed"] += 1
        base = os.path.basename(d)
        if depth > 0 and self._has_about_file(d):
            wid = base if (kind == "workshop" and base.isdigit()) else (wid_hint or "")
            wrapper = top_name if (top_name and top_name.lower() != base.lower()) else ""
            rec = self._make_discovered(d, kind, base, wid, depth, root, wrapper,
                                        errors, warnings)
            discovered.append(rec)
            return True
        try:
            entries = sorted(os.listdir(d), key=lambda x: x.lower())
        except OSError as e:
            errors.append({"path": d, "root": root, "root_kind": kind,
                           "reason": "无法读取目录：{}".format(e), "kind": "read"})
            return False
        # 工坊根目录顶层只认 Steam 已订阅的条目目录；未订阅残留目录游戏不会加载
        ws_allowed = (self._workshop_allowed_ids(root)
                      if (kind == "workshop" and depth == 0) else None)
        found = False
        for nm in entries:
            _check_cancel(self.cancel)
            child = os.path.join(d, nm)
            try:
                is_dir = os.path.isdir(child)
            except OSError as e:
                errors.append({"path": child, "root": root, "root_kind": kind,
                               "reason": "无法访问路径：{}".format(e), "kind": "stat"})
                continue
            if not is_dir:
                continue
            if ws_allowed is not None and nm not in ws_allowed:
                info["unsubscribedSkipped"] = int(info.get("unsubscribedSkipped") or 0) + 1
                continue
            low = nm.lower()
            if low in SKIP_DIRS:
                skipped.append({"path": child, "root": root, "root_kind": kind,
                                "reason": "忽略目录（缓存/版本控制/系统目录）"})
                continue
            if low in TEMP_DIR_NAMES and not self._has_about_file(child):
                skipped.append({"path": child, "root": root, "root_kind": kind,
                                "reason": "忽略临时/缓存目录"})
                continue
            child_depth = depth + 1
            if child_depth > MAX_NEST_DEPTH:
                skipped.append({"path": child, "root": root, "root_kind": kind,
                                "reason": "嵌套层级超过 {} 层，已跳过".format(MAX_NEST_DEPTH)})
                continue
            next_top = nm if depth == 0 else (top_name or nm)
            next_wid = wid_hint
            if kind == "workshop" and depth == 0 and nm.isdigit():
                next_wid = nm
            elif kind == "workshop" and depth > 0 and base.isdigit() and not next_wid:
                # workshop/数字ID/额外层/ModName 的情况：沿用上层数字 ID
                next_wid = base
            if self._has_about_file(child):
                self._scan_dir_recursive(child, child_depth, info, root, kind,
                                         next_wid, next_top, discovered,
                                         invalid_entries, errors, warnings, skipped)
                found = True
                continue
            sub_found = self._scan_dir_recursive(
                child, child_depth, info, root, kind, next_wid, next_top,
                discovered, invalid_entries, errors, warnings, skipped)
            if sub_found:
                found = True
                continue
            # 该目录下没有发现任何带 About 的 Mod：区分不完整 Mod 与普通/缓存目录
            is_ws_id = (kind == "workshop" and depth == 0 and nm.isdigit())
            if is_ws_id or self._looks_like_mod(child):
                invalid_entries.append({
                    "path": child, "root": root, "root_kind": kind,
                    "folder": nm, "src": kind, "depth": child_depth,
                    "reason": "缺少 About/About.xml（目录含 Mod 结构或位于工坊 ID 目录）"
                              if not self._has_about_file(child) else "About.xml 无效",
                    "valid": False, "pkg": "", "name": nm, "ver": "",
                    "workshopId": nm if is_ws_id else (next_wid or ""),
                    "wrapper": next_top if (depth > 0) else "",
                })
            else:
                skipped.append({"path": child, "root": root, "root_kind": kind,
                                "reason": "未发现 About.xml 或 Mod 结构，按普通目录跳过"})
        return found

    def _discover_all(self):
        """执行完整目录发现并生成诊断数据；取消时抛出 TaskCancelled 且不缓存半成品"""
        roots = self._effective_roots()
        discovered, invalid_entries, errors, warnings, skipped = [], [], [], [], []
        roots_info = []
        for r in roots:
            root = r["path"]
            kind = r["kind"]
            info = {"kind": kind, "path": root, "exists": os.path.isdir(root),
                    "traversed": 0, "modDirs": 0, "valid": 0,
                    "invalid": 0, "failed": 0, "skipped": 0,
                    "unsubscribedSkipped": 0, "notes": []}
            roots_info.append(info)
            if not info["exists"]:
                info["notes"].append("目录不存在")
                # 仍然记录 skipped，方便诊断路径配置错误
                skipped.append({"path": root, "root": root, "root_kind": kind,
                                "reason": "根目录不存在"})
                continue
            try:
                if self._has_about_file(root):
                    # 直接把某个 Mod 目录本身当作根目录的情况
                    rec = self._make_discovered(
                        root, kind, os.path.basename(root), "", 0, root, "",
                        errors, warnings)
                    discovered.append(rec)
                    info["traversed"] += 1
                else:
                    self._scan_dir_recursive(
                        root, 0, info, root, kind, "", "", discovered,
                        invalid_entries, errors, warnings, skipped)
            except TaskCancelled:
                raise
            except Exception as e:
                errors.append({"path": root, "root": root, "root_kind": kind,
                               "reason": "扫描根目录异常：{}".format(e), "kind": "root"})
            if kind == "workshop" and int(info.get("unsubscribedSkipped") or 0) > 0:
                info["notes"].append(
                    "按 Steam 订阅记录跳过 {} 个未订阅创意工坊目录（游戏不会加载未订阅目录，文件保留不动）".format(
                        int(info.get("unsubscribedSkipped") or 0)))
        # 统计与重复分析
        root_map = {os.path.normcase(ri["path"]): ri for ri in roots_info}
        for rec in discovered:
            ri = root_map.get(os.path.normcase(rec["root"]))
            if ri:
                ri["modDirs"] += 1
                if rec["valid"]:
                    ri["valid"] += 1
                else:
                    ri["invalid"] += 1
        for inv in invalid_entries:
            ri = root_map.get(os.path.normcase(inv["root"]))
            if ri:
                ri["modDirs"] += 1
                ri["invalid"] += 1
        for e in errors:
            ri = root_map.get(os.path.normcase(e["root"]))
            if ri:
                ri["failed"] += 1
        for sk in skipped:
            ri = root_map.get(os.path.normcase(sk["root"]))
            if ri:
                ri["skipped"] += 1
        active_set = set(getattr(self, "_active_packages", None) or [])
        valid_recs = [r for r in discovered if r["valid"]]
        by_pkg = {}
        for rec in valid_recs:
            rec["enabled"] = rec["pkg"] in active_set
            by_pkg.setdefault(rec["pkg"], []).append(rec)
        dup_groups = []
        for pkg, lst in sorted(by_pkg.items()):
            if len(lst) > 1:
                dup_groups.append({
                    "pkg": pkg, "name": lst[0].get("name") or pkg,
                    "count": len(lst),
                    "items": [{"path": x["dir"], "src": x["src"],
                               "folder": x["folder"], "workshopId": x.get("workshopId") or "",
                               "ver": x.get("ver") or "", "depth": x.get("depth", 1),
                               "enabled": bool(x.get("enabled"))} for x in lst],
                })
        result = {
            "discovered": discovered,
            "invalidEntries": invalid_entries,
            "errors": errors,
            "warnings": warnings,
            "skipped": skipped,
            "roots": roots_info,
            "duplicates": dup_groups,
        }
        return result

    def _ensure_discovered(self):
        if getattr(self, "_discovery", None) is None:
            self._discovery = self._discover_all()
        return self._discovery

    def _iter_mod_dirs(self):
        """兼容旧接口：产出已成功识别的 (src, dirpath, workshop_id)"""
        disc = self._ensure_discovered()
        for rec in disc["discovered"]:
            if rec["valid"]:
                yield (rec["src"], rec["dir"], rec.get("workshopId") or "")

    def build_index(self) -> dict:
        """packageId -> [记录]；同 ID 多来源全部保留，不做合并"""
        idx = {}
        disc = self._ensure_discovered()
        for rec in disc["discovered"]:
            if not rec["valid"]:
                continue
            idx.setdefault(rec["pkg"], []).append(rec)
        return idx

    # ---------- 单目录指纹 ----------
    def _record_fp_error(self, path: str, reason: str, kind: str = "file", ctx=None):
        disc = self._discovery
        if disc is None:
            return
        ctx = ctx if ctx is not None else (self._fp_ctx or {})
        root = ctx.get("root") or ""
        rkind = ctx.get("root_kind") or ""
        disc["errors"].append({"path": path, "root": root, "root_kind": rkind,
                               "reason": reason, "kind": kind})
        for ri in disc.get("roots") or []:
            if os.path.normcase(ri.get("path") or "") == os.path.normcase(root):
                ri["failed"] = int(ri.get("failed") or 0) + 1
                break

    def _walk_collect(self, root: str):
        """线程安全的目录遍历：只读取文件系统并返回 (files, errors)，不修改共享状态。"""
        files = []
        errs = []

        def _onerr(e):
            errs.append((getattr(e, "filename", root) or root,
                         "遍历目录失败：{}".format(e), "walk"))
        try:
            walker = os.walk(root, onerror=_onerr)
        except Exception as e:
            errs.append((root, "无法遍历目录：{}".format(e), "walk"))
            return files, errs
        for dirpath, dirnames, filenames in walker:
            _check_cancel(self.cancel)
            dirnames[:] = sorted([x for x in dirnames if x.lower() not in SKIP_DIRS])
            for fn in sorted(filenames):
                if fn.lower() in JUNK_NAMES:
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError as e:
                    errs.append((full, "无法读取文件信息：{}".format(e), "stat"))
                    continue
                rel = os.path.relpath(full, root).replace("\\", "/")
                files.append((rel, st.st_size, int(st.st_mtime_ns)))
        return files, errs

    def _walk(self, root: str):
        files, errs = self._walk_collect(root)
        for path, reason, kind in errs:
            self._record_fp_error(path, reason, kind)
        return files

    def _emit_detail(self, data: dict) -> None:
        """扫描细粒度进度回调（只通知状态，不参与任何计算结果；异常不影响扫描）"""
        try:
            self.on_detail(data)
        except Exception:
            pass

    def fingerprint(self, mod_dir: str, need_files: bool = True, on_file=None,
                    hash_pool=None, prewalk=None) -> dict:
        """逐文件记录 路径/大小/修改时间/哈希；命中缓存则跳过重算。
        未命中的文件通过有界 hash_pool 并行计算 SHA-256，结果按原路径顺序汇总；
        缓存写入与进度回调仍在调用线程执行，避免跨线程更新共享状态。"""
        cached = self.cache["mods"].get(os.path.normcase(mod_dir)) or {}
        cfiles = cached.get("files") or {}
        raw = prewalk if prewalk is not None else self._walk(mod_dir)
        nfiles = len(raw)
        hits = {}
        misses = []
        for idx, (rel, size, mtime) in enumerate(raw):
            key = rel.lower()
            ent = cfiles.get(key)
            if ent and len(ent) >= 3 and ent[0] == size and ent[1] == mtime and ent[2]:
                hits[idx] = ent[2]
                self.cache_hit += 1
            else:
                misses.append(idx)
        futures = {}
        if hash_pool is not None and len(misses) > 1:
            for idx in misses:
                rel, size, _mtime = raw[idx]
                full = os.path.join(mod_dir, rel.replace("/", os.sep))
                try:
                    futures[idx] = hash_pool.submit(self._sha256, full, self.cancel)
                except Exception:
                    futures[idx] = None
        out_files = []
        file_hashes = []
        new_cfiles = {}
        total = 0
        cache_changed = False
        try:
            for fi, (rel, size, mtime) in enumerate(raw):
                _check_cancel(self.cancel)
                total += size
                key = rel.lower()
                hit = fi in hits
                if hit:
                    h = hits[fi]
                else:
                    fut = futures.get(fi)
                    if fut is not None:
                        h = fut.result()
                    else:
                        h = self._sha256(os.path.join(mod_dir, rel.replace("/", os.sep)),
                                         cancel=self.cancel)
                    self.cache_miss += 1
                    cache_changed = True
                new_cfiles[key] = [size, mtime, h]
                file_hashes.append((rel.lower(), size, h))
                if need_files:
                    out_files.append({"p": rel, "s": size, "h": h[:16], "sha": h})
                if on_file is not None:
                    try:
                        on_file(fi + 1, nfiles, rel, hit)
                    except Exception:
                        pass
        except Exception:
            for fut in futures.values():
                if fut is not None:
                    try:
                        fut.cancel()
                    except Exception:
                        pass
            raise
        # 文件集合变化或任意文件重新哈希都写回缓存；同时移除已不存在的旧条目
        if set(new_cfiles.keys()) != set(cfiles.keys()):
            cache_changed = True
        if cache_changed or not cached:
            self.cache_dirty = True
        self.cache["mods"][os.path.normcase(mod_dir)] = {
            "sig": [len(raw), total, max([m for _, _, m in raw], default=0)],
            "files": new_cfiles,
        }
        # 内容哈希：按「相对路径小写 + 大小 + 完整哈希」排序后汇总
        hh = hashlib.sha256()
        for rel, size, h in sorted(file_hashes):
            hh.update("{}\0{}\0{}\n".format(rel, size, h).encode("utf-8"))
        return {"fileCount": len(raw), "bytes": total,
                "contentHash": hh.hexdigest(), "files": out_files}

    @staticmethod
    def _sha256(path: str, cancel=None) -> str:
        """高吞吐 SHA-256：零缓冲 + readinto + 复用缓冲区，不把大文件整体读入内存。"""
        h = hashlib.sha256()
        buf = bytearray(HASH_BUFFER_SIZE)
        mv = memoryview(buf)
        try:
            with open(path, "rb", buffering=0) as f:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise TaskCancelled("用户手动停止")
                    try:
                        n = f.readinto(mv)
                    except OSError:
                        return "ERR"
                    if not n:
                        break
                    h.update(mv[:n])
        except OSError:
            return "ERR"
        finally:
            try:
                mv.release()
            except Exception:
                pass
        return h.hexdigest()

    # ---------- 游戏版本 / DLC ----------
    def game_info(self, modsconfig: dict) -> dict:
        info = {"version": "", "versionSrc": "", "core": "",
                "dlcs": [], "known": list(modsconfig.get("known") or [])}
        gd = self.paths.get("game_dir") or ""
        core_dirs = [os.path.join(gd, "Data", "Core"), os.path.join(gd, "Mods", "Core")] if gd else []
        for cd in core_dirs:
            if os.path.isfile(os.path.join(cd, "About", "About.xml")):
                a = read_about(cd)
                if a.get("ver"):
                    info["version"] = a["ver"]
                    info["versionSrc"] = cd.replace(gd + os.sep, "") + "/About.xml"
                    break
        if not info["version"]:
            vt = os.path.join(gd, "Version.txt") if gd else ""
            if vt and os.path.isfile(vt):
                info["version"] = _read_text(vt).strip().splitlines()[0][:40]
                info["versionSrc"] = "Version.txt"
        # 官方 DLC：安装目录 Data/<DLC>/About/About.xml
        if gd and os.path.isdir(os.path.join(gd, "Data")):
            for name in sorted(os.listdir(os.path.join(gd, "Data"))):
                d = os.path.join(gd, "Data", name)
                if not os.path.isdir(d):
                    continue
                a = read_about(d)
                pkg = (a.get("pkg") or "").lower()
                if pkg.startswith(OFFICIAL_PREFIX) and pkg != OFFICIAL_PREFIX:
                    info["dlcs"].append({"pkg": pkg, "name": a.get("name") or name,
                                         "ver": a.get("ver") or ""})
        return info

    def _build_scan_report(self, active, order, missing, mods, elapsed) -> dict:
        disc = self._discovery or self._discover_all()
        valid_recs = [r for r in disc["discovered"] if r["valid"]]
        by_pkg = {}
        for r in valid_recs:
            by_pkg.setdefault(r["pkg"], []).append(r)
        invalid_list = []
        for r in disc["discovered"]:
            if not r["valid"]:
                invalid_list.append({
                    "path": r["dir"], "root": r["root"], "root_kind": r.get("root_kind") or r["src"],
                    "folder": r["folder"], "src": r["src"], "depth": r.get("depth", 1),
                    "workshopId": r.get("workshopId") or "",
                    "wrapper": r.get("wrapper") or "",
                    "pkg": r.get("pkg") or "", "name": r.get("name") or r["folder"],
                    "ver": r.get("ver") or "", "reason": r.get("reason") or "无效 Mod 目录",
                    "valid": False,
                })
        for inv in disc["invalidEntries"]:
            item = dict(inv)
            item.setdefault("reason", "无效或不完整 Mod 目录")
            invalid_list.append(item)
        installed = []
        for r in disc["discovered"]:
            installed.append({
                "pkg": r["pkg"], "name": r["name"], "ver": r.get("ver") or "",
                "src": r["src"], "folder": r["folder"],
                "workshopId": r.get("workshopId") or "",
                "path": r["dir"], "root": r["root"], "depth": r.get("depth", 1),
                "wrapper": r.get("wrapper") or "", "valid": bool(r["valid"]),
                "enabled": bool(r.get("enabled")), "reason": r.get("reason") or "",
                "notes": list(r.get("notes") or []),
                "supported": list((r.get("about") or {}).get("supported") or []),
                "deps": list((r.get("about") or {}).get("deps") or []),
                "loadAfter": list((r.get("about") or {}).get("loadAfter") or []),
                "loadBefore": list((r.get("about") or {}).get("loadBefore") or []),
                "forceLoadAfter": list((r.get("about") or {}).get("forceLoadAfter") or []),
                "forceLoadBefore": list((r.get("about") or {}).get("forceLoadBefore") or []),
                "incompatibleWith": list((r.get("about") or {}).get("incompatibleWith") or []),
            })
        for inv in invalid_list:
            if any(os.path.normcase(x.get("path") or "") == os.path.normcase(inv.get("path") or "")
                   for x in installed):
                continue
            installed.append({
                "pkg": inv.get("pkg") or "", "name": inv.get("name") or inv.get("folder") or "",
                "ver": inv.get("ver") or "", "src": inv.get("src") or inv.get("root_kind") or "",
                "folder": inv.get("folder") or "", "workshopId": inv.get("workshopId") or "",
                "path": inv.get("path") or "", "root": inv.get("root") or "",
                "depth": inv.get("depth", 1), "wrapper": inv.get("wrapper") or "",
                "valid": False, "enabled": False,
                "reason": inv.get("reason") or "", "notes": [],
            })
        installed.sort(key=lambda x: ((x.get("pkg") or "~"), x.get("src") or "", x.get("path") or ""))
        roots = disc["roots"]
        dup_groups = disc["duplicates"]
        active_set = set(x.strip().lower() for x in active)
        found_active = sum(1 for p in active_set if p in by_pkg)
        active_valid_dirs = sum(1 for r in valid_recs if r["pkg"] in active_set)
        inactive_valid_dirs = len(valid_recs) - active_valid_dirs
        errors = disc["errors"]
        warnings = disc["warnings"]
        skipped = disc["skipped"]
        totals = {
            "roots": len(roots),
            "traversed": sum(int(ri.get("traversed") or 0) for ri in roots),
            "modDirs": sum(int(ri.get("modDirs") or 0) for ri in roots),
            "valid": len(valid_recs),
            "uniquePackages": len(by_pkg),
            "activeRequested": len(active),
            "activeFound": found_active,
            "activeMissing": len(missing),
            "activeValidDirs": active_valid_dirs,
            "inactiveValidDirs": inactive_valid_dirs,
            "duplicates": len(dup_groups),
            "duplicateExtra": sum(max(0, int(g.get("count") or 1) - 1) for g in dup_groups),
            "invalid": len(invalid_list),
            "failed": len(errors),
            "warnings": len(warnings),
            "skipped": len(skipped),
            "compared": len(order),
            "records": len(mods),
            "elapsed": round(elapsed, 1),
        }
        return {
            "schema": 1,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "roots": roots,
            "totals": totals,
            "duplicates": dup_groups,
            "invalid": invalid_list,
            "errors": errors,
            "warnings": warnings,
            "skipped": skipped,
            "_installed": installed,
        }

    # ---------- 主流程 ----------
    def scan(self, role="A") -> dict:
        t0 = time.time()
        _check_cancel(self.cancel)
        mc = parse_modsconfig(self.paths.get("modsconfig") or "")
        if mc.get("error") and not mc.get("active"):
            raise ScanError("ModsConfig.xml 读取失败：{}".format(mc["error"]))
        active = mc["active"]
        n_active = max(1, len(active))
        self.on_progress(0.02, "已读到启用列表：{} 个".format(len(active)))
        self._emit_detail({"phase": "meta", "done": 0, "total": len(active),
                           "name": "", "action": "已读取启用列表（ModsConfig.xml）",
                           "pct": 0.03})

        self._active_packages = set(x.strip().lower() for x in active)
        self._discovery = None
        disc = self._ensure_discovered()
        idx = self.build_index()
        n_dirs = sum(len(v) for v in idx.values())
        tot_mod_dirs = sum(int(ri.get("modDirs") or 0) for ri in disc["roots"])
        self.on_progress(0.10, "已发现 {} 个 Mod 目录，识别 {} 个有效 Mod".format(
            tot_mod_dirs, n_dirs))
        self._emit_detail({"phase": "index", "done": 0, "total": len(active),
                           "name": "", "action": "已遍历 {} 个目录，发现 {} 个 Mod 目录（有效 {} 个），开始逐个读取文件".format(
                               sum(int(ri.get("traversed") or 0) for ri in disc["roots"]),
                               tot_mod_dirs, n_dirs),
                           "pct": 0.10})

        mods = {}
        order = []
        missing = []
        multi = []
        walk_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=SCAN_WORKERS, thread_name_prefix="mcon-walk")
        hash_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=SCAN_WORKERS, thread_name_prefix="mcon-hash")
        walk_futs = {}
        try:
            # 先并行遍历所有启用 Mod 目录（只读 stat，不写共享状态），主线程再按原顺序处理
            seen_rec_ids = set()
            for pkg in active:
                key = pkg.strip().lower()
                for rec in (idx.get(key) or []):
                    rid = id(rec)
                    if rid in seen_rec_ids:
                        continue
                    seen_rec_ids.add(rid)
                    walk_futs[rid] = walk_pool.submit(self._walk_collect, rec["dir"])

            for i, pkg in enumerate(active):
                _check_cancel(self.cancel)
                key = pkg.strip().lower()
                recs = idx.get(key) or []
                order.append(key)
                # 当前 Mod 的显示名称（About.xml 的 name，拿不到时用 PackageId / 目录名）
                disp = key
                if recs:
                    a0 = recs[0].get("about") or {}
                    disp = clean_display_name(a0.get("name")) or recs[0].get("folder") or key
                base_pct = 0.10 + 0.88 * i / n_active
                self._emit_detail({"phase": "hash", "done": i, "total": len(active),
                                   "name": disp, "pkg": key, "file_i": 0, "file_total": 0,
                                   "action": "正在读取 Mod 信息", "pct": base_pct})
                if not recs:
                    missing.append({"pkg": key, "name": "", "path": "（未找到目录）"})
                    mods[key + "||missing"] = {
                        "key": key + "||missing", "pkg": key, "name": "", "src": "missing",
                        "folder": "", "path": "", "ver": "", "supported": [], "deps": [],
                        "fileCount": 0, "bytes": 0, "contentHash": "", "hashMode": "strict",
                        "files": [], "missingAbout": True, "missingDir": True,
                    }
                    self._emit_detail({"phase": "hash_done", "done": i + 1, "total": len(active),
                                       "name": disp, "pkg": key, "action": "未找到 Mod 目录",
                                       "pct": 0.10 + 0.88 * (i + 1) / n_active})
                    continue
                if len(recs) > 1:
                    multi.append({"pkg": key, "sources": [
                        {"src": r["src"], "folder": r["folder"], "path": r["dir"]} for r in recs]})
                n_recs = max(1, len(recs))
                for ri, rec in enumerate(recs):
                    _check_cancel(self.cancel)
                    about = rec["about"]
                    rname = clean_display_name(about.get("name")) or rec["folder"] or key
                    share = 1.0 / n_recs
                    rec_base = i + ri * share

                    def _on_file(fi, ftotal, rel, hit=False, _i=i, _share=share, _rbase=rec_base,
                                 _ri=ri, _nrecs=n_recs, _nm=rname, _key=key, _base=base_pct):
                        frac = (fi / max(1, ftotal)) * _share
                        self._emit_detail({
                            "phase": "hash", "done": _i, "total": len(active), "name": _nm,
                            "pkg": _key, "file_i": fi, "file_total": ftotal,
                            "file_name": rel, "cached": bool(hit),
                            "action": "正在计算文件指纹",
                            "pct": 0.10 + 0.88 * (_rbase + frac) / n_active,
                        })

                    ukey = "{}||{}||{}".format(key, rec["src"], rec["folder"])
                    ctx = {"root": rec.get("root") or "",
                           "root_kind": rec.get("root_kind") or rec["src"]}
                    self._fp_ctx = ctx
                    raw = None
                    wf = walk_futs.get(id(rec))
                    if wf is not None:
                        try:
                            raw, walk_errs = wf.result()
                        except TaskCancelled:
                            raise
                        except Exception as e:
                            self._record_fp_error(rec["dir"], "遍历目录失败：{}".format(e),
                                                  kind="walk", ctx=ctx)
                            raw = None
                        else:
                            for epath, ereason, ekind in walk_errs:
                                self._record_fp_error(epath, ereason, ekind, ctx=ctx)
                    try:
                        fp = self.fingerprint(rec["dir"], on_file=_on_file,
                                              hash_pool=hash_pool, prewalk=raw)
                    except TaskCancelled:
                        raise
                    except Exception as e:
                        self._record_fp_error(rec["dir"], "扫描 Mod 失败：{}".format(e),
                                              kind="mod", ctx=ctx)
                        mods[ukey] = {
                            "key": ukey, "pkg": key,
                            "name": about.get("name") or rec["folder"],
                            "src": rec["src"], "workshopId": rec.get("workshopId") or "",
                            "folder": rec["folder"], "path": rec["dir"],
                            "ver": about.get("ver") or "",
                            "supported": list(about.get("supported") or []),
                            "deps": list(about.get("deps") or []),
                            "loadAfter": list(about.get("loadAfter") or []),
                            "loadBefore": list(about.get("loadBefore") or []),
                            "forceLoadAfter": list(about.get("forceLoadAfter") or []),
                            "forceLoadBefore": list(about.get("forceLoadBefore") or []),
                            "incompatibleWith": list(about.get("incompatibleWith") or []),
                            "fileCount": 0, "bytes": 0,
                            "contentHash": "", "hashMode": "strict",
                            "files": [], "missingAbout": False,
                            "missingDir": False, "multiSource": len(recs) > 1,
                            "scanError": str(e),
                        }
                        continue
                    bad_files = [f.get("p") for f in (fp.get("files") or [])
                                 if f.get("sha") == "ERR" or f.get("h") == "ERR"]
                    if bad_files:
                        self._record_fp_error(
                            rec["dir"],
                            "有 {} 个文件读取失败（SHA-256 校验返回 ERR）：{}".format(
                                len(bad_files), "、".join(str(x) for x in bad_files[:5])),
                            kind="hash", ctx=ctx)
                    mods[ukey] = {
                        "key": ukey, "pkg": key,
                        "name": about.get("name") or rec["folder"],
                        "src": rec["src"], "workshopId": rec.get("workshopId") or "",
                        "folder": rec["folder"], "path": rec["dir"],
                        "ver": about.get("ver") or "",
                        "supported": list(about.get("supported") or []),
                        "deps": list(about.get("deps") or []),
                        "loadAfter": list(about.get("loadAfter") or []),
                        "loadBefore": list(about.get("loadBefore") or []),
                        "forceLoadAfter": list(about.get("forceLoadAfter") or []),
                        "forceLoadBefore": list(about.get("forceLoadBefore") or []),
                        "incompatibleWith": list(about.get("incompatibleWith") or []),
                        "fileCount": fp["fileCount"], "bytes": fp["bytes"],
                        "contentHash": fp["contentHash"], "hashMode": "strict",
                        "files": fp["files"], "missingAbout": bool(about.get("missing")),
                        "missingDir": False, "multiSource": len(recs) > 1,
                    }
                self.on_progress(0.10 + 0.88 * (i + 1) / max(1, len(active)),
                                 "指纹计算中 {}/{}：{}".format(i + 1, len(active), pkg))
                self._emit_detail({"phase": "hash_done", "done": i + 1, "total": len(active),
                                   "name": disp, "pkg": key, "action": "已完成该 Mod",
                                   "pct": 0.10 + 0.88 * (i + 1) / n_active})
        finally:
            try:
                walk_pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            try:
                hash_pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

        self.save_cache()
        self._emit_detail({"phase": "done", "done": len(active), "total": len(active),
                           "name": "", "action": "扫描完成", "pct": 1.0})
        game = self.game_info(mc)
        elapsed = round(time.time() - t0, 1)
        report = self._build_scan_report(active, order, missing, mods, elapsed)
        installed = report.pop("_installed", [])
        self.scan_report = report
        tot = report.get("totals") or {}
        man = {
            "schema": MANIFEST_SCHEMA, "app": APP_TAG, "role": role,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "paths": {"modsconfig": mc.get("path") or "",
                      "workshop": self.paths.get("workshop") or "",
                      "workshop_extra": list(self.paths.get("workshop_extra") or []),
                      "mods": self.paths.get("mods") or "",
                      "mods_extra": list(self.paths.get("mods_extra") or []),
                      "game_dir": self.paths.get("game_dir") or ""},
            "game": game,
            "activeOrder": order,
            "knownExpansions": list(mc.get("known") or []),
            "modsConfigTag": mc.get("tag") or "",
            "modsConfigMtime": mc.get("mtime") or 0,
            "mods": mods,
            "installedMods": installed,
            "scanReport": report,
            "structure": {"missing": missing, "multiSource": multi},
            "stats": {
                "active": len(order), "records": len(mods),
                "bytes": sum(m["bytes"] for m in mods.values()),
                "elapsed": elapsed,
                "cacheHit": self.cache_hit, "cacheMiss": self.cache_miss,
                "discovered": tot.get("modDirs", 0),
                "valid": tot.get("valid", 0),
                "uniquePackages": tot.get("uniquePackages", 0),
                "activeValid": tot.get("activeValidDirs", 0),
                "inactive": tot.get("inactiveValidDirs", 0),
                "invalid": tot.get("invalid", 0),
                "failed": tot.get("failed", 0),
                "warnings": tot.get("warnings", 0),
                "skipped": tot.get("skipped", 0),
                "duplicates": tot.get("duplicates", 0),
                "duplicateExtra": tot.get("duplicateExtra", 0),
                "compared": tot.get("compared", len(order)),
                "roots": tot.get("roots", 0),
                "traversed": tot.get("traversed", 0),
                "scanWorkers": SCAN_WORKERS,
            },
        }
        return man


# ================================================================== 隧道协议


def _pack(obj) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, 6)


def send_frame(sock, obj, cancel=None, timeout=None, diag=None, phase="") -> None:
    """发送一帧（4 字节大端长度 + zlib JSON）。
    timeout 是「无进展超时」：只要有字节写出就重新计时；对端长期不读数据时不再无限重试。"""
    payload = _pack(obj)
    if len(payload) > MAX_FRAME:
        raise IOError("单帧过大：{}".format(len(payload)))
    data = len(payload).to_bytes(4, "big") + payload
    limit = FRAME_SEND_TIMEOUT if timeout is None else max(0.05, float(timeout))
    view = memoryview(data)
    sent = 0
    last = time.time()
    if diag is not None:
        try:
            diag.set_waiting("send:{}".format(phase or "frame"))
        except Exception:
            pass
    while sent < len(view):
        _check_cancel(cancel)
        try:
            n = sock.send(view[sent:])
        except socket.timeout:
            if time.time() - last > limit:
                msg = "发送超时（{} 秒无进展，已发送 {}/{} 字节）".format(
                    int(limit), sent, len(view))
                if diag is not None:
                    try:
                        diag.note_timeout(phase or "send", msg)
                    except Exception:
                        pass
                raise IOError(msg)
            continue
        except OSError as e:
            raise IOError("发送失败：{}".format(e))
        if n <= 0:
            raise IOError("连接已断开（发送时）")
        sent += n
        last = time.time()
        if diag is not None:
            try:
                diag.add_sent(n)
            except Exception:
                pass


def _recv_exact(sock, n: int, cancel=None, stall_timeout=None,
                diag=None, phase="") -> bytes:
    limit = FRAME_RECV_TIMEOUT if stall_timeout is None else max(0.05, float(stall_timeout))
    buf = bytearray()
    last = time.time()
    while len(buf) < n:
        _check_cancel(cancel)
        try:
            b = sock.recv(min(65536, n - len(buf)))
        except socket.timeout:
            if time.time() - last > limit:
                msg = "接收超时（{} 秒未收到数据，已接收 {}/{} 字节）".format(
                    int(limit), len(buf), n)
                if diag is not None:
                    try:
                        diag.note_timeout(phase or "recv", msg)
                    except Exception:
                        pass
                raise IOError(msg)
            continue
        except OSError as e:
            raise IOError("接收失败：{}".format(e))
        if not b:
            if buf:
                raise IOError("接收不完整：对方已关闭连接（已接收 {}/{} 字节）".format(
                    len(buf), n))
            raise IOError("连接被对方关闭")
        last = time.time()
        buf.extend(b)
        if diag is not None:
            try:
                diag.add_received(len(b))
            except Exception:
                pass
    return bytes(buf)


def recv_frame(sock, cancel=None, stall_timeout=None, diag=None, phase=""):
    head = _recv_exact(sock, 4, cancel=cancel, stall_timeout=stall_timeout,
                       diag=diag, phase=phase)
    n = int.from_bytes(head, "big")
    if n <= 0 or n > MAX_FRAME:
        raise IOError("帧长度异常：{}".format(n))
    body = _recv_exact(sock, n, cancel=cancel, stall_timeout=stall_timeout,
                       diag=diag, phase=phase)
    try:
        return json.loads(zlib.decompress(body).decode("utf-8"))
    except Exception as e:
        raise IOError("帧解析失败：{}".format(e))


def _manifest_frames(man: dict):
    raw = json.dumps(man, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    total = max(1, (len(raw) + MANIFEST_CHUNK - 1) // MANIFEST_CHUNK)
    digest = hashlib.sha1(raw).hexdigest()
    yield {"t": "manifest_begin", "total": total, "raw": len(raw), "sha1": digest}
    for i in range(total):
        piece = raw[i * MANIFEST_CHUNK:(i + 1) * MANIFEST_CHUNK]
        yield {"t": "manifest_chunk", "seq": i, "z": "zlib",
               "data": base64.b64encode(zlib.compress(piece, 6)).decode("ascii")}


def _collect_manifest(sock, first: dict, on_chunk=None, cancel=None,
                      stall_timeout=None, diag=None, phase="", on_parse=None) -> dict:
    total = int(first.get("total") or 1)
    sha1 = first.get("sha1") or ""
    pieces = []
    if diag is not None:
        try:
            diag.set_waiting("manifest_chunk")
        except Exception:
            pass
    for ci in range(total):
        _check_cancel(cancel)
        fr = recv_frame(sock, cancel=cancel, stall_timeout=stall_timeout,
                        diag=diag, phase=phase or "recv_manifest")
        if fr.get("t") != "manifest_chunk":
            raise IOError("清单分片格式错误")
        pieces.append(fr.get("data") or "")
        if on_chunk is not None:
            try:
                on_chunk(ci + 1, total)
            except Exception:
                pass
    _check_cancel(cancel)
    if on_parse is not None:
        try:
            on_parse()
        except Exception:
            pass
    if diag is not None:
        try:
            diag.set_waiting("parse_manifest")
        except Exception:
            pass
    parts = []
    try:
        for s in pieces:
            parts.append(zlib.decompress(base64.b64decode(s)))
    except Exception as e:
        raise IOError("清单分片解析失败：{}".format(e))
    raw = b"".join(parts)
    if sha1 and hashlib.sha1(raw).hexdigest() != sha1:
        raise IOError("清单校验失败（传输损坏）")
    try:
        man = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise IOError("清单解析失败：{}".format(e))
    if man.get("app") != APP_TAG or int(man.get("schema") or 0) != MANIFEST_SCHEMA:
        raise IOError("对方版本不兼容（清单 schema 不一致）")
    return man


def _handshake_server(conn, pair: str, cancel=None, timeout=None, diag=None) -> dict:
    limit = FRAME_HANDSHAKE_TIMEOUT if timeout is None else max(0.05, float(timeout))
    if diag is not None:
        try:
            diag.set_phase("handshake", "hello")
        except Exception:
            pass
    hello = recv_frame(conn, cancel=cancel, stall_timeout=limit,
                       diag=diag, phase="handshake")
    if hello.get("t") != "hello" or str(hello.get("pair") or "").upper() != pair.upper():
        try:
            send_frame(conn, {"t": "hello_bad", "why": "配对码不匹配"}, cancel=cancel,
                       timeout=limit, diag=diag, phase="handshake")
        except Exception:
            pass
        raise IOError("配对码不匹配")
    if diag is not None:
        try:
            diag.set_waiting("send_hello_ok")
        except Exception:
            pass
    send_frame(conn, {"t": "hello_ok", "app": APP_TAG, "schema": MANIFEST_SCHEMA,
                      "caps": list(TRANSFER_CAPS)},
               cancel=cancel, timeout=limit, diag=diag, phase="handshake")
    if diag is not None:
        try:
            diag.mark_handshake()
        except Exception:
            pass
    return hello


def _handshake_client(conn, pair: str, mine: dict, cancel=None, timeout=None, diag=None) -> dict:
    limit = FRAME_HANDSHAKE_TIMEOUT if timeout is None else max(0.05, float(timeout))
    if diag is not None:
        try:
            diag.set_phase("handshake", "send_hello")
        except Exception:
            pass
    send_frame(conn, {"t": "hello", "v": 1, "pair": pair.upper(), "app": APP_TAG,
                      "schema": MANIFEST_SCHEMA, "role": mine.get("role"),
                      "caps": list(TRANSFER_CAPS),
                      "mine": {"active": len(mine.get("activeOrder") or []),
                               "time": mine.get("time")}},
               cancel=cancel, timeout=limit, diag=diag, phase="handshake")
    if diag is not None:
        try:
            diag.set_waiting("hello_ok")
        except Exception:
            pass
    resp = recv_frame(conn, cancel=cancel, stall_timeout=limit,
                      diag=diag, phase="handshake")
    if resp.get("t") != "hello_ok":
        raise IOError("对方拒绝连接：{}".format(resp.get("why") or resp.get("t")))
    if diag is not None:
        try:
            diag.mark_handshake()
        except Exception:
            pass
    return resp


def _handshake_error_is_fatal(e) -> bool:
    """握手阶段错误分类：协议/配对码类错误不重试。"""
    msg = str(e or "")
    fatal = ("配对码不匹配", "对方拒绝连接", "拒绝连接", "帧解析失败",
             "帧长度异常", "单帧过大", "协议版本", "同步协议")
    return any(k in msg for k in fatal)


def _handshake_error_is_retryable(e) -> bool:
    """握手完成前连接被中止/重置，或握手等待超时：在总连接超时内重试。

    好友可能比房主早点击「开始同步」，OpenP2P 本地代理会先接受 TCP，
    此时远端房主隧道/服务尚未就绪，握手会表现为等待超时（0 字节）。
    这类超时属于连接建立阶段，关闭本次 Socket 后重试，直到总超时上限；
    配对码/协议/拒绝连接等明确错误仍立即失败。
    """
    msg = str(e or "")
    if _handshake_error_is_fatal(e):
        return False
    retry_markers = (
        "发送失败", "接收失败", "连接被对方关闭", "接收不完整", "连接已断开",
        "接收超时", "发送超时",
        "WinError 10053", "WinError 10054", "WinError 10061",
        "ConnectionResetError", "ConnectionAbortedError",
    )
    return any(k in msg for k in retry_markers)


def _close_quiet(sock) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass


def _wait_retry(cancel, seconds: float) -> None:
    """等待重试间隔；期间收到取消信号立即抛出 TaskCancelled。"""
    delay = max(0.0, float(seconds))
    if cancel is not None:
        if cancel.wait(delay):
            raise TaskCancelled("用户手动停止")
    elif delay > 0:
        time.sleep(delay)


def _manifest_raw_len(man: dict) -> int:
    """发送前估算清单原始字节数（仅用于界面显示进度，不改变发送内容）"""
    try:
        return len(json.dumps(man, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except Exception:
        return 0


def exchange_server(bind_port: int, pair: str, mine: dict, log, timeout=600.0,
                    on_event=None, cancel=None, handshake_timeout=None,
                    send_timeout=None, recv_timeout=None) -> dict:
    """A 端：本地监听 → 先收对方清单 → 再发自己的清单
    on_event: 可选回调（界面进度通知用），不改变任何协议帧或传输逻辑
    cancel: 可选取消信号（threading.Event），置位后在安全点抛出 TaskCancelled 并释放套接字"""
    def _ev(kind, **kw):
        if on_event is not None:
            try:
                on_event(dict(event=kind, **kw))
            except Exception:
                pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", int(bind_port)))
    srv.listen(1)
    srv.settimeout(0.25)
    log("[mod] 本地已监听 127.0.0.1:{}，等待对方通过隧道连入…".format(bind_port))
    _ev("listen", port=int(bind_port), timeout=int(timeout))
    conn = None
    deadline = time.time() + timeout
    try:
        while True:
            # 本地 OpenP2P 代理可能在房主服务就绪前先接受/重置连接（或对端重试），
            # 因此握手前的连接中断不能直接终止整个会话，要继续 accept 等待对端重连。
            conn = None
            while time.time() < deadline:
                _check_cancel(cancel)
                try:
                    conn, addr = srv.accept()
                    break
                except socket.timeout:
                    continue
            if conn is None:
                raise IOError("等待对方连接超时（{} 秒）".format(int(timeout)))
            _check_cancel(cancel)
            conn.settimeout(0.5)
            log("[mod] 对方已连入：{}:{}".format(addr[0], addr[1]))
            _ev("connected", addr="{}:{}".format(addr[0], addr[1]))
            try:
                _handshake_server(conn, pair, cancel=cancel, timeout=handshake_timeout)
            except TaskCancelled:
                raise
            except Exception as e:
                if not _handshake_error_is_retryable(e):
                    raise
                log("[mod] 入站连接在握手完成前未完成（{}）；继续等待对方重试…".format(e))
                _close_quiet(conn)
                conn = None
                if time.time() >= deadline:
                    raise IOError("握手阶段连接未完成且重试超时：{}".format(e))
                _ev("listen", port=int(bind_port),
                    timeout=max(1, int(deadline - time.time())))
                _wait_retry(cancel, 0.2)
                continue
            break
        log("[mod] 配对码校验通过")
        _ev("pair_ok")
        first = recv_frame(conn, cancel=cancel, stall_timeout=recv_timeout,
                           phase="recv_manifest")
        if first.get("t") != "manifest_begin":
            raise IOError("对方没有按协议发送清单")
        kb = int((first.get("raw") or 0) / 1024)
        log("[mod] 接收对方清单：{} KB".format(kb))
        _ev("recv_begin", kb=kb, total=int(first.get("total") or 1),
            raw=int(first.get("raw") or 0))

        def _on_recv_chunk(got, total):
            _ev("recv_chunk", got=got, total=total)

        peer = _collect_manifest(conn, first, on_chunk=_on_recv_chunk, cancel=cancel,
                                 stall_timeout=recv_timeout, phase="recv_manifest")
        _ev("recv_done", count=len(peer.get("activeOrder") or []),
            kbs=int((first.get("raw") or 0) / 1024))
        _check_cancel(cancel)
        send_frame(conn, {"t": "ack", "ok": True}, cancel=cancel,
                   timeout=send_timeout, phase="send_manifest")
        log("[mod] 发送本机清单…")
        raw_len = _manifest_raw_len(mine)
        total_frames = max(1, int((raw_len + MANIFEST_CHUNK - 1) // MANIFEST_CHUNK)) if raw_len else 1
        _ev("send_begin", kb=int(raw_len / 1024), raw=raw_len, total=total_frames)
        for si, fr in enumerate(_manifest_frames(mine), 1):
            _check_cancel(cancel)
            send_frame(conn, fr, cancel=cancel, timeout=send_timeout, phase="send_manifest")
            _ev("send_chunk", got=si, total=total_frames)
        _ev("send_done", kb=int(raw_len / 1024))
        try:
            ack = recv_frame(conn, cancel=cancel, stall_timeout=recv_timeout,
                             phase="exchange_ack")
            if ack.get("t") != "ack":
                log("[mod] 警告：未收到对方的 ack（不影响结果）")
        except TaskCancelled:
            raise
        except Exception:
            pass
        try:
            send_frame(conn, {"t": "bye", "ok": True}, cancel=cancel,
                       timeout=send_timeout, phase="exchange_ack")
        except TaskCancelled:
            raise
        except Exception:
            pass
        _ev("done", count=len(peer.get("activeOrder") or []))
        return peer
    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        try:
            srv.close()
        except Exception:
            pass


def exchange_client(peer_uid: str, proxy_port: int, pair: str, mine: dict, log,
                    timeout=300.0, on_event=None, cancel=None, handshake_timeout=None,
                    send_timeout=None, recv_timeout=None) -> dict:
    """B 端：连本机代理端口（openp2p 已把隧道打通）→ 先发自己的清单 → 再收对方清单
    on_event: 可选回调（界面进度通知用），不改变任何协议帧或传输逻辑
    cancel: 可选取消信号（threading.Event），置位后尽快抛出 TaskCancelled 并释放套接字"""
    def _ev(kind, **kw):
        if on_event is not None:
            try:
                on_event(dict(event=kind, **kw))
            except Exception:
                pass

    deadline = time.time() + timeout
    conn = None
    last = ""
    handshaked = False
    _ev("connecting", proxy_port=int(proxy_port))
    while time.time() < deadline:
        _check_cancel(cancel)
        remaining = max(0.1, deadline - time.time())
        try:
            conn = socket.create_connection(("127.0.0.1", int(proxy_port)),
                                            timeout=min(6.0, remaining))
        except OSError as e:
            last = str(e)
            _wait_retry(cancel, min(1.0, max(0.0, deadline - time.time())))
            continue
        _check_cancel(cancel)
        conn.settimeout(0.5)
        log("[mod] 已连上本地代理 127.0.0.1:{}".format(proxy_port))
        _ev("connected", addr="127.0.0.1:{}".format(proxy_port))
        try:
            _handshake_client(conn, pair, mine, cancel=cancel, timeout=handshake_timeout)
        except TaskCancelled:
            raise
        except Exception as e:
            last = str(e)
            if not _handshake_error_is_retryable(e):
                raise
            # 本机代理会先接受 TCP，远端房主隧道/服务未就绪时再把该连接中止；
            # 握手尚未完成，属于“连接建立阶段”，关闭本次 Socket 后重试，不当作已建立会话断开。
            log("[mod] 本地代理已接受连接，但握手完成前未完成（{}）；关闭本次连接并重试…".format(e))
            _close_quiet(conn)
            conn = None
            _ev("connecting", proxy_port=int(proxy_port))
            if time.time() >= deadline:
                break
            _wait_retry(cancel, min(0.5, max(0.0, deadline - time.time())))
            continue
        handshaked = True
        break
    if not handshaked:
        if conn is not None:
            _close_quiet(conn)
            conn = None
        raise IOError("连接对方失败或握手未完成（{} 秒）：{}".format(
            int(timeout), last or "无法连接本地代理"))
    log("[mod] 配对码校验通过")
    _ev("pair_ok")
    try:
        log("[mod] 发送本机清单…")
        raw_len = _manifest_raw_len(mine)
        total_frames = max(1, int((raw_len + MANIFEST_CHUNK - 1) // MANIFEST_CHUNK)) if raw_len else 1
        _ev("send_begin", kb=int(raw_len / 1024), raw=raw_len, total=total_frames)
        for si, fr in enumerate(_manifest_frames(mine), 1):
            _check_cancel(cancel)
            send_frame(conn, fr, cancel=cancel, timeout=send_timeout, phase="send_manifest")
            _ev("send_chunk", got=si, total=total_frames)
        _ev("send_done", kb=int(raw_len / 1024))
        first = recv_frame(conn, cancel=cancel, stall_timeout=recv_timeout,
                           phase="exchange_ack")
        if first.get("t") != "ack":
            raise IOError("对方没有确认收到清单")
        log("[mod] 接收对方清单…")
        first = recv_frame(conn, cancel=cancel, stall_timeout=recv_timeout,
                           phase="recv_manifest")
        if first.get("t") != "manifest_begin":
            raise IOError("对方没有按协议发送清单")
        _ev("recv_begin", kb=int((first.get("raw") or 0) / 1024),
            total=int(first.get("total") or 1), raw=int(first.get("raw") or 0))

        def _on_recv_chunk(got, total):
            _ev("recv_chunk", got=got, total=total)

        peer = _collect_manifest(conn, first, on_chunk=_on_recv_chunk, cancel=cancel,
                                 stall_timeout=recv_timeout, phase="recv_manifest")
        _ev("recv_done", count=len(peer.get("activeOrder") or []),
            kbs=int((first.get("raw") or 0) / 1024))
        try:
            send_frame(conn, {"t": "ack", "ok": True}, cancel=cancel,
                       timeout=send_timeout, phase="exchange_ack")
        except TaskCancelled:
            raise
        except Exception:
            pass
        _ev("done", count=len(peer.get("activeOrder") or []))
        return peer
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ================================================================== 比对


def _lcs_keep(a: list, b: list) -> set:
    """返回最长公共子序列里的元素集合（用于判断「哪些项相对顺序被打破」）"""
    n, m = len(a), len(b)
    if not n or not m:
        return set()
    if n * m > 4_000_000:          # 极端体量保护：退化为集合交
        return set(a) & set(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            dp[i][j] = dp[i + 1][j + 1] + 1 if a[i] == b[j] else max(dp[i + 1][j], dp[i][j + 1])
    keep = set()
    i = j = 0
    while i < n and j < m:
        if a[i] == b[j]:
            keep.add(a[i])
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return keep


def _mod_label(man: dict, pkg: str, index: dict = None) -> str:
    if index is not None:
        recs = index.get(pkg) or []
        for m in recs:
            if m.get("name"):
                return m.get("name")
        return pkg
    for m in man.get("mods", {}).values():
        if m.get("pkg") == pkg:
            return m.get("name") or pkg
    return pkg


def _file_sha(f: dict) -> str:
    """完整内容哈希（旧清单没有 sha 字段时回退到 16 位 h）。"""
    return str(f.get("sha") or f.get("h") or "")


def _file_bad(f: dict) -> bool:
    return (f.get("sha") or "") == "ERR" or (f.get("h") or "") == "ERR"


def compare(a: dict, b: dict, hide_paths: bool = True, on_stage=None, cancel=None) -> dict:
    """核心比对：五个维度 + 一致性判定。a=本机，b=对方
    on_stage: 可选回调（界面展示阶段进度用），不参与、不改变任何比对结果
    cancel: 可选取消信号（threading.Event），只在安全点做只读检查，不改变比对结果"""
    def _stage(kind, **kw):
        if on_stage is not None:
            try:
                on_stage(dict(kind=kind, **kw))
            except Exception:
                pass

    _check_cancel(cancel)
    modsA, modsB = a.get("mods", {}), b.get("mods", {})
    raw_activeA = list(a.get("activeOrder") or [])
    raw_activeB = list(b.get("activeOrder") or [])
    # 官方 DLC 由双方各自拥有/启用，不参与 Mod 集合、顺序与一致性判定
    activeA = [p for p in raw_activeA if not is_official_dlc(p)]
    activeB = [p for p in raw_activeB if not is_official_dlc(p)]
    setA, setB = set(activeA), set(activeB)

    # 一次构建 pkg -> [records] 索引，避免后续 O(common × mods) 反复全量遍历
    idxA, idxB = {}, {}
    for m in modsA.values():
        pkg = (m.get("pkg") or "").lower()
        if pkg:
            idxA.setdefault(pkg, []).append(m)
    for m in modsB.values():
        pkg = (m.get("pkg") or "").lower()
        if pkg:
            idxB.setdefault(pkg, []).append(m)

    def first_rec_in(idx, pkg):
        recs = idx.get(pkg) or []
        return recs[0] if recs else None

    def label_in(idx, pkg):
        for m in idx.get(pkg) or []:
            if m.get("name"):
                return m.get("name")
        return pkg

    # ---- ① 启用集合（按 packageId，同 ID 多来源也算「有」）
    onlyA = [p for p in activeA if p not in setB]
    onlyB = [p for p in activeB if p not in setA]
    common = [p for p in activeA if p in setB]

    _stage("set", totalA=len(activeA), totalB=len(activeB),
           common=len(common), onlyA=len(onlyA), onlyB=len(onlyB))

    # ---- ② 版本 + ③ 内容（只比双方共有的）
    ver_diff, content_diff, src_diff, struct = [], [], [], []
    for ci, pkg in enumerate(common):
        _check_cancel(cancel)
        _stage("analyze", done=ci, total=len(common), pkg=pkg,
               name=(first_rec_in(idxA, pkg) or {}).get("name") or pkg)
        ra, rb = first_rec_in(idxA, pkg), first_rec_in(idxB, pkg)
        if not ra or not rb:
            continue
        # 同 ID 多来源：直接使用预索引，配不上就单独报来源差异
        recsA = idxA.get(pkg) or []
        recsB = idxB.get(pkg) or []
        if len(recsA) > 1 or len(recsB) > 1:
            src_diff.append({
                "pkg": pkg, "name": ra.get("name") or pkg,
                "a": [{"src": m.get("src"), "folder": m.get("folder"),
                       "path": m.get("path"), "hash": (m.get("contentHash") or "")[:12]}
                      for m in recsA],
                "b": [{"src": m.get("src"), "folder": m.get("folder"),
                       "path": m.get("path"), "hash": (m.get("contentHash") or "")[:12]}
                      for m in recsB],
            })
        if ra.get("missingDir") or rb.get("missingDir") or ra.get("missingAbout") or rb.get("missingAbout"):
            struct.append({"kind": "结构", "side": "AB", "pkg": pkg,
                           "name": ra.get("name") or rb.get("name") or pkg,
                           "text": "缺 About.xml 或缺目录（内容比对跳过）"})
            continue
        va, vb = (ra.get("ver") or ""), (rb.get("ver") or "")
        sa = sorted(ra.get("supported") or [])
        sb = sorted(rb.get("supported") or [])
        if va != vb or sa != sb:
            ver_diff.append({"pkg": pkg, "name": ra.get("name") or rb.get("name") or pkg,
                             "va": va, "vb": vb, "sa": sa, "sb": sb,
                             "sameHash": ra.get("contentHash") == rb.get("contentHash")})
        if ra.get("contentHash") != rb.get("contentHash"):
            fa = {x["p"].lower(): x for x in (ra.get("files") or [])}
            fb = {x["p"].lower(): x for x in (rb.get("files") or [])}
            added = [fb[k]["p"] for k in fb.keys() - fa.keys()]
            removed = [fa[k]["p"] for k in fa.keys() - fb.keys()]
            changed = [fa[k]["p"] for k in fa.keys() & fb.keys()
                       if _file_sha(fa[k]) != _file_sha(fb[k])]
            corruptA = [fa[k]["p"] for k in fa if _file_bad(fa[k])]
            corruptB = [fb[k]["p"] for k in fb if _file_bad(fb[k])]
            about_only = (not added and not removed and not corruptA and not corruptB
                          and [x.lower() for x in changed] == ["about/about.xml"])
            content_diff.append({
                "pkg": pkg, "name": ra.get("name") or rb.get("name") or pkg,
                "aboutOnly": about_only,
                "bytesA": ra.get("bytes"), "bytesB": rb.get("bytes"),
                "countA": ra.get("fileCount"), "countB": rb.get("fileCount"),
                "hashA": (ra.get("contentHash") or "")[:16],
                "hashB": (rb.get("contentHash") or "")[:16],
                "added": sorted(added), "removed": sorted(removed), "changed": sorted(changed),
                "corruptA": sorted(corruptA), "corruptB": sorted(corruptB),
                "counts": {"added": len(added), "removed": len(removed),
                           "changed": len(changed), "corruptA": len(corruptA),
                           "corruptB": len(corruptB)},
            })

    # ---- ④ 加载顺序：先过滤成「双方共有的子序列」，再比相对顺序
    _check_cancel(cancel)
    seqA = [p for p in activeA if p in setB]
    seqB = [p for p in activeB if p in setA]
    order_ok = seqA == seqB
    moved, inversions = [], []
    keep = _lcs_keep(seqA, seqB)
    posB = {p: i for i, p in enumerate(seqB)}
    posA_full = {p: i for i, p in enumerate(activeA)}
    posB_full = {p: i for i, p in enumerate(activeB)}
    if not order_ok:
        for idx, pkg in enumerate(seqA):
            if pkg in keep:
                continue
            prevA = _mod_label(a, seqA[idx - 1], idxA) if idx > 0 else "（开头）"
            j = posB[pkg]
            prevB = _mod_label(b, seqB[j - 1], idxB) if j > 0 else "（开头）"
            moved.append({
                "pkg": pkg, "name": _mod_label(a, pkg, idxA),
                "idxA": posA_full.get(pkg, -1) + 1, "idxB": posB_full.get(pkg, -1) + 1,
                "prevA": prevA, "prevB": prevB,
                "shift": posB_full.get(pkg, 0) - posA_full.get(pkg, 0),
            })

    # ---- 依赖顺序（只在能读到 modDependencies 时判定，不臆测）
    for side, man, seq, midx in (("A", a, seqA, idxA), ("B", b, seqB, idxB)):
        pos = {p: i for i, p in enumerate(seq)}
        for pkg in seq:
            _check_cancel(cancel)
            rec = first_rec_in(midx, pkg)
            if not rec:
                continue
            for dep in rec.get("deps") or []:
                dpkg = (dep.get("pkg") or "").strip().lower()
                if dpkg in pos and pos[pkg] < pos[dpkg]:
                    inversions.append({
                        "side": side, "pkg": pkg, "name": rec.get("name") or pkg,
                        "dep": dpkg, "depName": dep.get("name") or dpkg,
                    })

    # ---- 游戏版本 / DLC
    ga, gb = a.get("game") or {}, b.get("game") or {}
    dlA = {(d.get("pkg") or "").strip().lower(): d for d in (ga.get("dlcs") or []) if d.get("pkg")}
    dlB = {(d.get("pkg") or "").strip().lower(): d for d in (gb.get("dlcs") or []) if d.get("pkg")}
    knownA = set(x.lower() for x in (a.get("knownExpansions") or []))
    knownB = set(x.lower() for x in (b.get("knownExpansions") or []))
    dlc_diff = {
        "installed": {"onlyA": sorted(set(dlA) - set(dlB)), "onlyB": sorted(set(dlB) - set(dlA)),
                      "ver": [{"pkg": k, "name": (dlA.get(k) or dlB.get(k) or {}).get("name") or k,
                               "va": (dlA.get(k) or {}).get("ver") or "",
                               "vb": (dlB.get(k) or {}).get("ver") or ""}
                              for k in sorted(set(dlA) & set(dlB))
                              if (dlA[k].get("ver") or "") != (dlB[k].get("ver") or "")]},
        "enabled": {"onlyA": sorted(knownA - knownB), "onlyB": sorted(knownB - knownA)},
    }
    dlc_mismatch = bool(dlc_diff["installed"]["onlyA"] or dlc_diff["installed"]["onlyB"]
                        or dlc_diff["installed"]["ver"]
                        or dlc_diff["enabled"]["onlyA"] or dlc_diff["enabled"]["onlyB"])
    # 只有游戏版本不一致才判定异常；官方 DLC 差异仅作为中性信息提示，不阻断对齐
    version_ok = (ga.get("version") or "") == (gb.get("version") or "")
    game_ok = version_ok

    # ---- 结构问题汇总
    for man, side in ((a, "A"), (b, "B")):
        st = man.get("structure") or {}
        for x in st.get("missing") or []:
            if is_official_dlc(x.get("pkg")):
                continue
            struct.append({"kind": "缺失目录", "side": side, "pkg": x.get("pkg"),
                           "name": x.get("pkg"),
                           "text": "启用列表里有，但扫描目录中没找到（{} 端）".format(side)})
        for x in st.get("multiSource") or []:
            if is_official_dlc(x.get("pkg")):
                continue
            struct.append({"kind": "同 ID 多来源", "side": side, "pkg": x.get("pkg"),
                           "name": x.get("pkg"),
                           "text": "{} 端有 {} 份（{}）".format(
                               side, len(x.get("sources") or []),
                               "、".join(sorted({s.get("src") for s in (x.get("sources") or [])})))})

    # ---- 安装层面补充（V4.2 差异详情）：文件缺失/损坏、重复安装、依赖缺失
    missing_or_corrupt = []
    duplicates_installed = []
    deps_missing = []
    active_all = set(activeA) | set(activeB)
    seen_missing = set()
    seen_dep = set()
    for man, side, midx in ((a, "A", idxA), (b, "B", idxB)):
        rep = man.get("scanReport") or {}
        for g in rep.get("duplicates") or []:
            duplicates_installed.append({"side": side, "pkg": g.get("pkg") or "",
                                         "count": g.get("count") or len(g.get("items") or [])})
        for raw_pkg in (man.get("activeOrder") or []):
            pkg = (raw_pkg or "").strip().lower()
            if is_official_dlc(pkg):
                continue
            recs = midx.get(pkg) or []
            if not recs or all(m.get("missingDir") for m in recs):
                key = (side, pkg, "missing")
                if key not in seen_missing:
                    seen_missing.add(key)
                    missing_or_corrupt.append({"side": side, "pkg": pkg,
                                               "name": _mod_label(man, pkg, midx),
                                               "kind": "缺失", "reason": "启用列表中但未找到 Mod 目录"})
                continue
            for m in recs:
                why = ""
                if m.get("scanError"):
                    why = str(m.get("scanError"))
                elif m.get("missingAbout"):
                    why = "缺少 About.xml"
                elif any(_file_bad(f) for f in (m.get("files") or [])):
                    bad = [f.get("p") for f in (m.get("files") or []) if _file_bad(f)]
                    why = "存在无法读取或校验失败的文件：{}".format("、".join(str(x) for x in bad[:3]))
                if why:
                    key = (side, pkg, why)
                    if key not in seen_missing:
                        seen_missing.add(key)
                        missing_or_corrupt.append({"side": side, "pkg": pkg,
                                                   "name": _mod_label(man, pkg, midx),
                                                   "kind": "损坏", "reason": why})
            rec = first_rec_in(midx, pkg)
            if not rec:
                continue
            side_raw_active = set(x.strip().lower() for x in (man.get("activeOrder") or []))
            side_dlcs_installed = set(
                (d.get("pkg") or "").strip().lower()
                for d in ((man.get("game") or {}).get("dlcs") or []) if d.get("pkg"))
            for dep in rec.get("deps") or []:
                dp = (dep.get("pkg") or "").strip().lower()
                if not dp:
                    continue
                if is_official_dlc(dp):
                    # 官方 DLC 本体不判异常；但某个 Mod 依赖了本侧缺少/未启用的 DLC，
                    # 要单独点名具体 Mod 与依赖关系。
                    if dp not in side_raw_active or (side_dlcs_installed and dp not in side_dlcs_installed):
                        key = (side, pkg, dp)
                        if key not in seen_dep:
                            seen_dep.add(key)
                            deps_missing.append({
                                "side": side, "pkg": pkg,
                                "name": _mod_label(man, pkg, midx),
                                "dep": dp,
                                "reason": "依赖官方 DLC 未安装或未启用，该 Mod 可能无法正常运行（DLC 差异本身不计为 Mod 异常）",
                            })
                    continue
                if dp not in active_all:
                    key = (side, pkg, dp)
                    if key not in seen_dep:
                        seen_dep.add(key)
                        deps_missing.append({"side": side, "pkg": pkg,
                                             "name": _mod_label(man, pkg, midx),
                                             "dep": dp, "reason": "依赖未启用或双方都没有"})

    # 结构问题只影响「双方是否一致」的判定（同一侧独有的结构问题才算不对称），
    # 两侧都存在同样的结构问题（例如都缺 About.xml）不破坏一致性结论。
    def _sig(side):
        return sorted((x["kind"], x.get("pkg") or "") for x in struct
                      if x.get("side") in (side, "AB"))
    struct_ok = _sig("A") == _sig("B")
    _check_cancel(cancel)
    _stage("analyze_done", ver=len(ver_diff), content=len(content_diff),
           moved=len(moved), inv=len(inversions), src=len(src_diff), struct=len(struct),
           order_ok=order_ok, game_ok=game_ok, src_total=len(src_diff))

    checks = [
        {"key": "game", "label": "游戏版本", "ok": game_ok,
         "detail": "游戏 {} vs {}".format(
             ga.get("version") or "未知", gb.get("version") or "未知")},
        {"key": "set", "label": "启用 Mod 集合", "ok": not onlyA and not onlyB,
         "detail": "仅本机 {} 个 / 仅对方 {} 个".format(len(onlyA), len(onlyB))},
        {"key": "ver", "label": "Mod 版本标注（仅提示）", "ok": True,
         "warning": bool(ver_diff),
         "detail": ("{} 个版本或兼容版本标注不同（仅提示，不阻断同步；文件内容以严格 SHA-256 比较为准）".format(
             len(ver_diff)) if ver_diff else "版本标注一致")},
        {"key": "content", "label": "文件内容指纹", "ok": not content_diff,
         "detail": "{} 个内容不同（严格 SHA-256）".format(len(content_diff))},
        {"key": "order", "label": "加载顺序", "ok": order_ok,
         "detail": "{} 处相对顺序不同{}".format(
             len(moved), "，{} 处依赖倒置".format(len(inversions)) if inversions else "")},
        {"key": "struct", "label": "结构完整性", "ok": struct_ok,
         "detail": "{} 处结构提示（两侧对称不破坏一致性）".format(len(struct))},
    ]
    ok = all(c["ok"] for c in checks)

    return {
        "ok": ok, "checks": checks,
        "labels": {"a": "本机", "b": "对方"},
        "onlyA": [{"pkg": p, "name": _mod_label(a, p, idxA),
                   "src": (first_rec_in(idxA, p) or {}).get("src") or "?",
                   "ver": (first_rec_in(idxA, p) or {}).get("ver") or "",
                   "idx": posA_full.get(p, -1) + 1} for p in onlyA],
        "onlyB": [{"pkg": p, "name": _mod_label(b, p, idxB),
                   "src": (first_rec_in(idxB, p) or {}).get("src") or "?",
                   "ver": (first_rec_in(idxB, p) or {}).get("ver") or "",
                   "idx": posB_full.get(p, -1) + 1} for p in onlyB],
        "verDiff": ver_diff, "contentDiff": content_diff, "srcDiff": src_diff,
        "order": {"ok": order_ok, "moved": moved, "inversions": inversions,
                  "commonCount": len(common)},
        "struct": struct,
        "missingOrCorrupt": missing_or_corrupt,
        "duplicatesInstalled": duplicates_installed,
        "depsMissing": deps_missing,
        "dlc": dlc_diff, "dlcMismatch": dlc_mismatch, "versionOk": version_ok,
        "dlcNote": DLC_INFO_NOTE, "game": {"a": ga, "b": gb},
        "meta": {"timeA": a.get("time"), "timeB": b.get("time"),
                 "roleA": a.get("role"), "roleB": b.get("role"),
                 "statsA": a.get("stats"), "statsB": b.get("stats"),
                 "hidePaths": hide_paths},
    }


# ================================================================== 报告


def _esc(s) -> str:
    return _html.escape(str(s if s is not None else ""))


def _fmt_size(n) -> str:
    n = float(n or 0)
    if n < 1024:
        return "{:.0f} B".format(n)
    if n < 1024 * 1024:
        return "{:,.0f} KB".format(n / 1024)
    return "{:,.1f} MB".format(n / 1048576)


def _fmt_list(items) -> str:
    items = [str(x) for x in (items or []) if str(x).strip()]
    return "、".join(items) if items else "无"


def _short_path(p: str, hide: bool) -> str:
    if not p:
        return ""
    if not hide:
        return p
    user = os.environ.get("USERPROFILE") or ""
    q = p
    if user and q.lower().startswith(user.lower()):
        q = "%USERPROFILE%" + q[len(user):]
    q = re.sub(r"(?i)(steamapps[\\/](?:workshop|common)[\\/][^\\/]+[\\/]?).*", r"\1…", q)
    return q


def render_txt(res: dict) -> str:
    L = []
    w = 74
    L.append("=" * w)
    L.append("MCOn-line · Mod 对齐报告（只读审计）")
    L.append("生成时间：{}    本机清单：{}    对方清单：{}".format(
        time.strftime("%Y-%m-%d %H:%M:%S"), res["meta"].get("timeA"), res["meta"].get("timeB")))
    L.append("=" * w)
    L.append("")
    L.append("【一致性结论】{}".format("一致 ✔" if res["ok"] else "不一致 ✘"))
    for c in res["checks"]:
        L.append("  [{}] {:<12} {}".format("✔" if c["ok"] else "✘", c["label"], c["detail"]))
    L.append("")
    def block(title, rows, fmt):
        L.append("-" * w)
        L.append("{}（{} 项）".format(title, len(rows)))
        if not rows:
            L.append("  无")
        for i, r in enumerate(rows, 1):
            L.append("  {:>3}. {}".format(i, fmt(r)))
        L.append("")
    block("仅本机启用的 Mod（对方没有）", res["onlyA"],
          lambda r: "{:<42} {:<10} 第{}位".format(r["name"][:42], r["ver"] or "-", r["idx"]))
    block("仅对方启用的 Mod（本机没有）", res["onlyB"],
          lambda r: "{:<42} {:<10} 第{}位".format(r["name"][:42], r["ver"] or "-", r["idx"]))
    block("版本 / 兼容版本不同", res["verDiff"],
          lambda r: "{:<40} 本机 {}（{}） vs 对方 {}（{}）{}".format(
              r["name"][:40], r["va"] or "无版本号", ",".join(r["sa"]) or "-",
              r["vb"] or "无版本号", ",".join(r["sb"]) or "-",
              "  [内容相同]" if r.get("sameHash") else ""))
    block("文件内容不同", res["contentDiff"],
          lambda r: "{:<34} 文件 {}→{} 个 / {:,.0f}→{:,.0f} KB{}".format(
              r["name"][:34], r["countA"], r["countB"],
              (r["bytesA"] or 0) / 1024, (r["bytesB"] or 0) / 1024,
              "  [仅 About.xml 不同，通常是版本号]" if r.get("aboutOnly") else ""))
    for r in res["contentDiff"]:
        if r["added"]:
            L.append("      + 对方多出：{}".format("、".join(r["added"][:8])
                                                  + (" 等 {} 个".format(len(r["added"])) if len(r["added"]) > 8 else "")))
        if r["removed"]:
            L.append("      - 本机多出：{}".format("、".join(r["removed"][:8])
                                                  + (" 等 {} 个".format(len(r["removed"])) if len(r["removed"]) > 8 else "")))
        if r["changed"]:
            L.append("      ~ 内容不同：{}".format("、".join(r["changed"][:8])
                                                  + (" 等 {} 个".format(len(r["changed"])) if len(r["changed"]) > 8 else "")))
    if res["contentDiff"]:
        L.append("")
    L.append("-" * w)
    L.append("加载顺序差异（已先过滤为双方共有的 {} 个 Mod 再比相对顺序）".format(
        res["order"]["commonCount"]))
    if res["order"]["ok"]:
        L.append("  相对加载顺序完全一致 ✔")
    else:
        for i, r in enumerate(res["order"]["moved"], 1):
            L.append("  {:>3}. {:<36} 本机第{}位 / 对方第{}位  位置差 {:+d}".format(
                i, r["name"][:36], r["idxA"], r["idxB"], r["shift"]))
            L.append("       本机排在「{}」之后，对方排在「{}」之后".format(r["prevA"], r["prevB"]))
        if res["order"]["inversions"]:
            L.append("")
            L.append("  依赖倒置（加载时依赖项排在后面，容易报错）：")
            for r in res["order"]["inversions"]:
                L.append("    ! [{}端] {} 排在其依赖 {} 之前".format(r["side"], r["name"], r["depName"]))
    L.append("")
    L.append("-" * w)
    g = res["game"]
    d = res["dlc"]
    L.append("游戏版本 / 官方 DLC（DLC 差异仅信息提示，不影响 Mod 对齐）")
    L.append("  本机：游戏 {}（来源 {}）".format(
        g["a"].get("version") or "未知", g["a"].get("versionSrc") or "-"))
    L.append("  对方：游戏 {}（来源 {}）".format(
        g["b"].get("version") or "未知", g["b"].get("versionSrc") or "-"))
    for k, label in (("installed", "已安装 DLC"), ("enabled", "ModsConfig 已启用扩展")):
        oa, ob = d[k]["onlyA"], d[k]["onlyB"]
        L.append("  {}：仅本机 {} / 仅对方 {}".format(label, _fmt_list(oa), _fmt_list(ob)))
    for v in d["installed"]["ver"]:
        L.append("    DLC 版本不同：{} 本机 {} / 对方 {}".format(v["name"], v["va"] or "-", v["vb"] or "-"))
    if res.get("dlcMismatch"):
        L.append("  说明：{}".format(res.get("dlcNote") or DLC_INFO_NOTE))
    L.append("")
    L.append("-" * w)
    L.append("结构 / 来源问题（{} 项）".format(len(res["struct"])))
    if not res["struct"]:
        L.append("  无")
    for r in res["struct"]:
        L.append("  - {}（{}）：{}".format(r["name"], r["kind"], r["text"]))
    if res["srcDiff"]:
        L.append("")
        L.append("同 PackageId 多来源（不同来源各自独立记录，未做合并）：")
        for r in res["srcDiff"]:
            L.append("  - {}：".format(r["name"]))
            for s in r["a"]:
                L.append("      本机  {}  {}  hash:{}".format(s["src"], s["folder"], s["hash"]))
            for s in r["b"]:
                L.append("      对方  {}  {}  hash:{}".format(s["src"], s["folder"], s["hash"]))
    L.append("")
    L.append("=" * w)
    L.append("本报告只做检测，不会修改任何 Mod 或游戏配置；补齐 / 删除 / 排序请手动完成。")
    L.append("=" * w)
    return "\n".join(L)


def render_html(res: dict) -> str:
    ok = res["ok"]
    badge_bg = "#e6f6ec" if ok else "#fdecea"
    badge_fg = "#0f7b45" if ok else "#d92d20"
    badge_tx = "两侧一致" if ok else "存在差异"

    def table(headers, rows_html, empty="无"):
        if not rows_html:
            return '<div class="empty">' + empty + '</div>'
        th = "".join("<th>{}</th>".format(h) for h in headers)
        return ('<table><thead><tr>' + th + '</tr></thead><tbody>' +
                "".join(rows_html) + '</tbody></table>')

    checks_html = "".join(
        '<div class="chk {}"><span class="ic">{}</span><div><div class="ck">{}</div>'
        '<div class="cd">{}</div></div></div>'.format(
            "pass" if c["ok"] else "fail", "✔" if c["ok"] else "✘",
            _esc(c["label"]), _esc(c["detail"]))
        for c in res["checks"])

    only_a = "".join('<tr><td class="mono">{}</td><td>{}</td><td class="mono">{}</td>'
                     '<td class="num">{}</td></tr>'.format(
                         _esc(r["pkg"]), _esc(r["name"]), _esc(r["ver"] or "-"), r["idx"])
                     for r in res["onlyA"])
    only_b = "".join('<tr><td class="mono">{}</td><td>{}</td><td class="mono">{}</td>'
                     '<td class="num">{}</td></tr>'.format(
                         _esc(r["pkg"]), _esc(r["name"]), _esc(r["ver"] or "-"), r["idx"])
                     for r in res["onlyB"])
    ver_rows = "".join('<tr><td>{}</td><td class="mono">{}</td><td class="mono">{}</td>'
                       '<td class="mono">{}</td><td class="mono">{}</td></tr>'.format(
                           _esc(r["name"]), _esc(r["va"] or "无"), _esc(",".join(r["sa"]) or "-"),
                           _esc(r["vb"] or "无"), _esc(",".join(r["sb"]) or "-"))
                       for r in res["verDiff"])
    content_rows = []
    for r in res["contentDiff"]:
        def lst(items):
            if not items:
                return "-"
            head = "".join('<div class="f">{}</div>'.format(_esc(x)) for x in items[:12])
            more = '<div class="fm">… 还有 {} 个</div>'.format(len(items) - 12) if len(items) > 12 else ""
            return head + more
        content_rows.append(
            '<tr><td>{}{}</td><td class="num">{} → {}</td><td class="num">{} → {}</td>'
            '<td class="mono">{}</td><td class="diff">'
            '<div class="dl">对方多出 {n}</div>{a}'
            '<div class="dl">本机多出 {m}</div>{b}'
            '<div class="dl">内容不同 {k}</div>{c}</td></tr>'.format(
                _esc(r["name"]),
                '<span class="tag">仅 About.xml 不同</span>' if r.get("aboutOnly") else "", r["countA"], r["countB"],
                _fmt_size(r["bytesA"]), _fmt_size(r["bytesB"]),
                _esc(r["hashA"] + " / " + r["hashB"]),
                n=len(r["added"]), a=lst(r["added"]),
                m=len(r["removed"]), b=lst(r["removed"]),
                k=len(r["changed"]), c=lst(r["changed"])))
    order_rows = "".join(
        '<tr><td>{}</td><td class="num">{}</td><td class="num">{}</td>'
        '<td class="num">{:+d}</td><td>{}</td><td>{}</td></tr>'.format(
            _esc(r["name"]), r["idxA"], r["idxB"], r["shift"],
            _esc(r["prevA"]), _esc(r["prevB"]))
        for r in res["order"]["moved"])
    inv_rows = "".join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        _esc(r["side"] + " 端"), _esc(r["name"]), _esc(r["depName"]))
        for r in res["order"]["inversions"])
    struct_rows = "".join('<tr><td>{}</td><td>{}</td><td>{}</td>'
                          '<td class="mono">{}</td></tr>'.format(
                              _esc(r["kind"]), _esc(r["name"]), _esc(r["text"]), _esc(r["pkg"]))
                          for r in res["struct"])
    src_rows = "".join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        _esc(r["name"]),
        "<br>".join(_esc("{} · {} · {}".format(s["src"], s["folder"], s["hash"])) for s in r["a"]),
        "<br>".join(_esc("{} · {} · {}".format(s["src"], s["folder"], s["hash"])) for s in r["b"]))
        for r in res["srcDiff"])
    d = res["dlc"]
    g = res["game"]
    stats_a = res["meta"].get("statsA") or {}
    stats_b = res["meta"].get("statsB") or {}

    return """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>MCOn-line · Mod 对齐报告</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:#f2f5f9;color:#1b2430;font:14px/1.6 "Microsoft YaHei","Segoe UI",sans-serif}}
.wrap{{max-width:1120px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:20px;margin:0 0 4px}}
.sub{{color:#5b6573;font-size:13px}}
.badge{{display:inline-flex;align-items:center;gap:8px;background:{bbg};color:{bfg};
  border-radius:999px;padding:8px 18px;font-size:16px;font-weight:600;margin:18px 0 8px}}
.card{{background:#fff;border:1px solid #e3e8f0;border-radius:12px;padding:18px 20px;margin-top:16px}}
.card h2{{font-size:15px;margin:0 0 12px;color:#1a56db}}
.chk{{display:flex;gap:10px;align-items:flex-start;padding:7px 0;border-bottom:1px dashed #eef1f6}}
.chk:last-child{{border-bottom:0}}
.chk .ic{{width:20px;height:20px;border-radius:50%;display:flex;align-items:center;
  justify-content:center;font-size:12px;color:#fff;flex:0 0 20px;margin-top:2px}}
.chk.pass .ic{{background:#0f7b45}}
.chk.fail .ic{{background:#d92d20}}
.chk .ck{{font-weight:600}}
.chk .cd{{color:#5b6573;font-size:13px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{text-align:left;color:#5b6573;font-weight:600;background:#f7f9fc;padding:8px 10px;
  border-bottom:1px solid #e3e8f0;white-space:nowrap}}
td{{padding:8px 10px;border-bottom:1px solid #f0f3f8;vertical-align:top}}
tr:hover td{{background:#fbfcfe}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.mono{{font-family:Consolas,monospace;font-size:12px;color:#5b6573}}
.empty{{color:#8b93a7;padding:6px 0}}
.diff .dl{{color:#b25c00;font-weight:600;margin-top:6px;font-size:12px}}
.diff .f{{font-family:Consolas,monospace;font-size:11.5px;color:#39404e}}
.diff .fm{{color:#8b93a7;font-size:12px}}
.tag{{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:999px;
  background:#fff4e3;color:#b25c00;font-size:11px;font-weight:600}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.kv{{font-size:13px}} .kv b{{display:inline-block;min-width:74px;color:#5b6573;font-weight:600}}
footer{{margin-top:26px;color:#8b93a7;font-size:12px;text-align:center}}
@media print{{body{{background:#fff}}.card{{break-inside:avoid}}}}
</style></head><body><div class="wrap">
<h1>《环世界》Mod 对齐报告</h1>
<div class="sub">MCOn-line · 只读审计 · 生成于 {time}<br>
本机清单：{ta}（{sa}）&nbsp;&nbsp;对方清单：{tb}（{sb}）</div>
<div class="badge">{icon} {btext}</div>
<div class="sub">本次只比对，不修改任何文件。补齐 / 删除 / 排序请手动完成。</div>

<div class="card"><h2>一致性校验</h2>{checks}</div>

<div class="card"><h2>① 仅本机启用的 Mod（对方没有，共 {na} 个）</h2>
{table_oa}</div>

<div class="card"><h2>② 仅对方启用的 Mod（本机没有，共 {nb} 个）</h2>
{table_ob}</div>

<div class="card"><h2>③ 版本 / 兼容版本不同（共 {nv} 个）</h2>
{table_v}</div>

<div class="card"><h2>④ 文件内容不同（严格 SHA-256，共 {nc} 个）</h2>
{table_c}</div>

<div class="card"><h2>⑤ 加载顺序差异</h2>
<div class="sub">已先过滤成「双方共有的 {nc2} 个 Mod」再比较相对顺序，避免因缺少 Mod 造成整表误报。</div>
{table_o}
<h2 style="margin-top:18px">依赖倒置</h2>
{table_i}</div>

<div class="card"><h2>⑥ 游戏版本 / 官方 DLC（仅信息，不影响 Mod 对齐）</h2>
<div class="grid"><div class="kv"><b>本机</b>游戏 {gva}（{gvsa}）</div>
<div class="kv"><b>对方</b>游戏 {gvb}（{gvsb}）</div>
<div class="kv"><b>已安装 DLC</b>仅本机 {da} / 仅对方 {db}</div>
<div class="kv"><b>已启用扩展</b>仅本机 {ea} / 仅对方 {eb}</div>{dlc_note}</div>
{table_dlc}</div>

<div class="card"><h2>⑦ 结构 / 来源问题（共 {ns} 项）</h2>
{table_s}
<h2 style="margin-top:18px">同 PackageId 多来源（各自独立记录，未合并）</h2>
{table_src}</div>

<footer>扫描耗时：本机 {ea_s}s（缓存命中 {ch}）/ 对方 {eb_s}s &nbsp;·&nbsp; 报告文件可离线打开</footer>
</div></body></html>""".format(
        bbg=badge_bg, bfg=badge_fg, btext=badge_tx, icon="✔" if ok else "✘",
        time=_esc(time.strftime("%Y-%m-%d %H:%M:%S")),
        ta=_esc(res["meta"].get("timeA")), tb=_esc(res["meta"].get("timeB")),
        sa=_fmt_size(stats_a.get("bytes")), sb=_fmt_size(stats_b.get("bytes")),
        checks=checks_html,
        na=len(res["onlyA"]), nb=len(res["onlyB"]),
        table_oa=table(["PackageId", "名称", "版本", "位置"], only_a),
        table_ob=table(["PackageId", "名称", "版本", "位置"], only_b),
        nv=len(res["verDiff"]),
        table_v=table(["名称", "本机版本", "本机兼容", "对方版本", "对方兼容"], ver_rows),
        nc=len(res["contentDiff"]),
        table_c=table(["名称", "文件数", "体积", "内容指纹（前16位）", "差异明细"], content_rows),
        nc2=res["order"]["commonCount"],
        table_o=table(["名称", "本机位置", "对方位置", "位移", "本机前一项", "对前一项"], order_rows,
                      "相对加载顺序完全一致 ✔" if res["order"]["ok"] else "无"),
        table_i=table(["侧", "Mod", "其依赖"], inv_rows),
        gva=_esc(g["a"].get("version") or "未知"), gvsa=_esc(g["a"].get("versionSrc") or "-"),
        gvb=_esc(g["b"].get("version") or "未知"), gvsb=_esc(g["b"].get("versionSrc") or "-"),
        da=_esc(_fmt_list(d["installed"]["onlyA"])), db=_esc(_fmt_list(d["installed"]["onlyB"])),
        ea=_esc(_fmt_list(d["enabled"]["onlyA"])), eb=_esc(_fmt_list(d["enabled"]["onlyB"])),
        dlc_note=('<div class="kv"><b>提示</b>' + _esc(res.get("dlcNote") or DLC_INFO_NOTE) + '</div>'
                  if res.get("dlcMismatch") else ""),
        table_dlc=table(["DLC", "本机版本", "对方版本"],
                        "".join('<tr><td>{}</td><td class="mono">{}</td><td class="mono">{}</td></tr>'
                                .format(_esc(v["name"]), _esc(v["va"] or "-"), _esc(v["vb"] or "-"))
                                for v in d["installed"]["ver"])),
        ns=len(res["struct"]), table_s=table(["类型", "名称", "说明", "PackageId"], struct_rows),
        table_src=table(["名称", "本机来源", "对方来源"], src_rows),
        ea_s=stats_a.get("elapsed", "-"), eb_s=stats_b.get("elapsed", "-"),
        ch=stats_a.get("cacheHit", 0),
    )


def write_reports(res: dict, out_dir: str, hide_paths: bool = True) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = "Mod对齐_{}".format(stamp)
    hp = os.path.join(out_dir, base + ".html")
    tp = os.path.join(out_dir, base + ".txt")
    with open(hp, "w", encoding="utf-8") as f:
        f.write(render_html(res))
    with open(tp, "w", encoding="utf-8") as f:
        f.write(render_txt(res))
    return {"html": hp, "txt": tp, "txtText": render_txt(res)}


# ================================================================== 隧道子进程


class ModTunnel:
    """本模块专用的 openp2p 子进程：独立工作目录、独立日志、独立生命周期。

    同时解析 OpenP2P 的真实就绪信号（login ok / LISTEN ON），供调用方等待
    隧道真正可用的超时控制；不再只凭“进程存活 4 秒”就认为隧道已启动。
    """

    def __init__(self, exe_getter, workdir: str, on_line):
        self.exe_getter = exe_getter
        self.workdir = workdir
        self.on_line = on_line
        self.proc = None
        self.args = []
        self._stopping = False
        # RLock：start() 与界面线程 stop() 串行化，避免 stop 在旧进程清空后、
        # 新进程写入前返回，导致旧清理逻辑与新会话交错（误杀或漏杀）。
        self._lock = threading.RLock()
        self._gen = 0
        self._lines_lock = threading.Lock()
        self._login_evt = threading.Event()
        self._listen_evt = threading.Event()
        self._eof_evt = threading.Event()
        self.node = ""
        self.listen_port = None
        self.connection_type = "unknown"
        self.exit_code = None
        self.wait_phase = "login"
        self._lines = []

    @property
    def pid(self):
        p = self.proc
        return getattr(p, "pid", None) if p is not None else None

    @property
    def running(self) -> bool:
        p = self.proc
        return p is not None and p.poll() is None

    def ready(self, role: str = "host") -> bool:
        """当前进程是否存活且已完成 OpenP2P 就绪握手（供复用隧道前校验）。"""
        if not self.running:
            return False
        target = self._listen_evt if role == "guest" else self._login_evt
        return bool(target.is_set())

    def _reset_state(self) -> None:
        self._login_evt.clear()
        self._listen_evt.clear()
        self._eof_evt.clear()
        self.node = ""
        self.listen_port = None
        self.connection_type = "unknown"
        self.exit_code = None
        self.wait_phase = "login"
        with self._lines_lock:
            self._lines = []

    def _handle_line(self, line: str) -> None:
        with self._lines_lock:
            self._lines.append(line)
            if len(self._lines) > 80:
                del self._lines[:40]
        m = LOGIN_RE.search(line)
        if m:
            self.node = m.group(1)
            self._login_evt.set()
        m2 = LISTEN_RE.search(line)
        if m2:
            try:
                self.listen_port = int(m2.group(1))
            except Exception:
                self.listen_port = None
            self._listen_evt.set()
        # 仅识别明确措辞；无法判断时保持 unknown，不把中继误报成直连
        if TUNNEL_RELAY_RE.search(line):
            self.connection_type = "relay"
        elif TUNNEL_DIRECT_RE.search(line):
            self.connection_type = "direct"

    def last_logs(self, n: int = 4) -> str:
        with self._lines_lock:
            rows = list(self._lines[-max(1, int(n)):])
        return "\n".join(rows)

    def start(self, args) -> None:
        exe = self.exe_getter()
        os.makedirs(self.workdir, exist_ok=True)
        # 同一实例只保留一个隧道子进程；整个过程持锁，确保与界面取消/收尾串行，
        # 并且只清理本实例启动的旧进程（旧进程 PID 不会被用来杀新进程）。
        with self._lock:
            try:
                self.stop(reason="重启前清理旧隧道")
            except Exception:
                pass
            self._gen += 1
            gen = self._gen
            self.args = list(args)
            self._stopping = False
            self._reset_state()
            try:
                p = subprocess.Popen(
                    [exe] + list(args), cwd=self.workdir,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    bufsize=1, text=True, encoding="utf-8", errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                self._stopping = True
                raise
            self.proc = p
        try:
            self.on_line("[mod] OpenP2P 已启动（PID {}）".format(p.pid))
        except Exception:
            pass
        threading.Thread(target=self._read_loop, args=(p, gen), daemon=True).start()

    def _read_loop(self, p=None, gen=None) -> None:
        p = p or self.proc
        if not p or not p.stdout:
            return
        if gen is None:
            gen = self._gen

        def _stale() -> bool:
            return self._stopping or self.proc is not p or gen != self._gen

        try:
            for line in iter(p.stdout.readline, ""):
                if _stale():
                    break
                line = line.rstrip("\r\n")
                if line.strip():
                    self._handle_line(line)
                    self.on_line(line)
        except Exception as e:
            if not _stale():
                try:
                    self.on_line("[tunnel] 日志读取中断: {}".format(e))
                except Exception:
                    pass
        finally:
            if self.proc is p and gen == self._gen:
                try:
                    if p.poll() is None:
                        p.wait(timeout=0.5)
                except Exception:
                    pass
                try:
                    self.exit_code = p.poll()
                except Exception:
                    self.exit_code = None
                self._eof_evt.set()
                if not self._stopping:
                    try:
                        self.on_line("[mod] OpenP2P 进程已退出（PID {}，返回码 {}）".format(
                            getattr(p, "pid", "-"), self.exit_code))
                    except Exception:
                        pass
            try:
                p.stdout.close()
            except Exception:
                pass

    def wait_ready(self, role: str = "host", timeout: float = TUNNEL_LOGIN_TIMEOUT,
                   cancel=None) -> bool:
        """等待 OpenP2P 真实就绪：房主等 login ok，加入方等本地代理 LISTEN ON。

        两段分别计时：① start → login ok（timeout 秒）；② 加入方 login ok → LISTEN ON
        （TUNNEL_CONNECT_TIMEOUT 秒）。部分网络仅登录就要 15～20 秒，旧的 20 秒总超时
        会在登录刚完成时到期，加入方永远等不到本地代理就绪。
        """
        self.wait_phase = "login"
        target = self._listen_evt if role == "guest" else self._login_evt
        deadline = time.time() + max(0.05, float(timeout))
        while True:
            if cancel is not None and cancel.is_set():
                return False
            if target.is_set():
                return True
            if role == "guest" and self.wait_phase == "login" and self._login_evt.is_set():
                # 登录成功后才开始打洞/中继：建连另给一段独立的时间，不占用登录预算
                self.wait_phase = "connect"
                deadline = time.time() + max(0.05, float(TUNNEL_CONNECT_TIMEOUT))
            if not self.running or self._eof_evt.is_set():
                tail = self.last_logs()
                raise IOError("OpenP2P 进程已退出（返回码 {}）{}".format(
                    self.exit_code, ("：" + tail.replace("\n", " | ")[:300]) if tail else ""))
            remain = deadline - time.time()
            if remain <= 0:
                return False
            target.wait(min(0.1, remain))

    def stop(self, reason: str = "") -> None:
        # 允许界面线程与后台收尾线程并发/重复调用（幂等）：加锁串行化，避免同一进程被重复 taskkill
        with self._lock:
            self._stopping = True
            self._gen += 1
            p, self.proc = self.proc, None
            if p is None:
                return
            pid = getattr(p, "pid", "-")
            try:
                if p.poll() is None:
                    try:
                        r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                                           creationflags=CREATE_NO_WINDOW, timeout=3,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        rc = getattr(r, "returncode", 1)
                    except Exception:
                        rc = 1
                    if rc != 0 and p.poll() is None:
                        p.kill()
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            try:
                p.wait(timeout=2)
            except Exception:
                # taskkill 失败/超时时必须再强制终止，避免旧 OpenP2P 与新进程同时使用同一节点 UID
                try:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=2)
                except Exception:
                    pass
                try:
                    if p.poll() is None:
                        os.kill(p.pid, 9)
                except Exception:
                    pass
            try:
                self.exit_code = p.poll()
            except Exception:
                pass
            self._eof_evt.set()
            try:
                self.on_line("[mod] 已关闭 OpenP2P（PID {}，原因：{}，返回码 {}）".format(
                    pid, reason or "主动关闭", self.exit_code))
            except Exception:
                pass


# ================================================================== 界面模块


def _pair_code() -> str:
    import random
    return "".join(random.choice(PAIR_CHARS) for _ in range(6))


def _read_windows_clipboard_text(timeout: float = 1.0):
    """在后台线程读取 Windows 剪贴板文本，返回 (text, error)。

    使用 Win32 Clipboard API 并限制重试时间，避免其他程序占用剪贴板时卡住 UI。
    """
    if os.name != "nt":
        return None, "当前系统不支持直接读取剪贴板"
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
    except Exception as e:
        return None, "无法调用系统剪贴板（{}）".format(e)

    deadline = time.time() + max(0.1, float(timeout or 1.0))
    opened = False
    while time.time() < deadline:
        try:
            if user32.OpenClipboard(None):
                opened = True
                break
        except Exception:
            pass
        time.sleep(0.03)
    if not opened:
        return None, "剪贴板正被其他程序占用"
    try:
        # CF_UNICODETEXT = 13；兼容只提供 ANSI 文本（CF_TEXT = 1）的旧程序
        if user32.IsClipboardFormatAvailable(13):
            handle = user32.GetClipboardData(13)
            if not handle:
                return None, "剪贴板中没有可读取的文本"
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None, "无法访问剪贴板内容"
            try:
                return ctypes.wstring_at(ptr) or "", ""
            finally:
                kernel32.GlobalUnlock(handle)
        if user32.IsClipboardFormatAvailable(1):
            handle = user32.GetClipboardData(1)
            if not handle:
                return None, "剪贴板中没有可读取的文本"
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None, "无法访问剪贴板内容"
            try:
                data = ctypes.string_at(ptr)
                try:
                    return data.decode("mbcs"), ""
                except Exception:
                    return data.decode("utf-8", errors="replace"), ""
            finally:
                kernel32.GlobalUnlock(handle)
        return None, "剪贴板中没有文本内容"
    except Exception as e:
        return None, "读取剪贴板时出错（{}）".format(e)
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _parse_room_info_text(text):
    """解析 MCON 对齐房间分享文本，返回 (info, error)。

    兼容当前格式「对齐房间信息（MCON Mod 管理）」与旧版「房间信息（MCON Mod 管理）」，
    同时容忍全角/半角冒号、空格、字段顺序变化。只解析并校验，不修改任何字段。
    """
    raw = str(text or "").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return None, "剪贴板为空，请先复制房主发来的对齐房间信息。"
    if len(raw) > 50000:
        return None, "无法识别房间信息：剪贴板内容过长，请确认复制的是房主发来的对齐房间信息。"
    re_i = re.I

    pair_raw = ""
    for pat in (
        r"配对码(?:\s*[（(][^）)\n]{0,24}[）)])?\s*[:：=]\s*([A-Za-z0-9]{1,32})",
        r"pair(?:\s*code)?\s*[:：=]\s*([A-Za-z0-9]{1,32})",
    ):
        m = re.search(pat, raw, re_i)
        if m:
            pair_raw = m.group(1).strip()
            break

    uid_raw = ""
    for pat in (
        r"(?:房主|对方|主人)\s*(?:UID|ID|用户\s*ID|用户ID)\s*[:：=]\s*([A-Za-z0-9_.\-]{1,64})",
        r"(?<![A-Za-z0-9_])(?:UID|用户\s*ID|用户ID)\s*[:：=]\s*([A-Za-z0-9_.\-]{1,64})",
    ):
        m = re.search(pat, raw, re_i)
        if m:
            uid_raw = m.group(1).strip()
            break

    port_raw = ""
    for pat in (
        r"(?:房主\s*)?(?:游戏端口|房间端口)\s*[:：=]\s*(\d{1,6})",
        r"(?:^|\n)\s*(?:房主\s*)?端口\s*[:：=]\s*(\d{1,6})",
    ):
        m = re.search(pat, raw, re_i)
        if m:
            port_raw = m.group(1).strip()
            break

    local_raw = ""
    m = re.search(r"(?:本机端口|本地代理端口|本地端口)\s*[:：=]\s*(\d{1,6})", raw, re_i)
    if m:
        local_raw = m.group(1).strip()

    if not any((pair_raw, uid_raw, port_raw, local_raw)):
        return None, "无法识别房间信息：请复制房主发来的完整对齐房间信息（包含配对码、房主 UID 和游戏端口）。"

    invalid, missing = [], []
    if not pair_raw:
        has_label = bool(re.search(r"配对码\s*[:：=]", raw))
        (invalid if has_label else missing).append("配对码")
    if not uid_raw:
        has_label = bool(re.search(r"UID\s*[:：=]", raw, re_i))
        (invalid if has_label else missing).append("房主 UID")
    if not port_raw:
        has_label = bool(re.search(
            r"(?:(?:游戏端口|房间端口|房主端口)\s*[:：=])|(?:(?:^|\n)\s*端口\s*[:：=])", raw))
        (invalid if has_label else missing).append("游戏端口")
    if invalid:
        return None, "房间信息格式错误：{}字段内容无效，请让房主重新复制完整的对齐房间信息。".format(
            "、".join(invalid))
    if missing:
        return None, "房间信息不完整：缺少{}。请让房主复制完整的对齐房间信息。".format(
            "、".join(missing))

    pair = pair_raw.upper()
    if not re.fullmatch(r"[A-Z0-9]{4,32}", pair):
        return None, "房间信息格式错误：配对码“{}”格式不正确。".format(pair_raw)
    uid = uid_raw.strip().strip("`'\"“”‘’")
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", uid):
        return None, "房间信息格式错误：房主 UID“{}”格式不正确。".format(uid_raw)
    try:
        port_i = int(port_raw)
    except Exception:
        port_i = 0
    if not (1 <= port_i <= 65535):
        return None, "房间信息格式错误：游戏端口 {} 不在 1-65535 范围内。".format(port_raw)
    local_i = None
    if local_raw:
        try:
            local_i = int(local_raw)
        except Exception:
            local_i = 0
        if not (1 <= local_i <= 65535):
            return None, "房间信息格式错误：本机端口 {} 不在 1-65535 范围内。".format(local_raw)
    return {"pair": pair, "uid": uid, "port": port_i, "local_port": local_i}, ""


class ModAlignModule:
    """「Mod 对齐」面板：只增不改地挂在 main.py 里，与联机功能互不影响"""

    def __init__(self, page, colors=None, runtime_root="", ensure_openp2p=None,
                 gen_uid=None, pick_free_port=None, token="", settings_get=None,
                 settings_save=None, toast=None):
        self.page = page
        self.C = dict(COLORS_FALLBACK)
        if colors:
            self.C.update(colors)
        self._runtime_root = runtime_root or os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "MCOn-line")
        self._ensure_openp2p = ensure_openp2p or (lambda: "")
        self._gen_uid = gen_uid or (lambda: "mod" + str(int(time.time())))
        self._pick_free_port = pick_free_port or (lambda: 25666)
        self._token = str(token or "")
        self._settings_get = settings_get or (lambda: {})
        self._settings_save = settings_save or (lambda d: None)
        self._toast_cb = toast or (lambda m: None)

        self.settings = dict(self._settings_get() or {})
        self.manifest = None
        self.peer = None
        self.result = None
        self.reports = None
        self.role = self.settings.get("role") or "host"
        if self.role not in ("host", "guest"):
            self.role = "host"
        # 恢复上次保存的对齐 UID；旧版每次启动都会重新生成，导致好友仍拿着旧 UID 连不上
        self.uid = str(self.settings.get("uid") or "").strip() or self._gen_uid()
        if self.settings.get("uid") != self.uid:
            self.settings["uid"] = self.uid
            self._save_settings()
        self.pair = _pair_code()
        self._busy = False
        # 任务生命周期：单一取消信号 + 任务线程引用 + 状态锁
        # （_busy 恒为 True 时必有且仅有一个由本模块启动的后台任务线程）
        self._cancel_evt = threading.Event()
        self._task_lock = threading.RLock()
        self._task_thread = None
        self._task_kind = ""
        self._log_lines = []
        self._closing = False
        self._tunnel = ModTunnel(self._exe, os.path.join(self._runtime_root, "mod_align_node"),
                                self._enqueue_log)
        # 已存活隧道的身份签名（role/UID/端口/配对码）；对比成功后保留给同步阶段复用，避免重复打洞
        self._tunnel_live_sig = None
        self._keep_tunnel_for_sync = False
        # 后台预热：进入房主/加入房间表单后提前启动 OpenP2P，把 NAT/IPv6 探测和登录耗时
        # 隐藏到用户填写/核对房间信息期间，点击连接时可直接复用同一条隧道
        self._prewarm_lock = threading.RLock()
        self._prewarm_gen = 0
        self._prewarm_timer = None
        self._picker = None
        self._pick_target = None
        self.mod_table = None
        self._stage_state = {k: "waiting" for k, _ in STAGE_DEFS}
        self._scan_last_push = 0.0
        self._exchange_phase = ""
        # V4.2 对齐方向：host/guest 决定最终目标环境；旧版 auto/skip 不再作为界面默认选中
        _saved_policy = str(self.settings.get("sync_policy") or "")
        self.sync_policy = _saved_policy if _saved_policy in ("host", "guest") else ""
        self.sync_plan = None
        self.sync_result = None
        self._peer_overview = None
        self._dir_expanded = False
        self._adv_expanded = False
        self._direction_cards = {}
        self._direction_marks = {}
        self._sync_confirm_evt = threading.Event()
        self._sync_reject_evt = threading.Event()
        self._sync_last_ui = 0.0
        self._sync_diag = {}
        self._sync_bytes_total = 1
        self._sync_cur_op = 0
        self._sync_total_ops = 0
        self._sync_done_ops = 0
        self._sync_failed_ops = 0
        # V4.3 五阶段向导与折叠状态
        self._wizard_step = 1
        self._wizard_phase = "select"
        self._plan_details_expanded = False
        self._results_expanded = False
        self._sync_debug_expanded = False
        self._sync_error = ""
        self._wait_override = ""
        self._sync_total_files = 0
        self._sync_files_done = 0
        self._sync_started_at = 0.0
        self._sync_current_pkg = ""
        # V4.4 两级页面：一级「Mod 管理」只展示本机环境，二级进入联机对齐
        self._page_mode = "local"          # local / sync
        self._collab_mode = ""             # "" / host / guest
        self._collab_selected = ""         # 入口卡片用户主动选中项："" / host / guest
        self._local_list_expanded = False
        self._local_search = ""
        self._local_anomaly_expanded = False
        self._local_scan_state = "idle"    # idle / scanning / done / failed / cancelled
        self._local_scan_message = ""
        self._local_auto_scan_done = False
        self._local_mod_entries = []
        self._result_details_expanded = False
        _saved_gp = str(self.settings.get("guest_port") or "").strip()
        _saved_gl = str(self.settings.get("guest_local") or "").strip()
        if "guest_local_manual" in self.settings:
            self._guest_local_manual = bool(self.settings.get("guest_local_manual"))
        else:
            self._guest_local_manual = bool(_saved_gl and _saved_gp and _saved_gl != _saved_gp)
        self._guest_autofill_guard = False
        # 记录玩家在当前加入表单里手动修改过的字段，粘贴房间信息时不覆盖这些字段
        self._guest_pair_manual = False
        self._guest_uid_manual = False
        self._guest_port_manual = False
        self._paste_room_busy = False
        self._sync_prep_connected = False
        self._ui_last_activity = time.time()
        self._local_scan_progress_base = ""
        self._scan_subphase = ""
        self._active_stage_key = ""
        self._watchdog_stop = threading.Event()
        self._watchdog_started = False
        self._watchdog_active_hint = False
        self._watchdog_hint_text = ""
        self._watchdog_prev_override = None
        self.container = None
        self._build()
        self._start_ui_watchdog()

    # ---------------- 基础 ----------------
    @property
    def report_dir(self) -> str:
        d = os.path.join(self._runtime_root, "mod_reports")
        os.makedirs(d, exist_ok=True)
        return d

    def _exe(self) -> str:
        p = self._ensure_openp2p()
        if not p or not os.path.isfile(p):
            raise IOError("找不到 openp2p.exe")
        return p

    def _tunnel_pid(self):
        try:
            return getattr(self._tunnel, "pid", None)
        except Exception:
            return None

    def _stop_tunnel(self, reason: str = "") -> None:
        """兼容真实 ModTunnel(reason=...) 与测试替身 stop() 无参签名。"""
        self._tunnel_live_sig = None
        self._keep_tunnel_for_sync = False
        try:
            try:
                self._tunnel.stop(reason=reason)
            except TypeError:
                self._tunnel.stop()
        except Exception:
            pass

    def _tunnel_process_alive(self, role: str = "") -> bool:
        """隧道进程是否真实存活（若存在 ready(role) 则同时要求已完成就绪握手）。"""
        t = self._tunnel
        try:
            if not bool(getattr(t, "running", False)):
                return False
            fn = getattr(t, "ready", None)
            if callable(fn):
                try:
                    return bool(fn(role or self.role))
                except TypeError:
                    return bool(fn())
            if role == "guest" and hasattr(t, "_listen_evt"):
                return bool(t._listen_evt.is_set())
            if role == "host" and hasattr(t, "_login_evt"):
                return bool(t._login_evt.is_set())
            return True
        except Exception:
            return False

    def _tunnel_live_matches(self, sig) -> bool:
        if not sig or self._tunnel_live_sig != sig:
            return False
        return self._tunnel_process_alive(str(sig[0]))

    def _tunnel_running_matches(self, sig) -> bool:
        """签名一致且 OpenP2P 进程存活（允许仍在启动/等待 login 或 LISTEN）。"""
        if not sig or self._tunnel_live_sig != sig:
            return False
        try:
            return bool(getattr(self._tunnel, "running", False))
        except Exception:
            return False

    def _cancel_prewarm(self) -> None:
        """取消尚未执行的预热定时器；不关闭已经启动的隧道。"""
        with self._prewarm_lock:
            self._prewarm_gen += 1
            t = self._prewarm_timer
            self._prewarm_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def _schedule_prewarm_tunnel(self, delay: float = 0.8) -> None:
        """在房主/加入房间表单空闲时，延迟启动后台隧道预热（不占用 _busy 任务状态）。"""
        try:
            if self._closing or self._busy:
                return
            if self._page_mode != "sync" or self._collab_mode not in ("host", "guest"):
                return
            if self.role != self._collab_mode or self._sync_subview() != "entry":
                return
            if self.container is not None and not bool(getattr(self.container, "visible", False)):
                return
        except Exception:
            return
        self._cancel_prewarm()
        with self._prewarm_lock:
            gen = self._prewarm_gen
            timer = threading.Timer(max(0.0, float(delay)), self._prewarm_worker, args=(gen,))
            timer.daemon = True
            self._prewarm_timer = timer
        try:
            timer.start()
        except Exception:
            pass

    def _prewarm_prepare(self, role: str):
        """根据当前表单生成与正式连接完全一致的隧道签名和启动参数。"""
        if role == "host":
            port = self._to_int(self.port_text.value, 1, 65535)
            if not port:
                return None
            pair = (self.pair or "").upper()
            uid = str(self.uid or "").strip()
            sig = ("host", uid, int(port), pair)
            args = ["-newconfig", "-token", self._token, "-node", uid,
                    "-srcport", str(port), "-sharebandwidth", "8"]
            pp = self._pick_free_port()
            if pp:
                args += ["-publicipport", str(pp)]
            return sig, args, {"role": role, "port": int(port), "pair": pair, "uid": uid}
        pair = (self.guest_pair.value or "").strip().upper()
        uid = (self.guest_uid.value or "").strip()
        hp = self._to_int(self.guest_port.value, 1, 65535)
        lp = self._to_int(self.guest_local.value, 1, 65535) or hp
        if not pair or not uid or not hp or not lp:
            return None
        sig = ("guest", uid, int(hp), int(lp), pair)
        args = ["-newconfig", "-token", self._token, "-node", self._gen_uid(),
                "-peernode", uid, "-dstport", str(hp), "-srcport", str(lp),
                "-sharebandwidth", "8"]
        pp = self._pick_free_port()
        if pp:
            args += ["-publicipport", str(pp)]
        return sig, args, {"role": role, "uid": uid, "hp": int(hp), "lp": int(lp), "pair": pair}

    def _prewarm_worker(self, gen: int) -> None:
        try:
            if self._closing or self._busy:
                return
            if self._page_mode != "sync" or self._collab_mode not in ("host", "guest"):
                return
            if self.role != self._collab_mode or self._sync_subview() != "entry":
                return
            if self.container is not None and not bool(getattr(self.container, "visible", False)):
                return
            with self._prewarm_lock:
                if gen != self._prewarm_gen:
                    return
            prep = self._prewarm_prepare(self.role)
            if not prep:
                return
            sig, args, info = prep
            old_running = False
            with self._prewarm_lock:
                if gen != self._prewarm_gen or self._busy or self._closing:
                    return
                if self._tunnel_live_sig == sig and bool(getattr(self._tunnel, "running", False)):
                    return
                old_running = bool(getattr(self._tunnel, "running", False))
            if old_running:
                # 旧预热隧道的房间信息已变化：先回收，再按新信息预热
                self._stop_tunnel("房间信息变化，重新预热")
            with self._prewarm_lock:
                if gen != self._prewarm_gen or self._busy or self._closing:
                    return
                if self._tunnel_live_sig == sig and bool(getattr(self._tunnel, "running", False)):
                    return
                if bool(getattr(self._tunnel, "running", False)):
                    return
                if info["role"] == "host":
                    if not self._port_free(info["port"]):
                        return
                else:
                    lp = info["lp"]
                    if not self._port_free(lp) or self._local_port_occupied(lp):
                        return
                try:
                    self._tunnel.start(args)
                except Exception as e:
                    self._tunnel_live_sig = None
                    try:
                        self.log("提前预热 OpenP2P 失败：{}".format(e))
                    except Exception:
                        pass
                    return
                self._tunnel_live_sig = sig
            try:
                self.log("已提前启动 OpenP2P 隧道（后台预热，点击连接后可直接复用）")
                self._refresh_action_state()
                self.page.update()
            except Exception:
                pass
        except Exception:
            pass

    def _start_tunnel_args(self, args) -> None:
        """检查取消信号后启动隧道；若启动瞬间恰逢用户停止，立即回收进程，避免残留占用端口。"""
        _check_cancel(self._cancel_evt)
        self._tunnel.start(args)
        if self._cancel_evt.is_set():
            self._stop_tunnel("启动后立即取消")
            raise TaskCancelled("用户手动停止")

    def _wait_tunnel_ready(self, role: str, timeout: float = TUNNEL_LOGIN_TIMEOUT) -> None:
        """等待 OpenP2P 隧道真正登录/监听就绪；失败或取消立即抛出，不再盲目继续。"""
        fn = getattr(self._tunnel, "wait_ready", None)
        if not callable(fn):
            # 兼容测试中的 FakeTunnel（无真实子进程输出）：保持原来的短暂等待
            if self._cancel_evt.wait(4):
                raise TaskCancelled("用户手动停止")
            if not self._tunnel.running:
                raise IOError("openp2p 启动失败（查看上方日志）")
            return
        label = "房主隧道" if role == "host" else "加入方本地代理"
        try:
            self._wait_override = "正在登录 OpenP2P 隧道…"
            self.sync_cur_text.value = "正在登录 OpenP2P 隧道（等待 {} 就绪）…".format(label)
            self._status("正在登录 OpenP2P 隧道…", self.C["orange"])
        except Exception:
            pass
        try:
            ok = fn(role=role, timeout=float(timeout), cancel=self._cancel_evt)
        except TypeError:
            ok = fn(role=role, timeout=float(timeout))
        if self._cancel_evt.is_set():
            raise TaskCancelled("用户手动停止")
        if not ok:
            tail = ""
            try:
                tail = self._tunnel.last_logs() or ""
            except Exception:
                pass
            phase = str(getattr(self._tunnel, "wait_phase", "login") or "login")
            if role == "guest" and phase == "connect":
                msg = "OpenP2P 加入方本地代理超时（已登录，但 {:.0f} 秒内未收到 LISTEN 就绪信号；与房主的隧道未建立）".format(
                    float(TUNNEL_CONNECT_TIMEOUT))
            else:
                msg = "OpenP2P {}登录超时（{:.0f} 秒内未收到 login ok）".format(
                    "房主" if role == "host" else "加入方", float(timeout))
            low_tail = tail.lower()
            if "peer offline" in low_tail or "node offline" in low_tail:
                msg += "；OpenP2P 报告对端节点离线（peer offline）"
            if tail:
                msg += "；OpenP2P 输出：" + tail.replace("\n", " | ")[:260]
            self.log(msg)
            raise IOError(msg)
        node = str(getattr(self._tunnel, "node", "") or "").strip()
        if role == "host" and node and node != self.uid:
            # OpenP2P 实际登录节点与界面显示不一致时，以真实节点为准并保存
            self.log("OpenP2P 实际节点 UID：{}（替换本机 UID 并保存）".format(node))
            self.uid = node
            try:
                self.uid_text.value = node
            except Exception:
                pass
            self.settings["uid"] = node
            self._save_settings()
        if role == "guest":
            lp = getattr(self._tunnel, "listen_port", None)
            self.log("OpenP2P 加入方已就绪（本机节点 {}，代理监听 {}）".format(
                node or "-", lp or "-"))
        else:
            self.log("OpenP2P 房主隧道已就绪（节点 {}）".format(self.uid))

    def _save_settings(self) -> None:
        try:
            self._settings_save(self.settings)
        except Exception:
            pass

    def _enqueue_log(self, line: str) -> None:
        self._log_lines.append(line)
        if len(self._log_lines) > 800:
            del self._log_lines[:200]
        try:
            color = self.C["text3"] if line.startswith("[mod]") else self.C["log_text"]
            if "ok" in line.lower() and "punch" in line.lower():
                color = self.C["green"]
            if "error" in line.lower() or "fail" in line.lower():
                color = self.C["red"]
            self.log_view.controls.append(ft.Text(line, size=11.5, color=color,
                                                  font_family=FONT_MONO, selectable=True))
            if len(self.log_view.controls) > 800:
                del self.log_view.controls[:200]
            self.page.update()
        except Exception:
            pass

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self._enqueue_log("[{}] {}".format(stamp, msg))

    def _status(self, text: str, color: str = "") -> None:
        try:
            self.status_text.value = text
            self.status_text.color = color or self.C["text2"]
            self.page.update()
        except Exception:
            pass

    def _progress(self, val, text=None) -> None:
        try:
            if val is None:
                self.progress.visible = False
                self.progress_text.visible = False
                self.progress_text.value = ""
            else:
                self.progress.visible = True
                self.progress.value = max(0.0, min(1.0, float(val)))
            if text is not None:
                self.progress_text.value = text
                self.progress_text.visible = bool(text)
            self.page.update()
        except Exception:
            pass

    # ---------------- 构建界面 ----------------
    def _card(self, controls, pad=16):
        return UIK.panel(controls, pad=pad, spacing=10)

    def _section(self, icon, title, trailing=None, sub=""):
        """面板标题行：图标 + 标题 + 说明 + 右侧附加控件（与主界面一致）"""
        return UIK.section(icon, title, trailing=trailing, hint=sub)

    def _btn(self, text, icon=None, on_click=None, primary=False, disabled=False, dim=False):
        """统一按钮：primary=蓝色主按钮，其余=次级按钮（与主界面一致）"""
        if primary:
            return UIK.primary_button(text, icon=icon, on_click=on_click, disabled=disabled, height=34)
        return UIK.secondary_button(text, icon=icon, on_click=on_click, disabled=disabled, height=34,
                                    color=self.C["text2"] if dim else None)

    def _wizard_header(self, num: str, title: str, hint: str = "", trailing=None):
        """五阶段面板标题：步骤编号 + 标题 + 说明 + 右侧状态/操作"""
        C = self.C
        badge = ft.Container(
            content=ft.Text("步骤 {}".format(num), size=11, color=C["primary"],
                            weight=ft.FontWeight.W_600),
            bgcolor=C["primary_soft"], border_radius=UIK.RADIUS["small"],
            padding=ft.padding.symmetric(3, 8),
        )
        parts = [badge, ft.Text(title, size=14, weight=ft.FontWeight.W_600, color=C["text"])]
        if hint:
            parts.append(ft.Text(hint, size=11.5, color=C["text3"]))
        parts.append(ft.Container(expand=True))
        if trailing is not None:
            if isinstance(trailing, (list, tuple)):
                parts.extend(trailing)
            else:
                parts.append(trailing)
        return ft.Row(parts, spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _build(self) -> None:
            C = self.C
            s = self.settings

            def copy_suffix(getter, tip):
                return UIK.icon_button(ft.Icons.CONTENT_COPY, tooltip=tip, size=16, width=28,
                                       height=28, color=C["text2"],
                                       on_click=lambda e: self._copy(getter()))

            def pick_btn(name, target):
                return UIK.icon_button(ft.Icons.FOLDER_OPEN, tooltip="选择文件 / 文件夹",
                                       size=16, width=28, height=28, color=C["text2"],
                                       on_click=lambda e, n=name, t=target: self._pick(n, t))

            # ================================================================
            # 顶部：页面标题（一级页面：Mod 管理）
            # ================================================================
            self.back_btn = UIK.secondary_button(
                "返回联机中心", icon=ft.Icons.ARROW_BACK,
                on_click=lambda e: self._on_back(), height=32,
            )
            header = UIK.page_header(
                "Mod 管理",
                "查看本机 Mod 环境；需要和好友使用同一套 Mod 时，再进入联机对齐。",
                trailing=self.back_btn,
            )

            # ================================================================
            # 一级页面：本机环境概览
            # ================================================================
            self.ov_mine_installed = ft.Text("—", size=22, weight=ft.FontWeight.W_600, color=C["text"])
            self.ov_mine_active = ft.Text("—", size=22, weight=ft.FontWeight.W_600, color=C["text"])
            self.ov_local_valid = ft.Text("—", size=22, weight=ft.FontWeight.W_600, color=C["text"])
            self.ov_local_issues = ft.Text("—", size=22, weight=ft.FontWeight.W_600, color=C["text3"])
            self.ov_local_issue_detail = ft.Text("", size=11, color=C["text3"], max_lines=1,
                                                 overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_game = ft.Text("—", size=13.5, weight=ft.FontWeight.W_600, color=C["text"],
                                         max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_game_detail = ft.Text("", size=11.5, color=C["text3"], max_lines=1,
                                                overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_dlc = ft.Text("—", size=13.5, weight=ft.FontWeight.W_600, color=C["text"],
                                        max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_dlc_detail = ft.Text("", size=11.5, color=C["text3"], max_lines=1,
                                               overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_status = ft.Text("尚未扫描", size=13.5, weight=ft.FontWeight.W_600,
                                           color=C["text2"], max_lines=1,
                                           overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.ov_local_status_detail = ft.Text("点击「扫描本机 Mod」读取真实 Mod 环境。",
                                                  size=11.5, color=C["text3"], max_lines=2,
                                                  overflow=ft.TextOverflow.ELLIPSIS, selectable=True)

            def _local_metric(label, ref, sub=None):
                col = [
                    ft.Text(label, size=11.5, color=C["text3"]),
                    ref,
                ]
                if sub is not None:
                    col.append(sub if isinstance(sub, ft.Control)
                               else ft.Text(str(sub), size=11, color=C["text3"]))
                return ft.Container(
                    content=ft.Column(col, spacing=2, tight=True),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(11, 12),
                    col={"xs": 12, "sm": 6, "md": 3},
                )

            def _local_info_row(icon, label, value_ref, detail_ref=None):
                # 统一四列网格：图标 | 标签 | 状态值 | 说明；保证「扫描状态」与其它行严格对齐
                parts = [
                    ft.Container(content=ft.Icon(icon, size=16, color=C["text3"]),
                                 width=18, height=18,
                                 alignment=ft.alignment.center_left),
                    ft.Text(label, size=11.5, color=C["text3"], width=64,
                            no_wrap=True, max_lines=1,
                            overflow=ft.TextOverflow.ELLIPSIS),
                    ft.Container(content=value_ref, width=140),
                ]
                if detail_ref is not None:
                    parts.append(ft.Container(content=detail_ref, expand=True))
                return ft.Row(parts, spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)

            self.local_scan_progress = UIK.progress_bar()
            self.local_scan_progress.visible = False
            self.local_scan_text = ft.Text("", size=11.5, color=C["text3"], visible=False,
                                           max_lines=2, overflow=ft.TextOverflow.ELLIPSIS)
            self.local_scan_status_box = ft.Container(
                content=ft.Column([self.local_scan_progress, self.local_scan_text],
                                  spacing=5, tight=True,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                padding=ft.padding.only(left=246, top=2, right=0, bottom=0),
                visible=False,
            )

            self.btn_scan = UIK.secondary_button("扫描本机 Mod", ft.Icons.SEARCH,
                                                 lambda e: self._on_scan(), height=34)
            self.btn_compare = UIK.secondary_button("交换清单并对比", ft.Icons.COMPARE_ARROWS,
                                                    lambda e: self._on_compare(), height=34)
            self.btn_compare.visible = False
            self.btn_paths_toggle = UIK.ghost_button(
                "扫描位置设置 ▾", icon=ft.Icons.FOLDER_OPEN,
                on_click=lambda e: self._toggle_paths(), size=12, height=30)

            # 主操作按钮：与好友对齐 Mod
            self.btn_enter_sync = UIK.primary_button(
                "与好友对齐 Mod", ft.Icons.SYNC_ALT,
                lambda e: self._enter_sync(), height=42)

            self.local_anomaly_text = ft.Text("", size=12, color=C["orange"], expand=True,
                                              selectable=True)
            self.btn_auto_fix_duplicates = UIK.primary_button(
                "自动解决重复项", ft.Icons.AUTO_FIX_HIGH,
                lambda e: self._on_auto_fix_duplicates(), height=30)
            self.btn_auto_fix_duplicates.visible = False
            self.btn_local_anomalies = UIK.ghost_button(
                "查看异常详情 ▾", on_click=lambda e: self._toggle_local_anomalies(),
                size=12, height=28)
            self.local_anomaly_bar = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.REPORT_PROBLEM_OUTLINED, size=16, color=C["orange"]),
                    self.local_anomaly_text,
                    self.btn_auto_fix_duplicates,
                    self.btn_local_anomalies,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["orange_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(8, 10), visible=False,
            )
            self.local_anomaly_view = ft.Text("", size=11.5, color=C["text2"], selectable=True,
                                              font_family=FONT_MONO)
            self.local_anomaly_box = ft.Container(
                content=ft.Container(
                    content=ft.Column([self.local_anomaly_view], scroll=ft.ScrollMode.AUTO),
                    height=150, bgcolor=C["log_bg"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(8, 10)),
                visible=False,
            )
            self.local_paths_body = ft.Container(visible=False)
            self._paths_expanded = False

            # ================================================================
            # 一级页面：Mod 列表（默认折叠）
            # ================================================================
            self.local_list_title = ft.Text("Mod 列表", size=14, weight=ft.FontWeight.W_600,
                                            color=C["text"])
            self.local_list_count = ft.Text("", size=11.5, color=C["text3"])
            self.local_list_hint = ft.Text("展开查看本机已安装的 Mod", size=11.5, color=C["text3"])
            self.local_list_arrow = ft.Text("▾", size=15, color=C["text3"], width=16,
                                            text_align=ft.TextAlign.CENTER)
            self.local_list_head = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.INVENTORY_2_OUTLINED, size=16, color=C["text3"]),
                    self.local_list_title,
                    self.local_list_count,
                    self.local_list_hint,
                    ft.Container(expand=True),
                    self.local_list_arrow,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                on_click=lambda e: self._toggle_local_list(),
                padding=ft.padding.symmetric(2, 2), ink=True,
            )
            self.local_search = UIK.text_field(
                "", hint="搜索 Mod 名称或 PackageId", size=12.5,
                on_change=self._on_local_search_change)
            local_search_suffix = UIK.icon_button(
                ft.Icons.CLOSE, tooltip="清空搜索", size=15, width=28, height=28,
                color=C["text3"], on_click=lambda e: self._clear_local_search())
            self.local_search.suffix = local_search_suffix
            self.local_list_header = ft.Container(
                content=ft.Row([
                    ft.Text("Mod 名称", size=11, color=C["text3"], expand=3),
                    ft.Text("PackageId", size=11, color=C["text3"], expand=3),
                    ft.Text("版本", size=11, color=C["text3"], width=100),
                    ft.Text("启用状态", size=11, color=C["text3"], width=86,
                            text_align=ft.TextAlign.RIGHT),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.symmetric(6, 8),
                border=ft.border.only(bottom=ft.BorderSide(1, C["line"])),
            )
            self.local_list_empty = UIK.empty_state(
                ft.Icons.INVENTORY_2_OUTLINED, "尚未扫描本机 Mod",
                "点击上方「扫描本机 Mod」后，这里会显示真实的 Mod 列表。")
            self.local_list_rows = ft.Column([], spacing=0)
            self.local_list_scroll = ft.Container(
                content=ft.Column([self.local_list_rows], scroll=ft.ScrollMode.AUTO),
                height=320, visible=False,
            )
            self.local_list_body = ft.Container(
                content=ft.Column([
                    ft.Row([self.local_search], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    self.local_list_header,
                    self.local_list_empty,
                    self.local_list_scroll,
                ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )
            local_list_card = UIK.panel([self.local_list_head, self.local_list_body], pad=16, spacing=10)

            # ================================================================
            # 二级页面：与好友对齐 Mod · 公共控件
            # ================================================================
            self.btn_back_local = UIK.ghost_button(
                "返回 Mod 管理", icon=ft.Icons.ARROW_BACK,
                on_click=lambda e: self._go_local(), size=12.5, height=30)
            sync_title = ft.Text("与好友对齐 Mod", size=20, weight=ft.FontWeight.BOLD,
                                  color=C["text"])
            sync_subtitle = ft.Text(
                "先创建或加入对齐房间连接双方，再选择同步目标并确认方案；确认前不会修改任何文件。",
                size=12.5, color=C["text3"])
            sync_header = ft.Column([
                ft.Row([self.btn_back_local, ft.Container(expand=True)], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Column([sync_title, sync_subtitle], spacing=3, tight=True,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            ], spacing=8, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

            # 步骤条：保留向导能力，但用普通用户能理解的表达
            self._step_defs = [
                (1, "选择方式", "创建或加入对齐房间"),
                (2, "连接双方", "等待好友 / 加入房主"),
                (3, "确认方案", "选择目标并核对"),
                (4, "正在同步", "真实传输进度"),
                (5, "验证结果", "重扫并核对一致性"),
            ]
            self.step_nodes = {}
            step_items = []
            for num, title, sub in self._step_defs:
                circle_text = ft.Text(str(num), size=11, color=C["text3"],
                                      weight=ft.FontWeight.W_600,
                                      text_align=ft.TextAlign.CENTER)
                circle = ft.Container(
                    content=circle_text, width=24, height=24, border_radius=12,
                    bgcolor=C["inner"], border=ft.border.all(1, C["line"]),
                    alignment=ft.alignment.center,
                )
                label = ft.Text(title, size=12.5, weight=ft.FontWeight.W_500, color=C["text2"])
                sub_text = ft.Text(sub, size=10.5, color=C["text3"], max_lines=1,
                                   overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
                node = ft.Container(
                    content=ft.Row([
                        circle,
                        ft.Column([label, sub_text], spacing=0, tight=True, expand=True),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    padding=ft.padding.symmetric(8, 9),
                    border_radius=UIK.RADIUS["control"], expand=True,
                    bgcolor="#00000000",
                )
                self.step_nodes[num] = {"node": node, "circle": circle, "circle_text": circle_text,
                                        "label": label, "sub": sub_text, "title": title}
                step_items.append(node)
            self.step_bar = ft.Container(
                content=ft.Row(step_items, spacing=6,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["panel"], border=ft.border.all(1, C["line"]),
                border_radius=UIK.RADIUS["panel"], padding=5,
            )

            self.next_step_text = ft.Text(
                "下一步：选择创建对齐房间或加入对齐房间。", size=12.5,
                weight=ft.FontWeight.W_600, color=C["text"], expand=True)
            self.next_step_box = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.FLAG_OUTLINED, size=16, color=C["primary"]),
                    self.next_step_text,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["primary_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(9, 12),
            )

            self.status_text = ft.Text("空闲", size=12.5, color=C["text2"], weight=ft.FontWeight.W_500)
            self.status_dot = UIK.status_dot(C["text3"], size=8)
            self.btn_stop = UIK.secondary_button("停止", ft.Icons.STOP, lambda e: self._on_stop(),
                                                 disabled=True, height=32)
            self.sync_cur_text = ft.Text("尚未开始同步", size=12, color=C["text2"],
                                         weight=ft.FontWeight.W_500, expand=True,
                                         max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
                                         no_wrap=True)
            sync_status_bar = ft.Container(
                content=ft.Row([
                    self.status_dot, self.status_text,
                    ft.Container(width=1, height=14, bgcolor=C["line"]),
                    self.sync_cur_text, self.btn_stop,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(7, 11),
            )

            self.wait_hint = ft.Text("", size=12, color=C["primary"], expand=True,
                                     selectable=True)
            self.wait_box = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.WIFI_TETHERING, size=15, color=C["primary"]),
                    self.wait_hint,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["primary_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(9, 12), visible=False,
            )

            # 阶段任务详情（扫描 / 连接 / 等待确认时的真实进度；位于二级页面）
            self.progress = UIK.progress_bar()
            self.progress.visible = False
            self.progress_text = ft.Text("", size=11.5, color=C["text3"], visible=False)
            self.stage_rows = {}
            stage_items = []
            for idx, (skey, stitle) in enumerate(STAGE_DEFS, 1):
                dot = UIK.status_dot(C["text3"], size=8)
                t_idx = ft.Text("{}".format(idx), size=11, color=C["text3"],
                                font_family=FONT_MONO, width=14)
                t_title = ft.Text(stitle, size=12.5, color=C["text2"])
                t_detail = ft.Text("", size=11.5, color=C["text3"], expand=True,
                                   max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True,
                                   text_align=ft.TextAlign.RIGHT)
                t_state = ft.Text("等待中", size=11.5, color=C["text3"], width=46,
                                  text_align=ft.TextAlign.RIGHT)
                stage_items.append(ft.Row([t_idx, dot, t_title, t_detail, t_state], spacing=8,
                                          vertical_alignment=ft.CrossAxisAlignment.CENTER))
                self.stage_rows[skey] = {"dot": dot, "title": t_title,
                                         "detail": t_detail, "state": t_state}
            self.stage_detail_title = ft.Text(
                "还没有开始。选择连接方式后，这里会显示真实执行进度。",
                size=12.5, color=C["text2"], weight=ft.FontWeight.W_500)
            self.stage_detail_info = ft.Text("", size=12, color=C["text2"], selectable=True)
            self.stage_detail_action = ft.Text("", size=11.5, color=C["text3"], selectable=True)
            self.stage_detail_box = ft.Container(
                content=ft.Column([self.stage_detail_title, self.stage_detail_info,
                                   self.stage_detail_action, self.progress, self.progress_text],
                                  spacing=4, tight=True,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(9, 12), visible=False,
            )
            self.stage_section = UIK.section(
                ft.Icons.TASK_ALT, "执行进度",
                hint="按真实任务状态逐步更新；只有最终重新扫描验证通过才显示对齐成功")
            self.stage_list = ft.Column(stage_items, spacing=4,
                                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

            # ================================================================
            # 二级页面 · 子视图 1：选择连接方式
            # ================================================================
            collab_refs = {}

            def _collab_card(key, title, desc, detail, icon):
                icon_ctl = ft.Icon(icon, size=20, color=C["text2"])
                icon_box = ft.Container(
                    content=icon_ctl, width=40, height=40,
                    border_radius=UIK.RADIUS["control"],
                    bgcolor=C["inner"], alignment=ft.alignment.center)
                title_ctl = ft.Text(title, size=15, weight=ft.FontWeight.W_600,
                                    color=C["text"])
                chevron = ft.Icon(ft.Icons.CHEVRON_RIGHT, size=18, color=C["text3"])

                def _hover(e, key=key):
                    try:
                        ctl = e.control
                        on = str(e.data).strip().lower() in ("true", "1", "yes")
                        selected = self._collab_selected == key
                        if selected:
                            ctl.bgcolor = C["primary_soft"]
                            ctl.border = ft.border.all(1, C["primary"])
                        elif on:
                            ctl.bgcolor = C["hover_fill"]
                            ctl.border = ft.border.all(1, C["line_strong"])
                        else:
                            ctl.bgcolor = C["panel"]
                            ctl.border = ft.border.all(1, C["line"])
                        ctl.update()
                    except Exception:
                        pass

                card = ft.Container(
                    content=ft.Row([
                        icon_box,
                        ft.Column([
                            title_ctl,
                            ft.Text(desc, size=12.5, color=C["text2"], max_lines=2,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                            ft.Text(detail, size=11.5, color=C["text3"], max_lines=2,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                        ], spacing=3, tight=True, expand=True),
                        chevron,
                    ], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    bgcolor=C["panel"],
                    border=ft.border.all(1, C["line"]),
                    border_radius=UIK.RADIUS["panel"],
                    padding=ft.padding.symmetric(14, 14), expand=True, ink=True,
                    on_click=lambda e, k=key: self._enter_role(k), on_hover=_hover,
                )
                card.data = ""
                collab_refs[key] = {"card": card, "icon_box": icon_box,
                                    "icon": icon_ctl, "title": title_ctl,
                                    "chevron": chevron}
                return card

            self._collab_refs = collab_refs
            self._collab_cards = {
                "host": _collab_card(
                    "host", "创建对齐房间", "我是房主，创建对齐房间等待好友加入。",
                    "需要把配对码、本机 UID 和游戏端口发给好友。",
                    ft.Icons.HOME_OUTLINED),
                "guest": _collab_card(
                    "guest", "加入对齐房间", "好友已经创建对齐房间，我要加入好友的对齐房间。",
                    "向好友获取配对码、房主 UID 和房主游戏端口。",
                    ft.Icons.LOGIN),
            }
            self.collab_entry_view = ft.Container(
                content=ft.Column([
                    ft.Text("选择连接方式", size=14, weight=ft.FontWeight.W_600, color=C["text"]),
                    ft.Text("两种方式只是决定谁先创建对齐房间；连接成功后都会进入同一个同步准备页面。",
                            size=12, color=C["text3"]),
                    ft.Row([self._collab_cards["host"], self._collab_cards["guest"]],
                           spacing=12, vertical_alignment=ft.CrossAxisAlignment.START),
                ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )

            # ================================================================
            # 二级页面 · 子视图 2/3：创建对齐房间 / 加入对齐房间
            # ================================================================
            # ---- 房主 ----
            self.tab_host = self._pill("我是房主", ft.Icons.WIFI_TETHERING, "host")
            self.tab_guest = self._pill("我要加入", ft.Icons.LOGIN, "guest")
            self.role_row = UIK.segment_group([self.tab_host, self.tab_guest])

            self.port_text = UIK.text_field(
                s.get("port", 25666), size=14, mono=True, numeric=True, max_digits=5,
                on_change=self._on_host_port_change)
            pair_suffix = ft.Row([
                UIK.icon_button(ft.Icons.CONTENT_COPY, tooltip="复制配对码", size=16, width=28,
                                height=28, color=C["text2"],
                                on_click=lambda e: self._copy(self.pair)),
                UIK.icon_button(ft.Icons.REFRESH, tooltip="换一个配对码", size=16, width=28,
                                height=28, color=C["text2"],
                                on_click=lambda e: self._regen_pair()),
            ], spacing=0, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            self.pair_text = UIK.hero_field(self.pair, size=17, mono=True, height=UIK.H_INPUT,
                                            suffix=pair_suffix)
            self.uid_text = UIK.text_field(self.uid, read_only=True, muted=False, size=14,
                                           mono=True, suffix=copy_suffix(lambda: self.uid, "复制 UID"))
            self.host_port_hint = ft.Text("", size=11.5, color=C["text3"], expand=True,
                                          selectable=True)
            self.btn_copy_room_info = UIK.secondary_button(
                "复制对齐房间信息", ft.Icons.CONTENT_COPY, lambda e: self._copy_room_info(), height=32)
            self.host_panel = ft.Column([
                ft.Row([
                    ft.Container(width=190, content=UIK.field_box("游戏端口（1-65535）", self.port_text)),
                    UIK.field_box("配对码（发给好友，双方必须一致）", self.pair_text, expand=True),
                    UIK.field_box("本机 UID（发给好友）", self.uid_text, expand=True),
                ], spacing=14, vertical_alignment=ft.CrossAxisAlignment.START),
                ft.Row([self.host_port_hint, self.btn_copy_room_info], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Text("好友需要填写：配对码、本机 UID、游戏端口；好友的本机端口会自动默认成相同数值。",
                        size=11.5, color=C["text3"], selectable=True),
            ], spacing=8, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, visible=False)

            self.btn_host_connect = UIK.primary_button(
                "创建对齐房间并等待好友", ft.Icons.WIFI_TETHERING,
                lambda e: self._on_compare(), height=38)
            self.btn_host_back = UIK.secondary_button(
                "返回重新选择", ft.Icons.ARROW_BACK,
                lambda e: self._back_to_collab_entry(), height=34)
            self.host_connect_view = UIK.panel([
                ft.Row([
                    ft.Container(content=ft.Icon(ft.Icons.HOME_OUTLINED, size=18, color=C["primary"]),
                                 width=34, height=34, border_radius=UIK.RADIUS["control"],
                                 bgcolor=C["primary_soft"], alignment=ft.alignment.center),
                    ft.Column([
                        ft.Text("创建对齐房间（我是房主）", size=14,
                                weight=ft.FontWeight.W_600, color=C["text"]),
                        ft.Text("填写游戏端口后创建对齐房间，等待好友加入并交换 Mod 清单。",
                                size=11.5, color=C["text3"]),
                    ], spacing=2, tight=True, expand=True),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.host_panel,
                ft.Row([self.btn_host_connect, self.btn_host_back], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], pad=16, spacing=10)
            self.host_connect_view.visible = False

            # ---- 好友（加入对齐房间） ----
            self.guest_pair = UIK.text_field("", hint="与房主一致", size=15, mono=True,
                                             weight=ft.FontWeight.W_600,
                                             on_change=self._on_guest_pair_change)
            self.guest_uid = UIK.text_field(s.get("guest_uid", ""), size=14, mono=True,
                                            hint="房主发给你的 UID",
                                            on_change=self._on_guest_uid_change)
            _gp_default = str(s.get("guest_port") or 25666)
            if self._guest_local_manual and str(s.get("guest_local") or "").strip():
                _gl_default = str(s.get("guest_local")).strip()
            else:
                _gl_default = _gp_default
            self.guest_port = UIK.text_field(
                _gp_default, size=14, mono=True, numeric=True, max_digits=5,
                on_change=self._on_guest_port_change)
            self.guest_local = UIK.text_field(
                _gl_default, size=14, mono=True, numeric=True, max_digits=5,
                on_change=self._on_guest_local_change)
            self.guest_port_hint = ft.Text("", size=11.5, color=C["text3"], expand=True,
                                           selectable=True)
            self.guest_local_hint = ft.Text("", size=11.5, color=C["text3"], expand=True,
                                            selectable=True)
            self.btn_guest_free_port = UIK.secondary_button(
                "换一个空闲端口", ft.Icons.AUTORENEW,
                lambda e: self._use_free_local_port(), height=30)
            self.btn_guest_local_auto = UIK.ghost_button(
                "使用房主端口", icon=ft.Icons.SYNC,
                on_click=lambda e: self._use_host_port_for_local(), size=12, height=28)
            self.btn_paste_room_info = UIK.primary_button(
                "一键粘贴房间信息", ft.Icons.CONTENT_PASTE,
                lambda e: self._start_paste_room_info(), height=34)
            self.guest_paste_msg = ft.Text("", size=11.5, color=C["text3"],
                                           selectable=True, visible=False)
            self.guest_panel = ft.Column([
                ft.Row([
                    self.btn_paste_room_info,
                    ft.Text("复制房主发来的完整房间信息后点击，自动填入配对码、房主 UID 和端口；已手动修改的字段会保留。",
                            size=11.5, color=C["text3"], expand=True, selectable=True),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.guest_paste_msg,
                ft.Row([
                    ft.Container(width=190, content=UIK.field_box("配对码（与房主一致）", self.guest_pair)),
                    UIK.field_box("房主 UID", self.guest_uid, expand=True),
                ], spacing=14, vertical_alignment=ft.CrossAxisAlignment.START),
                ft.Row([
                    ft.Container(width=190, content=UIK.field_box("房主游戏端口", self.guest_port)),
                    ft.Container(width=230, content=UIK.field_box("本机端口（默认同房主端口）", self.guest_local)),
                ], spacing=14, vertical_alignment=ft.CrossAxisAlignment.START),
                ft.Row([self.guest_port_hint], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([self.guest_local_hint, self.btn_guest_free_port, self.btn_guest_local_auto],
                       spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Text("本机端口会自动填成房主游戏端口相同数值；手动修改后不会被自动覆盖。",
                        size=11.5, color=C["text3"], selectable=True),
            ], spacing=8, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, visible=False)
            self.btn_guest_connect = UIK.primary_button(
                "加入对齐房间并连接房主", ft.Icons.LOGIN,
                lambda e: self._on_compare(), height=38)
            self.btn_guest_back = UIK.secondary_button(
                "返回重新选择", ft.Icons.ARROW_BACK,
                lambda e: self._back_to_collab_entry(), height=34)
            self.guest_connect_view = UIK.panel([
                ft.Row([
                    ft.Container(content=ft.Icon(ft.Icons.LOGIN, size=18, color=C["primary"]),
                                 width=34, height=34, border_radius=UIK.RADIUS["control"],
                                 bgcolor=C["primary_soft"], alignment=ft.alignment.center),
                    ft.Column([
                        ft.Text("加入对齐房间（我是好友）", size=14,
                                weight=ft.FontWeight.W_600, color=C["text"]),
                        ft.Text("填写房主发给你的对齐房间信息；本机端口会自动使用房主游戏端口。",
                                size=11.5, color=C["text3"]),
                    ], spacing=2, tight=True, expand=True),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.guest_panel,
                ft.Row([self.btn_guest_connect, self.btn_guest_back], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], pad=16, spacing=10)
            self.guest_connect_view.visible = False

            # ================================================================
            # 同步准备：双方已连接 + 选择同步目标 + 开始同步
            # ================================================================
            self.prepare_icon_holder = ft.Container(
                content=ft.Icon(ft.Icons.CHECK_CIRCLE_OUTLINE, size=20, color=C["green"]),
                width=38, height=38, border_radius=UIK.RADIUS["control"],
                bgcolor=C["green_soft"], alignment=ft.alignment.center,
            )
            self.prepare_title = ft.Text("已连接 · 双方 Mod 清单已交换", size=14,
                                         weight=ft.FontWeight.W_600, color=C["text"])
            self.prepare_detail = ft.Text("", size=12, color=C["text2"], expand=True,
                                          selectable=True)
            prepare_banner = ft.Container(
                content=ft.Row([
                    self.prepare_icon_holder,
                    ft.Column([self.prepare_title, self.prepare_detail], spacing=2, tight=True,
                              expand=True),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["green_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12),
            )

            # 双方环境概览（只用于同步准备页面）
            self.ov_mine_title = ft.Text("本机环境", size=12, weight=ft.FontWeight.W_600,
                                         color=C["text2"])
            self.ov_peer_title = ft.Text("好友环境", size=12, weight=ft.FontWeight.W_600,
                                         color=C["text2"])
            self.ov_peer_installed = ft.Text("—", size=18, weight=ft.FontWeight.W_600,
                                             color=C["text"])
            self.ov_peer_active = ft.Text("—", size=18, weight=ft.FontWeight.W_600,
                                          color=C["text"])
            self.ov_mine_conn = ft.Text("本机：就绪", size=11.5, color=C["text3"])
            self.ov_peer_conn = ft.Text("好友：未连接", size=11.5, color=C["text3"])
            self.ov_peer_scan = ft.Text("扫描：好友未连接/未交换", size=11.5, color=C["text3"])
            self.ov_mine_scan = ft.Text("扫描：未扫描", size=11.5, color=C["text3"])
            self.ov_exchange = ft.Text("清单交换：未交换", size=11.5, color=C["text3"])
            self.ov_direction = ft.Text("同步目标：尚未选择", size=11.5, color=C["orange"])
            self.prep_mine_counts = ft.Text("—", size=18, weight=ft.FontWeight.W_600,
                                            color=C["text"])

            def _ov_col(title, controls=None, content=None):
                if content is not None:
                    inner = content
                else:
                    inner = ft.Column([title] + list(controls or []), spacing=5, tight=True,
                                      horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
                return ft.Container(
                    content=inner, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(10, 12), expand=True,
                )

            ov_mine_prepare = _ov_col(None, content=ft.Column([
                self.ov_mine_title,
                ft.Row([ft.Column([ft.Text("已安装 / 已启用", size=10.5, color=C["text3"]),
                                   self.prep_mine_counts], spacing=0, tight=True)],
                       spacing=10, vertical_alignment=ft.CrossAxisAlignment.START),
                self.ov_mine_conn,
                self.ov_mine_scan,
            ], spacing=4, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
            ov_peer_prepare = _ov_col(None, content=ft.Column([
                self.ov_peer_title,
                ft.Row([
                    ft.Column([ft.Text("已安装", size=10.5, color=C["text3"]),
                               self.ov_peer_installed], spacing=0, tight=True),
                    ft.Column([ft.Text("已启用", size=10.5, color=C["text3"]),
                               self.ov_peer_active], spacing=0, tight=True),
                ], spacing=28, vertical_alignment=ft.CrossAxisAlignment.START),
                self.ov_peer_conn,
                self.ov_peer_scan,
            ], spacing=4, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
            ov_state_prepare = _ov_col(None, content=ft.Column([
                ft.Text("同步状态", size=12, weight=ft.FontWeight.W_600, color=C["text2"]),
                self.ov_exchange,
                self.ov_direction,
            ], spacing=5, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
            self.overview_card = UIK.panel([
                UIK.section(ft.Icons.DASHBOARD_OUTLINED, "双方环境",
                            hint="数量来自真实扫描与已交换清单"),
                ft.Row([ov_mine_prepare, ov_peer_prepare, ov_state_prepare], spacing=10,
                       vertical_alignment=ft.CrossAxisAlignment.START),
            ], pad=14, spacing=8)

            # 目标选择卡片：用普通用户能理解的语言表达 V4.2 对齐方向
            self.sync_align_order = UIK.checkbox("同步后统一加载顺序", True,
                                                 on_change=self._on_sync_align_change)
            self.sync_align_order.visible = False
            self._sync_policy_tabs = {}

            def _dir_card(key, title, tagline, points, icon):
                mark = ft.Text("○", size=19, color=C["text3"], width=20,
                               text_align=ft.TextAlign.CENTER)
                lines = [ft.Text(p, size=11.5, color=C["text2"], max_lines=1,
                                 overflow=ft.TextOverflow.ELLIPSIS) for p in points]
                card = ft.Container(
                    content=ft.Row([
                        mark,
                        ft.Container(
                            content=ft.Icon(icon, size=18, color=C["text2"]),
                            width=34, height=34, border_radius=UIK.RADIUS["control"],
                            bgcolor=C["inner"], alignment=ft.alignment.center,
                        ),
                        ft.Column([
                            ft.Text(title, size=14, weight=ft.FontWeight.W_600, color=C["text"]),
                            ft.Text(tagline, size=11.5, color=C["text3"], max_lines=1,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                            ft.Column(lines, spacing=2, tight=True),
                        ], spacing=3, tight=True, expand=True),
                    ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.START),
                    on_click=lambda e, k=key: self._set_direction(k),
                    bgcolor=C["inner"], border=ft.border.all(1, C["line"]),
                    border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(12, 12), expand=True, ink=True,
                )
                self._direction_cards[key] = card
                self._direction_marks[key] = mark
                return card

            dir_host = _dir_card(
                "host", "以房主的 Mod 环境为准",
                "房主是标准环境，好友的 Mod 按房主调整",
                ["最终目标：房主环境", "需要调整：好友", "好友独有 Mod：仅停用并保留文件"],
                ft.Icons.PERSON_OUTLINE,
            )
            dir_guest = _dir_card(
                "guest", "以好友的 Mod 环境为准",
                "好友是标准环境，房主的 Mod 按好友调整",
                ["最终目标：好友环境", "需要调整：房主", "房主独有 Mod：仅停用并保留文件"],
                ft.Icons.GROUPS_OUTLINED,
            )
            self.direction_hint = ft.Text(
                "请选择以谁的 Mod 环境为准；未选择时不会开始同步。",
                size=11.5, color=C["orange"], selectable=True)
            self.direction_section = ft.Column([
                ft.Row([dir_host, dir_guest], spacing=10,
                       vertical_alignment=ft.CrossAxisAlignment.START),
                self.direction_hint,
            ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            self.direction_body = ft.Container(content=self.direction_section,
                                               visible=not bool(self.sync_policy))

            self.dir_summary_text = ft.Text("尚未选择同步目标", size=12.5, color=C["text"],
                                            weight=ft.FontWeight.W_500, expand=True)
            self.btn_change_dir = UIK.ghost_button("更改", icon=ft.Icons.EDIT_OUTLINED,
                                                   on_click=lambda e: self._toggle_direction_edit(),
                                                   size=12, height=28)
            self.dir_summary = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.FLAG_OUTLINED, size=16, color=C["primary"]),
                    self.dir_summary_text,
                    self.btn_change_dir,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(9, 12),
                visible=bool(self.sync_policy) and not self._dir_expanded,
            )
            self.stage1_panel = UIK.panel([
                self._wizard_header("3", "选择同步目标",
                                    "决定最终以谁的 Mod 环境为标准",
                                    trailing=ft.Text("开始同步前必须先选择", size=11.5,
                                                     color=C["text3"])),
                self.direction_body,
                self.dir_summary,
            ], pad=16, spacing=10)

            self.btn_sync = UIK.primary_button("开始同步", ft.Icons.AUTO_FIX_HIGH,
                                               lambda e: self._on_sync(), height=40)
            self.prepare_note = ft.Text(
                "点击「开始同步」后会连接双方并生成同步方案；方案需要双方确认后才传输和写入文件。",
                size=11.5, color=C["text3"], expand=True, selectable=True)
            self.prepare_view = ft.Container(
                content=ft.Column([
                    prepare_banner,
                    self.overview_card,
                    self.stage1_panel,
                    ft.Row([self.btn_sync, self.prepare_note], spacing=12,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )

            # ================================================================
            # 同步确认：方案汇总 + 具体项目表格 + 折叠详情 + 双方确认
            # ================================================================
            self.plan_target_text = ft.Text(
                "尚未生成同步方案。点击「开始同步」后会显示目标方、来源、接收方与版本变化。",
                size=12, color=C["text2"], selectable=True)
            self.plan_metric_values = {}

            def _plan_metric(key, label, color_key):
                val = ft.Text("—", size=20, weight=ft.FontWeight.W_600, color=C[color_key])
                sub = ft.Text("", size=10.5, color=C["text3"], max_lines=1,
                              overflow=ft.TextOverflow.ELLIPSIS)
                tile = ft.Container(
                    content=ft.Column([
                        ft.Text(label, size=11.5, color=C["text3"]),
                        val, sub,
                    ], spacing=0, tight=True),
                    width=112, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(9, 10),
                )
                self.plan_metric_values[key] = {"value": val, "label": label,
                                                "sub": sub, "tile": tile, "color": color_key}
                return tile

            plan_metrics = ft.Row([
                _plan_metric("receive", "需要接收", "primary"),
                _plan_metric("update", "需要更新", "orange"),
                _plan_metric("replace", "需要替换", "orange"),
                _plan_metric("disable", "需要停用", "text2"),
                _plan_metric("conflicts", "冲突", "red"),
                _plan_metric("unresolved", "无法自动处理", "red"),
            ], spacing=8, run_spacing=8, wrap=True)

            self.plan_table_header = ft.Container(visible=True)
            self.plan_table_scroll = ft.Column([], spacing=0)
            self.plan_empty_hint = ft.Text(
                "生成同步方案后，这里会列出每一项操作：来源、接收方、版本变化和处理方式。",
                size=12, color=C["text3"])
            self.plan_table_box = ft.Container(
                content=ft.Column([
                    self.plan_table_header,
                    self.plan_empty_hint,
                    ft.Container(
                        content=ft.Column([self.plan_table_scroll], spacing=0,
                                          scroll=ft.ScrollMode.AUTO),
                        height=196),
                ], spacing=0, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(8, 8), visible=False,
            )
            self.sync_plan_title = ft.Text("尚未生成同步计划", size=12.5, color=C["text2"],
                                           weight=ft.FontWeight.W_500)
            self.sync_plan_view = ft.Text(
                "选择同步目标并开始同步后，这里会显示完整计划文本；计划需要双方确认后才执行。",
                size=11.5, color=C["text3"], selectable=True, font_family=FONT_MONO)
            self.sync_plan_box = ft.Container(
                content=ft.Column([self.sync_plan_view], scroll=ft.ScrollMode.AUTO),
                height=180, bgcolor=C["log_bg"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(8, 10), visible=False,
            )
            self.btn_plan_details = UIK.ghost_button(
                "查看详细计划文本 ▾", on_click=lambda e: self._toggle_plan_details(),
                size=12, height=28, disabled=True)

            self.btn_confirm_sync = UIK.primary_button(
                "确认并开始同步", ft.Icons.CHECK_CIRCLE_OUTLINE,
                lambda e: self._on_sync_confirm(), disabled=True, height=38)
            self.btn_cancel_plan = UIK.secondary_button("取消等待", ft.Icons.STOP,
                                                        lambda e: self._on_stop(),
                                                        disabled=True, height=38)

            self.stage3_panel = UIK.panel([
                self._wizard_header("3", "确认同步方案",
                                    "核对目标、来源、接收方、版本变化与冲突处理",
                                    trailing=ft.Text("双方确认后才写入", size=11.5, color=C["text3"])),
                self.plan_target_text,
                plan_metrics,
                self.plan_table_box,
                ft.Row([self.sync_plan_title, ft.Container(expand=True), self.btn_plan_details],
                       spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.sync_plan_box,
                UIK.divider(),
                ft.Row([self.btn_confirm_sync, self.btn_cancel_plan], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Text("「确认并开始同步」需要双方都点击后才会执行；任一方取消都不会写入未完成的文件。",
                        size=11.5, color=C["text3"]),
            ], pad=16, spacing=10)
            self.confirm_view = self.stage3_panel

            # ================================================================
            # 同步过程：真实进度、速度、剩余时间、取消、折叠技术详情
            # ================================================================
            self.sync_progress = UIK.progress_bar()
            self.sync_overall_text = ft.Text("总体进度 0%", size=13, color=C["text"],
                                             weight=ft.FontWeight.W_600)
            self.sync_current_mod = ft.Text("等待开始同步…", size=13.5, color=C["text"],
                                            weight=ft.FontWeight.W_600)
            self.sync_current_dir = ft.Text("", size=11.5, color=C["text3"])
            self.sync_file_progress = UIK.progress_bar()
            self.sync_file_text = ft.Text("", size=11.5, color=C["text3"], selectable=True,
                                          max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True)
            self.sync_speed_now = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_speed_avg = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_eta_text = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_bytes_text = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_remaining_text = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_remaining_files = ft.Text("—", size=17, weight=ft.FontWeight.W_600, color=C["text"])
            self.sync_ops_text = ft.Text("已完成 0 · 失败 0 · 待处理 0", size=12, color=C["text2"],
                                         weight=ft.FontWeight.W_500)
            self.sync_stat_text = ft.Text("", size=11.5, color=C["text3"], selectable=True)

            def _sync_metric(label, ref, sub=None, width=226):
                col = [ft.Text(label, size=11.5, color=C["text3"]), ref]
                if sub is not None:
                    col.append(sub)
                return ft.Container(
                    content=ft.Column(col, spacing=1, tight=True),
                    width=width, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(9, 11),
                )

            sync_metrics = ft.Row([
                _sync_metric("实时速度", self.sync_speed_now),
                _sync_metric("平均速度", self.sync_speed_avg),
                _sync_metric("预计剩余时间", self.sync_eta_text),
                _sync_metric("已传输 / 总数据量", self.sync_bytes_text),
                _sync_metric("剩余数据量", self.sync_remaining_text),
                _sync_metric("剩余文件数量", self.sync_remaining_files),
            ], spacing=8, run_spacing=8, wrap=True)

            self.btn_sync_debug = UIK.ghost_button(
                "技术详情 ▾", on_click=lambda e: self._toggle_sync_debug(), size=12, height=28)
            self.sync_debug_box = ft.Container(
                content=ft.Column([
                    ft.Text("传输统计（调试信息，供排查问题使用）", size=11.5, color=C["text2"]),
                    self.sync_stat_text,
                ], spacing=4, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["log_bg"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(8, 10), visible=False,
            )
            self.sync_error_text = ft.Text("", size=12, color=C["red"], selectable=True)
            self.btn_retry_after_error = UIK.primary_button("重试同步", ft.Icons.REFRESH,
                                                           lambda e: self._on_sync(), height=32)
            self.btn_back_after_error = UIK.secondary_button("返回调整方案", ft.Icons.ARROW_BACK,
                                                            lambda e: self._back_to_plan(), height=32)
            self.sync_error_box = ft.Container(
                content=ft.Column([
                    ft.Row([ft.Icon(ft.Icons.ERROR_OUTLINE, size=16, color=C["red"]),
                            self.sync_error_text], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.START),
                    ft.Row([self.btn_retry_after_error, self.btn_back_after_error], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["red_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12), visible=False,
            )
            self.btn_cancel_sync = UIK.secondary_button("取消同步", ft.Icons.STOP,
                                                        lambda e: self._on_stop(),
                                                        disabled=True, height=36)

            self.stage4_panel = UIK.panel([
                self._wizard_header("4", "正在同步",
                                    "进度、速度与剩余时间全部来自真实传输任务"),
                ft.Row([self.sync_overall_text,
                        ft.Text("处理完成后会自动重新扫描验证", size=11.5, color=C["text3"])],
                       spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.sync_progress,
                ft.Container(
                    content=ft.Column([
                        self.sync_current_mod,
                        self.sync_current_dir,
                        self.sync_file_text,
                        self.sync_file_progress,
                    ], spacing=5, tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(10, 12),
                ),
                sync_metrics,
                ft.Row([self.sync_ops_text, ft.Container(expand=True),
                        self.btn_sync_debug, self.btn_cancel_sync],
                       spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self.sync_debug_box,
                self.sync_error_box,
            ], pad=16, spacing=10)
            self.progress_view = self.stage4_panel

            # ================================================================
            # 同步结果：成功/失败/跳过统计 + 失败名称与原因 + 最终验证
            # ================================================================
            self.verify_status_text = ft.Text("等待验证结果", size=15, color=C["text"],
                                              weight=ft.FontWeight.W_600)
            self.verify_detail_text = ft.Text(
                "同步完成后会重新扫描双方 Mod 并核对最终清单；只有最终验证通过才显示对齐成功。",
                size=12, color=C["text2"], expand=True)
            self.verify_config_text = ft.Text("", size=11.5, color=C["text2"],
                                               selectable=True, expand=True)
            self.verify_icon_holder = ft.Container(
                content=ft.Icon(ft.Icons.VERIFIED_OUTLINED, size=20, color=C["text3"]),
                width=38, height=38, border_radius=UIK.RADIUS["control"],
                bgcolor=C["inner"], alignment=ft.alignment.center,
            )
            self.verify_banner = ft.Container(
                content=ft.Row([self.verify_icon_holder,
                                ft.Column([self.verify_status_text, self.verify_detail_text,
                                           self.verify_config_text],
                                          spacing=2, tight=True, expand=True)],
                               spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(11, 12),
            )
            self.verify_dlc_title = ft.Text("官方 DLC 信息（仅提示，不影响 Mod 对齐）",
                                             size=12, weight=ft.FontWeight.W_600,
                                             color=C["primary"])
            self.verify_dlc_detail = ft.Text("", size=11.5, color=C["text2"],
                                              selectable=True, expand=True)
            self.verify_dlc_box = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=17, color=C["primary"]),
                    ft.Column([self.verify_dlc_title, self.verify_dlc_detail],
                              spacing=2, tight=True, expand=True),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START),
                bgcolor=C["primary_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12), visible=False,
            )
            self.verify_auto_title = ft.Text("自动处理提示（仅提示，不影响对齐结果）",
                                             size=12, weight=ft.FontWeight.W_600,
                                             color=C["primary"])
            self.verify_auto_detail = ft.Text("", size=11.5, color=C["text2"],
                                              selectable=True, expand=True)
            self.verify_auto_box = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.AUTO_FIX_HIGH_OUTLINED, size=17, color=C["primary"]),
                    ft.Column([self.verify_auto_title, self.verify_auto_detail],
                              spacing=2, tight=True, expand=True),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START),
                bgcolor=C["primary_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12), visible=False,
            )

            # 同步结果统计
            self.result_success_text = ft.Text("—", size=22, weight=ft.FontWeight.W_600,
                                               color=C["text"])
            self.result_failed_text = ft.Text("—", size=22, weight=ft.FontWeight.W_600,
                                              color=C["text"])
            self.result_skipped_text = ft.Text("—", size=22, weight=ft.FontWeight.W_600,
                                               color=C["text"])
            self.result_extra_text = ft.Text("—", size=22, weight=ft.FontWeight.W_600,
                                             color=C["text"])
            self.result_duplicate_auto_text = ft.Text("—", size=22, weight=ft.FontWeight.W_600,
                                                      color=C["text"])

            def _result_stat(label, ref, hint=""):
                parts = [ft.Text(label, size=11.5, color=C["text3"]), ref]
                if hint:
                    parts.append(ft.Text(hint, size=10.5, color=C["text3"], max_lines=1,
                                         overflow=ft.TextOverflow.ELLIPSIS))
                return ft.Container(
                    content=ft.Column(parts, spacing=1, tight=True),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(10, 12), width=150,
                )

            result_stats = ft.Row([
                _result_stat("成功安装", self.result_success_text, "已成功安装 / 更新的 Mod"),
                _result_stat("失败 / 配置失败", self.result_failed_text, "传输、校验或配置失败"),
                _result_stat("跳过 / 未处理", self.result_skipped_text, "冲突、依赖缺失或无法自动处理"),
                _result_stat("已停用（保留文件）", self.result_extra_text, "额外 Mod"),
                _result_stat("重复自动清除", self.result_duplicate_auto_text, "同 ID 多余副本已备份并移出"),
            ], spacing=8, run_spacing=8, wrap=True)

            self.result_extra_detail = ft.Text("", size=11.5, color=C["text3"],
                                               selectable=True, visible=False)
            self.result_failed_title = ft.Text("失败的 Mod", size=12.5,
                                               weight=ft.FontWeight.W_600, color=C["red"])
            self.result_failed_list = ft.Column([], spacing=5,
                                                horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            self.result_failed_box = ft.Container(
                content=ft.Column([self.result_failed_title, self.result_failed_list],
                                  spacing=6, tight=True,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["red_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12), visible=False,
            )
            self.result_skipped_title = ft.Text("未处理 / 跳过的项目", size=12.5,
                                                weight=ft.FontWeight.W_600, color=C["orange"])
            self.result_skipped_list = ft.Column([], spacing=5,
                                                 horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            self.result_skipped_box = ft.Container(
                content=ft.Column([self.result_skipped_title, self.result_skipped_list],
                                  spacing=6, tight=True,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=C["orange_soft"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 12), visible=False,
            )

            def _verify_card(title_text, status_ref, detail_ref, icon):
                return ft.Container(
                    content=ft.Column([
                        ft.Row([ft.Icon(icon, size=16, color=C["text2"]),
                                ft.Text(title_text, size=12.5, weight=ft.FontWeight.W_600,
                                        color=C["text2"])], spacing=6,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        status_ref,
                        detail_ref,
                    ], spacing=4, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(11, 12), expand=True,
                )

            self.verify_host_title = ft.Text("房主验证结果", size=12.5, weight=ft.FontWeight.W_600,
                                             color=C["text2"])
            self.verify_guest_title = ft.Text("好友验证结果", size=12.5, weight=ft.FontWeight.W_600,
                                              color=C["text2"])
            self.verify_host_status = ft.Text("—", size=16, weight=ft.FontWeight.W_600, color=C["text2"])
            self.verify_guest_status = ft.Text("—", size=16, weight=ft.FontWeight.W_600, color=C["text2"])
            self.verify_host_detail = ft.Text("", size=11.5, color=C["text3"])
            self.verify_guest_detail = ft.Text("", size=11.5, color=C["text3"])
            verify_cards = ft.Row([
                _verify_card("房主验证结果", self.verify_host_status, self.verify_host_detail,
                             ft.Icons.PERSON_OUTLINE),
                _verify_card("好友验证结果", self.verify_guest_status, self.verify_guest_detail,
                             ft.Icons.GROUPS_OUTLINED),
            ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.START)

            self.verify_diff_text = ft.Text("—", size=18, weight=ft.FontWeight.W_600, color=C["text"])
            self.verify_unresolved_text = ft.Text("—", size=18, weight=ft.FontWeight.W_600, color=C["text"])
            self.verify_files_text = ft.Text("—", size=13, weight=ft.FontWeight.W_500, color=C["text"])
            verify_metrics = ft.Row([
                ft.Container(content=ft.Column([
                    ft.Text("剩余差异数量", size=11.5, color=C["text3"]),
                    self.verify_diff_text], spacing=0, tight=True),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(9, 11), expand=True),
                ft.Container(content=ft.Column([
                    ft.Text("未解决问题", size=11.5, color=C["text3"]),
                    self.verify_unresolved_text], spacing=0, tight=True),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(9, 11), expand=True),
                ft.Container(content=ft.Column([
                    ft.Text("文件传输", size=11.5, color=C["text3"]),
                    self.verify_files_text], spacing=1, tight=True),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(9, 11), expand=True),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START)

            self.btn_retry_sync = UIK.primary_button("重试同步", ft.Icons.REFRESH,
                                                     lambda e: self._on_sync(), height=34)
            self.btn_back_plan = UIK.secondary_button("返回调整方案", ft.Icons.ARROW_BACK,
                                                      lambda e: self._back_to_plan(), height=34)
            self.btn_result_restart = UIK.secondary_button(
                "重新与好友对齐", ft.Icons.SYNC_ALT,
                lambda e: self._back_to_collab_entry(), height=34)
            self.verify_actions = ft.Row([self.btn_retry_sync, self.btn_back_plan,
                                          self.btn_result_restart], spacing=8, visible=False)

            self.sync_result_view = ft.Text("", size=11.5, color=C["text2"], selectable=True,
                                            font_family=FONT_MONO)
            self.sync_result_box = ft.Container(
                content=ft.Container(content=ft.Column([self.sync_result_view],
                                                       scroll=ft.ScrollMode.AUTO),
                                     height=180, bgcolor=C["log_bg"],
                                     border_radius=UIK.RADIUS["control"],
                                     padding=ft.padding.symmetric(8, 10)),
                visible=False,
            )
            self.result_details_arrow = ft.Text("▾", size=15, color=C["text3"], width=16,
                                                text_align=ft.TextAlign.CENTER)
            self.result_details_hint = ft.Text("展开查看完整同步与验证文本", size=11.5,
                                               color=C["text3"])
            self.result_details_head = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.FACT_CHECK_OUTLINED, size=15, color=C["text3"]),
                    ft.Text("详细验证结果", size=12.5, weight=ft.FontWeight.W_600, color=C["text2"]),
                    self.result_details_hint,
                    ft.Container(expand=True),
                    self.result_details_arrow,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                on_click=lambda e: self._toggle_result_details(),
                padding=ft.padding.symmetric(2, 2), ink=True,
            )
            self._result_details_expanded = False

            self.btn_result_local = UIK.secondary_button(
                "返回 Mod 管理", ft.Icons.ARROW_BACK,
                lambda e: self._go_local(), height=34)
            self.stage5_panel = UIK.panel([
                self._wizard_header("5", "同步结果",
                                    "统计与最终验证均来自真实同步结果；验证通过才显示对齐成功",
                                    trailing=ft.Text("重扫双方环境后核对", size=11.5,
                                                     color=C["text3"])),
                self.verify_banner,
                self.verify_dlc_box,
                self.verify_auto_box,
                result_stats,
                self.result_extra_detail,
                self.result_failed_box,
                self.result_skipped_box,
                verify_cards,
                verify_metrics,
                self.verify_actions,
                self.result_details_head,
                self.sync_result_box,
                ft.Row([self.btn_result_local], spacing=8,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], pad=16, spacing=10)

            # ================================================================
            # 差异详情（保留报告与 V3 双方 Mod 表格；仅结果页，默认折叠）
            # ================================================================
            self.show_paths = UIK.toggle_switch("报告中显示完整路径（含用户名）",
                                                bool(s.get("show_paths", False)),
                                                on_change=self._on_show_paths_change)
            self.summary = ft.Text("还没有结果。连接双方并完成同步后，这里会显示详细摘要。",
                                   selectable=True,
                                   style=ft.TextStyle(size=12, color=C["text2"],
                                                      font_family=FONT_MONO, height=1.4))
            self.diff_empty = ft.Text(
                "同步完成后，这里按类别列出：仅房主拥有 / 仅好友拥有 / 版本不同 / 文件内容不同 / "
                "文件缺失或损坏 / 重复 Mod / 依赖缺失 / 加载顺序不同 / 来源不同 / 游戏与 DLC。",
                size=12, color=C["text3"])
            self.diff_view = ft.Column([], spacing=8, visible=False)
            self.btn_open_html = UIK.primary_button("打开 HTML 报告", ft.Icons.DESCRIPTION,
                                                   lambda e: self._open_report("html"),
                                                   disabled=True, height=32)
            self.btn_open_txt = UIK.secondary_button("打开 TXT 报告", ft.Icons.NOTES,
                                                    lambda e: self._open_report("txt"),
                                                    disabled=True, height=32)
            self.btn_copy_txt = UIK.secondary_button("复制摘要", ft.Icons.CONTENT_COPY,
                                                    lambda e: self._copy_summary(),
                                                    disabled=True, height=32)
            self.btn_open_dir = UIK.ghost_button("打开报告目录", icon=ft.Icons.FOLDER,
                                                 on_click=lambda e: self._open_dir(),
                                                 size=12, height=28)
            summary_box = ft.Container(
                content=ft.Column([self.summary], scroll=ft.ScrollMode.AUTO),
                height=104, bgcolor=C["log_bg"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(9, 12),
            )
            export_row = ft.Row([
                self.btn_open_html, self.btn_open_txt, self.btn_copy_txt,
                ft.Container(expand=True), self.btn_open_dir, self.show_paths,
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)

            self.results_arrow = ft.Text("▾", size=15, color=C["text3"], width=16,
                                         text_align=ft.TextAlign.CENTER)
            self.results_hint = ft.Text("展开查看分类差异、报告与双方 Mod 表格", size=11.5,
                                        color=C["text3"])
            results_head = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.ASSESSMENT_OUTLINED, size=15, color=C["text3"]),
                    ft.Text("差异详情与报告", size=14, weight=ft.FontWeight.W_600, color=C["text"]),
                    self.results_hint,
                    ft.Container(expand=True),
                    self.results_arrow,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                on_click=lambda e: self._toggle_results(), padding=ft.padding.symmetric(2, 2),
                ink=True,
            )
            self.results_body_controls = [summary_box, self.diff_empty, self.diff_view, export_row]

            # 双方 Mod 清单（V3 筛选 + 表格 + 单 Mod 详情；放入结果页折叠区）
            mod_table_card = None
            if MT is not None:
                try:
                    self.mod_table = MT.ModListPanel(
                        page=self.page, colors=C, on_toast=self._toast,
                        show_paths_get=lambda: bool(self.show_paths.value),
                    )
                    mod_table_card = self.mod_table.container
                    self.results_body_controls.append(mod_table_card)
                except Exception:
                    self.mod_table = None
                    mod_table_card = None
            self.mod_table_card = mod_table_card
            self.results_body = ft.Container(
                content=ft.Column(self.results_body_controls, spacing=10,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )
            self.results_card = UIK.panel([results_head, self.results_body], pad=16, spacing=10)
            self.result_view = ft.Container(
                content=ft.Column([self.stage5_panel, self.results_card], spacing=10,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )

            # ================================================================
            # 扫描路径 / 诊断 / 运行日志（折叠或仅在二级流程底部）
            # ================================================================
            self.mc_path = UIK.text_field(s.get("modsconfig", ""), hint="留空则点「自动探测」",
                                          size=12.5, mono=True)
            self.ws_path = UIK.text_field(s.get("workshop", ""), size=12.5, mono=True)
            self.mods_path = UIK.text_field(s.get("mods", ""), size=12.5, mono=True)
            self.mc_path.suffix = pick_btn("modsconfig", self.mc_path)
            self.ws_path.suffix = pick_btn("workshop", self.ws_path)
            self.mods_path.suffix = pick_btn("mods", self.mods_path)
            self.remember = UIK.checkbox("记住这些路径（下次自动填）", bool(s.get("remember", True)))
            self.path_note = ft.Text("", size=11.5, color=C["text3"], selectable=True)
            self.btn_auto = UIK.primary_button("自动探测", ft.Icons.TRAVEL_EXPLORE,
                                               lambda e: self._auto_detect(), height=32)
            self.btn_save_paths = UIK.secondary_button("保存路径", ft.Icons.SAVE_OUTLINED,
                                                       lambda e: self._save_paths(), height=32)
            _ws_box = UIK.field_box("创意工坊目录（workshop/content/294100）", self.ws_path)
            _mods_box = UIK.field_box("本地 Mods 目录", self.mods_path)
            try:
                _ws_box.col = {"xs": 12, "md": 6}
                _mods_box.col = {"xs": 12, "md": 6}
            except Exception:
                pass
            path_card = UIK.panel([
                UIK.section(ft.Icons.FOLDER_SHARED, "扫描路径", hint="扫描只读；同步写入前自动备份",
                            trailing=[self.remember, self.btn_save_paths, self.btn_auto]),
                UIK.field_box("ModsConfig.xml", self.mc_path),
                ft.ResponsiveRow([_ws_box, _mods_box], spacing=14, run_spacing=10,
                                 vertical_alignment=ft.CrossAxisAlignment.START),
                self.path_note,
            ], pad=16, spacing=10)
            self.path_card = path_card
            self.local_paths_body.content = path_card

            self.scan_diag_title = ft.Text("扫描诊断", size=12, color=C["text"],
                                           weight=ft.FontWeight.W_600)
            self.scan_diag_view = ft.Text("", size=11.5, color=C["text2"],
                                          selectable=True, font_family=FONT_MONO)
            self.scan_diag_box = ft.Container(
                content=ft.Column([self.scan_diag_title, self.scan_diag_view],
                                  spacing=4, tight=True, scroll=ft.ScrollMode.AUTO,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                height=190, bgcolor=C["log_bg"], border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(8, 10), visible=False,
            )

            self.log_view = ft.ListView(expand=True, auto_scroll=True, spacing=1)
            self.adv_sub = ft.Text("连接与扫描诊断 · 运行日志（点击展开）",
                                   size=11.5, color=C["text3"])
            self.adv_arrow = ft.Text("▾", size=16, color=C["text3"], width=18,
                                     text_align=ft.TextAlign.CENTER)
            adv_head = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.TUNE, size=16, color=C["text3"]),
                    ft.Text("高级设置与诊断", size=14, weight=ft.FontWeight.W_600, color=C["text"]),
                    self.adv_sub,
                    ft.Container(expand=True),
                    self.adv_arrow,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                on_click=lambda e: self._toggle_advanced(),
                padding=ft.padding.symmetric(2, 2), ink=True,
            )
            log_inner = ft.Column([
                UIK.section(ft.Icons.TERMINAL, "运行日志", hint="隧道 / 扫描 / 传输",
                            trailing=UIK.ghost_button("清空", on_click=lambda e: self._clear_log(),
                                                      size=12, height=28)),
                ft.Container(content=self.log_view, height=110, bgcolor=C["log_bg"],
                             border_radius=UIK.RADIUS["control"],
                             padding=ft.padding.symmetric(8, 10)),
            ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            self.advanced_body = ft.Container(
                content=ft.Column([
                    self.scan_diag_box,
                    UIK.divider(),
                    log_inner,
                ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )
            advanced_card = UIK.panel([adv_head, self.advanced_body], pad=16, spacing=10)

            # ================================================================
            # 组装一级页面 / 二级页面
            # ================================================================
            local_overview = UIK.panel([
                ft.Row([
                    ft.Container(content=UIK.section(
                        ft.Icons.COMPUTER_OUTLINED, "本机 Mod 环境",
                        hint="数量来自本机真实扫描结果，不使用估算值"), expand=True),
                    self.btn_paths_toggle,
                    self.btn_scan,
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.ResponsiveRow([
                    _local_metric("已安装 Mod", self.ov_mine_installed, "有效 Mod 目录数量"),
                    _local_metric("已启用 Mod", self.ov_mine_active, "ModsConfig.xml 启用数量"),
                    _local_metric("有效识别", self.ov_local_valid, "唯一 PackageId 数量"),
                    _local_metric("异常项", self.ov_local_issues, self.ov_local_issue_detail),
                ], spacing=10, run_spacing=10, vertical_alignment=ft.CrossAxisAlignment.START),
                ft.Container(
                    content=ft.Column([
                        _local_info_row(ft.Icons.SPORTS_ESPORTS_OUTLINED, "游戏版本",
                                        self.ov_local_game, self.ov_local_game_detail),
                        _local_info_row(ft.Icons.EXTENSION_OUTLINED, "DLC 状态",
                                        self.ov_local_dlc, self.ov_local_dlc_detail),
                        _local_info_row(ft.Icons.FACT_CHECK_OUTLINED, "扫描状态",
                                        self.ov_local_status, self.ov_local_status_detail),
                        self.local_scan_status_box,
                    ], spacing=7, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
                    padding=ft.padding.symmetric(11, 12),
                ),
                self.local_anomaly_bar,
                self.local_anomaly_box,
                UIK.divider(),
                ft.Row([
                    ft.Column([
                        ft.Text("需要和好友使用同一套 Mod？", size=13.5,
                                weight=ft.FontWeight.W_600, color=C["text"]),
                        ft.Text("进入后创建对齐房间或加入好友的对齐房间；连接双方后再选择同步目标并确认方案。",
                                size=11.5, color=C["text3"]),
                    ], spacing=2, tight=True, expand=True),
                    self.btn_enter_sync,
                ], spacing=14, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], pad=16, spacing=12)

            self.local_view = ft.Container(
                content=ft.Column([header, local_overview, self.local_paths_body, local_list_card],
                                  spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=True,
            )

            # 二级页面的子视图容器
            sync_body_views = ft.Column([
                self.collab_entry_view,
                self.host_connect_view,
                self.guest_connect_view,
                self.prepare_view,
                self.confirm_view,
                self.progress_view,
                self.result_view,
            ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            self.sync_subviews = sync_body_views
            self.sync_view = ft.Container(
                content=ft.Column([
                    sync_header,
                    self.step_bar,
                    self.next_step_box,
                    self.wait_box,
                    sync_status_bar,
                    self.stage_detail_box,
                    self.stage_section,
                    self.stage_list,
                    sync_body_views,
                    advanced_card,
                ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                visible=False,
            )
            # 初始默认只展示一级页面；阶段详情/阶段列表仅在二级流程内按需显示
            self.stage_section.visible = False
            self.stage_list.visible = False

            # 最外层只保留对称的适度内边距：不设置额外 Margin / Border / 固定最大宽度，
            # 也不添加固定宽度的左右占位容器，内容始终使用窗口可用宽度并随缩放自适应。
            self._page_content = ft.Column(
                [self.local_view, self.sync_view], spacing=0,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                scroll=ft.ScrollMode.AUTO, expand=True)
            self.container = ft.Container(
                content=self._page_content,
                expand=True, visible=False,
                padding=UIK.PAGE_PAD,
            )
            try:
                self.page.on_resized = self._on_page_resized
            except Exception:
                pass
            self._apply_page_layout()
            try:
                self._refresh_role_style()
                self._refresh_direction_style()
                self._update_overview()
                self._update_next_step()
                self._refresh_action_state()
                self._refresh_step_bar()
                self._refresh_wizard()
            except Exception:
                pass
            # 首次进入自动探测一次（不覆盖用户已填内容）
            try:
                if not (self.mc_path.value or "").strip():
                    self._auto_detect(quiet=True)
            except Exception:
                pass

    def _apply_page_layout(self, width=None) -> None:
        """按窗口可用宽度只调整对称内边距：常规宽度保持 24px，窄窗口适度收缩；
        不设置最大宽度、左右占位容器、额外 Margin 或 Border，避免挤占内容区或横向溢出。"""
        try:
            w = float(width if width is not None else (getattr(self.page, "width", 0) or 0))
        except Exception:
            w = 0.0
        sidebar_w = float(getattr(UIK, "SIDEBAR_W", 204) or 204)
        avail = (w - sidebar_w) if w > 0 else 0.0
        if avail <= 0:
            pad_h = 24
        elif avail >= 760:
            pad_h = 24
        elif avail >= 560:
            pad_h = 18
        else:
            pad_h = 12
        try:
            self.container.padding = ft.padding.only(pad_h, 16, pad_h, 12)
        except Exception:
            pass

    def _on_page_resized(self, e) -> None:
        try:
            self._apply_page_layout(getattr(e, "width", None))
            self.page.update()
        except Exception:
            pass

    def _start_ui_watchdog(self) -> None:
        """轻量状态看护：任务长时间无进度事件时，仅补充真实等待提示，不伪造进度百分比。"""
        if self._watchdog_started:
            return
        self._watchdog_started = True
        try:
            threading.Thread(target=self._ui_watchdog_loop, daemon=True,
                             name="mod-align-ui-watchdog").start()
        except Exception:
            pass

    def _idle_hint_for_state(self, idle: float) -> str:
        sec = max(1, int(idle))
        try:
            if self._busy and self._task_kind == "sync":
                stage = self._active_stage_key or ""
                if stage == "scan":
                    return "正在扫描本机 Mod 或计算 SHA-256/处理大文件（已等待 {} 秒；界面仍在运行）…".format(sec)
                if stage in ("service_start", "listen", "connecting"):
                    return "正在等待对方响应或隧道就绪（已等待 {} 秒；界面仍在运行）…".format(sec)
                if stage in ("connected", "handshake", "pair_ok", "exchange_manifest",
                             "send_manifest", "recv_manifest", "parse_manifest"):
                    return "正在等待对方响应或交换完整清单（已等待 {} 秒；界面仍在运行）…".format(sec)
                if stage in ("compare", "plan"):
                    return "正在等待对方生成/发送同步计划，或正在比较大量 Mod（已等待 {} 秒）…".format(sec)
                if stage == "confirm":
                    return "正在等待双方确认同步计划（已等待 {} 秒）…".format(sec)
                if self._wizard_phase == "sync" or stage in ("transfer",):
                    fname = clean_display_name(self.sync_file_text.value or "")[:56]
                    extra = "，当前文件：{}".format(fname) if fname else ""
                    return "正在等待对方响应或处理大文件{}（已等待 {} 秒；界面仍在运行）…".format(
                        extra, sec)
                if stage in ("verify_files", "deps", "apply", "apply_enable",
                             "apply_order", "rescan", "final_exchange"):
                    return "正在校验、写入配置或重新扫描，处理大文件可能需要较久（已等待 {} 秒）…".format(sec)
                if self._wizard_phase == "prep":
                    return "正在启动 OpenP2P 隧道或等待对方连接（已等待 {} 秒；界面仍在运行）…".format(sec)
                return "同步任务仍在后台运行（已等待 {} 秒），界面保持响应…".format(sec)
            if self._busy and self._task_kind == "scan":
                if self._scan_subphase in ("meta", "index"):
                    return "正在遍历 Mod 目录并建立索引（已等待 {} 秒）…".format(sec)
                return "正在处理大文件或计算 SHA-256（已等待 {} 秒；界面仍在运行）…".format(sec)
            if self._busy and self._task_kind == "compare":
                return "正在等待对方响应或处理完整清单（已等待 {} 秒）…".format(sec)
        except Exception:
            pass
        return ""

    def _ui_watchdog_loop(self) -> None:
        while not self._closing:
            try:
                if self._watchdog_stop.wait(1.0):
                    break
                busy = bool(self._busy or self._local_scan_state == "scanning")
                if not busy:
                    if self._watchdog_active_hint:
                        self._clear_watchdog_hint()
                    continue
                idle = time.time() - float(getattr(self, "_ui_last_activity", 0.0) or 0.0)
                if idle >= 4.0:
                    hint = self._idle_hint_for_state(idle)
                    if hint and hint != self._watchdog_hint_text:
                        if not self._watchdog_active_hint:
                            self._watchdog_prev_override = self._wait_override
                        self._watchdog_hint_text = hint
                        self._watchdog_active_hint = True
                        if self._page_mode == "sync":
                            self._wait_override = hint
                            self._update_wait_hint()
                        if self._local_scan_state == "scanning":
                            base = self._local_scan_progress_base or ""
                            try:
                                self.local_scan_text.value = (
                                    (base + " · ") if base else "") + hint
                                self.ov_local_status_detail.value = hint[:180]
                            except Exception:
                                pass
                        try:
                            self.page.update()
                        except Exception:
                            pass
                elif idle < 1.5 and self._watchdog_active_hint:
                    self._clear_watchdog_hint()
            except Exception:
                pass

    def _clear_watchdog_hint(self) -> None:
        hint = self._watchdog_hint_text
        prev = getattr(self, "_watchdog_prev_override", None)
        self._watchdog_active_hint = False
        self._watchdog_hint_text = ""
        self._watchdog_prev_override = None
        try:
            if self._page_mode == "sync":
                if self._wait_override == hint:
                    self._wait_override = prev or ""
                self._update_wait_hint()
            if self._local_scan_state == "scanning" and self._local_scan_progress_base:
                self.local_scan_text.value = self._local_scan_progress_base
                self.ov_local_status_detail.value = self._local_scan_progress_base[:180]
            self.page.update()
        except Exception:
            pass

    def _pill(self, text, icon, value):
        c = UIK.make_segment(text, icon)
        c.on_click = lambda e, v=value: self._set_role(v)
        return c

    # ================= V4.3 五阶段向导辅助 =================
    @staticmethod
    def _fmt_bytes(n) -> str:
        try:
            n = float(n or 0.0)
        except Exception:
            n = 0.0
        if n >= 1073741824.0:
            return "{:.2f} GB".format(n / 1073741824.0)
        if n >= 1048576.0:
            return "{:.1f} MB".format(n / 1048576.0)
        if n >= 1024.0:
            return "{:.1f} KB".format(n / 1024.0)
        return "{:.0f} B".format(n)

    @staticmethod
    def _fmt_eta(sec) -> str:
        try:
            sec = float(sec)
        except Exception:
            return "计算中…"
        if sec != sec or sec < 0:
            return "计算中…"
        if sec < 1.0:
            return "即将完成"
        sec = int(round(sec))
        if sec < 60:
            return "约 {} 秒".format(sec)
        if sec < 3600:
            return "约 {} 分 {:02d} 秒".format(sec // 60, sec % 60)
        if sec < 48 * 3600:
            return "约 {} 小时 {:02d} 分".format(sec // 3600, (sec % 3600) // 60)
        return "约 {:.1f} 天".format(sec / 86400.0)

    def _refresh_action_state(self) -> None:
        try:
            busy = bool(self._busy)
            kind = self._task_kind or ""
            policy_ok = self.sync_policy in ("host", "guest")
            self.btn_scan.disabled = busy
            if hasattr(self, "btn_auto_fix_duplicates"):
                self.btn_auto_fix_duplicates.disabled = busy
            self.btn_compare.disabled = busy
            self.btn_sync.disabled = bool(busy or not policy_ok)
            idle_tunnel = (not busy) and (
                self._tunnel_live_matches(self._tunnel_live_sig)
                or self._tunnel_running_matches(self._tunnel_live_sig))
            self.btn_stop.disabled = not (busy or idle_tunnel)
            self.btn_confirm_sync.disabled = not (
                busy and kind == "sync" and self.sync_plan is not None
                and not self._sync_confirm_evt.is_set()
            )
            self.btn_cancel_plan.disabled = not (busy and kind == "sync")
            self.btn_cancel_sync.disabled = not (busy and kind == "sync")
            self.btn_retry_after_error.disabled = bool(busy or not policy_ok)
            self.btn_retry_sync.disabled = bool(busy or not policy_ok)
            self.btn_back_after_error.disabled = busy
            self.btn_back_plan.disabled = busy
            for name in ("btn_enter_sync", "btn_host_connect", "btn_guest_connect",
                         "btn_host_back", "btn_guest_back", "btn_back_local",
                         "btn_result_local", "btn_result_restart", "btn_paths_toggle"):
                b = getattr(self, name, None)
                if b is not None:
                    try:
                        b.disabled = busy
                    except Exception:
                        pass
        except Exception:
            pass

    def _compute_wizard_step(self) -> int:
        view = self._sync_subview()
        if view == "result":
            return 5
        if view == "progress":
            if self._busy and self._task_kind == "sync" and self._wizard_phase == "verify":
                return 5
            return 4
        if view == "confirm" or view == "prepare":
            return 3
        if view in ("host", "guest"):
            return 2
        if view == "entry":
            return 2 if self._collab_mode in ("host", "guest") or self._busy else 1
        return 1

    def _sync_completed_ok(self) -> bool:
        try:
            sess = self.sync_result or {}
            res = self.result or {}
            if not (bool(sess.get("ok")) and bool(res.get("ok"))):
                return False
            if sess.get("ops_failed"):
                return False
            if sess.get("unresolved") or sess.get("failed"):
                return False
            if self._result_diff_count(res) != 0:
                return False
            return True
        except Exception:
            return False

    def _result_diff_count(self, res: dict) -> int:
        try:
            res = res or {}
            order = res.get("order") or {}
            n = 0
            for k in ("onlyA", "onlyB", "contentDiff", "struct"):
                n += len(res.get(k) or [])
            n += len(order.get("moved") or [])
            n += len(order.get("inversions") or [])
            return int(n)
        except Exception:
            return 0

    def _refresh_step_bar(self, step: int = None) -> None:
        try:
            step = int(step or self._compute_wizard_step())
            C = self.C
            failed = bool(self._sync_error) or (
                self.sync_result is not None and not self._sync_completed_ok())
            ok_end = self.sync_result is not None and self._sync_completed_ok()
            for num, info in (getattr(self, "step_nodes", None) or {}).items():
                circle = info["circle"]
                circle_text = info["circle_text"]
                label = info["label"]
                node = info["node"]
                circle.width = 24
                circle.height = 24
                circle.border_radius = 12
                node.bgcolor = "#00000000"
                if num < step or (num == step and num == 5 and ok_end):
                    circle.bgcolor = C["green_soft"]
                    circle.border = ft.border.all(1, C["green"])
                    circle_text.value = "✓"
                    circle_text.color = C["green"]
                    label.color = C["text2"]
                elif num == step and failed and num in (4, 5):
                    circle.bgcolor = C["red_soft"]
                    circle.border = ft.border.all(1, C["red"])
                    circle_text.value = str(num)
                    circle_text.color = C["red"]
                    label.color = C["red"]
                    node.bgcolor = C["red_soft"]
                elif num == step:
                    circle.bgcolor = C["primary"]
                    circle.border = ft.border.all(1, C["primary"])
                    circle_text.value = str(num)
                    circle_text.color = C["primary_ink"]
                    label.color = C["text"]
                    node.bgcolor = C["primary_soft"]
                else:
                    circle.bgcolor = C["inner"]
                    circle.border = ft.border.all(1, C["line"])
                    circle_text.value = str(num)
                    circle_text.color = C["text3"]
                    label.color = C["text3"]
        except Exception:
            pass

    def _update_wait_hint(self) -> None:
        try:
            txt = ""
            phase = self._wizard_phase or ""
            kind = self._task_kind or ""
            if self._page_mode == "sync":
                if self._busy:
                    if self._wait_override:
                        txt = self._wait_override
                    elif kind == "scan":
                        txt = "正在扫描本机 Mod，完成后会进入连接步骤…"
                    elif kind == "compare":
                        if self.role == "host":
                            txt = "等待好友加入：请让好友选择「加入对齐房间」，填写你提供的配对码、UID 和游戏端口。"
                        else:
                            txt = "正在连接房主并交换 Mod 清单；请确认配对码、房主 UID 与端口一致。"
                    elif kind == "sync":
                        if phase == "confirm":
                            txt = "同步方案已生成：请核对后双方分别点击「确认并开始同步」。"
                        elif phase == "verify":
                            txt = "正在重新扫描并验证双方环境；验证通过后才会显示对齐成功。"
                        elif phase == "sync":
                            txt = "正在传输并写入文件；可随时点击「取消同步」，未完成的写入不会被当作成功。"
                        else:
                            txt = "正在扫描本机、连接好友并生成同步方案…双方确认前不会修改文件。"
                elif self._sync_error:
                    txt = "同步未完成：可查看原因后点击「重试同步」，或返回调整方案。"
                elif self._wait_override and self._sync_subview() == "entry":
                    txt = self._wait_override
            self.wait_hint.value = txt
            self.wait_box.visible = bool(txt and self._page_mode == "sync"
                                         and (self._busy or self._sync_error
                                              or (self._wait_override and self._sync_subview() == "entry")))
        except Exception:
            pass

    def _refresh_wizard(self) -> None:
        try:
            C = self.C
            view = self._sync_subview()
            step = self._compute_wizard_step()
            self._wizard_step = step
            policy_ok = self.sync_policy in ("host", "guest")
            in_sync = self._page_mode == "sync"
            self.local_view.visible = not in_sync
            self.sync_view.visible = in_sync

            # 一级页面：不展示任何联机参数 / 计划 / 日志
            self.stage_section.visible = False
            self.stage_list.visible = False

            if in_sync:
                self.collab_entry_view.visible = (view == "entry" and self._collab_mode not in ("host", "guest"))
                self.host_connect_view.visible = (view == "entry" and self._collab_mode == "host")
                self.guest_connect_view.visible = (view == "entry" and self._collab_mode == "guest")
                self.prepare_view.visible = (view == "prepare")
                self.confirm_view.visible = (view == "confirm")
                self.progress_view.visible = (view == "progress")
                self.result_view.visible = (view == "result")
                self.stage_detail_box.visible = bool(self._busy and self._task_kind in ("scan", "compare", "sync"))
                self.sync_error_box.visible = bool(self._sync_error) and view == "progress"
                if self._sync_error:
                    self.sync_error_text.value = self._sync_error
                self.sync_debug_box.visible = bool(self._sync_debug_expanded) and view == "progress"
                self.btn_sync_debug.text = "技术详情 ▴" if self._sync_debug_expanded else "技术详情 ▾"
                self.btn_plan_details.disabled = self.sync_plan is None
                self.sync_plan_box.visible = bool(self.sync_plan is not None
                                                  and self._plan_details_expanded)
                self.btn_plan_details.text = ("收起详细计划文本 ▴" if self._plan_details_expanded
                                              else "查看详细计划文本 ▾")
                selected = bool(policy_ok and not self._dir_expanded)
                self.direction_body.visible = not selected
                self.dir_summary.visible = selected
                self.results_card.visible = (view == "result")
                if self.mod_table_card is not None:
                    self.mod_table_card.visible = (view == "result")
                if view == "result":
                    if self.sync_result is not None:
                        self._refresh_result_verify(self.result or {}, self.sync_result or {})
                    else:
                        self._refresh_verify_running()
                    self._refresh_result_details()
                else:
                    self.sync_result_box.visible = False
                if view == "prepare":
                    self._refresh_prepare_banner()
                if view == "entry" and self._collab_mode == "guest":
                    self._refresh_port_hints()
                # 双方连接准备阶段显示目标选择；确认阶段显示计划
                self.stage1_panel.visible = (view == "prepare")
                self.stage3_panel.visible = (view == "confirm")
                self.stage4_panel.visible = (view == "progress")
                self.stage5_panel.visible = (view == "result")
            else:
                # 一级页面：同步子视图全部隐藏，避免残留可见状态
                for _v in (self.collab_entry_view, self.host_connect_view,
                           self.guest_connect_view, self.prepare_view, self.confirm_view,
                           self.progress_view, self.result_view):
                    _v.visible = False
                self.stage_detail_box.visible = False
                self.sync_error_box.visible = False
            self._refresh_action_state()
            self._refresh_collab_styles()
            self._refresh_step_bar(step)
            self._update_wait_hint()
            self._update_next_step()
        except Exception:
            pass

    def _toggle_direction_edit(self) -> None:
        if self._busy:
            self._toast("任务执行中，暂时不能更改同步目标")
            return
        self._dir_expanded = not self._dir_expanded
        self._refresh_direction_style()
        self._refresh_wizard()
        try:
            self.page.update()
        except Exception:
            pass

    def _toggle_plan_details(self) -> None:
        if self.sync_plan is None:
            return
        self._plan_details_expanded = not self._plan_details_expanded
        try:
            self.sync_plan_box.visible = self._plan_details_expanded
            self.btn_plan_details.text = ("收起详细计划文本 ▴" if self._plan_details_expanded
                                          else "查看详细计划文本 ▾")
            self.page.update()
        except Exception:
            pass

    def _toggle_results(self) -> None:
        self._results_expanded = not self._results_expanded
        try:
            self.results_body.visible = self._results_expanded
            self.results_arrow.value = "▴" if self._results_expanded else "▾"
            self.results_hint.value = ("已展开：查看分类差异、报告与双方 Mod 表格" if self._results_expanded
                                       else "展开查看分类差异、报告与双方 Mod 表格")
            self.page.update()
        except Exception:
            pass

    def _toggle_sync_debug(self) -> None:
        self._sync_debug_expanded = not self._sync_debug_expanded
        try:
            self.sync_debug_box.visible = self._sync_debug_expanded
            self.btn_sync_debug.text = "技术详情 ▴" if self._sync_debug_expanded else "技术详情 ▾"
            self.page.update()
        except Exception:
            pass

    def _back_to_plan(self) -> None:
        if self._busy:
            self._toast("任务执行中，请先取消当前任务")
            return
        self.sync_result = None
        self.sync_plan = None
        self._sync_error = ""
        self._wizard_phase = "prep"
        self._plan_details_expanded = False
        self._sync_debug_expanded = False
        self._result_details_expanded = False
        self.sync_error_box.visible = False
        self.verify_actions.visible = False
        self.sync_result_box.visible = False
        self.sync_result_view.value = ""
        self.sync_plan_view.value = "已返回同步准备；可重新选择目标并点击「开始同步」。"
        self.sync_plan_title.value = "尚未生成同步计划"
        self.sync_cur_text.value = "已返回同步准备；可重新点击「开始同步」"
        try:
            self._refresh_plan_panel(None)
            self._refresh_direction_style()
            self._refresh_verify_running()
            self._update_overview()
            self._refresh_wizard()
            self.page.update()
        except Exception:
            pass

    def _refresh_plan_panel(self, plan: dict) -> None:
        try:
            C = self.C
            if not plan:
                self.plan_table_box.visible = False
                self.plan_empty_hint.visible = True
                for k, info in (self.plan_metric_values or {}).items():
                    info["value"].value = "—"
                    info["sub"].value = ""
                self.plan_target_text.value = (
                    "当前目标：尚未选择；生成方案后这里会显示目标方、文件来源与接收方。")
                return
            s = plan.get("summary") or {}
            ops = plan.get("ops") or []
            extra = plan.get("extra_mods") or []
            conflicts = plan.get("conflicts") or []
            unresolved = plan.get("unresolved") or []
            total_ops = len(ops)
            update_n = len([o for o in ops if o.get("kind") == "replace"
                            and o.get("diff") == "version"])
            replace_n = len([o for o in ops if o.get("kind") == "replace"
                             and o.get("diff") != "version"])
            local_recv = len([o for o in ops if o.get("to") == self.role])
            remote_recv = max(0, total_ops - local_recv)
            vals = {
                "receive": (str(total_ops),
                            "本机接收 {} · 对方接收 {}".format(local_recv, remote_recv)),
                "update": (str(update_n), "共有但版本不同"),
                "replace": (str(replace_n), "文件内容不同 / 缺失补齐"),
                "disable": (str(len(extra)), "仅停用并保留本地文件"),
                "conflicts": (str(len(conflicts)), "需人工确认或调整"),
                "unresolved": (str(len(unresolved)), "不会自动写入"),
            }
            for k, (v, sub) in vals.items():
                info = (self.plan_metric_values or {}).get(k)
                if info:
                    info["value"].value = v
                    info["sub"].value = sub
                    info["value"].color = C["red"] if (k in ("conflicts", "unresolved")
                                                       and str(v) not in ("0", "")) else C[info["color"]]
            target = plan.get("target") or plan.get("policy") or self.sync_policy
            tl = "房主" if target == "host" else ("好友" if target == "guest" else "目标方")
            ol = "好友" if target == "host" else ("房主" if target == "guest" else "另一方")
            p_ops = len([o for o in ops if o.get("from") == self.role])
            r_ops = total_ops - p_ops
            di = plan.get("dlc_info") or {}
            dlc_line = ""
            if di.get("mismatch"):
                def _dlc_names(rows):
                    return "、".join(str(x.get("name") or x.get("pkg") or "") for x in (rows or [])
                                     if (x.get("name") or x.get("pkg"))) or "无"
                mine_only = di.get("only_host") if self.role == "host" else di.get("only_guest")
                peer_only = di.get("only_guest") if self.role == "host" else di.get("only_host")
                dlc_line = (
                    "\n官方 DLC（仅信息提示，不影响 Mod 对齐，不参与传输/安装）："
                    "仅本机 {}；仅对方 {}。\n{}".format(
                        _dlc_names(mine_only), _dlc_names(peer_only),
                        di.get("note") or DLC_INFO_NOTE))
            self.plan_target_text.value = (
                "当前目标方：{}（最终环境以{}为准） · 本机身份：{}（接收 {} 项 / 提供 {} 项）\n"
                "文件来源与接收方：见下表「来源 → 接收方」；版本变化：见「版本变化」列\n"
                "冲突处理：以目标方版本/文件为准；无法自动处理 {} 项不会写入；"
                "额外 Mod {} 个只停用并移出本次联机环境，保留本地文件不删除。"
            ).format(tl, tl, "房主" if self.role == "host" else "好友",
                     local_recv, p_ops, len(unresolved), len(extra)) + dlc_line
            self.plan_target_text.color = C["text2"]

            def _cell(text, expand=None, width=None, color=None, weight=None, size=11.5,
                      max_lines=2):
                kw = dict(value=str(text), size=size, color=color or C["text2"],
                          max_lines=max_lines, overflow=ft.TextOverflow.ELLIPSIS)
                if weight is not None:
                    kw["weight"] = weight
                if expand is not None:
                    kw["expand"] = expand
                if width is not None:
                    kw["width"] = width
                return ft.Text(**kw)

            def _row(op_txt, op_color, name_txt, route_txt, ver_txt, reason_txt,
                     header=False):
                bg = C["panel"] if header else "#00000000"
                return ft.Container(
                    content=ft.Row([
                        _cell(op_txt, width=82, color=op_color,
                              weight=ft.FontWeight.W_600 if not header else ft.FontWeight.W_600,
                              size=11, max_lines=1),
                        _cell(name_txt, expand=3, color=C["text"] if not header else C["text3"],
                              weight=ft.FontWeight.W_500 if not header else None,
                              size=11.5 if not header else 11),
                        _cell(route_txt, width=104, color=C["text2"], size=11, max_lines=1),
                        _cell(ver_txt, width=118, color=C["text2"], size=11, max_lines=2),
                        _cell(reason_txt, expand=4, color=C["text3"], size=11, max_lines=2),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START),
                    padding=ft.padding.symmetric(6, 6), bgcolor=bg,
                    border=ft.border.only(bottom=ft.BorderSide(1, C["line"])),
                )

            rows = [_row("操作", C["text3"], "Mod", "来源 → 接收方", "版本变化",
                         "处理说明", header=True)]
            label_side = {"host": "房主", "guest": "好友"}
            for o in ops:
                kind = o.get("kind")
                diff = o.get("diff")
                if kind == "install":
                    op_txt, op_color = "安装", C["primary"]
                    ver_txt = "+ {}".format(o.get("provider_ver") or "新安装")
                elif diff == "version":
                    op_txt, op_color = "更新版本", C["orange"]
                    ver_txt = "{} → {}".format(o.get("receiver_ver") or "—",
                                              o.get("provider_ver") or "—")
                else:
                    op_txt, op_color = "替换文件", C["orange"]
                    ver_txt = "文件内容不同" if diff == "content" else "缺失 / 损坏补齐"
                src = label_side.get(o.get("from"), "?")
                dst = label_side.get(o.get("to"), "?")
                rows.append(_row(
                    op_txt, op_color,
                    "{}\n{}".format(o.get("name") or o.get("pkg"), o.get("pkg") or ""),
                    "{} → {}".format(src, dst), ver_txt, o.get("reason") or ""))
            for x in extra:
                side = label_side.get(x.get("side"), "?")
                rows.append(_row(
                    "停用（保留）", C["text2"],
                    "{}\n{}".format(x.get("name") or x.get("pkg"), x.get("pkg") or ""),
                    "{} → 停用".format(side), "—",
                    x.get("reason") or "额外 Mod 仅停用并保留文件，不删除"))
            for c in conflicts:
                rows.append(_row(
                    "冲突（跳过）", C["red"],
                    "{}\n{}".format(c.get("name") or c.get("pkg"), c.get("pkg") or ""),
                    "—", "{} / {}".format(c.get("host_ver") or "—", c.get("guest_ver") or "—"),
                    c.get("reason") or "冲突未自动处理"))
            for u in unresolved:
                if u.get("kind") == "conflict":
                    continue
                rows.append(_row(
                    "无法自动处理", C["red"],
                    "{}\n{}".format(u.get("name") or u.get("pkg"), u.get("pkg") or ""),
                    "—", "—", u.get("reason") or "需要手动处理"))
            self.plan_table_header.content = rows[0]
            self.plan_table_header.visible = True
            body_rows = rows[1:]
            self.plan_empty_hint.visible = not body_rows
            self.plan_table_scroll.controls = body_rows
            self.plan_table_box.visible = True
            self.sync_plan_title.value = "同步计划 · 对齐{} · {} 项操作 · {} 个额外 Mod · 无法自动处理 {}".format(
                tl, total_ops, len(extra), len(unresolved))
            if not self._plan_details_expanded:
                self.btn_plan_details.text = "查看详细计划文本 ▾"
        except Exception:
            pass

    def _refresh_verify_running(self, text: str = "") -> None:
        try:
            C = self.C
            self.verify_banner.bgcolor = C["inner"]
            self.verify_icon_holder.bgcolor = C["inner"]
            self.verify_icon_holder.content = ft.Icon(ft.Icons.HOURGLASS_TOP_OUTLINED,
                                                      size=20, color=C["text2"])
            self.verify_status_text.value = "正在重新扫描并验证…"
            self.verify_status_text.color = C["text"]
            self.verify_config_text.value = (
                "自动配置阶段：校验文件 → 检查依赖 → 配置启用列表 → 同步加载顺序 → 验证最终环境")
            self.verify_config_text.color = C["text2"]
            self.verify_detail_text.value = (
                text or getattr(self, "_verify_running_detail", "") or
                "同步完成后会重新扫描双方 Mod 并核对最终清单；只有最终验证通过才显示对齐成功。")
            for st, dt in ((self.verify_host_status, self.verify_host_detail),
                           (self.verify_guest_status, self.verify_guest_detail)):
                st.value = "验证中…"
                st.color = C["text2"]
                dt.value = "等待最终清单核对完成"
                dt.color = C["text3"]
            self.verify_diff_text.value = "—"
            self.verify_diff_text.color = C["text2"]
            self.verify_unresolved_text.value = "—"
            self.verify_unresolved_text.color = C["text2"]
            self.verify_files_text.value = "—"
            self.result_success_text.value = "—"
            self.result_success_text.color = C["text"]
            self.result_failed_text.value = "—"
            self.result_failed_text.color = C["text"]
            self.result_skipped_text.value = "—"
            self.result_skipped_text.color = C["text"]
            self.result_extra_text.value = "—"
            self.result_extra_text.color = C["text"]
            self.result_duplicate_auto_text.value = "—"
            self.result_duplicate_auto_text.color = C["text"]
            self.result_failed_box.visible = False
            self.result_skipped_box.visible = False
            self.result_extra_detail.visible = False
            self.verify_actions.visible = False
            self.verify_dlc_box.visible = False
            self.verify_auto_box.visible = False
            self.sync_result_box.visible = False
        except Exception:
            pass

    def _refresh_result_verify(self, res: dict, sess: dict) -> None:
        try:
            C = self.C
            res = res or {}
            sess = sess or {}
            n_diff = self._result_diff_count(res)
            unresolved_raw = sess.get("unresolved_items")
            if not isinstance(unresolved_raw, list):
                unresolved_raw = []
            unresolved_raw = [x for x in unresolved_raw if not is_dlc_only_item(x)]
            conflict_raw = sess.get("conflict_items")
            if not isinstance(conflict_raw, list):
                conflict_raw = []
            failed_raw = sess.get("failed")
            if not isinstance(failed_raw, list):
                failed_raw = []
            auto_res = sess.get("auto_result")
            if not isinstance(auto_res, dict):
                auto_res = {}
            has_auto = bool(auto_res)
            auto_failed_raw = sess.get("failed_items")
            if not isinstance(auto_failed_raw, list):
                auto_failed_raw = auto_res.get("failed_items") or []
            auto_failed_raw = [f for f in auto_failed_raw if not is_dlc_only_item(f)]
            pending_raw = sess.get("pending_items")
            if not isinstance(pending_raw, list):
                pending_raw = auto_res.get("pending_items") or []
            pending_raw = [x for x in pending_raw if not is_dlc_only_item(x)]
            # 合并传输失败与自动配置失败（按 PackageId 去重，保留信息更完整的自动配置项）
            merged_failed = []
            seen_fail_keys = set()
            for f in list(auto_failed_raw) + list(failed_raw):
                if not isinstance(f, dict) or is_dlc_only_item(f):
                    continue
                key = str(f.get("pkg") or f.get("name") or "").strip().lower()
                if key and key in seen_fail_keys:
                    continue
                if key:
                    seen_fail_keys.add(key)
                merged_failed.append(f)

            # 跳过 / 未处理项目：优先展示真实项目清单，去重后计数；
            # 已在“失败 Mod”中列出的同一 PackageId 不再重复计入未处理项。
            failed_pkgs = {str(f.get("pkg") or "").strip().lower()
                           for f in merged_failed if f.get("pkg")}
            skipped = []
            seen = set()
            for item in list(unresolved_raw) + list(conflict_raw) + list(pending_raw):
                if not isinstance(item, dict):
                    continue
                item_pkg = str(item.get("pkg") or "").strip().lower()
                if item_pkg and item_pkg in failed_pkgs:
                    continue
                key = item_pkg or str(item.get("name") or "").lower()
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                if item in pending_raw:
                    reason = item.get("reason") or "未处理"
                else:
                    reason = item.get("reason") or "未自动处理（已跳过）"
                skipped.append({
                    "name": item.get("name") or item.get("pkg") or "未处理项",
                    "reason": reason,
                })
            unresolved_count = len(unresolved_raw)
            unprocessed_n = len(pending_raw)
            skipped_n = (len(skipped) if isinstance(sess.get("unresolved_items"), list)
                         else max(len(skipped), unresolved_count, unprocessed_n))
            auto_failed_n = len(auto_failed_raw)
            failed_n = max(int(sess.get("ops_failed") or 0), len(merged_failed), auto_failed_n)
            success_n = (int(auto_res.get("installed_count") or 0) if has_auto
                         else int(sess.get("ops_done") or 0))
            extra_plan = sess.get("extra_mods_plan") or []
            extra_n = max(int(sess.get("extra_mods") or 0), len(extra_plan))

            # 只有最终双方验证、自动配置、零差异、零失败、零未处理时才认为是全部成功
            ok = (bool(sess.get("ok")) and bool(res.get("ok"))
                  and n_diff == 0 and failed_n == 0 and skipped_n == 0
                  and (not has_auto or (
                      bool(auto_res.get("ok"))
                      and bool(sess.get("final_validation_ok", True))
                      and int(sess.get("auto_config_failed_count") or 0) == 0
                      and int(sess.get("unprocessed_count") or 0) == 0)))
            problem_n = failed_n + skipped_n
            target = sess.get("target") or sess.get("policy") or self.sync_policy
            tl = "房主" if target == "host" else ("好友" if target == "guest" else "目标")
            local_is_host = (self.role == "host")
            self.verify_host_title.value = "房主验证结果（{}）".format("本机" if local_is_host else "对方")
            self.verify_guest_title.value = "好友验证结果（{}）".format("对方" if local_is_host else "本机")

            reasons = []
            if n_diff:
                reasons.append("最终清单仍有 {} 项差异".format(n_diff))
            if failed_n:
                reasons.append("失败 {} 项".format(failed_n))
            if skipped_n:
                reasons.append("未处理 / 跳过 {} 项".format(skipped_n))
            if has_auto:
                for c in (sess.get("final_validation") or {}).get("checks") or []:
                    if not c.get("ok"):
                        reasons.append("{}：{}".format(c.get("label"), c.get("detail")))
                if auto_res.get("config_error"):
                    reasons.append(str(auto_res.get("config_error")))
            if not ok and not reasons:
                reasons.append("最终验证未通过")

            # 官方 DLC 差异：中性信息提示，不计入失败/异常/未处理数量
            dlc_info_text = ""
            try:
                if res.get("dlcMismatch"):
                    d = res.get("dlc") or {}
                    ins = d.get("installed") or {}
                    en = d.get("enabled") or {}
                    game = res.get("game") or {}
                    name_map = {}
                    for _gk in ("a", "b"):
                        _g = game.get(_gk) or {}
                        for _d in (_g.get("dlcs") or []):
                            if isinstance(_d, dict) and _d.get("pkg"):
                                name_map[str(_d.get("pkg")).lower()] = _d.get("name") or _d.get("pkg")
                    def _nm_list(pkgs):
                        return "、".join(name_map.get(str(x).lower(), str(x))
                                        for x in (pkgs or [])) or "无"
                    bits = []
                    if ins.get("onlyA") or ins.get("onlyB"):
                        bits.append("仅本机拥有：{}；仅对方拥有：{}".format(
                            _nm_list(ins.get("onlyA")), _nm_list(ins.get("onlyB"))))
                    if ins.get("ver"):
                        bits.append("版本不同：" + "、".join(
                            "{}（本机 {} / 对方 {}）".format(
                                v.get("name") or v.get("pkg") or "",
                                v.get("va") or "-", v.get("vb") or "-")
                            for v in (ins.get("ver") or [])))
                    if en.get("onlyA") or en.get("onlyB"):
                        bits.append("ModsConfig 已启用扩展：仅本机 {}；仅对方 {}".format(
                            _nm_list(en.get("onlyA")), _nm_list(en.get("onlyB"))))
                    dlc_info_text = (
                        "双方拥有的官方 DLC 不完全一致" +
                        ("（{}）".format("；".join(bits)) if bits else "") + "。\n" +
                        (res.get("dlcNote") or DLC_INFO_NOTE))
                else:
                    fv = sess.get("final_validation") or {}
                    di = fv.get("dlc_info") if isinstance(fv, dict) else None
                    auto_di = auto_res.get("dlc_info") if isinstance(auto_res, dict) else None
                    if isinstance(di, dict) and di.get("mismatch"):
                        def _row_names(rows):
                            return "、".join(str(x.get("name") or x.get("pkg") or "")
                                             for x in (rows or []) if isinstance(x, dict)
                                             and (x.get("name") or x.get("pkg"))) or "无"
                        bits = []
                        if di.get("only_local") or di.get("only_peer"):
                            bits.append("仅本机拥有：{}；仅对方拥有：{}".format(
                                _row_names(di.get("only_local")), _row_names(di.get("only_peer"))))
                        if di.get("enabled_only_local") or di.get("enabled_only_peer"):
                            bits.append("ModsConfig 已启用扩展：仅本机 {}；仅对方 {}".format(
                                _row_names([{"name": x} for x in (di.get("enabled_only_local") or [])]),
                                _row_names([{"name": x} for x in (di.get("enabled_only_peer") or [])])))
                        dlc_info_text = (
                            "双方拥有的官方 DLC 不完全一致" +
                            ("（{}）".format("；".join(bits)) if bits else "") + "。\n" +
                            (di.get("note") or DLC_INFO_NOTE))
                    elif isinstance(auto_di, dict) and auto_di.get("note"):
                        dlc_info_text = "双方拥有的官方 DLC 不完全一致。\n{}".format(
                            auto_di.get("note") or DLC_INFO_NOTE)
            except Exception:
                dlc_info_text = ""
            self.verify_dlc_box.visible = bool(dlc_info_text)
            self.verify_dlc_detail.value = dlc_info_text

            # 重复 PackageId / 连带依赖问题已自动处理：仅作中性提示，不计入失败或未处理
            auto_resolved = sess.get("auto_resolved")
            if not isinstance(auto_resolved, list) or not auto_resolved:
                auto_resolved = auto_res.get("auto_resolved") or []
            auto_resolved = [x for x in auto_resolved
                             if isinstance(x, dict) and x.get("pkg")]
            auto_info_text = ""
            if auto_resolved:
                names = []
                for x in auto_resolved:
                    nm = clean_display_name(x.get("name")) or x.get("pkg") or "未命名"
                    if nm not in names:
                        names.append(nm)
                auto_info_text = (
                    "已自动处理 {} 个重复 PackageId：{}。\n"
                    "已保留与目标环境内容一致的副本，多余副本已完整备份并移出 Mod 扫描目录，"
                    "因重复副本导致的依赖缺失已一并自动满足；无需手动处理，不影响本次对齐结果。".format(
                        len(auto_resolved), "、".join(names)))
            self.verify_auto_box.visible = bool(auto_info_text)
            self.verify_auto_detail.value = auto_info_text

            def _auto_stats_line():
                return ("成功安装 {} · 自动启用 {} · 加载顺序调整 {} · 自动配置失败 {} · 未处理 {}".format(
                    int(auto_res.get("installed_count") or 0),
                    int(auto_res.get("auto_enabled_count") or 0),
                    int(auto_res.get("order_adjusted_count") or 0),
                    len(auto_failed_raw),
                    len(pending_raw)))

            def _config_notice():
                return "配置已写入，启动或重启游戏后生效。"

            if ok:
                status_txt, status_color = "通过 ✔", C["green"]
                self.verify_banner.bgcolor = C["green_soft"]
                self.verify_icon_holder.bgcolor = C["green_soft"]
                self.verify_icon_holder.content = ft.Icon(ft.Icons.VERIFIED, size=20,
                                                           color=C["green"])
                self.verify_status_text.value = "对齐成功 · 可以进入游戏"
                self.verify_status_text.color = C["green"]
                self.verify_detail_text.value = (
                    "目标环境：以{}环境为准；双方重新扫描与最终清单核对通过，剩余差异 0 项，未解决问题 0 项。".format(tl))
                if has_auto:
                    self.verify_config_text.value = (
                        "Mod 环境已自动配置完成 · {}\n{}".format(
                            _auto_stats_line(), _config_notice()))
                    self.verify_config_text.color = C["green"]
                else:
                    self.verify_config_text.value = ""
                local_detail = "本机已重新扫描；最终清单与本机一致"
                peer_detail = "最终交换清单一致；双方核对通过"
            else:
                status_txt, status_color = "未通过 ✘", C["red"]
                self.verify_banner.bgcolor = C["red_soft"]
                self.verify_icon_holder.bgcolor = C["red_soft"]
                self.verify_icon_holder.content = ft.Icon(ft.Icons.ERROR_OUTLINE, size=20,
                                                           color=C["red"])
                self.verify_status_text.value = (
                    "部分成功 · 最终验证未通过" if success_n > 0
                    else "同步未完成 · 最终验证未通过")
                self.verify_status_text.color = C["red"]
                self.verify_detail_text.value = "原因：" + "；".join(reasons) + "。请查看失败/未处理项后重试，或返回调整方案。"
                if has_auto:
                    partial = (auto_res.get("status") == "partial"
                               or int(auto_res.get("auto_enabled_count") or 0) > 0
                               or success_n > 0)
                    headline = "Mod 环境部分配置完成" if partial else "Mod 环境自动配置未完成"
                    notice = (_config_notice() if auto_res.get("config_ok")
                              else "配置未写入，原 ModsConfig.xml 保持不变。")
                    self.verify_config_text.value = "{} · {}\n{}".format(
                        headline, _auto_stats_line(), notice)
                    self.verify_config_text.color = C["orange"] if partial else C["red"]
                else:
                    self.verify_config_text.value = ""
                local_detail = "本机已重新扫描；" + ("；".join(reasons) if reasons else "最终清单未通过")
                peer_detail = "最终交换清单未完全一致；" + ("；".join(reasons) if reasons else "请查看差异")
            for st, dt, detail in (
                (self.verify_host_status, self.verify_host_detail,
                 local_detail if local_is_host else peer_detail),
                (self.verify_guest_status, self.verify_guest_detail,
                 peer_detail if local_is_host else local_detail),
            ):
                st.value = status_txt
                st.color = status_color
                dt.value = detail
                dt.color = C["text2"] if ok else C["red"]
            self.verify_diff_text.value = str(n_diff)
            self.verify_diff_text.color = C["green"] if n_diff == 0 else C["red"]
            self.verify_unresolved_text.value = str(problem_n)
            self.verify_unresolved_text.color = C["green"] if problem_n == 0 else C["red"]
            self.verify_files_text.value = "发送 {} · 接收 {} · 耗时 {} 秒".format(
                int(sess.get("files_sent") or 0), int(sess.get("files_received") or 0),
                int(sess.get("elapsed") or 0))

            # 结果统计
            self.result_success_text.value = str(success_n)
            self.result_success_text.color = C["green"] if success_n else C["text2"]
            self.result_failed_text.value = str(failed_n)
            self.result_failed_text.color = C["red"] if failed_n else C["green"]
            self.result_skipped_text.value = str(skipped_n)
            self.result_skipped_text.color = C["orange"] if skipped_n else C["green"]
            self.result_extra_text.value = str(extra_n)
            self.result_extra_text.color = C["text"] if extra_n else C["text3"]
            auto_cleared_n = len(auto_resolved)
            self.result_duplicate_auto_text.value = str(auto_cleared_n)
            self.result_duplicate_auto_text.color = C["primary"] if auto_cleared_n else C["text3"]

            # 失败 Mod：名称 + 可理解的原因 + PackageId / 是否可重试（独立列，不污染名称/原因文本）
            failed_rows = []
            for f in merged_failed:
                if not isinstance(f, dict):
                    continue
                nm = f.get("name") or f.get("pkg") or "未知 Mod"
                pkg = str(f.get("pkg") or "").strip()
                reason = self._friendly_reason(f.get("error") or f.get("reason"))
                meta_parts = []
                if pkg:
                    meta_parts.append("PackageId：{}".format(pkg))
                if "retryable" in f:
                    meta_parts.append("可重试" if f.get("retryable") else "需手动处理后重试")
                failed_rows.append(self._result_issue_row(
                    nm, reason, C["red"], " · ".join(meta_parts)))
            if not failed_rows and failed_n:
                failed_rows.append(self._result_issue_row(
                    "失败项（{} 个）".format(failed_n),
                    "未返回具体名称，请展开「详细验证结果」查看", C["red"]))
            self.result_failed_list.controls = failed_rows
            self.result_failed_title.value = "失败的 Mod（{}）".format(failed_n)
            self.result_failed_box.visible = failed_n > 0

            # 跳过 / 未处理：列出名称与原因
            skipped_rows = []
            for it in skipped:
                nm = it.get("name") or "未处理项"
                reason = str(it.get("reason") or "未自动处理").strip()
                if len(reason) > 110:
                    reason = reason[:110] + "…"
                skipped_rows.append(self._result_issue_row(nm, reason, C["orange"]))
            if not skipped_rows and skipped_n:
                skipped_rows.append(self._result_issue_row(
                    "未处理项（{} 个）".format(skipped_n),
                    "未返回具体名称，请展开「详细验证结果」查看", C["orange"]))
            self.result_skipped_list.controls = skipped_rows
            self.result_skipped_title.value = "未处理 / 跳过的项目（{}）".format(skipped_n)
            self.result_skipped_box.visible = skipped_n > 0

            if extra_n:
                names = []
                for x in extra_plan[:8]:
                    if isinstance(x, dict):
                        names.append(clean_display_name(x.get("name")) or x.get("pkg") or "未命名")
                suffix = " 等 {} 个".format(extra_n) if extra_n > len(names) else ""
                self.result_extra_detail.value = (
                    "已停用并保留本地文件：{}（不删除）".format(
                        "、".join(names) + suffix if names else "{} 个额外 Mod".format(extra_n)))
                self.result_extra_detail.visible = True
            else:
                self.result_extra_detail.visible = False

            self.verify_actions.visible = not ok
            self.result_details_head.visible = True
            self._refresh_result_details()
        except Exception:
            pass

    def apply_theme(self, old_palette=None, new_palette=None) -> None:
        """V4.3 全局主题切换：原地更换颜色，保留当前任务与所有输入状态"""
        try:
            new_palette = dict(new_palette or UIK.palette())
            if hasattr(self, "C") and isinstance(self.C, dict):
                self.C.clear()
                self.C.update(new_palette)
            else:
                self.C = dict(new_palette)
            if self.mod_table is not None:
                try:
                    if isinstance(self.mod_table.C, dict):
                        self.mod_table.C.clear()
                        self.mod_table.C.update(new_palette)
                    else:
                        self.mod_table.C = dict(new_palette)
                except Exception:
                    pass
            if old_palette is not None:
                roots = [self.container]
                try:
                    dlg = getattr(self.mod_table, "_detail_dlg", None) if self.mod_table is not None else None
                    if dlg is not None:
                        roots.append(dlg)
                except Exception:
                    pass
                UIK.recolor_tree(roots, old_palette, new_palette)
            self._refresh_role_style()
            self._refresh_collab_styles()
            self._refresh_direction_style()
            self._refresh_port_hints()
            if self.sync_plan is not None:
                self._refresh_plan_panel(self.sync_plan)
            if self.sync_result is not None:
                self._refresh_result_verify(self.result or {}, self.sync_result or {})
            else:
                self._refresh_verify_running()
                self._refresh_local_mod_list()
            self._update_overview()
            self._refresh_result_details()
            self._refresh_wizard()
            try:
                self.page.update()
            except Exception:
                pass
        except Exception:
            pass

    def _on_show_paths_change(self, e) -> None:
        """纯界面开关同步（不参与比对算法，仅决定报告是否显示完整路径）"""
        try:
            self.show_paths.value = bool(e.control.value)
        except Exception:
            pass

    # ---------------- 差异分类渲染（纯展示，只读 compare() 的结果） ----------------
    @staticmethod
    def _fmt_names(lst) -> str:
        out = []
        for x in (lst or []):
            if isinstance(x, dict):
                out.append(str(x.get("name") or x.get("id") or x.get("pkg") or x))
            else:
                out.append(str(x))
        return "、".join(out) or "无"

    def _clear_diff(self, placeholder: bool = True) -> None:
        try:
            if getattr(self, "diff_view", None) is not None:
                self.diff_view.controls.clear()
                self.diff_view.visible = False
            if getattr(self, "diff_empty", None) is not None:
                self.diff_empty.visible = placeholder
        except Exception:
            pass

    def _diff_group(self, title, color, rows, total, limit=8):
        """差异分类卡片：浅色语义底 + 左侧色条，标题用主文字色，条数用语义色强调"""
        C = self.C
        soft = C["inner"]
        if color == C["red"]:
            soft = C["red_soft"]
        elif color == C["orange"]:
            soft = C["orange_soft"]
        elif color == C["green"]:
            soft = C["green_soft"]
        items = [ft.Row([
            ft.Container(width=3, height=12, bgcolor=color, border_radius=2),
            ft.Text(title, size=12.5, weight=ft.FontWeight.W_600, color=C["text"]),
            ft.Container(expand=True),
            ft.Text("{} 项".format(total), size=11.5, color=color, weight=ft.FontWeight.W_500),
        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)]
        for r in rows[:limit]:
            items.append(ft.Text(r, selectable=True,
                                 style=ft.TextStyle(size=11.5, color=C["text2"],
                                                    font_family=FONT_MONO, height=1.35)))
        if total > limit:
            items.append(ft.Text("… 还有 {} 项，详见 HTML / TXT 报告".format(total - limit),
                                 size=11, color=C["text3"]))
        return ft.Container(
            content=ft.Column(items, spacing=6,
                              horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor=soft, border_radius=UIK.RADIUS["control"],
            padding=ft.padding.symmetric(10, 12),
        )

    def _render_diff(self, res) -> None:
        """把 compare() 结果按类别渲染成卡片区（不改动 res 中任何数据）"""
        try:
            C = self.C
            controls = []
            checks = res.get("checks") or []
            bad = [c for c in checks if not c.get("ok")]
            if res.get("ok"):
                controls.append(ft.Container(
                    content=ft.Row([
                        ft.Icon(ft.Icons.CHECK_CIRCLE_OUTLINE, size=18, color=C["green"]),
                        ft.Text("两侧一致：Mod、版本、文件内容与加载顺序全部相同",
                                size=13, weight=ft.FontWeight.W_600, color=C["green"]),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    bgcolor=C["green_soft"], border_radius=8,
                    padding=ft.padding.symmetric(10, 14)))
            else:
                controls.append(ft.Container(
                    content=ft.Row([
                        ft.Icon(ft.Icons.ERROR_OUTLINE, size=18, color=C["red"]),
                        ft.Text("存在差异：{} 项检查未通过（见下方分类）".format(len(bad)),
                                size=13, weight=ft.FontWeight.W_600, color=C["red"]),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    bgcolor=C["red_soft"], border_radius=8,
                    padding=ft.padding.symmetric(10, 14)))

            chips = []
            for c in checks:
                ok = bool(c.get("ok"))
                chips.append(UIK.badge(
                    c.get("label") or c.get("key") or "",
                    color=C["green"] if ok else C["red"],
                    bg=C["green_soft"] if ok else C["red_soft"],
                    icon=ft.Icons.CHECK if ok else ft.Icons.CLOSE,
                    size=11.5,
                ))
            if res.get("dlcMismatch"):
                chips.append(UIK.badge(
                    "官方 DLC（仅信息）",
                    color=C["primary"], bg=C["primary_soft"],
                    icon=ft.Icons.INFO_OUTLINE, size=11.5,
                ))
            if chips:
                controls.append(ft.Row(chips, spacing=6, wrap=True, run_spacing=6))

            onlyA = res.get("onlyA") or []
            onlyB = res.get("onlyB") or []
            verDiff = res.get("verDiff") or []
            contentDiff = res.get("contentDiff") or []
            srcDiff = res.get("srcDiff") or []
            order = res.get("order") or {}
            moved = order.get("moved") or []
            invs = order.get("inversions") or []
            struct = res.get("struct") or []

            role_self = "房主" if getattr(self, "role", "host") == "host" else "好友"
            role_peer = "好友" if role_self == "房主" else "房主"
            if onlyA:
                rows = ["{}  {}  [{}]".format(r.get("name", ""), r.get("ver") or "",
                                             r.get("src") or "-") for r in onlyA]
                controls.append(self._diff_group(
                    "仅{}拥有（本机，{}缺少）".format(role_self, role_peer), C["orange"], rows, len(onlyA)))
            if onlyB:
                rows = ["{}  {}  [{}]".format(r.get("name", ""), r.get("ver") or "",
                                             r.get("src") or "-") for r in onlyB]
                controls.append(self._diff_group(
                    "仅{}拥有（对方，{}缺少）".format(role_peer, role_self), C["orange"], rows, len(onlyB)))
            if verDiff:
                rows = ["{}  本机 {} / 对方 {}".format(r.get("name", ""), r.get("va") or "-",
                                                    r.get("vb") or "-") for r in verDiff]
                controls.append(self._diff_group("版本不同", C["red"], rows, len(verDiff)))
            if contentDiff:
                rows = []
                for r in contentDiff:
                    rows.append("{}  新增 {} / 删除 {} / 修改 {} 个文件（本机 {} 个 · 对方 {} 个）".format(
                        r.get("name", ""), len(r.get("added") or []), len(r.get("removed") or []),
                        len(r.get("changed") or []), r.get("countA", "-"), r.get("countB", "-")))
                controls.append(self._diff_group("文件内容不同", C["red"], rows, len(contentDiff)))
            if moved:
                rows = []
                for r in moved:
                    try:
                        shift = int(r.get("shift") or 0)
                    except Exception:
                        shift = 0
                    pos = ("前移 {} 位".format(shift) if shift > 0 else
                           ("后移 {} 位".format(-shift) if shift < 0 else "位置不同"))
                    rows.append("{}  本机第 {} 位 → 对方第 {} 位（{}）".format(
                        r.get("name", ""), r.get("idxA", "-"), r.get("idxB", "-"), pos))
                controls.append(self._diff_group("加载顺序不同（仅比较双方共有的 Mod）",
                                                 C["orange"], rows, len(moved)))
            if invs:
                rows = ["[{}] {} 应排在 {} 之前".format("对方" if r.get("side") == "B" else "本机",
                                                   r.get("name", ""), r.get("depName", ""))
                        for r in invs]
                controls.append(self._diff_group("依赖加载逆序", C["red"], rows, len(invs)))
            missing_list = res.get("missingOrCorrupt") or []
            dups_inst = res.get("duplicatesInstalled") or []
            deps_missing = res.get("depsMissing") or []
            handled_struct_kinds = {"同 ID 多来源"}
            miss_rows = []
            for m in missing_list:
                who = "对方" if m.get("side") == "B" else "本机"
                miss_rows.append("[{}][{}] {}：{}".format(
                    who, m.get("kind") or "缺失", m.get("name") or m.get("pkg") or "",
                    m.get("reason") or ""))
            if miss_rows:
                handled_struct_kinds.update({"缺失目录", "结构"})
            else:
                for s in struct:
                    if s.get("kind") in ("缺失目录", "结构"):
                        nm = (s.get("name") or "").strip()
                        tx = (s.get("text") or s.get("kind") or "").strip()
                        miss_rows.append("{}：{}".format(nm, tx) if nm else tx)
            if miss_rows:
                controls.append(self._diff_group("文件缺失或损坏", C["red"], miss_rows, len(miss_rows)))

            dup_rows = []
            for r in srcDiff:
                fa = self._fmt_names(sorted({x.get("src") for x in (r.get("a") or []) if x.get("src")}))
                fb = self._fmt_names(sorted({x.get("src") for x in (r.get("b") or []) if x.get("src")}))
                dup_rows.append("{}  本机[{}] / 对方[{}]".format(r.get("name", ""), fa, fb))
            for d in dups_inst:
                who = "对方" if d.get("side") == "B" else "本机"
                dup_rows.append("[{}] {}（{}）有 {} 份安装".format(
                    who, d.get("pkg") or "", d.get("pkg") or "", d.get("count") or 0))
            if not dup_rows:
                for s in struct:
                    if s.get("kind") == "同 ID 多来源":
                        nm = (s.get("name") or "").strip()
                        tx = (s.get("text") or s.get("kind") or "").strip()
                        dup_rows.append("{}：{}".format(nm, tx) if nm else tx)
            if dup_rows:
                controls.append(self._diff_group("重复 Mod（同 PackageId 多来源/多份安装）",
                                                 C["red"], dup_rows, len(dup_rows)))
            if deps_missing:
                rows = []
                for d in deps_missing:
                    who = "对方" if d.get("side") == "B" else "本机"
                    rows.append("[{}] {} 需要依赖 {}（{}）".format(
                        who, d.get("name") or d.get("pkg") or "", d.get("dep") or "",
                        d.get("reason") or "依赖缺失"))
                controls.append(self._diff_group("依赖缺失", C["red"], rows, len(rows)))
            other_struct = [s for s in struct if s.get("kind") not in handled_struct_kinds]
            if other_struct:
                rows = []
                for s in other_struct:
                    nm = (s.get("name") or "").strip()
                    tx = (s.get("text") or s.get("kind") or "").strip()
                    rows.append("{}：{}".format(nm, tx) if nm else tx)
                controls.append(self._diff_group("其他结构提示", C["red"], rows, len(other_struct)))

            dlc = res.get("dlc") or {}
            game = res.get("game") or {}
            ins = dlc.get("installed") or {}
            en = dlc.get("enabled") or {}
            extra = []
            ga, gb = game.get("a"), game.get("b")
            fa = ga.get("version") if isinstance(ga, dict) else ga
            fb = gb.get("version") if isinstance(gb, dict) else gb
            if fa or fb:
                extra.append("游戏版本：本机 {} / 对方 {}".format(fa or "未知", fb or "未知"))
            dlc_name_map = {}
            for _g in (ga, gb):
                if isinstance(_g, dict):
                    for _d in (_g.get("dlcs") or []):
                        if isinstance(_d, dict) and _d.get("pkg"):
                            dlc_name_map[str(_d.get("pkg")).lower()] = _d.get("name") or _d.get("pkg")
            if ins.get("onlyA") or ins.get("onlyB") or ins.get("ver"):
                def _dn(pkgs):
                    return "、".join(dlc_name_map.get(str(x).lower(), str(x))
                                     for x in (pkgs or [])) or "无"
                ver_txt = "、".join("{}（本机 {} / 对方 {}）".format(
                    v.get("name") or v.get("pkg") or "", v.get("va") or "-", v.get("vb") or "-")
                    for v in (ins.get("ver") or [])) or "无"
                extra.append("已安装 DLC 差异：仅本机 {} ｜ 仅对方 {} ｜ 版本不同 {}".format(
                    _dn(ins.get("onlyA")), _dn(ins.get("onlyB")), ver_txt))
            if en.get("onlyA") or en.get("onlyB"):
                extra.append("已启用 DLC 差异：仅本机 {} ｜ 仅对方 {}".format(
                    self._fmt_names(en.get("onlyA")), self._fmt_names(en.get("onlyB"))))
            if res.get("dlcMismatch"):
                extra.append(res.get("dlcNote") or DLC_INFO_NOTE)
            if extra:
                title = ("游戏版本与官方 DLC（DLC 差异仅信息提示，不影响 Mod 对齐）"
                         if res.get("dlcMismatch") else "游戏版本与官方 DLC")
                controls.append(self._diff_group(title, C["text2"], extra, len(extra),
                                                 limit=len(extra)))

            self.diff_view.controls = controls
            self.diff_view.visible = bool(controls)
            self.diff_empty.visible = False
        except Exception:
            try:
                self.diff_view.visible = False
            except Exception:
                pass

    # ---------------- 交互 ----------------
    def _set_role(self, value: str) -> None:
        if self._busy:
            self._toast("任务进行中，请先停止再切换连接方式")
            return
        if value not in ("host", "guest"):
            return
        # 切换连接身份前关闭已保留的隧道，避免旧代理端口/节点身份继续占用
        self._cancel_prewarm()
        if self._tunnel_live_matches(self._tunnel_live_sig) or bool(getattr(self._tunnel, "running", False)):
            self._stop_tunnel("切换对齐身份")
        self.role = value
        self._collab_mode = value
        self._collab_selected = value
        self._page_mode = "sync"
        self._wait_override = ""
        self.settings["role"] = value
        self._save_settings()
        self.host_panel.visible = value == "host"
        self.guest_panel.visible = value == "guest"
        if value == "guest":
            self._apply_guest_autofill(force=True)
        self._refresh_role_style()
        self._refresh_port_hints()
        self._refresh_wizard()
        self._schedule_prewarm_tunnel(0.35)
        try:
            self.page.update()
        except Exception:
            pass

    def _refresh_role_style(self) -> None:
        for tab, val in ((self.tab_host, "host"), (self.tab_guest, "guest")):
            UIK.style_segment(tab, self.role == val, enabled=True)

    def _refresh_collab_styles(self) -> None:
        """入口卡片：默认全部中性；只有用户主动选中的那一项显示蓝色强调。"""
        C = self.C
        refs = getattr(self, "_collab_refs", None) or {}
        selected = self._collab_selected or ""
        for key, ref in refs.items():
            try:
                is_sel = bool(selected) and selected == key
                card = ref["card"]
                card.data = "selected" if is_sel else ""
                card.bgcolor = C["primary_soft"] if is_sel else C["panel"]
                card.border = ft.border.all(1, C["primary"] if is_sel else C["line"])
                ref["icon_box"].bgcolor = C["primary_soft"] if is_sel else C["inner"]
                ref["icon"].color = C["primary"] if is_sel else C["text2"]
                ref["title"].color = C["accent_text"] if is_sel else C["text"]
                ref["chevron"].color = C["primary"] if is_sel else C["text3"]
            except Exception:
                pass

    def _regen_pair(self) -> None:
        self.pair = _pair_code()
        self.pair_text.value = self.pair
        self._schedule_prewarm_tunnel(0.2)
        self.page.update()

    def _copy(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        ok = False
        try:
            self.page.set_clipboard(text)
            ok = True
        except Exception:
            ok = False
        if not ok:
            try:
                subprocess.run(["clip"], input=text.encode("utf-8"),
                               creationflags=CREATE_NO_WINDOW, check=False)
                ok = True
            except Exception:
                ok = False
        self._toast("已复制：{}".format(text) if ok else "复制失败，请手动选中")

    def _toast(self, msg: str) -> None:
        try:
            self._toast_cb(msg)
        except Exception:
            try:
                self.page.open(ft.SnackBar(ft.Text(msg, size=13, color=self.C["text"]),
                                           bgcolor=self.C["inner"], duration=2200))
            except Exception:
                pass

    def _pick(self, name: str, target) -> None:
        try:
            if self._picker is None:
                self._picker = ft.FilePicker(on_result=self._on_pick_result)
                self.page.overlay.append(self._picker)
                self.page.update()
            self._pick_target = (name, target)
            if name == "modsconfig":
                self._picker.pick_files(dialog_title="选择 ModsConfig.xml",
                                        file_type=ft.FilePickerFileType.CUSTOM,
                                        allowed_extensions=["xml"], allow_multiple=False)
            else:
                self._picker.get_directory_path(dialog_title="选择目录")
        except Exception as e:
            self._toast("系统选择框不可用（{}），请直接粘贴路径".format(e))

    def _on_pick_result(self, e) -> None:
        if not self._pick_target:
            return
        name, target = self._pick_target
        path = getattr(e, "path", "") or ""
        if not path and getattr(e, "files", None):
            path = e.files[0].path
        if path:
            target.value = path
            self.page.update()
            self._save_paths(quiet=True)

    def _auto_detect(self, quiet: bool = False) -> None:
        try:
            info = detect_paths()
        except Exception as e:
            if not quiet:
                self._toast("自动探测失败：{}".format(e))
            return
        if info.get("modsconfig"):
            self.mc_path.value = info["modsconfig"]
        if info.get("workshop"):
            self.ws_path.value = info["workshop"]
        if info.get("mods"):
            self.mods_path.value = info["mods"]
        # 记录自动探测得到的附加信息（仅当路径仍为探测结果时使用，避免手动改路径后串台）
        self.settings["game_dir"] = info.get("game_dir") or ""
        self.settings["workshop_extra"] = list(info.get("workshop_extra") or [])
        self.settings["mods_extra"] = list(info.get("mods_extra") or [])
        self.settings["detected_mods"] = info.get("mods") or ""
        self.settings["detected_workshop"] = info.get("workshop") or ""
        self.settings["detected_modsconfig"] = info.get("modsconfig") or ""
        tips = []
        if not info.get("workshop"):
            tips.append("没找到创意工坊目录（可手动选 steamapps\\workshop\\content\\294100）")
        if not info.get("mods"):
            tips.append("没找到本地 Mods 目录")
        if info.get("notes"):
            tips.extend(info["notes"])
        self.path_note.value = "；".join(tips) if tips else "路径已自动填好，可手动修改。"
        try:
            self.page.update()
        except Exception:
            pass
        if not quiet:
            self._save_paths(quiet=True)

    def _paths(self) -> dict:
        p = {
            "modsconfig": (self.mc_path.value or "").strip(),
            "workshop": (self.ws_path.value or "").strip(),
            "mods": (self.mods_path.value or "").strip(),
        }
        # game_dir 与附加 Mods 目录只在路径仍与自动探测结果一致时附加，
        # 避免手动改成别的目录（或多端测试环境）时误扫本机游戏目录。
        detected_ok = (p["workshop"] == (self.settings.get("detected_workshop") or "")
                       and p["mods"] == (self.settings.get("detected_mods") or ""))
        gd = derive_game_dir({"workshop": p["workshop"], "mods": p["mods"]})
        if not gd and detected_ok:
            cand = (self.settings.get("game_dir") or "").strip()
            if cand and os.path.isdir(cand):
                gd = cand
        if gd and os.path.isdir(gd):
            p["game_dir"] = gd
        if detected_ok:
            ws_extras = [x for x in (self.settings.get("workshop_extra") or [])
                         if x and os.path.isdir(x)]
            if ws_extras:
                p["workshop_extra"] = ws_extras
            extras = [x for x in (self.settings.get("mods_extra") or []) if x and os.path.isdir(x)]
            if extras:
                p["mods_extra"] = extras
        return p

    def _save_paths(self, quiet: bool = False) -> None:
        p = self._paths()
        self.settings.update(p)
        self.settings["remember"] = bool(self.remember.value)
        self._save_settings()
        if not quiet:
            self._toast("路径已记住")

    def _clear_log(self) -> None:
        self._log_lines.clear()
        self.log_view.controls.clear()
        self.page.update()

    def _open_dir(self) -> None:
        try:
            os.startfile(self.report_dir)      # noqa: S606  (Windows)
        except Exception as e:
            self._toast("打不开目录：{}".format(e))

    def _open_report(self, kind: str) -> None:
        p = (self.reports or {}).get(kind)
        if not p or not os.path.isfile(p):
            self._toast("报告文件不存在")
            return
        try:
            os.startfile(p)                    # noqa: S606
        except Exception as e:
            self._toast("打不开报告：{}".format(e))

    def _copy_summary(self) -> None:
        txt = (self.reports or {}).get("txtText") or ""
        if txt:
            self._copy(txt)
        else:
            self._toast("还没有生成报告")

    # ---------------- 五阶段进度（纯界面状态展示） ----------------
    def _stage_reset(self) -> None:
        for key, _t in STAGE_DEFS:
            self._stage_state[key] = "waiting"
            self._style_stage(key, "waiting", "")
        try:
            self.stage_detail_title.value = "准备中…"
            self.stage_detail_info.value = ""
            self.stage_detail_action.value = ""
            self.progress.visible = False
            self.progress.value = 0
            self.progress_text.visible = False
            self.progress_text.value = ""
        except Exception:
            pass

    def _style_stage(self, key: str, state: str, detail=None) -> None:
        try:
            self._stage_state[key] = state
            row = self.stage_rows.get(key)
            if not row:
                return
            label, ckey = STAGE_STATE.get(state, STAGE_STATE["waiting"])
            color = self.C.get(ckey, self.C["text3"])
            row["dot"].bgcolor = color
            row["state"].value = label
            row["state"].color = color
            row["title"].color = (self.C["text"] if state in ("running", "done", "warning", "failed", "cancelled")
                                  else self.C["text2"])
            if detail is not None:
                row["detail"].value = detail
        except Exception:
            pass

    def _stage_update(self, key: str, state: str, detail=None, update: bool = True) -> None:
        self._style_stage(key, state, detail)
        if update:
            try:
                self.page.update()
            except Exception:
                pass

    def _stage_detail(self, title=None, info=None, action=None, pct=None, pct_text=None,
                      update: bool = True, indeterminate: bool = False) -> None:
        try:
            if title is not None:
                self.stage_detail_title.value = title
            if info is not None:
                self.stage_detail_info.value = info
            if action is not None:
                self.stage_detail_action.value = action
            if indeterminate:
                # 无法精确计算百分比的阶段：显示动态不确定进度，而不是沿用旧百分比或伪造数字
                self.progress.visible = True
                self.progress.value = None
            elif pct is not None:
                self.progress.visible = True
                self.progress.value = max(0.0, min(1.0, float(pct)))
            if pct_text is not None:
                self.progress_text.value = pct_text
                self.progress_text.visible = bool(pct_text)
            if update:
                self.page.update()
        except Exception:
            pass

    def _fail_active_stage(self, msg: str) -> None:
        """对比中止时：把正在执行的阶段标记为失败 / 已取消，后续阶段标记为未执行"""
        text = (str(msg) or "未知错误")
        running = [k for k, _ in STAGE_DEFS if self._stage_state.get(k) == "running"]
        if self._cancel_evt.is_set():
            for k in running:
                self._style_stage(k, "cancelled", "用户手动停止")
            self._stage_detail(title="已停止", info="你手动停止了本次对比；未执行的阶段不会继续。",
                               action="", update=False)
            self.progress.visible = False
            self.progress_text.visible = False
            return
        if not running:
            # 失败已在更早的位置标记（例如阶段 1 扫描失败），这里只更新说明文字
            self._stage_detail(title="对比中止", info=text[:220], action="", update=False)
            self.progress.visible = False
            self.progress_text.visible = False
            return
        for k in running:
            self._style_stage(k, "failed", text[:112])
        seen_fail = False
        for k, _ in STAGE_DEFS:
            st = self._stage_state.get(k)
            if st == "failed":
                seen_fail = True
            elif seen_fail and st == "waiting":
                self._style_stage(k, "skipped", "")
        self._stage_detail(title="对比中止", info=text[:220], action="",
                           update=False)
        self.progress.visible = False
        self.progress_text.visible = False

    # ---------------- 任务生命周期 ----------------
    def _begin_task(self, kind: str) -> bool:
        """在当前没有后台任务时登记新任务：清取消信号、置忙、记录类型；返回 False 表示正忙"""
        with self._task_lock:
            if self._busy:
                return False
            self._cancel_prewarm()
            self._cancel_evt.clear()
            self._busy = True
            self._task_kind = kind
            self._task_thread = None
            return True

    def _start_task_thread(self, target) -> None:
        """登记当前任务线程引用后启动（收尾时只允许该线程复位任务状态）"""
        th = threading.Thread(target=target, daemon=True,
                              name="mod-align-" + (self._task_kind or "task"))
        with self._task_lock:
            self._task_thread = th
        th.start()

    def _end_task(self) -> None:
        """仅由当前任务线程在自己的 finally 中调用：确认任务结束 → 释放资源 → 复位状态 → 恢复界面。
        已被更新任务替代的旧线程不得复位新任务的状态。"""
        cur = threading.current_thread()
        with self._task_lock:
            if self._task_thread is not None and self._task_thread is not cur:
                return
            cancelled = self._cancel_evt.is_set()
            kind = self._task_kind
            # 对比成功且隧道仍真实就绪时保留连接，下一步「开始同步」直接复用，避免二次启动 OpenP2P/二次打洞
            keep = False
            if kind == "compare" and not cancelled and self._keep_tunnel_for_sync:
                keep = bool(self._tunnel_live_matches(self._tunnel_live_sig))
            self._keep_tunnel_for_sync = False
            if keep:
                try:
                    self.log("保留 OpenP2P 隧道用于后续同步（PID {}），避免重复打洞".format(
                        self._tunnel_pid() or "-"))
                except Exception:
                    pass
            else:
                self._stop_tunnel("任务收尾")
            try:
                if kind == "sync" and cancelled and self.sync_result is None:
                    self.sync_plan = None
                    self._wizard_phase = ("scan" if self.sync_policy in ("host", "guest")
                                          else "select")
                    self._sync_error = ""
                    self.sync_cur_text.value = "已停止"
                if kind == "sync" and not cancelled and self._sync_error:
                    self._wizard_phase = "sync"
                self.sync_progress.visible = False
                self.progress.visible = False
                self.progress_text.visible = False
            except Exception:
                pass
            self._task_thread = None
            self._task_kind = ""
            self._busy = False
            try:
                self._progress(None)
            except Exception:
                pass
            if cancelled:
                self._status("已停止", self.C["text2"])
            try:
                self._update_overview()
                self._refresh_action_state()
                self._refresh_wizard()
            except Exception:
                pass
            try:
                self.page.update()
            except Exception:
                pass

    # ---------------- 扫描 ----------------
    def _on_scan(self) -> None:
        if not self._begin_task("scan"):
            self._toast("正在忙，请稍候")
            return
        # 本地重新扫描不依赖隧道；先关闭空闲保留连接，避免端口/进程残留
        if self._tunnel_live_matches(self._tunnel_live_sig) or bool(getattr(self._tunnel, "running", False)):
            self._stop_tunnel("重新扫描本机 Mod")
        self._wait_override = ""
        self._wizard_phase = "scan"
        self._local_scan_state = "scanning"
        self._local_scan_message = ""
        self._local_scan_progress_base = ""
        self._scan_subphase = ""
        self._ui_last_activity = time.time()
        self._local_anomaly_expanded = False
        self._clear_diff()
        if self.mod_table is not None:
            try:
                self.mod_table.clear()
            except Exception:
                pass
        self._stage_reset()
        self._hide_scan_diag()
        self._style_stage("scan", "running", "准备中…")
        self._stage_detail(title="正在扫描本机 Mod", info="准备读取 ModsConfig.xml…",
                           action="", pct=0.0, pct_text="准备中", update=False)
        self._set_local_scan_progress(0.0, "准备读取 ModsConfig.xml…", True)
        self._status("准备扫描…", self.C["orange"])
        self._update_overview()
        self._refresh_action_state()
        self._refresh_wizard()
        self.page.update()
        self._start_task_thread(self._scan_worker)

    def _scan_worker(self, from_compare: bool = False) -> None:
        try:
            _check_cancel(self._cancel_evt)
            self._scan_run()
            _check_cancel(self._cancel_evt)
        except TaskCancelled:
            # 扫描被用户停止：Cancelled 是正常中止，不算失败，不弹错误提示
            self._style_stage("scan", "cancelled", "用户手动停止")
            self._stage_detail(title="已停止", info="你手动停止了本次扫描；未完成的扫描不会继续。",
                               action="", update=False)
            self.progress.visible = False
            self.progress_text.visible = False
            self._local_scan_state = "cancelled"
            self._local_scan_message = "你手动停止了本次扫描"
            self._set_local_scan_progress(None)
            if from_compare:
                raise
            self._status("已停止", self.C["text2"])
            self.log("扫描已取消")
        except ScanError as e:
            self._style_stage("scan", "failed", str(e)[:112])
            self._stage_detail(title="扫描失败", info=str(e), action="", update=False)
            self.progress.visible = False
            self.progress_text.visible = False
            self._local_scan_state = "failed"
            self._local_scan_message = str(e)
            self._set_local_scan_progress(None)
            if from_compare:
                raise
            self._status("扫描失败", self.C["red"])
            self.log("扫描失败：{}".format(e))
            self._toast(str(e))
        except Exception as e:
            self._style_stage("scan", "failed", str(e)[:112])
            self._stage_detail(title="扫描失败", info=str(e), action="", update=False)
            self.progress.visible = False
            self.progress_text.visible = False
            self._local_scan_state = "failed"
            self._local_scan_message = str(e)
            self._set_local_scan_progress(None)
            if from_compare:
                raise
            self._status("扫描失败", self.C["red"])
            self.log("扫描异常：{}".format(e))
            self._toast("扫描异常：{}".format(e))
        finally:
            if not from_compare:
                self._end_task()

    def _on_auto_fix_duplicates(self) -> None:
        """对齐前扫描发现重复 PackageId 时，一键备份并移出多余副本后重新扫描。"""
        if self._busy:
            self._toast("正在处理中，请稍候")
            return
        man = self.manifest or {}
        rep = man.get("scanReport") or {}
        tot = rep.get("totals") or {}
        dups = int(tot.get("duplicates") or 0)
        if dups <= 0:
            self._toast("当前扫描结果中没有重复 PackageId 项")
            self._update_overview()
            try:
                self.page.update()
            except Exception:
                pass
            return
        if not self._begin_task("dedup"):
            self._toast("正在忙，请稍候")
            return
        self._cancel_evt.clear()
        self._local_anomaly_expanded = False
        self._status("正在自动解决重复项…", self.C["orange"])
        self._set_local_scan_progress(0.05, "正在准备备份并整理重复 PackageId 副本…", True)
        self.log("开始自动解决重复项：发现 {} 组重复 PackageId".format(dups))
        self._update_overview()
        self._refresh_action_state()
        self.page.update()
        self._start_task_thread(self._dedup_worker)

    def _dedup_worker(self) -> None:
        try:
            _check_cancel(self._cancel_evt)
            man = self.manifest or {}
            rep = man.get("scanReport") or {}
            groups = rep.get("duplicates") or []
            pkgs = []
            meta = {}
            seen = set()
            for g in groups:
                raw = str(g.get("pkg") or "").strip()
                p = raw.lower()
                if not p or p in seen:
                    continue
                seen.add(p)
                pkgs.append(p)
                meta[p] = {"name": str(g.get("name") or raw), "contentHash": ""}
            if not pkgs:
                self._set_local_scan_progress(None)
                self._toast("当前扫描结果中没有重复 PackageId 项")
                return
            import mod_config as MC
            backup_dir = os.path.join(
                self._runtime_root, "mod_sync_backups",
                time.strftime("%Y%m%d_%H%M%S") + "_dedup", "mods_dedup")
            self._set_local_scan_progress(0.2, "正在备份并移出多余副本…", True)
            resolved, errors = MC._auto_resolve_duplicate_copies(
                man, meta, pkgs, set(), {}, backup_dir, cancel=self._cancel_evt)
            _check_cancel(self._cancel_evt)
            removed_total = 0
            for r in resolved:
                removed = r.get("removed") or []
                removed_total += len(removed)
                self.log("自动整理重复项 [{}] {}：保留 {}，移出 {} 个多余副本，备份到 {}".format(
                    r.get("pkg") or "", r.get("name") or "", r.get("kept") or "",
                    len(removed), "；".join(r.get("backup") or []) or backup_dir))
            for e in errors:
                self.log("重复项自动处理失败 [{}]：{}".format(
                    e.get("pkg") or "", e.get("reason") or ""))
            if resolved:
                self._set_local_scan_progress(
                    0.65, "已整理 {} 组重复项，正在重新扫描验证…".format(len(resolved)), True)
                self._local_scan_state = "scanning"
                self._scan_run()
                tot2 = ((self.manifest or {}).get("scanReport") or {}).get("totals") or {}
                remain = int(tot2.get("duplicates") or 0)
                if errors:
                    first_err = str((errors[0] or {}).get("reason") or "部分重复项无法安全处理")
                    msg = ("已自动整理 {} 组重复项（移出 {} 个多余副本并已完整备份），"
                           "仍有 {} 项需手动处理：{}").format(
                        len(resolved), removed_total, len(errors), first_err)
                    self._status("重复项已部分处理（{} 项未处理）".format(len(errors)), self.C["orange"])
                elif remain:
                    msg = ("已自动整理 {} 组重复项，但重新扫描后仍发现 {} 组重复，"
                           "请展开异常详情检查路径").format(len(resolved), remain)
                    self._status("仍有 {} 组重复项".format(remain), self.C["orange"])
                else:
                    msg = ("已自动解决 {} 组重复项：移出 {} 个多余副本（已完整备份），"
                           "并已重新扫描验证通过").format(len(resolved), removed_total)
                    self._status("重复项已自动解决", self.C["green"])
                self.log("自动解决重复项完成：{}".format(msg))
                self._toast(msg)
            else:
                self._set_local_scan_progress(None)
                if errors:
                    first_err = str((errors[0] or {}).get("reason") or "无法安全处理重复副本")
                    msg = "未能自动解决重复项：{}".format(first_err)
                else:
                    msg = "没有找到可安全自动处理的重复副本，请展开异常详情查看具体路径"
                self._status("重复项未处理", self.C["orange"])
                self.log(msg)
                self._toast(msg)
                self._update_overview()
            try:
                self.page.update()
            except Exception:
                pass
        except TaskCancelled:
            self._set_local_scan_progress(None)
            self._local_scan_state = "cancelled"
            self.log("自动解决重复项已停止")
            try:
                self._update_overview()
                self.page.update()
            except Exception:
                pass
        except Exception as e:
            self._set_local_scan_progress(None)
            self._status("自动解决重复项失败", self.C["red"])
            self.log("自动解决重复项异常：{}".format(e))
            self._toast("自动解决重复项失败：{}".format(e))
            try:
                self._update_overview()
                self.page.update()
            except Exception:
                pass
        finally:
            self._end_task()

    def _scan_diag_text(self, man: dict) -> str:
        rep = (man or {}).get("scanReport") or {}
        if not rep:
            return ""
        tot = rep.get("totals") or {}
        kind_name = {"workshop": "创意工坊", "mods": "本地 Mods", "data": "游戏 Data"}
        lines = ["扫描诊断（只读）："]
        for r in rep.get("roots") or []:
            lines.append("根目录 [{}] {}{}".format(
                kind_name.get(r.get("kind"), r.get("kind") or "?"),
                r.get("path") or "",
                "" if r.get("exists") else "（不存在）"))
            lines.append("  遍历 {} 个目录 · 发现 Mod 目录 {} · 有效 {} · 无效 {} · 失败 {} · 跳过 {}".format(
                r.get("traversed", 0), r.get("modDirs", 0), r.get("valid", 0),
                r.get("invalid", 0), r.get("failed", 0), r.get("skipped", 0)))
            for nt in (r.get("notes") or [])[:2]:
                lines.append("  注：{}".format(nt))
        lines.append("汇总：{} 个根目录 · 遍历 {} 个目录 · 发现 Mod 目录 {} 个 · 成功识别 {} 个（{} 个唯一 PackageId）".format(
            tot.get("roots", 0), tot.get("traversed", 0), tot.get("modDirs", 0),
            tot.get("valid", 0), tot.get("uniquePackages", 0)))
        lines.append("  启用 {} 项（匹配 {}，缺失 {}）· 未启用 {} · 参与比较 {} · 重复 {} 组（多 {} 份）· 无效 {} · 失败 {} · 跳过 {}".format(
            tot.get("activeRequested", 0), tot.get("activeFound", 0),
            tot.get("activeMissing", 0), tot.get("inactiveValidDirs", 0),
            tot.get("compared", 0), tot.get("duplicates", 0),
            tot.get("duplicateExtra", 0), tot.get("invalid", 0),
            tot.get("failed", 0), tot.get("skipped", 0)))

        def add_block(title, items, maxn, fmt):
            items = items or []
            if not items:
                return
            lines.append(title.format(len(items)))
            for it in items[:maxn]:
                lines.append("  - " + fmt(it))
            if len(items) > maxn:
                lines.append("  … 其余 {} 项已记录在清单诊断数据中".format(len(items) - maxn))

        add_block("失败/异常路径（{}）：", rep.get("errors"), 5,
                  lambda e: "[{}] {} — {}".format(e.get("root_kind") or "?",
                                                 e.get("path") or "", e.get("reason") or ""))
        add_block("无效/不完整 Mod 目录（{}）：", rep.get("invalid"), 5,
                  lambda e: "{} — {}".format(e.get("path") or "", e.get("reason") or ""))
        add_block("重复 PackageId（{} 组）：", rep.get("duplicates"), 5,
                  lambda g: "{} × {}：{}".format(g.get("pkg") or "", g.get("count") or 0,
                                                "；".join(str(x.get("path") or "")
                                                         for x in (g.get("items") or [])[:3])))
        add_block("跳过路径（{}）：", rep.get("skipped"), 6,
                  lambda s: "{} — {}".format(s.get("path") or "", s.get("reason") or ""))
        add_block("告警（{}）：", rep.get("warnings"), 5,
                  lambda w: "{} — {}".format(w.get("path") or "", w.get("note") or ""))
        return "\n".join(lines)

    def _hide_scan_diag(self) -> None:
        try:
            self.scan_diag_view.value = ""
            self.scan_diag_box.visible = False
            self.adv_sub.value = "扫描诊断 · 运行日志（点击展开）"
        except Exception:
            pass

    def _show_scan_diag(self, man: dict, update: bool = True) -> None:
        """更新扫描诊断内容；V4.2 默认收纳在折叠的高级诊断区，不占据主界面"""
        try:
            txt = self._scan_diag_text(man)
            if txt:
                self.scan_diag_view.value = txt
                rep = (man or {}).get("scanReport") or {}
                tot = rep.get("totals") or {}
                self.adv_sub.value = "扫描诊断（有效 {} · 异常 {}）· 运行日志（点击{}）".format(
                    tot.get("valid", 0), int(tot.get("failed") or 0),
                    "收起" if self._adv_expanded else "展开")
                self.scan_diag_box.visible = bool(self._adv_expanded)
                if update:
                    self.page.update()
        except Exception:
            pass

    def _scan_run(self) -> None:
        """执行真实扫描（不改变扫描 / 指纹 / 缓存算法，只额外发出界面进度回调）"""
        _check_cancel(self._cancel_evt)
        paths = self._paths()
        if not paths["modsconfig"]:
            self._auto_detect(quiet=True)
            paths = self._paths()
        if not paths["modsconfig"] or not os.path.isfile(paths["modsconfig"]):
            raise ScanError("ModsConfig.xml 路径无效，请点「自动探测」或手动选择")
        self._status("扫描中…", self.C["orange"])
        self._scan_last_push = 0.0
        self.log("开始扫描本机 Mod（严格 SHA-256 + 缓存）")
        sc = Scanner(paths, os.path.join(self._runtime_root, "mod_align_cache.json"),
                     on_progress=self._on_scan_progress, on_detail=self._on_scan_detail,
                     cancel=self._cancel_evt)
        man = sc.scan(role="A")
        self.manifest = man
        st = man["stats"]
        rep = man.get("scanReport") or {}
        tot = rep.get("totals") or {}
        failed = int(tot.get("failed") or 0)
        if failed:
            self._status("扫描完成（{} 项异常）".format(failed), self.C["orange"])
        else:
            self._status("扫描完成", self.C["green"])
        self.log("扫描完成：发现 Mod 目录 {} 个 · 成功识别 {} 个（启用 {} / 未启用 {}）· 重复 {} 组（多 {} 份）· 无效 {} · 失败 {} · 跳过 {} · 参与比较 {} · 启用体积 {:.1f} MB · 耗时 {} 秒（缓存命中 {} / 新算 {}）".format(
            tot.get("modDirs", 0), tot.get("valid", 0), st["active"],
            tot.get("inactiveValidDirs", 0), tot.get("duplicates", 0),
            tot.get("duplicateExtra", 0), tot.get("invalid", 0), failed,
            tot.get("skipped", 0), tot.get("compared", st["active"]),
            st["bytes"] / 1048576, st["elapsed"], st["cacheHit"], st["cacheMiss"]))
        roots = rep.get("roots") or []
        for r in roots:
            self.log("扫描根 [{}] {}：遍历 {} · 发现 Mod 目录 {} · 有效 {} · 无效 {} · 失败 {} · 跳过 {}".format(
                r.get("kind") or "?", r.get("path") or "",
                r.get("traversed", 0), r.get("modDirs", 0), r.get("valid", 0),
                r.get("invalid", 0), r.get("failed", 0), r.get("skipped", 0)))
        for e in (rep.get("errors") or [])[:10]:
            self.log("扫描异常：{} — {}".format(e.get("path") or "", e.get("reason") or ""))
        if len(rep.get("errors") or []) > 10:
            self.log("…… 另有 {} 条扫描异常，详见扫描诊断面板".format(len(rep.get("errors") or []) - 10))
        for inv in (rep.get("invalid") or [])[:5]:
            self.log("无效/不完整 Mod 目录：{} — {}".format(inv.get("path") or "", inv.get("reason") or ""))
        for sk in (rep.get("skipped") or [])[:5]:
            self.log("跳过目录：{} — {}".format(sk.get("path") or "", sk.get("reason") or ""))
        if man.get("game", {}).get("version"):
            self.log("游戏版本：{}（{}）".format(man["game"]["version"],
                                             man["game"].get("versionSrc") or "-"))
        if failed:
            self._style_stage("scan", "warning", "{} 个有效 · {} 项异常".format(
                tot.get("valid", 0), failed))
        else:
            self._style_stage("scan", "done", "识别 {} 个有效 Mod（启用 {}）· {:.1f} MB · {} 秒".format(
                tot.get("valid", 0), st["active"], st["bytes"] / 1048576, st["elapsed"]))
        self._stage_detail(
            title="本机 Mod 扫描完成" + ("（有 {} 项异常）".format(failed) if failed else ""),
            info="发现 Mod 目录 {} 个 · 成功识别 {} 个（启用 {} / 未启用 {}）· 重复 {} 组 · 无效 {} · 失败 {} · 跳过 {} · 参与比较 {} 个".format(
                tot.get("modDirs", 0), tot.get("valid", 0), st["active"],
                tot.get("inactiveValidDirs", 0), tot.get("duplicates", 0),
                tot.get("invalid", 0), failed, tot.get("skipped", 0),
                tot.get("compared", st["active"])),
            action="耗时 {} 秒 · 启用 Mod 共 {} 条记录 · {:.1f} MB · 缓存命中 {} / 新算 {} · 扫描根 {} 个".format(
                st["elapsed"], st.get("records", st["active"]), st["bytes"] / 1048576,
                st.get("cacheHit", 0), st.get("cacheMiss", 0), tot.get("roots", 0)),
            pct=1.0, pct_text="完成", update=False)
        self.summary.value = ("本地清单已生成\n"
                              "  已安装有效 Mod：{} 个（唯一 PackageId {} 个）\n"
                              "  启用 Mod：{} 项（匹配 {}，缺失 {}）· 未启用 {} · 参与比较 {}\n"
                              "  重复 {} 组 · 无效 {} · 失败 {} · 跳过 {}\n"
                              "  启用体积：{:,.1f} MB\n"
                              "  严格校验耗时：{} 秒（缓存命中 {}，新算 {}）").format(
            tot.get("valid", 0), tot.get("uniquePackages", 0),
            st["active"], tot.get("activeFound", 0), tot.get("activeMissing", 0),
            tot.get("inactiveValidDirs", 0), tot.get("compared", st["active"]),
            tot.get("duplicates", 0), tot.get("invalid", 0), failed,
            tot.get("skipped", 0), st["bytes"] / 1048576, st["elapsed"],
            st["cacheHit"], st["cacheMiss"])
        self._show_scan_diag(man, update=False)
        self._local_scan_state = "done"
        self._local_scan_message = ""
        self._set_local_scan_progress(None)
        self._update_overview()
        self._refresh_wizard()
        self._progress(None)
        self.page.update()
        if self.remember.value:
            self._save_paths(quiet=True)

    def _on_scan_progress(self, val: float, text: str) -> None:
        if self._cancel_evt.is_set():
            return
        self._ui_last_activity = time.time()
        if self._local_scan_state == "scanning":
            self._set_local_scan_progress(val, text, True)
        self._progress(val, text)

    def _on_scan_detail(self, d: dict) -> None:
        """Scanner 的细粒度真实进度回调：已扫描数量 / 当前 Mod / 当前文件与操作"""
        if self._cancel_evt.is_set():
            return
        try:
            now = time.time()
            self._ui_last_activity = now
            phase = d.get("phase")
            self._scan_subphase = phase or ""
            pct = d.get("pct")
            done, total = d.get("done") or 0, d.get("total") or 0
            name = clean_display_name(d.get("name")) or ""
            action = d.get("action") or "正在扫描"
            if self._local_scan_state == "scanning":
                if phase in ("meta", "index"):
                    self._set_local_scan_progress(
                        pct, "{} · {} / {} 个 Mod{}".format(
                            "读取启用列表" if phase == "meta" else "建立 Mod 索引",
                            done, total, " · " + name if name else ""), True)
                elif phase == "hash_done":
                    self._set_local_scan_progress(
                        pct, "已扫描 {} / {} 个 Mod{}".format(
                            done, total, " · 当前：" + name if name else ""), True)
                elif phase == "hash":
                    file_i, file_total = d.get("file_i") or 0, d.get("file_total") or 0
                    extra = (" · 文件 {}/{}".format(file_i, file_total) if file_total else "")
                    self._set_local_scan_progress(
                        pct, "已扫描 {} / {} 个 Mod{} · {}{}".format(
                            done, total, " · " + name if name else "", action, extra), True)
                elif phase == "done":
                    self._set_local_scan_progress(1.0, "扫描完成，正在整理结果…", True)
            if phase in ("meta", "index"):
                if now - self._scan_last_push < 0.08:
                    return
                self._scan_last_push = now
                info = ("已读取 ModsConfig.xml 启用列表（{} / {}）" if phase == "meta"
                        else "已建立 Mod 目录索引（{} / {}）").format(done, total)
                self._style_stage("scan", "running", "准备中…" if phase == "meta" else "建立索引…")
                self._stage_detail(title="正在扫描本机 Mod", info=info, action=action,
                                   pct=pct,
                                   pct_text=("读取配置 {}/{}" if phase == "meta"
                                             else "建立索引 {}/{}").format(done, total),
                                   update=True)
                return
            if phase == "hash_done":
                self._scan_last_push = now
                info = "已扫描 {} / {} 个 Mod · 当前处理：{}".format(done, total, name or "—")
                self._style_stage("scan", "running", "{} / {} 个 Mod".format(done, total))
                self._stage_detail(title="正在扫描本机 Mod", info=info, action=action,
                                   pct=pct, pct_text="{} / {} 个 Mod".format(done, total),
                                   update=True)
                return
            if phase == "hash":
                file_i, file_total = d.get("file_i") or 0, d.get("file_total") or 0
                # 文件级进度限流刷新（约 8 次/秒），进度值来自真实已处理文件比例
                if now - self._scan_last_push < 0.12:
                    return
                self._scan_last_push = now
                self._style_stage("scan", "running", "{} / {} 个 Mod".format(done, total))
                info = "已扫描 {} / {} 个 Mod · 当前处理：{}".format(done, total, name or "—")
                if file_total:
                    act = "{}（第 {} / {} 个文件{}）".format(
                        action, file_i, file_total,
                        "，命中缓存" if d.get("cached") else "，计算 SHA-256")
                else:
                    act = "{}（读取 About.xml 与声明信息）".format(action)
                self._stage_detail(title="正在扫描本机 Mod", info=info, action=act,
                                   pct=pct, pct_text="{} / {} 个 Mod".format(done, total),
                                   update=True)
                return
            if phase == "done":
                self._scan_last_push = now
                self._style_stage("scan", "running", "{} 个 Mod".format(total or done))
                self._stage_detail(title="本机 Mod 扫描完成",
                                   info="已扫描 {} / {} 个 Mod".format(done, total),
                                   action="文件指纹处理完成",
                                   pct=1.0, pct_text="完成", update=True)
        except Exception:
            pass

    @staticmethod
    def _env_counts(man):
        if not man:
            return None
        rep = man.get("scanReport") or {}
        tot = rep.get("totals") or {}
        valid = tot.get("valid")
        if valid is None:
            inst = man.get("installedMods")
            if inst is not None:
                valid = len([x for x in inst if x.get("valid", True)])
            else:
                valid = len(man.get("mods") or {})
        return int(valid or 0), len(man.get("activeOrder") or []), int(tot.get("failed") or 0)

    def _update_overview(self) -> None:
        """环境概览只使用真实扫描 / 交换结果，不估算、不写假数据。"""
        try:
            C = self.C
            role_txt = "房主" if self.role == "host" else "好友"
            peer_txt = "好友" if self.role == "host" else "房主"
            if hasattr(self, "ov_mine_title"):
                self.ov_mine_title.value = "{}环境（本机）".format(role_txt)
                self.ov_peer_title.value = "{}环境（对方）".format(peer_txt)
            busy_kind = self._task_kind if self._busy else ""
            scanning = bool(self._busy and self._task_kind == "scan") or self._local_scan_state == "scanning"
            self.ov_mine_conn.value = ("本机：正在扫描…" if busy_kind == "scan"
                                       else ("本机：扫描完成" if self.manifest else "本机：就绪"))
            self.ov_mine_conn.color = C["orange"] if busy_kind == "scan" else C["text3"]
            mine = self._env_counts(self.manifest)
            rep = (self.manifest or {}).get("scanReport") or {}
            tot = rep.get("totals") or {}
            stats = (self.manifest or {}).get("stats") or {}
            if mine:
                valid, active, failed = mine
                unique = int(tot.get("uniquePackages") or valid)
                invalid = int(tot.get("invalid") or 0)
                duplicates = int(tot.get("duplicates") or 0)
                skipped = int(tot.get("skipped") or 0)
                issues = failed + invalid + duplicates
                self.ov_mine_installed.value = str(valid)
                self.ov_mine_active.value = str(active)
                self.ov_local_valid.value = str(unique)
                self.ov_local_issues.value = str(issues)
                self.ov_local_issues.color = C["orange"] if issues else C["green"]
                detail_parts = []
                if invalid:
                    detail_parts.append("无效 {}".format(invalid))
                if failed:
                    detail_parts.append("失败 {}".format(failed))
                if duplicates:
                    detail_parts.append("重复 {} 组".format(duplicates))
                if skipped:
                    detail_parts.append("跳过 {}".format(skipped))
                self.ov_local_issue_detail.value = (
                    " · ".join(detail_parts) if detail_parts else "未发现重复、损坏或无法识别项")
                game = (self.manifest or {}).get("game") or {}
                ver = str(game.get("version") or "").strip()
                self.ov_local_game.value = ver or "未识别"
                if ver:
                    self.ov_local_game_detail.value = "来源：{}".format(
                        game.get("versionSrc") or "已读取游戏信息")
                else:
                    self.ov_local_game_detail.value = "未读取到游戏版本信息，可检查扫描位置中的游戏目录"
                dlcs = game.get("dlcs") or []
                if dlcs:
                    names = []
                    for d in dlcs[:6]:
                        if isinstance(d, dict):
                            names.append(clean_display_name(d.get("name")) or d.get("pkg") or "DLC")
                        else:
                            names.append(str(d))
                    more = " 等" if len(dlcs) > 6 else ""
                    self.ov_local_dlc.value = "已识别 {} 个".format(len(dlcs))
                    self.ov_local_dlc_detail.value = "、".join(names) + more
                else:
                    self.ov_local_dlc.value = "未检测到 DLC"
                    self.ov_local_dlc_detail.value = "当前游戏目录未发现已安装 DLC"
                self.ov_mine_scan.value = "扫描：已完成 · 有效 {} 个{}".format(
                    valid, " · {} 项异常".format(issues) if issues else "")
                self.ov_mine_scan.color = C["orange"] if issues else C["green"]
                self.local_anomaly_bar.visible = issues > 0
                if hasattr(self, "btn_auto_fix_duplicates"):
                    self.btn_auto_fix_duplicates.visible = bool(
                        duplicates > 0 and not scanning and not self._busy)
                    self.btn_auto_fix_duplicates.disabled = bool(self._busy)
                if issues:
                    bits = []
                    if invalid:
                        bits.append("无效/不完整 {} 个".format(invalid))
                    if failed:
                        bits.append("扫描失败/异常 {} 项".format(failed))
                    if duplicates:
                        bits.append("重复 PackageId {} 组".format(duplicates))
                    self.local_anomaly_text.value = "发现 {} 个需要留意的项目：{}".format(
                        issues, "；".join(bits))
                    self.local_anomaly_view.value = self._scan_diag_text(self.manifest)
                    self.local_anomaly_box.visible = bool(
                        self._local_anomaly_expanded and issues)
                    self.btn_local_anomalies.visible = True
                    self.btn_local_anomalies.text = (
                        "收起异常详情 ▴" if self._local_anomaly_expanded else "查看异常详情 ▾")
                else:
                    self.local_anomaly_text.value = ""
                    self.local_anomaly_box.visible = False
                    self.btn_local_anomalies.visible = False
                    self.btn_local_anomalies.text = "查看异常详情 ▾"
                scanned_at = str((self.manifest or {}).get("time") or "").strip()
                elapsed = stats.get("elapsed")
                meta = []
                if scanned_at:
                    meta.append("最近扫描 {}".format(scanned_at))
                if elapsed is not None:
                    meta.append("耗时 {} 秒".format(elapsed))
                meta.append("有效 {} / 已启用 {} / 唯一 PackageId {}".format(valid, active, unique))
                if self._local_scan_state == "scanning":
                    self.ov_local_status.value = "正在扫描…"
                    self.ov_local_status.color = C["orange"]
                    self.ov_local_status_detail.value = "正在读取 ModsConfig.xml 并校验文件指纹…"
                elif self._local_scan_state == "failed" and self._local_scan_message:
                    self.ov_local_status.value = "最近一次扫描失败"
                    self.ov_local_status.color = C["red"]
                    self.ov_local_status_detail.value = self._local_scan_message[:180]
                elif self._local_scan_state == "cancelled":
                    self.ov_local_status.value = "已停止（保留上次）"
                    self.ov_local_status.color = C["text2"]
                    self.ov_local_status_detail.value = "你手动停止了本次扫描，可重新点击「扫描本机 Mod」。"
                else:
                    self.ov_local_status.value = "扫描完成"
                    self.ov_local_status.color = C["orange"] if issues else C["green"]
                    self.ov_local_status_detail.value = " · ".join(meta)
            else:
                self.ov_mine_installed.value = "—"
                self.ov_mine_active.value = "—"
                self.ov_local_valid.value = "—"
                self.ov_local_issues.value = "—"
                self.ov_local_issues.color = C["text3"]
                self.ov_local_issue_detail.value = "扫描后显示无效、失败与重复情况"
                self.ov_local_game.value = "—"
                self.ov_local_game_detail.value = "扫描后显示游戏版本与来源"
                self.ov_local_dlc.value = "—"
                self.ov_local_dlc_detail.value = "扫描后显示已识别的 DLC"
                self.local_anomaly_bar.visible = False
                if hasattr(self, "btn_auto_fix_duplicates"):
                    self.btn_auto_fix_duplicates.visible = False
                self.local_anomaly_box.visible = False
                self.local_anomaly_text.value = ""
                if scanning:
                    self.ov_mine_scan.value = "扫描：正在扫描本机 Mod…"
                    self.ov_mine_scan.color = C["orange"]
                    self.ov_local_status.value = "正在扫描…"
                    self.ov_local_status.color = C["orange"]
                    self.ov_local_status_detail.value = "正在读取 ModsConfig.xml 并建立 Mod 索引…"
                elif self._local_scan_state == "failed":
                    self.ov_mine_scan.value = "扫描：失败"
                    self.ov_mine_scan.color = C["red"]
                    self.ov_local_status.value = "扫描失败"
                    self.ov_local_status.color = C["red"]
                    self.ov_local_status_detail.value = (
                        self._local_scan_message[:180] or
                        "请检查「扫描位置设置」中的 ModsConfig.xml 与 Mod 目录")
                elif self._local_scan_state == "cancelled":
                    self.ov_mine_scan.value = "扫描：已停止"
                    self.ov_mine_scan.color = C["text2"]
                    self.ov_local_status.value = "已停止"
                    self.ov_local_status.color = C["text2"]
                    self.ov_local_status_detail.value = "你手动停止了本次扫描，可重新点击「扫描本机 Mod」。"
                else:
                    self.ov_mine_scan.value = "扫描：未扫描"
                    self.ov_mine_scan.color = C["text3"]
                    self.ov_local_status.value = "尚未扫描"
                    self.ov_local_status.color = C["text2"]
                    if (self.mc_path.value or "").strip() and not os.path.isfile(str(self.mc_path.value).strip()):
                        self.ov_local_status_detail.value = "ModsConfig.xml 路径无效，请打开「扫描位置设置」检查或重新选择。"
                    else:
                        self.ov_local_status_detail.value = "点击「扫描本机 Mod」读取真实 Mod 环境（只读，不修改文件）。"
            self.prep_mine_counts.value = (
                "有效 {} · 已启用 {}".format(mine[0], mine[1]) if mine else "—")
            peer = self._env_counts(self.peer)
            if not peer and self._peer_overview:
                po = self._peer_overview
                peer = (int(po.get("installed") or 0), int(po.get("active") or 0), 0)
            if peer:
                self.ov_peer_conn.value = "{}：已连接并交换清单".format(peer_txt)
                self.ov_peer_conn.color = C["green"]
                self.ov_peer_installed.value = str(peer[0])
                self.ov_peer_active.value = str(peer[1])
                self.ov_peer_scan.value = "{}已扫描 · 有效 {} 个".format(peer_txt, peer[0])
                self.ov_peer_scan.color = C["green"]
                common_n = None
                if self.manifest and self.peer:
                    sa = set(x.lower() for x in (self.manifest.get("activeOrder") or []))
                    sb = set(x.lower() for x in (self.peer.get("activeOrder") or []))
                    common_n = len(sa & sb)
                elif self._peer_overview and self._peer_overview.get("common") is not None:
                    common_n = int(self._peer_overview.get("common") or 0)
                self.ov_exchange.value = ("清单交换：已交换" +
                                          (" · 共同启用 Mod {} 个".format(common_n)
                                           if common_n is not None else ""))
                self.ov_exchange.color = C["green"]
            else:
                if busy_kind in ("compare", "sync"):
                    self.ov_peer_conn.value = "{}：正在连接 / 等待交换…".format(peer_txt)
                    self.ov_peer_conn.color = C["orange"]
                else:
                    self.ov_peer_conn.value = "{}：未连接".format(peer_txt)
                    self.ov_peer_conn.color = C["text3"]
                self.ov_peer_installed.value = "—"
                self.ov_peer_active.value = "—"
                self.ov_peer_scan.value = "扫描：{}未连接/未交换".format(peer_txt)
                self.ov_peer_scan.color = C["text3"]
                self.ov_exchange.value = "清单交换：未交换"
                self.ov_exchange.color = C["text3"]
            if self.sync_policy in ("host", "guest"):
                tl = "房主" if self.sync_policy == "host" else "好友"
                self.ov_direction.value = "同步目标：以{}环境为准（对齐{}）".format(tl, tl)
                self.ov_direction.color = C["primary"]
            else:
                self.ov_direction.value = "同步目标：尚未选择（选择后才能开始同步）"
                self.ov_direction.color = C["orange"]
            self._refresh_prepare_banner()
            self._refresh_local_mod_list()
        except Exception:
            pass

    def _update_next_step(self) -> None:
        try:
            if self._page_mode != "sync":
                self.next_step_text.value = "查看本机 Mod 环境；需要和好友同步时点击「与好友对齐 Mod」。"
                return
            view = self._sync_subview()
            phase = self._wizard_phase or ""
            kind = self._task_kind or ""
            if self._busy:
                if kind == "scan":
                    txt = "正在扫描本机 Mod：完成后会继续连接并交换清单。"
                elif kind == "compare":
                    if self.role == "host":
                        txt = "第 2 步 · 正在等待好友加入：请让好友选择「加入对齐房间」并填写你提供的对齐房间信息。"
                    else:
                        txt = "第 2 步 · 正在连接房主并交换 Mod 清单…"
                elif kind == "sync":
                    if phase == "confirm" and self.sync_plan is not None:
                        txt = "第 3 步 · 确认方案：双方分别核对并点击「确认并开始同步」。"
                    elif phase == "verify":
                        txt = "第 5 步 · 验证结果：正在重新扫描并核对双方环境…"
                    elif phase == "sync":
                        txt = "第 4 步 · 正在同步：查看真实进度；可随时点击「取消同步」。"
                    else:
                        txt = "正在连接双方并生成同步方案…双方确认前不会修改任何文件。"
                else:
                    txt = "正在处理…"
            elif self._sync_error:
                txt = "同步未完成：查看失败原因后可「重试同步」，或返回调整方案。"
            elif self.sync_result is not None:
                if self._sync_completed_ok():
                    txt = "第 5 步完成：对齐成功，双方 Mod 环境一致，可以进入游戏。"
                else:
                    txt = "第 5 步 · 验证未通过：查看失败/未处理项后重试，或返回调整方案。"
            elif view == "prepare":
                if self.sync_policy not in ("host", "guest"):
                    txt = "第 3 步 · 选择同步目标：以房主的 Mod 环境为准，还是以好友的为准。"
                else:
                    tl = "房主" if self.sync_policy == "host" else "好友"
                    txt = "第 3 步 · 已选择以{}环境为准：点击「开始同步」生成方案并供双方确认。".format(tl)
            elif self._collab_mode == "host":
                txt = "第 2 步 · 创建对齐房间：填写游戏端口，把对齐房间信息发给好友后点击「创建对齐房间并等待好友」。"
            elif self._collab_mode == "guest":
                txt = "第 2 步 · 加入对齐房间：填写房主发来的信息；本机端口会自动使用房主端口，默认不用改。"
            else:
                txt = "第 1 步 · 选择连接方式：我是房主（创建对齐房间），或我要加入好友的对齐房间。"
            self.next_step_text.value = txt
        except Exception:
            pass

    def _refresh_direction_style(self) -> None:
        try:
            C = self.C
            for k, card in self._direction_cards.items():
                active = (k == self.sync_policy)
                card.bgcolor = C["primary_soft"] if active else C["inner"]
                card.border = ft.border.all(1, C["primary"] if active else C["line"])
                mark = self._direction_marks.get(k)
                if mark is not None:
                    mark.value = "●" if active else "○"
                    mark.color = C["primary"] if active else C["text3"]
            if self.sync_policy in ("host", "guest"):
                tl = "房主" if self.sync_policy == "host" else "好友"
                ol = "好友" if self.sync_policy == "host" else "房主"
                self.direction_hint.value = (
                    "已选择：以{}的 Mod 环境为准（对齐{}）。{}缺少或不同时由{}提供；"
                    "{}独有的额外 Mod 只停用并保留文件，不删除。".format(tl, tl, ol, tl, ol))
                self.direction_hint.color = C["primary"]
                self.dir_summary_text.value = (
                    "同步目标：以{}环境为准（对齐{}；{}环境将按{}调整；额外 Mod 仅停用并保留文件）".format(
                        tl, tl, ol, tl))
                self.dir_summary_text.color = C["text"]
                self.btn_change_dir.text = "收起" if self._dir_expanded else "更改"
            else:
                self.direction_hint.value = (
                    "请选择以谁的 Mod 环境为准；未选择时不会开始同步。")
                self.direction_hint.color = C["orange"]
                self.dir_summary_text.value = "尚未选择同步目标"
                self.dir_summary_text.color = C["text3"]
            selected = bool(self.sync_policy in ("host", "guest") and not self._dir_expanded)
            self.direction_body.visible = not selected
            self.dir_summary.visible = selected
        except Exception:
            pass

    def _refresh_sync_policy_style(self) -> None:
        self._refresh_direction_style()

    def _set_direction(self, key: str) -> None:
        if self._busy:
            self._toast("任务执行中，暂时不能更改同步目标")
            return
        if key not in ("host", "guest"):
            return
        changed = key != self.sync_policy
        self.sync_policy = key
        self.settings["sync_policy"] = key
        self._save_settings()
        self._dir_expanded = False
        if changed:
            self.sync_plan = None
            self.sync_result = None
            self._sync_error = ""
            self._wizard_phase = "prep"
            self._plan_details_expanded = False
            self._sync_debug_expanded = False
            self._result_details_expanded = False
            try:
                self.btn_confirm_sync.disabled = True
                tl = "房主" if key == "host" else "好友"
                self.sync_plan_title.value = "已选择以{}环境为准（尚未生成计划）".format(tl)
                self.sync_plan_view.value = (
                    "已选择以{}的 Mod 环境为准（对齐{}）：{}当前启用的 Mod 将作为最终目标。\n"
                    "点击「开始同步」后连接双方并生成方案；方案需要双方确认后才传输和写入。\n"
                    "不属于目标环境的额外 Mod 只会停用并保留本地文件，不删除。").format(tl, tl, tl)
                self.sync_result_view.value = ""
                self.sync_result_box.visible = False
                self.sync_progress.visible = False
                self.sync_progress.value = 0
                self.sync_file_text.value = ""
                self.sync_stat_text.value = ""
                self.sync_cur_text.value = "已选择以{}环境为准，等待开始同步".format(tl)
                self.plan_table_box.visible = False
                self.sync_plan_box.visible = False
                self._refresh_plan_panel(None)
                self._refresh_verify_running()
            except Exception:
                pass
        self._refresh_direction_style()
        self._refresh_action_state()
        self._update_overview()
        self._refresh_wizard()
        try:
            self.page.update()
        except Exception:
            pass

    def _set_sync_policy(self, key: str) -> None:
        """兼容旧调用：界面只允许 host/guest 对齐方向"""
        if key in ("host", "guest"):
            self._set_direction(key)

    def _toggle_advanced(self) -> None:
        self._adv_expanded = not self._adv_expanded
        try:
            self.advanced_body.visible = self._adv_expanded
            self.adv_arrow.value = "▴" if self._adv_expanded else "▾"
            if self._adv_expanded and (self.scan_diag_view.value or "").strip():
                self.scan_diag_box.visible = True
            elif not self._adv_expanded:
                self.scan_diag_box.visible = False
            self.page.update()
        except Exception:
            pass

    def _on_sync_align_change(self, e) -> None:
        try:
            val = bool(e.control.value)
        except Exception:
            try:
                val = bool(e)
            except Exception:
                val = True
        self.settings["sync_align_order"] = val
        self._save_settings()

    @staticmethod
    def _fmt_speed(bps: float) -> str:
        bps = float(bps or 0.0)
        if bps >= 1048576:
            return "{:.2f} MB/s".format(bps / 1048576.0)
        if bps >= 1024:
            return "{:.1f} KB/s".format(bps / 1024.0)
        return "{:.0f} B/s".format(bps)

    def _on_sync(self) -> None:
        if self.sync_policy not in ("host", "guest"):
            self._toast("请先选择同步目标：以房主环境为准，或以好友环境为准")
            self._update_next_step()
            try:
                self.page.update()
            except Exception:
                pass
            return
        if not self._begin_task("sync"):
            self._toast("正在忙，请稍候")
            return
        self._page_mode = "sync"
        if self._collab_mode not in ("host", "guest"):
            self._collab_mode = self.role
        tl = "房主" if self.sync_policy == "host" else "好友"
        self._wait_override = ""
        self._wizard_phase = "prep"
        self._sync_error = ""
        self._plan_details_expanded = False
        self._sync_debug_expanded = False
        self._results_expanded = False
        self._result_details_expanded = False
        self._sync_total_files = 0
        self._sync_files_done = 0
        self._sync_started_at = time.time()
        self._sync_current_pkg = ""
        self._sync_confirm_evt.clear()
        self._sync_reject_evt.clear()
        self.sync_plan = None
        self.sync_result = None
        self._sync_last_ui = 0.0
        self._sync_diag = {}
        self._sync_bytes_total = 1
        self._sync_cur_op = 0
        self._sync_total_ops = 0
        self._sync_done_ops = 0
        self._sync_failed_ops = 0
        self.sync_plan_title.value = "正在准备以{}环境为准的同步方案".format(tl)
        self.sync_plan_view.value = (
            "正在扫描本机 Mod，随后与好友交换完整清单，并按「以{}环境为准」生成同步方案…").format(tl)
        self.sync_cur_text.value = "准备中…"
        self.sync_file_text.value = ""
        self.sync_file_progress.value = 0
        self.sync_file_progress.visible = False
        self.sync_stat_text.value = ""
        self.sync_result_view.value = ""
        self.sync_result_box.visible = False
        self.result_details_arrow.value = "▾"
        self.result_details_hint.value = "展开查看完整同步与验证文本"
        self.sync_progress.value = 0
        self.sync_progress.visible = False
        self.sync_overall_text.value = "总体进度 0%"
        self.sync_current_mod.value = "正在准备同步…"
        self.sync_current_dir.value = ""
        self.sync_speed_now.value = "—"
        self.sync_speed_avg.value = "—"
        self.sync_eta_text.value = "—"
        self.sync_bytes_text.value = "—"
        self.sync_remaining_text.value = "—"
        self.sync_remaining_files.value = "—"
        self.sync_ops_text.value = "已完成 0 · 失败 0 · 待处理 0"
        self.sync_error_box.visible = False
        self.sync_debug_box.visible = False
        self.btn_sync_debug.text = "技术详情 ▾"
        self._clear_diff()
        if self.mod_table is not None:
            try:
                self.mod_table.clear()
            except Exception:
                pass
        if getattr(self, "results_body", None) is not None:
            self.results_body.visible = False
            self.results_arrow.value = "▾"
            self.results_hint.value = "展开查看分类差异、报告与双方 Mod 表格"
        self._refresh_plan_panel(None)
        self._refresh_verify_running()
        self._stage_reset()
        self._hide_scan_diag()
        self._style_stage("scan", "running", "准备中…")
        self._active_stage_key = "scan"
        self._ui_last_activity = time.time()
        self._stage_detail(title="准备同步 · 扫描本机 Mod",
                           info="准备读取 ModsConfig.xml…", action="",
                           pct=0.0, pct_text="准备中", update=False)
        self._status("准备同步…", self.C["orange"])
        self._update_overview()
        self._refresh_action_state()
        self._refresh_wizard()
        self.page.update()
        self._start_task_thread(self._sync_worker)

    def _on_sync_confirm(self) -> None:
        with self._task_lock:
            busy = bool(self._busy and self._task_kind == "sync")
        if not busy or self.sync_plan is None:
            return
        if self._sync_confirm_evt.is_set() or getattr(self, "_sync_confirm_checking", False):
            return
        self._sync_confirm_checking = True
        self.sync_cur_text.value = "正在确认：先检查 RimWorld 是否已完全退出…"
        try:
            self.page.update()
        except Exception:
            pass
        threading.Thread(target=self._confirm_sync_after_game_exit, daemon=True).start()

    def _confirm_sync_after_game_exit(self) -> None:
        """确认对齐前先确保 RimWorld 已完全退出，成功后才把确认信号发给对方。"""
        try:
            ok_exit = self._auto_exit_game_for_align()
            with self._task_lock:
                still_task = bool(self._busy and self._task_kind == "sync")
            if self._cancel_evt.is_set() or self._closing or not still_task:
                return
            if not ok_exit:
                self.sync_cur_text.value = "无法自动退出 RimWorld，请手动完全关闭游戏后重试"
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            if self._sync_confirm_evt.is_set():
                return
            self._sync_confirm_evt.set()
            self.sync_cur_text.value = "你已确认；等待对方确认…"
            self._stage_detail(title="阶段 4 · 等待双方确认",
                               info="你已确认同步计划；对方点击「确认并开始同步」后才会开始传输与写入。",
                               action="任一方停止或拒绝都会取消本次同步，不写入任何文件",
                               indeterminate=True, pct_text="等待对方确认…", update=False)
            self._refresh_action_state()
            self._refresh_wizard()
            self.log("已确认同步计划，等待对方确认")
            try:
                self.page.update()
            except Exception:
                pass
        finally:
            self._sync_confirm_checking = False

    def _sync_rescan(self, cancel, fresh_dirs):
        """同步写入后重新扫描（对刚写入的目录跳过缓存，确保验证的是磁盘上的真实文件）"""
        _last_prog_ui = [0.0]

        def on_prog(val, text):
            try:
                if cancel.is_set():
                    return
                self._ui_last_activity = time.time()
                self.sync_progress.value = max(0.0, min(1.0, float(val)))
                detail = "重新扫描验证：{}".format(text)
                self._verify_running_detail = detail
                if self.sync_result is None:
                    self.verify_detail_text.value = detail
                self.sync_stat_text.value = detail
                now = time.time()
                if float(val) >= 1.0 or now - _last_prog_ui[0] >= 0.08:
                    _last_prog_ui[0] = now
                    self._stage_detail(
                        title="阶段 5 · 验证最终环境", info=detail,
                        action="重新读取配置并扫描磁盘上的真实文件；只有全部验证通过才显示对齐成功",
                        pct=val, pct_text="重新扫描验证 {}%".format(int(float(val) * 100)),
                        update=False)
                self.page.update()
            except Exception:
                pass

        def on_detail(d):
            try:
                if cancel.is_set():
                    return
                now = time.time()
                if now - self._sync_last_ui < 0.1:
                    return
                self._sync_last_ui = now
                self._ui_last_activity = now
                nm = clean_display_name(d.get("name")) or ""
                act = d.get("action") or ""
                self._verify_running_detail = "重新扫描验证：{} {}".format(nm, act).strip()
                self.sync_file_text.value = self._verify_running_detail
                if self.sync_result is None:
                    self.verify_detail_text.value = self._verify_running_detail
                self.page.update()
            except Exception:
                pass

        sc = Scanner(self._paths(), os.path.join(self._runtime_root, "mod_align_cache.json"),
                     on_progress=on_prog, on_detail=on_detail, cancel=cancel,
                     fresh_dirs=fresh_dirs)
        man = sc.scan(role="A")
        sc.save_cache()
        return man

    def _auto_exit_game_for_align(self) -> bool:
        """Mod 对齐（同步）前确保 RimWorld 已完全退出：检测到运行就自动关闭并提示。

        返回 True 表示当前可以确认游戏没有占用（本来没开或已自动退出）；
        False 表示自动退出失败，调用方应中止/阻止对齐。
        """
        try:
            import mod_config as MC
        except Exception:
            return True
        try:
            if not MC.is_game_running():
                return True
        except Exception:
            return True
        try:
            self._status("检测到 RimWorld 正在运行，正在自动退出游戏…", self.C["orange"])
            self.log("检测到 RimWorld 正在运行，先自动完全退出游戏，再进行 Mod 对齐…")
            self._stage_detail(title="对齐前准备 · 自动退出游戏",
                               info="检测到 RimWorld 正在运行，正在自动关闭，避免游戏占用或改写 Mod 文件…",
                               action="退出完成后将自动继续对齐",
                               indeterminate=True, pct_text="正在退出 RimWorld…", update=False)
            self.page.update()
        except Exception:
            pass
        try:
            res = MC.close_game(log=self.log)
        except Exception as e:
            res = {"closed": False, "still_running": True, "error": str(e)}
        if res.get("closed") and not res.get("still_running"):
            try:
                self.log("RimWorld 已完全退出，继续 Mod 对齐")
                self._status("RimWorld 已自动退出，继续 Mod 对齐…", self.C["orange"])
                self._toast("检测到 RimWorld 正在运行，已自动完全退出游戏，继续 Mod 对齐")
                self.page.update()
            except Exception:
                pass
            return True
        msg = res.get("error") or "自动退出 RimWorld 失败，请手动完全关闭游戏后重试"
        try:
            self.log(msg)
            self._status("无法自动退出游戏", self.C["red"])
            self._toast(msg)
            self.page.update()
        except Exception:
            pass
        return False

    def _sync_worker(self) -> None:
        try:
            import mod_sync as MS   # 延迟导入：mod_sync 依赖 mod_align 的扫描/协议/比对内核
            _check_cancel(self._cancel_evt)
            self._sync_reject_evt.clear()
            # 对齐会改写 Mod 文件与 ModsConfig.xml：先把正在运行的 RimWorld 自动完全退出并提示
            if not self._auto_exit_game_for_align():
                raise RuntimeError("自动退出 RimWorld 失败，请手动完全关闭游戏后重试")
            _check_cancel(self._cancel_evt)
            self._scan_run()
            _check_cancel(self._cancel_evt)
            self._style_stage("exchange", "running", "准备中…")
            self._stage_detail(title="阶段 2 · 交换双方完整清单",
                               info="配对码校验通过后交换完整清单（含每个文件的完整 SHA-256）…",
                               action="准备启动清单交换服务", indeterminate=True,
                               pct_text="准备清单交换服务…", update=True)
            self.sync_plan_title.value = "正在准备清单交换与连接…"
            self.sync_cur_text.value = "正在准备启动清单交换服务…"
            paths = self._paths()
            cache_path = os.path.join(self._runtime_root, "mod_align_cache.json")
            policy = self.sync_policy
            if policy not in ("host", "guest"):
                raise ValueError("请先选择同步目标：以房主环境为准 / 以好友环境为准")
            apply_order = True   # V4.2 对齐模式必须按目标环境统一加载顺序并停用额外 Mod
            C = self.C

            def on_event(ev):
                self._on_sync_event(ev)

            if self.role == "host":
                port = self._to_int(self.port_text.value, 1, 65535)
                if not port:
                    raise ValueError("端口填写有误（1-65535）")
                pair = (self.pair or "").upper()
                sig = ("host", str(self.uid or "").strip(), int(port), pair)
                reuse = self._tunnel_running_matches(sig)
                if not reuse:
                    # 房间信息已变化或旧隧道不可用：先彻底关闭旧隧道，再检查端口并重建
                    if bool(getattr(self._tunnel, "running", False)):
                        self._stop_tunnel("房间信息变化，重建隧道")
                    if not self._port_free(port):
                        raise ValueError("本机 {} 端口已被占用，换一个".format(port))
                self.settings["port"] = port
                self._save_settings()
                self._active_stage_key = "service_start"
                self._ui_last_activity = time.time()
                if reuse:
                    t_reuse0 = time.time()
                    try:
                        if not self._tunnel_process_alive("host"):
                            self._wait_tunnel_ready("host")
                    except Exception:
                        # 复用的隧道可能活着但卡在未就绪：停掉并重建一次，避免直接判定同步失败
                        if self._cancel_evt.is_set() or self._closing:
                            raise
                        self.log("复用的 OpenP2P 隧道未就绪（已退出或超时），停止后重新启动隧道…")
                        self._stop_tunnel("复用隧道未就绪，重建")
                        reuse = False
                    if reuse:
                        tunnel_ready_s = round(max(0.0, time.time() - t_reuse0), 3)
                        self._tunnel_live_sig = ("host", str(self.uid or "").strip(), int(port), pair)
                        self._status("复用已建立的对齐隧道…", C["orange"])
                        self._stage_detail(title="阶段 2 · 交换双方完整清单",
                                           info="已复用对比阶段建立的 OpenP2P 隧道，跳过第二次打洞，等待好友接入…",
                                           action="等待好友点击「开始同步」并通过同一隧道连入",
                                           indeterminate=True, pct_text="复用已建立隧道…",
                                           update=True)
                        self.log("复用对比阶段已建立的 OpenP2P 隧道（PID {}），跳过第二次打洞".format(
                            self._tunnel_pid() or "-"))
                if not reuse:
                    args = ["-newconfig", "-token", self._token, "-node", self.uid,
                            "-srcport", str(port), "-sharebandwidth", "8"]
                    pp = self._pick_free_port()
                    if pp:
                        args += ["-publicipport", str(pp)]
                    self._status("正在启动隧道…", C["orange"])
                    self._stage_detail(title="阶段 2 · 交换双方完整清单",
                                       info="正在启动 OpenP2P 隧道（房主 / 监听端）并等待登录…",
                                       action="等待 OpenP2P 登录并建立本地监听；若长时间无变化，请检查隧道进程与网络",
                                       indeterminate=True, pct_text="正在启动 OpenP2P 隧道…",
                                       update=True)
                    self.log("启动 openp2p（V4 双向同步 / 房主）：" + " ".join(
                        [a if a != self._token else "<token>" for a in args]))
                    self._start_tunnel_args(args)
                    self.log("等待 openp2p 登录…（PID {}）".format(self._tunnel_pid()))
                    t_tunnel0 = time.time()
                    self._wait_tunnel_ready("host")
                    tunnel_ready_s = round(max(0.0, time.time() - t_tunnel0), 3)
                    self._tunnel_live_sig = ("host", str(self.uid or "").strip(), int(port), pair)
                self.log("配对码：{}   UID：{}   端口：{}".format(pair, self.uid, port))
                self.settings["uid"] = self.uid
                self._save_settings()
                diag_ctx = {
                    "tunnel_pid": getattr(self._tunnel, "pid", None),
                    "tunnel_node": getattr(self._tunnel, "node", "") or self.uid,
                    "tunnel_running": bool(getattr(self._tunnel, "running", False)),
                    "tunnel_conn_type": getattr(self._tunnel, "connection_type", "unknown") or "unknown",
                    "tunnel_ready_seconds": tunnel_ready_s,
                }
                out = MS.server_session(
                    bind_port=port, pair=pair, mine=self.manifest,
                    runtime_root=self._runtime_root, paths=paths, cache_path=cache_path,
                    policy=policy, apply_order=apply_order,
                    confirm_evt=self._sync_confirm_evt, reject_evt=self._sync_reject_evt,
                    on_event=on_event, log=self.log, cancel=self._cancel_evt,
                    timeout=120.0, scan_callback=self._sync_rescan,
                    handshake_timeout=HANDSHAKE_ATTEMPT_TIMEOUT, send_timeout=60.0,
                    recv_timeout=60.0, confirm_timeout=300.0, diag_ctx=diag_ctx)
            else:
                pair = (self.guest_pair.value or "").strip().upper()
                uid = (self.guest_uid.value or "").strip()
                hp = self._to_int(self.guest_port.value, 1, 65535)
                lp = self._to_int(self.guest_local.value, 1, 65535) or hp
                if not pair:
                    raise ValueError("请填写对方告诉你的配对码")
                if not uid:
                    raise ValueError("请填写对方（房主）的 UID")
                if not hp:
                    raise ValueError("对方端口填写有误")
                sig = ("guest", uid, int(hp), int(lp), pair)
                reuse = self._tunnel_running_matches(sig)
                if reuse:
                    # 复用自身 OpenP2P 代理时，该端口本来就会被隧道监听，绝不能按“被占用”重选端口
                    try:
                        actual_lp = getattr(self._tunnel, "listen_port", None)
                        if actual_lp and int(actual_lp) != int(lp):
                            reuse = False
                    except Exception:
                        reuse = False
                if not reuse:
                    if bool(getattr(self._tunnel, "running", False)):
                        self._stop_tunnel("房间信息变化，重建隧道")
                    if not self._port_free(lp) or self._local_port_occupied(lp):
                        alt = self._pick_free_port()
                        if not alt or self._local_port_occupied(alt) or not self._port_free(alt):
                            alt = self._find_free_local_port(lp)
                        lp = alt or lp
                        self._guest_local_manual = True
                        self._guest_autofill_guard = True
                        try:
                            self.guest_local.value = str(lp)
                        finally:
                            self._guest_autofill_guard = False
                        self.log("本机代理端口被占用，改用 {}".format(lp))
                self.settings.update({"guest_uid": uid, "guest_port": hp, "guest_local": lp,
                                      "guest_local_manual": bool(self._guest_local_manual)})
                self._save_settings()
                self._active_stage_key = "service_start"
                self._ui_last_activity = time.time()
                if reuse:
                    t_reuse0 = time.time()
                    try:
                        if not self._tunnel_process_alive("guest"):
                            self._wait_tunnel_ready("guest")
                    except Exception:
                        if self._cancel_evt.is_set() or self._closing:
                            raise
                        self.log("复用的 OpenP2P 隧道未就绪（已退出或超时），停止后重新启动隧道…")
                        self._stop_tunnel("复用隧道未就绪，重建")
                        reuse = False
                    if reuse:
                        tunnel_ready_s = round(max(0.0, time.time() - t_reuse0), 3)
                        self._tunnel_live_sig = ("guest", uid, int(hp), int(lp), pair)
                        self._status("复用已建立的对齐隧道…", C["orange"])
                        self._stage_detail(title="阶段 2 · 交换双方完整清单",
                                           info="已复用对比阶段建立的 OpenP2P 隧道（本机代理端口 {}），跳过第二次打洞…".format(lp),
                                           action="等待房主点击「开始同步」后通过同一隧道连接",
                                           indeterminate=True, pct_text="复用已建立隧道…",
                                           update=True)
                        self.log("复用对比阶段已建立的 OpenP2P 隧道（PID {}，代理端口 {}），跳过第二次打洞".format(
                            self._tunnel_pid() or "-", lp))
                if not reuse:
                    args = ["-newconfig", "-token", self._token, "-node", self._gen_uid(),
                            "-peernode", uid, "-dstport", str(hp), "-srcport", str(lp),
                            "-sharebandwidth", "8"]
                    pp = self._pick_free_port()
                    if pp:
                        args += ["-publicipport", str(pp)]
                    self._status("正在启动隧道…", C["orange"])
                    self._stage_detail(title="阶段 2 · 交换双方完整清单",
                                       info="正在启动 OpenP2P 隧道（加入方）并等待本地代理监听…",
                                       action="等待 OpenP2P 登录并建立本地代理端口；若长时间无变化，请检查隧道进程与网络",
                                       indeterminate=True, pct_text="正在启动 OpenP2P 隧道…",
                                       update=True)
                    self.log("启动 openp2p（V4 双向同步 / 加入方）：" + " ".join(
                        [a if a != self._token else "<token>" for a in args]))
                    self._start_tunnel_args(args)
                    self.log("等待 openp2p 本地代理监听…（PID {}）".format(self._tunnel_pid()))
                    t_tunnel0 = time.time()
                    self._wait_tunnel_ready("guest")
                    tunnel_ready_s = round(max(0.0, time.time() - t_tunnel0), 3)
                    self._tunnel_live_sig = ("guest", uid, int(hp), int(lp), pair)
                diag_ctx = {
                    "tunnel_pid": getattr(self._tunnel, "pid", None),
                    "tunnel_node": getattr(self._tunnel, "node", ""),
                    "tunnel_running": bool(getattr(self._tunnel, "running", False)),
                    "tunnel_conn_type": getattr(self._tunnel, "connection_type", "unknown") or "unknown",
                    "tunnel_ready_seconds": tunnel_ready_s,
                }
                out = MS.client_session(
                    peer_uid=uid, proxy_port=lp, pair=pair, mine=self.manifest,
                    runtime_root=self._runtime_root, paths=paths, cache_path=cache_path,
                    policy=policy, apply_order=apply_order,
                    confirm_evt=self._sync_confirm_evt, reject_evt=self._sync_reject_evt,
                    on_event=on_event, log=self.log, cancel=self._cancel_evt,
                    timeout=120.0, scan_callback=self._sync_rescan,
                    handshake_timeout=HANDSHAKE_ATTEMPT_TIMEOUT, send_timeout=60.0,
                    recv_timeout=60.0, confirm_timeout=300.0, diag_ctx=diag_ctx)
            _check_cancel(self._cancel_evt)
            self._finish_sync(out)
        except TaskCancelled:
            self._sync_error = ""
            self._fail_active_stage("用户手动停止")
            self._status("已停止", self.C["text2"])
            self.sync_cur_text.value = "已停止"
            self.sync_progress.visible = False
            self.sync_file_text.value = ""
            self.sync_file_progress.visible = False
            try:
                pct = int(round(max(0.0, min(1.0, float(self.sync_progress.value or 0))) * 100))
            except Exception:
                pct = 0
            self.sync_current_mod.value = "已停止"
            self.sync_current_dir.value = "同步已取消；已完成的写入按备份回滚"
            self.sync_overall_text.value = "已停止 · 已处理 {}%".format(pct)
            self.sync_speed_now.value = "—"
            self.sync_eta_text.value = "—"
            self.log("双向同步已停止")
        except Exception as e:
            msg = str(e)
            if "740" in msg or "提升" in msg:
                msg = "{}（需要管理员权限：请关闭 MCON，右键「以管理员身份运行」后再试）".format(msg)
            self._sync_error = msg
            self._wizard_phase = "sync"
            self._fail_active_stage(msg)
            self._status("同步失败", self.C["red"])
            prefixes = ("连接失败", "握手失败", "清单交换失败", "比较失败", "同步失败")
            self.sync_cur_text.value = (msg if msg.startswith(prefixes) else "同步失败：{}".format(msg))[:180]
            self._wait_override = self.sync_cur_text.value
            self.sync_progress.visible = False
            self.sync_file_text.value = ""
            self.sync_file_progress.visible = False
            try:
                pct = int(round(max(0.0, min(1.0, float(self.sync_progress.value or 0))) * 100))
            except Exception:
                pct = 0
            self.sync_current_mod.value = "同步失败"
            self.sync_current_dir.value = "未完成同步，请查看上方原因后重试同步或返回调整方案"
            self.sync_overall_text.value = "同步失败 · 已处理 {}%".format(pct)
            self.sync_speed_now.value = "—"
            self.sync_eta_text.value = "—"
            if self._cancel_evt.is_set():
                self.log("双向同步已停止：{}".format(e))
                self.log("双向同步已停止")
            else:
                try:
                    dg = MS.format_diagnostics(self.role)
                    if dg:
                        self.log("通信诊断：\n" + dg)
                except Exception:
                    pass
                try:
                    self.log("OpenP2P 隧道状态：PID={} running={} exit_code={}".format(
                        self._tunnel_pid() or "-",
                        bool(getattr(self._tunnel, "running", False)),
                        getattr(self._tunnel, "exit_code", None)))
                except Exception:
                    pass
                self.log("双向同步失败：{}".format(msg))
                self._toast("同步失败：{}".format(msg))
        finally:
            self._sync_confirm_evt.clear()
            self._sync_reject_evt.clear()
            self._end_task()

    def _sync_handle_stage(self, ev: dict) -> None:
        stage = ev.get("stage") or ""
        text = ev.get("text") or ""
        self._active_stage_key = stage
        self._ui_last_activity = time.time()
        diag = ev.get("diag")
        if isinstance(diag, dict) and diag:
            self._sync_diag = diag

        def _cur(msg):
            self._wait_override = msg
            self.sync_cur_text.value = msg[:180]

        if stage == "service_start":
            self._style_stage("exchange", "running", "正在启动交换服务…")
            self._wizard_phase = "prep"
            _cur(text or "正在启动清单交换服务…")
            self._stage_detail(title="阶段 2 · 启动清单交换服务",
                               info=text or "正在启动本机清单交换服务…",
                               action="服务启动后等待对方连接；全程不使用假进度",
                               indeterminate=True, pct_text="正在启动交换服务…", update=False)
        elif stage in ("listen", "connecting"):
            self._style_stage("exchange", "running", "正在连接对方…" if stage == "connecting"
                              else "等待对方连接…")
            self._wizard_phase = "prep"
            wait_msg = text or ("正在等待好友连接…" if stage == "listen"
                                else "正在连接对方…")
            if stage == "connecting" and self.role == "host" and "开始同步" not in wait_msg:
                pair = (self.pair or "").upper()
                wait_msg = (wait_msg.rstrip("…") +
                            "；请确认好友已点击「开始同步」，并填写本机 UID {} / 配对码 {}").format(
                                self.uid, pair)
            _cur(wait_msg)
            self._stage_detail(title="阶段 2 · 连接对方",
                               info=wait_msg,
                               action="请确认好友已选择「加入对齐房间」并点击「开始同步」；连接成功后先握手校验配对码，再交换清单",
                               indeterminate=True,
                               pct_text=("等待好友连接…" if stage == "listen" else "正在连接对方…"),
                               update=False)
        elif stage == "connected":
            self._style_stage("exchange", "running", "已建立 TCP 连接")
            self._wizard_phase = "prep"
            _cur("已建立 TCP 连接，准备进行握手与配对码校验…")
            self._stage_detail(title="阶段 2 · 连接对方", info=text or "TCP 连接已建立",
                               action="下一步：握手与身份验证", indeterminate=True,
                               pct_text="TCP 已连接，准备握手…", update=False)
        elif stage == "handshake":
            self._style_stage("exchange", "running", "正在进行握手…")
            self._wizard_phase = "prep"
            _cur(text or "正在进行握手与配对码校验…")
            self._stage_detail(title="阶段 2 · 握手与身份验证",
                               info=text or "已建立 TCP 连接，正在校验协议版本与配对码…",
                               action="握手完成后才发送/接收完整清单",
                               indeterminate=True, pct_text="正在握手与校验配对码…", update=False)
        elif stage == "pair_ok":
            self._style_stage("exchange", "running", "配对码校验通过")
            self._wizard_phase = "prep"
            _cur(text or "配对码校验通过，正在交换双方完整清单…")
            self._stage_detail(title="阶段 2 · 交换完整清单",
                               info=text or "配对码校验通过，正在交换双方完整清单…",
                               action="按分片发送/接收并校验完整性",
                               pct=0.0, pct_text="交换清单 0%", update=False)
        elif stage in ("exchange_manifest", "send_manifest", "recv_manifest", "parse_manifest"):
            if stage == "send_manifest":
                self._style_stage("exchange", "running", "正在发送本机清单…")
                title = "阶段 2 · 发送本机清单"
                cur = "正在发送本机清单…"
                action = "本机清单按分片发送，对端接收并确认后继续"
            elif stage == "recv_manifest":
                self._style_stage("exchange", "running", "正在接收对方清单…")
                title = "阶段 2 · 接收对方清单"
                cur = "正在接收对方清单…"
                action = "完整接收对方清单后再校验并解析，不完整数据不会被使用"
            elif stage == "parse_manifest":
                self._style_stage("exchange", "running", "正在解析清单…")
                title = "阶段 2 · 解析清单"
                cur = "正在解析清单…"
                action = "校验 SHA-1 并解析完整清单；解析失败会明确报错"
            else:
                self._style_stage("exchange", "running", "交换清单中…")
                title = "阶段 2 · 交换完整清单"
                cur = "正在交换双方完整清单…"
                action = "完整清单包含每个 Mod 的路径、大小与完整 SHA-256"
            self._wizard_phase = "prep"
            _cur(cur)
            self._stage_detail(title=title, info=text or cur,
                               action=action, indeterminate=True,
                               pct_text=("解析清单中…" if stage == "parse_manifest"
                                         else ("清单已发送，等待对方确认…"
                                               if stage == "send_manifest" and
                                               ("等待对方确认" in (text or "") or "已发送" in (text or ""))
                                               else ("清单接收 0%" if stage == "recv_manifest"
                                                     else ("清单发送 0%" if stage == "send_manifest"
                                                           else "交换清单中…")))),
                               update=False)
        elif stage in ("compare", "plan"):
            self._style_stage("compare", "running", "正在比较双方环境…")
            self._wizard_phase = "prep"
            cur = "正在比较双方环境并生成同步方案…"
            _cur(cur)
            self._stage_detail(title="阶段 3 · 比较双方环境并生成同步计划",
                               info=text or "完整清单已交换，正在按所选对齐方向比较双方 Mod 环境…",
                               action="区分 Mod 缺失、版本不同、文件内容不同与额外 Mod 处置；生成期间会实时显示已处理数量",
                               indeterminate=True, pct_text="正在比较环境并生成同步计划…",
                               update=False)
        elif stage == "confirm":
            self._style_stage("analyze", "running", "等待双方确认…")
            self._wizard_phase = "confirm"
            self._wait_override = ""
            self._stage_detail(title="阶段 4 · 等待双方确认同步计划", info=text,
                               action="请核对同步方案后双方分别点击「确认并开始同步」",
                               indeterminate=True, pct_text="等待双方确认…", update=False)
        elif stage == "transfer":
            self._style_stage("analyze", "done", "同步计划已确认")
            self._style_stage("report", "running", "同步执行中…")
            self._wizard_phase = "sync"
            self._wait_override = ""
            self.sync_progress.visible = True
            self.sync_file_progress.visible = False
            self.sync_current_mod.value = "正在传输 Mod 文件…"
            self.sync_current_dir.value = ""
            self.sync_speed_now.value = "采样中…"
            self.sync_speed_avg.value = "—"
            self.sync_eta_text.value = "计算中…"
            self._stage_detail(title="阶段 4 · 正在传输 Mod 文件", info=text,
                               action="逐项传输并校验；旧文件先备份再原子替换",
                               pct=0.0, pct_text="总体进度 0%", update=False)
        elif stage == "verify_files":
            self._style_stage("report", "running", "正在校验文件…")
            self._wizard_phase = "sync"
            self._wait_override = ""
            self.sync_current_mod.value = "正在校验文件（SHA-256 完整性校验）…"
            self.sync_current_dir.value = "校验不通过的 Mod 不会写入启用列表"
            self._stage_detail(title="阶段 4 · 正在校验文件", info=text,
                               action="对已落盘的接收文件重新计算 SHA-256 并与目标清单比对",
                               indeterminate=True, pct_text="正在校验接收文件…",
                               update=False)
        elif stage == "deps":
            self._style_stage("report", "running", "正在检查依赖…")
            self._wizard_phase = "sync"
            self._wait_override = ""
            self.sync_current_mod.value = "正在检查依赖、游戏版本与 DLC 兼容性…"
            self.sync_current_dir.value = "依赖缺失或循环依赖会明确报错；Mod 版本标注仅作兼容性提示，不阻断同步"
            self._stage_detail(title="阶段 4 · 正在检查依赖", info=text,
                               action="检查 PackageId、依赖存在性/版本、循环依赖、重复项与游戏/DLC 兼容性",
                               indeterminate=True, pct_text="正在检查依赖与兼容性…",
                               update=False)
        elif stage in ("apply", "apply_enable", "apply_order"):
            if stage == "apply_order":
                self._style_stage("report", "running", "正在同步加载顺序…")
                title = "阶段 4 · 正在同步加载顺序"
                cur = "正在同步加载顺序（Core / 官方 DLC / 前置依赖 / 特殊加载要求）…"
                dsc = "按目标方有效加载顺序稳定排列；写入前备份，临时文件校验通过后替换"
            elif stage == "apply_enable":
                self._style_stage("report", "running", "正在配置启用列表…")
                title = "阶段 4 · 正在配置启用列表"
                cur = "正在配置 Mod 启用列表（ModsConfig.xml）…"
                dsc = "自动启用目标 Mod、停用额外 Mod；不删除任何 Mod 文件"
            else:
                self._style_stage("report", "running", "写入加载顺序配置…")
                title = "阶段 4 · 写入加载顺序并停用额外 Mod"
                cur = "正在写入 ModsConfig.xml 并停用额外 Mod…"
                dsc = "修改前自动备份；额外 Mod 只移出本次联机环境，不删除文件"
            self._wizard_phase = "sync"
            self._wait_override = ""
            self.sync_current_mod.value = text or cur
            self.sync_current_dir.value = dsc
            self._stage_detail(title=title, info=text or cur,
                               action="修改前备份 ModsConfig.xml；临时文件重新解析校验后再原子替换；失败/取消自动回滚",
                               indeterminate=True,
                               pct_text=("正在同步加载顺序…" if stage == "apply_order"
                                         else ("正在配置启用列表…" if stage == "apply_enable"
                                               else "正在写入配置…")),
                               update=False)
        elif stage == "rescan":
            self._style_stage("report", "running", "正在验证最终环境…")
            self._wizard_phase = "verify"
            self._wait_override = ""
            self.sync_current_mod.value = "正在重新读取配置并验证最终环境…"
            self.sync_current_dir.value = "核对 ModsConfig.xml、启用列表、加载顺序、依赖与文件完整性"
            self._verify_running_detail = text or "正在重新读取 ModsConfig.xml、重扫双方环境并核对最终清单…"
            self._stage_detail(title="阶段 5 · 验证最终环境", info=text,
                               action="重新读取配置与重新扫描真实文件；只有全部验证通过才显示对齐成功",
                               pct=0.0, pct_text="重新扫描验证 0%", update=False)
        elif stage == "final_exchange":
            self._style_stage("report", "running", "验证双方最终环境…")
            self._wizard_phase = "verify"
            self._wait_override = ""
            self._verify_running_detail = text or "正在验证双方最终启用列表、加载顺序与依赖一致性…"
            self._stage_detail(title="阶段 5 · 验证双方最终环境", info=text,
                               action="核对目标 Mod 存在、文件完整、启用列表/加载顺序一致、依赖满足、无重复 PackageId",
                               indeterminate=True, pct_text="正在核对双方最终环境…",
                               update=False)
        elif stage == "error":
            cat = ev.get("category") or "同步失败"
            err_txt = text or "{}：未知错误".format(cat)
            self._wait_override = err_txt
            self.sync_cur_text.value = err_txt[:180]
            self._stage_detail(title="阶段 2 · {} / 同步失败".format(cat),
                               info=err_txt,
                               action="连接/交换已中止；可点击重试或返回调整后重新发起",
                               update=False)
        elif stage == "retry":
            self.log(text)
        # 底部状态条同步为真实阶段，避免一直停留在「正在启动隧道…」
        status_map = {
            "service_start": ("正在启动交换服务…", self.C["orange"]),
            "listen": ("等待好友连接…", self.C["orange"]),
            "connecting": ("正在连接对方…", self.C["orange"]),
            "connected": ("已建立 TCP 连接", self.C["primary"]),
            "handshake": ("正在进行握手…", self.C["orange"]),
            "pair_ok": ("配对码校验通过", self.C["primary"]),
            "exchange_manifest": ("正在交换完整清单…", self.C["orange"]),
            "send_manifest": ("正在发送本机清单…", self.C["orange"]),
            "recv_manifest": ("正在接收对方清单…", self.C["orange"]),
            "parse_manifest": ("正在解析清单…", self.C["orange"]),
            "compare": ("正在比较双方环境…", self.C["orange"]),
            "plan": ("正在生成同步计划…", self.C["orange"]),
            "confirm": ("等待双方确认同步计划", self.C["orange"]),
            "transfer": ("正在传输 Mod 文件…", self.C["orange"]),
            "verify_files": ("正在校验文件…", self.C["orange"]),
            "deps": ("正在检查依赖…", self.C["orange"]),
            "apply": ("正在写入 ModsConfig.xml…", self.C["orange"]),
            "apply_enable": ("正在配置启用列表…", self.C["orange"]),
            "apply_order": ("正在同步加载顺序…", self.C["orange"]),
            "rescan": ("正在验证最终环境…", self.C["orange"]),
            "final_exchange": ("正在验证双方最终环境…", self.C["orange"]),
            "error": ("连接/交换失败", self.C["red"]),
        }
        if stage in status_map:
            try:
                self._status(status_map[stage][0], status_map[stage][1])
            except Exception:
                pass
        try:
            self._refresh_wizard()
        except Exception:
            pass

    def _sync_handle_progress(self, ev: dict) -> None:
        now = time.time()
        forced = not ev.get("file")
        if not forced and (now - self._sync_last_ui) < 0.06:
            return
        self._sync_last_ui = now
        overall = max(0.0, min(1.0, float(ev.get("overall") or 0.0)))
        self.sync_progress.visible = True
        self.sync_progress.value = overall
        self.sync_overall_text.value = "总体进度 {}%".format(int(round(overall * 100)))

        op = None
        try:
            idx = ev.get("op_idx")
            if idx is not None and isinstance(self.sync_plan, dict):
                ops = self.sync_plan.get("ops") or []
                if 0 <= int(idx) < len(ops):
                    op = ops[int(idx)]
        except Exception:
            op = None
        nm = (ev.get("name") or (op.get("name") if op else "")
              or ev.get("pkg") or self._sync_current_pkg or "准备中")
        self._sync_current_pkg = nm
        self.sync_current_mod.value = "当前 Mod：{}".format(nm)
        dir_ev = ev.get("direction") or ""
        if op:
            src = "房主" if op.get("from") == "host" else "好友"
            dst = "好友" if op.get("from") == "host" else "房主"
            act = ("本机发送" if dir_ev == "发送"
                   else ("本机接收" if dir_ev == "接收" else dir_ev))
            kind = ("安装" if op.get("kind") == "install"
                    else ("更新版本" if op.get("diff") == "version" else "替换文件"))
            self.sync_current_dir.value = "{} · {} → {} · {}".format(act, src, dst, kind)
        elif dir_ev:
            self.sync_current_dir.value = "传输方向：本机{}".format(dir_ev)
        else:
            self.sync_current_dir.value = ""

        rel = ev.get("file") or ""
        fd = int(ev.get("file_done") or 0)
        fs = int(ev.get("file_size") or 0)
        if rel:
            self.sync_file_progress.visible = True
            self.sync_file_progress.value = (float(fd) / float(fs)) if fs > 0 else 0.0
            self.sync_file_text.value = "当前文件：{}  {} / {}".format(
                rel, self._fmt_bytes(fd), self._fmt_bytes(fs))
        else:
            self.sync_file_progress.visible = False
            self.sync_file_text.value = ""

        processed = float(ev.get("cum_bytes") or 0.0)
        network = float(ev.get("network_bytes") or 0.0)
        total_b = max(1, int(ev.get("total_bytes") or self._sync_bytes_total))
        self._sync_bytes_total = total_b
        speed = float(ev.get("speed") or 0.0)
        elapsed = max(0.0, float(ev.get("elapsed") or 0.0))
        avg_bps = float(ev.get("avg_speed") or 0.0)
        if avg_bps <= 0 and elapsed >= 0.4 and network > 0:
            avg_bps = network / elapsed
        self.sync_speed_now.value = (
            self._fmt_speed(speed) if speed > 0
            else ("采样中…" if elapsed < 0.5 and processed <= 0 else "—"))
        self.sync_speed_avg.value = self._fmt_speed(avg_bps) if avg_bps > 0 else "—"
        self.sync_bytes_text.value = "{} / {}".format(
            self._fmt_bytes(processed), self._fmt_bytes(total_b))
        remaining_bytes = max(0.0, float(total_b) - processed)
        self.sync_remaining_text.value = self._fmt_bytes(remaining_bytes)
        files_done = int(ev.get("files_done") or 0)
        self._sync_files_done = files_done
        total_files = int(getattr(self, "_sync_total_files", 0) or 0)
        self.sync_remaining_files.value = (str(max(0, total_files - files_done))
                                           if total_files else "—")
        eta_state = str(ev.get("eta_state") or "")
        try:
            eta_sec = float(ev.get("eta_sec"))
        except Exception:
            eta_sec = -1.0
        if eta_state == "done" or (total_b > 1 and processed >= total_b):
            self.sync_eta_text.value = "已完成"
        elif eta_state == "soon":
            self.sync_eta_text.value = "即将完成"
        elif eta_state == "waiting":
            self.sync_eta_text.value = "等待数据…"
        elif eta_state == "ok" and eta_sec >= 0:
            self.sync_eta_text.value = self._fmt_eta(eta_sec)
        else:
            self.sync_eta_text.value = "计算中…"
        done_ops = int(ev.get("done_ops") or 0)
        failed_ops = int(ev.get("failed_ops") or 0)
        pending_ops = int(ev.get("pending_ops") or 0)
        self.sync_ops_text.value = "已完成 {} · 失败 {} · 待处理 {}".format(
            done_ops, failed_ops, pending_ops)
        concurrency = int(ev.get("concurrency") or 0)
        channels = int(ev.get("channels") or 1)
        tunnel_type = str(ev.get("tunnel_type") or "unknown")
        tunnel_label = {"direct": "直连", "relay": "中继"}.get(tunnel_type, "未知")
        net_state = "正常"
        if ev.get("blocked"):
            net_state = "网络阻塞/已降并发"
        elif ev.get("retrying"):
            net_state = "正在重试"
        self.sync_stat_text.value = (
            "已完成 {} · 失败 {} · 待处理 {} · 复用文件 {} · 网络传输 {:.1f} MB（压缩节省 {:.1f} MB）· "
            "已处理 {:.1f}/{:.1f} MB · 当前速度 {} · 平均速度 {} · 耗时 {:.1f} 秒 · "
            "重试 {} · 续传 {} · 并发 {} · 数据通道 {} · 隧道 {} · 阶段 {} · 链路状态 {}".format(
                done_ops, failed_ops, pending_ops, ev.get("files_reused", 0),
                network / 1048576.0, float(ev.get("compress_saved") or 0) / 1048576.0,
                processed / 1048576.0, total_b / 1048576.0,
                self._fmt_speed(speed), self._fmt_speed(avg_bps), elapsed,
                int(ev.get("files_retries") or 0), int(ev.get("resumed_files") or 0),
                concurrency, channels, tunnel_label, ev.get("phase") or "传输", net_state))
        try:
            self._stage_detail(
                title="阶段 4 · 正在传输 Mod 文件",
                info="已处理 {} / {} · 文件 {}/{} · 当前 Mod：{} · {}".format(
                    self._fmt_bytes(processed), self._fmt_bytes(total_b),
                    files_done, total_files or "—", nm, net_state),
                action="逐项传输并校验；旧文件先备份再原子替换",
                pct=overall,
                pct_text="总体进度 {}%{}".format(
                    int(round(overall * 100)),
                    " · 正在重试" if ev.get("retrying") else
                    (" · 网络阻塞/已降并发" if ev.get("blocked") else "")),
                update=False)
        except Exception:
            pass

    def _on_sync_event(self, ev: dict) -> None:
        """mod_sync 的真实事件回调（在后台线程执行）→ 更新同步卡片与阶段进度"""
        if self._cancel_evt.is_set():
            return
        try:
            t = ev.get("type")
            self._ui_last_activity = time.time()
            if t == "stage":
                self._sync_handle_stage(ev)
            elif t == "manifest_progress":
                got, total = int(ev.get("got") or 0), max(1, int(ev.get("total") or 1))
                now = time.time()
                if got < total and now - self._sync_last_ui < 0.06:
                    return
                self._sync_last_ui = now
                frac = max(0.0, min(1.0, float(got) / float(total)))
                verb = "接收" if ev.get("dir") == "recv" else "发送"
                info = "正在{}完整清单：分片 {} / {}（{}%）".format(
                    verb, got, total, int(frac * 100))
                title = ("阶段 2 · 接收对方清单" if ev.get("dir") == "recv"
                         else "阶段 2 · 发送本机清单")
                action = ("完整接收对方清单后再校验并解析，不完整数据不会被使用"
                          if ev.get("dir") == "recv"
                          else "本机清单按分片发送，对端接收并确认后继续")
                self._stage_detail(title=title, info=info, action=action,
                                   pct=frac,
                                   pct_text="清单{} {}%（{}/{} 片）".format(
                                       verb, int(frac * 100), got, total),
                                   update=False)
                self.sync_cur_text.value = info
            elif t == "plan_progress":
                phase = str(ev.get("phase") or "analyze")
                done = int(ev.get("done") or 0)
                total = max(1, int(ev.get("total") or 1))
                name = clean_display_name(ev.get("name")) or (ev.get("pkg") or "")
                now = time.time()
                if phase != "finalize" and done < total and now - self._sync_last_ui < 0.10:
                    return
                self._sync_last_ui = now
                if phase == "analyze":
                    frac = max(0.0, min(1.0, float(done) / float(total)))
                    info = "已分析 {} / {} 个 Mod{}".format(
                        done, total, " · 当前：" + name if name else "")
                    self._stage_detail(
                        title="阶段 3 · 比较双方环境并生成同步计划", info=info,
                        action="正在识别 Mod 缺失、版本/内容差异与额外 Mod 处置，并生成双向同步计划",
                        pct=frac, pct_text="分析 Mod {}/{}（{}%）".format(
                            done, total, int(frac * 100)), update=False)
                elif phase == "order":
                    info = "已检查 {} / {} 个 Mod 的依赖与加载顺序{}".format(
                        done, total, " · 当前：" + name if name else "")
                    self._stage_detail(
                        title="阶段 3 · 比较双方环境并生成同步计划", info=info,
                        action="正在检查依赖缺失、循环依赖并计算目标方最终加载顺序",
                        indeterminate=True, pct_text="正在计算依赖与加载顺序…",
                        update=False)
                else:
                    info = "正在汇总同步计划并核对无法自动处理项…"
                    self._stage_detail(
                        title="阶段 3 · 比较双方环境并生成同步计划", info=info,
                        action="生成完成后将进入双方确认；未解决项会明确说明原因",
                        indeterminate=True, pct_text="正在生成同步计划汇总…",
                        update=False)
                self.sync_cur_text.value = info
            elif t == "verify_progress":
                done = int(ev.get("done") or 0)
                total = max(0, int(ev.get("total") or 0))
                now = time.time()
                if total > 0 and done < total and now - self._sync_last_ui < 0.08:
                    return
                self._sync_last_ui = now
                if total <= 0:
                    self._stage_detail(
                        title="阶段 4 · 正在校验文件",
                        info="本次没有需要复核的接收 Mod（仅同步启用状态/加载顺序）",
                        action="接下来检查依赖、游戏版本/DLC 与配置写入",
                        indeterminate=True, pct_text="准备检查依赖…", update=False)
                else:
                    frac = max(0.0, min(1.0, float(done) / float(total)))
                    name = clean_display_name(ev.get("name")) or (ev.get("pkg") or "")
                    info = "已校验 {} / {} 个接收 Mod{}".format(
                        done, total, " · 当前：" + name if name else "")
                    last = ("通过" if ev.get("ok") else
                            ("失败：" + (ev.get("reason") or "SHA-256 不一致")))
                    self._stage_detail(
                        title="阶段 4 · 正在校验文件", info=info,
                        action="对接收目录逐个文件重新计算 SHA-256；校验结果：{}".format(last),
                        pct=frac,
                        pct_text="接收文件校验 {}/{}（{}%）".format(
                            done, total, int(frac * 100)), update=False)
                    self.sync_cur_text.value = info
                    self.sync_current_mod.value = "正在校验接收文件：{} / {}".format(done, total)
                    self.sync_file_text.value = "当前校验：{}".format(name or "—")
            elif t == "config_progress":
                stage = str(ev.get("stage") or "")
                done = int(ev.get("done") or 0)
                total = max(1, int(ev.get("total") or 1))
                text = clean_display_name(ev.get("text")) or ev.get("text") or ""
                now = time.time()
                if done < total and now - self._sync_last_ui < 0.08:
                    return
                self._sync_last_ui = now
                self._active_stage_key = stage or self._active_stage_key
                if stage == "apply_order":
                    if total <= 2 and done < total:
                        info = text or ("正在计算最终加载顺序…" if done == 0
                                        else "正在写入 ModsConfig.xml…")
                        self._style_stage("report", "running", "正在同步加载顺序…")
                        self._stage_detail(
                            title="阶段 4 · 正在同步加载顺序", info=info,
                            action="按依赖、loadAfter/loadBefore、官方内容与特殊加载要求排序；写入前自动备份",
                            indeterminate=True,
                            pct_text=("正在计算加载顺序…" if done == 0
                                      else "正在写入 ModsConfig.xml…"),
                            update=False)
                    else:
                        frac = max(0.0, min(1.0, float(done) / float(total)))
                        self._style_stage("report", "running", "正在同步加载顺序…")
                        self._stage_detail(
                            title="阶段 4 · 正在同步加载顺序",
                            info=text or "加载顺序与 ModsConfig.xml 写入完成",
                            action="按依赖、loadAfter/loadBefore、官方内容与特殊加载要求排序；写入前自动备份",
                            pct=frac, pct_text="加载顺序 {}/{}（{}%）".format(
                                done, total, int(frac * 100)), update=False)
                else:
                    frac = max(0.0, min(1.0, float(done) / float(total)))
                    if stage == "deps":
                        self._style_stage("report", "running", "正在检查依赖…")
                        title = "阶段 4 · 正在检查依赖"
                        pct_text = "依赖检查 {}/{}（{}%）".format(
                            done, total, int(frac * 100))
                        action = "检查 PackageId、依赖存在性、循环依赖与重复项；Mod 版本标注仅提示不阻断"
                    else:
                        self._style_stage("report", "running", "正在配置启用列表…")
                        title = "阶段 4 · 正在配置启用列表"
                        pct_text = "启用列表检查 {}/{}（{}%）".format(
                            done, total, int(frac * 100))
                        action = "自动启用目标 Mod、停用额外 Mod；不删除任何 Mod 文件"
                    self._stage_detail(
                        title=title, info=text or "{} / {}".format(done, total),
                        action=action, pct=frac, pct_text=pct_text, update=False)
                self.sync_cur_text.value = text or self.sync_cur_text.value
                if text:
                    self.sync_current_mod.value = text
            elif t == "plan":
                plan = ev.get("plan") or {}
                self.sync_plan = plan
                self._sync_error = ""
                self._wait_override = ""
                self._wizard_phase = "confirm"
                s = plan.get("summary") or {}
                target = plan.get("target") or ("host" if plan.get("policy") == "host"
                                                else ("guest" if plan.get("policy") == "guest" else ""))
                tl = "房主" if target == "host" else ("好友" if target == "guest" else "双方")
                if self.role == "host":
                    self._peer_overview = {"installed": s.get("guest_installed", 0),
                                           "active": s.get("guest_active_total", s.get("guest_active", 0)),
                                           "common": s.get("common", 0)}
                else:
                    self._peer_overview = {"installed": s.get("host_installed", 0),
                                           "active": s.get("host_active_total", s.get("host_active", 0)),
                                           "common": s.get("common", 0)}
                self._sync_total_ops = len(plan.get("ops") or [])
                self._sync_bytes_total = max(1, int(s.get("total_bytes") or 0))
                self._sync_total_files = int(s.get("total_files") or 0)
                try:
                    import mod_sync as MS
                    body = MS.format_plan(plan)
                except Exception:
                    body = str(plan)
                self.sync_plan_view.value = body
                self._refresh_plan_panel(plan)
                self.sync_plan_title.value = "同步计划 · 对齐{} · 等待双方确认（{} 项操作 · {} 个额外 Mod）".format(
                    tl, self._sync_total_ops, int(s.get("extra_mods") or 0))
                self.btn_confirm_sync.disabled = self._sync_confirm_evt.is_set()
                self.sync_cur_text.value = "等待双方确认同步计划"
                self.sync_progress.value = 0
                self.sync_stat_text.value = (
                    "计划 {} 项（房主→好友 {} / 好友→房主 {}）· 额外 Mod {} 个（仅停用保留文件）"
                    " · {:.1f} MB · 未处理 {}".format(
                        self._sync_total_ops, s.get("ops_host_to_guest", 0),
                        s.get("ops_guest_to_host", 0), s.get("extra_mods", 0),
                        self._sync_bytes_total / 1048576.0, s.get("unresolved", 0)))
                self._style_stage("exchange", "done", "已交换完整清单")
                self._style_stage("compare", "done", "已生成同步计划")
                self._style_stage("analyze", "running", "等待双方确认…")
                self._stage_detail(
                    title="阶段 3 · 确认同步方案",
                    info="对齐{}；房主→好友 {} 项，好友→房主 {} 项；额外 Mod {} 个（仅停用保留文件）；无法自动处理 {}".format(
                        tl, s.get("ops_host_to_guest", 0), s.get("ops_guest_to_host", 0),
                        s.get("extra_mods", 0), s.get("unresolved", 0)),
                    action="请在步骤 3 核对方案并点击「确认并开始同步」；双方都确认前不会传输或写入任何文件",
                    indeterminate=True, pct_text="等待双方确认…", update=False)
                self.log("已生成对齐{}同步计划：房主→好友 {} 项，好友→房主 {} 项，额外 Mod {} 个，未处理 {}".format(
                    tl, s.get("ops_host_to_guest", 0), s.get("ops_guest_to_host", 0),
                    s.get("extra_mods", 0), s.get("unresolved", 0)))
                self._update_overview()
                self._refresh_wizard()
            elif t == "confirmed_local":
                self.sync_cur_text.value = "你已确认；等待对方确认…"
                self._refresh_action_state()
            elif t == "confirmed_peer":
                if self._sync_confirm_evt.is_set():
                    self.sync_cur_text.value = "双方已确认，准备开始传输…"
                else:
                    self.sync_cur_text.value = "对方已确认；等待你点击「确认并开始同步」…"
            elif t == "op_start":
                op = ev.get("op") or {}
                idx = int(ev.get("idx") or 0) + 1
                total = int(ev.get("total") or self._sync_total_ops or 1)
                self._sync_cur_op = idx
                self._sync_total_ops = total
                self._wizard_phase = "sync"
                self._wait_override = ""
                nm = op.get("name") or op.get("pkg") or ""
                src = "房主" if op.get("from") == "host" else "好友"
                dst = "好友" if op.get("from") == "host" else "房主"
                kind = "安装" if op.get("kind") == "install" else (
                    "更新版本" if op.get("diff") == "version" else "替换文件")
                act = "发送" if ev.get("direction") == "发送" else "接收"
                self._sync_current_pkg = nm
                self.sync_cur_text.value = "正在{}（{}）[{}/{}] {} — {} → {}".format(
                    act, kind, idx, total, nm, src, dst)
                self.sync_current_mod.value = "当前 Mod：{}（{}/{}）".format(nm, idx, total)
                self.sync_current_dir.value = "本机{} · {} → {} · {}".format(act, src, dst, kind)
                self.sync_file_text.value = ""
                self.sync_file_progress.visible = False
                self.sync_file_progress.value = 0
                self.sync_result_view.value = ""
                self.sync_progress.visible = True
                self._style_stage("compare", "done", "")
                self._style_stage("analyze", "done", "同步执行中")
                self._style_stage("report", "running", "同步执行中…")
                self._refresh_wizard()
            elif t == "diag":
                if isinstance(ev.get("diag"), dict):
                    self._sync_diag = ev.get("diag")
            elif t == "progress":
                self._sync_handle_progress(ev)
            elif t == "op_result":
                self._sync_done_ops = int(ev.get("done_ops") or 0)
                self._sync_failed_ops = int(ev.get("failed_ops") or 0)
                self.sync_ops_text.value = "已完成 {} · 失败 {} · 待处理 {}".format(
                    self._sync_done_ops, self._sync_failed_ops,
                    max(0, int(self._sync_total_ops or 0)
                        - self._sync_done_ops - self._sync_failed_ops))
                if not ev.get("ok"):
                    self.log("同步项失败：{} — {}".format(ev.get("op") or ev.get("pkg"),
                                                    ev.get("error") or "未知错误"))
            self.page.update()
        except Exception:
            pass

    def _sync_summary_text(self, res: dict, sess: dict) -> str:
        lines = []
        lines.append("同步后验证：{}".format(
            "一致 ✔（Mod、版本、内容、加载顺序全部相同）" if res.get("ok")
            else "不一致 ✘（仍有差异）"))
        for c in res.get("checks") or []:
            lines.append("  [{}] {:<12} {}".format("✔" if c.get("ok") else "✘",
                                                  c.get("label"), c.get("detail")))
        if res.get("onlyA"):
            lines.append("")
            lines.append("同步后本机仍独有：")
            for r in res["onlyA"][:12]:
                lines.append("   - {}  {}".format(r.get("name"), r.get("ver") or ""))
            if len(res["onlyA"]) > 12:
                lines.append("   … 共 {} 个".format(len(res["onlyA"])))
        if res.get("onlyB"):
            lines.append("")
            lines.append("同步后对方仍独有：")
            for r in res["onlyB"][:12]:
                lines.append("   - {}  {}".format(r.get("name"), r.get("ver") or ""))
            if len(res["onlyB"]) > 12:
                lines.append("   … 共 {} 个".format(len(res["onlyB"])))
        if res.get("contentDiff"):
            lines.append("")
            lines.append("同步后文件内容仍不同：{} 个（详见报告）".format(len(res["contentDiff"])))
        if res.get("verDiff"):
            lines.append("同步后版本仍不同：{} 个（详见报告）".format(len(res["verDiff"])))
        if (self.reports or {}).get("html"):
            lines.append("")
            lines.append("报告：{}".format(os.path.basename(self.reports["html"])))
        return "\n".join(lines)

    def _sync_show_result(self, res: dict, sess: dict) -> None:
        lines = []
        target = sess.get("target") or ("host" if sess.get("policy") == "host"
                                        else ("guest" if sess.get("policy") == "guest" else ""))
        tl = "房主" if target == "host" else ("好友" if target == "guest" else "")
        ok = bool(sess.get("ok")) and bool(res.get("ok")) and not sess.get("ops_failed") \
            and not sess.get("unresolved") and not sess.get("failed") \
            and not (sess.get("unresolved_items") or []) \
            and not (sess.get("conflict_items") or []) \
            and self._result_diff_count(res) == 0
        if ok:
            lines.append("同步结果：对齐成功 ✔  已以{}环境为准完成同步，重新扫描验证：双方 Mod / 版本 / 文件内容 / 加载顺序一致，可以进入游戏".format(tl or "目标"))
        else:
            lines.append("同步结果：未完全成功 ✘  最终验证未通过（不会显示为对齐成功）")
            if res.get("ok"):
                lines.append("  同步后对比：一致 ✔（但仍存在失败或未处理项目，请查看结果统计）")
            else:
                bad = [c for c in (res.get("checks") or []) if not c.get("ok")]
                lines.append("  同步后对比：{}".format("一致 ✔" if res.get("ok")
                                                else "仍存在差异（{} 类）".format(len(bad))))
                for c in bad:
                    lines.append("    ✘ {}：{}".format(c.get("label"), c.get("detail")))
        lines.append("  成功项目：{} 项 / 失败项目：{} 项 / 未处理或跳过：{} 项（冲突 {}）".format(
            sess.get("ops_done", 0), sess.get("ops_failed", 0),
            sess.get("unresolved", 0), sess.get("conflicts", 0)))
        lines.append("  文件：发送 {} · 接收 {} · 复用 {} · 重试 {} · 续传 {} · 网络传输 {:.1f} MB · 耗时 {} 秒".format(
            sess.get("files_sent", 0), sess.get("files_received", 0), sess.get("files_reused", 0),
            sess.get("files_retries", 0), sess.get("resumed_files", 0),
            (sess.get("bytes_network") or 0) / 1048576.0, sess.get("elapsed", 0)))
        if sess.get("config_changed"):
            lines.append("  ModsConfig.xml：已按目标环境统一加载顺序（备份：{}）".format(
                sess.get("config_backup") or sess.get("backup_dir")))
        else:
            lines.append("  ModsConfig.xml：未修改")
        auto_res = sess.get("auto_result") if isinstance(sess.get("auto_result"), dict) else {}
        if auto_res:
            lines.append("  Mod 自动配置：成功安装 {} · 自动启用 {} · 加载顺序调整 {} · 自动配置失败 {} · 未处理 {}".format(
                int(auto_res.get("installed_count") or 0),
                int(auto_res.get("auto_enabled_count") or 0),
                int(auto_res.get("order_adjusted_count") or 0),
                int(auto_res.get("failed_count") or 0),
                int(auto_res.get("unprocessed_count") or 0)))
            if auto_res.get("ok"):
                lines.append("  Mod 环境已自动配置完成")
            elif auto_res.get("status") == "partial":
                lines.append("  Mod 环境部分配置完成（仍有未完成项目，不会显示为全部对齐成功）")
            else:
                lines.append("  Mod 环境自动配置未完成（原配置保持或已回滚）")
            auto_failed = list(auto_res.get("failed_items") or [])
            if auto_failed:
                lines.append("  自动配置失败项目（{}）：".format(len(auto_failed)))
                for f in auto_failed[:15]:
                    lines.append("    - {}（{}）：{}{}".format(
                        f.get("name") or f.get("pkg") or "未知 Mod",
                        f.get("pkg") or "—",
                        f.get("reason") or f.get("error") or "未知原因",
                        "（可重试）" if f.get("retryable") else "（需手动处理后重试）"))
            pending_items = list(auto_res.get("pending_items") or [])
            if pending_items:
                lines.append("  未处理项目（{}）：".format(len(pending_items)))
                for x in pending_items[:15]:
                    lines.append("    - {}（{}）：{}".format(
                        x.get("name") or x.get("pkg") or "未处理",
                        x.get("pkg") or "—", x.get("reason") or "未执行"))
            if auto_res.get("config_ok"):
                lines.append("  提示：配置已写入，启动或重启游戏后生效。")
            elif auto_res.get("config_error"):
                lines.append("  配置错误：{}".format(auto_res.get("config_error")))
            compat_warn = list(auto_res.get("compat_warnings") or [])
            if compat_warn:
                lines.append("  兼容性提示（仅提示，不阻断同步）：")
                for w in compat_warn[:10]:
                    lines.append("    - {}".format(w))
        extra_plan = sess.get("extra_mods_plan") or []
        if extra_plan or sess.get("extra_mods"):
            lines.append("  额外 Mod（不属于目标环境）：{} 个已停用并移出本次联机环境，本地文件全部保留（未删除）".format(
                len(extra_plan) or sess.get("extra_mods", 0)))
            for x in extra_plan[:15]:
                lines.append("    - {}（{}）".format(x.get("name") or x.get("pkg"), x.get("pkg")))
        if sess.get("backup_dir"):
            lines.append("  文件备份目录：{}".format(sess.get("backup_dir")))
        if sess.get("failed"):
            lines.append("  失败项目（{}）：".format(len(sess["failed"])))
            for f in sess["failed"][:10]:
                lines.append("    - {}（{}）：{}".format(f.get("name"), f.get("pkg"), f.get("error")))
        if sess.get("conflict_items"):
            lines.append("  冲突/未替换（{}）：".format(len(sess["conflict_items"])))
            for c in sess["conflict_items"][:10]:
                lines.append("    - {}（{}）：{}".format(c.get("name"), c.get("pkg"), c.get("reason")))
        other = [u for u in (sess.get("unresolved_items") or []) if u.get("kind") != "conflict"]
        if other:
            lines.append("  未处理（{}）：".format(len(other)))
            for u in other[:10]:
                lines.append("    - {}：{}".format(u.get("name") or u.get("pkg") or "提示", u.get("reason")))
        dg = sess.get("diagnostics") or {}
        if isinstance(dg, dict) and dg:
            lines.append("  通信诊断：连接={} · 握手={} · 已发送 {} 字节 · 已接收 {} 字节 · 等待={} · Socket={} · 后台任务={}".format(
                "已建立" if dg.get("connected") else "未建立",
                "完成" if dg.get("handshake_done") else "未完成",
                int(dg.get("bytes_sent") or 0), int(dg.get("bytes_received") or 0),
                dg.get("waiting_for") or "-", dg.get("socket_state") or "-",
                dg.get("task_state") or "-"))
        self.sync_result_view.value = "\n".join(lines)
        self._result_details_expanded = False
        self._refresh_result_details()
        if sess.get("config_changed"):
            self.sync_plan_title.value = "同步计划（已执行 · 以{}环境为准）".format(tl or "目标")
        self._refresh_result_verify(res, sess)

    def _finish_sync(self, out: dict) -> None:
        C = self.C
        _check_cancel(self._cancel_evt)
        out = out or {}
        res = out.get("compare") or {}
        sess = out.get("session") or {}
        self.manifest = out.get("local_manifest") or self.manifest
        self.peer = out.get("peer_manifest") or self.peer
        self._peer_overview = None
        self.result = res
        self.sync_result = sess
        self._wizard_phase = "result"
        self._sync_error = ""
        self._wait_override = ""
        self._update_overview()
        self._refresh_plan_panel(self.sync_plan) if self.sync_plan is not None else None
        self._show_scan_diag(self.manifest, update=False)
        self._style_stage("exchange", "done", "已交换完整清单")
        self._style_stage("compare", "done", "已执行同步计划")
        self._style_stage("analyze", "done", "同步执行完成")
        self._style_stage("report", "running", "正在生成对比报告…")
        self._stage_detail(title="阶段 5 · 同步后验证", info="正在根据重新扫描的真实清单生成验证报告…",
                           action="", pct=None, update=True)
        self._progress(None)
        if res:
            self.reports = write_reports(res, self.report_dir,
                                         hide_paths=not bool(self.show_paths.value))
            self._style_stage("report", "done", "同步验证报告已生成")
            self._render_diff(res)
            self.summary.value = self._sync_summary_text(res, sess)
            if self.mod_table is not None and self.peer is not None:
                try:
                    self.mod_table.update_data(self.manifest, self.peer, res,
                                               hide_paths=not bool(self.show_paths.value))
                except Exception as e:
                    self.log("清单表格渲染失败（不影响同步结果）：{}".format(e))
            self.btn_open_html.disabled = False
            self.btn_open_txt.disabled = False
            self.btn_copy_txt.disabled = False
        self._sync_show_result(res, sess)
        ok = (bool(sess.get("ok")) and bool(res.get("ok"))
              and not sess.get("ops_failed") and not sess.get("unresolved")
              and not sess.get("failed") and self._result_diff_count(res) == 0)
        if ok:
            self._status("同步完成 ✔ 两侧一致", C["green"])
            self.sync_cur_text.value = "同步完成：两侧 Mod 环境一致 ✔"
            self.log("双向同步完成：两侧 Mod 环境一致")
        else:
            parts = []
            if sess.get("ops_failed"):
                parts.append("传输失败 {} 个".format(sess.get("ops_failed")))
            if sess.get("unresolved"):
                parts.append("未处理 {} 项".format(sess.get("unresolved")))
            if sess.get("conflicts"):
                parts.append("冲突 {} 个".format(sess.get("conflicts")))
            if res and not res.get("ok") and not parts:
                parts.append("同步后仍存在差异")
            if not res.get("ok") and res:
                parts.append("最终清单仍有差异")
            self._status("同步完成，但未完全一致", C["orange"])
            self.sync_cur_text.value = "同步结束：" + ("、".join(parts) or "存在未处理项目")
            self.log("双向同步结束，未完全一致：" + ("、".join(parts) or "详见下方结果"))
        self.sync_progress.visible = False
        self.sync_file_progress.visible = False
        self.sync_file_text.value = ""
        self.sync_error_box.visible = False
        self._refresh_result_verify(res, sess)
        self._refresh_wizard()
        self.page.update()

    # ---------------- 对比 ----------------
    def _on_compare(self) -> None:
        if not self._begin_task("compare"):
            self._toast("正在忙，请稍候")
            return
        # 不在这里杀掉已预热的隧道：_run_host/_run_guest 会复用同签名的隧道，仅重建不匹配的旧隧道
        self._page_mode = "sync"
        if self._collab_mode not in ("host", "guest"):
            self._collab_mode = self.role
        self._wait_override = ""
        self._wizard_phase = "prep"
        self._sync_error = ""
        self._local_scan_state = self._local_scan_state if self.manifest else "scanning"
        self.result = None
        self.peer = None
        self.sync_plan = None
        self.sync_result = None
        self._peer_overview = None
        self._plan_details_expanded = False
        self._sync_debug_expanded = False
        self._result_details_expanded = False
        self.sync_result_view.value = ""
        self.sync_result_box.visible = False
        try:
            self._refresh_plan_panel(None)
            self._refresh_verify_running()
        except Exception:
            pass
        self._clear_diff()
        if self.mod_table is not None:
            try:
                self.mod_table.clear()
            except Exception:
                pass
        self._stage_reset()
        if self.manifest is not None:
            self._style_stage("scan", "done", "使用已生成的本机清单")
        self._stage_detail(title="正在连接双方",
                           info="将交换双方完整 Mod 清单（只交换清单，不传输 Mod 文件）",
                           action="", pct=None, update=False)
        self._status("准备连接…", self.C["orange"])
        self._update_overview()
        self._refresh_action_state()
        self._refresh_wizard()
        self.page.update()
        self._start_task_thread(self._compare_worker)

    def _compare_worker(self) -> None:
        try:
            _check_cancel(self._cancel_evt)
            if self.manifest is None:
                self._stage_update("scan", "running", "准备中…")
                self._stage_detail(title="正在扫描本机 Mod", info="准备读取 ModsConfig.xml…",
                                   action="", pct=0.0, pct_text="准备中", update=True)
                self._scan_worker(from_compare=True)
            _check_cancel(self._cancel_evt)
            if self.role == "host":
                self._run_host()
            else:
                self._run_guest()
        except TaskCancelled:
            # 用户手动停止：后台任务在此安全退出，资源由 finally/_end_task 统一释放
            self._fail_active_stage("用户手动停止")
            self._wait_override = "已取消连接；可修改对齐房间信息后重新点击连接。"
            self._status("已停止", self.C["text2"])
            self.log("对比已停止")
        except Exception as e:
            msg = str(e)
            if "740" in msg or "提升" in msg:
                msg = "{}（需要管理员权限：请关闭 MCON，右键「以管理员身份运行」后再试）".format(msg)
            self._fail_active_stage(msg)
            if self._cancel_evt.is_set():
                self._wait_override = "已取消连接；可修改对齐房间信息后重新点击连接。"
                self.log("对比已停止：{}".format(e))
            else:
                friendly = self._friendly_reason(msg)
                if "openp2p" in msg.lower() or "隧道" in msg or "本地代理" in msg:
                    # 登录/建连超时与配对码、端口、防火墙无关：给出准确的排查方向，
                    # 并保留较完整的 OpenP2P 输出（原来只留 100 字，会截掉关键状态行）。
                    hint = "请确认房主端已点击连接并保持在线、加入方填写的 UID 是房主当前 UID，稍等几秒后可重试（配对码在隧道建立后才会校验）。"
                    detail = msg[:240] + ("…" if len(msg) > 240 else "")
                else:
                    hint = "请检查配对码、UID、端口和防火墙后重试。"
                    detail = msg[:100]
                self._wait_override = "连接失败：{}。{}".format(
                    (msg[:180] if len(msg) <= 60 else friendly + "（" + detail + "）"), hint)
                self._status("连接失败", self.C["red"])
                self.log("OpenP2P 隧道状态：PID={} running={} exit_code={}".format(
                    self._tunnel_pid() or "-",
                    bool(getattr(self._tunnel, "running", False)),
                    getattr(self._tunnel, "exit_code", None)))
                self.log("连接失败：{}".format(msg))
                self._toast("连接失败：{}".format(msg))
        finally:
            self._end_task()

    def _on_exchange_event(self, ev: dict) -> None:
        """清单交换阶段的真实事件（来自 exchange_server / exchange_client 回调）"""
        if self._cancel_evt.is_set():
            return
        try:
            t = ev.get("event")
            title = "阶段 2 · 交换好友清单"
            if t == "listen":
                self._wait_override = "已开始监听（端口 {}），正在等待好友连接并交换清单…".format(ev.get("port") or "")
                self._stage_update("exchange", "running", "正在等待好友连入…")
                self._stage_detail(title=title,
                                   info="本机已监听端口 {}，等待好友通过隧道连入…".format(ev.get("port") or ""),
                                   action="配对码校验通过后才会交换清单（超时 {} 秒）".format(ev.get("timeout") or ""),
                                   pct=None, update=True)
            elif t == "connecting":
                self._wait_override = "正在通过隧道连接房主并交换清单…"
                self._stage_update("exchange", "running", "正在通过隧道连接好友…")
                self._stage_detail(title=title,
                                   info="正在通过隧道连接好友（本机代理端口 {}）…".format(ev.get("proxy_port") or ""),
                                   action="连上后先校验配对码，再交换清单", pct=None, update=True)
            elif t == "connected":
                self._wait_override = "已建立连接，正在校验配对码并交换双方完整清单…"
                self._stage_update("exchange", "running", "已相连，正在校验配对码…")
                self._stage_detail(title=title, info="已建立连接：{}".format(ev.get("addr") or ""),
                                   action="正在校验配对码…", pct=None, update=True)
            elif t == "pair_ok":
                self._stage_update("exchange", "running", "配对码校验通过")
                self._stage_detail(title=title, info="配对码校验通过",
                                   action="准备交换双方 Mod 清单（只交换 JSON 清单，不传输 Mod 文件）",
                                   pct=None, update=True)
            elif t == "recv_begin":
                kb = ev.get("kb") or 0
                self._exchange_phase = "recv"
                self._stage_update("exchange", "running", "正在接收好友清单（约 {} KB）".format(kb))
                self._stage_detail(title=title,
                                   info="正在接收好友的 Mod 清单（约 {} KB）…".format(kb),
                                   action="按分片接收并校验完整性",
                                   pct=0.0, pct_text="接收 0%", update=True)
            elif t == "send_begin":
                kb = ev.get("kb") or 0
                self._exchange_phase = "send"
                self._stage_update("exchange", "running", "正在发送本机清单（约 {} KB）".format(kb))
                self._stage_detail(title=title,
                                   info="正在把本机 Mod 清单发送给好友（约 {} KB）…".format(kb),
                                   action="按分片发送并等待对方确认",
                                   pct=0.0, pct_text="发送 0%", update=True)
            elif t in ("recv_chunk", "send_chunk"):
                got, total = ev.get("got") or 0, max(1, ev.get("total") or 1)
                frac = max(0.0, min(1.0, float(got) / float(total)))
                verb = "接收" if t == "recv_chunk" else "发送"
                self._stage_detail(pct=frac, pct_text="{} {}%".format(verb, int(frac * 100)),
                                   update=True)
            elif t == "send_done":
                self._stage_detail(info="本机清单已发送（约 {} KB），等待对方确认…".format(ev.get("kb") or 0),
                                   update=True)
            elif t == "recv_done":
                self._stage_detail(info="已收到好友清单（{} 个启用 Mod）".format(ev.get("count") or 0),
                                   update=True)
            self._refresh_wizard()
            try:
                self.page.update()
            except Exception:
                pass
        except Exception:
            pass

    def _run_host(self) -> None:
        C = self.C
        _check_cancel(self._cancel_evt)
        self._style_stage("exchange", "running", "准备中…")
        self._stage_detail(title="阶段 2 · 交换好友清单", info="正在检查端口与参数…",
                           action="", pct=None, update=True)
        port = self._to_int(self.port_text.value, 1, 65535)
        if not port:
            raise ValueError("端口填写有误（1-65535）")
        pair = (self.pair or "").upper()
        sig = ("host", str(self.uid or "").strip(), int(port), pair)
        with self._prewarm_lock:
            self._prewarm_gen += 1
            timer = self._prewarm_timer
            self._prewarm_timer = None
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            reuse = (self._tunnel_live_sig == sig
                     and bool(getattr(self._tunnel, "running", False)))
        if not reuse:
            # 房间信息已变化或旧隧道不可用：先彻底关闭旧隧道，再检查端口并重建
            if bool(getattr(self._tunnel, "running", False)):
                self._stop_tunnel("房间信息变化，重建隧道")
            if not self._port_free(port):
                raise ValueError("本机 {} 端口已被占用，换一个".format(port))
        self.settings["port"] = port
        self._save_settings()
        args = ["-newconfig", "-token", self._token, "-node", self.uid,
                "-srcport", str(port), "-sharebandwidth", "8"]
        pp = self._pick_free_port()
        if pp:
            args += ["-publicipport", str(pp)]
        if reuse:
            self._status("正在复用已预热的隧道…", C["orange"])
            self._stage_detail(title="阶段 2 · 交换好友清单",
                               info="已提前预热 OpenP2P 隧道，正在完成登录/复用现有隧道，无需重新打洞…",
                               action="等待 openp2p 登录", pct=None, update=True)
            self.log("复用已预热的 OpenP2P 隧道（PID {}），不重复启动".format(self._tunnel_pid() or "-"))
        else:
            self._status("正在启动隧道…", C["orange"])
            self._stage_detail(title="阶段 2 · 交换好友清单",
                               info="正在启动 OpenP2P 隧道（房主 / 监听端）…",
                               action="等待 openp2p 登录", pct=None, update=True)
            self.log("启动 openp2p（房主/监听）：" + " ".join(
                [a if a != self._token else "<token>" for a in args]))
            _check_cancel(self._cancel_evt)
            self._start_tunnel_args(args)
        self.log("等待 openp2p 登录…（PID {}）".format(self._tunnel_pid()))
        try:
            self._wait_tunnel_ready("host")
        except Exception:
            # 复用的预热进程无论已退出还是活着但卡在未就绪，都只重建一次；
            # 不再要求“进程已退出”，避免假死的预热隧道把本次连接直接拖死。
            if reuse and not self._cancel_evt.is_set() and not self._closing:
                self.log("预热的 OpenP2P 隧道未就绪（已退出或超时），重新启动隧道…")
                self._stop_tunnel("预热隧道未就绪，重建")
                _check_cancel(self._cancel_evt)
                self._start_tunnel_args(args)
                self._wait_tunnel_ready("host")
            else:
                raise
        self._tunnel_live_sig = ("host", str(self.uid or "").strip(), int(port), pair)
        self.settings["uid"] = self.uid
        self._save_settings()
        self._wait_override = "已创建对齐房间并等待好友加入：请让好友在「加入对齐房间」填写配对码 {}、你的 UID {} 和游戏端口 {}。".format(pair, self.uid, port)
        self._status("等待对方连入（配对码 {}）…".format(pair), C["orange"])
        self._stage_detail(title="阶段 2 · 交换好友清单",
                           info="隧道已启动，等待好友连入（配对码 {}）…".format(pair),
                           action="请确认好友已填写相同的配对码、本机 UID 和端口", pct=None, update=True)
        self.log("配对码：{}   UID：{}   端口：{}".format(pair, self.uid, port))
        _check_cancel(self._cancel_evt)
        peer = exchange_server(port, pair, self.manifest, self.log, timeout=120.0,
                               on_event=self._on_exchange_event, cancel=self._cancel_evt,
                               handshake_timeout=HANDSHAKE_ATTEMPT_TIMEOUT)
        _check_cancel(self._cancel_evt)
        self.peer = peer
        n_peer = len(peer.get("activeOrder") or [])
        self._stage_update("exchange", "done", "已收到好友清单（{} 个 Mod）".format(n_peer), update=False)
        self.log("已收到对方清单（{} 个启用 Mod）".format(n_peer))
        self._finish_compare()

    def _run_guest(self) -> None:
        C = self.C
        _check_cancel(self._cancel_evt)
        self._style_stage("exchange", "running", "准备中…")
        self._stage_detail(title="阶段 2 · 交换好友清单", info="正在检查配对码与参数…",
                           action="", pct=None, update=True)
        pair = (self.guest_pair.value or "").strip().upper()
        uid = (self.guest_uid.value or "").strip()
        hp = self._to_int(self.guest_port.value, 1, 65535)
        lp = self._to_int(self.guest_local.value, 1, 65535) or hp
        if not pair:
            raise ValueError("请填写对方告诉你的配对码")
        if not uid:
            raise ValueError("请填写对方（房主）的 UID")
        if not hp:
            raise ValueError("对方端口填写有误")
        sig = ("guest", uid, int(hp), int(lp), pair)
        with self._prewarm_lock:
            self._prewarm_gen += 1
            timer = self._prewarm_timer
            self._prewarm_timer = None
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            reuse = (self._tunnel_live_sig == sig
                     and bool(getattr(self._tunnel, "running", False)))
        if not reuse:
            if bool(getattr(self._tunnel, "running", False)):
                self._stop_tunnel("房间信息变化，重建隧道")
            if not self._port_free(lp) or self._local_port_occupied(lp):
                alt = self._pick_free_port()
                if not alt or self._local_port_occupied(alt) or not self._port_free(alt):
                    alt = self._find_free_local_port(lp)
                lp = alt or lp
                self._guest_autofill_guard = True
                try:
                    self.guest_local.value = str(lp)
                finally:
                    self._guest_autofill_guard = False
                self._guest_local_manual = True
                self.settings["guest_local_manual"] = True
                self.log("本机代理端口被占用，改用 {}".format(lp))
            sig = ("guest", uid, int(hp), int(lp), pair)
        self.settings.update({"guest_uid": uid, "guest_port": hp, "guest_local": lp,
                              "guest_local_manual": bool(self._guest_local_manual)})
        self._save_settings()
        args = ["-newconfig", "-token", self._token, "-node", self._gen_uid(),
                "-peernode", uid, "-dstport", str(hp), "-srcport", str(lp),
                "-sharebandwidth", "8"]
        pp = self._pick_free_port()
        if pp:
            args += ["-publicipport", str(pp)]
        if reuse:
            self._status("正在复用已预热的隧道…", C["orange"])
            self._stage_detail(title="阶段 2 · 交换好友清单",
                               info="已提前预热 OpenP2P 隧道（本机代理端口 {}），正在完成打洞/复用现有隧道…".format(lp),
                               action="等待 openp2p 本地代理监听", pct=None, update=True)
            self.log("复用已预热的 OpenP2P 隧道（PID {}，代理端口 {}），不重复启动".format(
                self._tunnel_pid() or "-", lp))
        else:
            self._status("正在启动隧道…", C["orange"])
            self._stage_detail(title="阶段 2 · 交换好友清单",
                               info="正在启动 OpenP2P 隧道（加入方）…",
                               action="等待 openp2p 登录", pct=None, update=True)
            self.log("启动 openp2p（加入方）：" + " ".join(
                [a if a != self._token else "<token>" for a in args]))
            _check_cancel(self._cancel_evt)
            self._start_tunnel_args(args)
        self.log("等待 openp2p 本地代理监听…（PID {}）".format(self._tunnel_pid()))
        try:
            self._wait_tunnel_ready("guest")
        except Exception:
            # 同房主流程：预热进程活着但未就绪同样只重建一次，避免卡死连接。
            if reuse and not self._cancel_evt.is_set() and not self._closing:
                self.log("预热的 OpenP2P 隧道未就绪（已退出或超时），重新启动隧道…")
                self._stop_tunnel("预热隧道未就绪，重建")
                _check_cancel(self._cancel_evt)
                self._start_tunnel_args(args)
                self._wait_tunnel_ready("guest")
            else:
                raise
        self._tunnel_live_sig = ("guest", uid, int(hp), int(lp), pair)
        self._wait_override = "隧道已启动，正在通过隧道连接房主并交换清单…"
        self._status("正在通过隧道连接对方…", C["orange"])
        self._stage_detail(title="阶段 2 · 交换好友清单",
                           info="隧道已启动，正在通过隧道连接好友…",
                           action="连上后校验配对码并交换清单", pct=None, update=True)
        _check_cancel(self._cancel_evt)
        peer = exchange_client(uid, lp, pair, self.manifest, self.log, timeout=120.0,
                               on_event=self._on_exchange_event, cancel=self._cancel_evt,
                               handshake_timeout=HANDSHAKE_ATTEMPT_TIMEOUT)
        _check_cancel(self._cancel_evt)
        self.peer = peer
        n_peer = len(peer.get("activeOrder") or [])
        self._stage_update("exchange", "done", "已收到好友清单（{} 个 Mod）".format(n_peer), update=False)
        self.log("已收到对方清单（{} 个启用 Mod）".format(n_peer))
        self._finish_compare()

    def _on_compare_stage(self, ev: dict) -> None:
        """compare() 的阶段回调（真实进度：集合比较 → 逐 Mod 分析 → 汇总）"""
        if self._cancel_evt.is_set():
            return
        try:
            kind = ev.get("kind")
            if kind == "set":
                self._style_stage("compare", "done",
                                  "本机 {} · 好友 {} · 共有 {}".format(
                                      ev.get("totalA"), ev.get("totalB"), ev.get("common")))
                self._stage_update("analyze", "running", "正在分析文件差异与加载顺序…")
                n_common = int(ev.get("common") or 0)
                self._stage_detail(
                    title="阶段 4 · 分析文件差异、加载顺序与依赖",
                    info="共有 {} 个 Mod 需要逐个比对（仅本机独有 {} / 仅好友独有 {}）".format(
                        n_common, ev.get("onlyA"), ev.get("onlyB")),
                    action="比对版本、文件内容指纹、相对加载顺序和依赖关系",
                    pct=0.0 if n_common else 1.0,
                    pct_text="0 / {}".format(n_common), update=True)
            elif kind == "analyze":
                done, total = int(ev.get("done") or 0), max(1, int(ev.get("total") or 1))
                name = clean_display_name(ev.get("name")) or ev.get("pkg") or ""
                self._stage_detail(
                    title="阶段 4 · 分析文件差异、加载顺序与依赖",
                    info="已分析 {} / {} 个共有 Mod · 当前：{}".format(done, total, name),
                    action="正在检查版本与文件内容指纹…",
                    pct=float(done) / float(total),
                    pct_text="分析 {} / {}".format(done, total), update=True)
            elif kind == "analyze_done":
                detail = "版本不同 {} · 内容不同 {} · 顺序移动 {} · 依赖逆序 {}".format(
                    ev.get("ver", 0), ev.get("content", 0), ev.get("moved", 0), ev.get("inv", 0))
                self._stage_update("analyze", "done", detail, update=False)
                self._stage_detail(title="阶段 4 完成", info=detail,
                                   action="下一步：汇总一致性校验并生成报告",
                                   pct=1.0, pct_text="分析完成", update=True)
        except Exception:
            pass

    def _finish_compare(self) -> None:
        C = self.C
        _check_cancel(self._cancel_evt)
        peer_n = len((self.peer or {}).get("activeOrder") or [])
        mine_n = len((self.manifest or {}).get("activeOrder") or [])
        self._status("比对中…", C["orange"])
        self._style_stage("compare", "running", "正在比较双方启用的 Mod…")
        self._stage_detail(title="阶段 3 · 比较双方 Mod 信息",
                           info="正在比较启用集合、共有 Mod 与版本信息…",
                           action="", pct=None, update=True)
        res = compare(self.manifest, self.peer, hide_paths=not bool(self.show_paths.value),
                      on_stage=self._on_compare_stage, cancel=self._cancel_evt)
        _check_cancel(self._cancel_evt)
        self.result = res
        # 阶段 5：生成比对结果（报告落盘 + 清单表格渲染）
        self._style_stage("report", "running", "正在生成 HTML / TXT 报告…")
        self._stage_detail(title="阶段 5 · 生成比对结果",
                           info="正在把比对结果写入 HTML / TXT 报告…",
                           action="并整理双方 Mod 清单用于界面展示", pct=None, update=True)
        self.reports = write_reports(res, self.report_dir,
                                     hide_paths=not bool(self.show_paths.value))
        _check_cancel(self._cancel_evt)
        self._style_stage("report", "done", "HTML + TXT 报告已生成")
        self._progress(None)
        if res["ok"]:
            self._status("两侧一致 ✔", C["green"])
        else:
            self._status("存在差异 ✘", C["red"])
        bad = [c for c in res["checks"] if not c["ok"]]
        lines = []
        lines.append("结论：{}".format("一致 ✔（Mod、版本、内容、顺序全部相同）"
                                       if res["ok"] else "不一致 ✘（{} 类问题）".format(len(bad))))
        for c in res["checks"]:
            lines.append("  [{}] {:<12} {}".format("✔" if c["ok"] else "✘", c["label"], c["detail"]))
        if res["onlyA"]:
            lines.append("")
            lines.append("仅本机有（对方缺）：")
            for r in res["onlyA"][:15]:
                lines.append("   - {}  {}".format(r["name"], r["ver"] or ""))
            if len(res["onlyA"]) > 15:
                lines.append("   … 共 {} 个".format(len(res["onlyA"])))
        if res["onlyB"]:
            lines.append("")
            lines.append("仅对方有（本机缺）：")
            for r in res["onlyB"][:15]:
                lines.append("   - {}  {}".format(r["name"], r["ver"] or ""))
            if len(res["onlyB"]) > 15:
                lines.append("   … 共 {} 个".format(len(res["onlyB"])))
        if res["order"]["moved"]:
            lines.append("")
            lines.append("加载顺序差异（前 10 项）：")
            for r in res["order"]["moved"][:10]:
                lines.append("   - {:<28} 本机第{}位 / 对方第{}位".format(r["name"][:28], r["idxA"], r["idxB"]))
        if res["contentDiff"]:
            lines.append("")
            lines.append("文件内容不同：{} 个（详见报告）".format(len(res["contentDiff"])))
        lines.append("")
        lines.append("报告：{}".format(os.path.basename(self.reports["html"])))
        self.summary.value = "\n".join(lines)
        # 纯展示：把同一份比对结果按类别渲染到摘要下方（不影响报告与数据）
        self._render_diff(res)
        # V3：双方 Mod 清单（逐 Mod 表格 + 筛选 + 详情），只读展示同一份结果
        if self.mod_table is not None:
            try:
                self.mod_table.update_data(self.manifest, self.peer, res,
                                           hide_paths=not bool(self.show_paths.value))
            except Exception as e:
                self.log("清单表格渲染失败（不影响报告）：{}".format(e))
        self._stage_detail(
            title="比对完成",
            info="结果：{} · 本机 {} 个启用 Mod / 好友 {} 个启用 Mod".format(
                "一致 ✔" if res["ok"] else "不一致 ✘（{} 类问题）".format(len(bad)),
                mine_n, peer_n),
            action="下一步：选择同步目标，点击「开始同步」生成方案；双方确认后才会写入文件。",
            pct=None, update=False)
        self.btn_open_html.disabled = False
        self.btn_open_txt.disabled = False
        self.btn_copy_txt.disabled = False
        self.log("报告已生成：{}".format(self.reports["html"]))
        self._wait_override = ""
        self._wizard_phase = "confirm"
        self._update_overview()
        self._refresh_wizard()
        self.page.update()
        # 仅当界面切到确认阶段且隧道仍真实就绪时标记为可复用；否则同步阶段会自动重建
        self._keep_tunnel_for_sync = bool(self._tunnel_live_matches(self._tunnel_live_sig))

    @staticmethod
    def _to_int(v, lo: int, hi: int):
        try:
            n = int(str(v).strip())
        except Exception:
            return None
        if n < lo or n > hi:
            return None
        return n

    def _port_free(self, port: int) -> bool:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            s.close()
            return True
        except OSError:
            return False

    def _reset_after_disconnect(self) -> None:
        """空闲停止/断开连接后清理对齐会话，回到房间信息表单，避免残留“已连接”状态。"""
        self.result = None
        self.peer = None
        self.sync_plan = None
        self.sync_result = None
        self._peer_overview = None
        self._sync_error = ""
        self._wizard_phase = "prep"
        self._wait_override = "已断开对齐房间连接；可修改房间信息后重新连接。"
        self._plan_details_expanded = False
        self._sync_debug_expanded = False
        self._result_details_expanded = False
        try:
            self.sync_result_view.value = ""
            self.sync_result_box.visible = False
            self._refresh_plan_panel(None)
            self._refresh_verify_running()
            self._refresh_direction_style()
            self._clear_diff()
            if self.mod_table is not None:
                self.mod_table.clear()
        except Exception:
            pass

    def _on_stop(self) -> None:
        """请求停止当前后台任务或断开已保留的对齐连接：置取消信号 + 杀掉本模块隧道进程。
        后台线程在安全点（扫描/等待连接/收发分片/比对）收到信号后退出并调用 _end_task 复位界面。
        幂等：快速重复点击安全，不重复写日志、不抛异常。"""
        first = not self._cancel_evt.is_set()
        self._cancel_prewarm()
        had_tunnel = (self._tunnel_live_matches(self._tunnel_live_sig)
                      or bool(getattr(self._tunnel, "running", False)))
        self._cancel_evt.set()
        try:
            self._sync_reject_evt.set()
        except Exception:
            pass
        try:
            self._stop_tunnel("用户取消")
        except Exception:
            pass
        with self._task_lock:
            active = bool(self._busy)
            kind = self._task_kind
        # 界面：把正在进行的阶段立即标成「已取消」，不让用户误以为还在推进
        try:
            running = [k for k, _ in STAGE_DEFS if self._stage_state.get(k) == "running"]
            for k in running:
                self._style_stage(k, "cancelled", "用户手动停止")
            if running:
                what = "同步" if kind == "sync" else "对比"
                self._stage_detail(title="已停止",
                                   info="你手动停止了本次{}；未执行的阶段不会继续。".format(what),
                                   action="", update=False)
                self.progress.visible = False
                self.progress_text.visible = False
            if kind == "sync" and active:
                self.sync_cur_text.value = "正在停止…"
                self.sync_progress.visible = False
                self.sync_file_text.value = ""
        except Exception:
            pass
        if active:
            # 后台线程收尾期间先显示「正在停止…」，线程真正退出后由 _end_task 置为「已停止」
            self._status("正在停止…", self.C["text2"])
        elif first:
            self._status("已停止", self.C["text2"])
        if first and active:
            self.log("用户手动停止")
        if first and not active and had_tunnel:
            self._reset_after_disconnect()
            self.log("用户手动停止：已关闭对齐房间连接并结束 OpenP2P 隧道")
            self._status("已停止", self.C["text2"])
        try:
            self._refresh_action_state()
            self._refresh_wizard()
            self.page.update()
        except Exception:
            pass

    # ---------------- 显隐（由 main.py 调用） ----------------
    def _on_back(self) -> None:
        if self._busy:
            self._toast("任务进行中，请先取消或等待完成")
            return
        if self._page_mode == "sync":
            self._go_local()
            return
        cb = getattr(self, "on_back", None)
        if callable(cb):
            cb()

    def set_visible(self, vis: bool) -> None:
        self.container.visible = vis
        if not vis:
            # 离开 Mod 管理页面时彻底停止后台任务/保留隧道，避免端口和 OpenP2P 进程残留
            self._cancel_prewarm()
            try:
                if self._busy:
                    self._on_stop()
                elif (self._tunnel_live_matches(self._tunnel_live_sig)
                      or bool(getattr(self._tunnel, "running", False))):
                    self._stop_tunnel("离开 Mod 管理页面")
                    if self._page_mode == "sync":
                        self._reset_after_disconnect()
                    self._refresh_action_state()
                    self._refresh_wizard()
            except Exception:
                pass
        else:
            self._schedule_prewarm_tunnel(0.35)
        try:
            self.page.update()
        except Exception:
            pass
        if vis:
            try:
                self._maybe_auto_scan_local()
            except Exception:
                pass


    # ================= V4.4 本机 Mod 管理 / 两级交互 =================
    def _set_local_scan_progress(self, val, text=None, visible=None) -> None:
        try:
            if text is not None:
                self.local_scan_text.value = text
                self._local_scan_progress_base = text
                if self._local_scan_state == "scanning":
                    self.ov_local_status.value = "正在扫描…"
                    self.ov_local_status_detail.value = text[:180]
            if val is None:
                self.local_scan_progress.visible = False
                self.local_scan_text.visible = False
            else:
                self.local_scan_progress.visible = True
                self.local_scan_progress.value = max(0.0, min(1.0, float(val)))
                if text is not None:
                    self.local_scan_text.visible = True
                if visible is not None:
                    self.local_scan_progress.visible = bool(visible)
            if hasattr(self, "local_scan_status_box"):
                self.local_scan_status_box.visible = bool(
                    self.local_scan_progress.visible or self.local_scan_text.visible)
        except Exception:
            pass

    def _toggle_paths(self) -> None:
        self._paths_expanded = not self._paths_expanded
        try:
            self.local_paths_body.visible = self._paths_expanded
            self.btn_paths_toggle.text = ("扫描位置设置 ▴" if self._paths_expanded
                                          else "扫描位置设置 ▾")
            self.page.update()
        except Exception:
            pass

    def _toggle_local_list(self) -> None:
        self._local_list_expanded = not self._local_list_expanded
        try:
            self.local_list_body.visible = self._local_list_expanded
            self.local_list_arrow.value = "▴" if self._local_list_expanded else "▾"
            self._refresh_local_mod_list()
            self.page.update()
        except Exception:
            pass

    def _on_local_search_change(self, e=None) -> None:
        try:
            self._local_search = str(e.control.value or "") if e is not None and hasattr(e, "control") else str(self.local_search.value or "")
        except Exception:
            self._local_search = ""
        self._refresh_local_mod_list()
        try:
            self.page.update()
        except Exception:
            pass

    def _clear_local_search(self) -> None:
        self._local_search = ""
        try:
            self.local_search.value = ""
            self._refresh_local_mod_list()
            self.page.update()
        except Exception:
            pass

    def _toggle_local_anomalies(self) -> None:
        self._local_anomaly_expanded = not self._local_anomaly_expanded
        try:
            self.local_anomaly_box.visible = bool(
                self._local_anomaly_expanded and self.local_anomaly_bar.visible)
            self.btn_local_anomalies.text = (
                "收起异常详情 ▴" if self._local_anomaly_expanded else "查看异常详情 ▾")
            self.page.update()
        except Exception:
            pass

    def _refresh_local_mod_list(self) -> None:
        """用真实扫描清单渲染本机 Mod 列表（名称 / PackageId / 版本 / 启用状态）。"""
        try:
            C = self.C
            entries = []
            scanning = bool(self._local_scan_state == "scanning" or
                            (self._busy and self._task_kind == "scan"))
            if self.manifest:
                installed = (self.manifest.get("installedMods") or [])
                installed_pkgs = set()
                for x in installed:
                    pkg = str(x.get("pkg") or "")
                    if pkg:
                        installed_pkgs.add(pkg.lower())
                    nm = clean_display_name(x.get("name")) or str(x.get("folder") or "") or pkg or "未命名 Mod"
                    entries.append({
                        "name": nm,
                        "pkg": pkg or "—",
                        "ver": str(x.get("ver") or "").strip() or "—",
                        "enabled": bool(x.get("enabled")),
                        "valid": bool(x.get("valid", True)),
                        "missing": False,
                        "reason": str(x.get("reason") or ""),
                        "src": str(x.get("src") or ""),
                    })
                # 启用列表中缺失目录的 Mod 也作为「目录缺失」显示，避免用户看不到
                struct = (self.manifest.get("structure") or {})
                for m in (struct.get("missing") or []):
                    pkg = str(m.get("pkg") or "")
                    if pkg.lower() in installed_pkgs:
                        continue
                    entries.append({
                        "name": pkg or "未命名 Mod",
                        "pkg": pkg or "—",
                        "ver": "—",
                        "enabled": True,
                        "valid": False,
                        "missing": True,
                        "reason": "已启用但未找到 Mod 目录",
                        "src": "missing",
                    })
            entries.sort(key=lambda x: (not x["enabled"], not x["valid"],
                                        x["name"].lower(), x["pkg"].lower()))
            self._local_mod_entries = entries
            q = (self._local_search or "").strip().lower()
            if q:
                shown = [x for x in entries if q in (x["name"] + " " + x["pkg"] + " " + x["ver"]).lower()]
            else:
                shown = entries
            total = len(entries)
            self.local_list_count.value = "共 {} 个".format(total) if total else ""
            if q:
                self.local_list_hint.value = "匹配 {} / {} 个".format(len(shown), total)
            elif self._local_list_expanded:
                self.local_list_hint.value = "点击标题收起列表"
            else:
                self.local_list_hint.value = "展开查看本机已安装的 Mod"
            if not total:
                self.local_list_empty.visible = True
                self.local_list_scroll.visible = False
                self.local_list_rows.controls = []
                # 更新空状态说明
                try:
                    col = self.local_list_empty.content
                    if scanning:
                        col.controls[1].value = "正在扫描本机 Mod…"
                        col.controls[2].value = "扫描完成后会显示真实的 Mod 名称、PackageId、版本与启用状态。"
                    elif self._local_scan_state == "failed":
                        col.controls[1].value = "扫描失败，暂无 Mod 列表"
                        col.controls[2].value = (self._local_scan_message[:120] or
                                                 "请打开「扫描位置设置」检查 ModsConfig.xml 与 Mod 目录。")
                    else:
                        col.controls[1].value = "尚未扫描本机 Mod"
                        col.controls[2].value = "点击上方「扫描本机 Mod」后，这里会显示真实的 Mod 列表。"
                except Exception:
                    pass
                return
            if not shown:
                self.local_list_empty.visible = True
                self.local_list_scroll.visible = False
                self.local_list_rows.controls = []
                try:
                    col = self.local_list_empty.content
                    col.controls[1].value = "没有匹配的 Mod"
                    col.controls[2].value = "试试清空搜索词，或搜索 Mod 名称 / PackageId。"
                except Exception:
                    pass
                return
            self.local_list_empty.visible = False
            self.local_list_scroll.visible = True
            rows = []
            for idx, x in enumerate(shown):
                if not x["valid"]:
                    status_txt = "目录缺失" if x["missing"] else "异常"
                    status_color = C["orange"] if x["missing"] else C["red"]
                elif x["enabled"]:
                    status_txt, status_color = "已启用", C["green"]
                else:
                    status_txt, status_color = "未启用", C["text3"]
                rows.append(ft.Container(
                    content=ft.Row([
                        ft.Text(x["name"], size=12, color=C["text"],
                                weight=ft.FontWeight.W_500 if (x["valid"] and x["enabled"])
                                else ft.FontWeight.NORMAL,
                                expand=3, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
                                no_wrap=True, tooltip=x["name"]),
                        ft.Text(x["pkg"], size=11.5, color=C["text2"],
                                font_family=FONT_MONO, expand=3, max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
                        ft.Text(x["ver"], size=11.5, color=C["text2"], width=100,
                                max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
                        ft.Text(status_txt, size=11.5, color=status_color, width=86,
                                text_align=ft.TextAlign.RIGHT, max_lines=1,
                                tooltip=x["reason"] or None),
                    ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    padding=ft.padding.symmetric(7, 8),
                    bgcolor=(C["panel"] if idx % 2 == 0 else "#00000000"),
                    border=ft.border.only(bottom=ft.BorderSide(1, C["line"])),
                ))
            self.local_list_rows.controls = rows
        except Exception:
            pass

    # ---------------- 端口提示与加入方自动填充 ----------------
    def _local_port_occupied(self, port) -> bool:
        try:
            port = int(port)
        except Exception:
            return False
        if port < 1 or port > 65535:
            return False
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except Exception:
                    pass
            s.bind(("0.0.0.0", port))
        except OSError:
            return True
        finally:
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
        try:
            p = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            p.settimeout(0.08)
            r = p.connect_ex(("127.0.0.1", port))
            p.close()
            if r == 0:
                return True
        except Exception:
            pass
        return False

    def _find_free_local_port(self, start) -> int:
        try:
            base = int(start)
        except Exception:
            base = 25666
        base = max(1025, min(65000, base))
        for p in list(range(base + 1, 65535)) + list(range(1025, base)):
            if not self._local_port_occupied(p):
                return p
        return 0

    def _on_host_port_change(self, e=None) -> None:
        try:
            if e is not None and getattr(e, "control", None) is not None:
                self.port_text.value = str(e.control.value or "").strip()
        except Exception:
            pass
        self._refresh_port_hints()
        self._schedule_prewarm_tunnel(0.7)
        try:
            self.page.update()
        except Exception:
            pass

    def _on_guest_pair_change(self, e=None) -> None:
        try:
            if e is not None and getattr(e, "control", None) is not None:
                self.guest_pair.value = str(e.control.value or "").strip()
        except Exception:
            pass
        self._guest_pair_manual = bool(str(self.guest_pair.value or "").strip())
        self._schedule_prewarm_tunnel(0.9)

    def _on_guest_uid_change(self, e=None) -> None:
        try:
            if e is not None and getattr(e, "control", None) is not None:
                self.guest_uid.value = str(e.control.value or "").strip()
        except Exception:
            pass
        self._guest_uid_manual = bool(str(self.guest_uid.value or "").strip())
        self._schedule_prewarm_tunnel(0.9)

    def _on_guest_port_change(self, e=None) -> None:
        try:
            if e is not None and getattr(e, "control", None) is not None:
                self.guest_port.value = str(e.control.value or "").strip()
                self._guest_port_manual = bool(str(self.guest_port.value or "").strip())
        except Exception:
            pass
        if not self._guest_local_manual:
            self._apply_guest_autofill(force=True)
        self._refresh_port_hints()
        self._schedule_prewarm_tunnel(0.9)
        try:
            self.page.update()
        except Exception:
            pass

    def _on_guest_local_change(self, e=None) -> None:
        if self._guest_autofill_guard:
            return
        try:
            if e is not None and getattr(e, "control", None) is not None:
                self.guest_local.value = str(e.control.value or "").strip()
        except Exception:
            pass
        local_raw = str(self.guest_local.value or "").strip()
        host_raw = str(self.guest_port.value or "").strip()
        manual = bool(local_raw != host_raw)
        changed = (manual != self._guest_local_manual)
        self._guest_local_manual = manual
        self.settings["guest_local_manual"] = manual
        if changed:
            self._save_settings()
        self._refresh_port_hints()
        self._schedule_prewarm_tunnel(0.8)
        try:
            self.page.update()
        except Exception:
            pass

    def _apply_guest_autofill(self, force: bool = False) -> None:
        if self._guest_local_manual:
            return
        host_raw = str(self.guest_port.value or "").strip()
        if not host_raw:
            return
        if force or str(self.guest_local.value or "").strip() != host_raw:
            self._guest_autofill_guard = True
            try:
                self.guest_local.value = host_raw
            finally:
                self._guest_autofill_guard = False

    def _use_host_port_for_local(self) -> None:
        host_raw = str(self.guest_port.value or "").strip()
        if not host_raw:
            self._toast("请先填写房主游戏端口")
            return
        self._guest_autofill_guard = True
        try:
            self.guest_local.value = host_raw
        finally:
            self._guest_autofill_guard = False
        self._guest_local_manual = False
        self.settings["guest_local_manual"] = False
        self.settings["guest_local"] = self._to_int(host_raw, 1, 65535) or host_raw
        self._save_settings()
        self._refresh_port_hints()
        self._schedule_prewarm_tunnel(0.1)
        try:
            self.page.update()
        except Exception:
            pass

    def _use_free_local_port(self) -> None:
        cur = self._to_int(self.guest_local.value, 1, 65535) or self._to_int(self.guest_port.value, 1, 65535) or 25666
        p = self._find_free_local_port(cur)
        if not p:
            self._toast("没有找到可用空闲端口，请手动填写其他端口")
            return
        self._guest_autofill_guard = True
        try:
            self.guest_local.value = str(p)
        finally:
            self._guest_autofill_guard = False
        self._guest_local_manual = True
        self.settings["guest_local_manual"] = True
        self.settings["guest_local"] = p
        self._save_settings()
        self._refresh_port_hints()
        self._schedule_prewarm_tunnel(0.1)
        self._toast("已改用空闲本机端口 {}".format(p))
        try:
            self.page.update()
        except Exception:
            pass

    def _refresh_port_hints(self) -> None:
        try:
            C = self.C
            hp = self._to_int(self.port_text.value, 1, 65535)
            if not hp:
                self.host_port_hint.value = "请输入 1-65535 的游戏端口"
                self.host_port_hint.color = C["orange"]
            elif self._local_port_occupied(hp):
                self.host_port_hint.value = "端口 {} 已被占用，请换一个未被占用的游戏端口".format(hp)
                self.host_port_hint.color = C["orange"]
            else:
                self.host_port_hint.value = "游戏端口 {} 可用；好友加入时会使用这个端口".format(hp)
                self.host_port_hint.color = C["green"]

            ghp = self._to_int(self.guest_port.value, 1, 65535)
            if not ghp:
                self.guest_port_hint.value = "请输入房主告诉你的游戏端口（1-65535）"
                self.guest_port_hint.color = C["orange"]
            else:
                self.guest_port_hint.value = "房主游戏端口：{}（房主创建对齐房间时填写的值）".format(ghp)
                self.guest_port_hint.color = C["text3"]

            glp = self._to_int(self.guest_local.value, 1, 65535)
            occupied = bool(glp and self._local_port_occupied(glp))
            if not glp:
                self.guest_local_hint.value = "请输入本机端口（1-65535）；默认与房主游戏端口相同"
                self.guest_local_hint.color = C["orange"]
                self.btn_guest_free_port.visible = False
                self.btn_guest_local_auto.visible = bool(self._guest_local_manual)
            elif occupied:
                self.guest_local_hint.value = (
                    "本机端口 {} 已被占用：可点击「换一个空闲端口」，或手动改成其他端口。".format(glp))
                self.guest_local_hint.color = C["orange"]
                self.btn_guest_free_port.visible = True
                self.btn_guest_local_auto.visible = False
            elif self._guest_local_manual:
                self.guest_local_hint.value = (
                    "已手动设置本机端口 {}，不会被房主端口自动覆盖。".format(glp))
                self.guest_local_hint.color = C["text2"]
                self.btn_guest_free_port.visible = False
                self.btn_guest_local_auto.visible = True
            else:
                self.guest_local_hint.value = (
                    "已自动使用房主游戏端口 {} 作为本机端口（可手动修改）。".format(glp))
                self.guest_local_hint.color = C["green"]
                self.btn_guest_free_port.visible = False
                self.btn_guest_local_auto.visible = False
        except Exception:
            pass

    def _set_guest_paste_msg(self, text: str, tone: str = "info") -> None:
        try:
            self.guest_paste_msg.value = text or ""
            self.guest_paste_msg.visible = bool(text)
            self.guest_paste_msg.color = (self.C["green"] if tone == "success"
                                          else self.C["red"] if tone == "error"
                                          else self.C["text2"])
        except Exception:
            pass

    def _start_paste_room_info(self) -> None:
        """点击「一键粘贴房间信息」：后台读取剪贴板，避免阻塞 UI 主线程。"""
        if self._busy:
            self._toast("正在忙，请稍候")
            return
        if getattr(self, "_paste_room_busy", False):
            return
        self._paste_room_busy = True
        try:
            self.btn_paste_room_info.disabled = True
            self._set_guest_paste_msg("正在读取 Windows 剪贴板…", "info")
            self.page.update()
        except Exception:
            pass
        try:
            threading.Thread(target=self._paste_room_worker, daemon=True,
                             name="mcon-paste-room").start()
        except Exception as e:
            self._finish_paste_room_info(None, "无法启动剪贴板读取线程（{}）".format(e))

    def _paste_room_worker(self) -> None:
        text = None
        err = ""
        try:
            text, err = _read_windows_clipboard_text()
        except Exception as e:
            err = str(e) or "未知错误"
        try:
            self._finish_paste_room_info(text, err)
        except Exception:
            pass

    def _finish_paste_room_info(self, raw_text, read_error: str = "") -> None:
        self._paste_room_busy = False
        try:
            self.btn_paste_room_info.disabled = False
        except Exception:
            pass
        if read_error:
            msg = "读取剪贴板失败：{}。请确认剪贴板可用后重试，或直接手动填写房间信息。".format(read_error)
            self._set_guest_paste_msg(msg, "error")
            self._toast("读取剪贴板失败：{}".format(read_error))
            try:
                self.page.update()
            except Exception:
                pass
            return
        info, err = _parse_room_info_text(raw_text)
        if err:
            self._set_guest_paste_msg(err, "error")
            self._toast(err)
            try:
                self.page.update()
            except Exception:
                pass
            return
        try:
            applied, kept = [], []
            # 配对码
            cur = str(self.guest_pair.value or "").strip()
            if self._guest_pair_manual and cur:
                kept.append("配对码")
            else:
                self.guest_pair.value = info["pair"]
                self._guest_pair_manual = False
                applied.append("配对码")
            # 房主 UID
            cur = str(self.guest_uid.value or "").strip()
            if self._guest_uid_manual and cur:
                kept.append("房主 UID")
            else:
                self.guest_uid.value = info["uid"]
                self._guest_uid_manual = False
                applied.append("房主 UID")
            # 房主游戏端口
            cur_port = str(self.guest_port.value or "").strip()
            if self._guest_port_manual and cur_port:
                kept.append("房主游戏端口")
                host_port_final = cur_port
            else:
                host_port_final = str(info["port"])
                self.guest_port.value = host_port_final
                self._guest_port_manual = False
                applied.append("房主游戏端口")
            # 本机端口：玩家手动改过就保留；否则跟随房主端口（或房间信息里显式给出的本机端口）
            cur_local = str(self.guest_local.value or "").strip()
            if self._guest_local_manual and cur_local:
                kept.append("本机端口")
            else:
                explicit_local = info.get("local_port")
                target_local = str(explicit_local) if explicit_local else host_port_final
                self._guest_autofill_guard = True
                try:
                    self.guest_local.value = target_local
                finally:
                    self._guest_autofill_guard = False
                self._guest_local_manual = bool(
                    explicit_local and str(explicit_local) != host_port_final)
                applied.append("本机端口")
            self.settings.update({
                "guest_uid": str(self.guest_uid.value or "").strip(),
                "guest_port": self._to_int(self.guest_port.value, 1, 65535) or str(
                    self.guest_port.value or "").strip(),
                "guest_local": self._to_int(self.guest_local.value, 1, 65535) or str(
                    self.guest_local.value or "").strip(),
                "guest_local_manual": bool(self._guest_local_manual),
            })
            self._save_settings()
            self._refresh_port_hints()
            self._schedule_prewarm_tunnel(0.05)
            summary = ("已粘贴房间信息：配对码 {}，房主 UID {}，房主游戏端口 {}，本机端口 {}。"
                       "请检查信息无误后再点击加入。").format(
                str(self.guest_pair.value or "").strip().upper(),
                str(self.guest_uid.value or "").strip(),
                str(self.guest_port.value or "").strip(),
                str(self.guest_local.value or "").strip())
            if kept:
                summary += " 已保留你手动修改的字段：{}，未被覆盖。".format("、".join(kept))
            self._set_guest_paste_msg(summary, "success")
            if kept and not applied:
                self._toast("已读取房间信息；手动修改的字段均已保留")
            elif kept:
                self._toast("已粘贴房间信息（保留手动修改字段），请检查后加入")
            else:
                self._toast("已粘贴房间信息，请检查后加入")
        except Exception as e:
            self._set_guest_paste_msg("粘贴房间信息失败：{}".format(e), "error")
            self._toast("粘贴房间信息失败：{}".format(e))
        try:
            self.page.update()
        except Exception:
            pass

    def _copy_room_info(self) -> None:
        port = self._to_int(self.port_text.value, 1, 65535) or str(self.port_text.value or "").strip()
        txt = "对齐房间信息（MCON Mod 管理）\n配对码：{}\n房主 UID：{}\n游戏端口：{}".format(
            (self.pair or "").upper(), self.uid, port)
        self._copy(txt)


    def _sync_subview(self) -> str:
        """当前应展示的界面层级 / 子视图（纯状态推导，不修改业务状态）。"""
        if self._page_mode != "sync":
            return "local"
        if self.sync_result is not None:
            return "result"
        busy = bool(self._busy)
        kind = self._task_kind or ""
        busy_sync = busy and kind == "sync"
        if self.sync_plan is not None and self._wizard_phase == "confirm":
            if busy_sync or not self._sync_error:
                return "confirm"
        if self._sync_error and not busy:
            return "progress"
        if busy_sync:
            return "progress"
        if self.result is not None and self.peer is not None:
            return "prepare"
        return "entry"

    def _enter_role(self, key: str) -> None:
        if self._busy:
            self._toast("正在忙，请稍候")
            return
        if key not in ("host", "guest"):
            return
        self._cancel_prewarm()
        if self._tunnel_live_matches(self._tunnel_live_sig) or bool(getattr(self._tunnel, "running", False)):
            self._stop_tunnel("重新进入对齐房间")
        # 进入连接表单前清理上一次连接残留，避免显示过期的「已连接」
        self.result = None
        self.peer = None
        self.sync_plan = None
        self.sync_result = None
        self._sync_error = ""
        self._wait_override = ""
        self._page_mode = "sync"
        self._set_role(key)
        self._update_overview()
        self._refresh_wizard()
        try:
            self.page.update()
        except Exception:
            pass

    def _enter_sync(self) -> None:
        if self._busy:
            self._toast("正在扫描或处理中，请稍候")
            return
        if self.sync_result is not None:
            # 上一次同步已结束：再次点击主按钮表示开始新一轮对齐，不回到旧结果页
            self.sync_result = None
            self.sync_plan = None
            self.result = None
            self.peer = None
            self._peer_overview = None
            self._sync_error = ""
            self._wizard_phase = "select"
            self._wait_override = ""
            self._plan_details_expanded = False
            self._sync_debug_expanded = False
            self._result_details_expanded = False
            self._collab_mode = ""
            self._collab_selected = ""
            try:
                self.sync_result_view.value = ""
                self.sync_result_box.visible = False
                self._refresh_plan_panel(None)
                self._refresh_verify_running()
                self._refresh_direction_style()
                self._update_overview()
            except Exception:
                pass
        self._page_mode = "sync"
        if (self.result is None and self.peer is None and self.sync_result is None
                and self.sync_plan is None):
            self._collab_mode = ""
            self._collab_selected = ""
        elif self.sync_result is None and self.sync_plan is None and self._collab_mode not in ("host", "guest"):
            self._collab_mode = ""
            self._collab_selected = ""
        self._refresh_wizard()
        try:
            self.page.update()
        except Exception:
            pass

    def _go_local(self) -> None:
        if self._busy:
            self._toast("任务进行中，请先取消或等待完成后再返回 Mod 管理")
            return
        self._cancel_prewarm()
        if self._tunnel_live_matches(self._tunnel_live_sig) or bool(getattr(self._tunnel, "running", False)):
            self._stop_tunnel("返回 Mod 管理")
        self._page_mode = "local"
        self._refresh_wizard()
        self._update_overview()
        try:
            self.page.update()
        except Exception:
            pass

    def _back_to_collab_entry(self) -> None:
        if self._busy:
            self._toast("任务进行中，请先取消当前任务")
            return
        self._cancel_prewarm()
        if self._tunnel_live_matches(self._tunnel_live_sig) or bool(getattr(self._tunnel, "running", False)):
            self._stop_tunnel("返回对齐入口")
        self._page_mode = "sync"
        self._collab_mode = ""
        self.result = None
        self.peer = None
        self.sync_plan = None
        self.sync_result = None
        self._sync_error = ""
        self._wizard_phase = "select"
        self._wait_override = ""
        self._peer_overview = None
        self._plan_details_expanded = False
        self._sync_debug_expanded = False
        self._result_details_expanded = False
        try:
            self.sync_result_view.value = ""
            self.sync_result_box.visible = False
            self._refresh_plan_panel(None)
            self._refresh_verify_running()
            self._refresh_direction_style()
            self._update_overview()
            self._refresh_wizard()
            self.page.update()
        except Exception:
            pass

    def _maybe_auto_scan_local(self) -> None:
        """首次打开 Mod 管理时自动扫描本机环境；路径无效时不启动任务，只显示真实错误。"""
        if self._local_auto_scan_done:
            return
        self._local_auto_scan_done = True
        if self._busy or self.manifest is not None:
            return
        try:
            if not (self.mc_path.value or "").strip():
                self._auto_detect(quiet=True)
            paths = self._paths()
            mc = paths.get("modsconfig") or ""
            if not mc or not os.path.isfile(mc):
                self._update_overview()
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            self._on_scan()
        except Exception:
            self._update_overview()

    def _friendly_reason(self, err) -> str:
        s = str(err or "").strip()
        if not s:
            return "未返回具体原因"
        low = s.lower()
        # 官方 DLC / 官方游戏内容问题不能简化成“文件缺失”（那会误导为可传输补齐），
        # 保留原始原因，明确提示需在 Steam 安装/启用相同 DLC。
        if "dlc" in low or "官方内容" in s:
            return s[:110] + ("…" if len(s) > 110 else "")
        if "校验" in s or "sha-256" in low or "sha256" in low or "hash" in low:
            return "文件校验不一致"
        if "占用" in s or "winerror 32" in low:
            return "文件被占用"
        if "权限" in s or "拒绝访问" in s or "winerror 5" in low or "740" in s or "permission" in low:
            return "权限不足"
        if "依赖" in s:
            return "依赖缺失"
        if "openp2p" in low or "隧道" in s or "本地代理" in s:
            if "peer offline" in low or "节点离线" in s or "不在线" in s:
                return "房主不在线（UID 未连接 OpenP2P）"
            if "已登录" in s:
                return "OpenP2P 已登录，但与房主的隧道未建立"
            return "OpenP2P 未登录成功"
        if "传输" in s or "连接" in s or "超时" in s or "断开" in s or "发送失败" in s or "接收" in s:
            return "文件传输失败"
        if "安装" in s or "写入" in s or "复制" in s or "替换" in s:
            return "写入文件失败"
        if "缺失" in s or "不存在" in s or "找不到" in s:
            return "文件缺失"
        return s[:88] + ("…" if len(s) > 88 else "")

    def _result_issue_row(self, name: str, reason: str, color: str, meta: str = ""):
        C = self.C
        cells = [
            ft.Text(str(name or "未知 Mod"), size=12, color=C["text"],
                    weight=ft.FontWeight.W_500, expand=2, max_lines=1,
                    overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
            ft.Text(str(reason or "未返回具体原因"), size=11.5, color=color, expand=3,
                    max_lines=2, overflow=ft.TextOverflow.ELLIPSIS, selectable=True),
        ]
        if meta:
            cells.append(ft.Text(str(meta), size=10.5, color=C["text3"], expand=2,
                                 max_lines=2, overflow=ft.TextOverflow.ELLIPSIS))
        return ft.Row(cells, spacing=10, vertical_alignment=ft.CrossAxisAlignment.START)

    def _refresh_prepare_banner(self) -> None:
        try:
            if self.result is None or self.peer is None:
                self.prepare_title.value = "等待连接双方…"
                self.prepare_detail.value = "连接成功并交换 Mod 清单后，这里会显示双方连接与扫描状态。"
                return
            mine = self._env_counts(self.manifest) or (0, 0, 0)
            peer = self._env_counts(self.peer)
            if not peer and self._peer_overview:
                po = self._peer_overview
                peer = (int(po.get("installed") or 0), int(po.get("active") or 0), 0)
            peer = peer or (0, 0, 0)
            role_txt = "房主" if self.role == "host" else "好友"
            peer_txt = "好友" if self.role == "host" else "房主"
            self.prepare_title.value = "已连接 · 双方 Mod 清单已交换"
            self.prepare_detail.value = (
                "本机（{}）：有效 {} 个 / 已启用 {} 个；"
                "{}：有效 {} 个 / 已启用 {} 个。下一步：选择同步目标。".format(
                    role_txt, mine[0], mine[1], peer_txt, peer[0], peer[1]))
        except Exception:
            pass

    def _refresh_result_details(self) -> None:
        try:
            expanded = bool(self._result_details_expanded)
            has_text = bool((self.sync_result_view.value or "").strip())
            self.sync_result_box.visible = bool(expanded and has_text)
            self.result_details_arrow.value = "▴" if expanded else "▾"
            self.result_details_hint.value = ("已展开：查看完整同步与验证文本" if expanded
                                              else "展开查看完整同步与验证文本")
        except Exception:
            pass

    def _toggle_result_details(self) -> None:
        self._result_details_expanded = not self._result_details_expanded
        try:
            self._refresh_result_details()
            self.page.update()
        except Exception:
            pass

    def shutdown(self) -> None:
        self._closing = True
        self._cancel_prewarm()
        # 退出时通知后台任务取消，并等待它安全收尾（不阻塞应用退出太久）
        self._cancel_evt.set()
        try:
            self._sync_reject_evt.set()
        except Exception:
            pass
        try:
            self._stop_tunnel("应用退出")
        except Exception:
            pass
        th = self._task_thread
        if th is not None and th is not threading.current_thread() and th.is_alive():
            try:
                th.join(timeout=2.0)
            except Exception:
                pass
