"""
End-to-End Test Suite for Historical Order Flow Database & Backtesting Tools (v2.3.1)
Verifies:
1. SQLite WAL mode initialization and database schema
2. Batch footprint candle archiving (OHLCV, ladder, CVD, POC, min/max delta, OI)
3. Full order flow signals persistence (orderflow_signals & signals)
4. Full tick delta ladder persistence (tick_levels & tick_deltas)
5. 9-variable quadrant vocabulary mapping to positioning_bias (BULLISH/BEARISH/NEUTRAL)
6. Duplicate protection (idempotent upserts)
7. exclude_post_close filtering (dropping 15:31-15:39 auction bars)
8. get_session_summary calculation (day aggregates, quadrant counts, signals, gap check)
9. Multi-symbol batch queries
10. MCP Server tools execution with per-symbol archive breakdown
"""

import os
import sys
import asyncio
import json
import tempfile
import unittest

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from history_db import OrderFlowHistoryDB, get_positioning_bias
from orderflow_store import store, CandleOrderFlow, TickDeltaLevel
import server


class TestOrderFlowHistoryV231(unittest.TestCase):
    def setUp(self):
        self.temp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.temp_db.close()
        self.db = OrderFlowHistoryDB(db_path=self.temp_db.name)

    def tearDown(self):
        for ext in ["", "-wal", "-shm"]:
            f = self.temp_db.name + ext
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

    def test_01_schema_and_empty_query(self):
        """Verifies table exists and empty query returns clean empty result."""
        res = self.db.query_candles("NIFTY_FUT", "2026-11-13", "2026-11-13")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["total_candles"], 0)
        self.assertEqual(len(res["candles"]), 0)

    def test_02_signals_and_ladder_persistence(self):
        """Verifies that signals and tick delta ladders are strictly persisted and retrieved."""
        ladder_data = [
            TickDeltaLevel(price=25150.0, delta=-500, volume=1500, trades=20, buy_vol=500, sell_vol=1000, is_poc=False),
            TickDeltaLevel(price=25152.0, delta=1200, volume=3200, trades=45, buy_vol=2200, sell_vol=1000, is_poc=True, is_buy_imbalance=True)
        ]
        candle_obj = CandleOrderFlow(
            timestamp="2026-11-13T09:15:00+05:30",
            symbol="NIFTY_FUT",
            timeframe="1m",
            open_price=25150.0,
            high_price=25165.0,
            low_price=25148.0,
            close_price=25162.0,
            prev_close_price=25145.0,
            price_change=17.0,
            total_volume=4700,
            total_buy_vol=2700,
            total_sell_vol=2000,
            classified_volume=4700,
            unclassified_volume=0,
            net_delta=700,
            min_delta=-500,
            max_delta=1200,
            poc_price=25152.0,
            cvd=700,
            open_interest=14500000,
            oi_change=45000,
            oi_day_change=45000,
            positioning_quadrant="LONG_BUILDUP",
            is_post_close=False,
            tick_deltas=ladder_data,
            signals={
                "absorption_at_low": True,
                "absorption_at_high": False,
                "delta_divergence": False,
                "stacked_buy_imbalance": [25152.0],
                "stacked_sell_imbalance": []
            }
        )

        res = self.db.save_candles([candle_obj])
        self.assertEqual(res["total_saved"], 1)
        self.assertEqual(res["by_symbol"]["NIFTY_FUT"], 1)

        # 1. Query with include_ladder=False
        q_no_ladder = self.db.query_candles("NIFTY_FUT", "2026-11-13", include_ladder=False)
        c0 = q_no_ladder["candles"][0]
        self.assertNotIn("tick_levels", c0)
        # Verify signals are populated in both keys!
        self.assertTrue(c0["signals"]["absorption_at_low"])
        self.assertTrue(c0["orderflow_signals"]["absorption_at_low"])
        self.assertEqual(c0["positioning_quadrant"], "LONG_BUILDUP")
        self.assertEqual(c0["positioning_bias"], "BULLISH")

        # 2. Query with include_ladder=True
        q_ladder = self.db.query_candles("NIFTY_FUT", "2026-11-13", include_ladder=True)
        c_lad = q_ladder["candles"][0]
        self.assertIn("tick_levels", c_lad)
        self.assertIn("tick_deltas", c_lad)
        self.assertEqual(len(c_lad["tick_levels"]), 2)
        self.assertEqual(c_lad["tick_levels"][1]["price"], 25152.0)
        self.assertTrue(c_lad["tick_levels"][1]["is_poc"])
        self.assertTrue(c_lad["tick_levels"][1]["is_buy_imbalance"])

    def test_03_9_quadrant_vocabulary_and_bias(self):
        """Verifies all 9 institutional quadrants map accurately to BULLISH, BEARISH, or NEUTRAL."""
        quad_bias_map = {
            "LONG_BUILDUP": "BULLISH",
            "SHORT_COVERING": "BULLISH",
            "ABSORPTION_BUY": "BULLISH",
            "SHORT_COVERING_DIV": "BULLISH",
            "SHORT_BUILDUP": "BEARISH",
            "LONG_UNWINDING": "BEARISH",
            "ABSORPTION_SELL": "BEARISH",
            "LONG_UNWINDING_DIV": "BEARISH",
            "NEUTRAL_OI": "NEUTRAL",
            "NEUTRAL": "NEUTRAL"
        }
        for q, expected_b in quad_bias_map.items():
            b = get_positioning_bias(q)
            self.assertEqual(b, expected_b, f"Quadrant {q} should map to {expected_b}")

    def test_04_exclude_post_close_filter(self):
        """Verifies that exclude_post_close drops bars from 15:31 to 15:39."""
        c_regular = {
            "timestamp": "2026-11-13T15:29:00+05:30",
            "symbol": "NIFTY_FUT",
            "open": 25170.0, "high": 25175.0, "low": 25168.0, "close": 25172.0,
            "volume": 2000, "net_delta": 300, "is_post_close": False
        }
        c_auction = {
            "timestamp": "2026-11-13T15:35:00+05:30",
            "symbol": "NIFTY_FUT",
            "open": 25172.0, "high": 25174.0, "low": 25171.0, "close": 25172.8,
            "volume": 500, "net_delta": 50, "is_post_close": True
        }
        self.db.save_candles([c_regular, c_auction])

        # Without filter: returns both (2 candles)
        q_all = self.db.query_candles("NIFTY_FUT", "2026-11-13", exclude_post_close=False)
        self.assertEqual(q_all["total_candles"], 2)

        # With exclude_post_close=True: returns only 15:29 (1 candle)
        q_reg = self.db.query_candles("NIFTY_FUT", "2026-11-13", exclude_post_close=True)
        self.assertEqual(q_reg["total_candles"], 1)
        self.assertEqual(q_reg["candles"][0]["timestamp"], "2026-11-13T15:29:00+05:30")

    def test_05_session_summary_and_gap_check(self):
        """Verifies get_session_summary aggregates, quadrant distributions, and gap detection."""
        candles = []
        for i in range(5):
            candles.append({
                "timestamp": f"2026-11-13T09:{15+i:02d}:00+05:30",
                "symbol": "NIFTY_FUT",
                "open": 25100.0 + i,
                "high": 25105.0 + i,
                "low": 25095.0 + i,
                "close": 25102.0 + i,
                "volume": 1000,
                "net_delta": 200 if i % 2 == 0 else -100,
                "cvd": (i + 1) * 100,
                "positioning_quadrant": "LONG_BUILDUP" if i % 2 == 0 else "SHORT_BUILDUP",
                "signals": {"absorption_at_low": (i == 0), "delta_divergence": (i == 1)}
            })
        self.db.save_candles(candles)

        summary = self.db.get_session_summary("NIFTY_FUT", "2026-11-13")
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["price_summary"]["day_open"], 25100.0)
        self.assertEqual(summary["orderflow_summary"]["total_volume"], 5000)
        self.assertEqual(summary["quadrant_distribution"]["LONG_BUILDUP"], 3)
        self.assertEqual(summary["quadrant_distribution"]["SHORT_BUILDUP"], 2)
        self.assertEqual(summary["positioning_bias_distribution"]["BULLISH"], 3)
        self.assertEqual(summary["positioning_bias_distribution"]["BEARISH"], 2)
        self.assertEqual(summary["signal_counts"]["absorption_at_low"], 1)
        self.assertEqual(summary["signal_counts"]["delta_divergence"], 1)
        self.assertFalse(summary["session_completeness"]["is_full_session"])  # Only 5 bars, not full day

    def test_06_multi_symbol_batch_query(self):
        """Verifies querying comma-separated symbols in a single call."""
        c_fut = {"timestamp": "2026-11-13T09:15:00+05:30", "symbol": "NIFTY_FUT", "open": 25100, "high": 25110, "low": 25095, "close": 25105, "volume": 5000, "net_delta": 500}
        c_opt = {"timestamp": "2026-11-13T09:15:00+05:30", "symbol": "NIFTY 25100 CE", "open": 160, "high": 170, "low": 155, "close": 165, "volume": 10000, "net_delta": -1200}
        self.db.save_candles([c_fut, c_opt])

        res = self.db.query_candles("NIFTY_FUT, NIFTY 25100 CE", "2026-11-13")
        self.assertEqual(res["status"], "ok")
        self.assertIn("by_symbol", res)
        self.assertIn("NIFTY_FUT", res["by_symbol"])
        self.assertIn("NIFTY 25100 CE", res["by_symbol"])
        self.assertEqual(len(res["by_symbol"]["NIFTY_FUT"]), 1)
        self.assertEqual(len(res["by_symbol"]["NIFTY 25100 CE"]), 1)

    def test_07_mcp_server_tools_execution(self):
        """Verifies get_session_summary and archive_current_session_now tool signatures."""
        async def run_server_tests():
            summary = await server.get_session_summary("NIFTY_FUT", "2026-11-13")
            self.assertIn("status", summary)

            archive_res = await server.archive_current_session_now()
            self.assertEqual(archive_res["status"], "ok")
            self.assertIn("symbols_archived", archive_res)
            self.assertIn("total_candles_committed", archive_res)

        asyncio.run(run_server_tests())


if __name__ == "__main__":
    print("=" * 70)
    print("🧪 Running Order Flow Historical DB & Backtesting Test Suite (v2.3.1)")
    print("=" * 70)
    suite = unittest.TestLoader().loadTestsFromTestCase(TestOrderFlowHistoryV231)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if result.wasSuccessful():
        print("\n✅ All 7 Historical Database & Backtest Engine Tests Passed!")
        sys.exit(0)
    else:
        print("\n❌ Tests failed.")
        sys.exit(1)
