"""
Persistent Order Flow Historical Database for GoCharting MCP (v2.3.1)
Uses SQLite with Write-Ahead Logging (WAL) for zero-latency, thread-safe storage.
Stores complete 1-minute Footprint candles, tick delta ladders, CVD, POC,
order flow signals (Absorption, Imbalances, Divergence), and 9-variable Institutional Positioning Quadrants.
"""

import os
import json
import sqlite3
from typing import Dict, Any, List, Optional, Tuple, Union
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orderflow_history.db")


def get_positioning_bias(quadrant: str) -> str:
    """
    Canonical mapping from the 9-variable institutional quadrant vocabulary
    to the 3-state trade directional bias (BULLISH, BEARISH, NEUTRAL).
    """
    bullish = {
        "LONG_BUILDUP",         # Aggressive buyers entering with expanding OI
        "SHORT_COVERING",        # Short sellers buying to cover/exit
        "ABSORPTION_BUY",       # Limit buyers absorbing aggressive sellers at lows (price rises)
        "SHORT_COVERING_DIV"     # Passive short covering holding bids under sell pressure
    }
    bearish = {
        "SHORT_BUILDUP",        # Aggressive sellers entering with expanding OI
        "LONG_UNWINDING",       # Long buyers selling to liquidate inventory
        "ABSORPTION_SELL",      # Limit sellers absorbing aggressive buyers at highs (price drops)
        "LONG_UNWINDING_DIV"    # Passive long liquidation hitting bids under buy pressure
    }
    if quadrant in bullish:
        return "BULLISH"
    elif quadrant in bearish:
        return "BEARISH"
    return "NEUTRAL"


class OrderFlowHistoryDB:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """Initializes tables and indexes for historical footprint storage with backward-compatible migrations."""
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
                positioning_bias TEXT,
                is_post_close INTEGER DEFAULT 0,
                signals_json TEXT,
                ladder_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, timestamp)
            );
            """)

            # Safe migrations for existing databases
            for col, col_type in [
                ("positioning_bias", "TEXT"),
                ("is_post_close", "INTEGER DEFAULT 0")
            ]:
                try:
                    conn.execute(f"ALTER TABLE footprint_candles ADD COLUMN {col} {col_type};")
                except sqlite3.OperationalError:
                    pass  # Column already exists

            conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_date ON footprint_candles(symbol, session_date);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_ts ON footprint_candles(symbol, timestamp);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_session_date ON footprint_candles(session_date);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_post_close ON footprint_candles(is_post_close);")
            conn.commit()

    def save_candle(self, c: Any) -> bool:
        """Saves or updates a single CandleOrderFlow object."""
        res = self.save_candles([c])
        return res.get("total_saved", 0) > 0

    def save_candles(self, candles: List[Any]) -> Dict[str, Any]:
        """
        Batch upserts CandleOrderFlow objects into SQLite.
        Correctly extracts and persists:
        - signals from c.signals or c.orderflow_signals
        - tick levels from c.tick_deltas or c.tick_levels
        - positioning_bias (BULLISH, BEARISH, NEUTRAL)
        - is_post_close flag (15:31 to 15:39 IST auction bars)
        Returns detailed summary with per-symbol counts committed.
        """
        if not candles:
            return {"total_saved": 0, "by_symbol": {}}

        from orderflow_store import normalize_symbol

        rows = []
        counts_by_symbol: Dict[str, int] = {}

        for c in candles:
            if hasattr(c, "timestamp"):
                ts = c.timestamp
                raw_sym = getattr(c, "symbol", "")
                sym = normalize_symbol(raw_sym)
                tf = getattr(c, "timeframe", "1m")
                open_p = float(getattr(c, "open_price", 0.0))
                high_p = float(getattr(c, "high_price", 0.0))
                low_p = float(getattr(c, "low_price", 0.0))
                close_p = float(getattr(c, "close_price", 0.0))
                prev_close_p = float(getattr(c, "prev_close_price", open_p))
                price_chg = float(getattr(c, "price_change", round(close_p - prev_close_p, 2)))
                vol = int(getattr(c, "total_volume", 0))
                b_vol = int(getattr(c, "total_buy_vol", 0))
                s_vol = int(getattr(c, "total_sell_vol", 0))
                net_d = int(getattr(c, "net_delta", 0))
                min_d = int(getattr(c, "min_delta", net_d))
                max_d = int(getattr(c, "max_delta", net_d))
                cvd_val = int(getattr(c, "cvd", 0))
                poc_p = float(getattr(c, "poc_price", 0.0))
                oi_val = int(getattr(c, "open_interest", 0))
                oi_chg = int(getattr(c, "oi_change", 0))
                oi_day_chg = int(getattr(c, "oi_day_change", 0))
                quad = getattr(c, "positioning_quadrant", "")
                is_post = int(getattr(c, "is_post_close", False))

                # Correct field lookup for signals: c.signals or c.orderflow_signals
                sigs = getattr(c, "signals", getattr(c, "orderflow_signals", {}))

                # Correct field lookup for ladder: c.tick_deltas or c.tick_levels
                raw_levels = getattr(c, "tick_deltas", getattr(c, "tick_levels", []))
                ladder = []
                for lvl in raw_levels:
                    if hasattr(lvl, "price"):
                        ladder.append({
                            "price": float(lvl.price),
                            "delta": int(lvl.delta),
                            "volume": int(lvl.volume),
                            "trades": int(getattr(lvl, "trades", 0)),
                            "buy_vol": int(lvl.buy_vol),
                            "sell_vol": int(lvl.sell_vol),
                            "is_poc": bool(getattr(lvl, "is_poc", False)),
                            "is_buy_imbalance": bool(getattr(lvl, "is_buy_imbalance", False)),
                            "is_sell_imbalance": bool(getattr(lvl, "is_sell_imbalance", False))
                        })
                    elif isinstance(lvl, dict):
                        ladder.append(lvl)
            elif isinstance(c, dict):
                ts = c.get("timestamp") or c.get("date_str") or ""
                raw_sym = c.get("symbol", "")
                sym = normalize_symbol(raw_sym)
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
                is_post = int(bool(c.get("is_post_close", False) or ("15:3" in ts or "15:40" in ts)))

                sigs = c.get("signals") or c.get("orderflow_signals") or {}
                raw_ladder = c.get("tick_deltas") or c.get("tick_levels") or c.get("footprint", []) or c.get("levels", [])
                ladder = []
                for lvl in raw_ladder:
                    if isinstance(lvl, dict):
                        p = float(lvl.get("price", 0))
                        bv = int(lvl.get("buy_vol", 0))
                        sv = int(lvl.get("sell_vol", 0))
                        d = int(lvl.get("delta", bv - sv))
                        v = int(lvl.get("volume", bv + sv))
                        ladder.append({
                            "price": p,
                            "delta": d,
                            "volume": v,
                            "trades": int(lvl.get("trades", 0)),
                            "buy_vol": bv,
                            "sell_vol": sv,
                            "is_poc": bool(lvl.get("is_poc", False)),
                            "is_buy_imbalance": bool(lvl.get("is_buy_imbalance", False)),
                            "is_sell_imbalance": bool(lvl.get("is_sell_imbalance", False))
                        })
            else:
                continue

            if not ts or not sym:
                continue

            session_date = ts[:10]
            bias = get_positioning_bias(quad)

            rows.append((
                sym, session_date, tf, ts,
                open_p, high_p, low_p, close_p, prev_close_p, price_chg,
                vol, b_vol, s_vol, net_d, min_d, max_d, cvd_val, poc_p,
                oi_val, oi_chg, oi_day_chg, quad, bias, is_post,
                json.dumps(sigs), json.dumps(ladder)
            ))
            counts_by_symbol[sym] = counts_by_symbol.get(sym, 0) + 1

        if not rows:
            return {"total_saved": 0, "by_symbol": {}}

        sql = """
        INSERT INTO footprint_candles (
            symbol, session_date, timeframe, timestamp,
            open, high, low, close, prev_close, price_change,
            volume, total_buy_vol, total_sell_vol,
            net_delta, min_delta, max_delta, cvd, poc_price,
            open_interest, oi_change, oi_day_change, positioning_quadrant, positioning_bias, is_post_close,
            signals_json, ladder_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            positioning_bias=excluded.positioning_bias,
            is_post_close=excluded.is_post_close,
            signals_json=excluded.signals_json,
            ladder_json=excluded.ladder_json;
        """

        with self._get_connection() as conn:
            conn.executemany(sql, rows)
            conn.commit()

        return {
            "total_saved": len(rows),
            "by_symbol": counts_by_symbol
        }

    def query_candles(
        self,
        symbol: str,
        start_date: str,
        end_date: Optional[str] = None,
        include_ladder: bool = False,
        exclude_post_close: bool = False,
        limit: int = 1000
    ) -> Dict[str, Any]:
        """
        Queries historical footprint candles for single or multiple symbols.
        Supports:
        - exclude_post_close=True: drops the 9 auction bars (15:31 to 15:39 IST)
        - include_ladder=True: returns per-price-level delta ladder
        - multi-symbol parsing: symbol="NIFTY_FUT, NIFTY 25100 CE"
        """
        from orderflow_store import normalize_symbol

        raw_symbols = [s.strip() for s in symbol.split(",") if s.strip()]
        norm_symbols = [normalize_symbol(s) for s in raw_symbols]

        clean_start = start_date[:10]
        clean_end = (end_date or start_date)[:10]

        post_close_clause = "AND is_post_close = 0" if exclude_post_close else ""

        candles_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        all_candles: List[Dict[str, Any]] = []

        with self._get_connection() as conn:
            for sym in norm_symbols:
                sql = f"""
                SELECT symbol, session_date, timeframe, timestamp,
                       open, high, low, close, prev_close, price_change,
                       volume, total_buy_vol, total_sell_vol,
                       net_delta, min_delta, max_delta, cvd, poc_price,
                       open_interest, oi_change, oi_day_change, positioning_quadrant, positioning_bias, is_post_close,
                       signals_json, ladder_json
                FROM footprint_candles
                WHERE (symbol = ? OR symbol LIKE ?)
                  AND session_date >= ?
                  AND session_date <= ?
                  {post_close_clause}
                ORDER BY timestamp ASC
                LIMIT ?;
                """
                cursor = conn.execute(sql, (sym, f"%{sym}%", clean_start, clean_end, limit))
                sym_list = []
                for row in cursor.fetchall():
                    quad = row["positioning_quadrant"] or "NEUTRAL"
                    bias = row["positioning_bias"] or get_positioning_bias(quad)

                    sigs = {}
                    if row["signals_json"]:
                        try:
                            sigs = json.loads(row["signals_json"])
                        except Exception:
                            sigs = {}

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
                        "delta_extremes_note": "min_delta and max_delta in GoCharting reflect the minimum and maximum delta observed across price levels on the footprint ladder.",
                        "cvd": row["cvd"],
                        "poc_price": row["poc_price"],
                        "open_interest": row["open_interest"],
                        "oi_change": row["oi_change"],
                        "oi_day_change": row["oi_day_change"],
                        "positioning_quadrant": quad,
                        "positioning_bias": bias,
                        "is_post_close": bool(row["is_post_close"]),
                        "orderflow_signals": sigs,
                        "signals": sigs
                    }

                    if include_ladder:
                        ladder = []
                        if row["ladder_json"]:
                            try:
                                ladder = json.loads(row["ladder_json"])
                            except Exception:
                                ladder = []
                        c_dict["tick_levels"] = ladder
                        c_dict["tick_deltas"] = ladder

                    sym_list.append(c_dict)

                candles_by_symbol[sym] = sym_list
                all_candles.extend(sym_list)

        # Multi-symbol vs single-symbol response
        if len(norm_symbols) > 1:
            return {
                "status": "ok",
                "symbols": norm_symbols,
                "start_date": clean_start,
                "end_date": clean_end,
                "exclude_post_close": exclude_post_close,
                "include_ladder": include_ladder,
                "total_candles": len(all_candles),
                "by_symbol": candles_by_symbol
            }

        single_sym = norm_symbols[0]
        candles = candles_by_symbol.get(single_sym, [])
        total_bars = len(candles)
        first_bar = candles[0]["timestamp"] if total_bars > 0 else None
        last_bar = candles[-1]["timestamp"] if total_bars > 0 else None
        total_vol = sum(c["volume"] for c in candles)
        net_session_delta = sum(c["net_delta"] for c in candles)

        return {
            "status": "ok",
            "symbol": single_sym,
            "start_date": clean_start,
            "end_date": clean_end,
            "total_candles": total_bars,
            "first_bar": first_bar,
            "last_bar": last_bar,
            "total_volume": total_vol,
            "period_net_delta": net_session_delta,
            "exclude_post_close": exclude_post_close,
            "include_ladder": include_ladder,
            "candles": candles
        }

    def get_session_summary(
        self,
        symbol: str,
        date: str,
        exclude_post_close: bool = False
    ) -> Dict[str, Any]:
        """
        Computes high-level day aggregates in one call:
        - Open, High, Low, Close, Price Change
        - Total Volume, Day Net Delta, CVD start & end
        - Full 9-value Quadrant distribution and 3-bias counts
        - Aggregated signal counts (Absorption at High/Low, CVD Divergence, Imbalances)
        - Session completeness (detects missing minutes / gap check)
        """
        from orderflow_store import normalize_symbol
        norm_sym = normalize_symbol(symbol)
        clean_date = date[:10]

        post_close_clause = "AND is_post_close = 0" if exclude_post_close else ""

        sql = f"""
        SELECT symbol, session_date, timestamp, open, high, low, close, volume,
               net_delta, cvd, poc_price, positioning_quadrant, positioning_bias,
               is_post_close, signals_json
        FROM footprint_candles
        WHERE (symbol = ? OR symbol LIKE ?)
          AND session_date = ?
          {post_close_clause}
        ORDER BY timestamp ASC;
        """

        with self._get_connection() as conn:
            cursor = conn.execute(sql, (norm_sym, f"%{norm_sym}%", clean_date))
            rows = cursor.fetchall()

        if not rows:
            return {
                "status": "not_found",
                "message": f"No candles found for {norm_sym} on {clean_date} in historical database.",
                "symbol": norm_sym,
                "session_date": clean_date
            }

        total_bars = len(rows)
        day_open = rows[0]["open"]
        day_high = max(r["high"] for r in rows)
        day_low = min(r["low"] for r in rows)
        day_close = rows[-1]["close"]
        day_chg = round(day_close - day_open, 2)
        day_vol = sum(r["volume"] for r in rows)
        day_delta = sum(r["net_delta"] for r in rows)
        cvd_start = rows[0]["cvd"]
        cvd_end = rows[-1]["cvd"]

        # Quadrant & Bias distribution
        quad_counts: Dict[str, int] = {}
        bias_counts: Dict[str, int] = {"BULLISH": 0, "BEARISH": 0, "NEUTRAL": 0}
        absorption_low = 0
        absorption_high = 0
        divergence_cnt = 0
        imbalance_cnt = 0

        timestamps = []
        for r in rows:
            q = r["positioning_quadrant"] or "NEUTRAL"
            b = r["positioning_bias"] or get_positioning_bias(q)
            quad_counts[q] = quad_counts.get(q, 0) + 1
            bias_counts[b] = bias_counts.get(b, 0) + 1
            timestamps.append(r["timestamp"])

            if r["signals_json"]:
                try:
                    s = json.loads(r["signals_json"])
                    if s.get("absorption_at_low"):
                        absorption_low += 1
                    if s.get("absorption_at_high"):
                        absorption_high += 1
                    if s.get("delta_divergence") or s.get("close_to_close_divergence"):
                        divergence_cnt += 1
                    if s.get("stacked_buy_imbalance") or s.get("stacked_sell_imbalance"):
                        imbalance_cnt += 1
                except Exception:
                    pass

        # Session Completeness & Gap Check (09:15 to 15:30 = 375 standard continuous trading minutes)
        first_ts = timestamps[0]
        last_ts = timestamps[-1]
        is_full = (total_bars >= 370) and ("09:15" in first_ts) and ("15:2" in last_ts or "15:3" in last_ts)

        # Gap detection
        missing_minutes = []
        parsed_times = []
        for ts_str in timestamps:
            try:
                # Extract HH:MM
                hh_mm = ts_str.split("T")[1][:5]
                parsed_times.append(hh_mm)
            except Exception:
                pass

        if parsed_times:
            # Check continuous expected minutes from 09:15 to 15:30
            cur_h, cur_m = 9, 15
            parsed_set = set(parsed_times)
            while (cur_h < 15) or (cur_h == 15 and cur_m <= 30):
                target = f"{cur_h:02d}:{cur_m:02d}"
                if target not in parsed_set:
                    missing_minutes.append(target)
                cur_m += 1
                if cur_m == 60:
                    cur_h += 1
                    cur_m = 0

        return {
            "status": "ok",
            "symbol": norm_sym,
            "session_date": clean_date,
            "price_summary": {
                "day_open": day_open,
                "day_high": day_high,
                "day_low": day_low,
                "day_close": day_close,
                "day_change": day_chg
            },
            "orderflow_summary": {
                "total_volume": day_vol,
                "day_net_delta": day_delta,
                "cvd_open": cvd_start,
                "cvd_close": cvd_end
            },
            "quadrant_distribution": quad_counts,
            "positioning_bias_distribution": bias_counts,
            "signal_counts": {
                "absorption_at_low": absorption_low,
                "absorption_at_high": absorption_high,
                "delta_divergence": divergence_cnt,
                "stacked_imbalances": imbalance_cnt
            },
            "session_completeness": {
                "is_full_session": is_full,
                "candle_count": total_bars,
                "first_candle": first_ts,
                "last_candle": last_ts,
                "missing_minutes_count": len(missing_minutes),
                "missing_minutes": missing_minutes[:15]  # Report up to 15 gaps if any
            }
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
                       SUM(volume) as total_volume, SUM(net_delta) as day_delta
                FROM footprint_candles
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
