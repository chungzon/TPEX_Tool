"""TWSE broker buy/sell data — HTTP + OCR captcha + CSV download.

Flow:
1. GET bsMenu.aspx → extract ViewState + captcha image
2. OCR captcha with ddddocr
3. POST form → get JS redirect with StkNo & RecCount
4. GET bsContent.aspx?StkNo=X&RecCount=Y (no v=t) → download CSV
5. Parse CSV into BrokerDataResult
"""

from __future__ import annotations

import logging
import random
import re
import time

from services.broker_data_service import BrokerDataResult, BrokerRecord

log = logging.getLogger(__name__)

_ocr = None
try:
    import ddddocr
    _ocr = ddddocr.DdddOcr(show_ad=False)
except Exception:
    log.warning("ddddocr not available for TWSE captcha")

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0",
]

_QUERY_DELAY_MIN = 4.0
_QUERY_DELAY_MAX = 8.0
_LONG_BREAK_EVERY = 10
_LONG_BREAK_MIN = 15.0
_LONG_BREAK_MAX = 30.0


class TwseBrokerService:
    """Download TWSE broker data via HTTP + OCR + CSV."""

    BSR_URL = "https://bsr.twse.com.tw/bshtm/bsMenu.aspx"
    BSR_CSV = "https://bsr.twse.com.tw/bshtm/bsContent.aspx"

    def __init__(self, cdp_port: int = 9232):
        self._session = None
        self._ready = False
        self._consecutive_errors = 0
        self._query_count = 0

    def _new_session(self):
        import requests
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": random.choice(_USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.7",
            "Referer": self.BSR_URL,
        })

    def _ensure_session(self):
        if self._session is None:
            self._new_session()

    async def initialize(self, on_status=None):
        _s = on_status or (lambda _: None)
        self._ensure_session()
        self._ready = True
        _s("TWSE BSR 就緒")

    async def download(self, stock_code: str,
                       on_status=None) -> BrokerDataResult:
        _s = on_status or (lambda _: None)
        if not self._ready:
            await self.initialize(on_status)
        if _ocr is None:
            raise RuntimeError("ddddocr 未安裝")

        import asyncio as _aio

        max_tries = 10
        for attempt in range(1, max_tries + 1):
            try:
                _s(f"查詢 {stock_code}（第{attempt}次）...")
                # _fetch 全程是同步 requests + time.sleep。market="all" 時
                # 本 worker 和 3 個 Playwright 上櫃 worker 共用同一個 event
                # loop，直接 call 會把 loop 卡住數秒，害上櫃的 click 等到
                # 30s timeout（兩邊都只跑一半就是這樣來的）→ 丟到執行緒跑。
                result = await _aio.get_running_loop().run_in_executor(
                    None, self._fetch, stock_code)
                if result and result.records:
                    self._consecutive_errors = 0
                    self._query_count += 1
                    _s(f"完成！{len(result.records)} 筆")

                    # Pacing
                    if self._query_count % _LONG_BREAK_EVERY == 0:
                        wait = random.uniform(_LONG_BREAK_MIN, _LONG_BREAK_MAX)
                        _s(f"⏸ 休息 {wait:.0f}s...")
                        await _aio.sleep(wait)
                    else:
                        await _aio.sleep(random.uniform(
                            _QUERY_DELAY_MIN, _QUERY_DELAY_MAX))
                    return result
            except _CaptchaWrong:
                await _aio.sleep(random.uniform(1.5, 3.0))
                continue
            except Exception as e:
                self._consecutive_errors += 1
                log.warning("TWSE %s attempt %d: %s", stock_code, attempt, e)
                if "403" in str(e):
                    _s("被封鎖，等待 60 秒...")
                    await _aio.sleep(60)
                    self._new_session()
                    self._consecutive_errors = 0
                elif self._consecutive_errors >= 3:
                    await _aio.sleep(random.uniform(10, 20))
                    self._new_session()
                    self._consecutive_errors = 0
                else:
                    await _aio.sleep(random.uniform(3, 6))

        raise RuntimeError(f"TWSE {stock_code} 查詢失敗（已重試 {max_tries} 次）")

    def _fetch(self, stock_code: str) -> BrokerDataResult:
        """Full flow: captcha → POST → get redirect → download CSV → parse."""
        self._ensure_session()
        s = self._session

        # 1. GET page
        time.sleep(random.uniform(0.5, 1.5))
        resp = s.get(self.BSR_URL, timeout=15)
        resp.raise_for_status()
        html = resp.text

        # 所有 __ 開頭的 hidden 欄位都要原樣回傳。2026-09 起 BSR 多了
        # __VIEWSTATEENCRYPTED，漏帶會讓 ASP.NET 丟例外並 302 到
        # GenericErrorPage.htm（不是驗證碼錯誤），整個上市分點會靜默全失敗。
        # 改成通吃 hidden 欄位，日後再加欄位也不會壞。
        hidden = self._hidden_fields(html)
        if not hidden.get("__VIEWSTATE"):
            raise RuntimeError("無 ViewState")

        # 2. Captcha
        time.sleep(random.uniform(0.5, 1.5))
        cap = re.search(r"src=['\"]?(CaptchaImage\.aspx\?guid=[^'\">\s]+)", html)
        if not cap:
            raise RuntimeError("找不到驗證碼")
        img = s.get("https://bsr.twse.com.tw/bshtm/" + cap.group(1), timeout=10)
        if len(img.content) < 500:
            raise RuntimeError("驗證碼圖片異常")
        code = _ocr.classification(img.content).upper()
        if len(code) != 5:
            raise _CaptchaWrong(f"OCR len={len(code)}")

        # 3. POST
        time.sleep(random.uniform(1.0, 2.5))
        form = {
            "__EVENTTARGET": "", "__EVENTARGUMENT": "", "__LASTFOCUS": "",
            **hidden,
            "RadioButton_Normal": "RadioButton_Normal",
            "TextBox_Stkno": stock_code,
            "CaptchaControl1": code,
            "btnOK": "查詢",
        }
        resp2 = s.post(self.BSR_URL, data=form, timeout=15)
        if resp2.status_code >= 400 or "GenericErrorPage" in resp2.url:
            raise RuntimeError(
                f"BSR 查詢頁回錯誤（status={resp2.status_code}, url={resp2.url}）"
                "，表單欄位可能已改版")
        post_html = resp2.text

        if "驗證碼錯誤" in post_html:
            raise _CaptchaWrong("驗證碼錯誤")

        # 4. Extract redirect → get CSV URL params
        # BSR 成功後有兩種 redirect：帶參數的
        # 'bsContent.aspx?v=t&StkNo=X&RecCount=Y'，以及只靠 session 狀態的
        # 'bsContent.aspx?v=Display'。後者原本被當成解析失敗整檔放棄
        # （上市分點曾整批卡死在這）；其實查詢結果就存在 session，
        # bsContent.aspx 不帶參數即回傳該次查詢的 CSV。
        redirs = re.findall(r"location\.href='([^']+)'", post_html)
        if not redirs:
            raise _CaptchaWrong("無 redirect URL")
        redir_url = next((u for u in redirs if "StkNo=" in u), redirs[0])

        stk_m = re.search(r"StkNo=(\w+)", redir_url)
        rec_m = re.search(r"RecCount=(\d+)", redir_url)
        if stk_m and rec_m:
            params = f"&StkNo={stk_m.group(1)}&RecCount={rec_m.group(1)}"
            html_url = f"{self.BSR_CSV}?v=t{params}"
        elif "bsContent" in redir_url:
            params = ""  # session 狀態模式（v=Display）
            # 這個模式下不帶參數的 ?v=t 只回一個沒有日期/股名表頭的精簡頁，
            # 得照 redirect 給的 ?v=Display 取完整結果頁才抓得到交易日。
            html_url = self.BSR_CSV.rsplit("/", 1)[0] + "/" + redir_url
        else:
            raise RuntimeError(f"無法解析 redirect: {redir_url}")

        # 4b. Get trade date + stock name from the HTML version
        time.sleep(random.uniform(0.3, 0.8))
        resp_html = s.get(html_url, timeout=30)
        html_text = resp_html.text
        # Extract date and name
        trade_date = ""
        stock_name = ""
        dm = re.search(r"(\d{4}/\d{2}/\d{2})", html_text)
        if dm:
            trade_date = dm.group(1)
        nm = re.search(rf"{stock_code}(?:&nbsp;|\s)+([^<&\s]+)", html_text)
        if nm:
            stock_name = nm.group(1).strip()
        # 交易日是 DB 主鍵的一部分，抓不到就別往下寫（會寫出空日期的髒資料）
        if not trade_date:
            raise RuntimeError(f"結果頁無交易日（{html_url}），表頭可能已改版")

        # 5. Download CSV (without v=t → returns CSV not HTML)
        time.sleep(random.uniform(0.5, 1.0))
        csv_url = (f"{self.BSR_CSV}?{params.lstrip('&')}" if params
                   else self.BSR_CSV)
        log.info("TWSE CSV: %s", csv_url)
        resp3 = s.get(csv_url, timeout=30)
        resp3.raise_for_status()
        # TWSE BSR CSV 已由 big5 改為 UTF-8（含 BOM）；優先 utf-8-sig，
        # 失敗才退回 big5（防日後改回）。
        raw = resp3.content
        if raw[:3] == b"\xef\xbb\xbf" or b"\xe5" in raw[:64]:
            csv_text = raw.decode("utf-8-sig", errors="replace")
        else:
            try:
                csv_text = raw.decode("big5", errors="strict")
            except UnicodeDecodeError:
                csv_text = raw.decode("utf-8-sig", errors="replace")

        # 6. Parse CSV
        result = self._parse_csv(csv_text, stock_code)
        # session 狀態模式不帶股號，萬一 session 錯亂會拿到別檔的 CSV，
        # 寫進 DB 就是假資料 → 代碼不符一律當失敗重查。
        if result.stock_code and result.stock_code != stock_code:
            raise RuntimeError(
                f"CSV 股票代碼不符：要求 {stock_code}，"
                f"拿到 {result.stock_code}")
        if trade_date:
            result.trade_date = trade_date
        if stock_name:
            result.stock_name = stock_name
        return result

    @staticmethod
    def _hidden_fields(html: str) -> dict[str, str]:
        """抓出表單所有 hidden 欄位（__VIEWSTATE / __EVENTVALIDATION /
        __VIEWSTATEENCRYPTED …），原樣回傳給 postback。"""
        out: dict[str, str] = {}
        for tag in re.finditer(r"<input\b[^>]*>", html, re.I):
            t = tag.group(0)
            if not re.search(r'type=["\']?hidden', t, re.I):
                continue
            nm = re.search(r'name=["\']?([^"\'\s>]+)', t)
            if not nm:
                continue
            val = re.search(r'value=["\']([^"\']*)["\']', t)
            out[nm.group(1)] = val.group(1) if val else ""
        return out

    @staticmethod
    def _field(html: str, name: str) -> str:
        m = re.search(rf'id="{name}"[^>]*value="([^"]*)"', html)
        if m:
            return m.group(1)
        m = re.search(rf'name="{name}"[^>]*value="([^"]*)"', html)
        return m.group(1) if m else ""

    @staticmethod
    def _parse_csv(csv_text: str, stock_code: str) -> BrokerDataResult:
        """Parse BSR CSV into BrokerDataResult.

        CSV format:
          Line 0: 券商買賣股票成交價量資訊
          Line 1: 股票代碼,="2330"
          Line 2: 序號,券商,價格,買進股數,賣出股數,,序號,券商,價格,買進股數,賣出股數
          Line 3+: data (two records per line separated by ,,)
        """
        result = BrokerDataResult(stock_code=stock_code)
        lines = csv_text.strip().split("\n")

        if len(lines) < 3:
            return result

        # Parse stock code from line 1
        code_m = re.search(r'="?(\d+)"?', lines[1])
        if code_m:
            result.stock_code = code_m.group(1)

        # Parse data rows (from line 3 onward)
        for line in lines[3:]:
            line = line.strip()
            if not line:
                continue

            # Each line has two records separated by ,,
            # Format: seq,broker,price,buy,sell,,seq,broker,price,buy,sell
            halves = line.split(",,")
            for half in halves:
                half = half.strip()
                if not half:
                    continue
                # \u6b04\u4f4d\u53ef\u80fd\u88ab\u96d9\u5f15\u865f\u5305\u4f4f\uff08TWSE CSV \u5168\u6b04\u52a0\u5f15\u865f\uff09\uff0c\u5148\u53bb\u5f15\u865f
                parts = [p.strip().strip('"').strip() for p in half.split(",")]
                if len(parts) < 5:
                    continue

                seq = parts[0]
                if not seq or not seq.replace(",", "").isdigit():
                    continue

                broker = parts[1].replace("\u3000", " ")
                price = parts[2]
                buy = parts[3].replace(",", "")
                sell = parts[4].replace(",", "")

                # Extract broker code + name
                # 代碼為 4 碼英數（如 1020、9A00、102A、888K、9B2a），原本只認 4 位數字開頭，
                # 含字母的代碼沒被切開 → 存成空代碼 + 「9A00永豐金」這種名稱
                bm = re.match(r"^([0-9][0-9A-Za-z]{3})\s*(.*)", broker)
                if bm:
                    broker_name = f"{bm.group(1)} {bm.group(2)}".strip()
                else:
                    broker_name = broker

                # Set stock name from first broker record
                if not result.stock_name and bm:
                    pass  # name not in CSV per-record

                result.records.append(BrokerRecord(
                    seq=seq,
                    broker_name=broker_name,
                    price=price,
                    buy_volume=buy,
                    sell_volume=sell,
                ))

        log.info("TWSE CSV parsed: %s -> %d records", stock_code, len(result.records))
        return result

    async def shutdown(self):
        if self._session:
            self._session.close()
            self._session = None
        self._ready = False

    async def reset_for_next_query(self):
        import asyncio
        await asyncio.sleep(random.uniform(1.0, 2.0))
        if self._query_count > 0 and self._query_count % 50 == 0:
            self._new_session()


class _CaptchaWrong(Exception):
    pass
