# -*- coding: utf-8 -*-
"""
win_titlebar.py —— 让 Windows 原生标题栏与深色界面协调
=====================================================
只做一件事：对 MCON 自己的顶层窗口调用系统 DWM API
  * DwmSetWindowAttribute(DWMWA_USE_IMMERSIVE_DARK_MODE)  深色标题栏
  * DwmSetWindowAttribute(DWMWA_CAPTION_COLOR / TEXT_COLOR / BORDER_COLOR)  Win11 自定义标题栏配色
不创建假标题栏、不遮挡原生标题栏、不改变窗口的最小化 / 最大化 / 拖动 / 缩放行为。
在 Windows 10（不支持配色属性）上仅启用深色模式位；在更老或不支持的系统上静默跳过。
"""

import ctypes
import os
import threading
import time

CAPTION_HEX = "1C1E21"   # 与深色侧边栏同色
TEXT_HEX = "F0F0F0"      # 主要文字色
BORDER_HEX = "383B40"    # 细边框色
LIGHT_CAPTION_HEX = "ECEAE5"
LIGHT_TEXT_HEX = "242424"
LIGHT_BORDER_HEX = "DEDBD5"

_WIN = os.name == "nt"


def _colorref(hex_rgb: str) -> int:
    """#RRGGBB -> COLORREF (0x00BBGGRR)"""
    s = hex_rgb.lstrip("#")
    r = int(s[0:2], 16)
    g = int(s[2:4], 16)
    b = int(s[4:6], 16)
    return r | (g << 8) | (b << 16)


# ---------------------------------------------------------------- Win32 绑定
if _WIN:
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _dwmapi = ctypes.windll.dwmapi

    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.RedrawWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    _user32.RedrawWindow.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                     wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                              ctypes.c_void_p, wintypes.DWORD]
    _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long


def list_windows(include_hidden=False):
    """返回顶层窗口 [(hwnd, title)]（仅 Windows）。
    include_hidden=True 时包含尚未显示的窗口 —— Flutter 窗口创建后、
    首次显示前就能拿到句柄，从而在窗口出现前先把标题栏设为深色，
    避免启动瞬间的白色标题栏闪烁。"""
    if not _WIN:
        return []
    out = []

    def _cb(hwnd, _lparam):
        try:
            if include_hidden or _user32.IsWindowVisible(hwnd):
                n = _user32.GetWindowTextLengthW(hwnd)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    _user32.GetWindowTextW(hwnd, buf, n + 1)
                    out.append((hwnd, buf.value))
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_EnumProc(_cb), 0)
    except Exception:
        pass
    return out


def _process_name(hwnd) -> str:
    if not _WIN:
        return ""
    try:
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            _kernel32.CloseHandle(h)
    except Exception:
        pass
    return ""


def find_window(title_part, exe_names=None, timeout=12.0, poll=0.02, include_hidden=True):
    """按标题片段 + 进程名查找 MCON 自己的顶层窗口句柄；超时返回 None。
    默认包含尚未显示的窗口（poll 20ms），以便在窗口首次显示前应用深色标题栏。"""
    if not _WIN:
        return None
    names = set(n.lower() for n in (exe_names or ("flet.exe", "main.exe", "mcon.exe", "python.exe")))
    deadline = time.time() + max(0.1, timeout)
    hint = (title_part or "").lower()
    while True:
        for hwnd, title in list_windows(include_hidden=include_hidden):
            if hint and hint not in title.lower():
                continue
            if _process_name(hwnd) in names:
                return hwnd
        if time.time() >= deadline:
            return None
        time.sleep(poll)


def apply_titlebar(hwnd, dark=True, caption_hex=None, text_hex=None, border_hex=None) -> bool:
    """按浅色 / 深色主题设置 Windows 原生标题栏配色；返回是否至少有一项系统调用成功"""
    if not _WIN or not hwnd:
        return False
    if caption_hex is None:
        caption_hex = CAPTION_HEX if dark else LIGHT_CAPTION_HEX
    if text_hex is None:
        text_hex = TEXT_HEX if dark else LIGHT_TEXT_HEX
    if border_hex is None:
        border_hex = BORDER_HEX if dark else LIGHT_BORDER_HEX
    ok = False
    try:
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE：20=Win10 2004+ / Win11，19=更早的 20H1 预览
            try:
                if _dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                    ok = True
                    break
            except Exception:
                continue
    except Exception:
        pass
    # Win11 专属：标题栏底色 / 标题文字 / 边框（Win10 返回失败，忽略即可）
    for attr, hexv in ((35, caption_hex), (36, text_hex), (34, border_hex)):
        try:
            v = ctypes.c_uint(_colorref(hexv))
            if _dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v)) == 0:
                ok = True
        except Exception:
            pass
    if ok:
        try:
            # 让系统重绘非客户区，不改变位置 / 大小 / 激活状态
            _user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
        except Exception:
            pass
        _repaint_titlebar(hwnd)
    return ok


def apply_dark_titlebar(hwnd, caption_hex=CAPTION_HEX, text_hex=TEXT_HEX, border_hex=BORDER_HEX) -> bool:
    """兼容旧调用：对 hwnd 应用深色标题栏"""
    return apply_titlebar(hwnd, True, caption_hex, text_hex, border_hex)


_RDW_INVALIDATE = 0x0001
_RDW_UPDATENOW = 0x0100
_RDW_ALLCHILDREN = 0x0080
_RDW_FRAME = 0x0400


def _repaint_titlebar(hwnd):
    """DwmSetWindowAttribute 后让原生标题栏立即按新属性重画（仅 Windows 10 需要）。

    Windows 10 上 DWM 只有在窗口几何真正变化时才会按新的深色属性重画标题栏，
    普通“强制重绘”（SetWindowPos FRAMECHANGED / RedrawWindow / WM_NCACTIVATE /
    SetWindowTheme / WM_THEMECHANGED 等）都试过无效。旧实现用 1px 宽度的「呼吸」
    尺寸调整再恢复，并且中间 sleep 40ms —— 窗口真的以窄 1px 的状态存在了一帧
    以上，DWM 会按新尺寸重新计算窗口边框与阴影，肉眼就是窗口边缘和阴影闪一下。

    这里保留唯一有效的触发方式（宽度 -1px 再立刻恢复），但去掉 sleep：两次
    SetWindowPos 紧接着发出，中间不会经过消息循环的渲染帧，几何从来没有以
    中间状态呈现过，也就没有可见的抖动 / 阴影闪烁。位置 / 状态 / 最大化最小化
    同样不变。"""
    if not _WIN or not hwnd:
        return
    try:
        if not _user32.IsWindowVisible(hwnd):
            return      # 窗口还没显示：显示时系统会直接按已设置的属性绘制，无需重绘
        if _user32.IsIconic(hwnd) or _user32.IsZoomed(hwnd):
            return
        rc = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if w < 120 or h < 120:
            return
        flags = 0x0002 | 0x0004 | 0x0010  # NOMOVE | NOZORDER | NOACTIVATE
        _user32.SetWindowPos(hwnd, None, 0, 0, w - 1, h, flags | 0x0008)  # + SWP_NOREDRAW：过渡态不重绘
        _user32.SetWindowPos(hwnd, None, 0, 0, w, h, flags)
    except Exception:
        pass


def apply_dark_titlebar_async(title_part, exe_names=None, timeout=12.0,
                              caption_hex=CAPTION_HEX, text_hex=TEXT_HEX,
                              border_hex=BORDER_HEX) -> threading.Thread:
    """后台线程等待窗口出现后应用深色标题栏（不阻塞 UI 启动）"""
    def _run():
        try:
            hwnd = find_window(title_part, exe_names=exe_names, timeout=timeout)
            if hwnd:
                apply_titlebar(hwnd, True, caption_hex, text_hex, border_hex)
        except Exception:
            pass

    t = threading.Thread(target=_run, name="mcon-titlebar", daemon=True)
    t.start()
    return t


def update_titlebar_async(title_part, dark=True, exe_names=None, timeout=3.0,
                          caption_hex=None, text_hex=None, border_hex=None) -> threading.Thread:
    """运行时主题切换：后台查找已有窗口并立即更新原生标题栏配色"""
    def _run():
        try:
            hwnd = find_window(title_part, exe_names=exe_names, timeout=timeout)
            if hwnd:
                apply_titlebar(hwnd, bool(dark), caption_hex, text_hex, border_hex)
        except Exception:
            pass

    t = threading.Thread(target=_run, name="mcon-titlebar-theme", daemon=True)
    t.start()
    return t
