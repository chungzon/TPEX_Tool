"""TurnoverMonitorService — 高周轉率監控：沿用周轉率排行，逐檔加籌碼/技術欄位。

在 turnover_service 的排行基礎上，對每檔補：
- 主力型態：近期分點淨買中，隔日沖分點(隔) vs 波段分點(波) 誰主導 → 波段 / 隔日沖 / 混合。
- 均線斜率：MA20 斜率 %（越線動能），重用 strategy_eval._price_metrics.slope。
- 布林位階：K 棒在布林通道相對位置（−10~+10，突破可超出），._price_metrics.rank_pos。

價格歷史取自 DB StockDailySummary（OHLC 可靠）；分點取自 BrokerDailyStats。
無資料（未下載/未爬）之欄位以 None 表示，UI 顯示「—」。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from services import broker_tags as bt
from services.strategy_eval_service import _price_metrics

log = logging.getLogger(__name__)

MF_SWING = "波段"
MF_FLIP = "隔日沖"
MF_MIXED = "混合"

# 分點風格（與 broker_profile_service 同一套字面值，避免 import 循環）
STYLE_SHORT = "短沖"
STYLE_FLIP = "隔日沖"

_MA_PERIOD = 20        # 均線扣抵基準（月線）

# 隔日沖主力型態偵測參數
_FLIP_TOPN = 10            # 當日買超前 N 分點納入判斷
_FLIP_HIST_DAYS = 90      # 歷史回溯日曆天（≈60 交易日）
_FLIP_SCORE_TH = 0.5     # 買超量在隔1~2交易日被賣超回補比例 ≥ 此值 → 隔日沖型
_FLIP_MIN_EVENTS = 3     # 買超事件數不足 → 樣本不足，改用 broker_tags 清單
_FLIP_RATIO_HI = 0.6     # 前10隔日沖買超佔比 ≥ → 隔日沖
_FLIP_RATIO_LO = 0.4     # ≤ → 波段；中間 → 混合

_CONC_TOPN = 15          # 主力集中度取買/賣超各前 N 家
_FLIP_SHARE_BEARISH = 3.0  # 隔日沖分點買入佔成交量 ≥ 此(%) → 隔日賣壓訊號


def main_cost(r: dict) -> tuple[float | None, bool]:
    """表格「主力均價」欄的顯示值。回 (價格, 是否為買均價)。

    集中度為負（賣超主導）→ 取主力賣均價；否則 → 主力買均價。
    篩選與繪表共用此函式，避免兩邊各判一次而標準不一致。無資料回 (None, True)。
    """
    cc = r.get("concentration")
    if cc is not None and cc < 0:
        return r.get("main_sell_cost"), False
    return r.get("main_buy_cost"), True


def _gt(a, b) -> bool:
    """a > b；任一為 None 回 False（缺值無法驗證條件，一律視為不通過）。"""
    return a is not None and b is not None and a > b


def net_buy_ratio(r: dict) -> float | None:
    """(外資淨 + 主力淨) ÷ 當日成交量 ×100。三者單位皆為張，故可直接相除。

    正值＝合計買超佔量比重，負值＝合計賣超。任一欄缺值或成交量為 0 回 None。
    """
    f = r.get("foreign_lots")
    m = r.get("main_net_lots")
    v = r.get("volume_lots")
    if f is None or m is None or not v:
        return None
    return (f + m) / v * 100


def _f_cost_gt_close(r: dict, _v) -> bool:
    return _gt(main_cost(r)[0], r.get("close"))


def _f_net_buy_ratio(r: dict, v) -> bool:
    ratio = net_buy_ratio(r)
    return ratio is not None and v is not None and ratio >= v


# 篩選條件註冊表。每筆為 dict：
#   key     內部識別碼
#   label   勾選框文字
#   suffix  參數輸入框後的單位文字（無參數條件留空）
#   desc    說明（供未來 tooltip / 文件用）
#   fn      判斷函式 fn(row, value) -> bool；value 為參數值，無參數條件收到 None
#   default 參數預設值；None 代表此條件不帶輸入框
# 多條件取交集（AND）。新增條件在此加一筆即可，UI 與 VM 會自動帶出。
MONITOR_FILTERS: list[dict] = [
    {"key": "cost_gt_close",
     "label": "主力均價 > 收盤",
     "suffix": "",
     "desc": "主力均價高於收盤價，即主力帳面成本被套牢"
             "（集中度為負時比賣均價，與「主力均價」欄同源）",
     "fn": _f_cost_gt_close,
     "default": None},
    {"key": "net_buy_ratio",
     "label": "外資+主力買超佔成交量 ≥",
     "suffix": "%",
     "desc": "(外資買賣超 + 主力買賣超) ÷ 當日成交量，三者皆為張；"
             "衡量當日籌碼被外資與主力吃走的比重",
     "fn": _f_net_buy_ratio,
     "default": 5.0},
]


def filter_default(key: str):
    """取某條件的參數預設值；無此條件或不帶參數回 None。"""
    for f in MONITOR_FILTERS:
        if f["key"] == key:
            return f.get("default")
    return None


def apply_filters(rows: list[dict], keys, params: dict | None = None
                  ) -> list[dict]:
    """依 keys（已勾選條件）取交集過濾 rows。keys 為空則原樣回傳。

    params: {key: 參數值}，未提供者退回該條件的 default。
    """
    if not keys:
        return list(rows or [])
    params = params or {}
    sel = [f for f in MONITOR_FILTERS if f["key"] in keys]
    if not sel:
        return list(rows or [])
    return [
        r for r in (rows or [])
        if all(f["fn"](r, params.get(f["key"], f.get("default")))
               for f in sel)
    ]


def score_next_day_bias(r: dict) -> None:
    """依現有技術/籌碼欄位算隔日多空傾向。就地設 r['nd_score']、r['nd_bias']。

    每項訊號 +1(偏多)/−1(偏空)，加總：≥+3 強多、+1~2 弱多、−1~2 弱空、
    ≤−3 強空、0 中性。四類訊號：主力籌碼 / 外資自營 / 趨勢量價 / 隔日沖型態。
    欄位缺值該項略過（不計分）。
    """
    score = 0
    # 1) 主力籌碼：主力買賣超 + 集中度（同號加成）
    mn = r.get("main_net_lots")
    cc = r.get("concentration")
    if mn is not None:
        score += 1 if mn > 0 else -1 if mn < 0 else 0
    if cc is not None:
        score += 1 if cc > 0 else -1 if cc < 0 else 0
    # 2) 外資 / 自營
    fl = r.get("foreign_lots")
    ds = r.get("dealer_self_lots")
    if fl is not None:
        score += 1 if fl > 0 else -1 if fl < 0 else 0
    if ds is not None:
        score += 1 if ds > 0 else -1 if ds < 0 else 0
    # 3) 趨勢 / 量價：MA斜率、當日漲跌×量增減
    sl = r.get("ma_slope")
    if sl is not None:
        score += 1 if sl > 0 else -1 if sl < 0 else 0
    chg = r.get("change")
    vc = r.get("vol_chg_pct")
    if chg is not None and vc is not None:
        # 放量上漲=偏多、放量下跌=偏空；縮量不加分
        if vc > 0:
            score += 1 if chg > 0 else -1 if chg < 0 else 0
    # 4) 短線籌碼：隔日沖分點買得多 → 隔日有回補賣壓，偏空。
    #    （原本以「波段 +1 / 隔日沖 −1」計分；主力型態欄改為短沖/隔日沖買入
    #     佔比後不再逐檔判定波段，故只保留隔日沖的負向訊號。）
    fs = r.get("flip_buy_share")
    if fs is not None and fs >= _FLIP_SHARE_BEARISH:
        score -= 1
    r["nd_score"] = score
    if score >= 3:
        r["nd_bias"] = "強多"
    elif score >= 1:
        r["nd_bias"] = "弱多"
    elif score <= -3:
        r["nd_bias"] = "強空"
    elif score <= -1:
        r["nd_bias"] = "弱空"
    else:
        r["nd_bias"] = "中性"


def concentration_for_rows(db, rows: list[dict], rank_date: str) -> None:
    """就地為每列算當日主力買賣超(張) + 集中度% + 主力買超均價。

    主力買賣超 = 買超前15家淨買 + 賣超前15家淨賣（負），單位張。
    集中度% = 主力買賣超張數 / 當日成交量(張) × 100（沿用分點分析頁公式）。
    主力買超均價 = 買超前15家的（買進均價 × 買進量）加權平均。
    net_volume 單位為股，總量以區間量估。db 需已 connect。
    """
    day = _to_dash(rank_date)
    for r in rows:
        r.setdefault("main_net_lots", None)
        r.setdefault("concentration", None)
        r.setdefault("main_buy_cost", None)
        r.setdefault("main_sell_cost", None)
        code = r["stock_code"]
        # 優先用 classify_flip_for_rows 已查的當日分點，避免重複查詢
        brokers = r.pop("_today_brokers", None)
        if brokers is None:
            try:
                brokers = db.get_all_brokers_daily(code, day, day)
            except Exception as e:  # noqa: BLE001
                log.warning("concentration brokers failed %s: %s", code, e)
                continue
        if not brokers:
            continue
        # 分點彙總（同名合併）：淨額 + 買/賣量 + 買/賣金額（供加權均價），單位股
        net_by: dict[str, int] = {}
        buyvol_by: dict[str, int] = {}
        buycost_by: dict[str, float] = {}
        sellvol_by: dict[str, int] = {}
        sellcost_by: dict[str, float] = {}
        total_vol = 0
        for b in brokers:
            name = b["broker_name"]
            nv = b.get("net_volume")
            if nv is None:
                nv = (b.get("buy_volume") or 0) - (b.get("sell_volume") or 0)
            net_by[name] = net_by.get(name, 0) + nv
            bv = b.get("buy_volume") or 0
            abp = b.get("avg_buy_price")
            if bv > 0 and abp not in (None, ""):
                buyvol_by[name] = buyvol_by.get(name, 0) + bv
                buycost_by[name] = buycost_by.get(name, 0.0) + float(abp) * bv
            sv = b.get("sell_volume") or 0
            asp = b.get("avg_sell_price")
            if sv > 0 and asp not in (None, ""):
                sellvol_by[name] = sellvol_by.get(name, 0) + sv
                sellcost_by[name] = sellcost_by.get(name, 0.0) + float(asp) * sv
            total_vol = _numf(b.get("total_volume")) or total_vol
        buyers = sorted((v for v in net_by.values() if v > 0), reverse=True)
        sellers = sorted(v for v in net_by.values() if v < 0)
        main_net = sum(buyers[:_CONC_TOPN]) + sum(sellers[:_CONC_TOPN])  # 股
        r["main_net_lots"] = round(main_net / 1000)
        # total_vol 為股；集中度 = 主力淨(股) / 成交量(股) × 100
        if total_vol > 0:
            r["concentration"] = round(main_net / total_vol * 100, 2)
        # 主力買超均價：買超前15家（淨買>0）以買進量加權買進均價
        top_buy_names = sorted(
            (n for n, v in net_by.items() if v > 0),
            key=lambda n: net_by[n], reverse=True)[:_CONC_TOPN]
        bcost = sum(buycost_by.get(n, 0.0) for n in top_buy_names)
        bqty = sum(buyvol_by.get(n, 0) for n in top_buy_names)
        if bqty > 0:
            r["main_buy_cost"] = round(bcost / bqty, 2)
        # 主力賣超均價：賣超前15家（淨賣<0）以賣出量加權賣出均價
        top_sell_names = sorted(
            (n for n, v in net_by.items() if v < 0),
            key=lambda n: net_by[n])[:_CONC_TOPN]
        scost = sum(sellcost_by.get(n, 0.0) for n in top_sell_names)
        sqty = sum(sellvol_by.get(n, 0) for n in top_sell_names)
        if sqty > 0:
            r["main_sell_cost"] = round(scost / sqty, 2)


def _flip_score(daily: list[dict]) -> tuple[float, int]:
    """單一分點的隔日沖分數：買超量在隔 1~2 交易日被賣超回補的比例。

    daily：該分點跨股日級明細。依股票分組，各股按日序用佇列比對——當日賣超
    回補其前 1~2 交易日內尚未回補的買超。回 (score, buy_events)：
    score = 回補量 / 總買超量（越高越像隔日沖），buy_events = 買超事件數。
    """
    from collections import defaultdict
    by_stock: dict[str, list[dict]] = defaultdict(list)
    for d in daily:
        by_stock[d["stock_code"]].append(d)
    total_buy = 0
    covered = 0
    events = 0
    for _code, srows in by_stock.items():
        srows.sort(key=lambda x: x["trade_date"])
        pending: list[list] = []      # [[day_idx, remaining_buy], ...]
        for i, row in enumerate(srows):
            net = row["net_volume"] or 0
            # 先用當日賣超回補前 1~2 日內的買超
            sell_avail = -net if net < 0 else 0
            pending = [p for p in pending if i - p[0] <= 2]   # 清過期
            k = 0
            while sell_avail > 0 and k < len(pending):
                bi, rem = pending[k]
                take = min(rem, sell_avail)
                covered += take
                sell_avail -= take
                pending[k][1] = rem - take
                if pending[k][1] <= 0:
                    pending.pop(k)
                else:
                    k += 1
            # 當日買超入列（等待後續日回補）
            if net > 0:
                total_buy += net
                events += 1
                pending.append([i, net])
    score = (covered / total_buy) if total_buy > 0 else 0.0
    return score, events


def _broker_flip_score(daily: list[dict], tag_fallback: float) -> float:
    """分點隔日沖傾向分數 0~1：歷史樣本足 → 用隔日反向時序分數；
    不足 → 用 broker_tags 清單（隔日沖=1.0，否則 0.0）。"""
    score, events = _flip_score(daily)
    if events >= _FLIP_MIN_EVENTS:
        return score
    return tag_fallback


def flip_buy_share_for_rows(db, rows: list[dict], rank_date: str) -> None:
    """就地算「短沖 / 隔日沖分點當日買入量佔成交量比」(%)。

    風格取自 BrokerStockProfile（系統設定頁批次計算），不在這裡即時判定 ——
    舊版 classify_flip_for_rows 每次載入都要回掃 60 個交易日的分點歷史，
    既慢又與落地的風格表各判一套、可能不一致。

    分母用排行列上的 `volume_lots`（來自每日行情 API，單位張且可靠），
    不用 StockDailySummary.total_volume —— 後者單位因來源而異
    （爬蟲＝張×2、補資料＝股），相除會得到錯誤比例。

    設 r['short_buy_share']、r['flip_buy_share']（%，無資料為 None），
    並快取 r['_today_brokers'] 供 concentration_for_rows 重用。
    """
    day = _to_dash(rank_date)
    for r in rows:
        r.setdefault("short_buy_share", None)
        r.setdefault("flip_buy_share", None)
        code = r["stock_code"]
        try:
            brokers = db.get_all_brokers_daily(code, day, day)
        except Exception as e:  # noqa: BLE001
            log.warning("flip share brokers failed %s: %s", code, e)
            continue
        r["_today_brokers"] = brokers      # 快取供 concentration_for_rows
        if not brokers:
            continue
        try:
            styles = db.get_broker_style_map(code)
        except Exception as e:  # noqa: BLE001
            log.warning("style map failed %s: %s", code, e)
            continue
        if not styles:
            continue          # 該股尚未計算風格 → 維持 None，UI 顯示「—」
        lots = r.get("volume_lots") or 0
        if lots <= 0:
            continue
        short_buy = flip_buy = 0
        for b in brokers:
            st = styles.get(b.get("broker_name", ""))
            if st == STYLE_SHORT:
                short_buy += b.get("buy_volume") or 0
            elif st == STYLE_FLIP:
                flip_buy += b.get("buy_volume") or 0
        r["short_buy_share"] = round(short_buy / 1000 / lots * 100, 2)
        r["flip_buy_share"] = round(flip_buy / 1000 / lots * 100, 2)


def classify_flip_for_rows(db, rows: list[dict], rank_date: str) -> None:
    """就地為每列算主力型態（波段/隔日沖/混合）+ 加權隔日沖買超佔比。

    1. 各股取當日買超前 _FLIP_TOPN 分點；
    2. 批次查這些分點近 _FLIP_HIST_DAYS（≈60交易日、不含當日）在「這批高周轉股」
       的歷史，以隔日反向時序算每分點隔日沖傾向分數（樣本不足才用 broker_tags）；
    3. 每股：flip_ratio = Σ(分點買超 × 分點分數) / Σ分點買超 → 型態標籤。
    db 需已 connect。設 r['main_force']、r['mf_ratio']、r['flip_ratio']。
    """
    from collections import defaultdict
    from datetime import datetime, timedelta
    for r in rows:
        r.setdefault("main_force", None)
        r.setdefault("mf_ratio", None)
        r.setdefault("flip_ratio", None)
    try:
        end_dt = datetime.strptime(rank_date, "%Y%m%d")
    except (ValueError, TypeError):
        end_dt = datetime.now()
    day = _to_dash(rank_date)
    hist_start = (end_dt - timedelta(days=_FLIP_HIST_DAYS)).strftime("%Y-%m-%d")
    hist_end = (end_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    stock_codes = sorted({r["stock_code"] for r in rows})

    # 第一遍：各股當日買超前 N 分點
    candidates: set[str] = set()
    per_stock_top: dict[str, list[dict]] = {}
    for r in rows:
        code = r["stock_code"]
        try:
            today = db.get_all_brokers_daily(code, day, day)
        except Exception as e:  # noqa: BLE001
            log.warning("flip top brokers failed %s: %s", code, e)
            today = []
        r["_today_brokers"] = today      # 快取供 concentration_for_rows 重用
        top = sorted((b for b in today if (b.get("net_volume") or 0) > 0),
                     key=lambda b: b["net_volume"], reverse=True)[:_FLIP_TOPN]
        per_stock_top[code] = top
        candidates.update(b["broker_code"] for b in top)

    # 批次查候選分點近 60 交易日歷史（限縮這批高周轉股、不含當日）
    by_broker: dict[str, list[dict]] = defaultdict(list)
    try:
        hist = db.get_brokers_daily_multi(sorted(candidates), hist_start,
                                          hist_end, stock_codes=stock_codes)
        for h in hist:
            by_broker[h["broker_code"]].append(h)
    except Exception as e:  # noqa: BLE001
        log.warning("flip history query failed: %s", e)

    # 每分點隔日沖傾向分數（快取）
    score_of: dict[str, float] = {}
    for bcode, drows in by_broker.items():
        name = drows[0]["broker_name"]
        tag_fb = 1.0 if bt.TAG_NEXT in bt.get_broker_tags(name) else 0.0
        score_of[bcode] = _broker_flip_score(drows, tag_fb)

    # 第二遍：每股加權隔日沖佔比 → 型態
    for r in rows:
        top = per_stock_top.get(r["stock_code"], [])
        total = sum(b["net_volume"] for b in top)
        if total <= 0:
            continue
        weighted = 0.0
        for b in top:
            bcode = b["broker_code"]
            sc = score_of.get(bcode)
            if sc is None:      # 無歷史 → 用清單
                sc = 1.0 if bt.TAG_NEXT in bt.get_broker_tags(
                    b["broker_name"]) else 0.0
            weighted += b["net_volume"] * sc
        ratio = weighted / total
        r["flip_ratio"] = round(ratio, 3)
        r["mf_ratio"] = round(ratio, 3)
        if ratio >= _FLIP_RATIO_HI:
            r["main_force"] = MF_FLIP
        elif ratio <= _FLIP_RATIO_LO:
            r["main_force"] = MF_SWING
        else:
            r["main_force"] = MF_MIXED


def _to_dash(yyyymmdd: str) -> str:
    return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"


def _numf(v) -> float:
    try:
        return float(str(v).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


def classify_main_force(broker_rows: list[dict]) -> tuple[str | None, float | None]:
    """依區間分點淨買，判定主力為波段 or 隔日沖。

    只看有明確標記的分點：隔日沖(TAG_NEXT) 對 波段(TAG_SWING)，取淨買加權比重。
    回 (型態, 隔日沖佔比)。皆無標記淨買 → (None, None)。
    """
    net_by: dict[str, int] = defaultdict(int)
    for r in broker_rows:
        name = r.get("broker_name", "")
        net = r.get("net_volume")
        if net is None:
            net = (r.get("buy_volume") or 0) - (r.get("sell_volume") or 0)
        net_by[name] += net
    flip = swing = 0
    for name, net in net_by.items():
        if net <= 0:
            continue
        tags = bt.get_broker_tags(name)
        if bt.TAG_NEXT in tags:
            flip += net
        elif bt.TAG_SWING in tags:
            swing += net
    total = flip + swing
    if total <= 0:
        return None, None
    ratio = flip / total
    if ratio >= 0.6:
        return MF_FLIP, ratio
    if ratio <= 0.4:
        return MF_SWING, ratio
    return MF_MIXED, ratio


def enrich_rows(db, rows: list[dict], rank_date: str,
                price_days: int = 90, broker_days: int = 15) -> list[dict]:
    """對周轉率排行每列補主力型態 / 均線斜率 / 布林位階（就地並回傳）。

    db 需已 connect。rank_date 為 yyyymmdd。
    """
    if not rows:
        return rows
    try:
        end_dt = datetime.strptime(rank_date, "%Y%m%d")
    except (ValueError, TypeError):
        end_dt = datetime.now()
    end = end_dt.strftime("%Y-%m-%d")
    price_start = (end_dt - timedelta(days=price_days)).strftime("%Y-%m-%d")
    broker_start = (end_dt - timedelta(days=broker_days)).strftime("%Y-%m-%d")

    for r in rows:
        code = r["stock_code"]
        # 技術面
        r["ma_slope"] = None
        r["bb_pos"] = None
        r["bias20"] = None          # 20 日乖離率%（(收盤-MA20)/MA20×100）
        r["price_stale"] = None     # DB 最新有效價格日（非資料日時代表資料過期）
        r["granville"] = None       # 葛蘭碧八大法則買賣點
        # 量增減% 由 turnover_service 以行情視窗算好（API 來源），此處不覆寫
        try:
            prices = db.get_stock_prices(code, price_start, end)
            # _price_metrics 遇任一 close 為 null 會整個回 None，先濾掉空值列
            prices = [p for p in prices
                      if p.get("close_price") not in (None, "")
                      and p.get("high_price") not in (None, "")
                      and p.get("low_price") not in (None, "")]
            # StockDailySummary 約半數列 OHLC 為空字串，過濾後最後一列未必是
            # 資料日 —— 曾導致「量增減%」拿三週前的兩天相除卻顯示成當日。
            # 技術指標改以此旗標標示資料是否過期，由 UI 決定如何呈現。
            if prices:
                last_date = str(prices[-1].get("trade_date", ""))[:10]
                if last_date != end:
                    r["price_stale"] = last_date
            m = _price_metrics(prices) if prices else None
            if m:
                r["ma_slope"] = round(m["slope"], 2)
                r["bb_pos"] = m["rank_pos"]
            closes = [_numf(p.get("close_price")) for p in prices]
            if len(closes) >= _MA_PERIOD:
                last = closes[-1]
                ma20 = sum(closes[-_MA_PERIOD:]) / _MA_PERIOD
                if ma20:
                    r["bias20"] = round((last - ma20) / ma20 * 100, 2)
            # 葛蘭碧八大法則（用同一份 prices，零額外查詢）
            if prices:
                r["granville"] = granville_signal(daily_trend(prices))
        except Exception as e:  # noqa: BLE001
            log.warning("price metrics failed %s: %s", code, e)
        # 主力型態改由 classify_flip_for_rows 統一處理（隔日反向時序）
        r["main_force"] = None
        r["mf_ratio"] = None
        r["flip_ratio"] = None
    return rows


def _peer_stats(industry_map: dict[str, str],
                change_map: dict[str, dict]) -> dict[str, tuple]:
    """依 (市場, 產業別) 分組，算每組上漲/下跌家數與平均漲跌幅%。

    回 {group_key: (up, down, total, 平均漲跌幅%)}。group_key = f"{market}:{ind}"。
    兩市場產業代碼體系不同，故以市場別區隔，避免混組。
    """
    groups: dict[str, list[float]] = defaultdict(list)
    for code, info in change_map.items():
        ind = industry_map.get(code)
        if not ind:
            continue
        key = f"{info['market']}:{ind}"
        groups[key].append(info["change_pct"])
    out: dict[str, tuple] = {}
    for key, chgs in groups.items():
        if not chgs:
            continue
        up = sum(1 for c in chgs if c > 0)
        down = sum(1 for c in chgs if c < 0)
        out[key] = (up, down, len(chgs), sum(chgs) / len(chgs))
    return out


def peer_leaders(days: list[tuple[str, dict]], industry_map: dict[str, str],
                 code: str, market: str, top_n: int = 5) -> list[dict]:
    """同市場同產業「成交量前 N」同類股（含最新價、當日漲跌幅%）。

    days 為 turnover_service 收集的行情視窗（升冪 (date, {code: row})）；
    重用 market_change_map 算漲跌幅。回 [{code, name, close, volume_lots,
    change_pct}]，依成交量降冪，排除自己。無產業或無視窗回 []。
    """
    from services.turnover_service import market_change_map
    if not days:
        return []
    target_ind = industry_map.get(code)
    if not target_ind:
        return []
    _d, latest = days[-1]
    change_map = market_change_map(days)
    peers: list[dict] = []
    for c, r in latest.items():
        if c == code or r.get("market") != market:
            continue
        if industry_map.get(c) != target_ind:
            continue
        vol = _numf(r.get("total_volume"))
        cm = change_map.get(c)
        peers.append({
            "code": c,
            "name": r.get("stock_name", ""),
            "close": _numf(r.get("close_price")),
            "volume_lots": int(vol / 1000),
            "change_pct": round(cm["change_pct"], 2) if cm else None,
        })
    peers.sort(key=lambda x: x["volume_lots"], reverse=True)
    return peers[:top_n]


def industry_members(days: list[tuple[str, dict]], industry_map: dict[str, str],
                     code: str, market: str) -> list[str]:
    """同市場同產業的個股代碼清單（排除自己），供即時報價批次查詢。

    「屬於哪個產業」相對穩定，用 EOD 行情視窗最新日圈出成員宇集；其價量再由
    即時端點抓取。無產業或無視窗回 []。
    """
    if not days:
        return []
    target_ind = industry_map.get(code)
    if not target_ind:
        return []
    _d, latest = days[-1]
    return [c for c, r in latest.items()
            if c != code and r.get("market") == market
            and industry_map.get(c) == target_ind]


def daily_trend(prices: list[dict], ma_period: int = 20,
                bb_k: float = 2.0) -> dict:
    """由 DB 日線算 月線(MA20) + 布林通道 + 量，供監控趨勢圖。

    prices: db.get_stock_prices 回傳（升冪，含 close/high/low/open/total_volume）。
    回 {dates, open, high, low, close, ma, bb_up, bb_dn, vol_lots, up}；
    open/high/low 供箱型圖（K 線）繪製；ma/bb 前段不足以 None 補齊，
    up[i] 為當根較前一日收漲(True)/跌(False)供量棒上色。資料不足回空欄位。
    """
    rows = [p for p in prices
            if _numf(p.get("close_price")) > 0]
    n = len(rows)
    empty = {"dates": [], "open": [], "high": [], "low": [], "close": [],
             "ma": [], "bb_up": [], "bb_dn": [], "vol_lots": [], "up": []}
    if n == 0:
        return empty
    dates = [str(p.get("trade_date", ""))[:10] for p in rows]
    close = [_numf(p.get("close_price")) for p in rows]
    opn = [_numf(p.get("open_price")) for p in rows]
    high = [_numf(p.get("high_price")) for p in rows]
    low = [_numf(p.get("low_price")) for p in rows]
    vol_lots = [int(_numf(p.get("total_volume")) / 1000) for p in rows]
    up = [close[i] >= close[i - 1] if i > 0 else True for i in range(n)]
    ma: list[float | None] = [None] * n
    bb_up: list[float | None] = [None] * n
    bb_dn: list[float | None] = [None] * n
    for i in range(n):
        if i + 1 < ma_period:
            continue
        window = close[i + 1 - ma_period:i + 1]
        m = sum(window) / ma_period
        var = sum((x - m) ** 2 for x in window) / ma_period
        sd = var ** 0.5
        ma[i] = round(m, 2)
        bb_up[i] = round(m + bb_k * sd, 2)
        bb_dn[i] = round(m - bb_k * sd, 2)
    return {"dates": dates, "open": opn, "high": high, "low": low,
            "close": close, "ma": ma, "bb_up": bb_up, "bb_dn": bb_dn,
            "vol_lots": vol_lots, "up": up}


# 葛蘭碧八大法則參數（以月線 MA20 為基準）
_GRAN_FLAT = 0.3          # 均線斜率絕對值 < 此(%)視為走平
_GRAN_FAR = 12.0         # 乖離率絕對值 >= 此(%)視為遠離均線（超買/超賣）
_GRAN_NEAR = 3.0         # 乖離率絕對值 <= 此(%)視為貼近均線
_GRAN_CROSS_LOOKBACK = 3  # 穿越偵測回看根數


def granville_signal(dt: dict, ma_period: int = 20) -> dict | None:
    """依葛蘭碧八大法則（股價 vs 均線）判斷當前買賣點。

    dt 為 daily_trend() 回傳；ma_period 為該均線週期（日線＝月線MA20；分K 同用20）。
    回 {signal(買進/賣出/觀望), color(red/green/flat), rule_no, rule_name, desc,
    bias(乖離%), ma_dir(上揚/走平/下彎), pos(上方/下方), deduct(扣抵值)}。
    均線方向改採「扣抵值法」：比較現價與即將被扣抵的最舊一根收盤價，判斷均線續揚/翻彎。
    資料不足回 None。判斷取「當前最符合」的一條法則（買賣訊號優先於觀望）。
    """
    close = (dt or {}).get("close") or []
    ma = (dt or {}).get("ma") or []
    dates = (dt or {}).get("dates") or []
    # 取月線有效段
    idx = [i for i in range(len(ma)) if ma[i] is not None]
    if len(idx) < 6:
        return None
    c = [close[i] for i in idx]
    m = [ma[i] for i in idx]
    sig_date = dates[idx[-1]] if idx and idx[-1] < len(dates) else ""
    n = len(c)
    last_c, last_m = c[-1], m[-1]
    if not last_m:
        return None
    bias = (last_c - last_m) / last_m * 100          # 乖離率%
    # 均線方向：扣抵值法 —— 現價 vs 即將被扣抵的最舊一根收盤價。
    # 該根為目前均線視窗的第一根，下一根 K 成形時被移出視窗；現價>扣抵值→均線續揚，
    # 現價<扣抵值→均線翻彎，貼近→走平。較「近5根斜率」更能預判均線轉折。
    full_close = (dt or {}).get("close") or []
    last_idx = idx[-1]
    deduct_i = last_idx - ma_period + 1
    deduct_val = (full_close[deduct_i]
                  if 0 <= deduct_i < len(full_close) else None)
    if deduct_val:
        dev = (last_c - deduct_val) / deduct_val * 100
        ma_dir = ("上揚" if dev > _GRAN_FLAT
                  else "下彎" if dev < -_GRAN_FLAT else "走平")
    else:      # 資料不足退回近5根斜率
        base = m[-6] if n >= 6 else m[0]
        slope = (last_m - base) / base * 100 if base else 0.0
        ma_dir = ("上揚" if slope > _GRAN_FLAT
                  else "下彎" if slope < -_GRAN_FLAT else "走平")
    deduct = round(deduct_val, 2) if deduct_val else None
    pos = "上方" if last_c >= last_m else "下方"
    # 近 N 根穿越偵測
    lb = min(_GRAN_CROSS_LOOKBACK, n - 1)
    crossed_up = any(c[i - 1] <= m[i - 1] and c[i] > m[i]
                     for i in range(n - lb, n))
    crossed_dn = any(c[i - 1] >= m[i - 1] and c[i] < m[i]
                     for i in range(n - lb, n))
    # 近 N 根曾短暫跌破/突破（假訊號用）
    dipped = any(c[i] < m[i] for i in range(n - lb, n))
    poked = any(c[i] > m[i] for i in range(n - lb, n))

    mm = round(last_m, 2)        # 月線值（葛蘭碧核心參考價）
    px = round(last_c, 2)        # 現價（僅供比較，非進場價）

    # 布林軌（超買/超跌區的計算基準）；無則退回「月線 ± 遠乖離門檻%」
    bb_up_arr = (dt or {}).get("bb_up") or []
    bb_dn_arr = (dt or {}).get("bb_dn") or []
    bbu = (bb_up_arr[last_idx] if last_idx < len(bb_up_arr)
           and bb_up_arr[last_idx] else None)
    bbd = (bb_dn_arr[last_idx] if last_idx < len(bb_dn_arr)
           and bb_dn_arr[last_idx] else None)
    over_lvl = round(bbu, 2) if bbu else round(last_m * (1 + _GRAN_FAR / 100), 2)
    under_lvl = round(bbd, 2) if bbd else round(last_m * (1 - _GRAN_FAR / 100), 2)
    over_src = "布林上軌" if bbu else "月線+乖離門檻"
    under_src = "布林下軌" if bbd else "月線−乖離門檻"

    def out(sig, color, no, name, desc, entry=None, stop=None, target=None,
            price_label="", entry_basis=""):
        return {"signal": sig, "color": color, "rule_no": no,
                "rule_name": name, "desc": desc, "bias": round(bias, 2),
                "ma_dir": ma_dir, "pos": pos, "close": px, "ma": mm,
                "deduct": deduct,
                "entry": entry, "stop": stop, "target": target,
                "entry_basis": entry_basis,
                "price_label": price_label, "signal_date": sig_date}

    # 進場價一律取「技術價位」計算（月線/布林軌），非現價；停損守月線、目標按乖離。
    # ---- 買進訊號（法則 1~4）----
    if crossed_up and ma_dir != "下彎":
        return out("買進", "red", 1, "突破買進",
                   "股價向上突破月線，且月線走平或上揚，趨勢翻多。",
                   entry=mm, stop=round(last_m * 0.97, 2),
                   target=round(last_m * 1.10, 2),
                   entry_basis=f"突破後回測月線 {mm} 承接（不追高）",
                   price_label="進場＝回測月線，跌破月線3%停損，目標月線+10%")
    if pos == "上方" and dipped and ma_dir == "上揚":
        return out("買進", "red", 2, "假跌破買進",
                   "月線上揚中，股價一度跌破月線隨即收回，屬洗盤假跌破。",
                   entry=mm, stop=round(last_m * 0.97, 2),
                   target=round(last_m * 1.10, 2),
                   entry_basis=f"重新站回月線 {mm} 進場",
                   price_label="進場＝月線，跌破月線3%停損，目標月線+10%")
    if pos == "上方" and ma_dir == "上揚" and 0 <= bias <= _GRAN_NEAR:
        return out("買進", "red", 3, "回檔買進",
                   "多頭沿月線上升，股價回檔貼近月線未破即轉強，可續抱/加碼。",
                   entry=mm, stop=round(last_m * 0.97, 2),
                   target=round(last_m * 1.12, 2),
                   entry_basis=f"回檔至月線 {mm} 支撐承接",
                   price_label="進場＝月線支撐，跌破月線3%停損，目標月線+12%")
    if pos == "下方" and bias <= -_GRAN_FAR:
        return out("買進", "red", 4, "超跌反彈買進",
                   f"股價深跌遠離月線（負乖離 {bias:.1f}%），乖離過大易反彈。",
                   entry=under_lvl, stop=round(under_lvl * 0.95, 2), target=mm,
                   entry_basis=f"超跌至{under_src} {under_lvl} 承接",
                   price_label=f"進場＝{under_src}，破該價5%停損，反彈目標月線")
    # ---- 賣出訊號（法則 5~8）----
    if crossed_dn and ma_dir != "上揚":
        return out("賣出", "green", 5, "跌破賣出",
                   "股價向下跌破月線，且月線走平或下彎，趨勢翻空。",
                   entry=mm, stop=round(last_m * 1.03, 2),
                   target=round(last_m * 0.90, 2),
                   entry_basis=f"反彈至月線 {mm} 壓力出場/放空",
                   price_label="出場＝月線壓力，站回月線3%停損，目標月線−10%")
    if pos == "下方" and poked and ma_dir == "下彎":
        return out("賣出", "green", 6, "假突破賣出",
                   "月線下彎中，股價一度突破月線隨即跌回，屬反彈假突破。",
                   entry=mm, stop=round(last_m * 1.03, 2),
                   target=round(last_m * 0.90, 2),
                   entry_basis=f"跌回月線 {mm} 下方出場",
                   price_label="出場＝月線，站上月線3%停損，目標月線−10%")
    if pos == "下方" and ma_dir == "下彎" and -_GRAN_NEAR <= bias <= 0:
        return out("賣出", "green", 7, "反彈賣出",
                   "空頭沿月線下降，股價反彈貼近月線未過即轉弱，宜減碼。",
                   entry=mm, stop=round(last_m * 1.03, 2),
                   target=round(last_m * 0.88, 2),
                   entry_basis=f"反彈至月線 {mm} 壓力減碼",
                   price_label="出場＝月線壓力，突破月線3%停損，目標月線−12%")
    if pos == "上方" and bias >= _GRAN_FAR:
        return out("賣出", "green", 8, "超買回檔賣出",
                   f"股價急漲遠離月線（正乖離 +{bias:.1f}%），乖離過大易回檔。",
                   entry=over_lvl, stop=round(over_lvl * 1.05, 2), target=mm,
                   entry_basis=f"超買至{over_src} {over_lvl} 了結",
                   price_label=f"出場＝{over_src}，過該價5%停損，回檔目標月線")
    # ---- 無明確訊號 ----
    trend = ("多方（站上月線）" if pos == "上方" else "空方（月線之下）")
    return out("觀望", "flat", 0, "無明確訊號",
               f"股價位於月線{pos}、月線{ma_dir}，乖離 {bias:+.1f}%，"
               f"暫無葛蘭碧買賣點，偏{trend}。",
               price_label=f"月線參考 {mm}")


def aggregate_minute_bars(bars: list[dict], minutes: int) -> list[dict]:
    """把 1 分 K 依「日期 + N 分桶」彙總成 N 分 K（供 5分K / 15分K 葛蘭碧）。

    bars 需含 date('YYYY-MM-DD')、minute_of_day(當日第幾分)、OHLC、volume；跨日安全。
    同桶內：open＝首根開、high/low＝極值、close＝末根收、volume＝加總。
    回 [{label('日期 時:分'), date, time, open, high, low, close, volume}] 依時序升冪。
    """
    from collections import OrderedDict
    if not bars or minutes <= 0:
        return []
    buckets: "OrderedDict[tuple, dict]" = OrderedDict()
    for b in bars:
        mod = b.get("minute_of_day")
        if mod is None:
            continue
        key = (b["date"], mod // minutes)
        g = buckets.get(key)
        if g is None:
            buckets[key] = {"date": b["date"], "time": b.get("time", ""),
                            "open": b["open"], "high": b["high"],
                            "low": b["low"], "close": b["close"],
                            "volume": b.get("volume", 0) or 0}
        else:
            g["high"] = max(g["high"], b["high"])
            g["low"] = min(g["low"], b["low"])
            g["close"] = b["close"]
            g["time"] = b.get("time", g["time"])
            g["volume"] += b.get("volume", 0) or 0
    out = [dict(g, label=f"{g['date']} {g['time']}") for g in buckets.values()]
    out.sort(key=lambda x: (x["date"], x["time"]))
    return out


def granville_from_bars(agg_bars: list[dict], ma_period: int = 20) -> dict | None:
    """由彙總後的 N 分 K 算葛蘭碧訊號（重用 daily_trend + granville_signal）。

    agg_bars 為 aggregate_minute_bars() 回傳。資料不足回 None。
    """
    if not agg_bars:
        return None
    rows = [{"trade_date": b["label"], "close_price": b["close"],
             "open_price": b["open"], "high_price": b["high"],
             "low_price": b["low"], "total_volume": b["volume"]}
            for b in agg_bars]
    return granville_signal(daily_trend(rows, ma_period=ma_period),
                            ma_period=ma_period)


def warrant_for(date: str, code: str, name: str, market: str) -> dict | None:
    """單檔權證多空（最新可得日）。上櫃依代碼、上市依名稱對應。

    回 {bias, long_share, long, short} 或 None。純轉呼叫 warrant_service（同日快取）。
    """
    from services.warrant_service import bias_by_name, bias_by_code_tpex
    if market == "上櫃":
        return bias_by_code_tpex().get(code)
    return bias_by_name(date).get(name)


def top_profit_brokers(db, code: str, rank_date: str, lookback_days: int = 120,
                       top_n: int = 5) -> dict:
    """單股近 lookback_days 交易日「最賺錢前 N 分點」+ 近一日買賣超。

    已實現損益 ≈ (賣均價 − 買均價) × 配對量 min(買量, 賣量)。以此排序取前 N。
    另用資料日當天各分點淨額補「近一日買賣超(張)」。
    回 {sessions: 實際交易日數, brokers: [{name, buy_avg, sell_avg, buy_lots,
    sell_lots, pnl, last_net_lots}]}。db 需已 connect。
    """
    try:
        end_dt = datetime.strptime(rank_date, "%Y%m%d")
    except (ValueError, TypeError):
        end_dt = datetime.now()
    end = end_dt.strftime("%Y-%m-%d")
    # 交易日≈日曆天×0.69，抓寬一點確保湊滿 120 交易日
    start = (end_dt - timedelta(days=int(lookback_days * 1.9) + 10)).strftime(
        "%Y-%m-%d")

    # 實際交易日數（該股在區間內有幾天分點資料）
    sessions = 0
    try:
        cur = db._cursor()
        cur.execute("""
            SELECT COUNT(DISTINCT trade_date) FROM BrokerDailyStats
            WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
        """, (code, start, end))
        sessions = cur.fetchone()[0] or 0
    except Exception as e:  # noqa: BLE001
        log.warning("session count failed %s: %s", code, e)

    # 只取最後 lookback_days 個交易日：先抓區間所有交易日、截尾
    day = _to_dash(rank_date)
    try:
        cur.execute("""
            SELECT DISTINCT trade_date FROM BrokerDailyStats
            WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
            ORDER BY trade_date
        """, (code, start, end))
        all_days = [str(r[0])[:10] for r in cur.fetchall()]
    except Exception:  # noqa: BLE001
        all_days = []
    if all_days:
        window_days = all_days[-lookback_days:]
        sessions = len(window_days)
        win_start, win_end = window_days[0], window_days[-1]
    else:
        win_start, win_end = start, end

    try:
        summ = db.get_brokers_summary(code, win_start, win_end)
    except Exception as e:  # noqa: BLE001
        log.warning("top-profit summary failed %s: %s", code, e)
        return {"sessions": sessions, "brokers": []}

    # 近一日各分點淨額（股）
    last_net: dict[str, int] = {}
    try:
        today = db.get_brokers_summary(code, day, day)
        for b in today:
            last_net[b["broker_name"]] = b.get("net_volume") or 0
    except Exception as e:  # noqa: BLE001
        log.warning("last-day net failed %s: %s", code, e)

    scored = []
    for b in summ:
        bv = b.get("buy_volume") or 0
        sv = b.get("sell_volume") or 0
        ab = b.get("avg_buy_price")
        asl = b.get("avg_sell_price")
        if not ab or not asl:
            continue
        matched = min(bv, sv)
        if matched <= 0:
            continue
        pnl = (asl - ab) * matched      # 元
        scored.append({
            "code": b.get("broker_code", ""),
            "name": b["broker_name"],
            "buy_avg": round(ab, 2),
            "sell_avg": round(asl, 2),
            "buy_lots": int(bv / 1000),
            "sell_lots": int(sv / 1000),
            "pnl": round(pnl),
            "last_net_lots": round(last_net.get(b["broker_name"], 0) / 1000),
            "consec_buy": 0,      # 近期連續買進次數（布局中指標）
        })
    scored.sort(key=lambda x: x["pnl"], reverse=True)
    top = scored[:top_n]

    # 前 N 分點「近期連續買進次數」：一次查這些分點在該股的日級時序，
    # 從最近往回數連續淨買(>0)的交易日次數（遇淨賣/持平即中斷）。
    codes = [b["code"] for b in top if b["code"]]
    if codes:
        try:
            hist = db.get_brokers_daily_multi(codes, win_start, win_end,
                                              stock_codes=[code])
            by_bc: dict[str, list[dict]] = defaultdict(list)
            for h in hist:
                by_bc[h["broker_code"]].append(h)
            for b in top:
                rows_b = sorted(by_bc.get(b["code"], []),
                                key=lambda x: x["trade_date"])
                cnt = 0
                for h in reversed(rows_b):
                    nv = h.get("net_volume")
                    if nv is None:
                        nv = (h.get("buy_volume") or 0) - (h.get("sell_volume") or 0)
                    if nv > 0:
                        cnt += 1
                    else:
                        break
                b["consec_buy"] = cnt
        except Exception as e:  # noqa: BLE001
            log.warning("consec-buy failed %s: %s", code, e)

    return {"sessions": sessions, "brokers": top}


def broker_net_ranking(db, code: str, start: str, end: str,
                       top_n: int = 15) -> dict:
    """區間「買超前 N 名」與「賣超前 N 名」分點 + 區間損益。db 需已 connect。

    買超榜依淨買量遞減、賣超榜依淨賣量遞減，各取前 top_n，分開兩份回傳。
    排序以未取整的淨額（股）為準，避免換算成張後因四捨五入產生假平手。

    損益（元 → 回傳時換算萬元）：
      已實現 = (賣均價 − 買均價) × 配對量 min(買量, 賣量)
      未實現 = (期末收盤 − 買均價) × 剩餘淨買量   （僅淨買超者認列）
    淨賣超者的未實現一律為 0 —— 其賣出可能來自區間前既有部位，成本無從得知，
    硬算會變成憑空捏造的數字。

    每筆另附 `style`（該分點在這檔股票的交易風格，取自 BrokerStockProfile；
    未計算過則為空字串）與 `style_window`（風格的統計區間，可能與本表的損益
    區間不同 —— 風格由設定頁另外批次計算，不隨這裡的區間變動）。

    回 {start, end, sessions, last_close, style_window, buyers, sellers}；
    每筆含 code/name/net_lots/buy_lots/sell_lots/buy_avg/sell_avg/
    realized/unrealized（萬元）/style。
    """
    start = _to_dash(start) if len(start) == 8 else start
    end = _to_dash(end) if len(end) == 8 else end
    out = {"start": start, "end": end, "sessions": 0, "last_close": None,
           "style_window": "", "buyers": [], "sellers": []}
    try:
        cur = db._cursor()
        cur.execute("""
            SELECT COUNT(DISTINCT trade_date) FROM BrokerDailyStats
            WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
        """, (code, start, end))
        out["sessions"] = cur.fetchone()[0] or 0
    except Exception as e:  # noqa: BLE001
        log.warning("broker rank sessions failed %s: %s", code, e)

    # 期末收盤（區間內最後一個有價格的交易日）供未實現損益計算
    last_close = None
    try:
        prices = db.get_stock_prices(code, start, end)
        for p in reversed(prices):
            c = _numf(p.get("close_price"))
            if c > 0:
                last_close = c
                break
    except Exception as e:  # noqa: BLE001
        log.warning("broker rank price failed %s: %s", code, e)
    out["last_close"] = last_close

    try:
        summ = db.get_brokers_summary(code, start, end)
    except Exception as e:  # noqa: BLE001
        log.warning("broker rank summary failed %s: %s", code, e)
        out["error"] = str(e)
        return out

    # 分點風格（設定頁批次計算的結果；未算過則為空 dict，UI 顯示「—」）
    style_of: dict[str, str] = {}
    try:
        style_of = db.get_broker_style_map(code)
        if style_of:
            cur.execute("""
                SELECT TOP 1 window_start, window_end FROM BrokerStockProfile
                WHERE stock_code=%s
            """, (code,))
            w = cur.fetchone()
            if w and w[0]:
                out["style_window"] = f"{str(w[0])[:10]} ~ {str(w[1])[:10]}"
    except Exception as e:  # noqa: BLE001
        log.warning("broker style map failed %s: %s", code, e)

    rows = []
    for b in summ:
        bv = b.get("buy_volume") or 0
        sv = b.get("sell_volume") or 0
        net = b.get("net_volume")
        if net is None:
            net = bv - sv
        if bv == 0 and sv == 0:
            continue
        ab = b.get("avg_buy_price")
        asl = b.get("avg_sell_price")
        matched = min(bv, sv)
        realized = (asl - ab) * matched if (ab and asl and matched > 0) else 0.0
        unreal = 0.0
        if net > 0 and ab and last_close:
            unreal = (last_close - ab) * net
        rows.append({
            "code": b.get("broker_code", ""),
            "name": b["broker_name"],
            "style": style_of.get(b["broker_name"], ""),
            "net": net,                          # 股，僅供排序用
            "net_lots": round(net / 1000),
            "buy_lots": round(bv / 1000),
            "sell_lots": round(sv / 1000),
            "buy_avg": round(ab, 2) if ab else None,
            "sell_avg": round(asl, 2) if asl else None,
            "realized": realized / 10000.0,      # 萬元
            "unrealized": unreal / 10000.0,      # 萬元
        })
    out["buyers"] = sorted((r for r in rows if r["net"] > 0),
                           key=lambda x: x["net"], reverse=True)[:top_n]
    out["sellers"] = sorted((r for r in rows if r["net"] < 0),
                            key=lambda x: x["net"])[:top_n]
    return out


def broker_daily_series(db, code: str, broker_code: str, broker_name: str,
                        start: str, end: str) -> dict:
    """單一分點在單一個股的日線股價 + 每日買賣超（供趨勢圖）。db 需已 connect。

    時間軸取「有股價」與「分點有進出」兩者日期的聯集，而非只用股價日：
    StockDailySummary 有近半數列的 OHLC 是空字串（分點爬蟲建列時不帶價，
    補資料未必補到），只用股價日會讓整張圖縮成零星幾根。缺價日的 OHLC 以
    None 表示（繪圖端跳過該根 K 線），買賣超量棒則照畫，資訊不會憑空消失。

    回 {dates, open, high, low, close, net_lots, cum_lots, buy_lots,
    sell_lots, price_days}；net_lots 為當日買賣超（張，正買負賣），
    cum_lots 為區間累計買賣超，price_days 為實際有價格的天數。
    """
    start = _to_dash(start) if len(start) == 8 else start
    end = _to_dash(end) if len(end) == 8 else end
    empty = {"dates": [], "open": [], "high": [], "low": [], "close": [],
             "net_lots": [], "cum_lots": [], "buy_lots": [], "sell_lots": [],
             "price_days": 0,
             "name": broker_name, "code": broker_code, "stock_code": code,
             "start": start, "end": end}
    price_by: dict[str, dict] = {}
    try:
        for p in db.get_stock_prices(code, start, end):
            if _numf(p.get("close_price")) > 0:
                price_by[str(p.get("trade_date", ""))[:10]] = p
    except Exception as e:  # noqa: BLE001
        log.warning("broker series price failed %s: %s", code, e)
        return dict(empty, error=f"股價載入失敗：{e}")

    by_date: dict[str, tuple[int, int]] = {}
    try:
        # 代碼空字串時不能用代碼查（會把所有空代碼分點加總）→ 改用名稱；
        # 有代碼則區分大小寫比對（DB 定序不分大小寫，700d / 700D 是不同分點）
        cur = db._cursor()
        if broker_code:
            cur.execute("""
                SELECT trade_date, buy_volume, sell_volume FROM BrokerDailyStats
                WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
                  AND broker_code COLLATE Latin1_General_CS_AS = %s
            """, (code, start, end, broker_code))
        else:
            cur.execute("""
                SELECT trade_date, buy_volume, sell_volume FROM BrokerDailyStats
                WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
                  AND broker_name=%s
            """, (code, start, end, broker_name))
        daily = [{"trade_date": r[0], "buy_volume": int(r[1] or 0),
                  "sell_volume": int(r[2] or 0)} for r in cur.fetchall()]
        for d in daily:
            key = str(d.get("trade_date", ""))[:10]
            bv = d.get("buy_volume") or 0
            sv = d.get("sell_volume") or 0
            pb, ps = by_date.get(key, (0, 0))
            by_date[key] = (pb + bv, ps + sv)
    except Exception as e:  # noqa: BLE001
        log.warning("broker series daily failed %s/%s: %s", code,
                    broker_code, e)
        return dict(empty, error=f"分點明細載入失敗：{e}")

    timeline = sorted(set(price_by) | set(by_date))
    if not timeline:
        return dict(empty, error="此區間無股價也無分點資料")

    dates, opn, high, low, close = [], [], [], [], []
    net_lots, cum_lots, buy_lots, sell_lots = [], [], [], []
    cum = 0
    for d in timeline:
        bv, sv = by_date.get(d, (0, 0))
        net = round((bv - sv) / 1000)
        cum += net
        p = price_by.get(d)
        dates.append(d)
        close.append(_numf(p.get("close_price")) if p else None)
        opn.append(_numf(p.get("open_price")) if p else None)
        high.append(_numf(p.get("high_price")) if p else None)
        low.append(_numf(p.get("low_price")) if p else None)
        net_lots.append(net)
        cum_lots.append(cum)
        buy_lots.append(round(bv / 1000))
        sell_lots.append(round(sv / 1000))
    return {"dates": dates, "open": opn, "high": high, "low": low,
            "close": close, "net_lots": net_lots, "cum_lots": cum_lots,
            "buy_lots": buy_lots, "sell_lots": sell_lots,
            "price_days": len(price_by),
            "name": broker_name, "code": broker_code, "stock_code": code,
            "start": start, "end": end}


def latest_monitor(db, min_lots: int = 1000, top_n: int = 30,
                   anchor: str | None = None, return_ctx: bool = False):
    """周轉率排行 + 監控欄位（含同類股漲跌）。回 (資料日 yyyymmdd, rows)。

    return_ctx=True 時回 (date, rows, ctx)，ctx = {days, industry_map} 供監控
    彈窗算同類股前五等統計，避免重抓行情視窗。db 需已 connect。"""
    from services.turnover_service import latest_top_turnover
    from services.industry_service import get_industry_map

    date, rows, days = latest_top_turnover(db, min_lots=min_lots, top_n=top_n,
                                           anchor=anchor, return_days=True)
    industry_map = get_industry_map()
    ctx = {"days": days, "industry_map": industry_map}
    if not rows:
        return (date, rows, ctx) if return_ctx else (date, rows)
    decorate_rows(db, rows, date, days, industry_map)
    return (date, rows, ctx) if return_ctx else (date, rows)


def decorate_rows(db, rows: list[dict], date: str, days: list,
                  industry_map: dict) -> None:
    """就地把排行列補滿監控頁所有欄位（技術面／籌碼／同類股／權證／法人／評分）。

    排行與「搜尋個股」兩條路徑共用，確保兩者欄位與算法完全一致。
    db 需已 connect；days 為行情視窗，industry_map 為產業對照。
    """
    from services.turnover_service import market_change_map

    enrich_rows(db, rows, date)
    flip_buy_share_for_rows(db, rows, date)
    concentration_for_rows(db, rows, date)

    # 同類股漲跌（同市場 + 同產業別）
    change_map = market_change_map(days)
    stats = _peer_stats(industry_map, change_map)
    # 權證多空：上市依標的名稱、上櫃依標的代碼對應
    from services.warrant_service import bias_by_name, bias_by_code_tpex
    warrant_twse = bias_by_name(date)
    warrant_tpex = bias_by_code_tpex()
    # 自營商自行 / 避險 買賣超淨額（單日全市場一次查，轉張；可正買超可負賣超）
    try:
        dealer_map = db.get_insti_dealer_by_date(_to_dash(date))
    except Exception as e:  # noqa: BLE001
        log.warning("dealer net load failed %s: %s", date, e)
        dealer_map = {}
    for r in rows:
        ind = industry_map.get(r["stock_code"])
        key = f"{r.get('market', '')}:{ind}" if ind else None
        s = stats.get(key) if key else None
        if s:
            r["peer_up"], r["peer_down"], r["peer_total"] = s[0], s[1], s[2]
            r["peer_avg_chg"] = round(s[3], 2)
        else:
            r["peer_up"] = r["peer_down"] = r["peer_total"] = None
            r["peer_avg_chg"] = None
        w = (warrant_tpex.get(r["stock_code"]) if r.get("market") == "上櫃"
             else warrant_twse.get(r["stock_name"]))
        r["warrant_bias"] = w["bias"] if w else None
        r["warrant_long_share"] = w["long_share"] if w else None
        d = dealer_map.get(r["stock_code"])
        if d:
            r["foreign_lots"] = round(d["foreign_net"] / 1000)
            r["dealer_self_lots"] = round(d["self_net"] / 1000)
            r["dealer_hedge_lots"] = round(d["hedge_net"] / 1000)
        else:
            r["foreign_lots"] = None
            r["dealer_self_lots"] = None
            r["dealer_hedge_lots"] = None
    for r in rows:
        score_next_day_bias(r)


def lookup_stock(db, query: str, date: str, days: list, industry_map: dict,
                 shares_map: dict | None = None) -> dict | None:
    """依代碼或名稱找個股，算出與排行同樣的監控欄位。db 需已 connect。

    供「搜尋」用：標的不在 Top N 內時自行運算。查無此股或當日無成交回 None。
    回傳的列多一個 `searched=True` 供 UI 標示。
    """
    q = (query or "").strip()
    if not q or not days:
        return None
    _d, latest = days[-1]
    hit = latest.get(q)              # 代碼完全相符優先
    if hit is None:
        # 名稱：完全相符優先，其次前綴，最後包含（避免「台」命中一堆）
        cands = [r for r in latest.values() if r.get("stock_name") == q]
        if not cands:
            cands = [r for r in latest.values()
                     if str(r.get("stock_name", "")).startswith(q)]
        if not cands:
            cands = [r for r in latest.values()
                     if q in str(r.get("stock_name", ""))]
        if not cands:
            return None
        # 多筆相符取成交量最大者（通常即使用者要找的主標的）
        hit = max(cands, key=lambda r: _numf(r.get("total_volume")))

    if _numf(hit.get("total_volume")) <= 0:
        return None                   # 當日無成交，周轉率無意義
    if shares_map is None:
        try:
            shares_map = db.get_latest_total_shares()
        except Exception as e:  # noqa: BLE001
            log.warning("shares map failed: %s", e)
            shares_map = {}
    row = base_row(hit, days, shares_map)
    row["searched"] = True
    decorate_rows(db, [row], date, days, industry_map)
    return row


def base_row(hit: dict, days: list, shares_map: dict) -> dict:
    """由行情視窗最新日的一筆個股資料，組出排行列的基本欄位
    （收盤/量/周轉率/振幅/漲跌/量增減）。尚未 decorate_rows。"""
    code = hit.get("stock_code", "")
    vol_shares = _numf(hit.get("total_volume"))
    shares = shares_map.get(code, 0)
    from services.turnover_service import _amplitude_and_change, _volume_change
    amp5, change = _amplitude_and_change(code, days)
    close = _numf(hit.get("close_price"))
    row = {
        "stock_code": code,
        "stock_name": hit.get("stock_name", ""),
        "market": hit.get("market", ""),
        "close": close,
        "volume_lots": int(vol_shares / 1000),
        # 無集保股數（如新股、ETF）則周轉率不可得，不以 0 充數
        "turnover_pct": (round(vol_shares / shares * 100, 2)
                         if shares > 0 else None),
        "amp5": amp5,
        "change": change,
        "change_pct": (round(change / (close - change) * 100, 2)
                       if change is not None and (close - change) else None),
        "vol_chg_pct": _volume_change(code, days),
    }
    return row
