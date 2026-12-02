"""ViewModel for the 監控 detail popup（單檔即時監控視窗）。

一次載入四塊資料，各自背景執行緒、以 ObservableProperty 通知：
- daily_trend：DB 日線 → 月線(MA20) + 布林通道 + 量（趨勢圖）。
- peers：同市場同產業「成交量前五」同類股（最新價 + 當日漲跌幅%）。
- warrant：權證多空（最新可得日；認購/牛=多、認售/熊=空）。
- 即時：盤中輪詢 Shioaji 快照(報價) + 分 K(即時走勢+量)。未登入正式環境時
  即時區塊優雅降級（回錯誤訊息 dict），其餘三塊照常。

days/industry_map 由高周轉率頁載入時快取後傳入，避免重抓行情視窗。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from viewmodels.base_viewmodel import BaseViewModel, ObservableProperty

log = logging.getLogger(__name__)

_MARKET_OPEN = (9, 0)
_MARKET_CLOSE = (13, 35)
_POLL_SEC = 12          # 盤中即時輪詢間隔
_TREND_DAYS = 160       # 日線回溯天數（足夠算 MA20 + 顯示約 90 根）
_MK_LOOKBACK_DAYS = 12  # 分 K 往前抓取日曆天（≈8 交易日，足夠 15分K MA20+緩衝）
_RANK_DAYS = 90         # 買賣超/損益統計區間預設回溯日曆天（≈60 交易日）
_RANK_TOP_N = 15        # 買賣超排行取前幾名


def _is_market_open(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    o = now.replace(hour=_MARKET_OPEN[0], minute=_MARKET_OPEN[1],
                    second=0, microsecond=0)
    c = now.replace(hour=_MARKET_CLOSE[0], minute=_MARKET_CLOSE[1],
                    second=0, microsecond=0)
    return o <= now <= c


class MonitorDetailViewModel(BaseViewModel):
    """單檔監控彈窗 ViewModel。"""

    daily_trend = ObservableProperty(None)      # dict | None
    intraday = ObservableProperty(None)         # dict | None（含 error 鍵表降級）
    peers = ObservableProperty(None)            # list[dict] | None（即時排行）
    warrant = ObservableProperty(None)          # dict | None
    quote = ObservableProperty(None)            # dict | None（即時個股報價 KPI）
    top_brokers = ObservableProperty(None)      # dict | None（最賺錢前5分點）
    timing_brokers = ObservableProperty(None)   # dict | None（低買高賣前10分點）
    broker_rank = ObservableProperty(None)      # dict | None（買賣超前15分點+損益）
    rank_start = ObservableProperty("")         # 損益統計區間起（yyyy-mm-dd）
    rank_end = ObservableProperty("")           # 損益統計區間迄
    granville = ObservableProperty(None)        # dict | None（葛蘭碧八大法則·日線）
    granville_mk = ObservableProperty(None)     # dict | None（{"5K":..,"15K":..}）
    status = ObservableProperty("載入中…")

    def __init__(self, stock_code: str, stock_name: str, market: str,
                 date: str, ctx: dict | None, shioaji_svc=None):
        super().__init__()
        self.code = stock_code
        self.name = stock_name
        self.market = market
        self.date = date or datetime.now().strftime("%Y%m%d")
        self._ctx = ctx or {}
        self._sj = shioaji_svc
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._rank_thread: threading.Thread | None = None
        # 買賣超/損益統計區間預設：資料日往回 _RANK_DAYS 個日曆天
        try:
            end_dt = datetime.strptime(self.date, "%Y%m%d")
        except (ValueError, TypeError):
            end_dt = datetime.now()
        from datetime import timedelta
        self.rank_end = end_dt.strftime("%Y-%m-%d")
        self.rank_start = (end_dt - timedelta(days=_RANK_DAYS)).strftime(
            "%Y-%m-%d")

    # ------------------------------------------------------------------
    def start(self) -> None:
        # 一次性：日線趨勢、權證多空（EOD）
        # 輪詢：即時報價 + 同類股即時排行（MIS 免登入）、即時分 K（Shioaji，需登入）
        for fn in (self._load_daily, self._load_warrant, self._load_top_brokers,
                   self._load_timing_brokers,
                   self._poll_realtime, self._poll_intraday):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)
        self.reload_broker_rank()

    # ---- 買賣超前 N 分點 + 區間損益（可自訂統計區間） ----
    def set_rank_range(self, start: str, end: str) -> None:
        """設定損益統計區間並重算。日期格式需為 yyyy-mm-dd。"""
        if not start or not end or start > end:
            self.broker_rank = dict(self.broker_rank or {},
                                    error="區間不正確（起始日需早於或等於結束日）")
            return
        self.rank_start = start
        self.rank_end = end
        self.reload_broker_rank()

    def reload_broker_rank(self) -> None:
        if self._rank_thread and self._rank_thread.is_alive():
            return
        self._rank_thread = threading.Thread(target=self._load_broker_rank,
                                             daemon=True)
        self._rank_thread.start()

    def _load_broker_rank(self) -> None:
        from services.db_service import DbService
        from services.turnover_monitor_service import broker_net_ranking
        db = DbService()
        try:
            db.connect()
            self.broker_rank = broker_net_ranking(
                db, self.code, self.rank_start, self.rank_end,
                top_n=_RANK_TOP_N)
        except Exception as e:  # noqa: BLE001
            log.warning("broker rank load failed %s: %s", self.code, e)
            self.broker_rank = {"brokers": [], "error": str(e),
                                "start": self.rank_start,
                                "end": self.rank_end}
        finally:
            try:
                db.close()
            except Exception:
                pass

    # ---- 日線趨勢（月線 + 布林 + 量） ----
    def _load_daily(self) -> None:
        from services.db_service import DbService
        from services.turnover_monitor_service import daily_trend, granville_signal
        from datetime import timedelta
        try:
            end_dt = datetime.strptime(self.date, "%Y%m%d")
        except (ValueError, TypeError):
            end_dt = datetime.now()
        start = (end_dt - timedelta(days=_TREND_DAYS)).strftime("%Y-%m-%d")
        end = end_dt.strftime("%Y-%m-%d")
        db = DbService()
        try:
            db.connect()
            prices = db.get_stock_prices(self.code, start, end)
        except Exception as e:  # noqa: BLE001
            log.warning("daily trend load failed %s: %s", self.code, e)
            self.daily_trend = {"error": f"日線載入失敗：{e}"}
            return
        finally:
            try:
                db.close()
            except Exception:
                pass
        dt = daily_trend(prices)
        self.daily_trend = dt
        try:
            self.granville = granville_signal(dt)
        except Exception as e:  # noqa: BLE001
            log.warning("granville failed %s: %s", self.code, e)

    # ---- 近120交易日最賺錢前5分點（買賣均價 + 近一日買賣超） ----
    def _load_top_brokers(self) -> None:
        from services.db_service import DbService
        from services.turnover_monitor_service import top_profit_brokers
        db = DbService()
        try:
            db.connect()
            self.top_brokers = top_profit_brokers(db, self.code, self.date,
                                                  lookback_days=120, top_n=5)
        except Exception as e:  # noqa: BLE001
            log.warning("top brokers load failed %s: %s", self.code, e)
            self.top_brokers = {"sessions": 0, "brokers": [], "error": str(e)}
        finally:
            try:
                db.close()
            except Exception:
                pass

    # ---- 低買高賣前10分點（全部歷史分點資料，事後位階法） ----
    def _load_timing_brokers(self) -> None:
        from services.db_service import DbService
        from services.broker_timing_service import timing_brokers
        db = DbService()
        try:
            db.connect()
            self.timing_brokers = timing_brokers(db, self.code, self.date,
                                                 top_n=10)
        except Exception as e:  # noqa: BLE001
            log.warning("timing brokers load failed %s: %s", self.code, e)
            self.timing_brokers = {"sessions": 0, "brokers": [],
                                   "error": str(e)}
        finally:
            try:
                db.close()
            except Exception:
                pass

    # ---- 即時：個股報價 + 同類股即時成交量排行（MIS 免登入） ----
    def _poll_realtime(self) -> None:
        from services.realtime_quote_service import fetch_quotes
        from services.turnover_monitor_service import industry_members
        days = self._ctx.get("days")
        industry_map = self._ctx.get("industry_map") or {}
        members = industry_members(days, industry_map, self.code, self.market)
        # 一批同時抓：本身 + 同產業成員（同市場 → 同前綴）
        items = [(self.code, self.market)] + [(c, self.market) for c in members]
        first = True
        while not self._stop.is_set():
            try:
                quotes = fetch_quotes(items)
                own = quotes.get(self.code)
                if own:
                    self.quote = own
                peer_q = [q for c, q in quotes.items() if c != self.code]
                peer_q.sort(key=lambda q: q.get("volume_lots") or 0, reverse=True)
                self.peers = [{
                    "code": q["code"], "name": q["name"],
                    "close": q["last"] or 0.0,
                    "volume_lots": q["volume_lots"],
                    "change_pct": (round(q["change_pct"], 2)
                                   if q.get("change_pct") is not None else None),
                } for q in peer_q[:5]]
            except Exception as e:  # noqa: BLE001
                log.warning("realtime poll failed %s: %s", self.code, e)
            if first:
                first = False
                self.status = ("盤中即時更新中…" if _is_market_open()
                               else "非交易時段，顯示最新可得報價；日線/權證為當日資料")
            if not _is_market_open():
                break                 # 收盤：抓一次即停
            if self._stop.wait(_POLL_SEC):
                break

    # ---- 權證多空 ----
    def _load_warrant(self) -> None:
        from services.turnover_monitor_service import warrant_for
        try:
            self.warrant = warrant_for(self.date, self.code, self.name,
                                       self.market)
        except Exception as e:  # noqa: BLE001
            log.warning("warrant load failed %s: %s", self.code, e)
            self.warrant = None

    # ---- 即時分 K 走勢 + 5分K/15分K 葛蘭碧（Shioaji，需登入正式環境） ----
    def _poll_intraday(self) -> None:
        from datetime import timedelta
        from services.turnover_monitor_service import (
            aggregate_minute_bars, granville_from_bars)
        if not self._sj or not self._sj.is_logged_in:
            self.intraday = {"error": "需登入永豐（正式環境）以顯示即時分 K 走勢"}
            self.granville_mk = {"5K": {"error": "需登入永豐（正式環境）"},
                                 "15K": {"error": "需登入永豐（正式環境）"}}
            return
        try:
            end_dt = datetime.strptime(self.date, "%Y%m%d")
        except (ValueError, TypeError):
            end_dt = datetime.now()
        end_dash = end_dt.strftime("%Y-%m-%d")
        start_dash = (end_dt - timedelta(days=_MK_LOOKBACK_DAYS)).strftime(
            "%Y-%m-%d")
        prior_dash = (end_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        prior_bars: list[dict] | None = None      # 前幾日分K只抓一次快取
        while not self._stop.is_set():
            try:
                # 往前抓取：未開盤/剛開盤時，今日分K不足以算 MA20，補前幾日
                if prior_bars is None:
                    prior_bars = self._sj.get_kbars_range(
                        self.code, start_dash, prior_dash) or []
                today = self._sj.get_kbars_range(self.code, end_dash,
                                                 end_dash) or []
                if today:
                    self.intraday = {"bars": [
                        {k: b[k] for k in ("time", "open", "high", "low",
                                           "close", "volume")} for b in today]}
                bars = prior_bars + today
                if bars:
                    self.granville_mk = {
                        "5K": (granville_from_bars(
                            aggregate_minute_bars(bars, 5))
                            or {"error": "分K資料不足"}),
                        "15K": (granville_from_bars(
                            aggregate_minute_bars(bars, 15))
                            or {"error": "分K資料不足"}),
                    }
            except Exception as e:  # noqa: BLE001
                log.warning("intraday poll failed %s: %s", self.code, e)
            if not _is_market_open():
                break                 # 收盤：抓一次即停
            if self._stop.wait(_POLL_SEC):
                break

    def shutdown(self) -> None:
        self._stop.set()
