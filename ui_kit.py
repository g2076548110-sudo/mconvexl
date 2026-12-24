# -*- coding: utf-8 -*-
"""
ui_kit.py —— MCON 统一设计系统 V4.3（Design Tokens + 可复用组件 + 浅深色主题）
==========================================================================
界面层唯一视觉规范：配色、字号、间距、圆角、控件与主题状态。
不包含任何业务逻辑，不修改 openp2p / 扫描 / 同步协议。

V4.3 视觉规范：
  浅色：背景 #F3F1ED / 面板 #FCFBF9 / 次级 #ECEAE5 / 文字 #242424 / 次级文字 #777777 / 边框 #DEDBD5
  深色：背景 #17181A / 面板 #212326 / 次级 #292C30 / 文字 #F0F0F0 / 次级文字 #A0A0A0 / 边框 #383B40
  圆角：面板 10 / 卡片 10 / 控件 8 / 小控件 6
  控件状态：正常 / 悬停 / 按下 / 禁用 / 聚焦 / 错误（由 Flet ButtonStyle / 输入框状态实现）
"""

import flet as ft
import theme_styles as TS

FONT_MONO = "Consolas"
FONT_UI = "Microsoft YaHei UI"


# ---------------------------------------------------------------- 颜色令牌（三风格 × 双主题）
class _ThemeColor(str):
    """带语义键的色值：字符串行为不变，便于同色不同角色的控件精确换色"""
    key = ""


class _LockedColor(str):
    """固定展示色（如设置页风格预览）：不参与主题换色"""
    locked = True


def locked_color(hexv) -> str:
    return _LockedColor(str(hexv))


def _keyed_palette(raw: dict) -> dict:
    out = {}
    for k, v in raw.items():
        c = _ThemeColor(v)
        c.key = k
        out[k] = c
    return out


_STYLE_PALETTES = {
    s: {m: _keyed_palette(TS.PALETTES[s][m]) for m in ("light", "dark")}
    for s in TS.STYLE_ORDER
}

_STYLE = "glass"
STYLE_ORDER = TS.STYLE_ORDER
LIGHT = _STYLE_PALETTES[_STYLE]["light"]
DARK = _STYLE_PALETTES[_STYLE]["dark"]
PALETTES = {"light": LIGHT, "dark": DARK}
_THEME = "dark"


def get_style() -> str:
    """当前全局主题风格：glass / minimal / slate"""
    return _STYLE


def normalize_style(style) -> str:
    return TS.normalize_style(style)


def style_label(style=None) -> str:
    s = TS.normalize_style(style if style is not None else _STYLE)
    return TS.STYLE_LABELS.get(s, s)


def style_desc(style=None) -> str:
    s = TS.normalize_style(style if style is not None else _STYLE)
    return TS.STYLE_DESCS.get(s, "")


def style_swatches(style=None) -> list:
    return TS.preview_swatches(style if style is not None else _STYLE)


def style_options() -> list:
    return list(TS.STYLE_ORDER)


def get_theme() -> str:
    """当前全局明暗模式：light / dark"""
    return _THEME


def palette(mode: str = None, style: str = None) -> dict:
    """返回指定风格与明暗模式的色板（返回原字典引用，调用方不要修改）"""
    s = TS.normalize_style(style if style is not None else _STYLE)
    m = str(mode or _THEME).strip().lower()
    pair = _STYLE_PALETTES[s]
    return pair.get(m, pair["dark"])


def set_style(style: str) -> str:
    """切换全局主题风格（只改主题状态；已有控件由 recolor_tree/restyle_tree 原地转换）"""
    global _STYLE, LIGHT, DARK, PALETTES
    s = TS.normalize_style(style)
    _STYLE = s
    pair = _STYLE_PALETTES[s]
    LIGHT, DARK = pair["light"], pair["dark"]
    PALETTES = {"light": LIGHT, "dark": DARK}
    RADIUS.clear()
    RADIUS.update(_radius_for_style(s))
    return _STYLE


def set_theme(mode: str) -> str:
    """切换全局明暗模式（只改主题状态；已有控件的颜色由 recolor_tree 原地转换）"""
    global _THEME
    m = str(mode or "").strip().lower()
    _THEME = m if m in ("light", "dark") else "dark"
    return _THEME


def _P() -> dict:
    return palette(_THEME)


# ---------------------------------------------------------------- 尺寸令牌
class _Radius(int):
    """带语义角色的圆角值，支持风格切换时只更新由 RADIUS 派生的控件"""
    role = ""

    def __new__(cls, value, role=""):
        obj = int.__new__(cls, int(value))
        obj.role = role
        return obj


def _radius_for_style(style: str) -> dict:
    raw = TS.radii(style)
    return {k: _Radius(v, k) for k, v in raw.items()}


RADIUS = _radius_for_style(_STYLE)

FS = {
    "title": 22,
    "sub": 12,
    "section": 14,
    "body": 14,
    "label": 12,
    "aux": 12,
    "tech": 12,
    "log": 12,
    "button": 14,
}

H_INPUT = 32
H_BTN = 32
H_BTN_SM = 28
H_ICON = 30
PAGE_PAD = ft.padding.only(24, 18, 32, 12)
PANEL_PAD = 16
SIDEBAR_W = 212
SECTION_GAP = 10

CS = ft.ControlState


def _states(default=None, hover=None, pressed=None, disabled=None, focused=None):
    d = {}
    if default is not None:
        d[CS.DEFAULT] = default
    if hover is not None:
        d[CS.HOVERED] = hover
    if pressed is not None:
        d[CS.PRESSED] = pressed
    if disabled is not None:
        d[CS.DISABLED] = disabled
    if focused is not None:
        d[CS.FOCUSED] = focused
    return d


def _on_hover_fill():
    """通用悬停反馈：运行时读取当前主题，避免切换主题后悬停色仍是旧值"""
    def _handler(e):
        try:
            c = e.control
            if getattr(c, "data", "") == "active":
                return
            on = str(e.data).strip().lower() in ("true", "1", "yes")
            C = _P()
            setattr(c, "bgcolor", C["hover_fill"] if on else "#00000000")
            c.update()
        except Exception:
            pass
    return _handler


# ---------------------------------------------------------------- 面板 / 结构
def panel(controls, pad=PANEL_PAD, spacing=12, bg="panel", expand=False, width=None):
    """主面板：设计稿 .card —— 玻璃底 + 1px 白色描边 + 18px 圆角 + 柔和大投影"""
    C = _P()
    fill = C["glass_bg"] if bg == "panel" else C[bg]
    return ft.Container(
        content=ft.Column(controls, spacing=spacing,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        bgcolor=fill,
        border=ft.border.all(1, C["glass_border"]),
        border_radius=RADIUS["panel"],
        padding=pad,
        expand=expand,
        width=width,
        shadow=ft.BoxShadow(blur_radius=24, offset=ft.Offset(0, 8),
                            color=C["shadow_md"]),
    )


def sub_panel(controls, pad=12, spacing=8, expand=False, bg="panel2"):
    """次级面板：只用底色区分层次，不套第二层边框"""
    C = _P()
    return ft.Container(
        content=ft.Column(controls, spacing=spacing,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        bgcolor=C[bg],
        border_radius=RADIUS["control"],
        padding=pad,
        expand=expand,
    )


def divider(pad_v=0):
    c = ft.Container(height=1, bgcolor=_P()["divider"])
    if pad_v:
        return ft.Container(content=c, padding=ft.padding.symmetric(pad_v, 0))
    return c


def page_header(title, subtitle, trailing=None):
    """统一页面标题区：左标题 + 副标题，右可选操作"""
    C = _P()
    left = ft.Column(
        [
            ft.Text(title, size=FS["title"], weight=ft.FontWeight.W_600, color=C["text"]),
            ft.Text(subtitle, size=FS["sub"], color=C["text3"]) if subtitle else ft.Container(height=0),
        ],
        spacing=3, tight=True, expand=True,
    )
    parts = [left]
    if trailing is not None:
        if isinstance(trailing, (list, tuple)):
            parts.extend(trailing)
        else:
            parts.append(trailing)
    return ft.Row(parts, spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER)


def section(icon, title, trailing=None, hint=""):
    """面板内分区标题行"""
    C = _P()
    parts = []
    if icon is not None:
        parts.append(ft.Icon(icon, size=15, color=C["text3"]))
    parts.append(ft.Text(title, size=FS["section"], weight=ft.FontWeight.W_600, color=C["text"]))
    if hint:
        parts.append(ft.Text(hint, size=FS["aux"], color=C["text3"]))
    parts.append(ft.Container(expand=True))
    if trailing is not None:
        if isinstance(trailing, (list, tuple)):
            parts.extend(trailing)
        else:
            parts.append(trailing)
    return ft.Row(parts, spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)


card = panel
section_title = lambda icon, title, subtitle="", trailing=None, icon_color=None: section(icon, title, trailing, subtitle)


def info_banner(text, tone="info", icon=None):
    """页面内轻量说明条：info / success / warning / danger，不用夸张卡片"""
    C = _P()
    if tone == "success":
        fg, bg, ic = C["green"], C["green_soft"], icon or ft.Icons.CHECK_CIRCLE_OUTLINE
    elif tone == "warning":
        fg, bg, ic = C["orange"], C["orange_soft"], icon or ft.Icons.INFO_OUTLINE
    elif tone == "danger":
        fg, bg, ic = C["red"], C["red_soft"], icon or ft.Icons.ERROR_OUTLINE
    else:
        fg, bg, ic = C["text2"], C["inner"], icon or ft.Icons.INFO_OUTLINE
    return ft.Container(
        content=ft.Row([
            ft.Icon(ic, size=15, color=fg),
            ft.Text(text, size=12, color=fg, expand=True),
        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
        bgcolor=bg, border_radius=RADIUS["control"],
        padding=ft.padding.symmetric(9, 12),
    )


def empty_state(icon, title, desc=""):
    """空状态：图标 + 标题 + 说明，克制、留白"""
    C = _P()
    parts = [ft.Icon(icon, size=26, color=C["text3"]),
             ft.Text(title, size=13, weight=ft.FontWeight.W_500, color=C["text2"])]
    if desc:
        parts.append(ft.Text(desc, size=11.5, color=C["text3"], text_align=ft.TextAlign.CENTER))
    return ft.Container(
        content=ft.Column(parts, spacing=6, tight=True,
                          horizontal_alignment=ft.CrossAxisAlignment.CENTER),
        padding=ft.padding.symmetric(18, 16), alignment=ft.alignment.center,
    )


# ---------------------------------------------------------------- 按钮
def primary_button(text, icon=None, on_click=None, disabled=False, height=H_BTN, width=None, expand=False):
    C = _P()
    b = ft.FilledButton(text, icon=icon, on_click=on_click, disabled=disabled,
                        height=height, width=width, expand=expand)
    b.style = ft.ButtonStyle(
        bgcolor=_states(C["primary"], C["primary_hover"], C["primary_pressed"],
                        C["control_disabled"]),
        color=_states(C["primary_ink"], C["primary_ink"], C["primary_ink"], C["text3"]),
        icon_color=_states(C["primary_ink"], C["primary_ink"], C["primary_ink"], C["text3"]),
        overlay_color={CS.DEFAULT: "#00000000"},
        elevation={CS.DEFAULT: 0},
        padding={CS.DEFAULT: ft.padding.symmetric(0, 12)},
        shape={CS.DEFAULT: ft.RoundedRectangleBorder(radius=RADIUS["control"])},
        text_style={CS.DEFAULT: ft.TextStyle(size=FS["button"], weight=ft.FontWeight.W_500)},
    )
    return b


def secondary_button(text, icon=None, on_click=None, disabled=False, height=H_BTN, width=None,
                     expand=False, color=None):
    C = _P()
    b = ft.OutlinedButton(text, icon=icon, on_click=on_click, disabled=disabled,
                          height=height, width=width, expand=expand)
    b.style = ft.ButtonStyle(
        bgcolor=_states(C["control"], C["control_hover"], C["control_pressed"],
                        C["control_disabled"]),
        color=_states(color or C["text"], color or C["text"], color or C["text"], C["text3"]),
        icon_color=_states(color or C["text2"], C["accent_text"], C["accent_text"], C["text3"]),
        side=_states(ft.BorderSide(1, C["line_strong"]), ft.BorderSide(1, C["line_strong"]),
                     ft.BorderSide(1, C["line"]), ft.BorderSide(1, C["line"])),
        overlay_color={CS.DEFAULT: "#00000000"},
        padding={CS.DEFAULT: ft.padding.symmetric(0, 12)},
        shape={CS.DEFAULT: ft.RoundedRectangleBorder(radius=RADIUS["control"])},
        text_style={CS.DEFAULT: ft.TextStyle(size=FS["button"], weight=ft.FontWeight.W_500)},
    )
    return b


outline_button = secondary_button


def ghost_button(text, on_click=None, icon=None, color=None, size=13, disabled=False,
                 height=H_BTN_SM, expand=False):
    C = _P()
    b = ft.TextButton(text, icon=icon, on_click=on_click, disabled=disabled, height=height, expand=expand)
    c = color or C["accent_text"]
    b.style = ft.ButtonStyle(
        color=_states(c, c, c, C["text3"]),
        icon_color=_states(c, c, c, C["text3"]),
        bgcolor=_states("#00000000", C["accent_soft"], C["accent_soft"], "#00000000"),
        overlay_color={CS.DEFAULT: "#00000000"},
        padding={CS.DEFAULT: ft.padding.symmetric(0, 10)},
        shape={CS.DEFAULT: ft.RoundedRectangleBorder(radius=RADIUS["small"])},
        text_style={CS.DEFAULT: ft.TextStyle(size=size, weight=ft.FontWeight.W_500)},
        icon_size={CS.DEFAULT: 15},
    )
    return b


text_button = ghost_button


def icon_button(icon, on_click=None, tooltip="", color=None, size=17, disabled=False,
                width=H_ICON, height=H_ICON, bg=None, hover=None):
    C = _P()
    b = ft.IconButton(icon=icon, tooltip=tooltip or None, on_click=on_click, disabled=disabled,
                      icon_size=size, width=width, height=height, padding=ft.padding.all(0))
    c = color or C["text2"]
    b.style = ft.ButtonStyle(
        icon_color=_states(c, C["text"], C["accent_text"], C["text3"], C["text"]),
        bgcolor=_states(bg or "#00000000", hover or C["control_hover"], C["control_hover"],
                        "#00000000"),
        overlay_color={CS.DEFAULT: "#00000000"},
        shape={CS.DEFAULT: ft.RoundedRectangleBorder(radius=RADIUS["small"])},
    )
    return b


# ---------------------------------------------------------------- 输入控件
def _base_textfield(value="", hint=None, width=None, expand=False, read_only=False,
                    on_change=None, text_size=FS["body"], text_color=None, weight=None,
                    mono=False, fill=None, border=None, focus_border=None, height=H_INPUT,
                    content_padding=None, cursor_color=None, kw=None, suffix=None, prefix=None):
    C = _P()
    ts = ft.TextStyle(
        size=text_size,
        color=text_color or C["text"],
        weight=weight or ft.FontWeight.NORMAL,
        font_family=FONT_MONO if mono else None,
    )
    fill = fill or C["control"]
    border = border or fill
    return ft.TextField(
        value=str(value if value is not None else ""),
        hint_text=hint,
        hint_style=ft.TextStyle(size=min(text_size, 13), color=C["text3"]),
        width=width,
        expand=expand,
        read_only=read_only,
        on_change=on_change,
        height=height,
        text_size=text_size,
        text_style=ts,
        border=ft.InputBorder.OUTLINE,
        border_color=border,
        focused_border_color=focus_border or C["primary"],
        border_width=1,
        focused_border_width=1,
        border_radius=RADIUS["control"],
        filled=True,
        fill_color=fill,
        content_padding=content_padding or ft.padding.symmetric(7, 10),
        cursor_color=cursor_color or C["primary"],
        selection_color=C["primary_soft"],
        suffix=suffix,
        prefix=prefix,
        **(kw or {}),
    )


def text_field(value="", hint=None, width=None, expand=False, read_only=False, mono=False,
               size=FS["body"], on_change=None, numeric=False, max_digits=5, disabled=False,
               muted=None, weight=None, text_color=None, height=H_INPUT, on_submit=None,
               suffix=None, prefix=None):
    """标准输入框：正常/聚焦（强调蓝描边）/只读/禁用态；错误态由 error_border_color 提供"""
    C = _P()
    kw = {}
    if numeric:
        kw["keyboard_type"] = ft.KeyboardType.NUMBER
        kw["input_filter"] = ft.InputFilter(
            allow=True, regex_string=r"\d{0,%d}" % max_digits, replacement_string="")
    if disabled:
        kw["disabled"] = True
    if on_submit is not None:
        kw["on_submit"] = on_submit
    if muted is None:
        muted = bool(read_only)
    if disabled:
        return _base_textfield(
            value=value, hint=hint, width=width, expand=expand, read_only=True,
            text_size=size, text_color=C["text3"], weight=weight, mono=mono,
            fill=C["control_disabled"], border=C["line"], focus_border=C["line"],
            height=height, cursor_color=C["text3"], kw=kw, suffix=suffix, prefix=prefix)
    if muted:
        return _base_textfield(
            value=value, hint=hint, width=width, expand=expand, read_only=True,
            text_size=size, text_color=text_color or C["text2"], weight=weight, mono=mono,
            fill=C["panel2"], border=C["panel2"], focus_border=C["panel2"],
            height=height, cursor_color=C["text3"], kw=kw, suffix=suffix, prefix=prefix)
    return _base_textfield(
        value=value, hint=hint, width=width, expand=expand, read_only=read_only,
        on_change=on_change, text_size=size, text_color=text_color, weight=weight, mono=mono,
        fill=C["control"], border=C["line_strong"] if read_only else C["control"],
        focus_border=C["primary_line"] if read_only else C["primary"],
        height=height, cursor_color=C["primary"] if not read_only else C["text3"], kw=kw,
        suffix=suffix, prefix=prefix)


def field(label, value, width=None, hint=None, read_only=False, size=14,
          on_change=None, numeric=False, max_digits=5, expand=False,
          mono=False, disabled=False, text_color=None, weight=None):
    ctl = text_field(value=value, hint=hint, width=width, expand=expand, read_only=read_only,
                     mono=mono, size=size, on_change=on_change, numeric=numeric,
                     max_digits=max_digits, disabled=disabled, text_color=text_color, weight=weight)
    return field_box(label, ctl, expand=expand)


def hero_field(value="", width=None, expand=False, size=18, mono=True, height=40,
               on_change=None, read_only=True, hint=None, suffix=None):
    C = _P()
    return _base_textfield(
        value=value, hint=hint, width=width, expand=expand, read_only=read_only,
        on_change=on_change, text_size=size, text_color=C["accent_text"],
        weight=ft.FontWeight.W_600, mono=mono, fill=C["accent_soft"],
        border=C["accent_line"], focus_border=C["primary"], height=height,
        content_padding=ft.padding.symmetric(8, 11), cursor_color=C["accent_text"],
        suffix=suffix)


def computed_field(value="", width=None, expand=False, size=FS["body"], mono=True, read_only=True):
    return text_field(value=value, width=width, expand=expand, read_only=read_only, muted=True,
                      size=size, mono=mono)


hot_field = lambda label, value, width=None, on_change=None, numeric=True, size=15, expand=False, mono=False, pad_v=12, pad_h=11: (lambda ctl: field_box(label, ctl, expand=expand))(text_field(
    value=value, width=width, expand=expand, on_change=on_change, numeric=numeric, mono=mono, size=size))


def show_field(label, value, size=18, mono=True, pad_v=16, pad_h=12):
    return field_box(label, hero_field(value=value, size=size, mono=mono))


def field_box(label, control, hint=None, expand=False):
    """标签在上 + 控件在下的字段块"""
    C = _P()
    if not label:
        col = ft.Column([control], spacing=0, tight=True,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
        return ft.Container(content=col, expand=True) if expand else col
    head = [ft.Text(label, size=FS["label"], color=C["text2"], weight=ft.FontWeight.W_400)]
    if hint:
        head.append(ft.Container(expand=True))
        head.append(ft.Text(hint, size=11.5, color=C["text3"]))
    col = ft.Column(
        [ft.Row(head, spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER), control],
        spacing=4, tight=True,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
    )
    if expand:
        return ft.Container(content=col, expand=True)
    return col


def checkbox(label, value=False, on_change=None):
    C = _P()
    return ft.Checkbox(
        label=label, value=value, on_change=on_change,
        label_style=ft.TextStyle(size=12.5, color=C["text2"]),
        active_color=C["primary"], check_color=C["primary_ink"],
        fill_color={CS.DEFAULT: C["control"], CS.SELECTED: C["primary"]},
        hover_color=C["hover_fill"], splash_radius=16,
        visual_density=ft.VisualDensity.COMPACT,
        shape=ft.RoundedRectangleBorder(radius=4),
    )


def toggle_switch(label, value=False, on_change=None):
    C = _P()
    return ft.Switch(
        label=label, value=value, on_change=on_change,
        label_style=ft.TextStyle(size=12.5, color=C["text2"]),
        active_color=C["primary_ink"], active_track_color=C["primary"],
        inactive_thumb_color=C["text3"], inactive_track_color=C["control"],
        track_outline_color=C["line_strong"], track_outline_width=1,
        splash_radius=16, overlay_color=C["hover_fill"],
    )


def progress_bar():
    C = _P()
    return ft.ProgressBar(height=4, color=C["primary"], bgcolor=C["control"],
                          border_radius=2, visible=False, value=0)


# ---------------------------------------------------------------- 导航 / 分段
def nav_item(icon, label):
    """侧栏导航项：Container(Row([Icon, Text]))，由 style_nav_item() 切换选中态"""
    C = _P()
    icon_ctl = ft.Icon(icon, size=18, color=C["text3"])
    text_ctl = ft.Text(label, size=14, color=C["text2"], weight=ft.FontWeight.W_500)
    c = ft.Container(
        content=ft.Row([icon_ctl, text_ctl], spacing=9, tight=True,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
        padding=ft.padding.symmetric(0, 10),
        height=38,
        border_radius=RADIUS["control"],
        bgcolor="#00000000",
        ink=True,
    )
    c.on_hover = _on_hover_fill()
    return c


def style_nav_item(item, active: bool) -> None:
    C = _P()
    item.data = "active" if active else ""
    item.bgcolor = C["primary_soft"] if active else "#00000000"
    try:
        item.content.controls[0].color = C["primary"] if active else C["text3"]
        item.content.controls[1].color = C["primary"] if active else C["text2"]
        item.content.controls[1].weight = ft.FontWeight.W_500
    except Exception:
        pass


def make_segment(label, icon=None):
    """分段控件单项（创建房间 / 加入房间、发起来 / 加入等）"""
    C = _P()
    parts = []
    if icon is not None:
        parts.append(ft.Icon(icon, size=14, color=C["text3"]))
    parts.append(ft.Text(label, size=13, color=C["text2"], weight=ft.FontWeight.W_500))
    c = ft.Container(
        content=ft.Row(parts, spacing=6, tight=True,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
        padding=ft.padding.symmetric(0, 14),
        height=32,
        border_radius=RADIUS["small"],
        bgcolor="#00000000",
        ink=True,
    )
    c.on_hover = _on_hover_fill()
    return c


def style_segment(item, active: bool, enabled: bool = True) -> None:
    C = _P()
    item.data = "active" if active else ""
    item.bgcolor = C["primary"] if active else "#00000000"
    try:
        icon = item.content.controls[0] if len(item.content.controls) > 1 else None
        text = item.content.controls[-1]
        if icon is not None:
            icon.color = (C["primary_ink"] if active else C["text3"])
        text.color = C["primary_ink"] if active else C["text2"]
        text.weight = ft.FontWeight.W_500
    except Exception:
        pass
    item.opacity = 1 if enabled else 0.45


def segment_group(items, spacing=2):
    C = _P()
    return ft.Container(
        content=ft.Row(items, spacing=spacing, tight=True,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
        bgcolor=C["glass_bg_strong"],
        border=ft.border.all(1, C["glass_border"]),
        border_radius=RADIUS["control"],
        padding=2,
        shadow=ft.BoxShadow(blur_radius=8, offset=ft.Offset(0, 2),
                            color=C["shadow_sm"]),
    )


# ---------------------------------------------------------------- 标记
def badge(text, color=None, bg=None, icon=None, size=11.5, border=False):
    C = _P()
    row = []
    if icon is not None:
        row.append(ft.Icon(icon, size=12, color=color or C["text2"]))
    row.append(ft.Text(text, size=size, color=color or C["text2"], weight=ft.FontWeight.W_500))
    kw = {}
    if border:
        kw["border"] = ft.border.all(1, C["line_strong"])
    return ft.Container(
        content=ft.Row(row, tight=True, spacing=4,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
        bgcolor=bg or C["inner"],
        border_radius=RADIUS["small"],
        padding=ft.padding.symmetric(3, 8),
        **kw,
    )


def status_dot(color, size=8):
    return ft.Container(width=size, height=size, border_radius=size,
                        bgcolor=color, margin=ft.margin.only(right=2))


def kv_row(label, value_control, label_width=108, spacing=10, align_start=False):
    C = _P()
    lbl = ft.Text(label, size=12, color=C["text2"], width=label_width)
    row = ft.Row([lbl, value_control], spacing=spacing,
                 vertical_alignment=ft.CrossAxisAlignment.START if align_start
                 else ft.CrossAxisAlignment.CENTER)
    return row


def snack(message, bg=None):
    C = _P()
    return ft.SnackBar(
        content=ft.Text(message, size=13, color=C["text"]),
        bgcolor=bg or C["control"],
        shape=ft.RoundedRectangleBorder(radius=RADIUS["control"]),
        duration=2200,
        margin=ft.margin.only(left=24, right=24, bottom=20),
    )


def _scheme(C):
    return ft.ColorScheme(
        primary=C["primary"], on_primary=C["primary_ink"],
        surface=C["bg"], on_surface=C["text"],
        secondary=C["text2"],
    )


def apply_page_theme(page, mode: str = None):
    """统一页面主题：按当前风格与明暗模式设置 Flet 原生主题、窗口背景与系统控件配色"""
    if mode is not None:
        set_theme(mode)
    C = _P()
    try:
        page.theme_mode = ft.ThemeMode.LIGHT if _THEME == "light" else ft.ThemeMode.DARK
        page.theme = ft.Theme(font_family=FONT_UI, color_scheme=_scheme(LIGHT))
        page.dark_theme = ft.Theme(font_family=FONT_UI, color_scheme=_scheme(DARK))
        page.bgcolor = C["bg"]
    except Exception:
        pass


# ---------------------------------------------------------------- 主题原地换色（不重建页面 / 不丢状态）
# 旧 V2 深色值到语义键的兼容映射（升级前已构建的控件也能正确切换到新主题）
_LEGACY_DARK = {
    "#141619": "bg", "#191c20": "sidebar", "#1e2227": "panel",
    "#2a3037": "card_border", "#262b31": "divider", "#30363e": "line_strong",
    "#252a30": "inner", "#2b3037": "control", "#323841": "control_hover",
    "#262a30": "control_pressed", "#23272c": "control_disabled", "#22272d": "hover_fill",
    "#333a44": "seg_active", "#e6e9ef": "text", "#a1a8b3": "text2", "#727b88": "text3",
    "#4c8dff": "primary", "#6ba1ff": "primary_hover", "#3b77e0": "primary_pressed",
    "#1c2942": "primary_soft", "#2e4b7a": "primary_line", "#a8c5ff": "accent_text",
    "#d6a54b": "orange", "#2a2318": "orange_soft", "#e8635b": "red", "#2b1c1c": "red_soft",
    "#49b675": "green", "#16281f": "green_soft", "#0e1013": "log_bg", "#b4bcc7": "log_text",
    "#3b434e": "line_strong",
}

_COLOR_ATTRS = (
    "color", "bgcolor", "border_color", "focused_border_color", "error_border_color",
    "cursor_color", "selection_color", "fill_color", "hover_color", "active_color",
    "active_track_color", "inactive_thumb_color", "inactive_track_color",
    "track_outline_color", "thumb_color", "overlay_color", "surface_tint_color",
    "shadow_color", "check_color", "label_color", "icon_color", "divider_color",
    "stop_indicator_color", "barrier_color",
)
_STYLE_ATTRS = ("style", "text_style", "label_style", "hint_style", "error_style",
                "helper_style", "counter_style", "prefix_style", "suffix_style")


def _theme_mapping(old_palette: dict, new_palette: dict) -> dict:
    m = {}
    for k, v in (old_palette or {}).items():
        nv = (new_palette or {}).get(k)
        if isinstance(v, str) and isinstance(nv, str):
            m[v.lower()] = nv
    for oldhex, key in _LEGACY_DARK.items():
        if oldhex not in m and key in (new_palette or {}):
            m[oldhex] = new_palette[key]
    return m


def _map_color_value(v, mapping: dict, new_palette: dict = None):
    if isinstance(v, str):
        if getattr(v, "locked", False):
            return v
        # 色板生成的色值携带语义键：同色不同角色（如极简白浅色的文字/主色）也能精准换色
        key = getattr(v, "key", None)
        if key and new_palette is not None and key in new_palette:
            return new_palette[key]
        mapped = mapping.get(v.strip().lower())
        return mapped if mapped is not None else v
    if isinstance(v, dict):
        for k in list(v.keys()):
            v[k] = _map_color_value(v[k], mapping, new_palette)
        return v
    if isinstance(v, (list, tuple)):
        return type(v)(_map_color_value(x, mapping, new_palette) for x in v)
    tn = type(v).__name__
    if tn in ("BorderSide", "TextStyle", "BoxShadow"):
        try:
            if getattr(v, "color", None):
                v.color = _map_color_value(v.color, mapping, new_palette)
        except Exception:
            pass
        return v
    if tn == "Border":
        for side_name in ("top", "bottom", "left", "right"):
            side = getattr(v, side_name, None)
            if side is not None:
                _map_color_value(side, mapping, new_palette)
        return v
    if tn == "ButtonStyle":
        for k in ("color", "bgcolor", "icon_color", "overlay_color", "shadow_color",
                  "surface_tint_color", "side", "text_style"):
            try:
                val = getattr(v, k, None)
                if val is not None:
                    setattr(v, k, _map_color_value(val, mapping, new_palette))
            except Exception:
                pass
        return v
    return v


def recolor_tree(roots, old_palette: dict, new_palette: dict) -> int:
    """遍历已有控件树并原地替换色板中的颜色，保留全部控件实例与状态。
    返回改色的控件数量（仅用于测试/诊断）。"""
    mapping = _theme_mapping(old_palette, new_palette)
    seen = set()
    changed = 0

    def walk(obj, depth=0):
        nonlocal changed
        if obj is None or depth > 80:
            return
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        if isinstance(obj, (list, tuple, set)):
            for x in obj:
                if isinstance(x, (str, int, float, bool, type(None))):
                    continue
                walk(x, depth + 1)
            return
        if isinstance(obj, dict):
            for x in obj.values():
                if isinstance(x, (str, int, float, bool, type(None))):
                    continue
                walk(x, depth + 1)
            return
        # Flet 控件（包括 Dialog / SnackBar 等不继承 Container 的控件）
        is_ctrl = hasattr(obj, "_Control__attrs") or type(obj).__module__.startswith("flet.")
        if not is_ctrl:
            return
        if getattr(obj, "data", None) == "keep-colors":
            return
        touched = False
        for attr in _COLOR_ATTRS:
            try:
                val = getattr(obj, attr, None)
            except Exception:
                continue
            if val is None:
                continue
            new_val = _map_color_value(val, mapping, new_palette)
            if new_val is not val or new_val != val:
                try:
                    setattr(obj, attr, new_val)
                    touched = True
                except Exception:
                    pass
        for attr in _STYLE_ATTRS:
            try:
                val = getattr(obj, attr, None)
            except Exception:
                continue
            if val is None:
                continue
            new_val = _map_color_value(val, mapping, new_palette)
            if new_val is not None:
                try:
                    setattr(obj, attr, new_val)
                    touched = True
                except Exception:
                    pass
        if touched:
            changed += 1
        # 遍历子控件：Flet 把属性存在私有/公有字段中，直接扫描对象字典值
        try:
            vals = list(vars(obj).values())
        except Exception:
            vals = []
        for val in vals:
            if isinstance(val, (str, int, float, bool, bytes, type(None))):
                continue
            if isinstance(val, (list, tuple, dict)):
                walk(val, depth + 1)
            elif hasattr(val, "_Control__attrs") or type(val).__module__.startswith("flet."):
                walk(val, depth + 1)

    for r in (roots if isinstance(roots, (list, tuple, set)) else [roots]):
        walk(r)
    return changed


# ---------------------------------------------------------------- 主题风格原地换圆角（不重建页面）
def _map_radius_value(v, new_radii: dict):
    role = getattr(v, "role", None)
    if role and role in new_radii:
        nv = _Radius(new_radii[role], role)
        return nv if int(v) != int(nv) else v
    tn = type(v).__name__
    if tn == "RoundedRectangleBorder":
        r = getattr(v, "radius", None)
        if r is not None:
            nr = _map_radius_value(r, new_radii)
            if nr is not r:
                try:
                    v.radius = nr
                except Exception:
                    pass
        return v
    if isinstance(v, dict):
        for k in list(v.keys()):
            v[k] = _map_radius_value(v[k], new_radii)
        return v
    if isinstance(v, (list, tuple)):
        return type(v)(_map_radius_value(x, new_radii) for x in v)
    return v


def restyle_tree(roots, style: str) -> int:
    """遍历已有控件树并原地更新由 RADIUS 派生的圆角，保留全部控件实例与状态。
    固定像素绘制的圆点/图标等不使用 RADIUS 的控件保持不变。"""
    targets = TS.radii(style)
    seen = set()
    changed = 0

    def walk(obj, depth=0):
        nonlocal changed
        if obj is None or depth > 80:
            return
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        if isinstance(obj, (list, tuple, set)):
            for x in obj:
                if isinstance(x, (str, int, float, bool, type(None))):
                    continue
                walk(x, depth + 1)
            return
        if isinstance(obj, dict):
            for x in obj.values():
                if isinstance(x, (str, int, float, bool, type(None))):
                    continue
                walk(x, depth + 1)
            return
        is_ctrl = hasattr(obj, "_Control__attrs") or type(obj).__module__.startswith("flet.")
        if not is_ctrl:
            return
        touched = False
        try:
            cur = getattr(obj, "border_radius", None)
            if cur is not None:
                new_cur = _map_radius_value(cur, targets)
                if new_cur is not cur:
                    obj.border_radius = new_cur
                    touched = True
        except Exception:
            pass
        try:
            cur = getattr(obj, "shape", None)
            if cur is not None:
                new_cur = _map_radius_value(cur, targets)
                if new_cur is not cur:
                    obj.shape = new_cur
                    touched = True
        except Exception:
            pass
        try:
            st = getattr(obj, "style", None)
            if type(st).__name__ == "ButtonStyle":
                shp = getattr(st, "shape", None)
                if shp is not None:
                    new_shp = _map_radius_value(shp, targets)
                    if new_shp is not shp:
                        st.shape = new_shp
                    obj.style = st
                    touched = True
        except Exception:
            pass
        if touched:
            changed += 1
        try:
            vals = list(vars(obj).values())
        except Exception:
            vals = []
        for val in vals:
            if isinstance(val, (str, int, float, bool, bytes, type(None))):
                continue
            if isinstance(val, (list, tuple, dict)):
                walk(val, depth + 1)
            elif hasattr(val, "_Control__attrs") or type(val).__module__.startswith("flet."):
                walk(val, depth + 1)

    for r in (roots if isinstance(roots, (list, tuple, set)) else [roots]):
        walk(r)
    return changed
