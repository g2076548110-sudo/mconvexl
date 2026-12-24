# -*- coding: utf-8 -*-
"""
MCOn-line (OpenP2P 风格) —— UID + 端口模式，无需虚拟网卡
------------------------------------------------------------
房主：填 Minecraft 端口 -> 启动 -> 拿到 UID（节点名）发给好友
玩家：填 房主UID / 房主端口 / 本地代理端口 -> 启动 -> MC 里连 127.0.0.1:25566

底层完全依赖同目录（打包后为内置）openp2p.exe，本程序只做参数拼装、日志抓取与进程管理。
"""

import atexit
import hashlib
import ctypes
import json
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import flet as ft

# ---- 新增：界面专用模块（深色设计令牌 + 通用控件工厂，纯 UI、无业务逻辑） ----
import ui_kit as UIK

# ---- 新增模块：Mod 对齐（独立文件，导入失败不影响原有联机功能） ----
try:
    import mod_align
except Exception:          # pragma: no cover
    mod_align = None

# ---- 新增模块：使用教程（数据层 tutorials.py + 界面层 tutorial_ui.py，导入失败不影响联机） ----
try:
    import tutorials as TD
    import tutorial_ui
except Exception:          # pragma: no cover
    TD = None
    tutorial_ui = None

APP_TITLE = "MCOn-line"
APP_VERSION = "v4.17"

# 公共 openp2p 令牌（普通玩家无需注册账号）
DEFAULT_TOKEN = "11602319472897248650"

# openp2p.exe 随本工具一起打包（不是现下载），首次运行释放到 exe 同目录
OPENP2P_ZIP_URL = ("https://github.com/openp2p-cn/openp2p/releases/download/"
                   "v3.25.11/openp2p-3.25.11.windows-amd64.zip")
MIN_EXE_SIZE = 3 * 1024 * 1024

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
LOGIN_RE = re.compile(r"login ok\.\s*user=[^,]*,\s*node=([A-Za-z0-9_\-]+)")
LISTEN_RE = re.compile(r"LISTEN ON PORT tcp:(\d+) START")
MAX_LOG_LINES = 1200

# ---------------- 深色主题配色（统一定义在 ui_kit.py；键名与旧版一一对应） ----------------
C = dict(UIK.DARK)
FONT_MONO = UIK.FONT_MONO

# ---------------- 使用教程（旧常量，保留兼容；内容已迁移到 tutorials.py 的独立数据） ----------------
TUTORIAL_LEGACY = [
    ("① 创建房间（房主）", [
        "0. 先确认双方都装了「自定义局域网联机」mod 并启用——下面第 3、4 步的端口框和正版验证选项都靠它。",
        "1. 打开我的世界，新建一个世界并进入。",
        "2. 按 ESC → 对局域网开放（装了 mod 后，这个界面上会多出端口和正版验证两项）。",
        "3. 自己设一个端口号（两边用同一个，比如 7891），其余项不用动。",
        "4. 「正版验证」下拉选「禁用 + 修复 UUID」，这样没正版的人也能进、存档也不会串。",
        "5. 点「创建局域网世界」，记住自己设的这个端口号。",
        "6. 回到桌面打开 MCOn-line，把这个端口号填进顶部的端口输入框。",
        "7. 点击「一键复制房间信息」，把整段内容发给要联机的朋友（也可以单独复制 UID）。",
        "8. 点「启动联机」，等左边的圆点变蓝（= 启动成功），然后回房间等朋友进来。",
    ]),
    ("② 加入房间（玩家）", [
        "0. 先确认自己也装了「自定义局域网联机」mod 并启用，否则连上会提示正版验证失败。",
        "1. 打开 MCOn-line，点上方「加入房间」。",
        "2. 点击「一键粘贴房间信息」，自动填入房主发来的 UID 和房间端口（也可以手动填写）。",
        "3. 确认信息无误后点「启动隧道」，复制下方显示的 IP 地址。",
        "4. 打开我的世界 → 多人游戏 → 直接连接，把刚才复制的地址粘贴进去，进入游戏。",
        "5. 还进不去：多半是 UID 或端口跟房主界面对不上，让房主重新点「一键复制房间信息」发给你再试。",
    ]),
]

# 教程内容以 tutorials.py 为唯一数据源；这里保留旧变量名，指向同一份数据（旧格式）
TUTORIAL = TD.legacy_tutorial() if TD is not None else TUTORIAL_LEGACY


# ---------------------------------------------------------------- 基础工具


def runtime_dir() -> str:
    """openp2p.exe 的运行目录（放在本机 AppData，config.json 与日志都可写，不污染安装目录）"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "MCOn-line")
    os.makedirs(d, exist_ok=True)
    return d


def asset_path(name: str) -> str:
    """定位随包附带的资源（打包后在 _MEIPASS，源码运行时在同目录）"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def app_dir() -> str:
    """程序所在目录（exe 同目录；源码运行时为 main.py 所在目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def exe_path() -> str:
    """openp2p.exe 的位置：与主程序同目录"""
    return os.path.join(app_dir(), "openp2p.exe")


# ---------------------------------------------------------------- 界面参数

# 所有位置/大小/字号都在这里，改完重新启动程序即生效。
# 也可以不改 main.py，直接在 exe 同目录放一个 ui.json（只写你要改的那几项），
# 程序启动时会用它覆盖这里的默认值 —— 见同目录的「UI参数面板.txt」。
UI_DEFAULTS = {
    "window": {
        "width": 1180,
        "height": 700,
        "min_width": 1000,
        "min_height": 620,
        "padding": 0
    },
    "layout": {
        "spacing": 6,
        "card_radius": 0,
        "card_padding": 20,
        "bar_pad_v": 7,
        "bar_pad_h": 16,
        "inner_radius": 0,
        "card_inner_spacing": 8,
        "uid_box_pad_v": 8,
        "uid_box_pad_h": 12,
        "addr_box_pad_v": 8,
        "addr_box_pad_h": 14
    },
    "header": {
        "logo": 36,
        "logo_radius": 20,
        "logo_img": 47,
        "title_size": 19,
        "sub_size": 13,
        "spacing": 9,
        "chip_pad_v": 5,
        "chip_pad_h": 11,
        "chip_radius": 20,
        "chip_icon": 14,
        "chip_text": 13
    },
    "tab": {
        "pad_v": 5,
        "pad_h": 9,
        "radius": 17,
        "spacing": 7,
        "icon": 12,
        "text": 15
    },
    "field": {
        "radius": 6,
        "text_size": 15,        # 普通输入框字号（与按钮一致）
        "label_size": 12.5,
        "pad_v": 18,
        "pad_h": 14,
        "host_width": 200,
        "guest_uid_width": 300,
        "port_width": 256,
        "share_width": 200,
        "row_spacing": 14,
        # 重点输入框（端口 / UID）单独放大，比其它字段更显眼
        "em_text_size": 21,
        "em_label_size": 13,
        "em_border": 2,
        "em_pad_v": 19
    },
    "uid": {"size": 30, "label_size": 15},
    "addr": {"size": 18},
    "share": {"hint_size": 13, "spacing": 10},
    "status": {
        "dot": 9,
        "text_size": 15,
        "row_spacing": 8,
        "link_size": 13,
        "link_pad_v": 3,
        "link_pad_h": 9,
        "link_radius": 9,
        "spacing": 10
    },
    "button": {
        "pad_v": 18,
        "pad_h": 14,
        "radius": 15,
        "text_size": 15
    },
    "log": {
        "pad": 6,
        "title_size": 14,
        "icon": 12,
        "spacing": 6,
        "empty_size": 13,
        "card_pad_v": 8,
        "card_pad_h": 8
    },
    "tip": {"size": 12},          # 底部提示文字字号
    "hint": {"size": 14},         # 卡片内灰色说明文字字号

    # ---- 界面文案（可以随便改；清空 = 隐藏该文案，按钮清空则只剩图标）----
    "text": {
        "app_title": "MCOn-line",
        "subtitle": "",
        "home_title": "联机中心",
        "home_subtitle": "和朋友轻松连接，一起玩游戏。",
        "nav_tutorial": "使用教程",
        "chip_admin": "管理员权限",
        "chip_normal": "普通权限",
        "tab_host": "创建房间",
        "tab_guest": "加入房间",
        "host_port_label": "游戏中创建的端口",
        "host_uid_hint": "你的连接 UID（启动后即在线，把它发给好友）",
        "btn_copy_uid": "复制 UID",
        "btn_regen_uid": "换一个",
        "btn_copy_room_info": "一键复制房间信息",
        "btn_paste_room_info": "一键粘贴房间信息",
        "guest_uid_label": "房主 UID",
        "guest_port_label": "房间端口（房主设置的）",
        "local_port_label": "本地代理端口（自动跟随，不用填）",
        "guest_hint": "启动后：在游戏的联机菜单里连接下面的地址",
        "btn_copy_addr": "复制地址",
        "share_label": "共享带宽（Mbps）",
        "share_hint": "默认不用管",
        "btn_start_host": "启动联机",
        "btn_start_guest": "启动隧道",
        "btn_stop": "停止",
        "btn_tutorial": "使用教程",
        "tutorial_title": "使用教程",
        "log_title": "实时日志",
        "btn_open_log": "打开日志目录",
        "btn_clear_log": "清空日志",
        "log_placeholder": "等待启动…（这里会实时显示 openp2p 的 DHT 连接、打洞过程）",
        "tip": "提示：连不上时先确认房主状态为“在线-启动联机”，且玩家填的 UID / 端口与房主界面显示一致。"
    }
}

UI = json.loads(json.dumps(UI_DEFAULTS))  # 深拷贝


def _ui_merge(base: dict, over: dict) -> None:
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _ui_merge(base[k], v)
        else:
            base[k] = v


def load_ui() -> None:
    """读取 exe 同目录的 ui.json（有就覆盖默认值，没有就用默认值）"""
    p = os.path.join(app_dir(), "ui.json")
    if not os.path.exists(p):
        return
    try:
        # utf-8-sig：记事本存成「带 BOM」的 UTF-8 也能正常读
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _ui_merge(UI, data)
    except Exception:
        pass


def U(key: str, default=None):
    """取参数：U("window.width")"""
    node = UI
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


# ---------- 界面文案工具 ----------
def T(key: str, default: str = "") -> str:
    """取文案：T("tab_host")；返回空字符串表示不显示"""
    v = U("text." + key, default)
    return v if isinstance(v, str) else default


def Txt(key: str, default: str = "", **kw):
    """会自动隐藏的 Text（文案为空就不占位）"""
    s = T(key, default)
    return ft.Text(s, visible=bool(s), **kw)


def Tlabel(key: str, default: str = ""):
    """输入框的浮动标题；为空时传 None（不显示标题）"""
    return T(key, default) or None


load_ui()


def exe_ready() -> bool:
    try:
        return os.path.getsize(exe_path()) > MIN_EXE_SIZE
    except OSError:
        return False


def _sha256_file(path: str) -> str:
    """算文件的 SHA256；读不到返回空串。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def ensure_openp2p(progress=None) -> str:
    """保证 openp2p.exe 在程序同目录，并且与本版本随包的那份一致（SHA256 校验）。

    旧版工具首次运行会在同目录释放过官方 openp2p.exe；升级到新版本后必须把它换成
    随包的新版本（否则随版本带来的加速与修复不会生效）。找不到或内容不同就释放/替换；
    同目录不可写或被占用时退回到运行目录的副本。全程不联网。
    """
    src = asset_path("openp2p.exe")
    if not os.path.exists(src):
        if exe_ready():
            return exe_path()
        raise FileNotFoundError("内置的 openp2p.exe 缺失，请重新获取本工具")
    with open(src, "rb") as f:
        data = f.read()
    if len(data) < MIN_EXE_SIZE:
        raise FileNotFoundError("内置的 openp2p.exe 不完整（{} 字节）".format(len(data)))

    target = exe_path()
    if os.path.abspath(src) == os.path.abspath(target) and exe_ready():
        # 源码运行：内置文件就是同目录那个 openp2p.exe，不用碰它
        return target
    if exe_ready() and hashlib.sha256(data).hexdigest() == _sha256_file(target):
        return target

    part = target + ".part"
    try:
        with open(part, "wb") as f:
            f.write(data)
        os.replace(part, target)
    except OSError:
        # 同目录不可写（例如放在 Program Files）或旧 openp2p.exe 正在运行被占用
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        runtime = os.path.join(runtime_dir(), "openp2p.exe")
        try:
            with open(runtime, "wb") as f:
                f.write(data)
            target = runtime
        except OSError:
            if exe_ready():
                return exe_path()
            raise
    if progress:
        progress(100)
    return target


def openp2p_matches_bundle() -> bool:
    """同目录的 openp2p.exe 是否就是本版本随包的那份（SHA256 一致）。"""
    src = asset_path("openp2p.exe")
    target = exe_path()
    if os.path.abspath(src) == os.path.abspath(target):
        return exe_ready()
    if not exe_ready():
        return False
    try:
        with open(src, "rb") as f:
            data = f.read()
    except OSError:
        return False
    if len(data) < MIN_EXE_SIZE:
        return False
    return hashlib.sha256(data).hexdigest() == _sha256_file(target)


# ---------------- 应用内更新（GitHub Release 云端推送 + 一键覆盖安装） ----------------
UPDATE_REPO = "g2076548110-sudo/mconvexl"
UPDATE_API_URL = "https://api.github.com/repos/g2076548110-sudo/mconvexl/releases/latest"
UPDATE_ASSET_NAME = "MConVexl.exe"
UPDATE_BRANCH = "MConVexl"
UPDATE_MANIFEST_NAME = "update.json"
# GitHub 直连失败时的加速镜像（前缀 + 原始 GitHub 地址），按顺序尝试
UPDATE_MIRROR_PREFIXES = (
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://github.moeyy.xyz/",
    "https://gh.llkk.cc/",
)
# 仓库内 update.json 的 CDN 备用检查源（GitHub API 完全访问不了时使用）
UPDATE_MANIFEST_CDN_PREFIXES = (
    "https://cdn.jsdelivr.net/gh/",
    "https://fastly.jsdelivr.net/gh/",
    "https://gcore.jsdelivr.net/gh/",
    "https://testingcf.jsdelivr.net/gh/",
)


def _version_tuple(text: str):
    """把 'v4.14' / '4.14.1' 这样的版本号解析成可比较的整数元组；解析失败返回 ()。"""
    m = re.match(r"^\s*[vV]?(\d+(?:\.\d+){0,3})", str(text or ""))
    if not m:
        return ()
    return tuple(int(x) for x in m.group(1).split("."))


def update_api_url() -> str:
    """更新检查地址；设置环境变量 MCON_UPDATE_API 可临时指向镜像/测试服务（多个地址用 ; 分隔）。"""
    return (os.environ.get("MCON_UPDATE_API") or UPDATE_API_URL).strip()


def update_manifest_urls() -> list:
    """按优先级返回「最新正式版信息」的候选来源：GitHub 直连 → 加速镜像 → 仓库 update.json（raw/镜像/CDN）。"""
    custom = update_api_url()
    if custom != UPDATE_API_URL:
        return [u.strip() for u in custom.split(";") if u.strip()]
    repo = UPDATE_REPO
    branch = UPDATE_BRANCH
    raw_url = "https://raw.githubusercontent.com/{}/{}/{}".format(repo, branch, UPDATE_MANIFEST_NAME)
    urls = [UPDATE_API_URL]
    # gh-proxy 实测可用，紧跟官方 API 之后尝试
    urls.append(UPDATE_MIRROR_PREFIXES[0] + UPDATE_API_URL)
    urls.append(raw_url)
    urls.append(UPDATE_MIRROR_PREFIXES[0] + raw_url)
    for p in UPDATE_MANIFEST_CDN_PREFIXES:
        urls.append("{}{}@{}/{}".format(p, repo, branch, UPDATE_MANIFEST_NAME))
    for p in UPDATE_MIRROR_PREFIXES[1:]:
        urls.append(p + UPDATE_API_URL)
        urls.append(p + raw_url)
    return urls


def _update_http_get(url: str, timeout: float = 10.0):
    req = urllib.request.Request(url, headers={
        "User-Agent": "MConVexl-Update/{}/Windows".format(APP_VERSION),
        "Accept": "application/vnd.github+json, application/octet-stream",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_latest_release(timeout: float = 8.0) -> dict:
    """读取最新正式版信息；某个来源不可用（GitHub 连不上 / 被限流 / 返回非 JSON）时自动换下一个来源。"""
    last_err = None
    deadline = time.time() + max(12.0, timeout * 5.0)
    for url in update_manifest_urls():
        remain = deadline - time.time()
        if remain <= 0.5:
            break
        try:
            with _update_http_get(url, timeout=min(timeout, max(1.0, remain))) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            if isinstance(data, dict) and data.get("tag_name"):
                return data
            last_err = ValueError("更新源返回的内容不正确")
        except Exception as ex:
            last_err = ex
            continue
    raise IOError("无法连接更新服务器（已尝试 GitHub 与镜像）：{}".format(
        str(last_err or "timeout")[:120]))


def find_update_asset(release: dict, name: str = UPDATE_ASSET_NAME) -> dict:
    for a in (release or {}).get("assets") or []:
        if str(a.get("name") or "").lower() == str(name).lower():
            return a or {}
    return {}


def update_available(release: dict, current: str = None):
    """有新正式版且带 EXE 资源时返回 info（含版本/下载地址/SHA-256），否则返回 None。"""
    cur = _version_tuple(APP_VERSION if current is None else current)
    tag = str((release or {}).get("tag_name") or "").strip()
    ver = _version_tuple(tag)
    asset = find_update_asset(release) if release else {}
    if not cur or not ver or not asset or ver <= cur:
        return None
    raw_digest = str(asset.get("digest") or "").strip().lower()
    sha = raw_digest.split("sha256:", 1)[1].strip() if raw_digest.startswith("sha256:") else ""
    url = str(asset.get("browser_download_url") or "")
    if not url:
        return None
    if not sha:
        # 老版本 Release 没有 digest 字段时，回退读取同名的 .sha256 资源
        for a in release.get("assets") or []:
            if str(a.get("name") or "").lower() == (UPDATE_ASSET_NAME + ".sha256").lower():
                try:
                    with _update_http_get(str(a.get("browser_download_url") or ""), timeout=8.0) as r:
                        parts = r.read(4096).decode("utf-8", "replace").split()
                    if parts and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                        sha = parts[0].lower()
                except Exception:
                    pass
                break
    return {"version": tag, "tag_name": tag, "asset_url": url, "size": int(asset.get("size") or 0),
            "sha256": sha, "notes": str(release.get("body") or ""),
            "html_url": str(release.get("html_url") or ""),
            "mirror_urls": list(release.get("mirror_urls") or [])}


def update_download_urls(info: dict) -> list:
    """返回更新包的下载候选地址：清单给出的直连地址 → 各 GitHub 加速镜像 → 备用地址。"""
    out = []

    def _add(u):
        u = str(u or "").strip()
        if u and u not in out:
            out.append(u)

    base = str(info.get("asset_url") or "").strip()
    _add(base)
    if base.startswith("https://github.com/"):
        for p in UPDATE_MIRROR_PREFIXES:
            _add(p + base)
    for u in info.get("mirror_urls") or []:
        _add(u)
    return out


def download_update(info: dict, dest_dir: str, progress=None) -> str:
    """下载更新包并校验 SHA-256，返回校验通过的本地 EXE 路径；某个来源失败或内容不符时自动换下一个镜像。"""
    if not info.get("sha256"):
        raise IOError("发布缺少 SHA-256 校验信息，已取消更新")
    urls = update_download_urls(info)
    if not urls:
        raise IOError("更新包没有可用的下载地址")
    os.makedirs(dest_dir, exist_ok=True)
    safe = re.sub(r"[^0-9A-Za-z._-]", "_", str(info.get("version") or "new"))
    final = os.path.join(dest_dir, "MConVexl-{}.exe".format(safe))
    part = final + ".part"
    total = int(info.get("size") or 0)
    last_err = None
    for url in urls:
        h = hashlib.sha256()
        got = 0
        try:
            with _update_http_get(url, timeout=30.0) as r, open(part, "wb") as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    if progress is not None:
                        try:
                            progress(got, total)
                        except Exception:
                            pass
            if got < MIN_EXE_SIZE:
                raise IOError("更新包不完整（{} 字节）".format(got))
            if total and got != total:
                raise IOError("更新包大小不符（{}/{} 字节）".format(got, total))
            if h.hexdigest().lower() != str(info["sha256"]).lower():
                raise IOError("SHA-256 校验未通过")
            os.replace(part, final)
            return final
        except Exception as ex:
            last_err = ex
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError:
                pass
            continue
    raise IOError("更新包下载失败（已尝试 {} 个来源）：{}".format(len(urls), str(last_err or "")))


def local_update_package_info(path: str) -> dict:
    """校验用户手动选择的本地安装包（存在、足够大、是 PE 可执行文件）并计算 SHA-256。"""
    p = os.path.abspath(str(path or ""))
    if not p or not os.path.isfile(p):
        raise ValueError("找不到所选文件")
    size = os.path.getsize(p)
    if size < MIN_EXE_SIZE:
        raise ValueError("这个文件不像是 MCON 安装包（{} 字节，过小）".format(size))
    try:
        with open(p, "rb") as f:
            magic = f.read(2)
    except OSError as ex:
        raise ValueError("无法读取所选文件：{}".format(ex))
    if magic != b"MZ":
        raise ValueError("这个文件不是 Windows 可执行文件（.exe）")
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return {"path": p, "name": os.path.basename(p), "size": size, "sha256": h.hexdigest()}


_UPDATE_BAT = r"""@echo off
setlocal EnableExtensions
set "LOG=%MCON_UPDATE_LOG%"
echo [%date% %time%] updater start >> "%LOG%"
set /a tries=0
:mvloop
set /a tries+=1
move /Y "%MCON_UPDATE_NEW%" "%MCON_UPDATE_TARGET%" >> "%LOG%" 2>&1
if not errorlevel 1 goto replaced
if %tries% GEQ 120 goto fallback
ping -n 2 127.0.0.1 >NUL
goto mvloop
:fallback
copy /Y "%MCON_UPDATE_NEW%" "%MCON_UPDATE_TARGET%" >> "%LOG%" 2>&1
if errorlevel 1 echo [%date% %time%] replace failed >> "%LOG%"
goto cleanup
:replaced
echo [%date% %time%] replaced >> "%LOG%"

:cleanup
for %%F in ("%MCON_UPDATE_TARGET%.old" "%MCON_UPDATE_TARGET%.part" "%MCON_UPDATE_TARGET%.bak") do if exist "%%~F" del /F /Q "%%~F" >> "%LOG%" 2>&1
for %%F in ("%MCON_UPDATE_DIR%\main.exe" "%MCON_UPDATE_DIR%\main_new.exe" "%MCON_UPDATE_DIR%\main.exe.sha256" "%MCON_UPDATE_DIR%\main_new.exe.sha256" "%MCON_UPDATE_DIR%\MConVexl.exe.old" "%MCON_UPDATE_DIR%\MConVexl.exe.part") do if exist "%%~F" del /F /Q "%%~F" >> "%LOG%" 2>&1
if exist "%MCON_UPDATE_UPDATES%\*.part" del /F /Q "%MCON_UPDATE_UPDATES%\*.part" >> "%LOG%" 2>&1
echo [%date% %time%] launch >> "%LOG%"
start "" "%MCON_UPDATE_TARGET%" %MCON_UPDATE_ARGS%
echo [%date% %time%] done >> "%LOG%"
(goto) 2>nul & del /F /Q "%~f0" >nul 2>&1
"""


def stage_update_apply(new_exe: str, target_exe: str = None, args=None):
    """安排「主进程退出 → 覆盖安装 → 清理旧版残留 → 重新启动」；返回 (ok, msg)。"""
    if os.name != "nt":
        return False, "一键更新仅支持 Windows"
    if getattr(sys, "frozen", False):
        target = os.path.abspath(target_exe or sys.executable)
    else:
        target = os.path.abspath(target_exe or "")
    if not target or not os.path.isfile(target):
        return False, "当前不是打包版，无法覆盖安装"
    if not os.path.isfile(new_exe):
        return False, "更新包不存在"
    upd_dir = os.path.dirname(os.path.abspath(new_exe))
    bat = os.path.join(upd_dir, "apply_update.bat")
    log = os.path.join(upd_dir, "apply_update.log")
    try:
        with open(bat, "wb") as f:
            f.write(_UPDATE_BAT.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))
        env = os.environ.copy()
        env.update({
            "MCON_UPDATE_NEW": os.path.abspath(new_exe),
            "MCON_UPDATE_TARGET": target,
            "MCON_UPDATE_DIR": os.path.dirname(target),
            "MCON_UPDATE_UPDATES": upd_dir,
            "MCON_UPDATE_PID": str(os.getpid()),
            "MCON_UPDATE_LOG": log,
            "MCON_UPDATE_ARGS": subprocess.list2cmdline(list(args or [])),
        })
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(["cmd.exe", "/c", bat], env=env, cwd=upd_dir,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
        return True, ""
    except Exception as ex:
        return False, str(ex)


def _clean_update_leftovers() -> None:
    """启动时清理旧版本遗留：更新下载目录里的临时文件，以及旧命名/旧版本的 EXE 残留。"""
    try:
        upd = os.path.join(runtime_dir(), "updates")
        if os.path.isdir(upd):
            for fn in os.listdir(upd):
                low = fn.lower()
                if low.endswith((".part", ".tmp", ".bat", ".log", ".exe", ".sha256")):
                    try:
                        os.remove(os.path.join(upd, fn))
                    except OSError:
                        pass
        d = app_dir()
        for name in ("MConVexl.exe.old", "MConVexl.exe.part", "main.exe", "main_new.exe",
                     "main.exe.sha256", "main_new.exe.sha256", "main.exe.bak", "main_new.exe.bak"):
            p = os.path.join(d, name)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    except Exception:
        pass


def settings_path() -> str:
    return os.path.join(runtime_dir(), "mc_gui_settings.json")


def load_settings() -> dict:
    try:
        with open(settings_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        with open(settings_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def is_admin() -> bool:
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    """以管理员身份重新拉起自己"""
    if getattr(sys, "frozen", False):
        exe, args, wd = sys.executable, "", app_dir()
    else:
        exe, args = sys.executable, '"{}"'.format(os.path.abspath(__file__))
        wd = os.path.dirname(os.path.abspath(__file__))
    try:
        # 关键：工作目录一定要指向 exe 所在目录。
        # 以前这里传的是 __file__ 的目录，打包后 __file__ 位于 %TEMP%\_MEIxxxx，
        # 于是提权出来的新进程把那个临时目录当成工作目录，父进程退出时临时目录
        # 因为被占着删不掉，就弹 "Failed to remove temporary directory"。
        try:
            os.chdir(wd)
        except Exception:
            pass
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, wd, 1)
        return r > 32
    except Exception:
        return False


def gen_uid() -> str:
    """openp2p 节点名（8-31 位），作为对外分享的 UID"""
    return "mc" + "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))


ROOM_INFO_HEADER = "联机房间信息（MCON 联机中心）"


def build_room_info(uid: str, port: int) -> str:
    return "{}\n房主 UID：{}\n房间端口：{}".format(
        ROOM_INFO_HEADER, str(uid or "").strip(), int(port))


def parse_room_info(text):
    """解析联机房间分享文本，返回 (info, error)；兼容旧标签与全角/半角冒号。"""
    raw = str(text or "").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return None, "剪贴板为空，请先复制房主发来的联机房间信息。"
    if len(raw) > 20000:
        return None, "无法识别联机房间信息：剪贴板内容过长。"
    re_i = re.I

    uid_raw = ""
    for pat in (
        r"(?:房主|对方|主人)\s*(?:UID|ID|用户\s*ID|用户ID)(?:\s*[（(][^）)\n]{0,24}[）)])?\s*[:：=]\s*([A-Za-z0-9_.\-]{1,64})",
        r"(?<![A-Za-z0-9_])(?:UID|用户\s*ID|用户ID)(?:\s*[（(][^）)\n]{0,24}[）)])?\s*[:：=]\s*([A-Za-z0-9_.\-]{1,64})",
    ):
        m = re.search(pat, raw, re_i)
        if m:
            uid_raw = m.group(1).strip()
            break

    port_raw = ""
    for pat in (
        r"(?:房主\s*)?(?:游戏端口|房间端口|房主端口)(?:\s*[（(][^）)\n]{0,24}[）)])?\s*[:：=]\s*(\d{1,6})",
        r"(?:^|\n)\s*(?:房主\s*)?端口\s*[:：=]\s*(\d{1,6})",
    ):
        m = re.search(pat, raw, re_i)
        if m:
            port_raw = m.group(1).strip()
            break

    if not any((uid_raw, port_raw)):
        return None, "无法识别联机房间信息：请让房主在「创建房间」点击「一键复制房间信息」后再发给你。"

    invalid, missing = [], []
    if not uid_raw:
        has_label = bool(re.search(r"UID\s*(?:[（(][^）)\n]{0,24}[）)])?\s*[:：=]", raw, re_i))
        (invalid if has_label else missing).append("房主 UID")
    if not port_raw:
        has_label = bool(re.search(
            r"(?:(?:游戏端口|房间端口|房主端口)\s*(?:[（(][^）)\n]{0,24}[）)])?\s*[:：=])"
            r"|(?:(?:^|\n)\s*(?:房主\s*)?端口\s*[:：=])", raw))
        (invalid if has_label else missing).append("房间端口")
    if invalid:
        return None, "房间信息格式错误：{}字段内容无效，请让房主重新复制房间信息。".format("、".join(invalid))
    if missing:
        return None, "房间信息不完整：缺少{}。请让房主重新复制房间信息。".format("、".join(missing))

    uid = uid_raw.strip().strip("`'\"“”‘’")
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", uid):
        return None, "房间信息格式错误：房主 UID“{}”无效，请让房主重新复制房间信息。".format(uid_raw)
    try:
        port = int(port_raw)
    except Exception:
        port = 0
    if not (1 <= port <= 65535):
        return None, "房间信息格式错误：房间端口 {} 不在 1-65535 范围内。".format(port_raw)
    return {"uid": uid, "port": port}, ""


def is_port_free(port: int) -> bool:
    """本机端口是否空闲（只检查本机占用，可用于判断本地代理端口能不能用）"""
    s = socket.socket()
    try:
        s.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def pick_free_port() -> int:
    """给 openp2p 的公网打洞监听选一个空闲端口，避免同机多实例端口冲突"""
    for _ in range(40):
        p = random.randint(40000, 55000)
        s = socket.socket()
        try:
            s.bind(("0.0.0.0", p))
            s.close()
            return p
        except OSError:
            try:
                s.close()
            except OSError:
                pass
    return 0


_RESERVED_CACHE = {"ts": 0.0, "ranges": []}


def reserved_port_ranges() -> list:
    """Windows 会为 Hyper-V / WSL / Docker 保留大段 TCP 端口，落在里面的端口监听必失败。
    返回 [(start, end), ...]；读不到就返回空列表（不阻塞启动）"""
    if os.name != "nt":
        return []
    now = time.time()
    if _RESERVED_CACHE["ranges"] and now - _RESERVED_CACHE["ts"] < 300:
        return _RESERVED_CACHE["ranges"]
    out = []
    try:
        r = subprocess.run(
            ["netsh", "int", "ipv4", "show", "excludedportrange", "protocol=tcp"],
            capture_output=True, timeout=8, creationflags=CREATE_NO_WINDOW,
        )
        raw = r.stdout or b""
        text = ""
        for enc in ("mbcs", "utf-8", "gbk"):
            try:
                text = raw.decode(enc)
                break
            except Exception:
                continue
        for line in text.splitlines():
            m = re.match(r"^\s*(\d{2,5})\s+(\d{2,5})\s*$", line)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                if 0 < a <= b <= 65535:
                    out.append((a, b))
    except Exception:
        out = []
    _RESERVED_CACHE["ranges"] = out
    _RESERVED_CACHE["ts"] = now
    return out


def in_reserved_range(port: int) -> bool:
    for a, b in reserved_port_ranges():
        if a <= int(port) <= b:
            return True
    return False


def suggest_usable_port(preferred: int = 25566) -> int:
    """在保留段之外挑一个空闲端口，给提示文案用"""
    for p in range(preferred, min(preferred + 400, 65535)):
        if not in_reserved_range(p) and is_port_free(p):
            return p
    return 0


def pick_usable_local_port(preferred: int) -> int:
    """玩家端本地代理端口：优先沿用 preferred；不可用时向后（再回绕到低端口）
    找一个本机空闲且不在 Windows 保留段内的端口，找不到返回 0。"""
    preferred = max(1, min(65535, int(preferred or 0)))
    if not in_reserved_range(preferred) and is_port_free(preferred):
        return preferred
    for start, end in ((preferred + 1, 65535), (1024, preferred - 1)):
        for p in range(start, end + 1):
            if not in_reserved_range(p) and is_port_free(p):
                return p
    return 0


def probe_tcp(port: int, timeout: float = 0.8) -> bool:
    """轻量健康探测：能不能在本机这个端口上建立 TCP 连接"""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def detect_link_mbps() -> float:
    """读本机在用网卡的协商速率（Mbps）。取的是链路速率，不是运营商套餐带宽"""
    if os.name != "nt":
        return 0.0
    try:
        cmd = ("$s=(Get-CimInstance Win32_NetworkAdapter | "
               "Where-Object {$_.NetEnabled -eq $true -and $_.Speed -gt 0} | "
               "Select-Object -ExpandProperty Speed | Measure-Object -Maximum).Maximum; "
               "if($s){[int]($s/1000000)}else{0}")
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW,
        )
        v = float((r.stdout or "").strip().splitlines()[-1]) if (r.stdout or "").strip() else 0.0
        return v if v > 0 else 0.0
    except Exception:
        return 0.0


def suggest_share_bw(link_mbps: float) -> int:
    """共享带宽默认值 = 本机带宽的四分之一（1000M 给 250，100M 给 25），别把整条上行让出去"""
    if link_mbps <= 0:
        return 10
    return max(1, int(round(link_mbps / 4.0)))


# ---------------------------------------------------------------- 隧道引擎


class P2PTunnel:
    """openp2p 子进程管理：启动 / 读取日志 / 结束（含子进程）"""

    def __init__(self, on_line):
        self.on_line = on_line
        self.proc = None
        self.args = []
        self._reader = None
        self._stopping = False

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, args) -> None:
        exe = ensure_openp2p()
        self.args = list(args)
        self._stopping = False
        self.proc = subprocess.Popen(
            [exe] + list(args),
            cwd=runtime_dir(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        p = self.proc
        if not p or not p.stdout:
            return
        try:
            for line in iter(p.stdout.readline, ""):
                if self._stopping:
                    break
                line = line.rstrip("\r\n")
                if line:
                    self.on_line(line)
        except Exception as e:
            try:
                self.on_line("[gui] 日志读取中断: {}".format(e))
            except Exception:
                pass
        finally:
            try:
                p.stdout.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._stopping = True
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.poll() is None:
                try:
                    r = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                        creationflags=CREATE_NO_WINDOW, timeout=3,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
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
            try:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=2)
            except Exception:
                pass


# ---------------------------------------------------------------- GUI


class MCApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.cfg = load_settings()
        self.uid = self.cfg.get("uid") or gen_uid()
        self.engine = P2PTunnel(self._enqueue)
        self.log_q = queue.Queue()
        self.running = False
        self.online = False
        self.mode = self.cfg.get("mode", "host")
        if self.mode not in ("host", "guest"):
            self.mode = "host"
        # V4.5："" 表示尚未由用户主动选择（仅保留默认操作模式，不显示蓝色选中态）
        self._mode_selected = ""
        self._paste_room_busy = False
        self._closing = False
        self._last_norm = None
        self._last_text = None
        self._last_base = ""
        self._dup_times = 0
        self._share_user_set = self.cfg.get("share_bw") is not None
        self.engine_ready = exe_ready()
        self._downloading = False
        self._user_stop = False       # 用户主动停止（区别于崩了要自动重启）
        self._retry = 0               # 自动重启次数
        self._guard_on = False        # 守护线程是否在工作
        self._last_probe = 0.0
        self._probe_fail = 0
        self._rtt_ms = 0
        self._link_kind = ""          # ipv6 / lan / punch / relay
        self._online_at = 0.0         # 隧道就绪的时间戳（给探测留缓冲）
        self.mod_mod = None           # 新增：Mod 对齐模块（与联机功能隔离）
        # V4.3：主题状态在构建界面前加载，重启后恢复上次选择
        # 三套主题风格：glass / minimal / slate；旧配置无 theme_style 时默认玻璃质感
        self.theme_style = UIK.normalize_style(self.cfg.get("theme_style") or "glass")
        UIK.set_style(self.theme_style)
        self.theme = "light" if str(self.cfg.get("theme") or "").lower() == "light" else "dark"
        UIK.set_theme(self.theme)
        C.clear()
        C.update(UIK.palette(self.theme))
        self._log_expanded = False
        # 应用内更新状态（云端检查 GitHub 最新 Release；一键覆盖安装）
        self._update_state = "idle"
        self._update_info = None
        self._update_progress = 0
        self._update_error = ""
        self._pending_local_update = None
        self._local_update_picker = None
        self._local_update_dialog = None

        self._build()
        self.add_log("[gui] MCOn-line 启动 · 管理员={} · openp2p就绪={}".format(
            "是" if is_admin() else "否", "是" if self.engine_ready else "否"), color=C["text3"])
        try:
            self.page.update()      # 把首行启动日志/占位文字隐藏立即刷到界面
        except Exception:
            pass
        threading.Thread(target=self._pump_logs, daemon=True).start()
        if not self._share_user_set:
            threading.Thread(target=self._detect_share, daemon=True).start()
        if not self.engine_ready or not openp2p_matches_bundle():
            threading.Thread(target=self._prepare_engine, daemon=True).start()
        atexit.register(self.shutdown)
        threading.Thread(target=self._update_auto_check, daemon=True).start()

    # ---------- 构造界面 ----------
    def _build(self) -> None:
        page = self.page
        page.title = T("app_title") or APP_TITLE
        UIK.apply_page_theme(page, self.theme)
        page.padding = 0
        page.window.width = U("window.width")
        page.window.height = U("window.height")
        page.window.min_width = U("window.min_width")
        page.window.min_height = U("window.min_height")
        page.window.prevent_close = True
        page.window.on_event = self._on_window_event
        try:
            page.window.shadow = False              # 去除整体窗口外框/阴影，保留原生标题栏与缩放行为
            # 注意：不要设置 page.window.bgcolor —— 实测 Flet 0.28.3 在 Windows 上设置原生窗口
            # 背景色会重新带出窗口四周的系统阴影边框；背景色已由 page.bgcolor / 页面容器提供。
            # 注意：不要设置 wait_until_ready_to_show=True —— 实测 Flet 0.28.3 下会导致
            # 原生标题栏最小化/最大化/还原按钮与 Win+Up/Win+Down 全部失效（破坏原生窗口行为）
            page.window.wait_until_ready_to_show = False
        except Exception:
            pass
        try:
            ico = asset_path("icon.ico")
            if os.path.exists(ico):
                page.window.icon = ico
        except Exception:
            pass
        # Windows 原生标题栏主题（DWM API，后台线程等窗口就绪后应用；不改窗口行为）
        try:
            import win_titlebar
            names = ["flet.exe", "main.exe", "python.exe"]
            if getattr(sys, "frozen", False):
                names.append(os.path.basename(sys.executable).lower())
            pal = UIK.palette(self.theme)
            win_titlebar.update_titlebar_async(
                T("app_title") or APP_TITLE, dark=(self.theme == "dark"),
                exe_names=names, timeout=12.0,
                caption_hex=pal["sidebar"], text_hex=pal["text"], border_hex=pal["card_border"],
            )
        except Exception:
            pass

        # ================= 左侧导航栏 =================
        logo = ft.Icon(ft.Icons.SEND_ROUNDED, size=20, color=C["primary_ink"])
        brand = ft.Row(
            [
                ft.Container(content=logo, width=32, height=32,
                             border_radius=UIK.RADIUS["control"],
                             bgcolor=C["primary"], alignment=ft.alignment.center,
                             clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                             shadow=ft.BoxShadow(blur_radius=8, offset=ft.Offset(0, 2),
                                                 color=C["shadow_sm"])),
                ft.Column(
                    [ft.Text(T("app_title") or APP_TITLE, size=14,
                             weight=ft.FontWeight.W_600, color=C["text"]),
                     ft.Text("OpenP2P 联机工具", size=12, color=C["text2"])],
                    spacing=1, tight=True,
                ),
            ],
            spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        self.nav_home = UIK.nav_item(ft.Icons.HUB_OUTLINED, "联机中心")
        self.nav_home.on_click = lambda e: self._select_view("home")
        self.nav_mod = None
        self.mod_tab = None
        if mod_align is not None:
            self.nav_mod = UIK.nav_item(ft.Icons.EXTENSION_OUTLINED, "Mod 管理")
            self.nav_mod.on_click = self._open_mod_panel
            self.mod_tab = self.nav_mod
        self.nav_settings = UIK.nav_item(ft.Icons.SETTINGS_OUTLINED, "设置")
        self.nav_settings.on_click = lambda e: self._select_view("settings")
        self.nav_tutorial = None
        if tutorial_ui is not None:
            self.nav_tutorial = UIK.nav_item(ft.Icons.MENU_BOOK_OUTLINED,
                                             T("nav_tutorial") or "使用教程")
            self.nav_tutorial.on_click = lambda e: self._open_tutorial()

        def _nav_group(text):
            return ft.Container(
                content=ft.Text(text, size=12, color=C["text2"], weight=ft.FontWeight.W_600,
                                style=ft.TextStyle(letter_spacing=0.48)),
                padding=ft.padding.only(left=10, top=14, bottom=5))

        nav_items = [ft.Container(content=brand, padding=ft.padding.only(top=1, bottom=1)),
                     _nav_group("工作区"), self.nav_home]
        if self.nav_mod is not None:
            nav_items.append(self.nav_mod)
        if self.nav_tutorial is not None:
            nav_items.append(self.nav_tutorial)
        nav_items += [_nav_group("系统"), self.nav_settings]

        side_footer_items = [UIK.divider(), ft.Container(height=2)]
        if bool(T("btn_open_log")):
            log_link = UIK.nav_item(ft.Icons.FOLDER_OPEN_OUTLINED, T("btn_open_log"))
            log_link.on_click = self._open_log_dir
            side_footer_items.append(log_link)

        sidebar = ft.Container(
            content=ft.Column(nav_items + [ft.Container(expand=True)] + side_footer_items,
                              spacing=3, expand=True),
            width=UIK.SIDEBAR_W, bgcolor=C["sidebar"],
            border=ft.border.only(right=ft.BorderSide(1, C["glass_border"])),
            padding=ft.padding.only(28, 17, 20, 12),
        )

        # ================= 右侧：联机中心 =================
        self.tutorial_btn = UIK.secondary_button(
            T("btn_tutorial"), icon=ft.Icons.MENU_BOOK_OUTLINED,
            on_click=lambda e: self._open_tutorial(), height=32,
        )
        self.tutorial_btn.visible = bool(T("btn_tutorial"))
        home_header = UIK.page_header(
            T("home_title") or "联机中心",
            T("home_subtitle") or "和朋友轻松连接，一起玩游戏。",
            trailing=self.tutorial_btn,
        )

        # ---- V4.5 快捷开始：默认中性，用户主动点击后才显示蓝色选中态 ----
        self.quick_tiles = {}

        def _quick_mode(value):
            self._set_mode(value)

        def _quick_tile(title, desc, icon, on_click, mode_value=None):
            def _tile_hover(e):
                try:
                    ctl = e.control
                    on = str(e.data).strip().lower() in ("true", "1", "yes")
                    selected = bool(mode_value and self._mode_selected == mode_value)
                    if selected:
                        ctl.bgcolor = C["primary_soft"]
                        ctl.border = ft.border.all(1, C["primary"])
                    elif on:
                        ctl.bgcolor = C["glass_bg_strong"]
                        ctl.border = ft.border.all(1, C["primary_line"])
                    else:
                        ctl.bgcolor = C["glass_bg_soft"]
                        ctl.border = ft.border.all(1, C["glass_border"])
                    ctl.update()
                except Exception:
                    pass

            icon_box = ft.Container(
                content=ft.Icon(icon, size=18, color=C["text2"]),
                width=34, height=34, border_radius=UIK.RADIUS["control"],
                bgcolor=C["glass_bg_strong"], alignment=ft.alignment.center,
            )
            title_text = ft.Text(title, size=14, weight=ft.FontWeight.W_600,
                                 color=C["text"])
            title_parts = [title_text]
            default_badge = None
            if mode_value:
                default_badge = ft.Container(
                    content=ft.Text("默认", size=11, color=C["text2"]),
                    bgcolor=C["inner"], border_radius=4,
                    padding=ft.padding.symmetric(1, 6), visible=False,
                )
                title_parts.append(default_badge)
            tile = ft.Container(
                content=ft.Row([
                    icon_box,
                    ft.Column([
                        ft.Row(title_parts, spacing=7, tight=True,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        ft.Text(desc, size=12, color=C["text2"], max_lines=2,
                                overflow=ft.TextOverflow.ELLIPSIS),
                    ], spacing=2, tight=True, expand=True),
                    ft.Icon(ft.Icons.CHEVRON_RIGHT, size=16, color=C["text3"]),
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["glass_bg_soft"],
                border=ft.border.all(1, C["glass_border"]),
                border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(0, 12), height=59,
                shadow=ft.BoxShadow(blur_radius=8, offset=ft.Offset(0, 2),
                                    color=C["shadow_sm"]),
                expand=True, ink=True,
                on_click=on_click, on_hover=_tile_hover,
            )
            tile.data = "quick-mode" if mode_value else "quick-normal"
            if mode_value:
                self.quick_tiles[mode_value] = {
                    "tile": tile, "icon_box": icon_box, "icon": icon_box.content,
                    "title": title_text, "chevron": tile.content.controls[-1],
                    "badge": default_badge,
                }
            return tile

        quick_row = ft.Row([
            _quick_tile("创建房间", "作为房主，把 UID 发给朋友连入",
                        ft.Icons.HOME_OUTLINED,
                        lambda e: _quick_mode("host"), mode_value="host"),
            _quick_tile("加入房间", "输入房主 UID，加入朋友的房间",
                        ft.Icons.LOGIN,
                        lambda e: _quick_mode("guest"), mode_value="guest"),
        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.START)
        quick_card = UIK.panel([
            ft.Row([
                ft.Text("快捷开始", size=12, weight=ft.FontWeight.W_600, color=C["text"]),
                ft.Text("选择要做的事，下方会自动切换到对应配置", size=12, color=C["text2"]),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            quick_row,
        ], pad=ft.padding.only(16, 13, 16, 14), spacing=8)

        # ---- 模式分段（创建房间 / 加入房间） ----
        self.tab_host = self._make_tab(T("tab_host"), ft.Icons.HOME_OUTLINED, "host")
        self.tab_guest = self._make_tab(T("tab_guest"), ft.Icons.LOGIN, "guest")
        self.mode_switch = UIK.segment_group([self.tab_host, self.tab_guest])

        # ---- 房主面板 ----
        self.host_port = UIK.text_field(self.cfg.get("host_port", 25565), width=190,
                                        numeric=True, max_digits=5, size=14,
                                        on_change=self._on_host_port_input)
        hp_label = Tlabel("host_port_label") or "游戏端口"
        self.uid_text = UIK.hero_field(self.uid, expand=True, size=18)
        self.uid_text.expand = True
        uid_row = ft.Row(
            [self.uid_text,
             UIK.primary_button(T("btn_copy_room_info") or "一键复制房间信息", ft.Icons.CONTENT_COPY,
                                self._copy_room_info, height=32),
             UIK.secondary_button(T("btn_copy_uid"), ft.Icons.CONTENT_COPY, self._copy_uid),
             UIK.secondary_button(T("btn_regen_uid"), ft.Icons.REFRESH, self._regen_uid)],
            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self.host_card = ft.Row(
            [
                ft.Container(content=UIK.field_box(hp_label, self.host_port), width=190),
                UIK.field_box(Tlabel("host_uid_hint") or "你的连接 UID", uid_row, expand=True),
            ],
            spacing=14, vertical_alignment=ft.CrossAxisAlignment.START,
            visible=(self.mode == "host"),
        )

        # ---- 玩家面板 ----
        self.guest_uid = UIK.text_field(self.cfg.get("guest_uid", ""),
                                        mono=True, size=14, hint="粘贴房主发给你的 UID")
        self.guest_host_port = UIK.text_field(self.cfg.get("guest_host_port", 25565),
                                              numeric=True, max_digits=5, size=14,
                                              on_change=self._on_host_port_change)
        self.guest_local_port = UIK.computed_field(self.cfg.get("guest_host_port", 25565),
                                                   size=14)
        for f in (self.host_port, self.guest_host_port, self.guest_local_port):
            self._clamp_port(f)
        self.guest_local_port.value = self.guest_host_port.value
        self.addr_text = UIK.hero_field("127.0.0.1:{}".format(self.guest_local_port.value),
                                        expand=True, size=18)
        self.addr_text.expand = True
        self.btn_paste_room_info = UIK.primary_button(
            T("btn_paste_room_info") or "一键粘贴房间信息", ft.Icons.CONTENT_PASTE,
            self._paste_room_info, height=32)
        self.guest_uid.expand = True
        guest_uid_row = ft.Row(
            [self.guest_uid, self.btn_paste_room_info],
            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        guest_row1 = ft.Row(
            [UIK.field_box(Tlabel("guest_uid_label") or "房主 UID", guest_uid_row, expand=True),
             ft.Container(width=160, content=UIK.field_box(
                 Tlabel("guest_port_label") or "房间端口", self.guest_host_port)),
             ft.Container(width=252, content=UIK.field_box(
                 Tlabel("local_port_label") or "本地代理端口", self.guest_local_port))],
            spacing=14, vertical_alignment=ft.CrossAxisAlignment.START,
        )
        guest_addr_row = ft.Row(
            [self.addr_text,
             UIK.primary_button(T("btn_copy_addr"), ft.Icons.CONTENT_COPY, self._copy_addr)],
            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self.guest_card = ft.Column(
            [
                guest_row1,
                UIK.field_box(Tlabel("guest_hint") or "游戏连接地址", guest_addr_row),
            ],
            spacing=12, tight=True,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            visible=(self.mode == "guest"),
        )

        # ---- 共享带宽（紧凑单行） ----
        init_bw = self.cfg.get("share_bw")
        self.share_bw = UIK.text_field(init_bw if init_bw is not None else 10, width=84,
                                       numeric=True, max_digits=4, size=14,
                                       on_change=self._on_share_input, height=32)
        self.share_hint = ft.Text(T("share_hint"), size=12, color=C["text2"],
                                  visible=bool(T("share_hint")))
        bw_row = ft.Row(
            [ft.Text(Tlabel("share_label") or "共享带宽", size=12, color=C["text"]),
             self.share_bw,
             ft.Container(width=4),
             self.share_hint],
            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        self.mode_default_hint = ft.Text("", size=12, color=C["accent_text"])
        mode_row = ft.Row(
            [ft.Icon(ft.Icons.TUNE, size=15, color=C["text3"]),
             ft.Text("连接配置", size=14, weight=ft.FontWeight.W_600, color=C["text"]),
             self.mode_default_hint,
             ft.Container(expand=True),
             self.mode_switch],
            spacing=9, vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        mode_card = UIK.panel(
            [mode_row, self.host_card, self.guest_card, UIK.divider(), bw_row],
            pad=16, spacing=12,
        )

        # ---- 运行状态与主操作 ----
        self.status_dot = UIK.status_dot(C["text3"], size=8)
        self.status_text = ft.Text("未启动", size=14, color=C["text"], weight=ft.FontWeight.W_600)
        self.btn_start = UIK.primary_button(T("btn_start_host"), ft.Icons.PLAY_ARROW_ROUNDED,
                                            self._start, height=38, width=114)
        self.btn_stop = UIK.secondary_button(T("btn_stop"), ft.Icons.STOP_ROUNDED, self._stop,
                                             disabled=True, height=38, width=78)
        control_card = UIK.panel(
            [ft.Row(
                [ft.Column(
                    [ft.Text("连接状态", size=12, color=C["text2"]),
                     ft.Row([self.status_dot, self.status_text], spacing=8, tight=True,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER)],
                    spacing=2, tight=True),
                 ft.Container(expand=True), self.btn_stop, self.btn_start],
                spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER)],
            pad=ft.padding.only(16, 0, 16, 0), spacing=0,
        )
        control_card.height = 61

        # ---- 日志（低频信息默认折叠，状态和主操作优先） ----
        self.log_view = ft.ListView(expand=True, auto_scroll=True, spacing=1,
                                    padding=ft.padding.only(4, 3, 4, 3))
        self.log_empty = ft.Text(T("log_placeholder"), size=12, color=C["text3"],
                                 visible=bool(T("log_placeholder")))
        log_box = ft.Container(
            content=ft.Column([self.log_empty, self.log_view], expand=True, spacing=0),
            height=128, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
            padding=ft.padding.symmetric(8, 10),
        )
        log_trailing = []
        if bool(T("btn_clear_log")):
            log_trailing.append(UIK.ghost_button(T("btn_clear_log"), on_click=self._clear_log,
                                                 size=12, height=28))
        if bool(T("btn_open_log")):
            log_trailing.append(UIK.ghost_button(T("btn_open_log"), on_click=self._open_log_dir,
                                                 size=12, height=28))
        self.log_arrow = ft.Text("▾", size=15, color=C["text3"], width=16,
                                 text_align=ft.TextAlign.CENTER)
        self.log_toggle_text = ft.Text("展开日志", size=12, color=C["text2"])
        self.log_toggle_btn = ft.Container(
            content=ft.Row([self.log_toggle_text, self.log_arrow], spacing=4, tight=True,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.symmetric(2, 6), border_radius=UIK.RADIUS["small"],
            ink=True, on_click=lambda e: self._toggle_log(),
        )
        self.log_body = ft.Container(content=log_box, visible=False)
        log_card = UIK.panel([
            ft.Row([
                ft.Icon(ft.Icons.TERMINAL, size=15, color=C["text3"]),
                ft.Text(T("log_title") or "实时日志", size=14, weight=ft.FontWeight.W_600,
                        color=C["text"]),
                ft.Text("排查连接或同步问题时可展开", size=12, color=C["text3"]),
                ft.Container(expand=True),
                *log_trailing,
                self.log_toggle_btn,
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            self.log_body,
        ], pad=ft.padding.only(16, 11, 16, 11), spacing=8)

        tip = ft.Text(T("tip"), size=11.5, color=C["text3"], visible=False)

        self.page_col = ft.Container(
            content=ft.Column([home_header, quick_card, mode_card, control_card, log_card, tip],
                              spacing=10, expand=True, scroll=ft.ScrollMode.AUTO),
            expand=True, visible=True,
            padding=UIK.PAGE_PAD,
        )

        # ================= 右侧：设置（纯展示，不新增业务） =================
        self.settings_view = self._build_settings_view()

        # ================= 右侧：使用教程（独立页面，与联机中心隔离） =================
        self.tutorial_center = None
        self.tutorial_view = None
        if tutorial_ui is not None:
            try:
                self.tutorial_center = tutorial_ui.TutorialCenter(
                    page=self.page, colors=C,
                    on_home=lambda: self._select_view("home"),
                    on_toast=self._toast,
                    muted_get=lambda: bool(self.cfg.get("tutorial_muted")),
                    muted_set=self._set_tutorial_muted,
                )
                self.tutorial_view = self.tutorial_center.container
            except Exception:
                self.tutorial_center = None
                self.tutorial_view = None

        stack_controls = [self.page_col, self.settings_view]
        if self.tutorial_view is not None:
            stack_controls.append(self.tutorial_view)
        self.view_stack = ft.Column(stack_controls, expand=True, spacing=0)
        self.view = "home"

        # ---- 底部状态栏：权限徽标 + 只读原则说明 ----
        admin_ok = is_admin()
        chip_label = T("chip_admin" if admin_ok else "chip_normal")
        admin_chip = UIK.badge(
            chip_label,
            color=C["green"] if admin_ok else C["orange"],
            bg=C["green_soft"] if admin_ok else C["orange_soft"],
            icon=ft.Icons.VERIFIED_USER_OUTLINED if admin_ok else ft.Icons.GPP_MAYBE,
            size=12,
        )
        admin_chip.visible = bool(chip_label)
        # 应用内更新：底部状态栏常驻「检查更新」；发现新版本时出现「一键更新」按钮
        self.update_status_text = ft.Text("", size=12, color=C["text2"])
        self.update_check_btn = UIK.ghost_button(
            "检查更新", on_click=self._on_update_check_click,
            icon=ft.Icons.CLOUD_DOWNLOAD_OUTLINED, size=12, height=28)
        self.update_apply_btn = UIK.primary_button(
            "", on_click=self._on_update_apply_click,
            icon=ft.Icons.ROCKET_LAUNCH_OUTLINED, height=28)
        self.update_apply_btn.visible = False
        footer = ft.Container(
            content=ft.Row(
                [admin_chip, ft.Container(width=6), self.update_status_text,
                 self.update_check_btn, self.update_apply_btn, ft.Container(expand=True),
                 ft.Text("Mod 同步仅在双方确认后写入 · 修改前自动备份", size=12, color=C["text2"])],
                spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            height=40, padding=ft.padding.only(24, 0, 32, 8), bgcolor=C["chrome_bar_bg"],
            border=ft.border.only(top=ft.BorderSide(1, C["chrome_bar_border"])),
        )
        right = ft.Column(
            [ft.Container(content=self.view_stack, expand=True), footer],
            spacing=0, expand=True,
        )
        self._style_nav()
        self._glow_top = ft.Container(
            expand=True,
            gradient=ft.RadialGradient(colors=["#FFD9C7", "#00FFD9C7"], stops=[0.0, 0.45],
                                       center=ft.Alignment(-0.6, -0.7), radius=0.55))
        self._glow_bottom = ft.Container(
            expand=True,
            gradient=ft.RadialGradient(colors=["#C9E2FF", "#00C9E2FF"], stops=[0.0, 0.5],
                                       center=ft.Alignment(0.7, 0.4), radius=0.55))
        self._update_bg_glow()
        try:
            self._local_update_picker = ft.FilePicker(on_result=self._on_update_local_result)
            self.page.overlay.append(self._local_update_picker)
        except Exception:
            self._local_update_picker = None
        page.add(ft.Stack([self._glow_top, self._glow_bottom,
                           ft.Row([sidebar, right], spacing=0, expand=True)], expand=True))
        self._init_mod_panel()
        self._apply_mode(update=False)
        self._refresh_update_ui()
        page.update()

    def _build_settings_view(self) -> ft.Container:
        """设置页：外观主题（立即生效并持久化）+ 权限 / 文件位置 / 帮助展示"""
        def _path_row(k, v):
            return ft.Row(
                [ft.Text(k, size=12, color=C["text2"], width=110),
                 ft.Text(v, size=12, color=C["text"], selectable=True, expand=True,
                         font_family=FONT_MONO)],
                spacing=22, vertical_alignment=ft.CrossAxisAlignment.START,
            )

        self.st_perm_val = ft.Text("", size=12.5, color=C["text"], expand=True,
                                   weight=ft.FontWeight.W_500)
        self.st_exe_val = ft.Text("", size=12.5, color=C["text"], expand=True,
                                  font_family=FONT_MONO)
        self.st_version_val = ft.Text(APP_VERSION, size=12.5, color=C["text"],
                                      expand=True, weight=ft.FontWeight.W_500)
        self.st_update_val = ft.Text("", size=12, color=C["text2"])
        self.st_update_btn = UIK.secondary_button(
            "检查更新", on_click=self._on_update_check_click,
            icon=ft.Icons.SYSTEM_UPDATE_ALT, height=28)
        self.st_update_apply_btn = UIK.primary_button(
            "一键更新", on_click=self._on_update_apply_click,
            icon=ft.Icons.ROCKET_LAUNCH_OUTLINED, height=28)
        self.st_update_apply_btn.visible = False
        self.st_update_progress = ft.ProgressBar(value=0, height=4, color=C["primary"],
                                                  bgcolor=C["line"], visible=False)
        self.st_update_notes = ft.Text("", size=12, color=C["text2"], visible=False,
                                       style=ft.TextStyle(height=1.4))
        run_dir = runtime_dir()
        rep_dir = os.path.join(run_dir, "mod_reports")
        cache_file = os.path.join(run_dir, "mod_align_cache.json")

        header = UIK.page_header(
            "设置",
            "外观切换立即生效并自动保存；其他内容展示当前运行环境与文件位置",
        )

        # ---- 三套主题风格 × 浅色/深色：即时切换，不重建页面、不丢当前操作状态 ----
        self.style_cards = {}
        self.style_marks = {}
        self.style_icons = {}
        self.mode_items = {}
        self.theme_current = ft.Text("", size=12, color=C["text2"])

        def _style_card(style, title, desc, icon, swatches):
            mark = ft.Container(width=14, height=14, border_radius=7,
                                bgcolor="#00000000",
                                border=ft.border.all(1, C["line_strong"]))
            swatch_line = UIK.locked_color(swatches[4])
            preview = ft.Container(
                data="keep-colors",
                content=ft.Row([
                    ft.Container(width=16, height=12, bgcolor=UIK.locked_color(h),
                                 border_radius=4,
                                 border=ft.border.all(1, swatch_line))
                    for h in swatches[:4]
                ], spacing=3, tight=True),
            )
            icon_box = ft.Container(
                content=ft.Icon(icon, size=20, color=C["text"]),
                width=34, height=34, border_radius=UIK.RADIUS["control"],
                bgcolor=C["glass_bg_strong"], alignment=ft.alignment.center,
                shadow=ft.BoxShadow(blur_radius=8, offset=ft.Offset(0, 2),
                                    color=C["shadow_sm"]),
            )
            card = ft.Container(
                content=ft.Row([
                    icon_box,
                    ft.Column([
                        ft.Row([
                            ft.Text(title, size=14, weight=ft.FontWeight.W_600,
                                    color=C["text"], no_wrap=True),
                            preview,
                        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        ft.Text(desc, size=12, color=C["text2"], max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
                    ], spacing=1, tight=True, expand=True),
                    mark,
                ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                on_click=lambda e, s=style: self._set_style(s),
                on_hover=lambda e, s=style: self._hover_style_card(e, s),
                bgcolor=C["glass_bg_soft"], border=ft.border.all(1, C["glass_border"]),
                border_radius=UIK.RADIUS["control"],
                padding=ft.padding.symmetric(10, 13), height=66,
                expand=True, ink=True,
            )
            card.data = "theme-style-" + style
            self.style_cards[style] = card
            self.style_marks[style] = mark
            self.style_icons[style] = icon_box.content
            return card

        style_icons = {
            "glass": ft.Icons.PALETTE_OUTLINED,
            "minimal": ft.Icons.WB_SUNNY_OUTLINED,
            "slate": ft.Icons.MONITOR_OUTLINED,
        }
        style_cards = [
            _style_card(s, UIK.style_label(s), UIK.style_desc(s),
                        style_icons.get(s, ft.Icons.PALETTE_OUTLINED), UIK.style_swatches(s))
            for s in UIK.style_options()
        ]
        for _mode, _label, _icon in (
            ("light", "浅色", ft.Icons.LIGHT_MODE_OUTLINED),
            ("dark", "深色", ft.Icons.DARK_MODE_OUTLINED),
        ):
            _item = UIK.make_segment(_label, _icon)
            _item.on_click = lambda e, m=_mode: self._set_theme(m)
            self.mode_items[_mode] = _item
        mode_row = ft.Row([
            ft.Text("明暗模式", size=12, color=C["text2"]),
            ft.Container(expand=True),
            UIK.segment_group([self.mode_items["light"], self.mode_items["dark"]]),
        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        appearance_card = UIK.panel([
            UIK.section(ft.Icons.PALETTE_OUTLINED, "外观",
                        hint="主题风格 / 明暗模式",
                        trailing=self.theme_current),
            ft.Row(style_cards, spacing=10, vertical_alignment=ft.CrossAxisAlignment.START),
            UIK.divider(),
            mode_row,
            ft.Text("切换后所有页面、表格、弹窗和窗口标题栏立即同步变化；自动保存，下次启动继续使用。",
                    size=12, color=C["text2"]),
        ], pad=ft.padding.only(16, 15, 16, 14), spacing=10)

        note = ft.Container(
            content=ft.Row(
                [ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color=C["accent_text"]),
                 ft.Text("openp2p.exe 需要管理员权限才能启动隧道（联机与 Mod 管理都一样）。"
                         "在 UAC 提示中点「否」时程序仍会打开，但启动隧道会报 WinError 740。",
                         expand=True,
                         style=ft.TextStyle(size=12, color=C["text2"], height=1.5))],
                spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=C["accent_soft"], border=ft.border.all(1, C["accent_line"]),
            border_radius=UIK.RADIUS["control"],
            padding=ft.padding.symmetric(7, 12),
        )

        card_env = UIK.panel([
            UIK.section(ft.Icons.SHIELD_OUTLINED, "权限与运行环境"),
            UIK.kv_row("软件版本", self.st_version_val, label_width=108, spacing=10),
            UIK.kv_row("当前权限", self.st_perm_val, label_width=108, spacing=10),
            UIK.kv_row("openp2p.exe", self.st_exe_val, label_width=108, spacing=10),
            note,
        ], pad=ft.padding.only(16, 15, 16, 14), spacing=7)
        self.st_update_local_btn = UIK.ghost_button(
            "从本地安装包更新…", on_click=self._on_update_local_click,
            icon=ft.Icons.UPLOAD_FILE, size=12, height=28)
        card_update = UIK.panel([
            UIK.section(ft.Icons.SYSTEM_UPDATE_ALT, "版本与更新", hint="应用内云端检查 · 一键覆盖安装"),
            ft.Row([self.st_update_btn, self.st_update_apply_btn, self.st_update_local_btn,
                    ft.Container(expand=True), self.st_update_val],
                   spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            self.st_update_progress,
            self.st_update_notes,
            ft.Text("启动时自动检查最新正式版：GitHub 直连不可用时自动尝试 gh-proxy 镜像与 CDN 清单，下载失败也会自动换源；"
                    "经 SHA-256 校验后覆盖旧 EXE、清理旧版残留并重启。若所有来源都连不上，可手动下载安装包后用「从本地安装包更新…」。"
                    "发布页：github.com/g2076548110-sudo/mconvexl/releases",
                    size=12, color=C["text2"], style=ft.TextStyle(height=1.45)),
        ], pad=ft.padding.only(16, 15, 16, 14), spacing=7)
        card_dir = UIK.panel([
            UIK.section(ft.Icons.FOLDER_OUTLINED, "文件位置",
                        trailing=UIK.ghost_button(T("btn_open_log") or "打开运行目录",
                                                  on_click=self._open_log_dir,
                                                  icon=ft.Icons.OPEN_IN_NEW, size=12, height=28)),
            ft.Column([
                _path_row("运行目录", run_dir),
                _path_row("配置文件", settings_path()),
                _path_row("程序目录", app_dir()),
                _path_row("Mod 缓存", cache_file),
                _path_row("Mod 报告", rep_dir),
            ], spacing=6, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        ], pad=ft.padding.only(16, 15, 16, 14), spacing=7)
        self._refresh_theme_cards()
        return ft.Container(
            content=ft.Column([header, appearance_card, card_env, card_update, card_dir], spacing=10,
                              expand=True, scroll=ft.ScrollMode.AUTO),
            expand=True, visible=False, padding=UIK.PAGE_PAD,
        )

    # ---------- 应用内更新：云端检查 / 一键覆盖安装 / 清理旧版 ----------
    def _on_update_check_click(self, e=None) -> None:
        self._start_update_check(manual=True)

    def _update_auto_check(self) -> None:
        """启动后静默检查一次最新正式版（不阻塞界面，不弹提示）。"""
        time.sleep(2.5)
        self._start_update_check(manual=False)

    def _start_update_check(self, manual: bool = False) -> None:
        st = getattr(self, "_update_state", "idle")
        if st in ("checking", "downloading", "verifying", "applying"):
            return
        if st == "available" and not manual:
            return
        self._update_state = "checking"
        self._update_error = ""
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass
        threading.Thread(target=self._update_check_worker, args=(bool(manual),), daemon=True).start()

    def _update_check_worker(self, manual: bool = False) -> None:
        try:
            rel = fetch_latest_release(timeout=8.0)
            info = update_available(rel)
            if info:
                self._update_info = info
                self._update_state = "available"
            else:
                self._update_info = None
                self._update_state = "uptodate"
        except Exception as ex:
            self._update_error = str(ex) or ex.__class__.__name__
            self._update_state = "error"
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass

    def _on_update_apply_click(self, e=None) -> None:
        info = getattr(self, "_update_info", None)
        if getattr(self, "_update_state", "idle") != "available" or not info:
            return
        if not getattr(sys, "frozen", False):
            self._toast("源码运行模式不支持一键更新，请使用正式发布的 EXE")
            return
        if self.running:
            self._toast("请先停止当前联机，再一键更新")
            return
        try:
            busy = bool(getattr(self.mod_mod, "_busy", False)) if self.mod_mod is not None else False
        except Exception:
            busy = False
        if busy:
            self._toast("请先结束 Mod 对齐 / 同步任务，再一键更新")
            return
        self._update_state = "downloading"
        self._update_progress = 0
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass
        threading.Thread(target=self._update_download_worker, args=(dict(info),), daemon=True).start()

    def _update_download_worker(self, info: dict) -> None:
        dest = os.path.join(runtime_dir(), "updates")

        def _progress(got, total):
            total = total or int(info.get("size") or 0)
            pct = int(got * 100 / total) if total else 0
            pct = max(0, min(100, pct))
            if pct != self._update_progress:
                self._update_progress = pct
                self._refresh_update_ui()
                try:
                    self.page.update()
                except Exception:
                    pass

        try:
            path = download_update(info, dest, progress=_progress)
        except Exception as ex:
            self._update_error = str(ex) or ex.__class__.__name__
            self._update_state = "error"
            self._update_progress = 0
            self._refresh_update_ui()
            try:
                self.page.update()
            except Exception:
                pass
            return
        self._update_state = "verifying"
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass
        ok, msg = stage_update_apply(path, args=list(sys.argv[1:]))
        if not ok:
            self._update_error = msg
            self._update_state = "error"
            self._refresh_update_ui()
            try:
                self.page.update()
            except Exception:
                pass
            return
        self._update_state = "applying"
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass
        time.sleep(0.8)
        try:
            self.shutdown()
        except Exception:
            os._exit(0)

    def _update_guard_ready(self) -> bool:
        """一键更新（云端/本地）前的通用检查：打包版 / 未在联机 / 无 Mod 任务。"""
        if not getattr(sys, "frozen", False):
            self._toast("源码运行模式不支持一键更新，请使用正式发布的 EXE")
            return False
        if self.running:
            self._toast("请先停止当前联机，再更新")
            return False
        try:
            busy = bool(getattr(self.mod_mod, "_busy", False)) if self.mod_mod is not None else False
        except Exception:
            busy = False
        if busy:
            self._toast("请先结束 Mod 对齐 / 同步任务，再更新")
            return False
        return True

    def _on_update_local_click(self, e=None) -> None:
        """选择本地已下载的 MConVexl.exe 作为更新包（连不上 GitHub / 镜像时的兜底）。"""
        st = getattr(self, "_update_state", "idle")
        if st in ("checking", "downloading", "verifying", "applying"):
            self._toast("正在检查或下载更新，请稍候再试")
            return
        if not self._update_guard_ready():
            return
        picker = getattr(self, "_local_update_picker", None)
        if picker is None:
            self._toast("当前环境不支持选择本地文件")
            return
        try:
            picker.pick_files(dialog_title="选择已下载的 MConVexl 安装包（.exe）",
                              file_type=ft.FilePickerFileType.CUSTOM,
                              allowed_extensions=["exe"], allow_multiple=False)
        except Exception as ex:
            self._toast("无法打开文件选择框：{}".format(ex))

    def _on_update_local_result(self, e) -> None:
        """文件选择框回调：校验所选 EXE 并弹出覆盖确认框。"""
        try:
            files = list(getattr(e, "files", None) or [])
            if not files:
                return
            path = str(getattr(files[0], "path", "") or "")
            if not path:
                self._toast("无法读取所选文件路径")
                return
            try:
                cur = os.path.normcase(os.path.abspath(sys.executable))
                if os.path.normcase(os.path.abspath(path)) == cur:
                    self._toast("这是当前正在运行的程序，请选择新下载的安装包")
                    return
                info = local_update_package_info(path)
            except Exception as ex:
                self._toast(str(ex) or "所选文件不可用")
                return
            self._pending_local_update = info
            content = ft.Column([
                ft.Text("将用所选文件覆盖当前版本 {} 并重启：".format(APP_VERSION),
                        size=13, color=C["text"]),
                ft.Text("文件：{}".format(info["name"]), size=12.5, color=C["text"]),
                ft.Text("大小：{:.1f} MB".format(info["size"] / 1048576.0), size=12.5, color=C["text"]),
                ft.Text("SHA-256：", size=12.5, color=C["text"]),
                ft.Text(info["sha256"], size=11.5, color=C["text2"], selectable=True,
                        font_family=FONT_MONO),
                ft.Text("请确认文件来自可信渠道（官方发布页 / 管理员）。设置与数据会保留。",
                        size=12, color=C["text2"]),
            ], tight=True, spacing=6, width=520)
            dlg = ft.AlertDialog(
                modal=True,
                title=ft.Text("从本地安装包更新", size=16, weight=ft.FontWeight.W_600),
                content=content,
                actions=[
                    ft.TextButton("取消", on_click=lambda e: self._close_local_update_dialog()),
                    ft.FilledButton("确认覆盖并重启", on_click=lambda e: self._apply_local_update()),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
            self._local_update_dialog = dlg
            self.page.open(dlg)
        except Exception as ex:
            self._toast("无法打开本地更新确认框：{}".format(ex))

    def _close_local_update_dialog(self) -> None:
        try:
            dlg = getattr(self, "_local_update_dialog", None)
            if dlg is not None:
                self.page.close(dlg)
        except Exception:
            pass

    def _apply_local_update(self) -> None:
        """把选中的本地安装包复制到 updates 目录并交给覆盖脚本，随后退出重启。"""
        info = getattr(self, "_pending_local_update", None)
        self._close_local_update_dialog()
        if not info:
            return
        if not self._update_guard_ready():
            return
        upd_dir = os.path.join(runtime_dir(), "updates")
        dst = os.path.join(upd_dir, "MConVexl-local-{}.exe".format(time.strftime("%Y%m%d_%H%M%S")))
        try:
            os.makedirs(upd_dir, exist_ok=True)
            with open(info["path"], "rb") as srcf, open(dst, "wb") as outf:
                while True:
                    chunk = srcf.read(1024 * 1024)
                    if not chunk:
                        break
                    outf.write(chunk)
            if os.path.getsize(dst) < MIN_EXE_SIZE:
                raise IOError("复制后的安装包不完整")
        except Exception as ex:
            self._toast("无法准备本地安装包：{}".format(ex))
            return
        self._update_state = "applying"
        self._update_progress = 100
        self._refresh_update_ui()
        try:
            self.page.update()
        except Exception:
            pass
        ok, msg = stage_update_apply(dst, args=list(sys.argv[1:]))
        if not ok:
            self._update_error = msg
            self._update_state = "error"
            self._refresh_update_ui()
            try:
                self.page.update()
            except Exception:
                pass
            return
        time.sleep(0.8)
        try:
            self.shutdown()
        except Exception:
            os._exit(0)

    def _refresh_update_ui(self) -> None:
        try:
            st = getattr(self, "_update_state", "idle")
            info = getattr(self, "_update_info", None) or {}
            ver = info.get("version") or ""
            short = {"checking": "正在检查更新…", "available": "发现新版本 {}".format(ver),
                     "downloading": "正在下载… {}%".format(int(getattr(self, "_update_progress", 0) or 0)),
                     "verifying": "正在校验更新包…", "applying": "正在重启并应用更新…",
                     "uptodate": "已是最新版本", "error": "检查更新失败"}.get(st, "")
            detailed = short
            if st == "error":
                detailed = "检查更新失败：{}".format((getattr(self, "_update_error", "") or "")[:90])
            footer_txt = getattr(self, "update_status_text", None)
            if footer_txt is not None:
                footer_txt.value = short
                footer_txt.color = C["primary"] if st == "available" else C["text2"]
            st_val = getattr(self, "st_update_val", None)
            if st_val is not None:
                st_val.value = detailed
            busy = st in ("checking", "downloading", "verifying", "applying")
            for b in (getattr(self, "update_check_btn", None), getattr(self, "st_update_btn", None)):
                if b is not None:
                    b.disabled = busy
            lb = getattr(self, "st_update_local_btn", None)
            if lb is not None:
                lb.disabled = busy
            avail = (st == "available")
            for b in (getattr(self, "update_apply_btn", None), getattr(self, "st_update_apply_btn", None)):
                if b is not None:
                    b.visible = avail
                    b.disabled = not avail
                    if avail:
                        b.text = "一键更新到 {}".format(ver)
            notes = getattr(self, "st_update_notes", None)
            if notes is not None:
                body = re.sub(r"\s+", " ", str(info.get("notes") or "")).strip()
                if avail and body:
                    notes.value = "更新说明：" + body[:240] + ("…" if len(body) > 240 else "")
                    notes.visible = True
                else:
                    notes.visible = False
            bar = getattr(self, "st_update_progress", None)
            if bar is not None:
                bar.visible = st in ("downloading", "verifying", "applying")
                if st == "downloading":
                    bar.value = (getattr(self, "_update_progress", 0) or 0) / 100.0
                elif st in ("verifying", "applying"):
                    bar.value = 1.0
        except Exception:
            pass

    def _refresh_settings_view(self) -> None:
        try:
            admin_ok = is_admin()
            self.st_perm_val.value = ("管理员权限（UAC 已通过）" if admin_ok
                                      else "普通权限（启动隧道会报 WinError 740）")
            self.st_perm_val.color = C["green"] if admin_ok else C["orange"]
            self.st_exe_val.value = ("已就绪 · {}".format(exe_path()) if exe_ready()
                                     else "未释放（首次启动联机会自动释放）")
        except Exception:
            pass

    # ---------- V4.3 全局主题：即时切换 / 持久化 / 不重建页面 ----------
    def _refresh_theme_cards(self) -> None:
        try:
            for style, card in (getattr(self, "style_cards", None) or {}).items():
                active = (style == self.theme_style)
                card.bgcolor = C["primary_soft"] if active else C["glass_bg_soft"]
                card.border = ft.border.all(1, C["primary"] if active else C["glass_border"])
                card.shadow = (ft.BoxShadow(blur_radius=8, offset=ft.Offset(0, 2),
                                            color=C["shadow_sm"]) if active else None)
                mark = self.style_marks.get(style)
                if mark is not None:
                    if active:
                        mark.width = mark.height = 16
                        mark.border_radius = 8
                        mark.border = ft.border.all(4, C["primary_soft"])
                        mark.bgcolor = C["primary"]
                    else:
                        mark.width = mark.height = 14
                        mark.border_radius = 7
                        mark.border = ft.border.all(1, C["line_strong"])
                        mark.bgcolor = "#00000000"
                ic = (getattr(self, "style_icons", None) or {}).get(style)
                if ic is not None:
                    ic.color = C["primary"] if active else C["text"]
            for mode, item in (getattr(self, "mode_items", None) or {}).items():
                UIK.style_segment(item, mode == self.theme)
            if getattr(self, "theme_current", None) is not None:
                self.theme_current.value = "当前：{} · {}".format(
                    UIK.style_label(self.theme_style),
                    "浅色模式" if self.theme == "light" else "深色模式")
                self.theme_current.color = C["accent_text"]
        except Exception:
            pass

    def _hover_style_card(self, e, style: str) -> None:
        try:
            if style == self.theme_style:
                return
            card = (getattr(self, "style_cards", None) or {}).get(style)
            if card is None:
                return
            on = str(e.data).strip().lower() in ("true", "1", "yes")
            card.bgcolor = C["glass_bg_strong"] if on else C["glass_bg_soft"]
            card.border = ft.border.all(1, C["line_strong"] if on else C["glass_border"])
            card.update()
        except Exception:
            pass

    def _apply_titlebar_theme(self) -> None:
        try:
            import win_titlebar
            names = ["flet.exe", "main.exe", "python.exe"]
            if getattr(sys, "frozen", False):
                names.append(os.path.basename(sys.executable).lower())
            pal = UIK.palette(self.theme)
            win_titlebar.update_titlebar_async(
                T("app_title") or APP_TITLE, dark=(self.theme == "dark"),
                exe_names=names, timeout=3.0,
                caption_hex=pal["sidebar"], text_hex=pal["text"], border_hex=pal["card_border"],
            )
        except Exception:
            pass

    def _set_style(self, style: str) -> None:
        """设置页入口：立即切换主题风格并保存；不重建页面，不中断当前任务"""
        self._apply_appearance(style, self.theme)

    def _set_theme(self, mode: str) -> None:
        """设置页入口：立即切换浅色/深色模式并保存；不重建页面，不中断当前任务"""
        self._apply_appearance(self.theme_style, mode)

    def _apply_appearance(self, style: str, mode: str) -> None:
        s = UIK.normalize_style(style)
        m = str(mode or "").strip().lower()
        if m not in ("light", "dark") or (s == self.theme_style and m == self.theme):
            return
        old_pal = UIK.palette(self.theme)
        new_pal = UIK.palette(m, s)
        UIK.set_style(s)
        UIK.set_theme(m)
        self.theme_style = s
        self.theme = m
        self.cfg["theme_style"] = s
        self.cfg["theme"] = m
        try:
            save_settings(self.cfg)
        except Exception:
            pass
        C.clear()
        C.update(new_pal)
        # 同步各模块持有的色板引用（原地更新，后台任务/事件回调继续使用新颜色）
        if self.mod_mod is not None:
            try:
                self.mod_mod.C.clear()
                self.mod_mod.C.update(new_pal)
                if getattr(self.mod_mod, "mod_table", None) is not None:
                    self.mod_mod.mod_table.C.clear()
                    self.mod_mod.mod_table.C.update(new_pal)
            except Exception:
                pass
        if getattr(self, "tutorial_center", None) is not None:
            try:
                self.tutorial_center.C.clear()
                self.tutorial_center.C.update(new_pal)
            except Exception:
                pass
        # 原生主题 + 页面背景
        UIK.apply_page_theme(self.page, m)
        try:
            # 只保留无阴影窗口；不要设置 window.bgcolor，否则 Flet 在 Windows 下会重新带出系统阴影边框
            self.page.window.shadow = False
        except Exception:
            pass
        # 原地替换全部已有控件的颜色与圆角（保留控件实例、输入内容与任务状态）
        roots = []
        try:
            roots.extend(list(getattr(self.page, "controls", []) or []))
            roots.extend(list(getattr(self.page, "overlay", []) or []))
        except Exception:
            pass
        try:
            roots.extend([self.page_col, self.settings_view])
            if self.tutorial_view is not None:
                roots.append(self.tutorial_view)
            if self.mod_mod is not None:
                roots.append(self.mod_mod.container)
                dlg = getattr(getattr(self.mod_mod, "mod_table", None), "_detail_dlg", None)
                if dlg is not None:
                    roots.append(dlg)
        except Exception:
            pass
        try:
            UIK.recolor_tree(roots, old_pal, new_pal)
        except Exception:
            pass
        try:
            UIK.restyle_tree(roots, s)
        except Exception:
            pass
        # 动态状态颜色刷新（选中态 / 方向 / 阶段 / 概览 / 导航）
        try:
            self._refresh_mode_controls()
            self._style_nav()
            self._refresh_settings_view()
            self._refresh_theme_cards()
            tc = getattr(self, "tutorial_center", None)
            if tc is not None and hasattr(tc, "apply_theme"):
                tc.apply_theme()
            if self.mod_mod is not None and hasattr(self.mod_mod, "apply_theme"):
                self.mod_mod.apply_theme(old_pal, new_pal)
        except Exception:
            pass
        try:
            self._update_bg_glow()
        except Exception:
            pass
        self._apply_titlebar_theme()
        try:
            self.page.update()
        except Exception:
            pass

    def _update_bg_glow(self) -> None:
        """玻璃质感：按 tokens.css 在页面底层铺设两团柔光（其余风格关闭）。"""
        glass = str(getattr(self, "theme_style", "glass")) == "glass"
        dark = self.theme == "dark"
        top = getattr(self, "_glow_top", None)
        bottom = getattr(self, "_glow_bottom", None)
        if top is None or bottom is None:
            return
        top.visible = glass
        bottom.visible = glass
        if dark:
            top.gradient.colors = ["#33FF8A5C", "#00FF8A5C"]
            bottom.gradient.colors = ["#2E69A8FF", "#0069A8FF"]
        else:
            top.gradient.colors = ["#FFD9C7", "#00FFD9C7"]
            bottom.gradient.colors = ["#C9E2FF", "#00C9E2FF"]

    def _toggle_log(self) -> None:
        self._log_expanded = not self._log_expanded
        try:
            self.log_body.visible = self._log_expanded
            self.log_arrow.value = "▴" if self._log_expanded else "▾"
            self.log_toggle_text.value = "收起日志" if self._log_expanded else "展开日志"
            self.page.update()
        except Exception:
            pass

    # ---------- Mod 管理面板的挂载与显隐 ----------
    def _init_mod_panel(self) -> None:
        """把「Mod 管理」面板挂到同一个窗口里；任何异常都不影响原有联机功能"""
        if mod_align is None:
            return
        try:
            self.mod_mod = mod_align.ModAlignModule(
                page=self.page,
                colors=C,
                runtime_root=runtime_dir(),
                ensure_openp2p=ensure_openp2p,
                gen_uid=gen_uid,
                pick_free_port=pick_free_port,
                token=DEFAULT_TOKEN,
                settings_get=lambda: (self.cfg.get("mod_align") or {}),
                settings_save=self._save_mod_settings,
                toast=self._toast,
            )
            self.mod_mod.on_back = self._close_mod_panel
            # Mod 管理面板与联机中心并列挂在右侧工作区，互不影响
            self.view_stack.controls.append(self.mod_mod.container)
        except Exception as e:
            self.mod_mod = None
            try:
                if self.mod_tab is not None:
                    self.mod_tab.visible = False
                self.add_log("[gui] Mod 管理模块加载失败（联机功能不受影响）：{}".format(e),
                             color=C["text3"])
            except Exception:
                pass

    def _save_mod_settings(self, data: dict) -> None:
        self.cfg["mod_align"] = data
        save_settings(self.cfg)

    def _hide_views(self) -> None:
        """隐藏右侧工作区的所有页面（联机中心 / 设置 / 教程 / Mod 管理）"""
        self.page_col.visible = False
        self.settings_view.visible = False
        if self.tutorial_view is not None:
            self.tutorial_view.visible = False
        if self.mod_mod is not None:
            try:
                # 从 Mod 管理页切走时先通知模块断开隧道并停止后台任务，避免连接/端口残留
                if getattr(self.mod_mod.container, "visible", False) and self.view == "mod":
                    self.mod_mod.set_visible(False)
                self.mod_mod.container.visible = False
            except Exception:
                pass

    def _open_mod_panel(self, e=None) -> None:
        if self.mod_mod is None:
            self._toast("Mod 管理模块没有加载成功")
            return
        if self.view == "mod":
            return
        self._hide_views()
        self.mod_mod.set_visible(True)
        self.view = "mod"
        self._style_nav()
        self.page.update()

    def _close_mod_panel(self) -> None:
        if self.mod_mod is None:
            return
        self._hide_views()
        self.page_col.visible = True
        self.view = "home"
        self._style_nav()
        self.page.update()

    # ---------- 新增：使用教程（独立页面：选择游戏 → 分步教程） ----------
    def _set_tutorial_muted(self, muted: bool) -> None:
        """写入原有配置字段 tutorial_muted（语义不变：True = 启动时不再自动打开教程）"""
        self.cfg["tutorial_muted"] = bool(muted)
        save_settings(self.cfg)

    def _open_tutorial(self, e=None, game=None) -> None:
        """进入教程中心：默认显示游戏选择页；指定 game 时直接进入该游戏教程"""
        if self.tutorial_center is None:
            self._toast("教程模块没有加载成功")
            return
        self._hide_views()
        self.tutorial_center.set_visible(True, update=False)
        if game:
            self.tutorial_center.show_game(game, update=False)
        else:
            self.tutorial_center.show_list(update=False)
        self.view = "tutorial"
        self._style_nav()
        try:
            self.page.update()
        except Exception:
            pass

    # ---------- 导航（联机中心 / 设置 / Mod 管理 / 教程） ----------
    def _select_view(self, view: str) -> None:
        if view == "mod":
            self._open_mod_panel()
            return
        if view == "tutorial":
            self._open_tutorial()
            return
        self._hide_views()
        if view == "settings":
            self._refresh_settings_view()
        self.page_col.visible = (view == "home")
        self.settings_view.visible = (view == "settings")
        self.view = view
        self._style_nav()
        try:
            self.page.update()
        except Exception:
            pass

    def _style_nav(self) -> None:
        UIK.style_nav_item(self.nav_home, self.view == "home")
        if self.nav_mod is not None:
            UIK.style_nav_item(self.nav_mod, self.view == "mod")
        if getattr(self, "nav_tutorial", None) is not None:
            UIK.style_nav_item(self.nav_tutorial, self.view == "tutorial")
        UIK.style_nav_item(self.nav_settings, self.view == "settings")

    # ---------- 模式 ----------
    def _make_tab(self, label: str, icon, value: str) -> ft.Container:
        c = UIK.make_segment(label, icon)

        def _tab_hover(e, ctl=c, val=value):
            try:
                on = str(e.data).strip().lower() in ("true", "1", "yes")
                if self._mode_selected == val:
                    ctl.bgcolor = C["primary"]
                else:
                    ctl.bgcolor = C["glass_bg_strong"] if on else "#00000000"
                ctl.update()
            except Exception:
                pass

        c.on_hover = _tab_hover
        c.on_click = lambda e, v=value: self._set_mode(v)
        return c

    def _show_tutorial(self, e=None, remind: bool = True) -> None:
        """打开教程中心（游戏选择页）。
        保留原方法名与参数，兼容首次启动自动打开与设置页入口；
        不再直接弹出固定的《我的世界 Java 版》教程。"""
        self._open_tutorial()

    def _refresh_tabs(self) -> None:
        # V4.5：蓝色强调只跟随用户主动选择；未选择时保留默认模式但不标蓝
        for tab, val in ((self.tab_host, "host"), (self.tab_guest, "guest")):
            active = (self._mode_selected == val)
            current = (self.mode == val)
            enabled = (current or not self.running)
            UIK.style_segment(tab, active, enabled=enabled)
            tab.data = "active" if active else ""
            tab.bgcolor = C["primary"] if active else "#00000000"
            try:
                icon = tab.content.controls[0] if len(tab.content.controls) > 1 else None
                text = tab.content.controls[-1]
                if icon is not None:
                    icon.color = C["primary_ink"] if active else C["text3"]
                text.color = C["primary_ink"] if active else C["text2"]
                text.weight = ft.FontWeight.W_500
            except Exception:
                pass

    def _refresh_quick_tiles(self) -> None:
        for val, refs in (getattr(self, "quick_tiles", {}) or {}).items():
            active = (self._mode_selected == val)
            refs["tile"].bgcolor = C["primary_soft"] if active else C["glass_bg_soft"]
            refs["tile"].border = ft.border.all(
                1, C["primary"] if active else C["glass_border"])
            refs["tile"].data = "quick-selected" if active else "quick-mode"
            refs["icon_box"].bgcolor = C["primary"] if active else C["glass_bg_strong"]
            refs["icon"].color = C["primary_ink"] if active else C["text2"]
            refs["title"].color = C["text"]
            refs["chevron"].color = C["text2"]
            badge = refs.get("badge")
            if badge is not None:
                badge.visible = (not self._mode_selected) and (self.mode == val)
                badge.bgcolor = C["inner"]
                try:
                    badge.content.color = C["text2"]
                except Exception:
                    pass

    def _refresh_mode_default_hint(self) -> None:
        if self._mode_selected:
            self.mode_default_hint.value = ""
        else:
            name = T("tab_host") if self.mode == "host" else T("tab_guest")
            self.mode_default_hint.value = "默认：{}".format(name)

    def _refresh_mode_controls(self) -> None:
        self._refresh_tabs()
        self._refresh_quick_tiles()
        self._refresh_mode_default_hint()

    def _apply_mode(self, update: bool = True) -> None:
        host = self.mode == "host"
        self.host_card.visible = host
        self.guest_card.visible = not host
        # 共享带宽框固定宽度，两种模式保持同一位置
        self.btn_start.text = T("btn_start_host") if host else T("btn_start_guest")
        self._refresh_mode_controls()
        if update:
            self.page.update()

    def _set_mode(self, value: str) -> None:
        if self.running:
            self._toast("请先停止当前联机，再切换模式")
            return
        if value not in ("host", "guest"):
            return
        # 用户主动点击即进入选中态（即使重复点击当前默认模式也要显示蓝色强调）
        self._mode_selected = value
        if value != self.mode:
            self.mode = value
            self.cfg["mode"] = value
            save_settings(self.cfg)
        self._apply_mode()

    # ---------- 小工具 ----------
    def _toast(self, msg: str) -> None:
        try:
            self.page.open(UIK.snack(msg))
        except Exception:
            try:
                self.page.open(ft.SnackBar(ft.Text(msg, size=13, color=C["text"]),
                                           bgcolor=C["control"], duration=2200))
            except Exception:
                pass

    def _copy_uid(self, e=None) -> None:
        self._copy(self.uid_text.value)

    def _copy_addr(self, e=None) -> None:
        self._copy(self.addr_text.value)

    def _write_clipboard(self, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        try:
            self.page.set_clipboard(text)
            return True
        except Exception:
            pass
        try:
            r = subprocess.run(["clip"], input=text.encode("utf-8"),
                               creationflags=CREATE_NO_WINDOW, check=False)
            return r.returncode == 0
        except Exception:
            return False

    def _copy_room_info(self, e=None) -> None:
        uid = (self.uid or "").strip()
        port = self._int(self.host_port.value, 1, 65535)
        if not uid:
            self._toast("没有可复制的 UID，请先换一个")
            return
        if not port:
            self._toast("游戏端口填写有误（1-65535），无法复制房间信息")
            return
        if not self._write_clipboard(build_room_info(uid, port)):
            self._toast("复制失败，请手动复制房主 UID 和房间端口")
            return
        msg = "已复制房间信息：房主 UID {}，房间端口 {}。发给好友即可一键粘贴。".format(uid, port)
        if not self.running:
            msg += "（启动联机后好友才能连入）"
        elif not self.online:
            msg += "（正在启动，稍等在线后再让好友连接）"
        self._toast(msg)

    def _copy(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            self._toast("没有可复制的内容")
            return
        ok = self._write_clipboard(text)
        self._toast("已复制：{}".format(text) if ok else "复制失败，请手动选中文本")

    def _paste_room_info(self, e=None) -> None:
        if self.mode != "guest":
            return
        if self.running:
            self._toast("请先停止当前联机，再粘贴房间信息")
            return
        if self._paste_room_busy:
            return
        if mod_align is None or not callable(getattr(mod_align, "_read_windows_clipboard_text", None)):
            self._toast("当前环境无法读取剪贴板，请手动填写房主 UID 和房间端口")
            return
        self._paste_room_busy = True
        try:
            self.btn_paste_room_info.disabled = True
            self._toast("正在读取剪贴板…")
            self.page.update()
        except Exception:
            pass
        try:
            threading.Thread(target=self._paste_room_worker, daemon=True,
                             name="mcon-paste-room").start()
        except Exception as e:
            self._finish_paste_room_info(None, "无法启动剪贴板读取线程（{}）".format(e))

    def _paste_room_worker(self) -> None:
        text, err = None, ""
        try:
            text, err = mod_align._read_windows_clipboard_text()
        except Exception as e:
            err = str(e) or "未知错误"
        try:
            self._finish_paste_room_info(text, err)
        except Exception as e:
            self._paste_room_busy = False
            try:
                self.btn_paste_room_info.disabled = False
            except Exception:
                pass
            try:
                self._toast("粘贴房间信息失败：{}".format(e))
                self.page.update()
            except Exception:
                pass

    def _finish_paste_room_info(self, raw_text, read_error: str = "") -> None:
        self._paste_room_busy = False
        try:
            self.btn_paste_room_info.disabled = False
        except Exception:
            pass
        if read_error:
            self._toast("读取剪贴板失败：{}。请确认剪贴板可用后重试，或手动填写房主 UID 和房间端口。".format(read_error))
            try:
                self.page.update()
            except Exception:
                pass
            return
        if self.running:
            self._toast("请先停止当前联机，再粘贴房间信息")
            return
        if self.mode != "guest":
            self._toast("请先切换到「加入房间」，再粘贴房间信息")
            return
        info, err = parse_room_info(raw_text)
        if err:
            self._toast(err)
            try:
                self.page.update()
            except Exception:
                pass
            return
        try:
            uid, port = info["uid"], info["port"]
            self.guest_uid.value = uid
            self.guest_host_port.value = str(port)
            self.guest_local_port.value = str(port)
            self.addr_text.value = "127.0.0.1:{}".format(port)
            self.cfg["guest_uid"] = uid
            self.cfg["guest_host_port"] = port
            save_settings(self.cfg)
            self._toast("已粘贴房间信息：房主 UID {}，房间端口 {}，本地代理端口 {}。请检查后点「启动隧道」。".format(
                uid, port, port))
        except Exception as e:
            self._toast("粘贴房间信息失败：{}".format(e))
        try:
            self.page.update()
        except Exception:
            pass

    def _regen_uid(self, e=None) -> None:
        if self.running:
            self._toast("联机中不能更换 UID，请先停止")
            return
        self.uid = gen_uid()
        self.uid_text.value = self.uid
        self.cfg["uid"] = self.uid
        save_settings(self.cfg)
        self.page.update()

    # ---------- 共享带宽 ----------
    def _detect_share(self) -> None:
        """后台检测本机宽带，给出“四分之一”作为默认共享带宽"""
        mbps = detect_link_mbps()
        if self._closing or self._share_user_set:
            return
        bw = suggest_share_bw(mbps)
        self.share_bw.value = str(bw)
        # 右侧那行字固定为“默认不用管”，不再被检测结果覆盖（检测结果写进日志备查）
        self.share_hint.value = T("share_hint")
        self.share_hint.visible = bool(T("share_hint"))
        if mbps > 0:
            self.add_log("[gui] 检测到本机网卡速率约 {} Mbps，已按四分之一填入共享带宽 {} Mbps（可手动改）"
                          .format(int(mbps), bw))
        else:
            self.add_log("[gui] 未能检测到网卡速率，共享带宽先用默认值（可手动改）")
        try:
            self.page.update()
        except Exception:
            pass

    # ---------- 首次使用：把内置的 openp2p 释放到同目录 ----------
    def _prepare_engine(self) -> None:
        """把随包自带的 openp2p.exe 释放/更新到同目录（不联网，SHA256 校验版本）"""
        if self._downloading:
            return
        self._downloading = True
        try:
            self.status("正在准备 openp2p.exe…", C["orange"])
            path = ensure_openp2p(progress=self._download_progress)
            self.engine_ready = True
            self._enqueue("[gui] openp2p 已就绪：{}".format(path))
            self.status("openp2p 已就绪，可以启动", C["text3"])
        except Exception as ex:
            self.engine_ready = False
            self._enqueue("[gui] openp2p 准备失败：{}".format(ex))
            self._enqueue("[gui] 可以手动下载 {} ，解压出 openp2p.exe 放到 {}".format(
                OPENP2P_ZIP_URL, app_dir()))
            self.status("openp2p 准备失败，点启动可重试", C["red"])
        finally:
            self._downloading = False
            try:
                self.page.update()
            except Exception:
                pass

    def _download_progress(self, pct: int) -> None:
        self.status("正在准备 openp2p.exe…", C["orange"])
        try:
            self.page.update()
        except Exception:
            pass

    def _on_share_input(self, e=None) -> None:
        raw = self.share_bw.value or ""
        digits = re.sub(r"\D", "", raw)[:4]
        new = str(int(digits)) if digits else "0"
        if new != raw:
            self.share_bw.value = new
        self._share_user_set = True
        self.share_hint.value = "手动值：{} Mbps（0 = 不共享，同时也用不了别人的共享节点）".format(new)
        try:
            self.page.update()
        except Exception:
            pass

    def _on_host_port_change(self, e=None) -> None:
        """房主端口变化时，本地端口固定跟随（本地框只读，不接受手输）"""
        self._clamp_port(self.guest_host_port)
        v = (self.guest_host_port.value or "").strip()
        self.guest_local_port.value = v
        self.addr_text.value = "127.0.0.1:{}".format(v) if v else "127.0.0.1:"
        try:
            self.page.update()
        except Exception:
            pass

    def _on_host_port_input(self, e=None) -> None:
        """房主模式的 MC 端口：只允许 1-65535"""
        if self._clamp_port(self.host_port):
            try:
                self.page.update()
            except Exception:
                pass

    @staticmethod
    def _clamp_port(field) -> bool:
        """把输入框内容收拢成合法端口：纯数字、最多 5 位、范围 1-65535"""
        raw = field.value or ""
        digits = re.sub(r"\D", "", raw)[:5]
        if digits:
            n = int(digits)
            if n > 65535:
                new = "65535"
            elif n < 1:
                new = "1"
            else:
                new = str(n)
        else:
            new = ""
        if new != raw:
            field.value = new
            return True
        return False

    @staticmethod
    def _int(v, lo: int, hi: int):
        try:
            n = int(str(v).strip())
            return n if lo <= n <= hi else None
        except Exception:
            return None

    def status(self, text: str, color: str) -> None:
        self.status_text.value = text
        self.status_dot.bgcolor = color

    # ---------- 启动 / 停止 ----------
    def _start(self, e=None) -> None:
        self.add_log("[gui] 点击启动 · 模式={}".format(self.mode), color=C["text3"])
        if self.running:
            self._toast("已经在运行了")
            return
        if not exe_ready():
            if not self._downloading:
                threading.Thread(target=self._prepare_engine, daemon=True).start()
            self._toast("正在准备 openp2p.exe，稍等一秒再点启动")
            return

        token = (self.cfg.get("token") or DEFAULT_TOKEN).strip() or DEFAULT_TOKEN
        bw = self._int(self.share_bw.value, 0, 1000)
        if bw is None:
            self._toast("共享带宽填写有误（0-1000 Mbps）")
            return

        port_note = ""
        if self.mode == "host":
            p = self._int(self.host_port.value, 1, 65535)
            if not p:
                self._toast("MC 端口填写有误（1-65535）")
                return
            if in_reserved_range(p):
                alt = suggest_usable_port(p + 1) or suggest_usable_port(25566)
                self._toast("端口 {} 被 Windows 保留（Hyper-V/WSL/Docker 占用的段），"
                            "换一个，例如 {}".format(p, alt or 25566))
                return
            self.cfg["host_port"] = p
            self.cfg["uid"] = self.uid
            save_settings(self.cfg)
            args = ["-newconfig", "-token", token, "-node", self.uid, "-srcport", str(p)]
            self.status("正在登录 openp2p 网络（约 10 秒）…", C["orange"])
        else:
            uid = (self.guest_uid.value or "").strip()
            hp = self._int(self.guest_host_port.value, 1, 65535)
            if not uid:
                self._toast("请填写房主的 UID")
                return
            if not hp:
                self._toast("房主端口填写有误（1-65535）")
                return
            # 本地代理端口优先沿用房主端口（两台机器可以同号）；若本机被占用或落在保留段，
            # 自动换一个本机可用的空闲端口并刷新界面地址，不再要求房主改端口。
            lp = pick_usable_local_port(hp)
            if not lp:
                self._toast("本机找不到可用的本地代理端口，请先关闭占用端口的程序后重试")
                return
            self.guest_local_port.value = str(lp)
            if lp != hp:
                why = ("落在 Windows 保留段（Hyper-V/WSL/Docker）"
                       if in_reserved_range(hp) else "已被占用")
                port_note = "[gui] 本地端口 {} {}，已自动改用 {}（游戏里仍连 127.0.0.1:{}）".format(
                    hp, why, lp, lp)
            self.cfg["guest_uid"] = uid
            self.cfg["guest_host_port"] = hp
            self.cfg["guest_local_port"] = lp
            save_settings(self.cfg)
            self.addr_text.value = "127.0.0.1:{}".format(lp)
            args = ["-newconfig", "-token", token, "-node", gen_uid(),
                    "-peernode", uid, "-dstport", str(hp), "-srcport", str(lp)]
            self.status("正在连接房主 {} …".format(uid), C["orange"])

        self.cfg["share_bw"] = bw
        save_settings(self.cfg)
        args += ["-sharebandwidth", str(bw)]

        # 同机双开时 publicipport 必须不同，显式分配一个空闲端口
        pp = pick_free_port()
        if pp:
            args += ["-publicipport", str(pp)]

        self._clear_log()
        self.log_empty.visible = False
        if port_note:
            self.add_log(port_note, color=C["orange"])
        self.add_log("[gui] 启动参数：" + " ".join(args), color=C["text3"])
        try:
            self.engine.start(args)
        except Exception as ex:
            self.status("启动失败：{}".format(ex), C["red"])
            self._toast("启动失败：{}".format(ex))
            self.page.update()
            return

        self.running = True
        self.online = False
        self._user_stop = False
        self._retry = 0
        self._probe_fail = 0
        self._rtt_ms = 0
        self._link_kind = ""
        self._online_at = 0.0
        self._last_args = list(args)
        self._set_link("", 0)
        self._start_guard()
        self.btn_start.disabled = True
        self.btn_stop.disabled = False
        self.share_bw.disabled = True
        self._refresh_tabs()
        self.page.update()

    def _stop(self, e=None) -> None:
        self._user_stop = True
        self._guard_on = False
        self.engine.stop()
        self.running = False
        self.online = False
        self._set_link("", 0)
        self.btn_start.disabled = False
        self.btn_stop.disabled = True
        self.share_bw.disabled = False
        self._refresh_tabs()
        self.status("已停止", C["text3"])
        self.add_log("[gui] 隧道已停止，openp2p 进程已结束", color=C["text3"])
        self.page.update()

    # ---------- 链路质量与守护 ----------
    LINK_NAMES = {"ipv6": "IPv6 直连", "lan": "局域网直连",
                  "punch": "打洞直连", "relay": "中继（延迟偏高）"}

    def _set_link(self, kind: str, rtt: int) -> None:
        # 界面上的“链路”悬浮标签已经去掉，这里只记住状态（日志里仍会显示）
        self._link_kind = kind or ""
        self._rtt_ms = int(rtt or 0)

    def _detect_link(self, line: str) -> None:
        """从 openp2p 日志里判断实际走的是直连还是中继，以及实测 rtt"""
        low = line.lower()
        m = re.search(r"rtt=(\d+)\s*ms", low)
        rtt = int(m.group(1)) if m else self._rtt_ms
        direct = ("ipv6", "lan", "punch")
        kind = self._link_kind
        if "ipv6 tcp connection ok" in low:
            kind = "ipv6"
        elif "intranet tcp connection ok" in low:
            kind = "lan"
        elif re.search(r"(tcp|udp)\s*punch[^\n]*ok", low):
            kind = "punch"
        elif "relay" in low and ("connection ok" in low or "tunnel ok" in low):
            # 已经走直连的话，不要因为后面的 relay 重连探测把状态降级
            kind = kind if kind in direct else "relay"
        if kind != self._link_kind or (m and int(m.group(1)) != self._rtt_ms):
            self._set_link(kind, rtt)

    def _start_guard(self) -> None:
        """守护线程：进程崩了自动拉起；玩家端再加一层端口探活"""
        if self._guard_on:
            return
        self._guard_on = True
        threading.Thread(target=self._guard_loop, daemon=True).start()

    def _guard_loop(self) -> None:
        while True:
            time.sleep(2)
            if not self._guard_on or not self.running or self._closing or self._user_stop:
                return
            p = self.engine.proc
            if p is None or p.poll() is not None:
                self._restart_tunnel("openp2p 进程已退出")
                continue
            now = time.time()
            # 稳定在线 60 秒后清零自动恢复计数：长局中偶发抖动不会耗尽 5 次上限
            if (self.online and self._online_at > 0
                    and now - self._online_at >= 60 and self._retry):
                self._retry = 0
                self.add_log("[gui] 隧道已稳定在线 60 秒，自动恢复计数已重置", color=C["text3"])
            if self.mode == "guest" and self.online:
                # 就绪 20 秒后再开始探活，避免把启动期的正常延迟当成故障
                if now - self._online_at > 20 and now - self._last_probe > 60:
                    self._last_probe = now
                    lp = self._int(self.guest_local_port.value, 1, 65535)
                    if lp and not probe_tcp(lp):
                        self._probe_fail += 1
                        self.add_log("[gui] 本地端口 {} 探活失败（第 {} 次）".format(lp, self._probe_fail),
                                     color=C["orange"])
                        if self._probe_fail >= 2:
                            self._restart_tunnel("隧道无响应（本地端口连不上）")
                    else:
                        self._probe_fail = 0

    def _restart_tunnel(self, reason: str) -> None:
        if self._closing or self._user_stop:
            return
        self._retry += 1
        if self._retry > 5:
            self._guard_on = False
            self.running = False
            self.status("多次自动恢复失败，请点停止后重新启动", C["red"])
            self.add_log("[gui] 连续 5 次自动恢复失败，已停止守护", color=C["red"])
            self._set_link("", 0)
            try:
                self.engine.stop()
            except Exception:
                pass
            try:
                self.btn_start.disabled = False
                self.btn_stop.disabled = True
                self.page.update()
            except Exception:
                pass
            return
        self.add_log("[gui] {}，自动重启隧道（第 {} 次）".format(reason, self._retry), color=C["orange"])
        self.status("连接中断，正在自动恢复…", C["orange"])
        self.online = False
        self._online_at = 0.0
        self._probe_fail = 0
        self._set_link("", 0)
        try:
            self.page.update()
        except Exception:
            pass
        try:
            self.engine.stop()
        except Exception:
            pass
        time.sleep(2)
        if self._user_stop or self._closing or not self._guard_on:
            return
        try:
            self.engine.start(self._last_args)
            self.add_log("[gui] 已重新拉起 openp2p", color=C["text3"])
        except Exception as ex:
            self.add_log("[gui] 重新拉起失败：{}".format(ex), color=C["red"])
        try:
            self.page.update()
        except Exception:
            pass

    # ---------- 日志 ----------
    def _enqueue(self, line: str) -> None:
        self.log_q.put(line)

    def add_log(self, line: str, color: str = None) -> None:
        # 内部自测用：设 MCLINK_LOG_FILE 时把日志同时写文件，便于自动化核对
        _dbg = os.environ.get("MCLINK_LOG_FILE")
        if _dbg:
            try:
                with open(_dbg, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass
        # 连续重复行（去掉时间戳与 appid 后相同）折叠显示，避免刷屏
        norm = re.sub(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(\.\d+)? \d+ ", "", line)
        norm = re.sub(r"appid:\d+ ", "", norm)
        if norm == self._last_norm and self._last_text is not None:
            self._dup_times += 1
            self._last_text.value = "{}    （重复 {} 次）".format(self._last_base, self._dup_times)
            return
        self._last_norm = norm
        self._dup_times = 1
        self._last_base = line
        if color is None:
            low = line.lower()
            if "warn" in low:
                color = C["orange"]
            elif "error" in low or " fail" in low:
                color = C["red"]
            elif "login ok" in low:
                color = C["primary"]
            elif "listen on port" in low or "connection ok" in low or "handshake" in low:
                color = C["primary"]
            elif line.startswith("[gui]"):
                color = C["text3"]
            else:
                color = C["log_text"]
        txt = ft.Text(line, size=11.5, font_family=FONT_MONO, color=color, selectable=True)
        self.log_view.controls.append(txt)
        self._last_text = txt
        try:
            if getattr(self, "log_empty", None) is not None and self.log_empty.visible:
                self.log_empty.visible = False      # 有日志后隐藏空状态占位文字
        except Exception:
            pass
        if len(self.log_view.controls) > MAX_LOG_LINES:
            del self.log_view.controls[0:200]

    def _pump_logs(self) -> None:
        """后台线程：把 openp2p 输出刷到界面，并解析 UID / 就绪状态"""
        while not self._closing:
            batch = []
            try:
                while True:
                    batch.append(self.log_q.get_nowait())
            except queue.Empty:
                pass
            if batch:
                for line in batch:
                    self.add_log(line)
                    self._parse(line)
                try:
                    self.page.update()
                except Exception:
                    pass
            time.sleep(0.12)

    def _parse(self, line: str) -> None:
        try:
            self._detect_link(line)
        except Exception:
            pass
        m = LOGIN_RE.search(line)
        if m and self.mode == "host":
            node = m.group(1)
            self.uid = node
            self.uid_text.value = node
            self.cfg["uid"] = node
            save_settings(self.cfg)
            self.online = True
            self._online_at = time.time()
            self.status("在线 · UID {}（可发给好友了）".format(node), C["primary"])
            return

        if self.mode == "guest":
            m2 = LISTEN_RE.search(line)
            if m2:
                self.online = True
                self._online_at = time.time()
                self._probe_fail = 0
                self.status("隧道已就绪 · 游戏里连 127.0.0.1:{}".format(m2.group(1)), C["primary"])
                return
            if "login ok" in line and not self.online:
                self.status("已登录网络，正在打洞…", C["orange"])

            # 只有确实指向房主节点的断链才提示重连
            if self.online and "checkDirectTunnel detect peer" in line and "disconnect" in line:
                p = re.search(r"detect peer\s+(\S+)", line)
                if p and p.group(1).strip() and not p.group(1).startswith("relay"):
                    self.online = False
                    self.status("与房主连接中断，自动重连中…", C["orange"])

    def _clear_log(self, e=None) -> None:
        self.log_view.controls.clear()
        self._last_norm = None
        self._last_text = None
        self._last_base = ""
        self._dup_times = 0
        try:
            self.log_empty.visible = True
            self.page.update()
        except Exception:
            pass

    def _open_log_dir(self, e=None) -> None:
        try:
            os.startfile(runtime_dir())
        except Exception:
            self._toast("无法打开目录：{}".format(runtime_dir()))

    # ---------- 关闭 ----------
    def _on_window_event(self, e) -> None:
        ev = str(getattr(e, "type", "") or getattr(e, "data", "")).lower()
        if "close" in ev:
            self.shutdown()

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._guard_on = False
        self._user_stop = True
        try:
            self.engine.stop()
        except Exception:
            pass
        # 新增：结束 Mod 管理模块自己的 openp2p 子进程（与联机隧道互不影响）
        try:
            if self.mod_mod is not None:
                self.mod_mod.shutdown()
        except Exception:
            pass

        # 退出的关键：flet 客户端是从 onefile 的临时目录（%TEMP%\_MEIxxxx）里跑的，
        # 只要它还没退，打包壳就删不掉临时目录，于是弹 "Failed to remove temporary directory"。
        # 所以这里必须“同步”把它结束掉：如果用后台线程，flet 窗口一关主线程就退出了，
        # 线程还没跑完进程就没了，等于没清理。
        _kill_flet_client()
        # 不能只 sleep 一个固定时间就退出：文件句柄释放有延迟，退出太早照样删不掉。
        # 这里轮询等到界面进程真的没了（最多 3 秒），再留 0.4 秒给系统回收句柄。
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not _flet_client_alive():
                break
            time.sleep(0.15)
        time.sleep(0.4)
        os._exit(0)


def _list_processes():
    """枚举 (pid, ppid, exe name)，不依赖 WMI / PowerShell（快且不会卡）"""
    import ctypes
    from ctypes import wintypes as wt
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID = ctypes.c_void_p(-1).value

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_char * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID:
        return []
    out = []
    try:
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if k32.Process32First(snap, ctypes.byref(pe)):
            while True:
                out.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID),
                            pe.szExeFile.decode("mbcs", "ignore").lower()))
                if not k32.Process32Next(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return out


def _kill_flet_client() -> None:
    """结束本次运行的 flet.exe 界面进程（按父子关系找，找不到才退回按名字杀）"""
    if os.name != "nt":
        return
    me = os.getpid()
    procs = _list_processes()
    children = [p for p, pp, name in procs if name == "flet.exe" and pp == me]
    if not children:
        # flet 客户端可能被再包一层父进程，退一步用名字匹配（flet.exe 基本只有它会用）
        children = [p for p, pp, name in procs if name == "flet.exe"]
    done = 0
    for pid in children:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           creationflags=CREATE_NO_WINDOW, timeout=8,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            done += 1
        except Exception:
            pass
    _q = os.environ.get("MCLINK_LOG_FILE")
    if _q:
        try:
            with open(_q, "a", encoding="utf-8") as f:
                f.write("[gui] 退出清理：已结束 flet 界面进程 {} 个\n".format(done))
        except Exception:
            pass


def _flet_client_alive() -> bool:
    """本次运行是否还有 flet.exe 界面进程活着"""
    if os.name != "nt":
        return False
    me = os.getpid()
    procs = _list_processes()
    if any(name == "flet.exe" and pp == me for p, pp, name in procs):
        return True
    return any(name == "flet.exe" for p, pp, name in procs)


def _clean_stale_mei() -> None:
    r"""清掉以前崩溃/强杀留下的 %TEMP%\_MEIxxxx 空壳目录（不影响正在运行的实例）"""
    if os.name != "nt":
        return
    cur = os.environ.get("_MEIPASS") or ""
    base = os.environ.get("TEMP") or os.environ.get("TMP") or ""
    if not base or not os.path.isdir(base):
        return
    now = time.time()
    for name in os.listdir(base):
        if not name.lower().startswith("_mei"):
            continue
        p = os.path.join(base, name)
        if not os.path.isdir(p):
            continue
        if cur and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(cur)):
            continue
        try:
            empty = not os.listdir(p)
            age = now - os.path.getmtime(p)
        except Exception:
            continue
        try:
            if empty:
                # 空壳：1 分钟后就不可能属于某个正在解包的实例
                if age > 60:
                    os.rmdir(p)
            elif age > 86400:
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


def main(page: ft.Page) -> None:
    try:
        _clean_update_leftovers()
    except Exception:
        pass
    # 内部自测用：读取 exe 同目录的 _selftest.json（提权后会丢环境变量，只能用文件传参）
    tcfg = {}
    _cfg_file = os.path.join(app_dir(), "_selftest.json")
    if os.path.exists(_cfg_file):
        try:
            with open(_cfg_file, encoding="utf-8") as f:
                tcfg = json.load(f) or {}
        except Exception:
            tcfg = {}
    if tcfg.get("log"):
        os.environ["MCLINK_LOG_FILE"] = str(tcfg["log"])
    if tcfg.get("autoclose"):
        os.environ["MCLINK_AUTOCLOSE"] = str(tcfg["autoclose"])

    app = MCApp(page)
    # 内部自测用：设 MCLINK_AUTOCLOSE=秒数 会在指定秒数后自动走一遍关闭流程
    sec = os.environ.get("MCLINK_AUTOCLOSE")
    if sec:
        try:
            delay = float(sec)
        except ValueError:
            delay = 8.0

        def _auto():
            time.sleep(delay)
            try:
                app.shutdown()
            except Exception:
                pass

        threading.Thread(target=_auto, daemon=True).start()

    # 内部自测用：selftest=host:7891 / guest:25566 自动填参数并点启动
    spec = os.environ.get("MCLINK_SELFTEST") or str(tcfg.get("selftest") or "")
    if spec:
        def _auto_start():
            time.sleep(3)
            try:
                # 首次运行会先把内置的 openp2p.exe 释放到同目录，等它准备好再启动
                for _ in range(30):
                    if exe_ready():
                        break
                    time.sleep(2)
                mode, _, port = spec.partition(":")
                mode = mode or "host"
                app._set_mode(mode)
                if mode == "guest":
                    app.guest_uid.value = os.environ.get("MCLINK_SELFTEST_UID", "")
                    app.guest_host_port.value = port or "25566"
                    app._on_host_port_change()
                else:
                    app.host_port.value = port or "25565"
                    app._on_host_port_change()
                app.page.update()
                app._start()
            except Exception as ex:
                try:
                    app.add_log("[selftest] {}".format(ex), color=C["red"])
                    app.page.update()
                except Exception:
                    pass

        threading.Thread(target=_auto_start, daemon=True).start()

    # 内部自测用：MCON_UPDATE_AUTO=1 在发现新版本时自动点一次「一键更新」
    if str(os.environ.get("MCON_UPDATE_AUTO") or "") in ("1", "true"):
        def _auto_update():
            time.sleep(3)
            for _ in range(80):
                try:
                    if getattr(app, "_update_state", "") == "available":
                        app._on_update_apply_click()
                        return
                except Exception:
                    pass
                time.sleep(0.5)

        threading.Thread(target=_auto_update, daemon=True).start()

    # 首次启动自动弹一次教程；点过「不再提醒」就不再弹（「教程」按钮仍可手动打开）
    if not app.cfg.get("tutorial_muted") and str(tcfg.get("tutorial") or "") not in ("1", "true"):
        def _first_tutorial():
            time.sleep(5)
            try:
                app._show_tutorial(remind=False)
            except Exception:
                pass

        threading.Thread(target=_first_tutorial, daemon=True).start()

    # 内部自测用：tutorial=1 时自动弹出教程弹窗
    if str(tcfg.get("tutorial") or "") in ("1", "true"):
        def _auto_tutorial():
            time.sleep(3)
            try:
                app._show_tutorial()
            except Exception:
                pass

        threading.Thread(target=_auto_tutorial, daemon=True).start()


if __name__ == "__main__":
    try:
        _clean_stale_mei()
    except Exception:
        pass
    if os.name == "nt" and not is_admin() and "--no-admin" not in sys.argv:
        if relaunch_as_admin():
            sys.exit(0)
    ft.app(main)
