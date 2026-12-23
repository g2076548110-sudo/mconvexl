# -*- coding: utf-8 -*-
"""
MCON ·「使用教程」界面层
==========================
只负责把 tutorials.py 中的数据渲染成界面：
  * 教程选择页（游戏列表）
  * 单个游戏的教程详情页（分步骤展示，可返回列表）
  * 列表底部的「启动时自动打开教程」开关（兼容原来的 tutorial_muted 配置）

与联机中心 / Mod 对齐完全隔离：只操作自己的 container，不改任何联机状态。
"""

import flet as ft

import ui_kit as UIK
import tutorials as TD

GAME_ICONS = {
    "sports_esports": ft.Icons.SPORTS_ESPORTS,
    "extension": ft.Icons.EXTENSION,
    "menu_book": ft.Icons.MENU_BOOK_OUTLINED,
    "sync": ft.Icons.SYNC,
}


class TutorialCenter:
    """教程中心：选择游戏 → 查看分步教程 → 返回"""

    def __init__(self, page, colors=None, on_home=None, on_toast=None,
                 muted_get=None, muted_set=None):
        self.page = page
        self.C = dict(UIK.DARK)
        if colors:
            self.C.update(colors)
        self._on_home = on_home or (lambda: None)
        self._toast_cb = on_toast or (lambda m: None)
        self._muted_get = muted_get or (lambda: False)
        self._muted_set = muted_set or (lambda v: None)
        self.current_game = None  # None = 游戏选择页；否则为游戏 id
        self.container = ft.Container(
            content=ft.Column([], spacing=10, scroll=ft.ScrollMode.AUTO, expand=True),
            expand=True, visible=False, padding=UIK.PAGE_PAD,
        )
        self._render(update=False)

    # ---------------- 对外接口 ----------------
    def set_visible(self, vis: bool, update: bool = True) -> None:
        self.container.visible = vis
        if update:
            try:
                self.page.update()
            except Exception:
                pass

    def show_list(self, update: bool = True) -> None:
        self.current_game = None
        self._render(update=update)

    def show_game(self, game_id: str, update: bool = True) -> None:
        if TD.get_game(game_id) is None:
            return
        self.current_game = game_id
        self._render(update=update)

    def apply_theme(self) -> None:
        """主题切换后按当前色板重绘教程页（保留当前游戏与列表状态）"""
        self._render(update=False)

    def go_back(self) -> bool:
        """详情页 → 返回列表（返回 True）；列表页 → 返回联机中心（返回 False）"""
        if self.current_game is not None:
            self.show_list()
            return True
        self._on_home()
        return False

    # ---------------- 渲染 ----------------
    def _render(self, update: bool = True) -> None:
        game = TD.get_game(self.current_game) if self.current_game else None
        if game is not None:
            controls = self._build_detail(game)
        else:
            controls = self._build_list()
        try:
            self.container.content.controls = controls
            if update:
                self.page.update()
        except Exception:
            pass

    def _build_list(self) -> list:
        C = self.C
        back_btn = UIK.secondary_button("返回联机中心", ft.Icons.ARROW_BACK,
                                        lambda e: self._on_home(), height=32)
        header = UIK.page_header(
            "使用教程",
            "选择分类，查看对应的分步联机或 Mod 同步教程。",
            trailing=back_btn,
        )
        rows = [self._game_row(g) for g in TD.list_games()]
        games_panel = UIK.panel([
            UIK.section(ft.Icons.MENU_BOOK_OUTLINED, "选择分类",
                        hint="共 {} 个分类".format(len(rows))),
            ft.Column(rows, spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        ], pad=16, spacing=12)

        muted = bool(self._muted_get())
        self.mute_switch = UIK.toggle_switch("启动时自动打开教程", not muted,
                                             on_change=self._on_mute_change)
        reminder_panel = UIK.panel([
            UIK.section(ft.Icons.NOTIFICATIONS_OUTLINED, "教程提醒"),
            ft.Row([
                self.mute_switch,
                ft.Text("关闭后仍可从「联机中心」右上角或左侧导航随时打开。",
                        size=12, color=C["text3"], expand=True),
            ], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
        ], pad=16, spacing=10)
        return [header, games_panel, reminder_panel]

    def _on_mute_change(self, e) -> None:
        """界面开关：只改原来的 tutorial_muted 配置字段（语义不变）"""
        try:
            auto_open = bool(e.control.value)
            self._muted_set(not auto_open)
            self._toast_cb("已开启启动时自动打开教程" if auto_open else "已关闭启动时自动打开教程")
        except Exception:
            pass

    def _game_row(self, game: dict) -> ft.Container:
        C = self.C
        gid = game.get("id") or ""
        available = bool(game.get("available"))
        icon = GAME_ICONS.get(game.get("icon") or "", ft.Icons.MENU_BOOK_OUTLINED)
        right_badge = (UIK.badge("已提供教程", color=C["green"], bg=C["green_soft"],
                                 icon=ft.Icons.CHECK_CIRCLE_OUTLINE, size=11.5)
                       if available else
                       UIK.badge("尚未提供", color=C["text3"], bg=C["gray_soft"],
                                 icon=ft.Icons.HOURGLASS_EMPTY, size=11.5))
        row = ft.Row([
            ft.Container(
                content=ft.Icon(icon, size=18, color=C["accent_text"] if available else C["text3"]),
                width=38, height=38, border_radius=9, alignment=ft.alignment.center,
                bgcolor=C["primary_soft"] if available else C["gray_soft"],
            ),
            ft.Column([
                ft.Row([
                    ft.Text(game.get("name") or gid, size=14, weight=ft.FontWeight.W_600,
                            color=C["text"]),
                    ft.Text(game.get("subtitle") or "", size=11.5, color=C["text3"],
                            visible=bool(game.get("subtitle"))),
                ], spacing=8, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Text(game.get("description") or "", size=12, color=C["text2"],
                        max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
            ], spacing=3, tight=True, expand=True),
            right_badge,
            ft.Icon(ft.Icons.CHEVRON_RIGHT, size=18, color=C["text3"]),
        ], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER)

        card = ft.Container(
            content=row, bgcolor=C["inner"], border_radius=UIK.RADIUS["control"],
            padding=ft.padding.symmetric(11, 12), ink=True,
            on_click=lambda e, g=gid: self.show_game(g),
        )

        def _hover(e):
            try:
                on = str(e.data).strip().lower() in ("true", "1", "yes")
                card.bgcolor = C["hover_fill"] if on else C["inner"]
                card.update()
            except Exception:
                pass
        card.on_hover = _hover
        return card

    def _build_detail(self, game: dict) -> list:
        C = self.C
        gid = game.get("id") or ""
        back_list = UIK.secondary_button("返回教程列表", ft.Icons.ARROW_BACK,
                                         lambda e: self.show_list(), height=32)
        header = UIK.page_header(
            game.get("name") or gid,
            game.get("subtitle") or game.get("description") or "",
            trailing=back_list,
        )
        controls = [header]
        if not game.get("available"):
            controls.append(self._empty_panel(game))
            return controls

        if game.get("notice"):
            controls.append(UIK.sub_panel([
                ft.Row([
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=15, color=C["text3"]),
                    ft.Text(game["notice"], size=12, color=C["text2"], expand=True,
                            style=ft.TextStyle(height=1.45)),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START),
            ], pad=10, spacing=0))

        for sec in game.get("sections") or []:
            controls.append(self._section_panel(sec))

        controls.append(ft.Row([
            UIK.secondary_button("返回教程列表", ft.Icons.ARROW_BACK,
                                 lambda e: self.show_list(), height=34),
            ft.Container(expand=True),
            UIK.primary_button("去联机中心", ft.Icons.OPEN_IN_NEW_ROUNDED,
                               lambda e: self._on_home(), height=34),
        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER))
        return controls

    def _section_panel(self, sec: dict) -> ft.Container:
        C = self.C
        steps = list(sec.get("steps") or [])
        items = []
        for s in steps:
            num, body = TD.split_step(s)
            if num is not None:
                marker = ft.Container(
                    content=ft.Text(num, size=11, color=C["text2"],
                                    weight=ft.FontWeight.W_600, font_family=UIK.FONT_MONO),
                    width=22, height=22, border_radius=11, bgcolor=C["control"],
                    alignment=ft.alignment.center,
                )
            else:
                marker = ft.Container(
                    content=ft.Container(width=5, height=5, border_radius=3,
                                         bgcolor=C["text3"]),
                    width=22, height=22, alignment=ft.alignment.center,
                )
            items.append(ft.Row([
                marker,
                ft.Text(body, size=13, color=C["text"], selectable=True, expand=True,
                        style=ft.TextStyle(height=1.5)),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.START))

        # 教程配图（当前数据未配置图片；后续在数据里加 images 即可）
        for img in sec.get("images") or []:
            src = img.get("src") if isinstance(img, dict) else str(img)
            if not src:
                continue
            try:
                items.append(ft.Image(src=src, fit=ft.ImageFit.CONTAIN, height=180))
            except Exception:
                pass
            if isinstance(img, dict) and img.get("caption"):
                items.append(ft.Text(img["caption"], size=11.5, color=C["text3"]))

        return UIK.panel([
            UIK.section(ft.Icons.ARTICLE_OUTLINED, sec.get("title") or "教程步骤",
                        hint="{} 步".format(len(steps))),
            ft.Column(items, spacing=7, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        ], pad=16, spacing=10)

    def _empty_panel(self, game: dict) -> ft.Container:
        C = self.C
        lines = list(game.get("empty_lines") or [])
        body = [ft.Icon(ft.Icons.HOURGLASS_EMPTY, size=34, color=C["text3"]),
                ft.Text(game.get("empty_title") or "暂未提供教程", size=15,
                        weight=ft.FontWeight.W_600, color=C["text"])]
        for ln in lines:
            body.append(ft.Text(ln, size=12.5, color=C["text2"],
                                text_align=ft.TextAlign.CENTER,
                                style=ft.TextStyle(height=1.5)))
        buttons = [
            UIK.secondary_button("返回教程列表", ft.Icons.ARROW_BACK,
                                 lambda e: self.show_list(), height=34),
        ]
        if TD.get_game("mcjava") is not None:
            buttons.append(UIK.primary_button("查看《我的世界 Java 版》教程",
                                              ft.Icons.MENU_BOOK_OUTLINED,
                                              lambda e: self.show_game("mcjava"), height=34))
        body.append(ft.Row(buttons, spacing=8, alignment=ft.MainAxisAlignment.CENTER))
        return UIK.panel([
            ft.Container(
                content=ft.Column(body, spacing=10, tight=True,
                                  horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.symmetric(26, 20), alignment=ft.alignment.center,
            ),
        ], pad=10, spacing=0)