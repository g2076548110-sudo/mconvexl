# -*- coding: utf-8 -*-
"""
MCON · Mod 对齐「双方 Mod 清单」展示层（只读展示，不参与任何比对计算）
=====================================================================
输入：双方清单 manifest（Scanner 生成）+ compare() 的结果
输出：
  * build_mod_rows() / filter_counts()：把「启用集合 + compare 各维度结果」整理成
    每个 Mod 一行的视图数据（纯函数，方便单测；不修改任何输入数据）
  * ModListPanel：Flet 组件 —— 筛选条 + 表格（Mod 名称 | 版本·来源 | 本机状态 |
    好友状态 | 比对结果）+ 点击某一行弹出该 Mod 的详情
"""

import re

import flet as ft

import ui_kit as UIK

# ------------------------------------------------------------------ 常量

SRC_LABELS = {
    "workshop": "创意工坊",
    "mods": "本地 Mods",
    "data": "游戏内置",
    "missing": "未找到目录",
}

# 问题类型 → (显示名称, 语义色键, 图标)
ISSUE_META = {
    "onlyA": ("本机独有", "orange", ft.Icons.ARROW_UPWARD),
    "onlyB": ("好友独有", "orange", ft.Icons.ARROW_DOWNWARD),
    "content": ("内容不同", "red", ft.Icons.ERROR_OUTLINE),
    "src": ("来源不同", "red", ft.Icons.ERROR_OUTLINE),
    "ver": ("版本不同", "red", ft.Icons.ERROR_OUTLINE),
    "dep": ("依赖问题", "red", ft.Icons.ERROR_OUTLINE),
    "order": ("顺序不同", "orange", ft.Icons.PRIORITY_HIGH),
    "struct": ("结构提示", "orange", ft.Icons.INFO_OUTLINE),
    "ok": ("一致", "green", ft.Icons.CHECK),
}
PRIMARY_ORDER = ["onlyA", "onlyB", "content", "src", "ver", "dep", "order", "struct"]
FILTERS = [
    ("all", "全部"), ("ok", "一致"), ("diff", "有差异"),
    ("onlyA", "本机独有"), ("onlyB", "好友独有"), ("ver", "版本不同"),
    ("content", "内容不同"), ("order", "顺序不同"), ("dep", "依赖问题"),
]

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(s) -> str:
    """去掉 RichText 标签与多余空白（只用于界面显示，不改动清单数据）"""
    s = _TAG_RE.sub("", str(s or ""))
    return _WS_RE.sub(" ", s).strip()


def display_name(rec, pkg: str) -> str:
    """Mod 显示名称：优先 About.xml 的 name，拿不到时回退 PackageId"""
    if isinstance(rec, dict) and not rec.get("missingDir") and not rec.get("missingAbout"):
        nm = clean_text(rec.get("name"))
        if nm:
            return nm
    return pkg or "（未知 PackageId）"


def src_label(src) -> str:
    return SRC_LABELS.get(src or "", src or "—")


def fmt_bytes(n) -> str:
    try:
        n = float(n or 0)
    except Exception:
        return "—"
    if n >= 1048576:
        return "{:.1f} MB".format(n / 1048576)
    if n >= 1024:
        return "{:.1f} KB".format(n / 1024)
    return "{:.0f} B".format(n)


def _recs_by_pkg(man) -> dict:
    out = {}
    for rec in ((man or {}).get("mods") or {}).values():
        out.setdefault(str(rec.get("pkg") or "").lower(), []).append(rec)
    return out


def _src_summary(recs) -> str:
    if not recs:
        return "—"
    if all(r.get("missingDir") for r in recs):
        return "—"
    seen = []
    for r in recs:
        lb = src_label(r.get("src"))
        if lb not in seen:
            seen.append(lb)
    return "+".join(seen)


def _ver_summary(recs) -> str:
    if not recs:
        return ""
    vs = []
    for r in recs:
        v = str(r.get("ver") or "").strip()
        if v and v not in vs:
            vs.append(v)
    return " / ".join(vs)


def _side_state(recs):
    """返回 (kind, 文本)：kind ∈ ok / warn / absent"""
    if not recs:
        return ("absent", "未安装")
    real = [r for r in recs if not r.get("missingDir")]
    if not real:
        return ("warn", "缺目录")
    if all(r.get("missingAbout") for r in real):
        return ("warn", "缺 About")
    return ("ok", "已启用")


def build_mod_rows(man_a, man_b, res) -> list:
    """把（本机清单 A、对方清单 B、compare 结果）整理为逐 Mod 的展示行。
    行顺序：先按本机加载顺序，再追加只在好友清单里的 Mod（按好友顺序）。"""
    res = res or {}
    ra_map, rb_map = _recs_by_pkg(man_a), _recs_by_pkg(man_b)
    order_a = [str(x).lower() for x in ((man_a or {}).get("activeOrder") or [])]
    order_b = [str(x).lower() for x in ((man_b or {}).get("activeOrder") or [])]
    pos_a = {p: i + 1 for i, p in enumerate(order_a)}
    pos_b = {p: i + 1 for i, p in enumerate(order_b)}

    pkgs, seen = [], set()
    for p in order_a + order_b:
        if p not in seen:
            seen.add(p)
            pkgs.append(p)

    def _by_pkg(key):
        out = {}
        for x in res.get(key) or []:
            out[str(x.get("pkg") or "").lower()] = x
        return out

    only_a = _by_pkg("onlyA")
    only_b = _by_pkg("onlyB")
    ver_map = _by_pkg("verDiff")
    content_map = _by_pkg("contentDiff")
    src_map = _by_pkg("srcDiff")
    order = res.get("order") or {}
    moved_map = {str(x.get("pkg") or "").lower(): x for x in (order.get("moved") or [])}
    inv_map = {}
    for x in (order.get("inversions") or []):
        inv_map.setdefault(str(x.get("pkg") or "").lower(), []).append(x)
    struct_map = {}
    for x in res.get("struct") or []:
        pk = str(x.get("pkg") or "").lower()
        if pk:
            struct_map.setdefault(pk, []).append(x)

    rows = []
    for pkg in pkgs:
        recs_a = ra_map.get(pkg) or []
        recs_b = rb_map.get(pkg) or []
        rec_a = recs_a[0] if recs_a else None
        rec_b = recs_b[0] if recs_b else None
        issues, details = [], {}
        if pkg in only_a:
            issues.append("onlyA")
            details["onlyA"] = only_a[pkg]
        if pkg in only_b:
            issues.append("onlyB")
            details["onlyB"] = only_b[pkg]
        if pkg in ver_map:
            issues.append("ver")
            details["ver"] = ver_map[pkg]
        if pkg in content_map:
            issues.append("content")
            details["content"] = content_map[pkg]
        if pkg in src_map:
            issues.append("src")
            details["src"] = src_map[pkg]
        if pkg in moved_map:
            issues.append("order")
            details["order"] = moved_map[pkg]
        if pkg in inv_map:
            issues.append("dep")
            details["dep"] = inv_map[pkg]
        if pkg in struct_map:
            issues.append("struct")
            details["struct"] = struct_map[pkg]
        primary = next((k for k in PRIMARY_ORDER if k in issues), "ok")
        name = display_name(rec_a or rec_b, pkg)
        state_a = _side_state(recs_a)
        state_b = _side_state(recs_b)
        rows.append({
            "pkg": pkg,
            "name": name,
            "ver_a": _ver_summary(recs_a),
            "ver_b": _ver_summary(recs_b),
            "src_a": _src_summary(recs_a),
            "src_b": _src_summary(recs_b),
            "state_a": state_a[0],
            "state_a_text": state_a[1],
            "state_b": state_b[0],
            "state_b_text": state_b[1],
            "idx_a": pos_a.get(pkg),
            "idx_b": pos_b.get(pkg),
            "rec_a": rec_a,
            "rec_b": rec_b,
            "recs_a": recs_a,
            "recs_b": recs_b,
            "issues": issues,
            "primary": primary,
            "details": details,
        })
    return rows


def filter_counts(rows) -> dict:
    c = {k: 0 for k, _ in FILTERS}
    c["diff"] = 0
    c["all"] = len(rows or [])
    for r in (rows or []):
        if r.get("issues"):
            c["diff"] += 1
        else:
            c["ok"] += 1
        for k in r.get("issues") or []:
            if k in c:
                c[k] += 1
    return c


def row_matches(row, key: str) -> bool:
    if key == "all":
        return True
    if key == "ok":
        return not row.get("issues")
    if key == "diff":
        return bool(row.get("issues"))
    return key in (row.get("issues") or [])


# ================================================================== Flet 组件


class ModListPanel:
    """双方 Mod 清单：筛选 + 表格 + 单 Mod 详情弹窗（纯展示）"""

    COL_VER_W = 136
    COL_STATE_W = 96
    COL_RESULT_W = 118

    def __init__(self, page, colors=None, on_toast=None, show_paths_get=None):
        self.page = page
        self.C = dict(UIK.DARK)
        if colors:
            self.C.update(colors)
        self._on_toast = on_toast or (lambda m: None)
        self._show_paths_get = show_paths_get or (lambda: False)
        self.rows = []
        self.counts = {}
        self.filter = "all"
        self.man_a = None
        self.man_b = None
        self.res = None
        self.hide_paths = True
        self._detail_dlg = None
        self._build()

    # ---------------- 构建 ----------------
    def _build(self) -> None:
        C = self.C
        self.count_text = ft.Text("还没有对比结果", size=12, color=C["text3"])
        self.head_row = ft.Row([
            ft.Container(expand=True, content=ft.Text(
                "Mod 名称 / PackageId", size=11.5, color=C["text3"], weight=ft.FontWeight.W_500)),
            ft.Container(width=self.COL_VER_W, content=ft.Text(
                "版本 · 来源", size=11.5, color=C["text3"], weight=ft.FontWeight.W_500)),
            ft.Container(width=self.COL_STATE_W, content=ft.Text(
                "本机状态", size=11.5, color=C["text3"], weight=ft.FontWeight.W_500)),
            ft.Container(width=self.COL_STATE_W, content=ft.Text(
                "好友状态", size=11.5, color=C["text3"], weight=ft.FontWeight.W_500)),
            ft.Container(width=self.COL_RESULT_W, content=ft.Text(
                "比对结果", size=11.5, color=C["text3"], weight=ft.FontWeight.W_500)),
        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        self.head_wrap = ft.Container(
            content=self.head_row,
            padding=ft.padding.only(10, 8, 10, 6),
            border=ft.border.only(bottom=ft.BorderSide(1, C["divider"])),
        )
        self.list_view = ft.ListView(expand=True, spacing=0, padding=0)
        self.table_box = ft.Container(
            content=ft.Column([self.head_wrap, self.list_view], spacing=0, expand=True),
            height=300, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
            visible=False,
        )
        self.empty = ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.VIEW_LIST_OUTLINED, size=24, color=C["text3"]),
                ft.Text("对比完成后，这里会列出双方启用的全部 Mod", size=12.5,
                        color=C["text2"], weight=ft.FontWeight.W_500),
                ft.Text("展示 Mod 名称、PackageId、版本与来源、本机 / 好友状态和比对结果；\n"
                        "点击任意一行可查看该 Mod 的详细信息与差异。",
                        size=11.5, color=C["text3"], text_align=ft.TextAlign.CENTER,
                        style=ft.TextStyle(height=1.4)),
            ], spacing=6, tight=True, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
            height=132, alignment=ft.alignment.center, visible=True,
        )
        self.chips_row = ft.Row([], spacing=6, wrap=True, run_spacing=6)
        self.chips_holder = ft.Container(content=self.chips_row, visible=False)
        self.container = UIK.panel([
            UIK.section(ft.Icons.VIEW_LIST_OUTLINED, "双方 Mod 清单", trailing=self.count_text),
            self.chips_holder,
            self.empty,
            self.table_box,
        ], pad=16, spacing=10)

    # ---------------- 数据 ----------------
    def clear(self) -> None:
        self.rows = []
        self.counts = {}
        self.filter = "all"
        self.man_a = self.man_b = self.res = None
        try:
            self.list_view.controls = []
            self.chips_row.controls = []
            self.chips_holder.visible = False
            self.table_box.visible = False
            self.empty.visible = True
            self.count_text.value = "还没有对比结果"
        except Exception:
            pass

    def update_data(self, man_a, man_b, res, hide_paths: bool = True) -> None:
        self.man_a, self.man_b, self.res = man_a, man_b, res
        self.hide_paths = bool(hide_paths)
        self.rows = build_mod_rows(man_a, man_b, res)
        self.counts = filter_counts(self.rows)
        self.filter = "all"
        self._rebuild_chips()
        self.empty.visible = False
        self.table_box.visible = True
        self.chips_holder.visible = True
        self.count_text.value = "共 {} 个 Mod · 一致 {} · 有差异 {}".format(
            self.counts.get("all", 0), self.counts.get("ok", 0), self.counts.get("diff", 0))
        self._apply_filter()

    def _rebuild_chips(self) -> None:
        C = self.C
        chips = []
        for key, label in FILTERS:
            n = self.counts.get(key, 0)
            active = (key == self.filter)
            chip = ft.Container(
                content=ft.Row([
                    ft.Text(label, size=11.5, weight=ft.FontWeight.W_500,
                            color=C["accent_text"] if active else C["text2"]),
                    ft.Text(str(n), size=10.5, font_family=UIK.FONT_MONO,
                            color=C["accent_text"] if active else C["text3"]),
                ], spacing=5, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=C["primary_soft"] if active else C["inner"],
                border=ft.border.all(1, C["primary_line"] if active else C["line"]),
                border_radius=UIK.RADIUS["small"],
                padding=ft.padding.symmetric(4, 9),
                ink=True,
                on_click=lambda e, k=key: self._set_filter(k),
            )

            def _hover(e, c=chip, act=active):
                try:
                    on = str(e.data).strip().lower() in ("true", "1", "yes")
                    if not act:
                        c.bgcolor = C["hover_fill"] if on else C["inner"]
                        c.update()
                except Exception:
                    pass
            chip.on_hover = _hover
            chips.append(chip)
        self.chips_row.controls = chips

    def _set_filter(self, key: str) -> None:
        if key == self.filter:
            return
        self.filter = key
        self._rebuild_chips()
        self._apply_filter()
        try:
            self.page.update()
        except Exception:
            pass

    def _apply_filter(self) -> None:
        rows = [r for r in self.rows if row_matches(r, self.filter)]
        controls = [self._build_row(r) for r in rows]
        if not controls:
            controls = [ft.Container(
                content=ft.Text("当前筛选条件下没有 Mod", size=12, color=self.C["text3"]),
                padding=ft.padding.symmetric(18, 10), alignment=ft.alignment.center,
            )]
        self.list_view.controls = controls
        try:
            # 切换筛选 / 刷新数据后回到表格顶部，避免沿用上一次的滚动位置导致首行被裁切
            self.list_view.scroll_to(offset=0)
        except Exception:
            pass

    # ---------------- 表格行 ----------------
    def _state_widget(self, kind: str, text: str) -> ft.Control:
        C = self.C
        color = C["green"] if kind == "ok" else (C["orange"] if kind == "warn" else C["text3"])
        return ft.Row([
            ft.Container(width=6, height=6, border_radius=3, bgcolor=color),
            ft.Text(text, size=12, color=color if kind != "absent" else C["text3"]),
        ], spacing=6, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _result_badge(self, row) -> ft.Control:
        C = self.C
        issues = row.get("issues") or []
        primary = row.get("primary") or "ok"
        label, ckey, icon = ISSUE_META.get(primary, ISSUE_META["ok"])
        if len(issues) > 1:
            label = "{} +{}".format(label, len(issues) - 1)
        color = C.get(ckey, C["text2"])
        bg = C.get(ckey + "_soft", C["inner"])
        return UIK.badge(label, color=color, bg=bg, icon=icon, size=11)

    def _build_row(self, row) -> ft.Container:
        C = self.C
        name_col = ft.Column([
            ft.Text(row["name"], size=12.5, color=C["text"], weight=ft.FontWeight.W_500,
                    max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
            ft.Text(row["pkg"], size=11, color=C["text3"], font_family=UIK.FONT_MONO,
                    max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
        ], spacing=1, tight=True, horizontal_alignment=ft.CrossAxisAlignment.START)

        va, vb = row.get("ver_a") or "", row.get("ver_b") or ""
        if va and vb:
            ver_line = va if va == vb else "{} → {}".format(va, vb)
            ver_color = C["text2"] if va == vb else C["red"]
        elif va or vb:
            ver_line = va or vb
            ver_color = C["text2"]
        else:
            ver_line = "—"
            ver_color = C["text3"]
        sa, sb = row.get("src_a") or "—", row.get("src_b") or "—"
        if row.get("idx_a") and row.get("idx_b"):
            src_line = sa if sa == sb else "{} / {}".format(sa, sb)
        else:
            src_line = sa if sa != "—" else sb
        ver_col = ft.Column([
            ft.Text(ver_line, size=12, color=ver_color, font_family=UIK.FONT_MONO,
                    max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
            ft.Text(src_line, size=11, color=C["text3"],
                    max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, no_wrap=True),
        ], spacing=1, tight=True, horizontal_alignment=ft.CrossAxisAlignment.START)

        content = ft.Row([
            ft.Container(content=name_col, expand=True),
            ft.Container(content=ver_col, width=self.COL_VER_W),
            ft.Container(content=self._state_widget(row["state_a"], row["state_a_text"]),
                         width=self.COL_STATE_W),
            ft.Container(content=self._state_widget(row["state_b"], row["state_b_text"]),
                         width=self.COL_STATE_W),
            ft.Container(content=self._result_badge(row), width=self.COL_RESULT_W),
        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER)

        card = ft.Container(
            content=content,
            padding=ft.padding.symmetric(7, 10),
            border=ft.border.only(bottom=ft.BorderSide(1, C["divider"])),
            ink=True,
            on_click=lambda e, r=row: self._open_detail(r),
        )

        def _hover(e):
            try:
                on = str(e.data).strip().lower() in ("true", "1", "yes")
                card.bgcolor = C["hover_fill"] if on else None
                card.update()
            except Exception:
                pass
        card.on_hover = _hover
        return card

    # ---------------- 单 Mod 详情 ----------------
    @staticmethod
    def _rec_source(rec) -> str:
        if not rec:
            return "—"
        if rec.get("missingDir"):
            return "未找到目录"
        s = src_label(rec.get("src"))
        wid = rec.get("workshopId") or ""
        folder = rec.get("folder") or ""
        if wid:
            s += " #{}".format(wid)
            if folder and folder != wid:
                s += " · 文件夹 {}".format(folder)
        elif folder:
            s += " · 文件夹 {}".format(folder)
        return s

    def _kv(self, label: str, value: str, mono: bool = False, selectable: bool = False,
            color: str = "") -> ft.Control:
        C = self.C
        return ft.Row([
            ft.Text(label, size=12, color=C["text2"], width=104),
            ft.Text(value, size=12, color=color or C["text"], expand=True, selectable=selectable,
                    font_family=UIK.FONT_MONO if mono else None,
                    style=ft.TextStyle(height=1.45)),
        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.START)

    def _block(self, title: str, children: list) -> ft.Control:
        C = self.C
        return ft.Column([
            ft.Text(title, size=12.5, color=C["text2"], weight=ft.FontWeight.W_600),
            ft.Column(children, spacing=5, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        ], spacing=6, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def _issue_pairs(self, row) -> list:
        """返回 [(label, semantic_color, lines)]，纯展示 row['details'] 中的 compare 数据"""
        C = self.C
        d = row.get("details") or {}
        out = []

        if "onlyA" in d:
            x = d["onlyA"]
            out.append(("本机独有", C["orange"], [
                "该 Mod 仅本机启用，好友清单中没有。",
                "本机来源：{} · 版本 {} · 加载顺序第 {} 位".format(
                    src_label(x.get("src")), x.get("ver") or "—", x.get("idx") or "—"),
            ]))
        if "onlyB" in d:
            x = d["onlyB"]
            out.append(("好友独有", C["orange"], [
                "该 Mod 仅好友启用，本机清单中没有。",
                "好友来源：{} · 版本 {} · 加载顺序第 {} 位".format(
                    src_label(x.get("src")), x.get("ver") or "—", x.get("idx") or "—"),
            ]))
        if "ver" in d:
            x = d["ver"]
            lines = ["版本不同：本机 {} / 好友 {}".format(x.get("va") or "—", x.get("vb") or "—")]
            sa, sb = x.get("sa") or [], x.get("sb") or []
            if sa != sb:
                lines.append("支持的游戏版本：本机 [{}] / 好友 [{}]".format(
                    ", ".join(sa) or "—", ", ".join(sb) or "—"))
            if x.get("sameHash"):
                lines.append("注意：版本号不同，但文件内容指纹相同。")
            out.append(("版本不同", C["red"], lines))
        if "content" in d:
            x = d["content"]
            lines = ["文件内容不同（严格 SHA-256）：本机 {} 个文件（{}）/ 好友 {} 个文件（{}）".format(
                x.get("countA", "—"), fmt_bytes(x.get("bytesA")),
                x.get("countB", "—"), fmt_bytes(x.get("bytesB")))]
            added = list(x.get("added") or [])
            removed = list(x.get("removed") or [])
            changed = list(x.get("changed") or [])
            lines.append("好友独有文件（本机没有）{} 个 · 本机独有文件（好友没有）{} 个 · 两边都有但内容不同 {} 个".format(
                len(added), len(removed), len(changed)))
            if x.get("aboutOnly"):
                lines.append("差异仅在 About/About.xml（通常只是名称 / 描述等元数据不同）。")

            def _names(lst, cap=20):
                if not lst:
                    return "无"
                s = "、".join(lst[:cap])
                if len(lst) > cap:
                    s += " … 共 {} 个".format(len(lst))
                return s
            lines.append("好友独有：{}".format(_names(added)))
            lines.append("本机独有：{}".format(_names(removed)))
            lines.append("内容不同：{}".format(_names(changed)))
            out.append(("文件内容不同", C["red"], lines))
        if "src" in d:
            x = d["src"]
            lines = []
            for side, key in (("本机", "a"), ("好友", "b")):
                recs = x.get(key) or []
                lines.append("{}记录 {} 条：{}".format(
                    side, len(recs), "；".join(
                        "{} · {} · 指纹 {}".format(src_label(r.get("src")),
                                               r.get("folder") or "—",
                                               r.get("hash") or "—") for r in recs) or "—"))
            out.append(("同 PackageId 不同来源", C["red"], lines))
        if "order" in d:
            x = d["order"]
            try:
                shift = int(x.get("shift") or 0)
            except Exception:
                shift = 0
            pos = ("前移 {} 位".format(shift) if shift > 0 else
                   ("后移 {} 位".format(-shift) if shift < 0 else "位置不同"))
            out.append(("加载顺序不同", C["orange"], [
                "本机第 {} 位 → 好友第 {} 位（{}）".format(x.get("idxA", "—"), x.get("idxB", "—"), pos),
                "前一项：本机「{}」 / 好友「{}」".format(x.get("prevA") or "—", x.get("prevB") or "—"),
            ]))
        if "dep" in d:
            lines = []
            for x in d["dep"]:
                side = "本机" if x.get("side") == "A" else "好友"
                lines.append("{}端：「{}」排在了依赖「{}」之前（应排在它之后）".format(
                    side, x.get("name") or x.get("pkg"), x.get("depName") or x.get("dep")))
            out.append(("依赖加载逆序", C["red"], lines))
        if "struct" in d:
            lines = []
            for x in d["struct"]:
                side = {"A": "本机", "B": "好友", "AB": "双方"}.get(x.get("side"), "")
                if x.get("kind"):
                    lines.append("[{}] {}".format(x.get("kind"), x.get("text") or ""))
                else:
                    lines.append(x.get("text") or "")
                if side and lines:
                    lines[-1] = "{}：{}".format(side, lines[-1])
            out.append(("结构提示", C["orange"], lines))
        return out

    def _deps_controls(self, row) -> list:
        C = self.C
        deps, seen = [], set()
        for recs in (row.get("recs_a") or [], row.get("recs_b") or []):
            for rec in recs:
                for dep in rec.get("deps") or []:
                    k = str(dep.get("pkg") or "").strip().lower()
                    if not k or k in seen:
                        continue
                    seen.add(k)
                    deps.append((dep, k))
        if not deps:
            return [ft.Text("该 Mod 的 About.xml 没有声明依赖（modDependencies）。",
                            size=12, color=C["text3"])]
        controls = []
        for dep, k in deps:
            nm = clean_text(dep.get("name")) or k
            parts = []
            for side, idx, recs in (("本机", row.get("idx_a"), row.get("recs_a")),
                                    ("好友", row.get("idx_b"), row.get("recs_b"))):
                if not idx:
                    parts.append("{}：未启用".format(side))
                    continue
                dep_ids = []
                for rec in recs or []:
                    for rec_dep in rec.get("deps") or []:
                        if str(rec_dep.get("pkg") or "").strip().lower() == k:
                            dep_ids.append(rec_dep)
                if not any(True for _ in dep_ids):
                    parts.append("{}：未声明".format(side))
                    continue
                # 依赖是否也在启用列表里：用清单 activeOrder 判断
                man = self.man_a if side == "本机" else self.man_b
                dep_pos = None
                for i, p in enumerate((man or {}).get("activeOrder") or []):
                    if str(p).lower() == k:
                        dep_pos = i + 1
                        break
                if dep_pos is None:
                    parts.append("{}：未启用".format(side))
                elif dep_pos < idx:
                    parts.append("{}：已启用，排在第 {} 位（本 Mod 之前 ✓）".format(side, dep_pos))
                elif dep_pos == idx:
                    parts.append("{}：已启用（同一行）".format(side))
                else:
                    parts.append("{}：已启用，排在第 {} 位（本 Mod 之后 ✗）".format(side, dep_pos))
            controls.append(ft.Column([
                ft.Text("• {}（{}）".format(nm, k), size=12, color=C["text"],
                        font_family=UIK.FONT_MONO),
                ft.Text("    " + " ｜ ".join(parts), size=11.5, color=C["text2"]),
            ], spacing=1, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
        return controls

    def _close_detail(self) -> None:
        try:
            if self._detail_dlg is not None:
                self.page.close(self._detail_dlg)
        except Exception:
            pass
        self._detail_dlg = None

    def _open_detail(self, row) -> None:
        C = self.C
        show_paths = bool(self._show_paths_get()) and not self.hide_paths
        primary = row.get("primary") or "ok"
        p_label, p_ckey, p_icon = ISSUE_META.get(primary, ISSUE_META["ok"])
        p_color = C.get(p_ckey, C["text2"])
        p_bg = C.get(p_ckey + "_soft", C["inner"])

        badges = [UIK.badge(p_label, color=p_color, bg=p_bg, icon=p_icon, size=11.5)]
        for key in row.get("issues") or []:
            if key == primary:
                continue
            lb, ck, ic = ISSUE_META.get(key, ISSUE_META["struct"])
            badges.append(UIK.badge(lb, color=C.get(ck, C["text2"]), bg=C.get(ck + "_soft", C["inner"]),
                                    size=11))

        state_bits = []
        for side, kind, text in (("本机", row["state_a"], row["state_a_text"]),
                                 ("好友", row["state_b"], row["state_b_text"])):
            col = C["green"] if kind == "ok" else (C["orange"] if kind == "warn" else C["text3"])
            state_bits.append(ft.Text("{}：{}".format(side, text), size=12, color=col))
        if row.get("idx_a") or row.get("idx_b"):
            ia = "第 {} 位".format(row["idx_a"]) if row.get("idx_a") else "未启用"
            ib = "第 {} 位".format(row["idx_b"]) if row.get("idx_b") else "未启用"
            state_bits.append(ft.Text("加载顺序：本机{} / 好友{}".format(ia, ib),
                                      size=12, color=C["text2"]))

        title_col = ft.Column([
            ft.Row([
                ft.Text(row["name"], size=15.5, weight=ft.FontWeight.W_600, color=C["text"],
                        expand=True, selectable=True),
                ft.Container(content=UIK.badge(p_label, color=p_color, bg=p_bg, icon=p_icon, size=11)),
            ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ft.Text(row["pkg"], size=11.5, color=C["text3"], font_family=UIK.FONT_MONO,
                    selectable=True),
            ft.Row(state_bits, spacing=14, wrap=True, run_spacing=4),
        ], spacing=4, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

        blocks = []

        # ---- 基本信息 ----
        rec_a, rec_b = row.get("rec_a"), row.get("rec_b")
        info = [
            self._kv("Mod 名称", row["name"]),
            self._kv("PackageId", row["pkg"], mono=True, selectable=True),
            self._kv("版本（本机）", self._ver_detail(row.get("recs_a")), mono=True),
            self._kv("版本（好友）", self._ver_detail(row.get("recs_b")), mono=True),
            self._kv("来源（本机）", "；".join(self._rec_source(r) for r in (row.get("recs_a") or [])) or "—"),
            self._kv("来源（好友）", "；".join(self._rec_source(r) for r in (row.get("recs_b") or [])) or "—"),
            self._kv("文件数量", "本机 {} 个（{}） / 好友 {} 个（{}）".format(
                self._cnt(row.get("recs_a"), "fileCount"), self._bytes(row.get("recs_a")),
                self._cnt(row.get("recs_b"), "fileCount"), self._bytes(row.get("recs_b")))),
            self._kv("文件指纹", self._hash_lines(row), mono=True, selectable=True),
        ]
        blocks.append(self._block("基本信息", info))

        # ---- 差异详情 ----
        pairs = self._issue_pairs(row)
        if not pairs:
            diff_ctrl = [ft.Row([
                ft.Icon(ft.Icons.CHECK_CIRCLE_OUTLINE, size=15, color=C["green"]),
                ft.Text("该 Mod 在版本、文件内容、来源、加载顺序与结构上均一致。",
                        size=12, color=C["green"], expand=True),
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER)]
        else:
            diff_ctrl = []
            for label, color, lines in pairs:
                diff_ctrl.append(ft.Container(
                    content=ft.Column([
                        ft.Row([
                            ft.Container(width=3, height=11, bgcolor=color, border_radius=2),
                            ft.Text(label, size=12, weight=ft.FontWeight.W_600, color=color),
                        ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ] + [ft.Text(ln, size=11.5, color=C["text2"], selectable=True,
                                 font_family=UIK.FONT_MONO, style=ft.TextStyle(height=1.45))
                         for ln in lines], spacing=4,
                        horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                    bgcolor=C["inner"], border_radius=UIK.RADIUS["small"],
                    padding=ft.padding.symmetric(8, 10),
                ))
        blocks.append(self._block("差异详情", diff_ctrl))

        # ---- 依赖信息 ----
        blocks.append(self._block("依赖信息", self._deps_controls(row)))

        # ---- 文件列表摘要（有文件指纹时展示前 8 个文件） ----
        fl = self._files_preview(row)
        if fl:
            blocks.append(self._block("文件指纹（前 8 个文件）", fl))

        # ---- 路径（默认隐藏，按开关显示） ----
        if show_paths:
            p_lines = []
            for rec in row.get("recs_a") or []:
                p_lines.append(self._kv("本机路径", rec.get("path") or "—", mono=True, selectable=True))
            for rec in row.get("recs_b") or []:
                p_lines.append(self._kv("好友路径", rec.get("path") or "—", mono=True, selectable=True))
            blocks.append(self._block("路径（已开启显示完整路径）", p_lines))

        body = ft.Column(blocks, spacing=12, scroll=ft.ScrollMode.AUTO,
                         horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
        dlg = ft.AlertDialog(
            modal=True,
            bgcolor=C["panel"],
            surface_tint_color=C["panel"],
            shape=ft.RoundedRectangleBorder(radius=12),
            title_padding=ft.padding.only(22, 18, 22, 0),
            content_padding=ft.padding.only(22, 12, 22, 4),
            actions_padding=ft.padding.only(22, 8, 22, 16),
            title=title_col,
            content=ft.Container(content=body, width=700, height=450),
            actions=[UIK.primary_button("关闭", on_click=lambda e: self._close_detail(),
                                        width=84, height=34)],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        self._detail_dlg = dlg
        try:
            self.page.open(dlg)
        except Exception as e:
            self._on_toast("无法打开详情：{}".format(e))

    @staticmethod
    def _cnt(recs, key) -> str:
        recs = recs or []
        if not recs:
            return "—"
        vals = [r.get(key) for r in recs if not r.get("missingDir")]
        return str(vals[0]) if vals else "—"

    @staticmethod
    def _bytes(recs) -> str:
        recs = recs or []
        real = [r for r in recs if not r.get("missingDir")]
        if not real:
            return "—"
        return fmt_bytes(real[0].get("bytes"))

    @staticmethod
    def _ver_detail(recs) -> str:
        recs = recs or []
        if not recs:
            return "— （未安装）"
        parts = []
        for r in recs:
            if r.get("missingDir"):
                parts.append("缺目录")
                continue
            v = r.get("ver") or "未知"
            sup = ", ".join(r.get("supported") or [])
            s = "{}".format(v)
            if sup:
                s += "（支持 {}）".format(sup)
            if len(recs) > 1:
                s = "[{}] {}".format(src_label(r.get("src")), s)
            parts.append(s)
        return "；".join(parts) or "—"

    @staticmethod
    def _hash_lines(row) -> str:
        lines = []
        for side, recs in (("本机", row.get("recs_a") or []), ("好友", row.get("recs_b") or [])):
            real = [r for r in recs if not r.get("missingDir")]
            if not real:
                lines.append("{}：—".format(side))
                continue
            if len(real) > 1:
                for i, r in enumerate(real, 1):
                    lines.append("{}[{}]：{}".format(side, i, r.get("contentHash") or "—"))
            else:
                lines.append("{}：{}".format(side, real[0].get("contentHash") or "—"))
        if len(lines) == 2 and lines[0].split("：", 1)[-1] == lines[1].split("：", 1)[-1]:
            return lines[0].split("：", 1)[-1] or "—"
        return "\n".join(lines)

    def _files_preview(self, row) -> list:
        C = self.C
        rec = row.get("rec_a") or row.get("rec_b")
        if not rec or rec.get("missingDir"):
            return []
        files = list(rec.get("files") or [])
        if not files:
            return []
        out = []
        for f in files[:8]:
            out.append(ft.Text("{}  ·  {}  ·  {}".format(
                f.get("p") or "", fmt_bytes(f.get("s")), f.get("h") or "—"),
                size=11, color=C["text3"], font_family=UIK.FONT_MONO, selectable=True,
                max_lines=1, overflow=ft.TextOverflow.ELLIPSIS))
        if len(files) > 8:
            out.append(ft.Text("… 共 {} 个文件，完整列表见 HTML / TXT 报告".format(len(files)),
                               size=11, color=C["text3"]))
        return out