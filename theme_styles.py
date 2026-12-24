# -*- coding: utf-8 -*-
"""
theme_styles.py —— MCON 正式版主题风格定义（独立展示层模块）
================================================================
只提供三套主题风格 × 浅色/深色 的颜色令牌、圆角令牌与设置页预览色，
不包含任何业务逻辑，也不读写配置。

风格：glass（玻璃质感）/ minimal（极简白）/ slate（青石 Slate）
"""

STYLE_ORDER = ("glass", "minimal", "slate")

STYLE_LABELS = {
    "glass": "玻璃质感",
    "minimal": "极简白",
    "slate": "青石 Slate",
}

STYLE_DESCS = {
    "glass": "柔光底、浮层毛玻璃",
    "minimal": "大留白、细线，黑白加一点蓝",
    "slate": "冷静蓝灰，信息密、小圆角",
}

# 设置页风格卡片的固定预览色：背景 / 面板 / 主色 / 点缀 / 分隔线
# 采用完整 #RRGGBB，且不随当前主题切换。
STYLE_PREVIEWS = {
    "glass": ["#EAF0F6", "#F7F9FC", "#CC4520", "#2B6CB0", "#D5DEE8"],
    "minimal": ["#FAFAF9", "#FFFFFF", "#18181B", "#2563EB", "#E4E4E7"],
    "slate": ["#F3F5F8", "#FFFFFF", "#2D5E91", "#B4572A", "#DCE1E8"],
}

# 与 ui_kit.RADIUS 的四个语义槽一一对应：主面板 / 卡片 / 常规控件 / 小控件
STYLE_RADII = {
    "glass": {"panel": 18, "card": 18, "control": 12, "small": 9},
    "minimal": {"panel": 10, "card": 10, "control": 8, "small": 6},
    "slate": {"panel": 8, "card": 8, "control": 6, "small": 4},
}


def normalize_style(style) -> str:
    s = str(style or "").strip().lower()
    return s if s in STYLE_ORDER else "glass"


def _make(
    bg, sidebar, surface, surface2, text, muted, text3, line, line_strong,
    primary, primary_hover, primary_pressed, primary_soft, primary_line,
    primary_ink, accent_text,
    orange, orange_soft, red, red_soft, green, green_soft,
    control, control_hover, control_pressed, control_disabled,
    hover_fill, gray_soft, log_bg, log_text,
) -> dict:
    """按 ui_kit 既有语义键组装色板；同组共享值在六套色板中保持一致"""
    return {
        "bg": bg,
        "sidebar": sidebar,
        "card": surface,
        "panel": surface,
        "card_border": line,
        "divider": line,
        "line": line,
        "line_strong": line_strong,
        "inner": surface2,
        "panel2": surface2,
        "control": control,
        "control_hover": control_hover,
        "control_pressed": control_pressed,
        "control_disabled": control_disabled,
        "hover_fill": hover_fill,
        "seg_active": primary_soft,
        "text": text,
        "text2": muted,
        "text3": text3,
        "primary": primary,
        "primary_hover": primary_hover,
        "primary_pressed": primary_pressed,
        "primary_soft": primary_soft,
        "primary_line": primary_line,
        "primary_ink": primary_ink,
        "accent_text": accent_text,
        "orange": orange,
        "orange_soft": orange_soft,
        "red": red,
        "red_soft": red_soft,
        "green": green,
        "green_soft": green_soft,
        "gray_soft": gray_soft,
        "log_bg": log_bg,
        "log_text": log_text,
    }


GLASS_LIGHT = _make(
    bg="#EAF0F6", sidebar="#F3F7FB", surface="#F7F9FC", surface2="#DFE8F1",
    text="#10151C", muted="#4F5B69", text3="#6F7B89",
    line="#D5DEE8", line_strong="#AAB9C9",
    primary="#CC4520", primary_hover="#B73A18", primary_pressed="#9E3013",
    primary_soft="#FBE9E2", primary_line="#E3A18B", primary_ink="#FEFEFE",
    accent_text="#2B6CB0",
    orange="#8D5D00", orange_soft="#FBEFD2",
    red="#BE3A32", red_soft="#FBE6E3",
    green="#1B7A4B", green_soft="#E1F3E9",
    control="#FFFFFF", control_hover="#EEF3F9", control_pressed="#DCE5EF",
    control_disabled="#E8EEF5", hover_fill="#DDE7F1", gray_soft="#E6EDF5",
    log_bg="#E9EFF6", log_text="#3B4654",
)

GLASS_DARK = _make(
    bg="#10151C", sidebar="#171E27", surface="#1A222C", surface2="#232D3A",
    text="#F3F6FA", muted="#A8B5C5", text3="#7F8EA1",
    line="#2F3A48", line_strong="#516177",
    primary="#F08A66", primary_hover="#FFA587", primary_pressed="#D97450",
    primary_soft="#3B241D", primary_line="#7A5448", primary_ink="#24110A",
    accent_text="#78B0F2",
    orange="#E8BC5C", orange_soft="#382C17",
    red="#F2837A", red_soft="#3B1F1E",
    green="#5CC795", green_soft="#163326",
    control="#2A333F", control_hover="#344050", control_pressed="#1F2732",
    control_disabled="#252D38", hover_fill="#2B3542", gray_soft="#26303C",
    log_bg="#0C1118", log_text="#C4CFDD",
)

MINIMAL_LIGHT = _make(
    bg="#FAFAF9", sidebar="#F7F7F8", surface="#FFFFFF", surface2="#F4F4F5",
    text="#18181B", muted="#6B6B73", text3="#85858D",
    line="#E4E4E7", line_strong="#D4D4D8",
    primary="#18181B", primary_hover="#27272A", primary_pressed="#09090B",
    primary_soft="#F0F0F2", primary_line="#A1A1AA", primary_ink="#FEFEFE",
    accent_text="#2563EB",
    orange="#A16207", orange_soft="#FEF3C7",
    red="#DC2626", red_soft="#FEE2E2",
    green="#15803D", green_soft="#DCFCE7",
    control="#FCFCFD", control_hover="#F6F6F7", control_pressed="#EAEAEC",
    control_disabled="#EFEFF1", hover_fill="#EDEDF0", gray_soft="#E8E8EB",
    log_bg="#F5F5F6", log_text="#3F3F46",
)

MINIMAL_DARK = _make(
    bg="#111113", sidebar="#151517", surface="#18181A", surface2="#232326",
    text="#F4F4F5", muted="#A1A1AA", text3="#7E7E89",
    line="#2E2E32", line_strong="#52525B",
    primary="#FAFAFA", primary_hover="#FFFFFF", primary_pressed="#E4E4E7",
    primary_soft="#27272A", primary_line="#71717A", primary_ink="#18181B",
    accent_text="#60A5FA",
    orange="#FACC15", orange_soft="#3B3212",
    red="#F87171", red_soft="#3B1C1C",
    green="#4ADE80", green_soft="#14311F",
    control="#1F1F22", control_hover="#2A2A2E", control_pressed="#19191C",
    control_disabled="#1B1B1E", hover_fill="#212124", gray_soft="#2C2C30",
    log_bg="#0C0C0E", log_text="#C4C4CC",
)

SLATE_LIGHT = _make(
    bg="#F3F5F8", sidebar="#F0F2F6", surface="#FFFFFF", surface2="#ECEFF3",
    text="#17202B", muted="#536073", text3="#78828F",
    line="#DCE1E8", line_strong="#A9B3C0",
    primary="#2D5E91", primary_hover="#244D78", primary_pressed="#1C3D61",
    primary_soft="#E5EDF6", primary_line="#8FA9C4", primary_ink="#FEFEFE",
    accent_text="#2A5886",
    orange="#8F6000", orange_soft="#FBF0D6",
    red="#BF3B30", red_soft="#FBE8E5",
    green="#1C7A4D", green_soft="#E2F2E9",
    control="#FCFCFD", control_hover="#F4F6F9", control_pressed="#E7EBF0",
    control_disabled="#EDF0F4", hover_fill="#E1E6ED", gray_soft="#E7EAEF",
    log_bg="#E9EDF2", log_text="#3E4A5A",
)

SLATE_DARK = _make(
    bg="#0F141B", sidebar="#141B24", surface="#161D26", surface2="#1D2631",
    text="#E6EBF1", muted="#97A3B3", text3="#6F7D8E",
    line="#2A3542", line_strong="#45525F",
    primary="#7AAEE3", primary_hover="#97C1EB", primary_pressed="#5E94CB",
    primary_soft="#1C3048", primary_line="#5A7A9E", primary_ink="#0F141B",
    accent_text="#75A9DF",
    orange="#E39466", orange_soft="#3A2419",
    red="#F2837A", red_soft="#3A1B19",
    green="#5CC795", green_soft="#15301F",
    control="#202B38", control_hover="#293646", control_pressed="#18222D",
    control_disabled="#1B2531", hover_fill="#24303E", gray_soft="#2C3948",
    log_bg="#0B1016", log_text="#B7C3D0",
)

PALETTES = {
    "glass": {"light": GLASS_LIGHT, "dark": GLASS_DARK},
    "minimal": {"light": MINIMAL_LIGHT, "dark": MINIMAL_DARK},
    "slate": {"light": SLATE_LIGHT, "dark": SLATE_DARK},
}


def palette(style: str = "glass", mode: str = "dark") -> dict:
    s = normalize_style(style)
    m = str(mode or "").strip().lower()
    return PALETTES[s].get(m, PALETTES[s]["dark"])


def preview_swatches(style: str = "glass") -> list:
    return list(STYLE_PREVIEWS.get(normalize_style(style), STYLE_PREVIEWS["glass"]))


def radii(style: str = "glass") -> dict:
    return dict(STYLE_RADII.get(normalize_style(style), STYLE_RADII["glass"]))