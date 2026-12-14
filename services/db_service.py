"""Database service for storing broker trading statistics into MSSQL."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pymssql

from services.broker_data_service import BrokerDataResult, BrokerRecord


def _normalize_date(raw: str) -> str:
    """Convert ROC date to 'yyyy-mm-dd'.

    Supported inputs:
      - '115年4月13日'  -> '2026-04-13'  (ROC calendar with 年/月/日)
      - '114/04/10'     -> '2025-04-10'  (ROC with slashes)
      - '2025/04/10'    -> '2025-04-10'
      - '2025-04-10'    -> '2025-04-10'  (already correct)
    """
    raw = raw.strip()
    # Already yyyy-mm-dd
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw
    # ROC with 年月日: '115年4月13日'
    m = re.match(r"^(\d{1,3})年(\d{1,2})月(\d{1,2})日$", raw)
    if m:
        year = int(m.group(1)) + 1911
        return f"{year}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # yyyy/mm/dd
    m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", raw)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # ROC: yyy/mm/dd
    m = re.match(r"^(\d{1,3})/(\d{1,2})/(\d{1,2})$", raw)
    if m:
        year = int(m.group(1)) + 1911
        return f"{year}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # Fallback: return as-is
    return raw


# ---------------------------------------------------------------------------
# Aggregation helper — weighted average prices per broker
# ---------------------------------------------------------------------------

def _parse_vol(v: str) -> int:
    try:
        return int(v.replace(",", "").replace(" ", ""))
    except (ValueError, AttributeError):
        return 0


def _parse_price(v: str) -> float:
    try:
        return float(v.replace(",", "").replace(" ", ""))
    except (ValueError, AttributeError):
        return 0.0


def _split_broker(raw_name: str) -> tuple[str, str]:
    """Split raw broker string like '9A00 永豐金-博愛' into (code, name).

    Returns:
        (broker_code, broker_name)  e.g. ('9A00', '永豐金-博愛')
        If no code prefix found, returns ('', raw_name).
    """
    raw_name = raw_name.strip()
    m = re.match(r"^([A-Za-z0-9]{2,6})\s+(.+)$", raw_name)
    if m:
        return m.group(1), m.group(2).strip()
    return "", raw_name


@dataclass
class BrokerAgg:
    broker_code: str              # e.g. '9A00'
    broker_name: str              # e.g. '永豐金-博愛'
    buy_volume: int = 0
    sell_volume: int = 0
    net_volume: int = 0
    avg_buy_price: float | None = None
    avg_sell_price: float | None = None
    avg_price: float | None = None      # weighted by total volume (buy+sell)


def aggregate_brokers(records: list[BrokerRecord]) -> list[BrokerAgg]:
    """Group raw records by broker_name and compute weighted average prices."""
    # Accumulators: broker -> [buy_vol, sell_vol, buy_cost, sell_cost, total_cost, total_vol]
    acc: dict[str, list[float]] = {}

    for rec in records:
        bv = _parse_vol(rec.buy_volume)
        sv = _parse_vol(rec.sell_volume)
        price = _parse_price(rec.price)

        if rec.broker_name not in acc:
            acc[rec.broker_name] = [0, 0, 0.0, 0.0, 0.0, 0]

        a = acc[rec.broker_name]
        a[0] += bv
        a[1] += sv
        a[2] += price * bv   # buy cost
        a[3] += price * sv   # sell cost
        a[4] += price * (bv + sv)  # total cost
        a[5] += bv + sv            # total volume

    result: list[BrokerAgg] = []
    for broker_raw, (bv, sv, bc, sc, tc, tv) in acc.items():
        bv = int(bv)
        sv = int(sv)
        code, name = _split_broker(broker_raw)
        agg = BrokerAgg(
            broker_code=code,
            broker_name=name,
            buy_volume=bv,
            sell_volume=sv,
            net_volume=bv - sv,
            avg_buy_price=round(bc / bv, 2) if bv > 0 else None,
            avg_sell_price=round(sc / sv, 2) if sv > 0 else None,
            avg_price=round(tc / tv, 2) if tv > 0 else None,
        )
        result.append(agg)

    return result


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_DDL_STOCK_DAILY_SUMMARY = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'StockDailySummary'
)
CREATE TABLE StockDailySummary (
    id            INT IDENTITY(1,1) PRIMARY KEY,
    stock_code    NVARCHAR(10)   NOT NULL,
    stock_name    NVARCHAR(50)   NULL,
    trade_date    DATE           NOT NULL,
    total_trades  NVARCHAR(20)   NULL,
    total_amount  NVARCHAR(30)   NULL,
    total_volume  NVARCHAR(30)   NULL,
    open_price    NVARCHAR(20)   NULL,
    high_price    NVARCHAR(20)   NULL,
    low_price     NVARCHAR(20)   NULL,
    close_price   NVARCHAR(20)   NULL,
    created_at    DATETIME       DEFAULT GETDATE(),

    CONSTRAINT UQ_StockDailySummary
        UNIQUE (stock_code, trade_date)
);
"""

_DDL_BROKER_DAILY_STATS = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'BrokerDailyStats'
)
CREATE TABLE BrokerDailyStats (
    id             INT IDENTITY(1,1) PRIMARY KEY,
    stock_code     NVARCHAR(10)    NOT NULL,
    trade_date     DATE            NOT NULL,
    broker_code    NVARCHAR(10)    NOT NULL DEFAULT '',
    broker_name    NVARCHAR(100)   NOT NULL,
    buy_volume     INT             NOT NULL DEFAULT 0,
    sell_volume    INT             NOT NULL DEFAULT 0,
    net_volume     INT             NOT NULL DEFAULT 0,
    avg_buy_price  DECIMAL(10,2)   NULL,
    avg_sell_price DECIMAL(10,2)   NULL,
    avg_price      DECIMAL(10,2)   NULL,
    created_at     DATETIME        DEFAULT GETDATE(),

    CONSTRAINT UQ_BrokerDailyStats
        UNIQUE (stock_code, trade_date, broker_code, broker_name)
);
"""

_DDL_INDEX = """
IF NOT EXISTS (
    SELECT * FROM sys.indexes
    WHERE name = 'IX_BrokerDailyStats_stock_date'
)
CREATE INDEX IX_BrokerDailyStats_stock_date
    ON BrokerDailyStats (stock_code, trade_date);
"""

_DDL_HOLDER_DISTRIBUTION = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'StockHolderDistribution'
)
CREATE TABLE StockHolderDistribution (
    id            INT IDENTITY(1,1) PRIMARY KEY,
    stock_code    NVARCHAR(10)   NOT NULL,
    report_date   DATE           NOT NULL,
    level         NVARCHAR(5)    NOT NULL,
    level_label   NVARCHAR(50)   NOT NULL,
    holders       INT            NOT NULL DEFAULT 0,
    shares        BIGINT         NOT NULL DEFAULT 0,
    pct           DECIMAL(8,4)   NOT NULL DEFAULT 0,
    created_at    DATETIME       DEFAULT GETDATE(),

    CONSTRAINT UQ_HolderDist
        UNIQUE (stock_code, report_date, level)
);
"""

_DDL_MARGIN_DAILY = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'MarginDailyTrade'
)
CREATE TABLE MarginDailyTrade (
    id              INT IDENTITY(1,1) PRIMARY KEY,
    stock_code      NVARCHAR(10)  NOT NULL,
    trade_date      DATE          NOT NULL,
    margin_buy      INT           NOT NULL DEFAULT 0,
    margin_sell     INT           NOT NULL DEFAULT 0,
    margin_cash     INT           NOT NULL DEFAULT 0,
    margin_balance  INT           NOT NULL DEFAULT 0,
    short_sell      INT           NOT NULL DEFAULT 0,
    short_cover     INT           NOT NULL DEFAULT 0,
    short_cash      INT           NOT NULL DEFAULT 0,
    short_balance   INT           NOT NULL DEFAULT 0,
    offset_volume   INT           NOT NULL DEFAULT 0,
    created_at      DATETIME      DEFAULT GETDATE(),

    CONSTRAINT UQ_MarginDaily
        UNIQUE (stock_code, trade_date)
);
"""

_DDL_INSTI_DAILY = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'InstiDailyTrade'
)
CREATE TABLE InstiDailyTrade (
    id                INT IDENTITY(1,1) PRIMARY KEY,
    stock_code        NVARCHAR(10)  NOT NULL,
    trade_date        DATE          NOT NULL,
    foreign_buy       INT           NOT NULL DEFAULT 0,
    foreign_sell      INT           NOT NULL DEFAULT 0,
    foreign_net       INT           NOT NULL DEFAULT 0,
    trust_buy         INT           NOT NULL DEFAULT 0,
    trust_sell        INT           NOT NULL DEFAULT 0,
    trust_net         INT           NOT NULL DEFAULT 0,
    dealer_self_buy   INT           NOT NULL DEFAULT 0,
    dealer_self_sell  INT           NOT NULL DEFAULT 0,
    dealer_self_net   INT           NOT NULL DEFAULT 0,
    dealer_hedge_buy  INT           NOT NULL DEFAULT 0,
    dealer_hedge_sell INT           NOT NULL DEFAULT 0,
    dealer_hedge_net  INT           NOT NULL DEFAULT 0,
    three_insti_net   INT           NOT NULL DEFAULT 0,
    created_at        DATETIME      DEFAULT GETDATE(),

    CONSTRAINT UQ_InstiDaily
        UNIQUE (stock_code, trade_date)
);
"""


_DDL_BROKER_PROFILE = """
IF NOT EXISTS (
    SELECT * FROM sys.tables WHERE name = 'BrokerStockProfile'
)
CREATE TABLE BrokerStockProfile (
    id               INT IDENTITY(1,1) PRIMARY KEY,
    stock_code       NVARCHAR(10)   NOT NULL,
    broker_code      NVARCHAR(10)   NOT NULL,
    broker_name      NVARCHAR(100)  NOT NULL DEFAULT '',
    style            NVARCHAR(10)   NOT NULL,   -- 隔日沖/短沖/波段/混合
    flip_ratio       DECIMAL(6,4)   NOT NULL DEFAULT 0,
    short_ratio      DECIMAL(6,4)   NOT NULL DEFAULT 0,
    swing_ratio      DECIMAL(6,4)   NOT NULL DEFAULT 0,
    churn_ratio      DECIMAL(6,4)   NOT NULL DEFAULT 0,
    avg_hold_days    DECIMAL(8,2)   NOT NULL DEFAULT 0,
    active_days      INT            NOT NULL DEFAULT 0,
    buy_lots         INT            NOT NULL DEFAULT 0,
    sell_lots        INT            NOT NULL DEFAULT 0,
    net_lots         INT            NOT NULL DEFAULT 0,
    open_lots        INT            NOT NULL DEFAULT 0,
    orphan_sell_lots INT            NOT NULL DEFAULT 0,
    window_start     DATE           NULL,
    window_end       DATE           NULL,
    updated_at       DATETIME       DEFAULT GETDATE(),

    -- 鍵含 broker_name：約三成列的 broker_code 為空字串（上市 BSR 不給代碼），
    -- 只用 code 會把數百家分點塞進同一筆。
    CONSTRAINT UQ_BrokerStockProfile
        UNIQUE (stock_code, broker_code, broker_name)
);
"""

_DDL_BROKER_PROFILE_INDEX = """
IF NOT EXISTS (
    SELECT * FROM sys.indexes WHERE name = 'IX_BrokerStockProfile_style'
)
CREATE INDEX IX_BrokerStockProfile_style
    ON BrokerStockProfile (style, stock_code);
"""


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class DbService:
    """Manages MSSQL connection and broker data persistence."""

    def __init__(
        self,
        server: str = "127.0.0.1:1433",
        user: str = "TSE_USER",
        password: str = "fuckme",
        database: str = "TSE",
    ):
        self._conn_params = dict(
            server=server, user=user, password=password, database=database,
        )
        self._conn: pymssql.Connection | None = None

    # -- Connection ---------------------------------------------------------

    def connect(self):
        if self._conn is None:
            self._conn = pymssql.connect(**self._conn_params)

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def _cursor(self):
        self.connect()
        return self._conn.cursor()

    # -- DDL ----------------------------------------------------------------

    def ensure_tables(self):
        """Create tables and indexes if they don't exist.

        Also checks if existing tables have the correct schema and
        recreates them if needed (e.g. trade_date should be DATE).
        """
        cur = self._cursor()

        # Check if StockDailySummary.trade_date is still nvarchar (old schema)
        cur.execute("""
            SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME='StockDailySummary' AND COLUMN_NAME='trade_date'
        """)
        row = cur.fetchone()
        if row and row[0] != "date":
            cur.execute("DROP TABLE StockDailySummary")

        # Check if BrokerDailyStats is missing broker_code (old schema)
        cur.execute("""
            SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME='BrokerDailyStats' AND COLUMN_NAME='broker_code'
        """)
        if not cur.fetchone():
            cur.execute("""
                IF EXISTS (SELECT * FROM sys.tables WHERE name='BrokerDailyStats')
                DROP TABLE BrokerDailyStats
            """)

        cur.execute(_DDL_STOCK_DAILY_SUMMARY)
        cur.execute(_DDL_BROKER_DAILY_STATS)
        cur.execute(_DDL_INDEX)
        cur.execute(_DDL_HOLDER_DISTRIBUTION)
        cur.execute(_DDL_INSTI_DAILY)
        cur.execute(_DDL_MARGIN_DAILY)
        # BrokerStockProfile 舊版以毛額判「當沖」且鍵不含 broker_name，
        # 兩者都會算錯；偵測到舊結構直接重建（內容本就是可重算的衍生資料）。
        cur.execute("""
            SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME='BrokerStockProfile' AND COLUMN_NAME='day_ratio'
        """)
        if cur.fetchone():
            cur.execute("DROP TABLE BrokerStockProfile")
        cur.execute(_DDL_BROKER_PROFILE)
        cur.execute(_DDL_BROKER_PROFILE_INDEX)
        self._conn.commit()

    # -- Write --------------------------------------------------------------

    def save_result(self, result: BrokerDataResult):
        """Aggregate and save a single stock's broker data into the DB.

        Uses MERGE (upsert) so re-downloading the same stock+date overwrites
        cleanly without duplicate errors.
        """
        cur = self._cursor()
        trade_date = _normalize_date(result.trade_date)

        # Clean stock_name: '1815 富喬' -> '富喬'
        stock_name = re.sub(r"^\d+\s+", "", result.stock_name).strip() or result.stock_name

        # 1. Upsert summary
        cur.execute("""
            MERGE StockDailySummary AS tgt
            USING (SELECT %s AS stock_code, %s AS trade_date) AS src
                ON tgt.stock_code = src.stock_code
               AND tgt.trade_date = src.trade_date
            WHEN MATCHED THEN UPDATE SET
                -- 空字串不覆蓋既有值：上市 BSR 分點下載不帶行情，原本每次下載
                -- 都把補資料寫入的 OHLC 洗成空白（上市日線因此幾乎全空）
                stock_name   = COALESCE(NULLIF(%s, ''), tgt.stock_name),
                total_trades = COALESCE(NULLIF(%s, ''), tgt.total_trades),
                total_amount = COALESCE(NULLIF(%s, ''), tgt.total_amount),
                total_volume = COALESCE(NULLIF(%s, ''), tgt.total_volume),
                open_price   = COALESCE(NULLIF(%s, ''), tgt.open_price),
                high_price   = COALESCE(NULLIF(%s, ''), tgt.high_price),
                low_price    = COALESCE(NULLIF(%s, ''), tgt.low_price),
                close_price  = COALESCE(NULLIF(%s, ''), tgt.close_price)
            WHEN NOT MATCHED THEN INSERT (
                stock_code, trade_date, stock_name,
                total_trades, total_amount, total_volume,
                open_price, high_price, low_price, close_price
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
        """, (
            result.stock_code, trade_date,
            # UPDATE values
            stock_name, result.total_trades, result.total_amount,
            result.total_volume, result.open_price, result.high_price,
            result.low_price, result.close_price,
            # INSERT values
            result.stock_code, trade_date, stock_name,
            result.total_trades, result.total_amount, result.total_volume,
            result.open_price, result.high_price, result.low_price,
            result.close_price,
        ))

        # 2. Aggregate broker records and upsert each
        agg_list = aggregate_brokers(result.records)

        for agg in agg_list:
            cur.execute("""
                MERGE BrokerDailyStats AS tgt
                USING (SELECT %s AS stock_code, %s AS trade_date,
                              %s AS broker_code, %s AS broker_name) AS src
                    ON tgt.stock_code  = src.stock_code
                   AND tgt.trade_date  = src.trade_date
                   AND tgt.broker_code = src.broker_code
                   AND tgt.broker_name = src.broker_name
                WHEN MATCHED THEN UPDATE SET
                    buy_volume     = %s,
                    sell_volume    = %s,
                    net_volume     = %s,
                    avg_buy_price  = %s,
                    avg_sell_price = %s,
                    avg_price      = %s
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, trade_date, broker_code, broker_name,
                    buy_volume, sell_volume, net_volume,
                    avg_buy_price, avg_sell_price, avg_price
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """, (
                result.stock_code, trade_date, agg.broker_code, agg.broker_name,
                # UPDATE
                agg.buy_volume, agg.sell_volume, agg.net_volume,
                agg.avg_buy_price, agg.avg_sell_price, agg.avg_price,
                # INSERT
                result.stock_code, trade_date, agg.broker_code, agg.broker_name,
                agg.buy_volume, agg.sell_volume, agg.net_volume,
                agg.avg_buy_price, agg.avg_sell_price, agg.avg_price,
            ))

        self._conn.commit()
        return len(agg_list)

    # -- Broker style profile (分點風格) -------------------------------------

    def save_broker_profiles(self, rows: list[dict]) -> int:
        """Upsert 分點風格分類結果（broker_profile_service 產出）。

        以 (stock_code, broker_code) 為鍵 MERGE，重算可直接覆蓋。
        rows 欄位見 broker_profile_service.classify_series。
        """
        cur = self._cursor()
        count = 0
        for r in rows:
            code = r.get("stock_code", "")
            bc = r.get("broker_code", "")
            if not code or not bc:
                continue
            bn = r.get("broker_name", "")
            vals = (
                r.get("label", ""),
                r.get("flip_ratio", 0), r.get("short_ratio", 0),
                r.get("swing_ratio", 0), r.get("churn_ratio", 0),
                r.get("avg_hold_days", 0), r.get("active_days", 0),
                r.get("buy_lots", 0), r.get("sell_lots", 0),
                r.get("net_lots", 0), r.get("open_lots", 0),
                r.get("orphan_sell_lots", 0),
                _normalize_date(r.get("window_start", "")) or None,
                _normalize_date(r.get("window_end", "")) or None,
            )
            cur.execute("""
                MERGE BrokerStockProfile AS tgt
                USING (SELECT %s AS stock_code, %s AS broker_code,
                              %s AS broker_name) AS src
                    ON tgt.stock_code = src.stock_code
                   AND tgt.broker_code = src.broker_code
                   AND tgt.broker_name = src.broker_name
                WHEN MATCHED THEN UPDATE SET
                    style=%s,
                    flip_ratio=%s, short_ratio=%s, swing_ratio=%s,
                    churn_ratio=%s, avg_hold_days=%s, active_days=%s,
                    buy_lots=%s, sell_lots=%s, net_lots=%s, open_lots=%s,
                    orphan_sell_lots=%s,
                    window_start=%s, window_end=%s, updated_at=GETDATE()
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, broker_code, broker_name, style,
                    flip_ratio, short_ratio, swing_ratio, churn_ratio,
                    avg_hold_days, active_days, buy_lots, sell_lots,
                    net_lots, open_lots, orphan_sell_lots,
                    window_start, window_end
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                          %s, %s, %s, %s, %s);
            """, (code, bc, bn, *vals, code, bc, bn, *vals))
            count += 1
        self._conn.commit()
        return count

    def get_broker_profiles(self, stock_code: str,
                            style: str | None = None) -> list[dict]:
        """單檔的分點風格清單（依進出量遞減）。style 可篩特定風格。"""
        cur = self._cursor()
        sql = """
            SELECT broker_code, broker_name, style, flip_ratio,
                   short_ratio, swing_ratio, churn_ratio, avg_hold_days,
                   active_days, buy_lots, sell_lots, net_lots, open_lots,
                   window_start, window_end, updated_at
            FROM BrokerStockProfile WHERE stock_code=%s
        """
        params: list = [stock_code]
        if style:
            sql += " AND style=%s"
            params.append(style)
        sql += " ORDER BY (buy_lots + sell_lots) DESC"
        cur.execute(sql, tuple(params))
        return [
            {"broker_code": r[0], "broker_name": r[1], "style": r[2],
             "flip_ratio": float(r[3]), "short_ratio": float(r[4]),
             "swing_ratio": float(r[5]), "churn_ratio": float(r[6]),
             "avg_hold_days": float(r[7]), "active_days": r[8],
             "buy_lots": r[9], "sell_lots": r[10], "net_lots": r[11],
             "open_lots": r[12], "window_start": str(r[13])[:10],
             "window_end": str(r[14])[:10], "updated_at": str(r[15])[:19]}
            for r in cur.fetchall()
        ]

    def get_broker_style_map(self, stock_code: str) -> dict[str, str]:
        """{broker_name: style} —— 供監控頁等逐列快速標記風格。

        以名稱為鍵（非 broker_code）：約三成列的 code 為空字串，名稱才是
        跨上市/上櫃來源都穩定的識別。
        """
        cur = self._cursor()
        cur.execute("""
            SELECT broker_name, style FROM BrokerStockProfile
            WHERE stock_code=%s
        """, (stock_code,))
        return {r[0]: r[1] for r in cur.fetchall()}

    def broker_profile_summary(self) -> dict:
        """整體統計：各風格筆數、涵蓋股票數、最後更新時間。供設定頁顯示。"""
        cur = self._cursor()
        cur.execute("""
            SELECT COUNT(*), COUNT(DISTINCT stock_code), MAX(updated_at),
                   MIN(window_start), MAX(window_end)
            FROM BrokerStockProfile
        """)
        r = cur.fetchone()
        out = {"total": r[0] or 0, "stocks": r[1] or 0,
               "updated_at": str(r[2])[:19] if r[2] else "",
               "window_start": str(r[3])[:10] if r[3] else "",
               "window_end": str(r[4])[:10] if r[4] else "",
               "by_style": {}}
        cur.execute("""
            SELECT style, COUNT(*) FROM BrokerStockProfile
            GROUP BY style ORDER BY COUNT(*) DESC
        """)
        out["by_style"] = {r[0]: r[1] for r in cur.fetchall()}
        return out

    def save_daily_summary_batch(self, rows: list[dict]) -> int:
        """Upsert a batch of daily market summary rows into StockDailySummary.

        Used for back-filling missed days from the TWSE/TPEX daily-quote APIs.
        Each row is a dict with keys: stock_code, stock_name, trade_date,
        total_trades, total_amount, total_volume, open_price, high_price,
        low_price, close_price. MERGE makes re-running idempotent.
        """
        cur = self._cursor()
        count = 0
        for row in rows:
            trade_date = _normalize_date(row.get("trade_date", ""))
            code = row.get("stock_code", "")
            if not trade_date or not code:
                continue
            name = (re.sub(r"^\d+\s+", "", row.get("stock_name", "")).strip()
                    or row.get("stock_name", ""))
            vals = (
                name, row.get("total_trades", ""), row.get("total_amount", ""),
                row.get("total_volume", ""), row.get("open_price", ""),
                row.get("high_price", ""), row.get("low_price", ""),
                row.get("close_price", ""),
            )
            cur.execute("""
                MERGE StockDailySummary AS tgt
                USING (SELECT %s AS stock_code, %s AS trade_date) AS src
                    ON tgt.stock_code = src.stock_code
                   AND tgt.trade_date = src.trade_date
                WHEN MATCHED THEN UPDATE SET
                    stock_name   = COALESCE(NULLIF(%s, ''), tgt.stock_name),
                    total_trades = COALESCE(NULLIF(%s, ''), tgt.total_trades),
                    total_amount = COALESCE(NULLIF(%s, ''), tgt.total_amount),
                    total_volume = COALESCE(NULLIF(%s, ''), tgt.total_volume),
                    open_price   = COALESCE(NULLIF(%s, ''), tgt.open_price),
                    high_price   = COALESCE(NULLIF(%s, ''), tgt.high_price),
                    low_price    = COALESCE(NULLIF(%s, ''), tgt.low_price),
                    close_price  = COALESCE(NULLIF(%s, ''), tgt.close_price)
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, trade_date, stock_name,
                    total_trades, total_amount, total_volume,
                    open_price, high_price, low_price, close_price
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """, (
                code, trade_date,
                *vals,
                code, trade_date, *vals,
            ))
            count += 1
        self._conn.commit()
        return count

    # -- Read ---------------------------------------------------------------

    def stock_exists(self, stock_code: str, trade_date: str) -> bool:
        """Check if data for this stock+date already exists."""
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute(
            "SELECT 1 FROM StockDailySummary WHERE stock_code=%s AND trade_date=%s",
            (stock_code, trade_date),
        )
        return cur.fetchone() is not None

    def broker_data_exists(self, stock_code: str, trade_date: str) -> bool:
        """分點明細是否已下載。

        不能改用 stock_exists()：StockDailySummary 也會被「補資料」分頁
        （每日行情 API）寫入，拿它判斷會讓分點下載誤以為已完成而整批跳過。
        """
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute(
            "SELECT TOP 1 1 FROM BrokerDailyStats "
            "WHERE stock_code=%s AND trade_date=%s",
            (stock_code, trade_date),
        )
        return cur.fetchone() is not None

    def get_broker_stocks_by_date(self, trade_date: str) -> set[str]:
        """該日已有分點明細的股票代號集合。

        整批跳過的判斷要用覆蓋率，不能只抽查清單第一檔：下載中途斷線時
        前面幾檔已寫入，單檔抽查會誤判「全部已存在」而永遠補不回來。
        """
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute(
            "SELECT DISTINCT stock_code FROM BrokerDailyStats WHERE trade_date=%s",
            (trade_date,),
        )
        return {r[0] for r in cur.fetchall()}

    def get_all_broker_buys_by_date(self, trade_date: str) -> list[dict]:
        """All broker buy records for a given date, with stock info."""
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute("""
            SELECT b.stock_code, s.stock_name, s.close_price, s.total_volume,
                   b.broker_code, b.broker_name, b.buy_volume, b.sell_volume
            FROM BrokerDailyStats b
            JOIN StockDailySummary s
              ON b.stock_code = s.stock_code AND b.trade_date = s.trade_date
            WHERE b.trade_date = %s
            ORDER BY b.stock_code
        """, (trade_date,))
        return [
            {
                "stock_code": r[0], "stock_name": r[1],
                "close_price": r[2], "total_volume": r[3],
                "broker_code": r[4], "broker_name": r[5],
                "buy_volume": r[6], "sell_volume": r[7],
            }
            for r in cur.fetchall()
        ]

    def query_strategy_dealer_hedge(self, trade_date: str,
                                     hedge_pct_min: float = 10.0,
                                     buy_amount_min: float = 10000000,
                                     ) -> list[dict]:
        """Find stocks where dealer hedge buy ratio >= X% and buy amount >= Y.

        hedge ratio = dealer_hedge_buy / total_volume * 100
        buy amount  = dealer_hedge_buy * close_price (approximate)
        """
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute("""
            SELECT i.stock_code, s.stock_name, s.close_price, s.total_volume,
                   i.dealer_hedge_buy, i.dealer_hedge_sell, i.dealer_hedge_net,
                   i.foreign_net, i.trust_net, i.three_insti_net
            FROM InstiDailyTrade i
            JOIN StockDailySummary s
              ON i.stock_code = s.stock_code AND i.trade_date = s.trade_date
            WHERE i.trade_date = %s
              AND i.dealer_hedge_buy > 0
            ORDER BY i.stock_code
        """, (trade_date,))
        results = []
        for r in cur.fetchall():
            code, name = r[0], r[1]
            close_raw, vol_raw = r[2], r[3]
            h_buy, h_sell, h_net = r[4], r[5], r[6]
            f_net, t_net, three_net = r[7], r[8], r[9]

            try:
                close = float(str(close_raw).replace(",", ""))
            except (ValueError, TypeError):
                continue
            try:
                total_vol = int(str(vol_raw).replace(",", ""))
            except (ValueError, TypeError):
                continue

            if total_vol <= 0:
                continue

            hedge_pct = h_buy / total_vol * 100
            buy_amount = h_buy * close  # in NTD

            if hedge_pct >= hedge_pct_min and buy_amount >= buy_amount_min:
                results.append({
                    "stock_code": code,
                    "stock_name": name,
                    "close_price": close,
                    "total_volume": total_vol,
                    "dealer_hedge_buy": h_buy,
                    "dealer_hedge_sell": h_sell,
                    "dealer_hedge_net": h_net,
                    "hedge_pct": round(hedge_pct, 2),
                    "buy_amount": round(buy_amount),
                    "foreign_net": f_net,
                    "trust_net": t_net,
                    "three_insti_net": three_net,
                })
        results.sort(key=lambda x: x["hedge_pct"], reverse=True)
        return results

    def get_all_stocks_recent_prices(self, trade_date: str,
                                      lookback: int = 25) -> dict[str, list[float]]:
        """Get recent close prices (up to lookback days ending at trade_date)
        for ALL stocks. Returns {stock_code: [oldest..newest close prices]}."""
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute("""
            SELECT stock_code, close_price, trade_date
            FROM StockDailySummary
            WHERE trade_date <= %s
            ORDER BY stock_code, trade_date DESC
        """, (trade_date,))

        result: dict[str, list] = {}
        counts: dict[str, int] = {}
        for r in cur.fetchall():
            code = r[0]
            if code not in counts:
                counts[code] = 0
            if counts[code] >= lookback:
                continue
            counts[code] += 1
            try:
                price = float(str(r[1]).replace(",", ""))
            except (ValueError, TypeError):
                continue
            result.setdefault(code, []).append(price)

        # Reverse to oldest-first order
        for code in result:
            result[code].reverse()
        return result

    def get_broker_buys_two_days(self, date1: str, date2: str) -> tuple[list[dict], list[dict]]:
        """Get broker data for two consecutive trading days."""
        r1 = self.get_all_broker_buys_by_date(date1)
        r2 = self.get_all_broker_buys_by_date(date2)
        return r1, r2

    def get_prev_trading_date(self, trade_date: str) -> str | None:
        """Get the trading date immediately before trade_date."""
        cur = self._cursor()
        trade_date = _normalize_date(trade_date)
        cur.execute("""
            SELECT TOP 1 trade_date FROM StockDailySummary
            WHERE trade_date < %s
            ORDER BY trade_date DESC
        """, (trade_date,))
        row = cur.fetchone()
        return str(row[0]) if row else None

    def get_broker_history_range(self, start_date: str, end_date: str) -> list[dict]:
        """All broker buy/sell records across a date range, for all stocks."""
        cur = self._cursor()
        cur.execute("""
            SELECT b.stock_code, s.stock_name, b.trade_date,
                   b.broker_code, b.broker_name,
                   b.buy_volume, b.sell_volume, b.net_volume,
                   s.close_price, s.total_volume
            FROM BrokerDailyStats b
            JOIN StockDailySummary s
              ON b.stock_code = s.stock_code AND b.trade_date = s.trade_date
            WHERE b.trade_date >= %s AND b.trade_date <= %s
            ORDER BY b.trade_date, b.stock_code
        """, (start_date, end_date))
        return [
            {
                "stock_code": r[0], "stock_name": r[1],
                "trade_date": str(r[2]),
                "broker_code": r[3], "broker_name": r[4],
                "buy_volume": r[5], "sell_volume": r[6], "net_volume": r[7],
                "close_price": r[8], "total_volume": r[9],
            }
            for r in cur.fetchall()
        ]

    def get_all_prices_range(self, start_date: str, end_date: str) -> dict[str, list[dict]]:
        """All stock prices in date range grouped by stock_code."""
        cur = self._cursor()
        cur.execute("""
            SELECT stock_code, trade_date, close_price, high_price, low_price
            FROM StockDailySummary
            WHERE trade_date >= %s AND trade_date <= %s
            ORDER BY stock_code, trade_date
        """, (start_date, end_date))
        result: dict[str, list[dict]] = {}
        for r in cur.fetchall():
            code = r[0]
            result.setdefault(code, []).append({
                "trade_date": str(r[1]),
                "close_price": r[2],
                "high_price": r[3],
                "low_price": r[4],
            })
        return result

    def get_latest_volume(self, stock_code: str) -> list[dict]:
        """Get the last 2 trading days' volume and close price for a stock."""
        cur = self._cursor()
        cur.execute("""
            SELECT TOP 2 trade_date, close_price, total_volume
            FROM StockDailySummary
            WHERE stock_code=%s
            ORDER BY trade_date DESC
        """, (stock_code,))
        return [
            {
                "trade_date": str(r[0]),
                "close_price": r[1],
                "total_volume": r[2],
            }
            for r in cur.fetchall()
        ]

    def get_recent_volume(self, stock_code: str, days: int = 20) -> list[dict]:
        """Get the last ``days`` trading days' close price and volume for a stock,
        most-recent first. Used to derive last price + ADV for adaptive params."""
        cur = self._cursor()
        cur.execute("""
            SELECT TOP (%s) trade_date, close_price, total_volume
            FROM StockDailySummary
            WHERE stock_code=%s
            ORDER BY trade_date DESC
        """, (int(days), stock_code))
        return [
            {
                "trade_date": str(r[0]),
                "close_price": r[1],
                "total_volume": r[2],
            }
            for r in cur.fetchall()
        ]

    def search_stocks(self, keyword: str) -> list[dict]:
        """Search stocks by code or name. Returns list of {stock_code, stock_name}."""
        cur = self._cursor()
        kw = f"%{keyword}%"
        cur.execute("""
            SELECT DISTINCT stock_code, stock_name
            FROM StockDailySummary
            WHERE stock_code LIKE %s OR stock_name LIKE %s
            ORDER BY stock_code
        """, (kw, kw))
        return [{"stock_code": r[0], "stock_name": r[1]} for r in cur.fetchall()]

    def get_stock_names(self, codes: list[str]) -> dict[str, str]:
        """Batched stock_code → stock_name lookup using StockDailySummary.

        Returns the most recent non-null name per code. Empty input → {}.
        """
        if not codes:
            return {}
        cur = self._cursor()
        placeholders = ",".join(["%s"] * len(codes))
        cur.execute(f"""
            SELECT stock_code, stock_name
            FROM StockDailySummary
            WHERE stock_code IN ({placeholders})
              AND stock_name IS NOT NULL AND stock_name <> ''
        """, tuple(codes))
        out: dict[str, str] = {}
        for r in cur.fetchall():
            code, name = r[0], r[1]
            if code not in out and name:
                out[code] = name
        return out

    def get_stock_date_range(self, stock_code: str) -> tuple[str, str]:
        """Return (min_date, max_date) for a stock as 'yyyy-mm-dd' strings."""
        cur = self._cursor()
        cur.execute("""
            SELECT MIN(trade_date), MAX(trade_date)
            FROM StockDailySummary WHERE stock_code=%s
        """, (stock_code,))
        row = cur.fetchone()
        if row and row[0]:
            return str(row[0]), str(row[1])
        return "", ""

    def get_brokers_summary(
        self, stock_code: str, start_date: str, end_date: str,
    ) -> list[dict]:
        """Aggregated broker data for a stock within a date range.

        Returns list of dicts with keys:
          broker_code, broker_name, buy_volume, sell_volume, net_volume,
          avg_buy_price, avg_sell_price
        """
        cur = self._cursor()
        cur.execute("""
            SELECT broker_code, broker_name,
                   SUM(buy_volume)  AS buy_vol,
                   SUM(sell_volume) AS sell_vol,
                   SUM(net_volume)  AS net_vol,
                   CASE WHEN SUM(buy_volume) > 0
                        THEN ROUND(
                            SUM(avg_buy_price * buy_volume) / SUM(buy_volume), 2
                        ) ELSE NULL END AS avg_buy,
                   CASE WHEN SUM(sell_volume) > 0
                        THEN ROUND(
                            SUM(avg_sell_price * sell_volume) / SUM(sell_volume), 2
                        ) ELSE NULL END AS avg_sell
            FROM BrokerDailyStats
            WHERE stock_code=%s AND trade_date >= %s AND trade_date <= %s
            GROUP BY broker_code, broker_name
            ORDER BY SUM(net_volume) DESC
        """, (stock_code, start_date, end_date))
        return [
            {
                "broker_code": r[0], "broker_name": r[1],
                "buy_volume": r[2], "sell_volume": r[3], "net_volume": r[4],
                "avg_buy_price": float(r[5]) if r[5] is not None else None,
                "avg_sell_price": float(r[6]) if r[6] is not None else None,
            }
            for r in cur.fetchall()
        ]

    def get_broker_daily(
        self, stock_code: str, broker_code: str, broker_name: str,
        start_date: str, end_date: str,
    ) -> list[dict]:
        """Daily data for a specific broker+stock within a date range."""
        cur = self._cursor()
        cur.execute("""
            SELECT trade_date, buy_volume, sell_volume, net_volume,
                   avg_buy_price, avg_sell_price
            FROM BrokerDailyStats
            WHERE stock_code=%s AND broker_code=%s AND broker_name=%s
              AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date
        """, (stock_code, broker_code, broker_name, start_date, end_date))
        return [
            {
                "trade_date": str(r[0]), "buy_volume": r[1],
                "sell_volume": r[2], "net_volume": r[3],
                "avg_buy_price": float(r[4]) if r[4] is not None else None,
                "avg_sell_price": float(r[5]) if r[5] is not None else None,
            }
            for r in cur.fetchall()
        ]

    def get_broker_trades_in_range(
        self, broker_code: str, broker_name: str,
        start_date: str, end_date: str,
    ) -> list[dict]:
        """A broker's per-stock buy/sell aggregates across a date range.

        For each stock the broker touched in [start_date, end_date], returns
        cumulative buy/sell volumes plus weighted avg prices and the realised
        cash totals (buy_cost / sell_revenue) used to compute P/L.
        """
        cur = self._cursor()
        start_date = _normalize_date(start_date)
        end_date = _normalize_date(end_date)
        cur.execute("""
            SELECT b.stock_code,
                   MAX(s.stock_name) AS stock_name,
                   SUM(b.buy_volume)  AS buy_vol,
                   SUM(b.sell_volume) AS sell_vol,
                   SUM(b.buy_volume) - SUM(b.sell_volume) AS net_vol,
                   SUM(CASE WHEN b.buy_volume > 0 AND b.avg_buy_price IS NOT NULL
                            THEN b.avg_buy_price * b.buy_volume
                            ELSE 0 END) AS buy_cost,
                   SUM(CASE WHEN b.sell_volume > 0 AND b.avg_sell_price IS NOT NULL
                            THEN b.avg_sell_price * b.sell_volume
                            ELSE 0 END) AS sell_revenue
            FROM BrokerDailyStats b
            LEFT JOIN StockDailySummary s
              ON b.stock_code = s.stock_code AND b.trade_date = s.trade_date
            WHERE b.trade_date >= %s AND b.trade_date <= %s
              AND b.broker_code = %s
              AND b.broker_name = %s
            GROUP BY b.stock_code
            HAVING SUM(b.buy_volume) > 0 OR SUM(b.sell_volume) > 0
            ORDER BY SUM(b.buy_volume) DESC
        """, (start_date, end_date, broker_code, broker_name))
        out: list[dict] = []
        for r in cur.fetchall():
            bv = int(r[2] or 0)
            sv = int(r[3] or 0)
            nv = int(r[4] or 0)
            buy_cost = float(r[5] or 0)
            sell_rev = float(r[6] or 0)
            out.append({
                "stock_code": r[0],
                "stock_name": r[1] or "",
                "buy_volume": bv,
                "sell_volume": sv,
                "net_volume": nv,
                "avg_buy_price": (buy_cost / bv) if bv > 0 else None,
                "avg_sell_price": (sell_rev / sv) if sv > 0 else None,
                "buy_cost": buy_cost,
                "sell_revenue": sell_rev,
            })
        return out

    def get_brokers_daily_multi(
        self, broker_codes: list[str], start_date: str, end_date: str,
        stock_codes: list[str] | None = None,
    ) -> list[dict]:
        """多個分點在區間內、（可限縮股票範圍的）每日買賣明細（一次 IN 查詢）。

        供隔日沖偵測：需要每個分點在各股的日級時序（買超日 → 隔日賣超）。
        stock_codes 非空時只查這些股票（大幅減少大型分點的資料量）。
        回 [{broker_code, broker_name, stock_code, trade_date, buy_volume,
        sell_volume, net_volume}]，依 (broker_code, stock_code, trade_date) 升序。
        broker_codes 空則回 []。
        """
        if not broker_codes:
            return []
        cur = self._cursor()
        start_date = _normalize_date(start_date)
        end_date = _normalize_date(end_date)
        ph = ",".join(["%s"] * len(broker_codes))
        stock_clause = ""
        params: list = [*broker_codes, start_date, end_date]
        if stock_codes:
            sph = ",".join(["%s"] * len(stock_codes))
            stock_clause = f" AND stock_code IN ({sph})"
            params.extend(stock_codes)
        cur.execute(f"""
            SELECT broker_code, broker_name, stock_code, trade_date,
                   buy_volume, sell_volume, net_volume
            FROM BrokerDailyStats
            WHERE broker_code IN ({ph})
              AND trade_date >= %s AND trade_date <= %s{stock_clause}
            ORDER BY broker_code, stock_code, trade_date
        """, tuple(params))
        return [
            {
                "broker_code": r[0], "broker_name": r[1],
                "stock_code": r[2], "trade_date": str(r[3]),
                "buy_volume": r[4] or 0, "sell_volume": r[5] or 0,
                "net_volume": r[6] or 0,
            }
            for r in cur.fetchall()
        ]

    def get_stock_prices(
        self, stock_code: str, start_date: str, end_date: str,
    ) -> list[dict]:
        """Daily prices for a stock within a date range."""
        cur = self._cursor()
        cur.execute("""
            SELECT trade_date, close_price, open_price, high_price, low_price,
                   total_volume
            FROM StockDailySummary
            WHERE stock_code=%s AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date
        """, (stock_code, start_date, end_date))
        return [
            {
                "trade_date": str(r[0]),
                "close_price": r[1], "open_price": r[2],
                "high_price": r[3], "low_price": r[4],
                "total_volume": r[5],
            }
            for r in cur.fetchall()
        ]

    def get_all_brokers_daily(
        self, stock_code: str, start_date: str, end_date: str,
    ) -> list[dict]:
        """All brokers' daily data + stock volume for correlation analysis."""
        cur = self._cursor()
        cur.execute("""
            SELECT b.trade_date, b.broker_code, b.broker_name,
                   b.buy_volume, b.sell_volume, b.net_volume,
                   s.close_price, s.total_volume, b.avg_buy_price,
                   b.avg_sell_price
            FROM BrokerDailyStats b
            JOIN StockDailySummary s
              ON b.stock_code = s.stock_code AND b.trade_date = s.trade_date
            WHERE b.stock_code=%s AND b.trade_date >= %s AND b.trade_date <= %s
            ORDER BY b.broker_code, b.broker_name, b.trade_date
        """, (stock_code, start_date, end_date))
        return [
            {
                "trade_date": str(r[0]), "broker_code": r[1],
                "broker_name": r[2], "buy_volume": r[3],
                "sell_volume": r[4], "net_volume": r[5],
                "close_price": r[6], "total_volume": r[7],
                "avg_buy_price": r[8], "avg_sell_price": r[9],
            }
            for r in cur.fetchall()
        ]

    # -- Holder distribution ------------------------------------------------

    def save_distribution(self, stock_code: str, report_date: str,
                          levels: list[dict]) -> int:
        """Upsert shareholding distribution levels."""
        cur = self._cursor()
        count = 0
        for lv in levels:
            cur.execute("""
                MERGE StockHolderDistribution AS tgt
                USING (SELECT %s AS stock_code, %s AS report_date,
                              %s AS level) AS src
                    ON tgt.stock_code = src.stock_code
                   AND tgt.report_date = src.report_date
                   AND tgt.level = src.level
                WHEN MATCHED THEN UPDATE SET
                    level_label = %s, holders = %s, shares = %s, pct = %s
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, report_date, level, level_label,
                    holders, shares, pct
                ) VALUES (%s, %s, %s, %s, %s, %s, %s);
            """, (
                stock_code, report_date, lv["level"],
                lv["label"], lv["holders"], lv["shares"], lv["pct"],
                stock_code, report_date, lv["level"],
                lv["label"], lv["holders"], lv["shares"], lv["pct"],
            ))
            count += 1
        self._conn.commit()
        return count

    def get_distribution_history(self, stock_code: str) -> list[dict]:
        """Get weekly distribution summary (retail/mid/big pct) over time."""
        cur = self._cursor()
        cur.execute("""
            SELECT report_date,
                SUM(CASE WHEN level IN ('1','2','3','4','5')
                    THEN pct ELSE 0 END) AS retail_pct,
                SUM(CASE WHEN level IN ('6','7','8','9','10','11')
                    THEN pct ELSE 0 END) AS mid_pct,
                SUM(CASE WHEN level IN ('12','13','14','15')
                    THEN pct ELSE 0 END) AS big_pct
            FROM StockHolderDistribution
            WHERE stock_code=%s
            GROUP BY report_date
            ORDER BY report_date
        """, (stock_code,))
        return [
            {
                "report_date": str(r[0]),
                "retail_pct": float(r[1]),
                "mid_pct": float(r[2]),
                "big_pct": float(r[3]),
            }
            for r in cur.fetchall()
        ]

    def get_holder_count_history_for_codes(
        self, codes: list[str],
    ) -> dict[str, list[dict]]:
        """Batched weekly total holder count per stock (TDCC 集保戶數).

        Returns ``{stock_code: [{report_date, total_holders}, ...]}`` sorted
        ascending by date. ``total_holders`` is SUM(holders) across all 17
        levels for that report week.
        """
        if not codes:
            return {}
        cur = self._cursor()
        placeholders = ",".join(["%s"] * len(codes))
        cur.execute(f"""
            SELECT stock_code, report_date, SUM(holders) AS total_holders
            FROM StockHolderDistribution
            WHERE stock_code IN ({placeholders})
            GROUP BY stock_code, report_date
            ORDER BY stock_code, report_date
        """, tuple(codes))
        out: dict[str, list[dict]] = {}
        for r in cur.fetchall():
            out.setdefault(r[0], []).append({
                "report_date": str(r[1]),
                "total_holders": int(r[2] or 0),
            })
        return out

    def get_distribution_summary_for_codes(
        self, codes: list[str],
    ) -> dict[str, list[dict]]:
        """Batched weekly retail/big pct snapshots for many stocks.

        Returns ``{stock_code: [snapshot, ...]}`` with each snapshot dict
        ``{report_date, retail_pct, big_pct}`` sorted ascending by date.
        Used by chip-dispersion filters that need to compare TDCC weeks.
        """
        if not codes:
            return {}
        cur = self._cursor()
        placeholders = ",".join(["%s"] * len(codes))
        cur.execute(f"""
            SELECT stock_code, report_date,
                SUM(CASE WHEN level IN ('1','2','3','4','5')
                    THEN pct ELSE 0 END) AS retail_pct,
                SUM(CASE WHEN level IN ('12','13','14','15')
                    THEN pct ELSE 0 END) AS big_pct
            FROM StockHolderDistribution
            WHERE stock_code IN ({placeholders})
            GROUP BY stock_code, report_date
            ORDER BY stock_code, report_date
        """, tuple(codes))
        out: dict[str, list[dict]] = {}
        for r in cur.fetchall():
            out.setdefault(r[0], []).append({
                "report_date": str(r[1]),
                "retail_pct": float(r[2]),
                "big_pct": float(r[3]),
            })
        return out

    def get_latest_total_shares(self) -> dict[str, int]:
        """每檔最新一期集保總股數（各級 shares 加總 ≈ 發行/流通股數）。

        Returns ``{stock_code: total_shares}``。供周轉率（成交量 ÷ 流通股數）
        計算之分母使用。集保約涵蓋全部已無實體化股票，作發行股數近似。
        """
        cur = self._cursor()
        cur.execute("""
            SELECT d.stock_code, SUM(d.shares)
            FROM StockHolderDistribution d
            JOIN (
                SELECT stock_code, MAX(report_date) AS mrd
                FROM StockHolderDistribution
                GROUP BY stock_code
            ) m ON d.stock_code = m.stock_code AND d.report_date = m.mrd
            GROUP BY d.stock_code
        """)
        return {r[0]: int(r[1] or 0) for r in cur.fetchall()}

    # -- Margin daily trade (融資融券) --------------------------------------

    def save_margin_daily_batch(self, rows: list[dict]) -> int:
        """Upsert a batch of MarginDailyTrade records.

        Each row must be a dict with keys matching the MarginDailyTrade
        columns (stock_code / trade_date / margin_* / short_* / offset_volume).
        """
        cur = self._cursor()
        count = 0
        for r in rows:
            vals = (
                int(r.get("margin_buy") or 0),
                int(r.get("margin_sell") or 0),
                int(r.get("margin_cash") or 0),
                int(r.get("margin_balance") or 0),
                int(r.get("short_sell") or 0),
                int(r.get("short_cover") or 0),
                int(r.get("short_cash") or 0),
                int(r.get("short_balance") or 0),
                int(r.get("offset_volume") or 0),
            )
            cur.execute("""
                MERGE MarginDailyTrade AS tgt
                USING (SELECT %s AS stock_code, %s AS trade_date) AS src
                    ON tgt.stock_code = src.stock_code
                   AND tgt.trade_date = src.trade_date
                WHEN MATCHED THEN UPDATE SET
                    margin_buy=%s, margin_sell=%s, margin_cash=%s,
                    margin_balance=%s,
                    short_sell=%s, short_cover=%s, short_cash=%s,
                    short_balance=%s, offset_volume=%s
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, trade_date,
                    margin_buy, margin_sell, margin_cash, margin_balance,
                    short_sell, short_cover, short_cash, short_balance,
                    offset_volume
                ) VALUES (%s, %s, %s,%s,%s,%s, %s,%s,%s,%s, %s);
            """, (
                r["stock_code"], _normalize_date(r["trade_date"]),
                *vals,
                r["stock_code"], _normalize_date(r["trade_date"]),
                *vals,
            ))
            count += 1
        self._conn.commit()
        return count

    def get_margin_history_range(
        self, start_date: str, end_date: str,
    ) -> dict[str, list[dict]]:
        """All margin rows in a date range, grouped by stock_code (升冪)."""
        cur = self._cursor()
        cur.execute("""
            SELECT stock_code, trade_date,
                   margin_buy, margin_sell, margin_cash, margin_balance,
                   short_sell, short_cover, short_cash, short_balance,
                   offset_volume
            FROM MarginDailyTrade
            WHERE trade_date >= %s AND trade_date <= %s
            ORDER BY stock_code, trade_date
        """, (start_date, end_date))
        out: dict[str, list[dict]] = {}
        for r in cur.fetchall():
            out.setdefault(r[0], []).append({
                "trade_date": str(r[1]),
                "margin_buy": r[2] or 0,
                "margin_sell": r[3] or 0,
                "margin_cash": r[4] or 0,
                "margin_balance": r[5] or 0,
                "short_sell": r[6] or 0,
                "short_cover": r[7] or 0,
                "short_cash": r[8] or 0,
                "short_balance": r[9] or 0,
                "offset_volume": r[10] or 0,
            })
        return out

    # -- Institutional daily trade ------------------------------------------

    def save_insti_daily_batch(self, rows: list) -> int:
        """Upsert a batch of InstiDaily records."""
        cur = self._cursor()
        count = 0
        for r in rows:
            # 15 data fields matching the UPDATE SET and INSERT columns
            vals = (
                r.foreign_buy, r.foreign_sell, r.foreign_net,
                r.trust_buy, r.trust_sell, r.trust_net,
                r.dealer_self_buy, r.dealer_self_sell, r.dealer_self_net,
                r.dealer_hedge_buy, r.dealer_hedge_sell, r.dealer_hedge_net,
                r.three_insti_net,
            )
            # USING=2 + UPDATE=13 + INSERT VALUES=2+13 = 30 placeholders
            cur.execute("""
                MERGE InstiDailyTrade AS tgt
                USING (SELECT %s AS stock_code, %s AS trade_date) AS src
                    ON tgt.stock_code = src.stock_code
                   AND tgt.trade_date = src.trade_date
                WHEN MATCHED THEN UPDATE SET
                    foreign_buy=%s, foreign_sell=%s, foreign_net=%s,
                    trust_buy=%s, trust_sell=%s, trust_net=%s,
                    dealer_self_buy=%s, dealer_self_sell=%s, dealer_self_net=%s,
                    dealer_hedge_buy=%s, dealer_hedge_sell=%s, dealer_hedge_net=%s,
                    three_insti_net=%s
                WHEN NOT MATCHED THEN INSERT (
                    stock_code, trade_date,
                    foreign_buy, foreign_sell, foreign_net,
                    trust_buy, trust_sell, trust_net,
                    dealer_self_buy, dealer_self_sell, dealer_self_net,
                    dealer_hedge_buy, dealer_hedge_sell, dealer_hedge_net,
                    three_insti_net
                ) VALUES (%s, %s, %s,%s,%s, %s,%s,%s, %s,%s,%s, %s,%s,%s, %s);
            """, (
                r.stock_code, r.trade_date,
                *vals,
                r.stock_code, r.trade_date,
                *vals,
            ))
            count += 1
        self._conn.commit()
        return count

    def get_insti_history_range(self, start_date: str,
                                  end_date: str) -> list[dict]:
        """All InstiDailyTrade rows in a date range, across all stocks.

        Used by strategy filters that need recent net-buy patterns
        of 三大法人 (外資/投信/自營) for many stocks at once. Sorted
        ascending by (stock_code, trade_date) so callers can group +
        iterate without re-sorting.
        """
        cur = self._cursor()
        cur.execute("""
            SELECT stock_code, trade_date,
                   foreign_net, trust_net,
                   dealer_self_net, dealer_hedge_net,
                   three_insti_net
            FROM InstiDailyTrade
            WHERE trade_date >= %s AND trade_date <= %s
            ORDER BY stock_code, trade_date
        """, (start_date, end_date))
        return [
            {
                "stock_code": r[0], "trade_date": str(r[1]),
                "foreign_net": r[2] or 0, "trust_net": r[3] or 0,
                "dealer_self_net": r[4] or 0,
                "dealer_hedge_net": r[5] or 0,
                "three_insti_net": r[6] or 0,
            }
            for r in cur.fetchall()
        ]

    def get_insti_dealer_by_date(self, trade_date: str) -> dict:
        """單日全市場法人買賣超淨額（供高周轉率監控「外資 / 自營 / 避險」欄）。

        回 {stock_code: {"foreign_net": 股, "self_net": 股, "hedge_net": 股}}，
        淨額＝買-賣，可正(買超)可負(賣超)。單位為股（呼叫端自行 /1000 轉張）。
        trade_date 需為 yyyy-mm-dd。查無回空 dict。
        """
        cur = self._cursor()
        cur.execute("""
            SELECT stock_code, foreign_net, dealer_self_net, dealer_hedge_net
            FROM InstiDailyTrade
            WHERE trade_date = %s
        """, (trade_date,))
        return {
            r[0]: {"foreign_net": r[1] or 0, "self_net": r[2] or 0,
                   "hedge_net": r[3] or 0}
            for r in cur.fetchall()
        }

    def get_insti_history(self, stock_code: str,
                          start_date: str, end_date: str) -> list[dict]:
        """Get institutional daily data for a stock in a date range."""
        cur = self._cursor()
        cur.execute("""
            SELECT trade_date,
                   foreign_net, trust_net,
                   dealer_self_net, dealer_hedge_net,
                   dealer_hedge_buy, dealer_hedge_sell,
                   three_insti_net
            FROM InstiDailyTrade
            WHERE stock_code=%s AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date
        """, (stock_code, start_date, end_date))
        return [
            {
                "trade_date": str(r[0]),
                "foreign_net": r[1], "trust_net": r[2],
                "dealer_self_net": r[3], "dealer_hedge_net": r[4],
                "dealer_hedge_buy": r[5], "dealer_hedge_sell": r[6],
                "three_insti_net": r[7],
            }
            for r in cur.fetchall()
        ]
