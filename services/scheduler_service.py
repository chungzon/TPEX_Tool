"""In-app scheduler — runs batch download at a configured daily time.

Reuses BatchDownloadViewModel for the actual download so all pacing,
anti-detection, DB writes, and skip-existing logic stay in one place.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from services.config_service import ConfigService

log = logging.getLogger(__name__)

# 分點覆蓋率達此比例才算「當日已下載完成」，低於就續跑補齊缺口。
# 不設 1.0：少數個股（停牌、全日無成交）本來就查不到資料，永遠補不滿。
_COVERAGE_OK = 0.97


class SchedulerService:
    """Timer-based daily scheduler that downloads broker data."""

    def __init__(
        self,
        config: ConfigService,
        on_status: Callable[[str], None] | None = None,
    ):
        self._config = config
        self._on_status = on_status or (lambda _: None)
        self._timer: threading.Timer | None = None
        self._running = False
        self._cancel_event = threading.Event()
        self.next_run: datetime | None = None
        self.last_result: str = ""
        self.last_run_time: str = ""
        self.active_vm = None  # BatchDownloadViewModel while running

    # -- Public API --

    def start(self) -> None:
        """Schedule next run based on config time."""
        self._cancel_timer()
        self._cancel_event.clear()
        time_str = self._config.get("scheduler_time") or "18:00"
        delay = self._seconds_until(time_str)
        self.next_run = datetime.now() + timedelta(seconds=delay)
        self._status(f"排程已啟動，下次執行：{self.next_run.strftime('%Y-%m-%d %H:%M')}")
        log.info("Scheduler armed: next run in %.0f seconds at %s",
                 delay, self.next_run)
        self._timer = threading.Timer(delay, self._on_trigger)
        self._timer.daemon = True
        self._timer.start()

    def stop(self) -> None:
        """Cancel pending timer and signal running download to stop."""
        self._cancel_event.set()
        self._cancel_timer()
        self.next_run = None

    def reschedule(self) -> None:
        """Restart with current config."""
        self.stop()
        if self._config.get("scheduler_enabled"):
            self.start()
        else:
            self._status("排程已停用")

    def run_now(self, market: str = "all") -> None:
        """Trigger an immediate download. market='otc'|'twse'|'all'."""
        if self._running:
            self._status("下載正在執行中，請稍候")
            return
        self._cancel_event.clear()

        def _manual_run():
            self._running = True
            label = {"otc": "上櫃", "twse": "上市", "all": "上櫃+上市"}.get(market, market)
            self._status(f"手動下載開始（{label}）...")
            log.info("Manual download triggered: %s", market)
            try:
                self._run_download(market=market)
            except Exception as e:
                self.last_result = f"錯誤：{e}"
                self._status(f"下載失敗：{e}")
                log.exception("Manual download failed")
            finally:
                self._running = False
                self.last_run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        threading.Thread(target=_manual_run, daemon=True).start()

    @property
    def is_running(self) -> bool:
        return self._running

    # -- Internal --

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    @staticmethod
    def _seconds_until(time_str: str) -> float:
        """Seconds from now until next occurrence of HH:MM today/tomorrow."""
        now = datetime.now()
        parts = time_str.split(":")
        target_h = int(parts[0]) if len(parts) > 0 else 18
        target_m = int(parts[1]) if len(parts) > 1 else 0
        target = now.replace(hour=target_h, minute=target_m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    def _on_trigger(self) -> None:
        """Called by Timer when scheduled time arrives."""
        if self._cancel_event.is_set():
            return
        self._running = True
        self._status("排程下載開始...")
        log.info("Scheduler triggered, starting download")
        try:
            self._run_download()
        except Exception as e:
            self.last_result = f"錯誤：{e}"
            self._status(f"排程執行失敗：{e}")
            log.exception("Scheduler download failed")
        finally:
            self._running = False
            self.last_run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # Schedule next day
            if self._config.get("scheduler_enabled") and not self._cancel_event.is_set():
                self.start()

    def _run_download(self, market: str = "all") -> None:
        """Download broker data. market='otc'|'twse'|'all'."""
        self.last_result = ""
        otc_codes = self._config.get("stock_codes") or []
        twse_codes = self._config.get("twse_stock_codes") or []

        if market == "otc":
            codes = otc_codes
        elif market == "twse":
            codes = twse_codes
        else:
            codes = otc_codes + twse_codes

        if not codes:
            self.last_result = "尚未設定股票清單，請先按「更新清單」"
            self._status(self.last_result)
            log.warning("No stock_codes for market=%s", market)
            return

        # Get latest trading date to avoid querying on non-trading days
        trading_date = ""
        try:
            if market in ("otc", "all"):
                from services.tpex_api_service import get_latest_otc_trading_date
                trading_date = get_latest_otc_trading_date()
            if market in ("twse", "all") and not trading_date:
                from services.twse_api_service import get_latest_twse_trading_date
                trading_date = get_latest_twse_trading_date()
            if trading_date:
                self._status(f"最近交易日：{trading_date}")
                log.info("Latest trading date: %s", trading_date)
        except Exception as e:
            log.warning("Failed to get latest trading date: %s", e)

        # 日期端點改版失效時，退回本地最近平日，確保輔助資料(三大法人+避險+融資融券)仍下載
        if not trading_date:
            d = datetime.now()
            # 收盤資料約 15:00 後才出；之前（含跨午夜續跑）應視為前一交易日，
            # 否則「只補缺口」會拿今天比對 → 誤判全缺、整批重查
            if d.hour < 15:
                d -= timedelta(days=1)
            while d.weekday() >= 5:
                d -= timedelta(days=1)
            trading_date = d.strftime("%Y-%m-%d")
            self._status(f"（無法取得最新交易日，改用最近平日 {trading_date}）")
            log.warning("Trading-date endpoints unavailable; fallback to %s",
                        trading_date)

        label = {"otc": "上櫃", "twse": "上市", "all": "上櫃+上市"}.get(market, market)
        date_info = f"（交易日 {trading_date}）" if trading_date else ""
        self._status(f"分點資料下載（{label} {len(codes)} 檔）{date_info}...")
        log.info("Broker data download: market=%s, %d stocks, date=%s",
                 market, len(codes), trading_date)

        # 補助資料：三大法人 + 融資融券（兩端都支援歷史日期，自動補齊）
        if trading_date:
            try:
                self._download_aux(trading_date, market)
            except Exception as e:
                log.warning("Aux data download failed: %s", e)
                self._status(f"輔助資料下載失敗（不影響主流程）：{e}")

        # Check if we already have data for this trading date.
        # 用「覆蓋率」判斷，不抽單檔：下載中途斷線（例如上市只跑完 166/1093）
        # 時，清單第一檔早就寫入了，抽查會誤判整批已存在而再也補不回來。
        if trading_date:
            from services.db_service import DbService
            db = DbService()
            try:
                db.connect()
                have = db.get_broker_stocks_by_date(trading_date)
                targets: list[tuple[str, list[str]]] = []
                if market in ("otc", "all") and otc_codes:
                    targets.append(("上櫃", otc_codes))
                if market in ("twse", "all") and twse_codes:
                    targets.append(("上市", twse_codes))
                gaps: list[str] = []
                missing: dict[str, list[str]] = {}
                for lbl, lst in targets:
                    miss = [c for c in lst if c not in have]
                    missing[lbl] = miss
                    if len(miss) > len(lst) * (1.0 - _COVERAGE_OK):
                        gaps.append(f"{lbl}缺 {len(miss)}/{len(lst)}")
                if targets and not gaps:
                    self.last_result = f"{trading_date} 資料已存在，跳過"
                    self._status(self.last_result)
                    log.info("Data for %s already exists, skipping", trading_date)
                    return
                if gaps and have:
                    # 只跑缺的：已下載的個股若照跑，每檔仍要實際連線查一次
                    # （skip_existing 是查完才比對），幾百檔就是好幾小時白等。
                    otc_codes = missing.get("上櫃", otc_codes)
                    twse_codes = missing.get("上市", twse_codes)
                    codes = (otc_codes if market == "otc"
                             else twse_codes if market == "twse"
                             else otc_codes + twse_codes)
                    self._status(f"{trading_date} {'、'.join(gaps)}，只補缺口")
                    log.info("Resuming %s, missing only: %s", trading_date, gaps)
                elif gaps:
                    self._status(f"{trading_date} {'、'.join(gaps)}，續跑")
                    log.info("Incomplete data for %s: %s", trading_date, gaps)
            except Exception:
                pass
            finally:
                db.close()

        from viewmodels.batch_download_viewmodel import BatchDownloadViewModel

        # market="all"：上櫃(Playwright)+上市(HTTP+OCR) 資源互不衝突，同時並行下載
        if market == "all":
            self._status(
                f"上櫃+上市同時下載（櫃 {len(otc_codes)} + 市 {len(twse_codes)} 檔）...")
            self._run_single_batch(otc_codes + twse_codes, "all")
        else:
            self._run_single_batch(codes, market)

        self.last_result = (self.last_result or "").strip() or "已完成"
        self._status(f"完成：{self.last_result}")
        log.info("Download result: %s", self.last_result)

    @staticmethod
    def _recent_weekdays(end_date: str, n: int) -> list[str]:
        """由 end_date（yyyy-mm-dd）往回取 n 個平日（含當日），新到舊。"""
        try:
            d = datetime.strptime(end_date, "%Y-%m-%d")
        except (ValueError, TypeError):
            d = datetime.now()
        out: list[str] = []
        while len(out) < n:
            if d.weekday() < 5:
                out.append(d.strftime("%Y-%m-%d"))
            d -= timedelta(days=1)
        return out

    def _download_aux(self, trading_date: str, market: str) -> None:
        """下載三大法人（含自營避險）+ 融資融券 + 上市每日行情，依 market 決定上櫃/上市/兩者。

        近 3 個平日一起補（MERGE 幂等），避免日期端點失效或當日尚未公布時漏抓；
        三大法人/融資融券端點皆為「全市場單一查詢」，涵蓋所有上市/上櫃股票。
        """
        from services.db_service import DbService

        do_otc = market in ("otc", "all")
        do_twse = market in ("twse", "all")
        dates = self._recent_weekdays(trading_date, 3)
        insti_total = 0
        margin_total = 0
        price_total = 0

        db = DbService()
        try:
            db.connect()
            db.ensure_tables()
            for ds in dates:
                # --- 三大法人（含避險）---
                if do_otc:
                    try:
                        from services.insti_service import fetch_insti_daily
                        rows = fetch_insti_daily(ds)
                        if rows:
                            insti_total += db.save_insti_daily_batch(rows)
                    except Exception as e:
                        log.warning("OTC insti %s failed: %s", ds, e)
                if do_twse:
                    try:
                        from services.twse_api_service import fetch_twse_insti_daily
                        from services.insti_service import InstiDaily
                        raw = fetch_twse_insti_daily(ds)
                        if raw:
                            objs = [InstiDaily(**r) for r in raw]
                            insti_total += db.save_insti_daily_batch(objs)
                    except Exception as e:
                        log.warning("TWSE insti %s failed: %s", ds, e)
                # --- 上市每日行情（BSR 分點不帶 OHLC，日線 / 位階要靠這裡）---
                if do_twse:
                    try:
                        from services.backfill_service import fetch_twse_daily
                        rows = fetch_twse_daily(ds)
                        if rows:
                            price_total += db.save_daily_summary_batch(rows)
                    except Exception as e:
                        log.warning("TWSE daily quote %s failed: %s", ds, e)
                # --- 融資融券 ---
                if do_otc:
                    try:
                        from services.margin_service import fetch_otc_margin
                        rows = fetch_otc_margin(ds)
                        if rows:
                            margin_total += db.save_margin_daily_batch(rows)
                    except Exception as e:
                        log.warning("OTC margin %s failed: %s", ds, e)
                if do_twse:
                    try:
                        from services.margin_service import fetch_twse_margin
                        rows = fetch_twse_margin(ds)
                        if rows:
                            margin_total += db.save_margin_daily_batch(rows)
                    except Exception as e:
                        log.warning("TWSE margin %s failed: %s", ds, e)
                self._status(f"輔助資料 近{len(dates)}日：三大法人+避險 {insti_total} 筆"
                             f"、融資融券 {margin_total} 筆"
                             + (f"、上市行情 {price_total} 筆" if price_total else ""))
            log.info("Aux download: insti=%d margin=%d twse_price=%d over %s",
                     insti_total, margin_total, price_total, dates)
        finally:
            try:
                db.close()
            except Exception:
                pass
        aux_results = []
        if insti_total:
            aux_results.append(f"三大法人+避險 {insti_total}")
        if margin_total:
            aux_results.append(f"融資融券 {margin_total}")
        if price_total:
            aux_results.append(f"上市行情 {price_total}")
        if aux_results:
            self.last_result = (self.last_result or "") + \
                " ｜ 輔助資料：" + "、".join(aux_results)

    def _run_single_batch(self, codes: list[str], market: str):
        """Run a batch download for one market and wait for completion."""
        from viewmodels.batch_download_viewmodel import BatchDownloadViewModel

        vm = BatchDownloadViewModel()
        self.active_vm = vm
        vm.start_batch(", ".join(codes), skip_existing=True, market=market)
        time.sleep(1)

        while vm.is_downloading:
            if self._cancel_event.is_set():
                vm.cancel()
                self._status("已取消")
                for _ in range(30):
                    if not vm.is_downloading:
                        break
                    time.sleep(1)
                break
            time.sleep(3)

        # Extract result
        log_text = vm.log_text or ""
        summary = ""
        for line in reversed(log_text.splitlines()):
            line = line.strip()
            if line and ("成功" in line or "結束" in line):
                summary = line
                break

        label = {"otc": "上櫃", "twse": "上市", "all": "上櫃+上市"}.get(
            market, market)
        if summary:
            self._status(f"{label}：{summary}")
        self.last_result = (self.last_result or "") + f" {label}：{summary or '完成'}"

        self.active_vm = None
        vm.shutdown()

    def _verify_download(self, codes: list[str], broker_log: str) -> str:
        """Check which stocks failed or were missing from today's download."""
        # Parse the log to find error lines
        error_codes = []
        for line in broker_log.splitlines():
            if "錯誤" in line:
                # Extract stock code from lines like "[W1][6180] 錯誤：..."
                for code in codes:
                    if f"[{code}]" in line:
                        error_codes.append(code)
                        break

        # Deduplicate
        error_codes = list(dict.fromkeys(error_codes))

        if not error_codes:
            self._status("驗證通過：所有股票下載成功")
            return "驗證通過"
        else:
            msg = f"驗證：{len(error_codes)} 檔下載失敗"
            self._status(f"{msg}（{', '.join(error_codes[:10])}...）")
            log.warning("Failed stocks: %s", error_codes)

            # Auto-retry failed stocks
            if len(error_codes) <= 30 and not self._cancel_event.is_set():
                self._status(f"自動重試 {len(error_codes)} 檔失敗的股票...")
                log.info("Auto-retrying %d failed stocks", len(error_codes))

                from viewmodels.batch_download_viewmodel import BatchDownloadViewModel
                vm2 = BatchDownloadViewModel(num_workers=1)  # single worker for retry
                self.active_vm = vm2
                vm2.start_batch(", ".join(error_codes), skip_existing=True)
                time.sleep(1)

                while vm2.is_downloading:
                    if self._cancel_event.is_set():
                        vm2.cancel()
                        break
                    time.sleep(3)

                self.active_vm = None
                vm2.shutdown()
                return f"重試 {len(error_codes)} 檔"
            else:
                return msg

    def _status(self, msg: str) -> None:
        self._on_status(msg)
