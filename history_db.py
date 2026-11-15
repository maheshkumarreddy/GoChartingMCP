"""
Persistent Order Flow Historical Database for GoCharting MCP
Uses SQLite with Write-Ahead Logging (WAL) for zero-latency, thread-safe storage.
Stores complete 1-minute Footprint candles, tick delta ladders, CVD, POC,
and Institutional Positioning Quadrants for quantitative backtesting.
"""

import os
import json
import sqlite3
from typing import Dict, Any, List, Optional
from datetime import datetime


DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orderflow_history.db")


class OrderFlowHistoryDB:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """Initializes tables and indexes for historical footprint storage."""
        with self._get_connection() as conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS footprint_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                session_date TEXT NOT NULL,
                timeframe TEXT DEFAULT '1m',
                timestamp TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                prev_close REAL,
                price_change REAL,
                volume INTEGER,
                total_buy_vol INTEGER,
                total_sell_vol INTEGER,
                net_delta INTEGER,
                min_delta INTEGER,
                max_delta INTEGER,
                cvd INTEGER,
                poc_price REAL,
                open_interest INTEGER,
                oi_change INTEGER,
                oi_day_change INTEGER,
                positioning_quadrant TEXT,
                signals_json TEXT,
                ladder_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, timestamp)
            );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_date ON footprint_candles(symbol, session_date);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_ts ON footprint_candles(symbol, timestamp);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_session_date ON footprint_candles(session_date);")
            conn.commit()

    def save_candle(self, c: Any) -> bool:
        """Saves or updates a single CandleOrderFlow object."""
        return self.save_candles([c]) > 0

    def save_candles(self, candles: List[Any]) -> int:
        """
        Batch upserts CandleOrderFlow objects into the database.
        Candles can be CandleOrderFlow dataclasses or dicts.
        """
        if not candles:
            return 0

        rows = []
        for c in candles:
            # Handle both dataclass and dictionary formats
            if hasattr(c, "timestamp"):
                ts = c.timestamp
                sym = getattr(c, "symbol", "")
                tf = getattr(c, "timeframe", "1m")
                open_p = getattr(c, "open_price", 0.0)
                high_p = getattr(c, "high_price", 0.0)
                low_p = getattr(c, "low_price", 0.0)
                close_p = getattr(c, "close_price", 0.0)
                prev_close_p = getattr(c, "prev_close_price", open_p)
                price_chg = getattr(c, "price_change", round(close_p - prev_close_p, 2))
                vol = getattr(c, "total_volume", 0)
                b_vol = getattr(c, "total_buy_vol", 0)
                s_vol = getattr(c, "total_sell_vol", 0)
                net_d = getattr(c, "net_delta", 0)
                min_d = getattr(c, "min_delta", net_d)
                max_d = getattr(c, "max_delta", net_d)
                cvd_val = getattr(c, "cvd", 0)
                poc_p = getattr(c, "poc_price", 0.0)
                oi_val = getattr(c, "open_interest", 0)
                oi_chg = getattr(c, "oi_change", 0)
                oi_day_chg = getattr(c, "oi_day_change", 0)
                quad = getattr(c, "positioning_quadrant", "")
                sigs = getattr(c, "orderflow_signals", {})
                
                ladder = []
                for lvl in getattr(c, "tick_levels", []):
                    if hasattr(lvl, "price"):
                        ladder.append({
                            "price": lvl.price,
                            "delta": lvl.delta,
                            "volume": lvl.volume,
                            "trades": getattr(lvl, "trades", 0),
                            "buy_vol": lvl.buy_vol,
                            "sell_vol": lvl.sell_vol,
                            "is_poc": getattr(lvl, "is_poc", False),
                            "is_buy_imbalance": getattr(lvl, "is_buy_imbalance", False),
                            "is_sell_imbalance": getattr(lvl, "is_sell_imbalance", False)
                        })
                    elif isinstance(lvl, dict):
                        ladder.append(lvl)
            elif isinstance(c, dict):
                ts = c.get("timestamp") or c.get("date_str") or ""
                sym = c.get("symbol", "")
                tf = c.get("timeframe", "1m")
                open_p = float(c.get("open") or c.get("open_price", 0))
                high_p = float(c.get("high") or c.get("high_price", 0))
                low_p = float(c.get("low") or c.get("low_price", 0))
                close_p = float(c.get("close") or c.get("close_price", 0))
                prev_close_p = float(c.get("prev_close_price", open_p))
                price_chg = float(c.get("price_change", round(close_p - prev_close_p, 2)))
                vol = int(c.get("volume") or c.get("total_volume", 0))
                b_vol = int(c.get("total_buy_vol", 0))
                s_vol = int(c.get("total_sell_vol", 0))
                net_d = int(c.get("net_delta", 0))
                min_d = int(c.get("min_delta", net_d))
                max_d = int(c.get("max_delta", net_d))
                cvd_val = int(c.get("cvd", 0))
                poc_p = float(c.get("poc_price", 0))
                oi_val = int(c.get("open_interest", 0))
                oi_chg = int(c.get("oi_change", 0))
                oi_day_chg = int(c.get("oi_day_change", 0))
                quad = c.get("positioning_quadrant", "")
                sigs = c.get("orderflow_signals", {})
                ladder = c.get("tick_levels") or c.get("footprint", [])
            else:
                continue

            if not ts or not sym:
                continue

            # Extract date from timestamp (e.g. '2026-11-12' from '2026-11-12T09:15:00+05:30' or '2026-11-12 09:15:00')
            session_date = ts[:10]

            rows.append((
                sym, session_date, tf, ts,
                open_p, high_p, low_p, close_p, prev_close_p, price_chg,
                vol, b_vol, s_vol, net_d, min_d, max_d, cvd_val, poc_p,
                oi_val, oi_chg, oi_day_chg, quad,
                json.dumps(sigs), json.dumps(ladder)
            ))

        if not rows:
            return 0

        sql = """
        INSERT INTO footprint_candles (
            symbol, session_date, timeframe, timestamp,
            open, high, low, close, prev_close, price_change,
            volume, total_buy_vol, total_sell_vol,
            net_delta, min_delta, max_delta, cvd, poc_price,
            open_interest, oi_change, oi_day_change, positioning_quadrant,
            signals_json, ladder_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, timestamp) DO UPDATE SET
            open=excluded.open,
            high=excluded.high,
            low=excluded.low,
            close=excluded.close,
            prev_close=excluded.prev_close,
            price_change=excluded.price_change,
            volume=excluded.volume,
            total_buy_vol=excluded.total_buy_vol,
            total_sell_vol=excluded.total_sell_vol,
            net_delta=excluded.net_delta,
            min_delta=excluded.min_delta,
            max_delta=excluded.max_delta,
            cvd=excluded.cvd,
            poc_price=excluded.poc_price,
            open_interest=excluded.open_interest,
            oi_change=excluded.oi_change,
            oi_day_change=excluded.oi_day_change,
            positioning_quadrant=excluded.positioning_quadrant,
            signals_json=excluded.signals_json,
            ladder_json=excluded.ladder_json;
        """

        with self._get_connection() as conn:
            conn.executemany(sql, rows)
            conn.commit()
            return len(rows)

    def query_candles(
        self,
        symbol: str,
        start_date: str,
        end_date: Optional[str] = None,
        include_ladder: bool = False,
        limit: int = 1000
    ) -> Dict[str, Any]:
        """
        Queries historical candles for backtesting.
        Dates can be YYYY-MM-DD or full ISO timestamps.
        Returns candles chronologically ascending (oldest first) matching the live schema.
        """
        # Normalize symbol
        from orderflow_store import normalize_symbol
        norm_sym = normalize_symbol(symbol)

        clean_start = start_date[:10]
        clean_end = (end_date or start_date)[:10]

        sql = """
        SELECT symbol, session_date, timeframe, timestamp,
               open, high, low, close, prev_close, price_change,
               volume, total_buy_vol, total_sell_vol,
               net_delta, min_delta, max_delta, cvd, poc_price,
               open_interest, oi_change, oi_day_change, positioning_quadrant,
               signals_json, ladder_json
        FROM footprint_candles
        WHERE (symbol = ? OR symbol LIKE ?)
          AND session_date >= ?
          AND session_date <= ?
        ORDER BY timestamp ASC
        LIMIT ?;
        """

        candles = []
        with self._get_connection() as conn:
            cursor = conn.execute(sql, (norm_sym, f"%{norm_sym}%", clean_start, clean_end, limit))
            for row in cursor.fetchall():
                c_dict = {
                    "timestamp": row["timestamp"],
                    "session_date": row["session_date"],
                    "symbol": row["symbol"],
                    "timeframe": row["timeframe"],
                    "open": row["open"],
                    "high": row["high"],
                    "low": row["low"],
                    "close": row["close"],
                    "prev_close": row["prev_close"],
                    "price_change": row["price_change"],
                    "volume": row["volume"],
                    "total_buy_volume": row["total_buy_vol"],
                    "total_sell_volume": row["total_sell_vol"],
                    "net_delta": row["net_delta"],
                    "min_delta": row["min_delta"],
                    "max_delta": row["max_delta"],
                    "cvd": row["cvd"],
                    "poc_price": row["poc_price"],
                    "open_interest": row["open_interest"],
                    "oi_change": row["oi_change"],
                    "oi_day_change": row["oi_day_change"],
                    "positioning_quadrant": row["positioning_quadrant"],
                }

                if row["signals_json"]:
                    try:
                        c_dict["orderflow_signals"] = json.loads(row["signals_json"])
                    except Exception:
                        c_dict["orderflow_signals"] = {}
                else:
                    c_dict["orderflow_signals"] = {}

                if include_ladder:
                    if row["ladder_json"]:
                        try:
                            c_dict["tick_levels"] = json.loads(row["ladder_json"])
                        except Exception:
                            c_dict["tick_levels"] = []
                    else:
                        c_dict["tick_levels"] = []

                candles.append(c_dict)

        # Summary statistics across the requested period
        total_bars = len(candles)
        first_bar = candles[0]["timestamp"] if total_bars > 0 else None
        last_bar = candles[-1]["timestamp"] if total_bars > 0 else None
        total_vol = sum(c["volume"] for c in candles)
        net_session_delta = sum(c["net_delta"] for c in candles)

        return {
            "status": "ok",
            "symbol": norm_sym,
            "start_date": clean_start,
            "end_date": clean_end,
            "total_candles": total_bars,
            "first_bar": first_bar,
            "last_bar": last_bar,
            "total_volume": total_vol,
            "period_net_delta": net_session_delta,
            "include_ladder": include_ladder,
            "candles": candles
        }

    def get_available_dates(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all dates and symbols stored in the database with bar counts and day summary."""
        with self._get_connection() as conn:
            if symbol:
                from orderflow_store import normalize_symbol
                norm_sym = normalize_symbol(symbol)
                sql = """
                SELECT session_date, symbol, COUNT(*) as candle_count,
                       MIN(open) as day_open, MAX(high) as day_high,
                       MIN(low) as day_low,
                       (SELECT close FROM footprint_candles f2 WHERE f2.symbol = f.symbol AND f2.session_date = f.session_date ORDER BY timestamp DESC LIMIT 1) as day_close,
                       SUM(volume) as total_volume, SUM(net_delta) as day_delta
                FROM footprint_candles f
                WHERE symbol = ? OR symbol LIKE ?
                GROUP BY session_date, symbol
                ORDER BY session_date DESC, symbol ASC;
                """
                cursor = conn.execute(sql, (norm_sym, f"%{norm_sym}%"))
            else:
                sql = """
                SELECT session_date, symbol, COUNT(*) as candle_count,
                       MIN(open) as day_open, MAX(high) as day_high,
                       MIN(low) as day_low,
                       SUM(volume) as total_volume, SUM(net_delta) as day_delta
                FROM footprint_candles
                GROUP BY session_date, symbol
                ORDER BY session_date DESC, symbol ASC;
                """
                cursor = conn.execute(sql)

            results = []
            for row in cursor.fetchall():
                results.append({
                    "session_date": row["session_date"],
                    "symbol": row["symbol"],
                    "candle_count": row["candle_count"],
                    "day_high": row["day_high"],
                    "day_low": row["day_low"],
                    "total_volume": row["total_volume"],
                    "day_net_delta": row["day_delta"]
                })
            return results

    def get_db_stats(self) -> Dict[str, Any]:
        """Returns database storage stats."""
        size_bytes = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        with self._get_connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM footprint_candles;").fetchone()[0]
            dates = conn.execute("SELECT COUNT(DISTINCT session_date) FROM footprint_candles;").fetchone()[0]
            syms = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM footprint_candles;").fetchall()]

        return {
            "db_path": self.db_path,
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "total_candles": count,
            "distinct_days": dates,
            "stored_symbols": syms
        }


# Global singleton instance
history_db = OrderFlowHistoryDB()
