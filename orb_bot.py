"""
ORB Intraday Bot — Opening Range Breakout (long-only)

Strategy:
  - From 9:30-9:45 AM ET, record the HIGH and LOW of each symbol
    (the "opening range").
  - From 9:45 to 11:30 AM ET, watch for breakouts ABOVE the opening
    range high. Buy on the breakout.
  - Bracket order:
      Stop loss   = opening range LOW
      Take profit = entry + (2.0 x range height)
  - Force flat at 3:55 PM ET. Never holds overnight.
  - Max 3 trades per day (one per symbol).

Watchlist: SPY, QQQ, IWM — three most liquid U.S. index ETFs.

Verified backtest (2024-05 to 2026-05, 1,462 trades):
  - Total return:  +10.99%
  - Win rate:      44.32%
  - Sharpe ratio:  1.29
  - Max drawdown:  -2.54%
  - Profit factor: 1.18

Note: past backtest performance does NOT guarantee future results.
This bot is for paper trading and educational use. Do not deploy
real capital without your own due diligence.

Source / docs / verdict: https://idexa.one
"""

import os
import time
from datetime import datetime

import schedule
import pytz

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest,
    TakeProfitRequest,
    StopLossRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest
from alpaca.data.timeframe import TimeFrame

# ============================================================
# Configuration
# ============================================================
ET = pytz.timezone("US/Eastern")

API_KEY = os.environ.get("ALPACA_API_KEY")
SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY")
if not API_KEY or not SECRET_KEY:
    raise ValueError(
        "Missing ALPACA_API_KEY or ALPACA_SECRET_KEY. "
        "Set these as environment variables before running."
    )

# Three most liquid U.S. index ETFs
WATCHLIST = ["SPY", "QQQ", "IWM"]

# === Strategy parameters ===
RANGE_MINUTES         = 15        # 9:30-9:45 ET defines the opening range
TRADE_END_HOUR        = 11        # stop entering new trades at 11:30 ET
TRADE_END_MIN         = 30
FORCE_FLAT_HOUR       = 15        # 3:55 PM ET — close any open positions
FORCE_FLAT_MIN        = 55
TAKE_PROFIT_MULT      = 2.0       # target = 2.0x range height
AMOUNT_PER_TRADE      = 19759.0   # fixed budget per trade
MAX_TRADES_PER_DAY    = 3         # one per symbol max

# Range timing
RANGE_START_HOUR = 9
RANGE_START_MIN  = 30
RANGE_END_HOUR   = 9
RANGE_END_MIN    = 30 + RANGE_MINUTES

# ============================================================
# State
# ============================================================
trades_today = 0
last_trade_date = None

opening_ranges = {}
ranges_computed_for_date = None

traded_today = set()

trade_client = TradingClient(API_KEY, SECRET_KEY, paper=True)
data_client = StockHistoricalDataClient(API_KEY, SECRET_KEY)


# ============================================================
# Time helpers
# ============================================================
def now_et():
    return datetime.now(ET)


def is_market_hours(dt=None):
    dt = dt or now_et()
    if dt.weekday() >= 5:
        return False
    minutes = dt.hour * 60 + dt.minute
    return 9 * 60 + 30 <= minutes <= 16 * 60


def is_in_range_window(dt=None):
    dt = dt or now_et()
    minutes = dt.hour * 60 + dt.minute
    return 9 * 60 + 30 <= minutes < 9 * 60 + 30 + RANGE_MINUTES


def is_after_range(dt=None):
    dt = dt or now_et()
    minutes = dt.hour * 60 + dt.minute
    return minutes >= 9 * 60 + 30 + RANGE_MINUTES


def is_in_trade_window(dt=None):
    dt = dt or now_et()
    if not is_after_range(dt):
        return False
    minutes = dt.hour * 60 + dt.minute
    cutoff = TRADE_END_HOUR * 60 + TRADE_END_MIN
    return minutes < cutoff


def is_force_flat_time(dt=None):
    dt = dt or now_et()
    if dt.weekday() >= 5:
        return False
    minutes = dt.hour * 60 + dt.minute
    flat_time = FORCE_FLAT_HOUR * 60 + FORCE_FLAT_MIN
    return minutes >= flat_time


def reset_daily_state():
    global trades_today, last_trade_date, opening_ranges
    global ranges_computed_for_date, traded_today
    today = now_et().date()
    if last_trade_date != today:
        trades_today = 0
        last_trade_date = today
        opening_ranges = {}
        ranges_computed_for_date = None
        traded_today = set()
        print("\n🔄 New trading day — state reset")


# ============================================================
# Opening range computation
# ============================================================
def compute_opening_ranges():
    """Pull 1-min bars from 9:30-9:45 ET, record high/low per symbol."""
    global opening_ranges, ranges_computed_for_date

    today = now_et().date()
    if ranges_computed_for_date == today:
        return

    print(f"\n📐 Computing opening ranges for {today.isoformat()}...")

    range_start = ET.localize(datetime(today.year, today.month, today.day,
                                       RANGE_START_HOUR, RANGE_START_MIN))
    range_end = ET.localize(datetime(today.year, today.month, today.day,
                                     RANGE_END_HOUR, RANGE_END_MIN))

    for symbol in WATCHLIST:
        try:
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Minute,
                start=range_start,
                end=range_end,
            )
            bars = data_client.get_stock_bars(req)
            df = bars.df
            if df.empty:
                print(f"  ⚠️ {symbol}: no bars in opening range")
                continue
            if df.index.nlevels > 1:
                df = df.xs(symbol, level=0)
            high = float(df["high"].max())
            low = float(df["low"].min())
            opening_ranges[symbol] = {
                "high": round(high, 2),
                "low": round(low, 2),
                "range": round(high - low, 2),
            }
            print(f"  📊 {symbol}: high=${high:.2f}  low=${low:.2f}  "
                  f"range=${high - low:.2f} ({(high - low) / low * 100:.2f}%)")
        except Exception as e:
            print(f"  ❌ {symbol}: error computing range — {e}")

    ranges_computed_for_date = today
    print(f"✅ Opening ranges computed for {len(opening_ranges)}/{len(WATCHLIST)} symbols\n")


# ============================================================
# Account / position helpers
# ============================================================
def get_account_snapshot():
    try:
        account = trade_client.get_account()
        positions = trade_client.get_all_positions()
        return (
            float(account.buying_power),
            float(account.cash),
            float(account.equity),
            len(positions),
        )
    except Exception as e:
        print(f"  ⚠️ Account snapshot error: {e}")
        return (0.0, 0.0, 0.0, 0)


def already_have_position(symbol):
    try:
        positions = trade_client.get_all_positions()
        return any(p.symbol == symbol for p in positions)
    except Exception:
        return False


def get_current_price(symbol):
    try:
        quote = data_client.get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=symbol)
        )
        return float(quote[symbol].ask_price)
    except Exception as e:
        print(f"  ⚠️ Quote error for {symbol}: {e}")
        return None


def print_positions():
    try:
        positions = trade_client.get_all_positions()
        bp, cash, equity, _ = get_account_snapshot()
        print(f"\n💼 Account: equity=${equity:,.2f} | cash=${cash:,.2f} | BP=${bp:,.2f}")
        if not positions:
            print("📭 No open positions")
            return
        print(f"\n📊 Open Positions ({len(positions)}):")
        total_pnl = 0.0
        for p in positions:
            pnl = float(p.unrealized_pl)
            pnl_pct = float(p.unrealized_plpc) * 100
            total_pnl += pnl
            emoji = "🟢" if pnl > 0 else "🔴"
            print(f"  {emoji} {p.symbol}: ${float(p.current_price):.2f} x {float(p.qty):.0f} "
                  f"| P&L: ${pnl:.2f} ({pnl_pct:.2f}%)")
        print(f"  💰 Total P&L: ${total_pnl:.2f}")
    except Exception as e:
        print(f"  Error fetching positions: {e}")


# ============================================================
# Force flat at 3:55 PM
# ============================================================
def force_flat():
    if not is_force_flat_time():
        return
    try:
        positions = trade_client.get_all_positions()
        if not positions:
            return
        for p in positions:
            if p.symbol not in traded_today:
                continue
            try:
                print(f"  🚪 Force-flat closing {p.symbol} ({p.qty} shares) — EOD")
                trade_client.close_position(p.symbol)
            except Exception as e:
                print(f"  ❌ Could not close {p.symbol}: {e}")
    except Exception as e:
        print(f"  ⚠️ Force flat error: {e}")


# ============================================================
# Main scan
# ============================================================
def run_screener():
    global trades_today

    reset_daily_state()
    now = now_et()

    print(f"\n{'='*50}")
    print(f"🤖 ORB Bot running at {now.strftime('%H:%M:%S ET')}")
    print(f"Trades today: {trades_today}/{MAX_TRADES_PER_DAY}")
    print('='*50)

    if not is_market_hours():
        print("🕒 Outside market hours")
        return

    if is_force_flat_time():
        force_flat()
        print_positions()
        return

    if is_in_range_window():
        print(f"⏳ Inside opening range window ({RANGE_MINUTES} min) — waiting")
        return

    if is_after_range() and ranges_computed_for_date != now.date():
        compute_opening_ranges()

    if not is_in_trade_window():
        if now.hour >= TRADE_END_HOUR:
            print(f"🕒 Past trade cutoff ({TRADE_END_HOUR}:{TRADE_END_MIN:02d} ET) "
                  f"— monitoring only")
        print_positions()
        return

    if trades_today >= MAX_TRADES_PER_DAY:
        print("⚠️ Max trades reached today")
        print_positions()
        return

    if not opening_ranges:
        print("⚠️ No opening ranges available — skipping")
        return

    print("\n🔍 Scanning for breakouts...\n")

    for symbol in WATCHLIST:
        if trades_today >= MAX_TRADES_PER_DAY:
            break
        if symbol in traded_today:
            continue
        if symbol not in opening_ranges:
            continue
        if already_have_position(symbol):
            print(f"Checking {symbol}: ⏭️ already in position")
            continue

        rng = opening_ranges[symbol]
        rng_high = rng["high"]
        rng_low = rng["low"]
        rng_size = rng["range"]

        price = get_current_price(symbol)
        if price is None:
            continue

        print(f"Checking {symbol}: price=${price:.2f} | "
              f"range ${rng_low:.2f}-${rng_high:.2f}")

        if price <= rng_high:
            if price < rng_low:
                print(f"  ⏭️ Breakdown ${price:.2f} < ${rng_low:.2f} — skipping (long-only)")
            else:
                print(f"  ⏸️ Inside range — no signal")
            continue

        print(f"  📈 BREAKOUT — price ${price:.2f} > range high ${rng_high:.2f}")

        bp, _, _, _ = get_account_snapshot()
        if bp < AMOUNT_PER_TRADE:
            print(f"  ⏭️ Insufficient buying power "
                  f"(${bp:,.2f} < ${AMOUNT_PER_TRADE:,.2f})")
            continue

        qty = int(AMOUNT_PER_TRADE / price)
        if qty < 1:
            print(f"  ⏭️ Price ${price:.2f} too high for ${AMOUNT_PER_TRADE:,.0f}")
            continue
        actual_notional = round(qty * price, 2)

        stop_price = rng_low
        take_profit_price = round(price + (TAKE_PROFIT_MULT * rng_size), 2)
        stop_pct = round((price - stop_price) / price * 100, 2)
        tp_pct   = round((take_profit_price - price) / price * 100, 2)

        print(f"  💰 Entry: ${price:.2f}  Qty: {qty}  Notional: ${actual_notional:,.2f}")
        print(f"  🛑 Stop: ${stop_price:.2f} ({stop_pct:+.2f}%)")
        print(f"  🎯 Target: ${take_profit_price:.2f} ({tp_pct:+.2f}%)")
        print(f"  ✅ ALL CHECKS PASSED — placing LONG order")

        try:
            order = trade_client.submit_order(
                MarketOrderRequest(
                    symbol=symbol,
                    qty=qty,
                    side=OrderSide.BUY,
                    time_in_force=TimeInForce.Day,
                    take_profit=TakeProfitRequest(limit_price=take_profit_price),
                    stop_loss=StopLossRequest(stop_price=stop_price),
                )
            )
            trades_today += 1
            traded_today.add(symbol)
            print(f"  🚀 Order placed! ({trades_today}/{MAX_TRADES_PER_DAY} today)")
            print(f"  📌 Order ID: {order.id}")
        except Exception as e:
            print(f"  ❌ Order error for {symbol}: {e}")

    print()
    print_positions()


# ============================================================
# Schedule
# ============================================================
schedule.every(2).minutes.do(run_screener)
schedule.every(60).minutes.do(print_positions)


# ============================================================
# Startup
# ============================================================
print("🤖 ORB Intraday Bot running!")
print(f"🕐 Current ET time: {now_et().strftime('%Y-%m-%d %H:%M:%S')}")
print(f"📋 Watchlist: {WATCHLIST}")
print(f"⏱️  Range: {RANGE_MINUTES} min (9:30-9:{30 + RANGE_MINUTES} ET)")
print(f"🎯 Trade window: 9:{30 + RANGE_MINUTES}-{TRADE_END_HOUR}:{TRADE_END_MIN:02d} ET")
print(f"🚪 Force flat: {FORCE_FLAT_HOUR}:{FORCE_FLAT_MIN} ET (no overnight)")
print(f"💰 Sizing: fixed ${AMOUNT_PER_TRADE:,.2f} per trade (whole shares)")
print(f"🛑 Stop: opening range low")
print(f"🎯 Target: {TAKE_PROFIT_MULT}x range height")
print(f"📊 Long-only (shorts disabled after backtest review)")
print("(Keep this window open!)\n")

print_positions()

while True:
    schedule.run_pending()
    time.sleep(30)
