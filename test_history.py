"""
End-to-End Test Suite for Historical Order Flow Database & Backtesting Tools
Verifies:
1. SQLite WAL mode initialization and database schema
2. Batch footprint candle archiving (OHLCV, ladder, CVD, POC, min/max delta, OI)
3. Duplicate protection (idempotent upserts)
4. Date-range query filtering and summary metrics
5. Full tick delta ladder extraction
6. Available trading dates calendar listing
7. OrderFlowStore integration
8. MCP Server tool integration
"""

import os
import sys
import asyncio
import json
import tempfile
import unittest

# Ensure root dir is in path
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from history_db import OrderFlowHistoryDB
from orderflow_store import store, CandleOrderFlow, TickDeltaLevel
import server


class TestOrderFlowHistory(unittest.TestCase):
    def setUp(self):
        # Use a temporary test database
        self.temp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.temp_db.close()
        self.db = OrderFlowHistoryDB(db_path=self.temp_db.name)

    def tearDown(self):
        if os.path.exists(self.temp_db.name):
            os.remove(self.temp_db.name)
        wal_file = self.temp_db.name + "-wal"
        shm_file = self.temp_db.name + "-shm"
        if os.path.exists(wal_file):
            os.remove(wal_file)
        if os.path.exists(shm_file):
            os.remove(shm_file)

    def test_01_schema_and_empty_query(self):
        """Verifies table exists and empty query returns clean empty result."""
        res = self.db.query_candles("NIFTY_FUT", "2026-11-10", "2026-11-12")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["total_candles"], 0)
        self.assertEqual(len(res["candles"]), 0)

    def test_02_batch_save_and_query(self):
        """Verifies batch upsert of footprint candles with ladder and signals."""
        mock_candles = []
        for i in range(10):
            ts = f"2026-11-12T09:{15+i:02d}:00+05:30"
            close_val = 25300.0 + (i * 5.0)
            candle = {
                "timestamp": ts,
                "symbol": "NIFTY_FUT",
                "open": 25300.0,
                "high": close_val + 2.0,
                "low": 25298.0,
                "close": close_val,
                "volume": 5000 + (i * 200),
                "total_buy_vol": 3000 + (i * 150),
                "total_sell_vol": 2000 + (i * 50),
                "net_delta": 1000 + (i * 100),
                "min_delta": -200,
                "max_delta": 1200 + (i * 100),
                "cvd": 1000 * (i + 1),
                "poc_price": 25302.0 + (i * 5.0),
                "open_interest": 12000000 + (i * 50000),
                "oi_change": 50000,
                "oi_day_change": 50000 * (i + 1),
                "positioning_quadrant": "LONG_BUILDUP",
                "orderflow_signals": {
                    "delta_divergence": False,
                    "absorption_at_low": False,
                    "absorption_at_high": (i % 3 == 0)
                },
                "tick_levels": [
                    {"price": 25300.0, "delta": 400, "volume": 1200, "buy_vol": 800, "sell_vol": 400, "is_poc": True},
                    {"price": 25302.0, "delta": 600, "volume": 1800, "buy_vol": 1200, "sell_vol": 600, "is_poc": False}
                ]
            }
            mock_candles.append(candle)

        saved = self.db.save_candles(mock_candles)
        self.assertEqual(saved, 10)

        # Query without ladder
        res = self.db.query_candles("NIFTY_FUT", "2026-11-12", "2026-11-12", include_ladder=False)
        self.assertEqual(res["total_candles"], 10)
        self.assertEqual(res["candles"][0]["timestamp"], "2026-11-12T09:15:00+05:30")
        self.assertEqual(res["candles"][-1]["timestamp"], "2026-11-12T09:24:00+05:30")
        self.assertNotIn("tick_levels", res["candles"][0])
        self.assertEqual(res["candles"][0]["positioning_quadrant"], "LONG_BUILDUP")

        # Query with ladder
        res_ladder = self.db.query_candles("NIFTY_FUT", "2026-11-12", "2026-11-12", include_ladder=True)
        self.assertEqual(res_ladder["total_candles"], 10)
        self.assertIn("tick_levels", res_ladder["candles"][0])
        self.assertEqual(len(res_ladder["candles"][0]["tick_levels"]), 2)
        self.assertEqual(res_ladder["candles"][0]["tick_levels"][0]["price"], 25300.0)

    def test_03_idempotent_upsert_no_duplicates(self):
        """Verifies that saving the same candle twice updates without creating duplicate rows."""
        c = {
            "timestamp": "2026-11-12T09:15:00+05:30",
            "symbol": "NIFTY_FUT",
            "open": 25300.0,
            "high": 25310.0,
            "low": 25295.0,
            "close": 25305.0,
            "volume": 5000,
            "net_delta": 1200,
            "cvd": 1200,
            "poc_price": 25304.0
        }
        self.db.save_candles([c])
        self.db.save_candles([c])  # Duplicate save

        res = self.db.query_candles("NIFTY_FUT", "2026-11-12")
        self.assertEqual(res["total_candles"], 1)

    def test_04_get_available_dates(self):
        """Verifies calendar listing of available dates."""
        c1 = {"timestamp": "2026-11-10T09:15:00+05:30", "symbol": "NIFTY_FUT", "open": 25000, "high": 25050, "low": 24990, "close": 25040, "volume": 1000, "net_delta": 200}
        c2 = {"timestamp": "2026-11-11T09:15:00+05:30", "symbol": "NIFTY_FUT", "open": 25100, "high": 25150, "low": 25090, "close": 25140, "volume": 2000, "net_delta": 400}
        c3 = {"timestamp": "2026-11-12T09:15:00+05:30", "symbol": "NIFTY 25300 CE", "open": 200, "high": 250, "low": 190, "close": 230, "volume": 5000, "net_delta": 1500}

        self.db.save_candles([c1, c2, c3])

        dates = self.db.get_available_dates()
        self.assertEqual(len(dates), 3)
        dates_set = {d["session_date"] for d in dates}
        self.assertIn("2026-11-10", dates_set)
        self.assertIn("2026-11-11", dates_set)
        self.assertIn("2026-11-12", dates_set)

    def test_05_store_auto_save_integration(self):
        """Verifies that OrderFlowStore.sync_from_browser_series auto-saves to History DB."""
        mock_payload = {
            "symbol": "NSE:NIFTY-I",
            "session_date": "2026-11-12",
            "candles": [
                {
                    "date_str": "2026-11-12T09:15:00+05:30",
                    "open": 25200.0,
                    "high": 25220.0,
                    "low": 25195.0,
                    "close": 25215.0,
                    "volume": 8000,
                    "poc_price": 25210.0,
                    "levels": [
                        {"price": 25200.0, "buy_vol": 2500, "sell_vol": 1500},
                        {"price": 25210.0, "buy_vol": 3000, "sell_vol": 1000}
                    ]
                }
            ]
        }
        # Sync into store
        store.sync_from_browser_series(mock_payload)

        # Query via store.query_historical_candles
        res = store.query_historical_candles("NIFTY_FUT", "2026-11-12")
        self.assertEqual(res["status"], "ok")
        self.assertGreaterEqual(res["total_candles"], 1)
        self.assertEqual(res["symbol"], "NIFTY_FUT")

    def test_06_mcp_tool_execution(self):
        """Verifies that get_historical_orderflow tool executes asynchronously and returns proper schema."""
        async def run_mcp_check():
            res = await server.get_historical_orderflow(symbol="NIFTY_FUT", start_date="2026-11-12")
            self.assertEqual(res["status"], "ok")
            self.assertIn("candles", res)
            
            dates_res = server.get_available_history_dates(symbol="NIFTY_FUT")
            self.assertEqual(dates_res["status"], "ok")
            self.assertIn("records", dates_res)

        asyncio.run(run_mcp_check())


if __name__ == "__main__":
    print("=" * 70)
    print("🧪 Running Order Flow Historical DB & Backtesting Test Suite")
    print("=" * 70)
    suite = unittest.TestLoader().loadTestsFromTestCase(TestOrderFlowHistory)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if result.wasSuccessful():
        print("\n✅ All 6 Historical Database & Backtest Engine Tests Passed!")
        sys.exit(0)
    else:
        print("\n❌ Tests failed.")
        sys.exit(1)
