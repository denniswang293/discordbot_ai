"""0050.TW live Turtle condition monitor and adjusted-price backtest.

Live state stores alert dedupe keys only; it never tracks holdings or places orders.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import logging
import math
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
import matplotlib
matplotlib.use("Agg")
from matplotlib.patches import Rectangle
import matplotlib.pyplot as plt
import pandas as pd
from discord.ext import commands, tasks

from ccpt.core.google_finance import fetch_quote

log = logging.getLogger(__name__)
TZ = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parents[2]
STATE_FILE = ROOT / "data" / "json" / "turtle_0050.json"
DEFAULT_GUILD = 968815824498479134
DEFAULT_CHANNEL = 1312635711798771832
DEFAULT_THREAD = 1567073802675032194
FEE_RATE = 0.001425
TAX_RATE = 0.001
SLIPPAGE_RATE = 0.0005
FRESH_DAILY_DAYS = 5
QUOTE_MAX_AGE_MINUTES = 10
DAILY_CACHE_SECONDS = 30 * 60
MARKET_CLOSE = dt.time(13, 30)
REPORT_SLOTS = {(9, 0), (10, 0), (11, 0), (12, 0), (13, 0), (13, 35)}
_daily_cache_lock = threading.Lock()
_daily_cache_frame: pd.DataFrame | None = None
_daily_cache_time = 0.0
_daily_cache_session = None


class MarketDataError(RuntimeError):
    """Market data is unavailable, incomplete, or too stale for signals."""


def _frame_from_download(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        raise MarketDataError("Yahoo Finance 沒有回傳價格資料")
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame = frame.rename(columns=str.lower)
    index = pd.to_datetime(frame.index)
    if getattr(index, "tz", None) is not None:
        index = index.tz_localize(None)
    frame.index = index.normalize()
    return frame[~frame.index.duplicated(keep="last")].sort_index()


def _fetch_daily_history(ticker) -> pd.DataFrame:
    """Try progressively shorter Yahoo daily ranges when a long-range query is empty."""
    last_error = None
    for period in ("5y", "2y", "1y"):
        try:
            frame = ticker.history(period=period, interval="1d", auto_adjust=True,
                                   actions=False, timeout=8)
            frame = _frame_from_download(frame)
            frame = frame[["open", "high", "low", "close", "volume"]].dropna(subset=["close"])
            if len(frame) < 55:
                raise MarketDataError(f"Yahoo {period} 日線不足 55 個交易日")
            if period != "5y":
                log.warning("0050 Yahoo 5y 日線不可用，已改用 %s 日線", period)
            return frame
        except Exception as exc:
            last_error = exc
            log.warning("0050 Yahoo %s 日線不可用: %s", period, exc)
    raise MarketDataError("0050 歷史日線暫時無法取得") from last_error


def _cached_daily_history(ticker, asof: dt.datetime) -> pd.DataFrame:
    """Limit repeated long-range daily requests during the five-minute monitor."""
    global _daily_cache_frame, _daily_cache_time, _daily_cache_session
    session = (asof.date(), asof.time() >= MARKET_CLOSE)
    cache_seconds = 60 if session[1] else DAILY_CACHE_SECONDS
    with _daily_cache_lock:
        now = time.monotonic()
        if (_daily_cache_frame is not None
                and _daily_cache_session == session
                and now - _daily_cache_time < cache_seconds):
            return _daily_cache_frame.copy()
        frame = _fetch_daily_history(ticker)
        _daily_cache_frame = frame.copy()
        _daily_cache_time = time.monotonic()
        _daily_cache_session = session
        return frame


def download_history() -> pd.DataFrame:
    """Fetch daily history; auto_adjust keeps split/dividend basis consistent."""
    import yfinance as yf
    return _fetch_daily_history(yf.Ticker("0050.TW"))


def completed_bars(frame: pd.DataFrame, now: dt.datetime | None = None) -> pd.DataFrame:
    """Return only candles before today and reject stale history."""
    now = now or dt.datetime.now(TZ)
    today = now.astimezone(TZ).date()
    bars = frame.loc[[index.date() < today for index in frame.index]].copy()
    if bars.empty or (today - bars.index[-1].date()).days > FRESH_DAILY_DAYS:
        raise MarketDataError("最新完整交易日日線過舊；已停止訊號")
    return bars


def fetch_market_snapshot() -> dict:
    """Combine Google's quote with completed, adjusted Yahoo daily candles."""
    import yfinance as yf

    now = dt.datetime.now(TZ)
    try:
        quote = fetch_quote(now)
    except Exception as exc:
        raise MarketDataError("Google Finance 0050 報價暫時無法取得") from exc
    daily = _cached_daily_history(yf.Ticker("0050.TW"), now)
    return _build_market_snapshot(quote, daily, dt.datetime.now(TZ))


def _build_market_snapshot(quote: dict, daily: pd.DataFrame, now: dt.datetime) -> dict:
    completed = completed_bars(daily, now)
    quote_time = quote["quote_time"]
    age = (now - quote_time).total_seconds() / 60
    quote_fresh = quote_time.date() == now.date() and -1 <= age <= QUOTE_MAX_AGE_MINUTES
    # Compare the two feeds' prior-close references. A disagreement can mean
    # a split, an ex-dividend adjustment, or a missing Yahoo session.
    basis_matches = math.isclose(
        quote["previous_close"], float(completed.close.iloc[-1]), rel_tol=0, abs_tol=0.011,
    )
    today = pd.Timestamp(now.date())
    close_complete = (
        now.time() >= MARKET_CLOSE
        and quote_time.date() == now.date()
        and quote_time.time() >= MARKET_CLOSE
        and quote_time <= now + dt.timedelta(minutes=1)
        and today in daily.index
        and math.isclose(quote["price"], float(daily.at[today, "close"]), rel_tol=0, abs_tol=0.011)
    )
    return {
        **quote, "bars": completed, "quote_fresh": quote_fresh, "basis_matches": basis_matches,
        "close_complete": close_complete, "source": "Google Finance 0050:TPE｜日 K：Yahoo Finance",
        "asof": now,
    }


def _levels(bars: pd.DataFrame) -> dict:
    if len(bars) < 55:
        raise MarketDataError("Turtle 訊號至少需要 55 個完整交易日")
    previous_close = bars.close.shift(1)
    true_range = pd.concat([bars.high - bars.low,
                            (bars.high - previous_close).abs(),
                            (bars.low - previous_close).abs()], axis=1).max(axis=1)
    atr = true_range.rolling(20, min_periods=20).mean().iloc[-1]
    if pd.isna(atr) or float(atr) <= 0:
        raise MarketDataError("ATR(20) 暫時無法計算")
    return {"s1_entry": float(bars.high.tail(20).max()),
            "s1_exit": float(bars.low.tail(10).min()),
            "s2_entry": float(bars.high.tail(55).max()),
            "s2_exit": float(bars.low.tail(20).min()),
            "atr": float(atr)}


def evaluate_signal(price: float, bars: pd.DataFrame) -> dict:
    """Stateless live market conditions against prior completed daily levels."""
    level = _levels(bars)
    if price > level["s2_entry"]:
        return {"type": "S2", "system": "S2", "price": price, "level": level["s2_entry"],
                "reason": f"即時價突破前 55 個完整交易日最高價 {level['s2_entry']:.2f}"}
    if price > level["s1_entry"]:
        return {"type": "S1", "system": "S1", "price": price, "level": level["s1_entry"],
                "reason": f"即時價突破前 20 個完整交易日最高價 {level['s1_entry']:.2f}"}
    if price < level["s2_exit"]:
        return {"type": "S2_EXIT_REFERENCE", "system": "S2", "price": price,
                "level": level["s2_exit"],
                "reason": f"市場價低於 S2 前 20 個完整交易日最低價 {level['s2_exit']:.2f}（策略出場參考，非持倉指示）"}
    if price < level["s1_exit"]:
        return {"type": "S1_EXIT_REFERENCE", "system": "S1", "price": price,
                "level": level["s1_exit"],
                "reason": f"市場價低於 S1 前 10 個完整交易日最低價 {level['s1_exit']:.2f}（策略出場參考，非持倉指示）"}
    return {"type": "NONE", "system": None, "price": price, "level": None,
            "reason": "尚未突破 S1/S2 進場位"}


def dedupe_condition(state: dict, signal: dict, quote_date: dt.date) -> dict | None:
    """Return one alert on a new condition, deduped by signal and Taiwan date."""
    kind = signal["type"]
    active = set(state.get("active_conditions", []))
    if kind == "NONE":
        active.clear()
        state["active_conditions"] = []
        return None
    if kind in ("STALE",):
        return None
    alerted = set(state.get("alert_keys", []))
    daily_key = f"{quote_date.isoformat()}:{kind}"
    if kind in active or daily_key in alerted:
        return None
    active.add(kind)
    alerted.add(daily_key)
    state["active_conditions"] = sorted(active)
    state["alert_keys"] = sorted(alerted)[-500:]
    return {**signal, "time": quote_date.isoformat(),
            "event": "ENTRY" if kind in ("S1", "S2") else "EXIT_REFERENCE"}


@lru_cache(maxsize=8)
def _tw_holidays(year: int) -> frozenset[dt.date] | None:
    try:
        import holidays
        return frozenset(holidays.financial_holidays("XTAI", years=[year]).keys())
    except Exception:
        log.warning("TWSE holiday calendar unavailable; install holidays>=0.103,<0.108; suppressing scheduled reports")
        return None


def is_taiwan_trading_day(day: dt.date) -> bool:
    if day.weekday() >= 5:
        return False
    calendar = _tw_holidays(day.year)
    if calendar is not None:
        return day not in calendar
    # Without a current Taiwan holiday calendar, fail closed: weekday-only
    # guessing can send routine reports on Lunar New Year or exchange closures.
    return False


def due_report_slot(now: dt.datetime, sent: set[str]) -> tuple[int, int] | None:
    """Allow a short window so task-loop startup jitter cannot miss a report."""
    minute_of_day = now.hour * 60 + now.minute
    for hour, minute in sorted(REPORT_SLOTS):
        key = f"{now.date().isoformat()}:{hour:02}:{minute:02}"
        if 0 <= minute_of_day - (hour * 60 + minute) < 5 and key not in sent:
            return hour, minute
    return None


def chart_bytes(bars: pd.DataFrame, levels: dict | None = None,
                signals: list[dict] | None = None,
                result: dict | None = None,
                live_snapshot: dict | None = None) -> io.BytesIO:
    fig, ax = plt.subplots(figsize=(11, 5))
    if result:
        result["curve"][["S1", "S2", "buy_hold", "monthly_dca"]].plot(ax=ax)
        ax.set_ylabel("NAV (TWD)")
        ax.set_title("0050.TW NAV — S1 / S2 / Buy & Hold / Monthly DCA")
    else:
        recent = bars.tail(60)
        for index, (_, row) in enumerate(recent.iterrows()):
            color = "#E53935" if float(row.close) >= float(row.open) else "#2E9D52"
            ax.vlines(index, float(row.low), float(row.high), color=color, linewidth=.8)
            bottom = min(float(row.open), float(row.close))
            height = max(abs(float(row.close) - float(row.open)), .002)
            ax.add_patch(Rectangle((index - .28, bottom), .56, height,
                                   facecolor=color, edgecolor=color, linewidth=.7))
        step = max(1, len(recent) // 8)
        ticks = list(range(0, len(recent), step))
        ax.set_xticks(ticks, [recent.index[index].strftime("%m-%d") for index in ticks], rotation=30)
        if levels:
            for key, label, color in (("s1_entry", "S1 entry 20d", "#d62728"),
                                      ("s1_exit", "S1 exit 10d", "#2ca02c"),
                                      ("s2_entry", "S2 entry 55d", "#9467bd"),
                                      ("s2_exit", "S2 exit 20d", "#17becf")):
                ax.axhline(levels[key], linestyle="--", linewidth=1, color=color, label=label)
        for signal in signals or []:
            stamp = pd.Timestamp(signal["time"]).tz_localize(None).normalize()
            if stamp in recent.index:
                position = recent.index.get_loc(stamp)
                ax.scatter(position, float(signal["price"]), marker="v" if signal["event"] != "ENTRY" else "^",
                           color="#d62728" if signal["event"] == "ENTRY" else "#2ca02c", zorder=4)
        if live_snapshot:
            quote_x = len(recent)
            quote_price = float(live_snapshot["price"])
            is_fresh = bool(live_snapshot["quote_fresh"])
            quote_label = "Latest quote" if is_fresh else "Delayed quote (signals paused)"
            quote_time = live_snapshot["quote_time"].astimezone(TZ).strftime("%Y-%m-%d %H:%M")
            quote_color = "#1565C0" if is_fresh else "#757575"
            ax.plot([max(0, quote_x - 4), quote_x], [quote_price, quote_price],
                    linestyle=":" if is_fresh else "--", color=quote_color,
                    linewidth=1.4, label=f"{quote_label}: {quote_price:.2f}")
            ax.scatter(quote_x, quote_price, marker="D", color=quote_color, zorder=5)
            ax.set_xlim(-1, quote_x + 1)
            ticks.append(quote_x)
            labels = [recent.index[index].strftime("%m-%d") for index in ticks[:-1]]
            labels.append(quote_time)
            ax.set_xticks(ticks, labels, rotation=30)
            ax.text(.01, .99, f"{quote_label} · {quote_time} Taipei time",
                    transform=ax.transAxes, va="top", fontsize=8, color=quote_color)
        ax.set_ylabel("Adjusted TWD")
        title = "0050.TW adjusted K-line — 60 completed sessions"
        ax.set_title(title + " + latest quote" if live_snapshot else title)
    ax.grid(alpha=.25)
    ax.legend(loc="best", fontsize=8)
    fig.tight_layout()
    output = io.BytesIO()
    fig.savefig(output, format="png", dpi=140)
    plt.close(fig)
    output.seek(0)
    return output


def _cost(value: float, *, selling: bool) -> float:
    return value * (FEE_RATE + SLIPPAGE_RATE + (TAX_RATE if selling else 0))


def _strategy_backtest(bars: pd.DataFrame, system: str, initial_cash: float,
                       contribution: float) -> tuple[pd.Series, dict]:
    """Signals at close t fill at open t+1; all indicators use data known by t."""
    prev_close = bars.close.shift(1)
    tr = pd.concat([bars.high - bars.low, (bars.high - prev_close).abs(),
                    (bars.low - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.rolling(20, min_periods=20).mean().shift(1)
    high20, high55 = bars.high.shift(1).rolling(20).max(), bars.high.shift(1).rolling(55).max()
    low10, low20 = bars.low.shift(1).rolling(10).min(), bars.low.shift(1).rolling(20).min()
    cash, units, entry_px, entry_cost = float(initial_cash), 0.0, None, 0.0
    pending = None
    costs = 0.0
    trades = 0
    closed_returns = []
    nav = []
    external_flows = []
    last_month = None
    total_funding = float(initial_cash)
    for i, (day, row) in enumerate(bars.iterrows()):
        op, hi, lo, close = map(float, (row.open, row.high, row.low, row.close))
        month = (day.year, day.month)
        if i == 0 and system in ("buy_hold", "monthly_dca"):
            # Both comparators start with the same lump sum; monthly DCA buys
            # each monthly deposit on its fifth trading session.
            value = cash
            cost = _cost(value, selling=False)
            units, cash = (value - cost) / op, 0.0
            basis = value
            costs += cost
            trades += 1
        flow = 0.0
        if month != last_month:
            last_month = month
            if i > 0:
                cash += contribution
                flow = contribution
                total_funding += contribution
                if system in ("buy_hold", "S1", "S2") and system == "buy_hold":
                    value = cash
                    cost = _cost(value, selling=False)
                    units += (value - cost) / op
                    cash = 0.0
                    basis += value
                    costs += cost
                    trades += 1
        if system == "monthly_dca" and i > 0 and month == last_month:
            # Monthly DCA executes the deposit on the fifth trading session.
            sessions_this_month = sum((d.year, d.month) == month for d in bars.index[:i + 1])
            if sessions_this_month == 5 and cash > 0:
                value = cash
                cost = _cost(value, selling=False)
                units += (value - cost) / op
                cash = 0.0
                basis += value
                costs += cost
                trades += 1
        if system in ("S1", "S2"):
            # A prior close signal is filled at today's open. If a stop gaps
            # through, use the worse opening price, never the unavailable stop.
            if pending == "ENTRY" and units == 0 and not pd.isna(atr.iloc[i]) and cash > 0:
                value = cash
                cost = _cost(value, selling=False)
                units, cash = (value - cost) / op, 0.0
                entry_px, entry_cost = op, cost
                basis = value
                costs += cost
                trades += 1
            elif pending in ("EXIT", "STOP") and units > 0:
                fill = op if pending == "EXIT" else min(op, stop)
                gross = units * fill
                cost = _cost(gross, selling=True)
                net = gross - cost
                closed_returns.append((net - basis) / max(basis, 1))
                cash, units, entry_px, entry_cost = cash + net, 0.0, None, 0.0
                basis = 0.0
                costs += cost
                trades += 1
            pending = None
            if units > 0:
                # ATR used at entry is the latest known ATR at signal close;
                # captured in pending metadata below.
                stop = float(entry_px) - 2 * float(entry_atr)
                if lo <= stop:
                    pending = "STOP"
                elif not pd.isna(low10.iloc[i]) and system == "S1" and close < float(low10.iloc[i]):
                    pending = "EXIT"
                elif not pd.isna(low20.iloc[i]) and system == "S2" and close < float(low20.iloc[i]):
                    pending = "EXIT"
            else:
                if i + 1 < len(bars):
                    breakout = high55.iloc[i] if system == "S2" else high20.iloc[i]
                    if not pd.isna(breakout) and close > float(breakout):
                        pending = "ENTRY"
                        entry_atr = float(atr.iloc[i]) if not pd.isna(atr.iloc[i]) else 0.0
        nav.append(cash + units * close)
        external_flows.append(flow)
    curve = pd.Series(nav, index=bars.index, name=system)
    if units > 0 and basis > 0:
        value = units * float(bars.close.iloc[-1])
        liquidation_cost = _cost(value, selling=True)
        closed_returns.append((value - liquidation_cost - basis) / basis)
        costs += liquidation_cost
        trades += 1
        curve.iloc[-1] -= liquidation_cost
    won = sum(value > 0 for value in closed_returns)
    return curve, {"cost": costs, "trades": trades,
                   "win_rate_pct": won / len(closed_returns) * 100 if closed_returns else 0.0,
                   "external_flows": pd.Series(external_flows, index=bars.index)}


def backtest(bars: pd.DataFrame, initial_cash: float = 1_000_000,
             monthly_contribution: float = 10_000) -> dict:
    """Four systems, equal initial/monthly funding, fees/tax/slippage, no lookahead."""
    if len(bars) < 60:
        raise MarketDataError("回測至少需要 60 個完整交易日")
    curves, details = {}, {}
    for system in ("S1", "S2", "buy_hold", "monthly_dca"):
        curves[system], details[system] = _strategy_backtest(
            bars, system, initial_cash, monthly_contribution)
    curve = pd.concat(curves.values(), axis=1)
    years = max((bars.index[-1] - bars.index[0]).days / 365.25, 1 / 365.25)
    funding = initial_cash + monthly_contribution * (len({(d.year, d.month) for d in bars.index}) - 1)
    results = {"curve": curve, "assumptions": {"initial_cash": initial_cash,
               "monthly_contribution": monthly_contribution, "funding_per_system": funding,
               "entry_fill": "next session open after close signal", "fees": FEE_RATE,
               "sell_tax": TAX_RATE, "slippage": SLIPPAGE_RATE}}
    for system, series in curves.items():
        detail = details[system]
        flows = detail.pop("external_flows")
        tw_nav, tw_index, previous_nav = [], 1.0, None
        for i, value in enumerate(series):
            base = float(initial_cash) if previous_nav is None else previous_nav + float(flows.iloc[i])
            if base > 0:
                tw_index *= float(value) / base
            tw_nav.append(tw_index)
            previous_nav = float(value)
        tw_series = pd.Series(tw_nav, index=series.index)
        drawdown = tw_series / tw_series.cummax() - 1
        total_return = float(series.iloc[-1] / funding - 1)
        results[system] = {"final_nav": float(series.iloc[-1]), "total_return_pct": total_return * 100,
                           "cagr_pct": (float(tw_series.iloc[-1]) ** (1 / years) - 1) * 100,
                           "max_drawdown_pct": float(drawdown.min() * 100), **detail}
    return results


def make_report(snapshot: dict, signal: dict, *, stale_message: str | None = None) -> discord.Embed:
    change = snapshot["price"] - snapshot["previous_close"]
    pct = change / snapshot["previous_close"] * 100 if snapshot["previous_close"] else 0
    levels = _levels(snapshot["bars"])
    up = change >= 0
    embed = discord.Embed(title="元大台灣50 ETF｜0050.TW",
                          colour=0xE53935 if up else 0x2E9D52,
                          timestamp=snapshot["asof"])
    quote_age = snapshot["asof"] - snapshot["quote_time"]
    age_minutes = max(0, int(quote_age.total_seconds() // 60))
    quote_status = f"報價距查詢約 {age_minutes} 分鐘"
    if not snapshot["quote_fresh"]:
        quote_status += "（已逾時）"
    embed.add_field(name="目前價格 / 漲跌", value=f"**{snapshot['price']:,.2f}** 元 ({change:+.2f} / {pct:+.2f}%)\n{quote_status}", inline=False)
    embed.add_field(name=f"{snapshot['quote_time']:%m-%d} 開 / 高 / 低 / 量", value=f"{snapshot['open']:,.2f} / {snapshot['high']:,.2f} / {snapshot['low']:,.2f} / 約 {snapshot['volume']:,.0f}", inline=False)
    embed.add_field(name="Turtle levels（調整價）", value=(f"S1 進場 20H `{levels['s1_entry']:.2f}`｜出場 10L `{levels['s1_exit']:.2f}`\n"
                    f"S2 進場 55H `{levels['s2_entry']:.2f}`｜出場 20L `{levels['s2_exit']:.2f}`\nATR(20) `{levels['atr']:.3f}`"), inline=False)
    embed.add_field(name="範圍", value="僅提供市場條件，不追蹤使用者持倉。", inline=False)
    embed.add_field(name=f"訊號：{signal['type']}", value=signal["reason"], inline=False)
    if stale_message:
        embed.add_field(name="資料安全狀態", value=stale_message, inline=False)
    embed.set_footer(text=f"報價時間 {snapshot['quote_time'].astimezone(TZ):%Y-%m-%d %H:%M:%S}（台北）｜來源：{snapshot['source']}｜紅漲綠跌｜不會下單")
    return embed


class Turtle0050(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.state = self._load_state()
        self._commands_synced = False
        self.report_loop.start()

    def cog_unload(self):
        self.report_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        if not self._commands_synced:
            try:
                await self.bot.tree.sync()
                self._commands_synced = True
            except Exception:
                log.exception("0050 application command sync failed")

    @staticmethod
    def _load_state():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                return {}
            if state.pop("position", None) is not None:
                # Remove data written by the earlier prototype; live monitoring
                # must never persist a holding or entry price.
                tmp = STATE_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(STATE_FILE)
            return state
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)

    async def get_snapshot(self):
        return await asyncio.wait_for(asyncio.to_thread(fetch_market_snapshot), timeout=50)

    def _evaluate_live(self, snapshot: dict) -> dict:
        bars = snapshot["bars"]
        event = None
        if not snapshot["quote_fresh"]:
            signal = {"type": "STALE", "reason": "Google Finance 報價逾時，暫停訊號判斷"}
        elif not snapshot["basis_matches"]:
            signal = {"type": "PAUSED", "reason": "Google 報價與 Yahoo 日 K 的昨收基準不一致，暫停訊號判斷"}
        else:
            signal = evaluate_signal(snapshot["price"], bars)
            event = dedupe_condition(self.state, signal, snapshot["quote_time"].date())
        self._save()
        return {"signal": signal, "event": event}

    async def _report(self, target_send, *, signal=None, stale_message=None):
        try:
            snapshot = await self.get_snapshot()
            update = self._evaluate_live(snapshot)
            signal = signal or update["signal"]
            embed = make_report(snapshot, signal, stale_message=stale_message)
            await target_send(embed=embed)
            return snapshot
        except Exception as exc:
            log.exception("0050 report failed")
            await target_send(f"0050 報價/訊號失敗，已停止發送新訊號：{exc}")
            return None

    @commands.command(name="0050", aliases=["turtle"])
    async def quote(self, ctx):
        await self._report(ctx.send)

    @commands.command(name="chart", aliases=["turtle-chart"])
    async def chart(self, ctx):
        try:
            snapshot = await self.get_snapshot()
            basis_matches = snapshot["quote_fresh"] and snapshot["basis_matches"]
            image = await asyncio.to_thread(chart_bytes, snapshot["bars"], _levels(snapshot["bars"]),
                                            self.state.get("recent_events", []),
                                            live_snapshot=snapshot if basis_matches else None)
            quote_time = snapshot["quote_time"].strftime("%Y-%m-%d %H:%M:%S")
            caption = f"Google Finance 報價 {snapshot['price']:.2f} 元（台北時間 {quote_time}）｜日 K：Yahoo Finance"
            if not snapshot["quote_fresh"]:
                caption += "\n報價已延遲，圖表僅顯示已完成的日 K。"
            elif not basis_matches:
                caption += "\n昨收基準不一致，圖表僅顯示已完成的日 K。"
            await ctx.send(caption,
                           file=discord.File(image, filename="0050-chart.png"))
        except Exception as exc:
            log.exception("0050 chart failed")
            await ctx.send(f"0050 圖表暫時無法產生：{exc}")

    @commands.command(name="turtle-backtest")
    async def backtest_command(self, ctx):
        try:
            bars = await asyncio.wait_for(asyncio.to_thread(download_history), timeout=45)
            bars = completed_bars(bars)
            result = await asyncio.to_thread(backtest, bars)
            labels = {"S1": "S1 (20/10)", "S2": "S2 (55/20)",
                      "buy_hold": "買進持有", "monthly_dca": "每月定額"}
            desc = "\n".join(f"**{labels[key]}**：總報酬 {v['total_return_pct']:.1f}%｜CAGR {v['cagr_pct']:.1f}%｜MDD {v['max_drawdown_pct']:.1f}%｜勝率 {v['win_rate_pct']:.1f}%｜交易 {v['trades']} 次｜成本 {v['cost']:,.0f}｜NAV {v['final_nav']:,.0f} 元"
                              for key, v in ((k, result[k]) for k in labels))
            a = result["assumptions"]
            desc += (f"\n同資金：每策略初始 {a['initial_cash']:,.0f} 元，每月新增 {a['monthly_contribution']:,.0f} 元；"
                     "買進持有於每月首個交易日投資新增款，DCA 於第 5 個交易日投資；"
                     f"突破收盤確認後次日開盤成交、入場 ATR(20) 的 2 倍作回測停損；手續費 {FEE_RATE:.3%}/邊、賣出 ETF 稅 {TAX_RATE:.2%}、滑價 {SLIPPAGE_RATE:.2%}/邊，期末以淨清算 NAV 比較。"
                     "Yahoo 自動調整價已處理分割/現金配息。")
            embed = discord.Embed(title="0050 Turtle 歷史回測", description=desc)
            img = await asyncio.to_thread(chart_bytes, bars, result=result)
            await ctx.send(embed=embed, file=discord.File(img, filename="0050-backtest.png"))
        except Exception as exc:
            log.exception("0050 backtest failed")
            await ctx.send(f"0050 回測暫時無法完成：{exc}")

    @commands.command(name="turtle-pause")
    @commands.has_guild_permissions(manage_guild=True)
    async def pause_prefix(self, ctx):
        self.state["paused"] = True
        self._save()
        await ctx.send("0050 Turtle 即時監控與報告已暫停。")

    @discord.app_commands.command(name="pause", description="暫停 0050 Turtle 自動監控")
    @discord.app_commands.checks.has_permissions(manage_guild=True)
    async def pause_slash(self, interaction: discord.Interaction):
        self.state["paused"] = True
        self._save()
        await interaction.response.send_message("0050 Turtle 即時監控與報告已暫停。")

    @commands.command(name="turtle-resume")
    @commands.has_guild_permissions(manage_guild=True)
    async def resume_prefix(self, ctx):
        self.state["paused"] = False
        self._save()
        await ctx.send("0050 Turtle 即時監控與報告已恢復。")

    @discord.app_commands.command(name="resume", description="恢復 0050 Turtle 自動監控")
    @discord.app_commands.checks.has_permissions(manage_guild=True)
    async def resume_slash(self, interaction: discord.Interaction):
        self.state["paused"] = False
        self._save()
        await interaction.response.send_message("0050 Turtle 即時監控與報告已恢復。")

    @tasks.loop(minutes=1)
    async def report_loop(self):
        now = dt.datetime.now(TZ)
        if self.state.get("paused") or not is_taiwan_trading_day(now.date()):
            return
        in_session = dt.time(9, 0) <= now.time() <= dt.time(13, 30)
        should_monitor = in_session and now.minute % 5 == 0
        sent = set(self.state.get("report_slots", []))
        due_slot = due_report_slot(now, sent)
        close_key = f"{now.date().isoformat()}:13:35"
        close_sent = close_key in sent
        retry_close = (not close_sent and now.time() >= dt.time(13, 35)
                       and now.time() <= dt.time(15, 0))
        if not should_monitor and due_slot is None and not retry_close:
            return
        try:
            snapshot = await self.get_snapshot()
            update = self._evaluate_live(snapshot) if in_session else {"signal": {"type": "NONE", "reason": "非盤中"}, "event": None}
            due_key = (f"{now.date().isoformat()}:{due_slot[0]:02}:{due_slot[1]:02}"
                       if due_slot is not None else None)
            is_due_report = due_key is not None
            if update["event"] and not is_due_report:
                event = update["event"]
                send = await self._report_target()
                if send:
                    embed = make_report(snapshot, event)
                    await send(embed=embed)
                    recent = self.state.get("recent_events", [])
                    recent.append({**event, "time": snapshot["quote_time"].isoformat()})
                    self.state["recent_events"] = recent[-30:]
                    self._save()
            if due_slot is not None:
                if due_slot == (13, 35) and not snapshot["close_complete"]:
                    log.info("0050 close report waiting for complete close data")
                    return
                send = await self._report_target()
                if send:
                    signal = update["signal"]
                    sent.add(due_key)
                    self.state["report_slots"] = sorted(sent)[-100:]
                    self._save()
                    await send(embed=make_report(snapshot, signal))
            if retry_close and snapshot["close_complete"]:
                key = f"{now.date().isoformat()}:13:35"
                if key not in set(self.state.get("report_slots", [])):
                    send = await self._report_target()
                    if send:
                        self.state["report_slots"] = sorted(set(self.state.get("report_slots", [])) | {key})[-100:]
                        self._save()
                        await send(embed=make_report(snapshot, update["signal"]))
        except Exception:
            log.exception("0050 monitor/report cycle failed; no signal sent")

    async def _report_target(self):
        guild_id = int(os.getenv("TURTLE_0050_GUILD_ID", DEFAULT_GUILD))
        channel_id = int(os.getenv("TURTLE_0050_CHANNEL_ID", DEFAULT_CHANNEL))
        thread_id = int(os.getenv("TURTLE_0050_THREAD_ID", DEFAULT_THREAD))
        guild = self.bot.get_guild(guild_id)
        target = self.bot.get_channel(thread_id)
        if target is None and guild:
            target = guild.get_thread(thread_id) or guild.get_channel(thread_id)
        target = target or self.bot.get_channel(channel_id)
        if target is None and guild:
            target = guild.get_channel(channel_id)
        if target is None:
            log.warning("0050 target unavailable guild=%s channel=%s thread=%s", guild_id, channel_id, thread_id)
            return None
        return target.send

    @report_loop.before_loop
    async def before_report_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Turtle0050(bot))
