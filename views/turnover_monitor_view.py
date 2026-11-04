"""高周轉率監控 — 沿用周轉率排行，加主力型態 / 均線斜率 / 布林位階。

全頁表格；風格沿用 Dashboard 深色卡片 + chip 徽章。重運算在 VM 背景執行緒，
callback 以 self.after(0, ...) marshal 回 UI 執行緒。
"""

from __future__ import annotations

import customtkinter as ctk

from viewmodels.turnover_monitor_viewmodel import TurnoverMonitorViewModel
from views import chart_style as cs
from views.monitor_detail_window import MonitorDetailWindow
from services.turnover_monitor_service import MONITOR_FILTERS, main_cost

_MKT_STYLE = {"上市": ("市", "#3d6fb4"), "上櫃": ("櫃", "#b07a2e")}

# (key, 標題, 寬px, 對齊, 權重)
_COLS = [
    ("nd", "隔日", 44, "center", 0),
    ("rank", "#", 26, "center", 0),
    ("mkt", "", 30, "center", 0),
    ("code", "代碼", 48, "center", 0),
    ("name", "名稱", 60, "w", 1),
    ("close", "收盤", 76, "e", 0),
    ("vol", "量(張)", 62, "e", 0),
    ("turn", "周轉率%", 58, "e", 0),
    ("amp", "5日振幅", 54, "e", 0),
    ("mf", "短沖/隔日沖買入%", 104, "e", 0),
    ("foreign", "外資淨(張)", 74, "e", 0),
    ("dealer", "自營/避險淨(張)", 100, "e", 0),
    ("mnet", "主力買賣超", 78, "e", 0),
    ("conc", "集中度%", 62, "e", 0),
    ("mcost", "主力均價", 66, "e", 0),
    ("slope", "MA斜率", 60, "e", 0),
    ("bb", "布林位階", 54, "e", 0),
    ("gran", "葛蘭碧", 96, "center", 0),
    ("volchg", "量增減%", 64, "e", 0),
    ("peer", "同類股漲跌(家數)", 118, "e", 0),
]

# 隔日多空建議 icon（箭頭 + 強度色）：強多深紅、弱多淺紅、弱空淺綠、強空深綠
_ND_STYLE = {
    "強多": ("▲", "#ff2d2d"),
    "弱多": ("▲", "#e08a8a"),
    "中性": ("―", "#8a8a8e"),
    "弱空": ("▼", "#7fcbb8"),
    "強空": ("▼", "#12b48a"),
}

# 權證多空徽章配色（多=紅、空=綠、中性=灰）
_WARRANT_STYLE = {"多": ("#ef5350", "#2a0f0f"),
                  "空": ("#26a69a", "#0f2420"),
                  "中性": ("#8a8a8e", "#1a1a1c")}

# 葛蘭碧徽章配色（買進=紅、賣出=綠、觀望=灰）：(底色, 文字色)
_GRAN_BADGE = {"red": ("#ef5350", "#2a0f0f"),
               "green": ("#26a69a", "#0f2420"),
               "flat": ("#3a3b40", "#c7c7cc")}


# ---- 精簡版面（兩行格 + 表頭換行），高周轉率監控與主力追價共用 ----
# 合併欄：MA斜率/布林 放原「MA斜率」位置；代碼/名稱 放原「代碼」位置
_TECH = ("tech", "MA斜率\n/布林", 54, "e", 0)
_STOCK = ("stock", "代碼\n名稱", 66, "w", 1)

# 表頭換行 + 縮窄欄寬（key → (標題, 寬px)）。寬度以內容實際所需為下限，
# 再窄會讓資料列撐開欄位、與表頭錯位。
_HEAD = {
    "vol": ("量(張)", 56),
    "turn": ("周轉\n率%", 46),
    "amp": ("5日\n振幅", 46),
    "mf": ("短沖/隔日沖\n買入%", 76),
    "gran": ("葛蘭碧", 80),
    "foreign": ("外資淨\n(張)", 60),
    "dealer": ("自營/避險\n淨(張)", 62),
    "mnet": ("主力\n買賣超", 62),
    "conc": ("集中\n度%", 52),
    "mcost": ("主力\n均價", 62),
    "volchg": ("量增\n減%", 58),
    "peer": ("同類股\n漲跌(家數)", 70),
}


def styled_cols(cols=_COLS, drop=()):
    """把原始欄位轉成精簡版面：合併 MA斜率/布林、代碼/名稱，套表頭換行與欄寬。"""
    out = [_TECH if c[0] == "slope" else _STOCK if c[0] == "code" else c
           for c in cols if c[0] not in ("bb", "name", *drop)]
    return [(k, *_HEAD[k], a, wt) if k in _HEAD else (k, t, w, a, wt)
            for k, t, w, a, wt in out]


_HEADER_ACCENT_CLR = "#e3b65c"   # 核心指標標題（暖金）

# 周轉率分級（下限%, 名稱, 文字色, 徽章底色），由高到低。門檻依量>1000張個股的
# 實際分布訂：Top100 約 3 檔 >=20、1/4 >=10、2/3 >=5；主力追價有近半 <2。
TURN_TIERS = [
    (20.0, "極熱", "#ff4d4f", "#3a1416"),
    (10.0, "熱", "#ff8c42", "#3a2214"),
    (5.0, "活絡", "#f2c14e", "#352c14"),
    (2.0, "溫和", "#b8bcc6", "#2a2c31"),
    (0.0, "冷", "#6f8fae", "#1c2530"),
]


def turnover_tier(pct):
    """周轉率% → (名稱, 文字色, 徽章底色)；None 回 None。"""
    if pct is None:
        return None
    for lo, name, fg, bg in TURN_TIERS:
        if pct >= lo:
            return name, fg, bg
    return TURN_TIERS[-1][1:]

_SHARE_STRONG = 3.0     # 買入佔比 >= 此(%) 以粗體標示（量能明顯）


def _fmt_num(v) -> str:
    """門檻值顯示：整數不帶小數點（5.0 → '5'），其餘保留原樣。"""
    return "" if v is None else f"{v:g}"


class TurnoverMonitorView(ctk.CTkFrame):
    """高周轉率監控 tab page。"""

    TITLE = "高周轉率監控"
    COLS = styled_cols(drop=("nd",))   # 隱藏「隔日」欄
    GRAN_WRAP = True       # 葛蘭碧徽章：訊號與法則名分兩行（可縮窄欄寬）
    GRAN_BADGE_H = 34
    ROW_MIN_H = 40         # 資料列最小高度 px（0＝依內容）
    CELL_WRAP = True       # 收盤/短沖隔日沖/自營避險/同類股 改兩行顯示
    ALIGN = "e"            # 資料統一水平對齊："e"/"center"/"w"；None＝各欄自訂
    ALIGN_KEEP = ("stock",)   # 不受 ALIGN 影響、維持 COLS 自訂對齊的欄位 key
    HEADER_ALIGN = "center"   # 表頭水平對齊（優先於 ALIGN）；None＝同資料
    HEADER_BG = "#202126"     # 表頭底色（非透明時畫成圓角色帶）
    HEADER_ACCENT = ("turn", "mf")  # 以強調色顯示標題的欄位 key（該頁核心指標）
    ROW_HOVER = "#2b2d33"     # 滑鼠移入列的底色；None＝不做 hover
    TURN_BAR = False          # 周轉率% 下方畫迷你橫條（以本表最大值為滿格）
    TURN_TIER = True          # 周轉率% 依分級上色，下方加分級徽章（優先於 TURN_BAR）

    def __init__(self, parent, viewmodel: TurnoverMonitorViewModel):
        super().__init__(parent, fg_color="transparent")
        self.vm = viewmodel
        self._row_widgets: list = []
        self._rows: list = []            # 最近一次資料，供切換監控模式重繪
        self._detail_windows: list = []  # 保留彈窗參考避免被 GC
        self._build_ui()
        self._bind_vm()
        self.after(300, self.vm.load)

    # ================================================================ UI
    def _build_ui(self):
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=20, pady=(16, 4))
        ctk.CTkLabel(top, text=self.TITLE,
                     font=ctk.CTkFont(size=22, weight="bold")).pack(side="left")
        self.refresh_btn = ctk.CTkButton(
            top, text="刷新", width=72, height=30, corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"), command=self.vm.refresh)
        self.refresh_btn.pack(side="right")
        self.monitor_btn = ctk.CTkButton(
            top, text="監控", width=72, height=30, corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self.vm.toggle_monitor)
        self.monitor_btn.pack(side="right", padx=(0, 8))
        # 取樣檔數（周轉率前 N 檔）：變更即重新載入
        self.topn_menu = ctk.CTkOptionMenu(
            top, width=76, height=30, corner_radius=8,
            font=ctk.CTkFont(size=13, weight="bold"),
            values=[f"Top {n}" for n in self.vm.TOP_N_CHOICES],
            command=self._on_topn_pick)
        self.topn_menu.set(f"Top {self.vm.top_n}")
        self.topn_menu.pack(side="right", padx=(0, 8))
        self._btn_fg = self.monitor_btn.cget("fg_color")
        self._btn_hover = self.monitor_btn.cget("hover_color")

        # 搜尋列：代碼或名稱；不在 Top N 內則單獨運算後置頂
        sbar = ctk.CTkFrame(self, fg_color="transparent")
        sbar.pack(fill="x", padx=22, pady=(4, 2))
        ctk.CTkLabel(sbar, text="搜尋",
                     font=ctk.CTkFont(size=12, weight="bold"),
                     text_color="#8a8a8e").pack(side="left", padx=(0, 10))
        self.search_entry = ctk.CTkEntry(
            sbar, width=180, height=28, font=ctk.CTkFont(size=12),
            placeholder_text="股票代碼或名稱")
        self.search_entry.pack(side="left")
        self.search_entry.bind("<Return>", lambda _e: self._do_search())
        self.search_btn = ctk.CTkButton(
            sbar, text="搜尋", width=64, height=28, corner_radius=6,
            font=ctk.CTkFont(size=12, weight="bold"), command=self._do_search)
        self.search_btn.pack(side="left", padx=(6, 0))
        ctk.CTkButton(
            sbar, text="清除", width=56, height=28, corner_radius=6,
            font=ctk.CTkFont(size=12), fg_color="#3a3b40",
            hover_color="#4a4b50", command=self._clear_search).pack(
            side="left", padx=(6, 0))
        self.search_status = ctk.CTkLabel(
            sbar, text="", font=ctk.CTkFont(size=12), text_color="#8a8a8e")
        self.search_status.pack(side="left", padx=(12, 0))

        # 篩選列：條件取交集（AND）；條件清單由 MONITOR_FILTERS 帶出
        fbar = ctk.CTkFrame(self, fg_color="transparent")
        fbar.pack(fill="x", padx=22, pady=(2, 2))
        ctk.CTkLabel(fbar, text="篩選", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color="#8a8a8e").pack(side="left", padx=(0, 10))
        self._filter_vars: dict = {}
        self._filter_entries: dict = {}
        for f in MONITOR_FILTERS:
            key = f["key"]
            var = ctk.BooleanVar(value=False)
            cb = ctk.CTkCheckBox(
                fbar, text=f["label"], variable=var, checkbox_width=16,
                checkbox_height=16, corner_radius=4,
                font=ctk.CTkFont(size=12),
                command=lambda k=key: self.vm.toggle_filter(k))
            pad = (0, 4) if f.get("default") is not None else (0, 14)
            cb.pack(side="left", padx=pad)
            self._filter_vars[key] = var
            # 帶參數的條件：接一個門檻輸入框（Enter 或離開焦點時套用）
            if f.get("default") is not None:
                ent = ctk.CTkEntry(fbar, width=48, height=24, justify="center",
                                   font=ctk.CTkFont(size=12))
                ent.insert(0, _fmt_num(f["default"]))
                ent.bind("<Return>", lambda _e, k=key: self._commit_param(k))
                ent.bind("<FocusOut>", lambda _e, k=key: self._commit_param(k))
                ent.pack(side="left")
                self._filter_entries[key] = ent
                if f.get("suffix"):
                    ctk.CTkLabel(fbar, text=f["suffix"],
                                 font=ctk.CTkFont(size=12),
                                 text_color="#8a8a8e").pack(side="left",
                                                            padx=(3, 14))
        self.filter_count = ctk.CTkLabel(
            fbar, text="", font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#c7c7cc")
        self.filter_count.pack(side="right")

        self.status_label = ctk.CTkLabel(
            self, text="尚未載入", font=ctk.CTkFont(size=12), text_color="gray",
            anchor="w", justify="left", wraplength=1100)
        self.status_label.pack(fill="x", padx=22, pady=(0, 8))
        if self.TURN_TIER:
            self._build_tier_legend()

        card = ctk.CTkFrame(self, corner_radius=12)
        card.pack(fill="both", expand=True, padx=16, pady=(0, 16))

        # 表頭（固定於卡片頂）
        header = ctk.CTkFrame(card, fg_color=self.HEADER_BG,
                              corner_radius=8)
        header.pack(fill="x", padx=12, pady=(12, 4))
        lines = max(t.count("\n") + 1 for _k, t, *_r in self.COLS)
        for i, (_k, title, w, anc, weight) in enumerate(self.COLS):
            header.grid_columnconfigure(i, weight=weight, minsize=w)
            if self.HEADER_ALIGN:
                anc = self.HEADER_ALIGN
            elif self.ALIGN and _k not in self.ALIGN_KEEP:
                anc = self.ALIGN
            ctk.CTkLabel(header, text=title,
                         height=28 if lines == 1 else 17 * lines + 6,
                         font=ctk.CTkFont(size=12, weight="bold"),
                         text_color=(_HEADER_ACCENT_CLR
                                     if _k in self.HEADER_ACCENT
                                     else "#8a8a8e"),
                         # 標題可含 \n 換行（子類別藉此縮窄欄寬）
                         justify=("center" if anc == "center"
                                  else "right" if anc == "e" else "left"),
                         anchor=("center" if anc == "center"
                                 else "e" if anc == "e" else "w")).grid(
                row=0, column=i, sticky="ew", padx=3)

        self.table = ctk.CTkScrollableFrame(card, fg_color="transparent")
        self.table.pack(fill="both", expand=True, padx=6, pady=(0, 10))
        for i, (_k, _t, w, _a, weight) in enumerate(self.COLS):
            self.table.grid_columnconfigure(i, weight=weight, minsize=w)

    # ================================================================ Bindings
    def _bind_vm(self):
        # 綁 filtered_rows（非 monitor_rows）：VM 已套用篩選，View 只負責畫
        self.vm.bind("filtered_rows", self._on_rows)
        self.vm.bind("filter_summary", self._on_filter_summary)
        self.vm.bind("top_n", self._on_top_n)
        self.vm.bind("search_status", self._on_search_status)
        self.vm.bind("search_loading", self._on_search_loading)
        self.vm.bind("monitor_status", self._on_status)
        self.vm.bind("is_loading", self._on_loading)
        self.vm.bind("monitor_mode", self._on_monitor_mode)

    def _on_filter_summary(self, v):
        self.after(0, lambda: self.filter_count.configure(text=v or ""))

    def _do_search(self):
        self.vm.search(self.search_entry.get())

    def _clear_search(self):
        self.search_entry.delete(0, "end")
        self.vm.clear_search()

    def _on_search_status(self, v):
        self.after(0, lambda: self.search_status.configure(text=v or ""))

    def _on_search_loading(self, v):
        def _u():
            self.search_btn.configure(state="disabled" if v else "normal",
                                      text="搜尋中" if v else "搜尋")
        self.after(0, _u)

    def _on_topn_pick(self, choice):
        """'Top 50' → 50，交給 VM 重新載入。"""
        try:
            self.vm.set_top_n(int(str(choice).split()[-1]))
        except ValueError:
            pass
        # VM 可能因載入中而拒絕；拉回實際生效值以免選單與資料不符
        self.topn_menu.set(f"Top {self.vm.top_n}")

    def _on_top_n(self, v):
        # VM 端拒絕變更（載入中）時把下拉選單拉回實際值，避免顯示與資料不符
        self.after(0, lambda: self.topn_menu.set(f"Top {v}"))

    def _commit_param(self, key):
        """把輸入框的門檻值送進 VM；非數字則還原成目前生效值。"""
        ent = self._filter_entries.get(key)
        if ent is None:
            return
        try:
            val = float(ent.get().strip())
        except ValueError:
            cur = self.vm.filter_param(key)
            ent.delete(0, "end")
            ent.insert(0, _fmt_num(cur))
            return
        self.vm.set_filter_param(key, val)

    def _on_monitor_mode(self, on):
        def _u():
            if on:
                self.monitor_btn.configure(text="監控中", fg_color="#c0392b",
                                           hover_color="#a93226")
            else:
                self.monitor_btn.configure(text="監控", fg_color=self._btn_fg,
                                           hover_color=self._btn_hover)
            self._render(self._rows)   # 重繪以套用/移除可點擊
        self.after(0, _u)

    def _on_status(self, v):
        self.after(0, lambda: self.status_label.configure(text=v or ""))

    def _on_loading(self, v):
        def _u():
            if v:
                self.refresh_btn.configure(state="disabled", text="載入中...")
                self.topn_menu.configure(state="disabled")
            else:
                self.refresh_btn.configure(state="normal", text="刷新")
                self.topn_menu.configure(state="normal")
        self.after(0, _u)

    def _on_rows(self, rows):
        self.after(0, lambda: self._render(rows))

    # ================================================================ Render
    def _render(self, rows):
        for w in self._row_widgets:
            w.destroy()
        self._row_widgets = []
        self._rows = rows or []
        if not rows:
            return
        turns = [r.get("turnover_pct") or 0 for r in rows]
        self._turn_max = max([v for v in turns if v > 0] or [1.0])
        for idx, r in enumerate(rows, 1):
            if r.get("searched"):
                stripe = "#2a2416"        # 搜尋加入的列：暖色底，與排行區隔
            else:
                stripe = "#1d1e21" if idx % 2 == 0 else "transparent"
            rowf = ctk.CTkFrame(self.table, fg_color=stripe, corner_radius=4)
            rowf.grid(row=idx, column=0, columnspan=len(self.COLS),
                      sticky="ew", pady=1)
            for i, (_k, _t, w, _a, weight) in enumerate(self.COLS):
                rowf.grid_columnconfigure(i, weight=weight, minsize=w)
            if self.ROW_MIN_H:
                rowf.grid_rowconfigure(0, minsize=self.ROW_MIN_H)
            self._fill_row(rowf, idx, r)
            # 任何狀態皆可點列開監控彈窗（監控模式僅作視覺標示）
            self._bind_row_click(rowf, r)
            if self.ROW_HOVER:
                self._bind_row_hover(rowf, stripe)
            self._row_widgets.append(rowf)

    def _bind_row_click(self, rowf, r):
        """監控模式下：整列（含子元件）可點擊 → 開監控彈窗，游標改手形。"""
        def _open(_e=None):
            self._open_detail(r)
        rowf.configure(cursor="hand2")
        rowf.bind("<Button-1>", _open)
        # 遞迴綁定：兩行格 / 迷你橫條等巢狀元件點下去也要能開彈窗
        stack = list(rowf.winfo_children())
        while stack:
            child = stack.pop()
            stack.extend(child.winfo_children())
            try:
                child.configure(cursor="hand2")
            except Exception:
                pass
            child.bind("<Button-1>", _open)

    def _bind_row_hover(self, rowf, base_color):
        """滑鼠移入整列換底色。子元件的 Enter/Leave 也會觸發，故 Leave 時
        以游標實際所在的元件判斷是否真的離開這一列。"""
        def _inside(w):
            while w is not None:
                if w is rowf:
                    return True
                w = getattr(w, "master", None)
            return False

        def _enter(_e=None):
            rowf.configure(fg_color=self.ROW_HOVER)

        def _leave(_e=None):
            def _chk():
                try:
                    x, y = rowf.winfo_pointerxy()
                    w = rowf.winfo_containing(x, y)
                except Exception:  # noqa: BLE001
                    w = None
                if not _inside(w):
                    rowf.configure(fg_color=base_color)
            rowf.after(15, _chk)

        def _walk(w):
            yield w
            for ch in w.winfo_children():
                yield from _walk(ch)

        for w in _walk(rowf):
            w.bind("<Enter>", _enter, add="+")
            w.bind("<Leave>", _leave, add="+")

    def _open_detail(self, r):
        try:
            win = MonitorDetailWindow(
                self.winfo_toplevel(),
                stock_code=r["stock_code"], stock_name=r.get("stock_name", ""),
                market=r.get("market", ""), date=self.vm.data_date,
                ctx=self.vm.ctx, shioaji_svc=self.vm._sj)
            self._detail_windows = [w for w in self._detail_windows
                                    if w.winfo_exists()]
            self._detail_windows.append(win)
        except Exception as e:  # noqa: BLE001
            self.status_label.configure(text=f"開啟監控視窗失敗：{e}")

    def _stack(self, rowf, column, lines, anchor=None):
        """單格多行：lines 為 [(文字, 顏色[, 粗體[, 字級]])]，由上而下。

        anchor 明確指定時優先，否則依 ALIGN（未設定則靠右）。"""
        anchor = anchor or self.ALIGN or "e"
        cell = ctk.CTkFrame(rowf, fg_color="transparent")
        cell.grid(row=0, column=column, sticky="ew", padx=3, pady=2)
        for ln in lines:
            text, clr = ln[0], ln[1]
            bold = len(ln) > 2 and ln[2]
            size = ln[3] if len(ln) > 3 else 12
            ctk.CTkLabel(
                cell, text=text, text_color=clr, height=16, anchor=anchor,
                font=ctk.CTkFont(size=size, weight="bold" if bold else "normal")
            ).pack(side="top", fill="x")
        return cell

    def _fill_bar(self, rowf, column, text, value, vmax, clr, bar_clr=None):
        """數值格：上數字（粗）、下迷你橫條（value/vmax，由右往左長）。"""
        cell = ctk.CTkFrame(rowf, fg_color="transparent")
        cell.grid(row=0, column=column, sticky="ew", padx=3, pady=2)
        ctk.CTkLabel(cell, text=text, text_color=clr, height=18, anchor="e",
                     font=ctk.CTkFont(size=12, weight="bold")).pack(
            side="top", fill="x")
        # width 只是請求寬（CTkFrame 預設 200 會撐開欄位），實際由 fill="x" 撐滿
        track = ctk.CTkFrame(cell, fg_color="#2e3036", height=4, width=40,
                             corner_radius=2)
        track.pack(side="top", fill="x", pady=(2, 0))
        frac = max(0.04, min(1.0, abs(value) / (vmax or 1.0)))
        ctk.CTkFrame(track, fg_color=bar_clr or clr, height=4,
                     corner_radius=2).place(
            relx=1.0, rely=0, anchor="ne", relwidth=frac, relheight=1.0)
        return cell

    def _build_tier_legend(self):
        """表格上方的周轉率分級圖例。"""
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=22, pady=(0, 6))
        ctk.CTkLabel(bar, text="周轉率分級", text_color="#8a8a8e",
                     font=ctk.CTkFont(size=11, weight="bold")).pack(
            side="left", padx=(0, 8))
        prev = None
        for lo, name, fg, bg in TURN_TIERS:
            rng = (f"≥{lo:g}%" if prev is None
                   else f"<{prev:g}%" if lo == 0 else f"{lo:g}–{prev:g}%")
            ctk.CTkLabel(bar, text=name, width=34, height=18, corner_radius=4,
                         fg_color=bg, text_color=fg,
                         font=ctk.CTkFont(size=11, weight="bold")).pack(
                side="left")
            ctk.CTkLabel(bar, text=rng, text_color="#7a7a7e",
                         font=ctk.CTkFont(size=11)).pack(
                side="left", padx=(4, 12))
            prev = lo

    def _fill_turn_tier(self, rowf, column, turn):
        """周轉率格：上數值（分級色、粗）、下分級徽章。"""
        name, fg, bg = turnover_tier(turn)
        cell = ctk.CTkFrame(rowf, fg_color="transparent")
        cell.grid(row=0, column=column, sticky="ew", padx=3, pady=2)
        ctk.CTkLabel(cell, text=f"{turn:.2f}", text_color=fg, height=18,
                     anchor="e",
                     font=ctk.CTkFont(size=12, weight="bold")).pack(
            side="top", fill="x")
        ctk.CTkLabel(cell, text=name, width=30, height=14, corner_radius=4,
                     fg_color=bg, text_color=fg,
                     font=ctk.CTkFont(size=10, weight="bold")).pack(
            side="top", anchor="e")
        return cell

    def _fill_tech(self, rowf, col, r):
        """MA斜率 / 布林位階 同格兩行（上斜率、下布林）。"""
        sl = r.get("ma_slope")
        bb = r.get("bb_pos")
        stale = r.get("price_stale")
        star = "*" if stale else ""    # 價格資料過期：暗色＋*
        if sl is None:
            st = ("—", "#6a6a6a")
        elif stale:
            st = (f"{sl:+.2f}{star}", "#6a6a6a")
        else:
            st = (f"{sl:+.2f}",
                  cs.RED if sl > 0 else cs.GREEN if sl < 0 else cs.FLAT)
        if bb is None:
            bt = ("—", "#6a6a6a")
        elif stale:
            bt = (f"{bb:+.0f}{star}", "#6a6a6a")
        else:
            bt = (f"{bb:+.0f}",
                  cs.RED if bb >= 8 else cs.GREEN if bb <= -8 else cs.TXT,
                  abs(bb) >= 8)
        self._stack(rowf, col["tech"], [st, bt])

    def _fill_extra(self, rowf, col, r):
        """子類別額外欄位（基底無）。"""

    def _fill_row(self, rowf, idx, r):
        col = {c[0]: i for i, c in enumerate(self.COLS)}
        self._fill_extra(rowf, col, r)

        def lbl(key, text, clr, anc="e", bold=False, size=12):
            if key not in col:      # 合併 / 隱藏掉的欄位
                return
            if self.ALIGN and key not in self.ALIGN_KEEP:
                anc = self.ALIGN
            ctk.CTkLabel(
                rowf, text=text, text_color=clr,
                font=ctk.CTkFont(size=size, weight="bold" if bold else "normal"),
                anchor=("center" if anc == "center"
                        else "e" if anc == "e" else "w")).grid(
                row=0, column=col[key], sticky="ew", padx=3, pady=2)

        # 隔日多空建議：箭頭 + 分數（強度色）直接標在同一格
        nd = r.get("nd_bias")
        nds = _ND_STYLE.get(nd)
        if nds:
            sc = r.get("nd_score")
            txt = f"{nds[0]}{sc:+d}" if sc is not None else nds[0]
            lbl("nd", txt, nds[1], "center", bold=True)
        else:
            lbl("nd", "", "#6a6a6a", "center")
        # 搜尋列不在排行內，沒有名次 → 以放大鏡標示
        if r.get("searched"):
            lbl("rank", "🔍", cs.AMBER, "center")
        else:
            lbl("rank", str(r.get("rank", idx)), "#7a7a7e", "center")
        # 市場徽章
        mkt = r.get("market", "")
        m = _MKT_STYLE.get(mkt)
        if m:
            ctk.CTkLabel(rowf, text=m[0], width=20, height=18, corner_radius=4,
                         fg_color=m[1], text_color="#ffffff",
                         font=ctk.CTkFont(size=10, weight="bold")).grid(
                row=0, column=col["mkt"], padx=3, pady=2,
                sticky={"center": ""}.get(self.ALIGN, self.ALIGN or ""))
        lbl("code", r["stock_code"], "#d4d4d4", "center")
        lbl("name", r["stock_name"], "#e6e6e6", "w")
        if "stock" in col:          # 代碼/名稱合併欄：上代碼、下名稱（粗）
            self._stack(rowf, col["stock"],
                        [(r["stock_code"], "#d4d4d4"),
                         (r.get("stock_name", ""), "#e6e6e6", True)],
                        anchor="w")
        if "tech" in col:
            self._fill_tech(rowf, col, r)
        # 收盤（漲跌符號+色）
        chg = r.get("change")
        if chg is None or chg == 0:
            cclr, arrow = cs.FLAT, ""
        elif chg > 0:
            cclr, arrow = cs.RED, "▲"
        else:
            cclr, arrow = cs.GREEN, "▼"
        cp = r.get("change_pct")
        if self.CELL_WRAP and "close" in col and cp is not None:
            # 兩行：上收盤價（粗）、下漲跌幅%（小字）
            self._stack(rowf, col["close"],
                        [(f"{arrow}{r['close']:,.2f}", cclr, True),
                         (f"{cp:+.2f}%", cclr, False, 11)])
        else:
            lbl("close", f"{arrow}{r['close']:,.2f}", cclr, "e", bold=True)
        lbl("vol", f"{r['volume_lots']:,}", "#c7c7cc", "e")
        turn = r.get("turnover_pct")
        if turn is None:        # 無集保股數（新股/ETF）→ 周轉率不可得
            lbl("turn", "—", "#6a6a6a", "e")
        elif self.TURN_TIER and "turn" in col:
            self._fill_turn_tier(rowf, col["turn"], turn)
        elif self.TURN_BAR and "turn" in col:
            hot = turn >= 20
            self._fill_bar(rowf, col["turn"], f"{turn:.2f}", turn,
                           getattr(self, "_turn_max", turn),
                           cs.RED if hot else cs.TXT,
                           cs.RED if hot else "#6f7480")
        else:
            lbl("turn", f"{turn:.2f}", cs.RED if turn >= 20 else cs.TXT, "e",
                bold=True)
        amp = r.get("amp5")
        lbl("amp", f"{amp:.2f}" if amp is not None else "—", "#b0a17a", "e")
        # 短沖 / 隔日沖分點當日買入量佔成交量比（風格取自 BrokerStockProfile）
        ss = r.get("short_buy_share")
        fs = r.get("flip_buy_share")
        if ss is None and fs is None:
            lbl("mf", "—", "#6a6a6a", "e")      # 該股尚未計算分點風格
        elif self.CELL_WRAP and "mf" in col:
            # 同一格兩行：上短沖（藍）、下隔日沖（紅），佔比高者粗體
            def _ln(tag, val, clr):
                if val is None:
                    return (f"{tag} —", "#6a6a6a")
                return (f"{tag} {val:.1f}", clr if val > 0 else "#5a5a5e",
                        val >= _SHARE_STRONG)
            self._stack(rowf, col["mf"], [_ln("短", ss, "#42a5f5"),
                                          _ln("隔", fs, "#ef5350")])
        else:
            cell = ctk.CTkFrame(rowf, fg_color="transparent")
            cell.grid(row=0, column=col["mf"],
                      sticky={"center": ""}.get(self.ALIGN, self.ALIGN or "e"),
                      padx=4, pady=2)
            # 隔日沖佔比越高＝隔日賣壓越重，故給紅色警示；短沖藍色中性
            for val, clr in ((ss, "#42a5f5"), (fs, "#ef5350")):
                if val is None:
                    continue
                strong = val >= _SHARE_STRONG
                ctk.CTkLabel(
                    cell, text=f"{val:.1f}",
                    text_color=clr if val > 0 else "#5a5a5e",
                    font=ctk.CTkFont(size=12,
                                     weight="bold" if strong else "normal"),
                    anchor="e", width=42).pack(side="left")
        # 外資：買賣超淨額（張，正買超紅／負賣超綠）
        fn = r.get("foreign_lots")
        if fn is None:
            lbl("foreign", "—", "#6a6a6a", "e")
        else:
            fclr = cs.RED if fn > 0 else cs.GREEN if fn < 0 else cs.FLAT
            lbl("foreign", f"{fn:+,}", fclr, "e")
        # 自營/避險：自營商自行 / 避險 買賣超淨額（張，正買超負賣超）
        sn = r.get("dealer_self_lots")
        hn = r.get("dealer_hedge_lots")
        if sn is None and hn is None:
            lbl("dealer", "—", "#6a6a6a", "e")
        else:
            hv = hn or 0
            dclr = cs.RED if hv > 0 else cs.GREEN if hv < 0 else cs.FLAT
            if self.CELL_WRAP and "dealer" in col:
                # 兩行：上自營、下避險，各自依正負上色
                sv = sn or 0
                sclr = cs.RED if sv > 0 else cs.GREEN if sv < 0 else cs.FLAT
                self._stack(rowf, col["dealer"],
                            [(f"{sv:+,}", sclr), (f"{hv:+,}", dclr)])
            else:
                lbl("dealer", f"{sn or 0:+,}/{hn or 0:+,}", dclr, "e")
        # MA 斜率（價格資料過期時以暗色＋*標示，避免誤讀成當日）
        stale = r.get("price_stale")
        sl = r.get("ma_slope")
        if sl is None:
            lbl("slope", "—", "#6a6a6a", "e")
        elif stale:
            lbl("slope", f"{sl:+.2f}*", "#6a6a6a", "e")
        else:
            sclr = cs.RED if sl > 0 else cs.GREEN if sl < 0 else cs.FLAT
            lbl("slope", f"{sl:+.2f}", sclr, "e")
        # 主力買賣超（前15家淨，張）：正買超紅、負賣超綠
        mn = r.get("main_net_lots")
        if mn is None:
            lbl("mnet", "—", "#6a6a6a", "e")
        else:
            mclr = cs.RED if mn > 0 else cs.GREEN if mn < 0 else cs.FLAT
            lbl("mnet", f"{mn:+,}", mclr, "e", bold=abs(mn) >= 1000)
        # 主力集中度%：正=籌碼集中買方紅、負=集中賣方綠
        cc = r.get("concentration")
        if cc is None:
            lbl("conc", "—", "#6a6a6a", "e")
        else:
            cclr2 = cs.RED if cc > 0 else cs.GREEN if cc < 0 else cs.FLAT
            lbl("conc", f"{cc:+.2f}", cclr2, "e", bold=abs(cc) >= 10)
        # 主力均價：集中度負(賣超為主)→賣均價(綠)；否則→買均價(紅)
        # 取值與篩選條件共用 main_cost()，確保兩邊判斷一致
        mc, mc_is_buy = main_cost(r)
        mcclr = cs.RED if mc_is_buy else cs.GREEN
        if mc is None:
            lbl("mcost", "—", "#6a6a6a", "e")
        else:
            lbl("mcost", f"{mc:,.2f}", mcclr, "e")
        # 布林位階
        bb = r.get("bb_pos")
        if bb is None:
            lbl("bb", "—", "#6a6a6a", "e")
        elif stale:
            lbl("bb", f"{bb:+.0f}*", "#6a6a6a", "e")
        else:
            bclr = (cs.RED if bb >= 8 else cs.GREEN if bb <= -8 else cs.TXT)
            lbl("bb", f"{bb:+.0f}", bclr, "e", bold=abs(bb) >= 8)
        # 葛蘭碧八大法則（徽章：買進紅/賣出綠/觀望灰 + 法則名）
        g = r.get("granville")
        if g and g.get("signal") and stale:
            # 月線/布林全部建立在過期價格上，訊號不可用，直接標示而非照常顯示
            sep = "\n" if self.GRAN_WRAP else " "
            lbl("gran", f"價格資料至{sep}{stale[5:]}", "#6a6a6a", "center")
        elif g and g.get("signal"):
            gs = _GRAN_BADGE.get(g["color"], ("#8a8a8e", "#1a1a1c"))
            no = g.get("rule_no") or 0
            sep = "\n" if self.GRAN_WRAP else "·"
            txt = (f"{g['signal']}{sep}{g.get('rule_name', '')}" if no
                   else g["signal"])
            ctk.CTkLabel(rowf, text=txt, height=self.GRAN_BADGE_H,
                         corner_radius=6,
                         fg_color=gs[0], text_color=gs[1],
                         font=ctk.CTkFont(size=10, weight="bold")).grid(
                row=0, column=col["gran"], sticky="ew", padx=4, pady=2)
        else:
            lbl("gran", "—", "#6a6a6a", "center")
        # 量增減%：當日成交量較前一交易日（正=量增紅、負=量縮綠）
        vc = r.get("vol_chg_pct")
        if vc is None:
            lbl("volchg", "—", "#6a6a6a", "e")
        else:
            vclr = cs.RED if vc > 0 else cs.GREEN if vc < 0 else cs.FLAT
            lbl("volchg", f"{vc:+.0f}%", vclr, "e", bold=abs(vc) >= 50)
        # 同類股漲跌（合併）：平均漲跌幅% + (上漲家數/總家數)
        av = r.get("peer_avg_chg")
        up = r.get("peer_up")
        total = r.get("peer_total")
        if av is None and (up is None or total is None):
            lbl("peer", "—", "#6a6a6a", "e")
        else:
            aclr = (cs.RED if (av or 0) > 0 else cs.GREEN if (av or 0) < 0
                    else cs.FLAT)
            avs = f"{av:+.2f}%" if av is not None else "—"
            cnt = f"({up}/{total})" if up is not None and total is not None \
                else ""
            if self.CELL_WRAP and "peer" in col and cnt:
                self._stack(rowf, col["peer"],
                            [(avs, aclr), (cnt, "#8a8a8e")])
            else:
                lbl("peer", f"{avs} {cnt}".strip(), aclr, "e")
