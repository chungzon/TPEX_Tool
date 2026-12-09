"""BrokerTimingService — 找出在單一個股「買在低點、賣在高點」的關鍵分點。

做法（事後位階法）：
- 每個交易日取前後各 half_win 個交易日（共約一個月）的最低 / 最高價當作
  「當時的區間」。最高最低用 StockDailySummary 的 high/low；缺價日改用當天
  所有分點買賣均價的最小 / 最大值近似。
- 只看分點每天的「淨買」或「淨賣」（當沖、同日買賣互抵的量不算），
  淨買日的買均價落在區間的哪裡 → 買點位階（0% = 區間最低、100% = 最高），
  淨賣日的賣均價同理 → 賣點位階。各自以淨買 / 淨賣量加權平均。
- 擇時分數 = (賣點位階 − 買點位階) × 100，範圍 −100 ~ +100。
  越高代表越常買在相對低檔、賣在相對高檔。

只評比淨買 + 淨賣總量前 pool 大、且淨買 / 淨賣各至少 min_days 天的分點，
避免只做一兩筆、運氣好的小分點洗版。

最近 half_win 天的區間只看得到過去、看不到之後，位階較不準（之後可能再破低 / 創高）。

可信度判斷（assess_*）——擇時分數本身是事後量測，分點夠多時一定有人「看起來」很會買低賣高，
所以每個候選再做四項檢驗，綜合成 A / B / C / 運氣 四級與一句白話評語：
1. 循環平移檢定：把該分點整段淨買賣序列在時間軸上平移，對上別段日子的位階，
   看「隨便挑一段時間」也能達到此擇時的機率（p 值）。保留連續布局的群聚性與
   行情趨勢，比打散每天買賣標籤嚴格（後者在趨勢盤會大量誤判）。
   評比約 200 家，p<0.05 隨機也會冒出約 5%，所以 A 級另需其他條件同時成立。
2. 分段一致性：統計期間切三段，各段分數為正的段數（只有一段很強多半是單一波段運氣）。
3. 事後走勢：淨買後 / 淨賣後 FWD_DAYS 日的量加權平均報酬，兩者差＝「方向優勢」。
   這是唯一「往後看」的指標：買後漲、賣後跌才有跟單價值。缺收盤價的日子（上市
   常見）以當天全體分點的成交均價近似。
4. 風格：隔日沖 / 同日對敲高的分點，位階優勢多半來自價差，跟單參考性低。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

import numpy as np

log = logging.getLogger(__name__)

_EARLIEST = "2000-01-01"     # 排除 1900-01-01 之類的髒資料
FWD_DAYS = 5                 # 事後走勢看幾個交易日
GRADE_ORDER = {"A": 0, "B": 1, "C": 2, "運氣": 3}


def _f(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x > 0 else 0.0


def score_brokers(rows: list[dict], prices: dict[str, tuple[float, float]],
                  half_win: int = 10, min_days: int = 3, pool: int = 200,
                  recent_days: int = 5, top_n: int = 15,
                  closes: dict[str, float] | None = None,
                  styles: dict[str, str] | None = None) -> dict:
    """純計算：分點日資料 + 每日高低價 → 擇時分數前 top_n 分點。

    rows: [{trade_date(yyyy-mm-dd), broker_code, broker_name, buy_volume,
            sell_volume, avg_buy_price, avg_sell_price}]
    prices: {yyyy-mm-dd: (low, high)}，可缺日。
    closes: {yyyy-mm-dd: close}，可缺日（缺日以全體分點成交均價近似，供事後走勢）。
    styles: {broker_name: 風格}；缺的分點以 classify_series 即時估。
    回 {sessions, start, end, pool, qualified, grades, brokers: [...]}。
    """
    dates = sorted({r["trade_date"] for r in rows})
    out = {"sessions": len(dates), "start": dates[0] if dates else "",
           "end": dates[-1] if dates else "", "pool": 0, "qualified": 0,
           "brokers": []}
    if not dates:
        return out
    idx = {d: i for i, d in enumerate(dates)}

    # 每日高低：優先用行情，缺價日用分點均價的極值近似
    lo = [0.0] * len(dates)
    hi = [0.0] * len(dates)
    for d, (l, h) in prices.items():
        i = idx.get(d)
        if i is not None and l > 0 and h > 0:
            lo[i], hi[i] = l, h
    fb_lo: dict[int, float] = {}
    fb_hi: dict[int, float] = {}
    for r in rows:
        i = idx[r["trade_date"]]
        if lo[i] > 0:
            continue
        for p in (r["avg_buy_price"], r["avg_sell_price"]):
            if p > 0:
                fb_lo[i] = min(fb_lo.get(i, p), p)
                fb_hi[i] = max(fb_hi.get(i, p), p)
    for i, v in fb_lo.items():
        lo[i], hi[i] = v, fb_hi[i]

    # 前後 half_win 日的區間高低
    n = len(dates)
    win_lo = [0.0] * n
    win_hi = [0.0] * n
    for i in range(n):
        seg_l = [lo[j] for j in range(max(0, i - half_win), min(n, i + half_win + 1))
                 if lo[j] > 0]
        seg_h = [hi[j] for j in range(max(0, i - half_win), min(n, i + half_win + 1))
                 if hi[j] > 0]
        if seg_l and seg_h:
            win_lo[i], win_hi[i] = min(seg_l), max(seg_h)

    def pos(i: int, p: float) -> float | None:
        a, b = win_lo[i], win_hi[i]
        if p <= 0 or b <= a:
            return None
        return min(1.0, max(0.0, (p - a) / (b - a)))

    # 以「當日淨買 / 淨賣」計：當沖、同日買賣對沖的量互相抵銷，只留下真正建倉 / 出貨的部位。
    recent = set(dates[-recent_days:])
    acc: dict[tuple, dict] = defaultdict(lambda: {
        "nb": 0, "ns": 0, "bamt": 0.0, "samt": 0.0,
        "bpw": 0.0, "bpv": 0, "spw": 0.0, "spv": 0,
        "bdays": 0, "sdays": 0, "recent": 0, "days": [], "series": []})
    # 每日價格代理（事後走勢用）：收盤價優先，缺則用全體分點成交均價
    vw_amt = [0.0] * n
    vw_vol = [0] * n
    for r in sorted(rows, key=lambda x: x["trade_date"]):
        i = idx[r["trade_date"]]
        a = acc[(r["broker_code"], r["broker_name"])]
        bv, sv = r["buy_volume"], r["sell_volume"]
        if bv > 0 and r["avg_buy_price"] > 0:
            vw_amt[i] += r["avg_buy_price"] * bv
            vw_vol[i] += bv
        if sv > 0 and r["avg_sell_price"] > 0:
            vw_amt[i] += r["avg_sell_price"] * sv
            vw_vol[i] += sv
        a["series"].append({"buy_volume": bv, "sell_volume": sv})
        net = bv - sv
        if r["trade_date"] in recent:
            a["recent"] += net
        if net > 0:
            p = r["avg_buy_price"] or r["avg_sell_price"]
            a["nb"] += net
            a["bdays"] += 1
            if p > 0:
                a["bamt"] += p * net
                ps = pos(i, p)
                if ps is not None:
                    a["bpw"] += ps * net
                    a["bpv"] += net
                a["days"].append((i, net, ps))
        elif net < 0:
            v = -net
            p = r["avg_sell_price"] or r["avg_buy_price"]
            a["ns"] += v
            a["sdays"] += 1
            if p > 0:
                a["samt"] += p * v
                ps = pos(i, p)
                if ps is not None:
                    a["spw"] += ps * v
                    a["spv"] += v
                a["days"].append((i, -v, ps))

    # 只評比「淨買 + 淨賣」總量前 pool 大（有在這檔來回進出的分點）
    cands = [(k, a) for k, a in acc.items() if a["nb"] > 0 and a["ns"] > 0]
    cands.sort(key=lambda kv: kv[1]["nb"] + kv[1]["ns"], reverse=True)
    cands = cands[:pool]
    out["pool"] = len(cands)

    scored = []
    for (bcode, bname), a in cands:
        if a["bdays"] < min_days or a["sdays"] < min_days:
            continue
        if a["bpv"] <= 0 or a["spv"] <= 0 or a["bamt"] <= 0 or a["samt"] <= 0:
            continue
        buy_pos = a["bpw"] / a["bpv"]
        sell_pos = a["spw"] / a["spv"]
        buy_avg = a["bamt"] / a["nb"]
        sell_avg = a["samt"] / a["ns"]
        matched = min(a["nb"], a["ns"])
        scored.append({
            "code": bcode, "name": bname,
            "score": round((sell_pos - buy_pos) * 100, 1),
            "buy_pos": round(buy_pos * 100),
            "sell_pos": round(sell_pos * 100),
            "buy_avg": round(buy_avg, 2), "sell_avg": round(sell_avg, 2),
            "buy_lots": round(a["nb"] / 1000), "sell_lots": round(a["ns"] / 1000),
            "matched_lots": round(matched / 1000),
            "buy_days": a["bdays"], "sell_days": a["sdays"],
            "realized": (sell_avg - buy_avg) * matched / 10000.0,   # 萬元
            "recent_lots": round(a["recent"] / 1000),
            "_days": a["days"], "_series": a["series"],
        })
    out["qualified"] = len(scored)

    px = [0.0] * n
    for d, c in (closes or {}).items():
        i = idx.get(d)
        if i is not None and c > 0:
            px[i] = c
    for i in range(n):
        if px[i] <= 0 and vw_vol[i] > 0:
            px[i] = vw_amt[i] / vw_vol[i]

    # 每日「市場位階」：當日價格代理落在前後 half_win 日區間的位置（檢定用）
    mpos = np.full(n, np.nan)
    for i in range(n):
        ps = pos(i, px[i])
        if ps is not None:
            mpos[i] = ps
    # 同股相對排名：A 級需在全部合格分點中擇時分數前 15%
    all_sc = np.array(sorted(b["score"] for b in scored)) if scored else np.array([])
    pos_list = [b for b in scored if b["score"] > 0]
    for b in pos_list:
        b["pct"] = (float(np.searchsorted(all_sc, b["score"], side="right"))
                    / len(all_sc))
        _assess(b, n, px, mpos, styles or {})
    grades: dict[str, int] = defaultdict(int)
    for b in pos_list:
        grades[b["grade"]] += 1
    out["grades"] = dict(grades)
    # 若大量分點都「顯著」低買高賣，代表這檔普遍反向操作（跌買漲賣），鑑別度低
    sig = sum(1 for b in pos_list if b["p_value"] < 0.05)
    out["sig_ratio"] = round(sig / len(scored), 2) if scored else 0.0
    for b in scored:
        b.pop("_days", None)
        b.pop("_series", None)
    # 先看可信度、同級再看擇時分數
    pos_list.sort(key=lambda x: (GRADE_ORDER[x["grade"]], -x["score"],
                                 -x["matched_lots"]))
    out["brokers"] = pos_list[:top_n]
    return out


def _wscore(pos: np.ndarray, w: np.ndarray, is_buy: np.ndarray) -> float | None:
    """(淨賣量加權位階 − 淨買量加權位階) × 100；任一邊沒量回 None。"""
    bw, sw = w[is_buy].sum(), w[~is_buy].sum()
    if bw <= 0 or sw <= 0:
        return None
    return float((pos[~is_buy] @ w[~is_buy] / sw - pos[is_buy] @ w[is_buy] / bw)
                 * 100)


def _shift_test(net: np.ndarray, mpos: np.ndarray, min_shift: int = 5) -> float:
    """循環平移檢定：把分點整段淨買賣序列在時間軸上平移，對上不同日子的位階。

    比「打散買賣標籤」嚴格：保留分點連續布局 / 連續出貨的群聚性，以及行情本身
    的趨勢，只破壞「哪段時間買、哪段時間賣」與價格高低的對應。回單尾 p 值。
    """
    n = len(net)
    ok = ~np.isnan(mpos)
    mp = np.where(ok, mpos, 0.0)

    def score(s: np.ndarray) -> float | None:
        b = np.where((s > 0) & ok, s, 0.0)
        v = np.where((s < 0) & ok, -s, 0.0)
        if b.sum() <= 0 or v.sum() <= 0:
            return None
        return float(v @ mp / v.sum() - b @ mp / b.sum())

    obs = score(net)
    if obs is None:
        return 1.0
    sims = [x for k in range(min_shift, n - min_shift + 1)
            if (x := score(np.roll(net, k))) is not None]
    if len(sims) < 20:
        return 1.0
    sims = np.array(sims)
    return float(((sims >= obs - 1e-12).sum() + 1) / (sims.size + 1))


def _assess(b: dict, n: int, px: list[float], mpos: np.ndarray,
            styles: dict) -> None:
    """對單一分點做四項可信度檢驗，就地寫入 p_value / consistency / fwd_* /
    grade / comment。"""
    days = [(i, net, ps) for i, net, ps in b["_days"] if ps is not None]
    pos = np.array([d[2] for d in days], dtype=float)
    w = np.array([abs(d[1]) for d in days], dtype=float)
    is_buy = np.array([d[1] > 0 for d in days])

    # 1. 循環平移檢定（保留群聚性；用當日市場位階，不含盤中價差）
    net = np.zeros(n)
    for i, v, _ps in b["_days"]:
        net[i] += v
    p_value = _shift_test(net, mpos)
    b["p_value"] = round(p_value, 3)

    # 2. 分段一致性：期間切三段，各段至少淨買、淨賣各 2 天才算
    seg_pos = seg_valid = 0
    for k in range(3):
        lo, hi = n * k // 3, n * (k + 1) // 3
        m = np.array([lo <= d[0] < hi for d in days])
        if m.sum() == 0 or (is_buy & m).sum() < 2 or (~is_buy & m).sum() < 2:
            continue
        sc = _wscore(pos[m], w[m], is_buy[m])
        if sc is None:
            continue
        seg_valid += 1
        seg_pos += sc > 0
    b["consistency"] = f"{seg_pos}/{seg_valid}" if seg_valid else "—"

    # 3. 事後走勢：淨買 / 淨賣後 FWD_DAYS 日量加權報酬
    def fwd(sign: int):
        amt = vol = 0.0
        for i, net, _ps in b["_days"]:
            if (net > 0) != (sign > 0):
                continue
            j = i + FWD_DAYS
            if j >= n or px[i] <= 0 or px[j] <= 0:
                continue
            amt += (px[j] / px[i] - 1) * abs(net)
            vol += abs(net)
        return amt / vol * 100 if vol else None
    fb, fs = fwd(1), fwd(-1)
    b["fwd_buy"] = round(fb, 2) if fb is not None else None
    b["fwd_sell"] = round(fs, 2) if fs is not None else None
    edge = (fb - fs) if fb is not None and fs is not None else None
    b["fwd_edge"] = round(edge, 2) if edge is not None else None

    # 4. 風格：設定頁算好的優先，沒有就即時估（標 *）
    style = styles.get(b["name"], "")
    churn = 0.0
    from services.broker_profile_service import classify_series
    cls = classify_series(b["_series"])
    if cls:
        churn = cls["churn_ratio"]
        if not style:
            style = cls["label"]
            b["style_est"] = True
    b["style"] = style
    b["churn"] = round(churn, 2)

    # ---- 綜合分級 ----
    consistent = seg_valid >= 2 and seg_pos >= seg_valid - (1 if seg_valid >= 3 else 0)
    good_fwd = edge is not None and edge > 0
    good_fwd = edge is not None and edge > 0.5
    if p_value < 0.05 and consistent and good_fwd:
        grade = "A"
    elif p_value < 0.10 and (consistent or good_fwd):
        grade = "B"
    elif p_value < 0.25:
        grade = "C"
    else:
        grade = "運氣"
    if grade == "A" and b.get("pct", 1.0) < 0.85:
        grade = "B"                                # 在同股不夠突出
    flip = style == "隔日沖"
    if grade in ("A", "B") and (flip or churn >= 0.6):
        grade = "C" if grade == "B" else "B"      # 降一級
    b["grade"] = grade

    # ---- 白話評語 ----
    notes = []
    if p_value < 0.05:
        notes.append(f"隨機時段僅 {p_value:.1%} 機率達此擇時，不像運氣")
    elif p_value < 0.25:
        notes.append(f"隨機時段有 {p_value:.0%} 機率達此擇時，訊號偏弱")
    else:
        notes.append(f"隨機時段也有 {p_value:.0%} 機率達此擇時，多半運氣或盤中價差")
    if seg_valid >= 2:
        notes.append(f"三段 {seg_pos}/{seg_valid} 為正"
                     + ("" if consistent else "（不穩定）"))
    if edge is not None:
        notes.append(f"買後{FWD_DAYS}日 {fb:+.1f}%、賣後 {fs:+.1f}%"
                     + ("" if edge > 0.5 else
                        "（無方向優勢）" if edge > -0.5 else "（買後反而偏弱）"))
    if b.get("pct", 1.0) < 0.85 and p_value < 0.05:
        notes.append(f"擇時只贏同股 {b['pct']:.0%} 分點")
    if flip:
        notes.append("隔日沖型，跟單參考性低（降級）")
    elif churn >= 0.6:
        notes.append(f"同日對敲 {churn:.0%}，疑為大型分公司對向流量（降級）")
    b["comment"] = "；".join(notes)


def timing_brokers(db, code: str, rank_date: str, lookback_days: int = 250,
                   top_n: int = 15) -> dict:
    """讀 DB → score_brokers。rank_date 為 yyyymmdd。db 需已 connect。

    回 score_brokers 的結果，另加 recent_days / half_win，以及每筆的 style（分點風格）。
    """
    try:
        end = datetime.strptime(rank_date, "%Y%m%d").strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        end = datetime.now().strftime("%Y-%m-%d")

    cur = db._cursor()
    # 先取該股最後 lookback_days 個有分點資料的交易日
    cur.execute(f"""
        SELECT TOP {int(lookback_days)} trade_date FROM BrokerDailyStats
        WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
        GROUP BY trade_date ORDER BY trade_date DESC
    """, (code, _EARLIEST, end))
    days = [str(r[0])[:10] for r in cur.fetchall()]
    if not days:
        return {"sessions": 0, "start": "", "end": end, "pool": 0,
                "qualified": 0, "brokers": [], "error": "此股無分點資料"}
    start = min(days)

    cur.execute("""
        SELECT trade_date, broker_code, broker_name, buy_volume, sell_volume,
               avg_buy_price, avg_sell_price
        FROM BrokerDailyStats
        WHERE stock_code=%s AND trade_date>=%s AND trade_date<=%s
    """, (code, start, end))
    rows = [{
        "trade_date": str(r[0])[:10], "broker_code": r[1] or "",
        "broker_name": r[2] or "", "buy_volume": int(r[3] or 0),
        "sell_volume": int(r[4] or 0), "avg_buy_price": _f(r[5]),
        "avg_sell_price": _f(r[6]),
    } for r in cur.fetchall()]

    prices: dict[str, tuple[float, float]] = {}
    closes: dict[str, float] = {}
    try:
        for p in db.get_stock_prices(code, start, end):
            d = str(p["trade_date"])[:10]
            l, h = _f(p.get("low_price")), _f(p.get("high_price"))
            if l > 0 and h > 0:
                prices[d] = (l, h)
            c = _f(str(p.get("close_price") or "").replace(",", ""))
            if c > 0:
                closes[d] = c
    except Exception as e:  # noqa: BLE001
        log.warning("timing prices failed %s: %s", code, e)

    style_of: dict[str, str] = {}
    try:
        style_of = db.get_broker_style_map(code)
    except Exception as e:  # noqa: BLE001
        log.warning("timing style map failed %s: %s", code, e)

    res = score_brokers(rows, prices, top_n=top_n, closes=closes,
                        styles=style_of)
    res["recent_days"] = 5
    res["half_win"] = 10
    res["fwd_days"] = FWD_DAYS
    res["price_days"] = len(prices)
    return res
