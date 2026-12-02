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
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

log = logging.getLogger(__name__)

_EARLIEST = "2000-01-01"     # 排除 1900-01-01 之類的髒資料


def _f(v) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x > 0 else 0.0


def score_brokers(rows: list[dict], prices: dict[str, tuple[float, float]],
                  half_win: int = 10, min_days: int = 3, pool: int = 100,
                  recent_days: int = 5, top_n: int = 10) -> dict:
    """純計算：分點日資料 + 每日高低價 → 擇時分數前 top_n 分點。

    rows: [{trade_date(yyyy-mm-dd), broker_code, broker_name, buy_volume,
            sell_volume, avg_buy_price, avg_sell_price}]
    prices: {yyyy-mm-dd: (low, high)}，可缺日。
    回 {sessions, start, end, pool, qualified, brokers: [...]}。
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
        "bdays": 0, "sdays": 0, "recent": 0})
    for r in rows:
        i = idx[r["trade_date"]]
        a = acc[(r["broker_code"], r["broker_name"])]
        net = r["buy_volume"] - r["sell_volume"]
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
        })
    out["qualified"] = len(scored)
    scored.sort(key=lambda x: (x["score"], x["matched_lots"]), reverse=True)
    out["brokers"] = [b for b in scored if b["score"] > 0][:top_n]
    return out


def timing_brokers(db, code: str, rank_date: str, lookback_days: int = 250,
                   top_n: int = 10) -> dict:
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
    try:
        for p in db.get_stock_prices(code, start, end):
            l, h = _f(p.get("low_price")), _f(p.get("high_price"))
            if l > 0 and h > 0:
                prices[str(p["trade_date"])[:10]] = (l, h)
    except Exception as e:  # noqa: BLE001
        log.warning("timing prices failed %s: %s", code, e)

    res = score_brokers(rows, prices, top_n=top_n)
    res["recent_days"] = 5
    res["half_win"] = 10

    style_of: dict[str, str] = {}
    try:
        style_of = db.get_broker_style_map(code)
    except Exception as e:  # noqa: BLE001
        log.warning("timing style map failed %s: %s", code, e)
    for b in res["brokers"]:
        b["style"] = style_of.get(b["name"], "")
    return res
