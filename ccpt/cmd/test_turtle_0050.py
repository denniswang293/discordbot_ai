import datetime as dt
import unittest
from zoneinfo import ZoneInfo
from unittest.mock import patch

import pandas as pd

from ccpt.core.google_finance import parse_quote
from ccpt.cmd.turtle_0050 import (
    MarketDataError,
    backtest,
    chart_bytes,
    completed_bars,
    dedupe_condition,
    due_report_slot,
    evaluate_signal,
    is_taiwan_trading_day,
    _fetch_daily_history,
    _build_market_snapshot,
)


def flat_bars(periods=80):
    index = pd.bdate_range("2024-01-01", periods=periods)
    high = [101.0] * periods
    high[-25] = 104.0  # older high distinguishes the 55-session S2 channel
    return pd.DataFrame({"open": [100.0] * periods, "high": high,
                         "low": [99.0] * periods, "close": [100.0] * periods,
                         "volume": [1000] * periods}, index=index)


class Turtle0050Tests(unittest.TestCase):
    def test_live_s1_s2_and_exit_references_use_completed_channel_levels(self):
        bars = flat_bars()
        self.assertEqual(evaluate_signal(102, bars)["type"], "S1")
        self.assertEqual(evaluate_signal(105, bars)["type"], "S2")
        # Older low is below the 10-session channel, isolating the S1 exit ref.
        bars.loc[bars.index[-15], "low"] = 90
        self.assertEqual(evaluate_signal(98, bars)["type"], "S1_EXIT_REFERENCE")

    def test_entry_and_exit_alerts_dedupe_by_condition_and_date(self):
        state = {}
        day = dt.date(2026, 12, 4)
        signal = {"type": "S1", "system": "S1", "price": 102, "reason": "breakout"}
        self.assertIsNotNone(dedupe_condition(state, signal, day))
        self.assertIsNone(dedupe_condition(state, signal, day))
        self.assertIsNone(dedupe_condition(state, {"type": "NONE"}, day))
        self.assertIsNotNone(dedupe_condition(state, signal, day + dt.timedelta(days=1)))

    def test_stale_intraday_data_does_not_alert(self):
        state = {}
        signal = {"type": "S2", "system": "S2", "price": 103, "reason": "breakout"}
        self.assertIsNone(dedupe_condition(state, {"type": "STALE"}, dt.date(2026, 1, 1)))
        self.assertEqual(state, {})

    def test_google_quote_preserves_timestamp_and_blocks_mismatched_basis(self):
        now = dt.datetime(2026, 12, 8, 12, 36, tzinfo=ZoneInfo("Asia/Taipei"))
        stats = "".join(
            f'<div class="KxsRFb"><div class="SwQK7">{label}</div><div class="dO6ijd">{value}</div></div>'
            for label, value in (("Open", "NT$90.40"), ("High", "NT$92.05"),
                                 ("Low", "NT$90.00"), ("Volume", "108.59M"))
        )
        html = (
            '<div class="zhtAvb"><span jsname="Pdsbrc">NT$91.15</span>'
            '<span jsname="xnruHf">-0.50</span>'
            '<div class="jZZ2de">Dec 8, 12:32:54&#8239;PM GMT+8 · TWD</div></div>'
            + stats
        )
        quote = parse_quote(html, now)
        self.assertEqual(quote["quote_time"], now.replace(minute=32, second=54))
        self.assertAlmostEqual(quote["previous_close"], 91.65)
        self.assertEqual(quote["volume"], 108_590_000)
        bars = flat_bars()
        bars.index = pd.bdate_range(end="2026-12-07", periods=len(bars))
        snapshot = _build_market_snapshot(quote, bars, now)
        self.assertTrue(snapshot["quote_fresh"])
        self.assertFalse(snapshot["basis_matches"])
        self.assertFalse(_build_market_snapshot(quote, bars, now + dt.timedelta(minutes=15))["quote_fresh"])

    def test_daily_history_falls_back_to_shorter_range(self):
        class FakeTicker:
            calls = []

            def history(self, **kwargs):
                self.calls.append(kwargs["period"])
                if kwargs["period"] == "5y":
                    return pd.DataFrame()
                return flat_bars(80)

        ticker = FakeTicker()
        result = _fetch_daily_history(ticker)
        self.assertEqual(ticker.calls, ["5y", "2y"])
        self.assertEqual(len(result), 80)

    def test_chart_marks_latest_quote_separately_from_completed_bars(self):
        bars = flat_bars(60)
        snapshot = {
            "price": 102.5,
            "quote_time": dt.datetime(2026, 12, 7, 9, 10, tzinfo=ZoneInfo("Asia/Taipei")),
            "quote_fresh": False,
        }
        output = chart_bytes(bars, live_snapshot=snapshot)
        self.assertTrue(output.getvalue().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_completed_bars_drops_today_and_checks_freshness(self):
        now = dt.datetime.now(ZoneInfo("Asia/Taipei"))
        prior = pd.Timestamp(now.date() - dt.timedelta(days=1))
        index = pd.DatetimeIndex([prior, pd.Timestamp(now.date())])
        data = pd.DataFrame({"open": [10, 10], "high": [11, 99], "low": [9, 9],
                             "close": [10, 99], "volume": [100, 100]}, index=index)
        result = completed_bars(data, now)
        self.assertEqual(len(result), 1)
        self.assertEqual(result.close.iloc[-1], 10)
        stale = pd.DataFrame({"close": [10]}, index=pd.DatetimeIndex([now.date() - dt.timedelta(days=30)]))
        with self.assertRaises(MarketDataError):
            completed_bars(stale, now)

    def test_calendar_suppresses_weekends(self):
        self.assertFalse(is_taiwan_trading_day(dt.date(2026, 12, 5)))
        self.assertFalse(is_taiwan_trading_day(dt.date(2026, 12, 25)))
        self.assertTrue(is_taiwan_trading_day(dt.date(2026, 12, 4)))

    def test_calendar_dependency_missing_fails_closed(self):
        with patch("ccpt.cmd.turtle_0050._tw_holidays", return_value=None):
            self.assertFalse(is_taiwan_trading_day(dt.date(2026, 12, 4)))

    def test_schedule_slot_tolerates_loop_jitter_and_dedupes(self):
        now = dt.datetime(2026, 12, 4, 9, 3, tzinfo=ZoneInfo("Asia/Taipei"))
        self.assertEqual(due_report_slot(now, set()), (9, 0))
        self.assertIsNone(due_report_slot(now, {"2026-12-04:09:00"}))

    def test_backtest_has_four_funded_systems_and_required_metrics(self):
        bars = flat_bars(100)
        result = backtest(bars)
        self.assertEqual(set(result["curve"].columns), {"S1", "S2", "buy_hold", "monthly_dca"})
        self.assertEqual(result["assumptions"]["funding_per_system"], 1_040_000)
        for name in ("S1", "S2", "buy_hold", "monthly_dca"):
            stats = result[name]
            for field in ("total_return_pct", "cagr_pct", "max_drawdown_pct", "win_rate_pct", "trades", "cost", "final_nav"):
                self.assertIn(field, stats)
                self.assertGreaterEqual(stats[field], 0 if field in ("trades", "cost") else float("-inf"))
            self.assertEqual(len(result["curve"][name]), len(bars))

    def test_backtest_stop_and_channel_exit_are_simulated_without_lookahead(self):
        bars = flat_bars(100)
        breakout_idx = 65
        bars.iloc[breakout_idx, bars.columns.get_loc("close")] = 103
        bars.iloc[breakout_idx, bars.columns.get_loc("high")] = 104
        # Entry occurs next session open; this following bar hits the ATR stop.
        bars.iloc[breakout_idx + 2, bars.columns.get_loc("low")] = 80
        bars.iloc[breakout_idx + 2, bars.columns.get_loc("close")] = 90
        result = backtest(bars)
        self.assertGreaterEqual(result["S1"]["trades"], 2)
        self.assertGreater(result["S1"]["cost"], 0)

    def test_turtle_keeps_monthly_cash_contribution_when_position_exits(self):
        bars = flat_bars(80)
        bars.iloc[20, bars.columns.get_loc("close")] = 102.0
        bars.iloc[25, bars.columns.get_loc("close")] = 98.0
        result = backtest(bars, initial_cash=1_000, monthly_contribution=100)
        # February's contribution arrives while S1 is open and must remain as
        # cash after the subsequent exit instead of being overwritten.
        self.assertGreater(result["S1"]["final_nav"], 1_250)


if __name__ == "__main__":
    unittest.main()
