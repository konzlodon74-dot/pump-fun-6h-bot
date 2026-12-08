#!/usr/bin/env python3
"""Pump.fun 6H paper bot: early-momentum sniper with tranched exits.

Strategy, in brief: watch every fresh bonding curve as it trades, and buy
only the coins that prove themselves in their first minutes - rising price
on a clear majority of buy volume from several distinct buyers. Size is
small and capped by the harness reserve cap, so one bad coin cannot hurt
much. Winners are sold in tranches as they run (half at +40%, half of the
rest at +160%, the remainder at +300% or on a trailing stop), losers are cut
hard at -15%, and anything that stops moving is exited after a time limit so
the slot frees up for the next launch. At least twenty distinct mints are
traded so the round-trip minimum is cleared many times over.

Everything is deterministic: decisions use only slot numbers, reserve
ratios and trade flow seen in the batches, in first-seen order. No clock,
no environment, no unseeded randomness.

Wire protocol: agent-fun/replay/v2, spoken through the vendored SDK shim
(vendor/makefun_bot.py). The bot reads hello / batch / done lines on stdin
and writes exactly one reply per batch on stdout.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing (lamports) -------------------------------------------------------
TARGET_BUY = 100_000_000        # 0.10 SOL per fresh entry, when the cap allows
MIN_BUY = 10_000_000           # 0.01 SOL: the guardrail's minimum round trip
MIN_CAP_BUY = 10_000_000       # only enter when the reserve cap allows this much

# --- entry gates -------------------------------------------------------------
YOUNG_MIN_SLOTS = 20           # ignore a coin until it has a few slots of tape
YOUNG_MAX_SLOTS = 18_000       # stop chasing coins older than ~2 hours
STRICT_TRADES = 8
STRICT_BUYERS = 4
STRICT_BUY_SHARE = 0.55         # buy volume / total volume
STRICT_GAIN = 0.08             # price up 8% from first sight
STRICT_RECENT_GAIN = 0.02      # still climbing over the last ~100 slots
RELAX_AFTER_SLOTS = 45_000     # loosen the gates late so 20 mints is reached
RELAX_TRADES = 6
RELAX_BUYERS = 3
RELAX_BUY_SHARE = 0.52
RELAX_GAIN = 0.06
RELAX_RECENT_GAIN = 0.0        # never buy a coin that is already falling
RELAX_MIN_CAP_BUY = 10_000_000
REENTRY_COOLDOWN_SLOTS = 3_000

# --- exits -------------------------------------------------------------------
STOP_LOSS = 0.85               # cut the whole position at -15%
TAKE_1 = 1.40                  # sell half at +40%
TAKE_2 = 2.60                  # sell half of the rest at +160%
TAKE_3 = 4.00                  # sell everything at +300%
TRAIL_AFTER = 1.40             # trailing stop arms once +40% was seen
TRAIL_KEEP = 0.80              # sell all after a 20% pullback from the peak
STALE_SLOTS = 6_000            # exit dead money after ~40 minutes of no gain
MAX_HOLD_SLOTS = 12_000        # never hold longer than ~80 minutes
MAX_ORDERS_PER_BATCH = 16
SLIPPAGE_BUY_BPS = 1000
SLIPPAGE_SELL_BPS = 1000


def price_of(vquote, vtoken):
    """SOL per token from virtual reserves; 0.0 when the curve is empty."""
    if vtoken <= 0 or vquote <= 0:
        return 0.0
    return vquote / vtoken


class Coin:
    """Per-mint tape: flow, buyers and a short price history."""

    __slots__ = (
        "mint", "created_slot", "first_price", "last_price", "last_seen",
        "buy_vol", "sell_vol", "buy_trades", "trades", "buyers",
        "hist", "complete",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.first_price = 0.0
        self.last_price = 0.0
        self.last_seen = slot
        self.buy_vol = 0
        self.sell_vol = 0
        self.buy_trades = 0
        self.trades = 0
        self.buyers = set()
        self.hist = []          # [(slot, price)], sampled once per batch
        self.complete = False

    def note_price(self, slot, price):
        if price <= 0:
            return
        if self.first_price <= 0:
            self.first_price = price
        self.last_price = price
        self.last_seen = slot
        if not self.hist or slot - self.hist[-1][0] >= 25:
            self.hist.append((slot, price))
            if len(self.hist) > 48:
                del self.hist[0]

    def buy_share(self):
        total = self.buy_vol + self.sell_vol
        if total <= 0:
            return 0.0
        return self.buy_vol / total

    def gain_since_first(self):
        if self.first_price <= 0 or self.last_price <= 0:
            return 0.0
        return self.last_price / self.first_price - 1.0

    def recent_gain(self, slot):
        """Price change over roughly the last 100 slots, from the history."""
        if len(self.hist) < 2:
            return 0.0
        target = slot - 100
        old = self.hist[0][1]
        for s, p in self.hist:
            if s <= target:
                old = p
            else:
                break
        if old <= 0:
            return 0.0
        return self.last_price / old - 1.0


class Position:
    """One open holding, tracked from the account the harness reports."""

    __slots__ = ("mint", "entry", "tokens", "cost", "peak", "entry_slot", "stage")

    def __init__(self, mint, entry, tokens, cost, slot):
        self.mint = mint
        self.entry = entry      # average cost, SOL per token
        self.tokens = tokens
        self.cost = cost
        self.peak = entry
        self.entry_slot = slot
        self.stage = 0          # 0: nothing sold, 1: half sold, 2: three quarters sold


class Bot:
    def __init__(self):
        self.coins = {}         # mint -> Coin, first-seen order
        self.positions = {}     # mint -> Position
        self.exited_at = {}     # mint -> slot of last full exit (cooldown)
        self.bought = set()     # mints ever bought (round-trip coverage)
        self.start_slot = None
        self.batches = 0

    # -- tape -----------------------------------------------------------------
    def on_events(self, batch):
        slot = batch["slot"]
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(mint, e["slot"])
                self.coins[mint] = coin
            if kind == "CreateEvent":
                coin.created_slot = e["slot"]
                coin.note_price(slot, price_of(int(e["virtual_quote_reserves"]),
                                               int(e["virtual_token_reserves"])))
            elif kind == "TradeEvent":
                coin.trades += 1
                sol = int(e["sol_amount"])
                if e["is_buy"]:
                    coin.buy_vol += sol
                    coin.buy_trades += 1
                    coin.buyers.add(e["user"])
                else:
                    coin.sell_vol += sol
                coin.note_price(slot, price_of(int(e["virtual_quote_reserves"]),
                                               int(e["virtual_token_reserves"])))
            else:  # CompleteEvent
                coin.complete = True
                coin.last_seen = slot

    def on_marks(self, batch):
        slot = batch["slot"]
        for m in batch["marks"]:
            coin = self.coins.get(m["mint"])
            if coin is None:
                coin = Coin(m["mint"], m["slot"])
                self.coins[mint] = coin
            coin.note_price(slot, price_of(int(m["virtual_quote_reserves"]),
                                           int(m["virtual_token_reserves"])))

    def sync_positions(self, state):
        """Rebuild open positions from the harness account (authoritative)."""
        live = {}
        for mint, hold in state.positions.items():
            tokens = hold.token_amount
            cost = hold.cost_lamports
            if tokens <= 0 or cost <= 0:
                continue
            entry = cost / tokens / LAMPORTS_PER_SOL
            old = self.positions.get(mint)
            if old is not None:
                old.tokens = tokens
                old.cost = cost
                old.entry = entry
                if old.peak < entry:
                    old.peak = entry
                live[mint] = old
            else:
                live[mint] = Position(mint, entry, tokens, cost, state.slot)
                self.bought.add(mint)
        # A position that vanished without our sell was closed by the harness.
        for mint in self.positions:
            if mint not in live:
                self.exited_at[mint] = state.slot
        self.positions = live

    # -- exits ----------------------------------------------------------------
    def exit_orders(self, state):
        orders = []
        slot = state.slot
        for mint, pos in list(self.positions.items()):
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            price = coin.last_price
            if price <= 0:
                continue
            if price > pos.peak:
                pos.peak = price
            age = slot - pos.entry_slot
            sell_frac = 0.0
            if price <= pos.entry * STOP_LOSS:
                sell_frac = 1.0
            elif pos.stage == 0 and price >= pos.entry * TAKE_1:
                sell_frac = 0.5
                pos.stage = 1
            elif pos.stage == 1 and price >= pos.entry * TAKE_2:
                sell_frac = 0.5
                pos.stage = 2
            elif price >= pos.entry * TAKE_3:
                sell_frac = 1.0
            elif pos.peak >= pos.entry * TRAIL_AFTER and price <= pos.peak * TRAIL_KEEP:
                sell_frac = 1.0
            elif age >= MAX_HOLD_SLOTS:
                sell_frac = 1.0
            elif age >= STALE_SLOTS and price <= pos.entry * 1.02:
                sell_frac = 1.0
            if sell_frac <= 0.0:
                continue
            amount = int(pos.tokens * sell_frac)
            if amount <= 0:
                continue
            if sell_frac >= 1.0:
                amount = pos.tokens
                self.exited_at[mint] = slot
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": amount,
                "max_slippage_bps": SLIPPAGE_SELL_BPS,
            })
        return orders

    # -- entries --------------------------------------------------------------
    def entry_orders(self, state, orders):
        slot = state.slot
        if self.start_slot is None:
            self.start_slot = slot
        elapsed = slot - self.start_slot
        relaxed = elapsed >= RELAX_AFTER_SLOTS or (
            elapsed >= RELAX_AFTER_SLOTS // 2 and len(self.bought) < 10)
        trades_need = RELAX_TRADES if relaxed else STRICT_TRADES
        buyers_need = RELAX_BUYERS if relaxed else STRICT_BUYERS
        share_need = RELAX_BUY_SHARE if relaxed else STRICT_BUY_SHARE
        gain_need = RELAX_GAIN if relaxed else STRICT_GAIN
        cap_need = RELAX_MIN_CAP_BUY if relaxed else MIN_CAP_BUY

        open_count = state.committed_position_count()
        # Exits decided above free slots only after they fill, so count the
        # sells we are sending this batch as freeing a slot.
        for o in orders:
            if o["side"] == "sell":
                open_count -= 1
        max_open = state.hello["caps"]["max_open_positions"]
        free_cash = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()

        for mint, coin in self.coins.items():
            if len(orders) >= MAX_ORDERS_PER_BATCH:
                break
            if open_count >= max_open:
                break
            if mint in self.positions:
                continue
            if coin.complete or coin.last_price <= 0:
                continue
            age = slot - coin.created_slot
            if age < YOUNG_MIN_SLOTS or age > YOUNG_MAX_SLOTS:
                continue
            last_exit = self.exited_at.get(mint)
            if last_exit is not None and slot - last_exit < REENTRY_COOLDOWN_SLOTS:
                continue
            if coin.trades < trades_need or len(coin.buyers) < buyers_need:
                continue
            if coin.buy_share() < share_need:
                continue
            if coin.gain_since_first() < gain_need:
                continue
            if coin.recent_gain(slot) < (STRICT_RECENT_GAIN if not relaxed else RELAX_RECENT_GAIN):
                continue
            cap = state.max_buy_lamports(mint)
            if cap < cap_need:
                continue
            amount = min(TARGET_BUY, cap, max(0, free_cash - tx_fee - 5_000_000))
            if amount < MIN_BUY:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(amount),
                "max_slippage_bps": SLIPPAGE_BUY_BPS,
            })
            open_count += 1
            free_cash -= int(amount) + tx_fee
        return orders

    def prune(self, slot):
        """Drop cold, unheld coins so memory stays bounded on long windows."""
        if len(self.coins) <= 4000:
            return
        keep = {}
        for mint, coin in self.coins.items():
            if mint in self.positions or slot - coin.last_seen < 20000:
                keep[mint] = coin
        self.coins = keep

    # -- main callback ---------------------------------------------------------
    def on_batch(self, state, batch):
        self.batches += 1
        self.on_events(batch)
        self.on_marks(batch)
        self.sync_positions(state)
        orders = self.exit_orders(state)
        orders = self.entry_orders(state, orders)
        if self.batches % 500 == 0:
            self.prune(state.slot)
        return orders[:MAX_ORDERS_PER_BATCH]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
