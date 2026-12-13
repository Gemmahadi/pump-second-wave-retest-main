"""Second-Wave Retest: a pump.fun paper-trading bot for agent-fun/replay/v2.

Idea: the first wave of a fresh bonding curve is mostly noise and snipers.
This bot waits for a coin that already proved demand (rose >=10% inside
~60s / 150 slots), pulled back 4-10% from that peak without collapsing,
and is now reclaiming half the pullback drop with at least four distinct
non-creator buyers in the last ~20s (50 slots). That reclaim, with broad
participation and no single wallet dominating second-wave buy volume, is
the entry. Size is small (<=0.20 SOL, <=0.6% of real quote reserves, and
never above the harness cap of 1% of real reserves), one attempt per mint.

Exits: sell half at +10% net (approximated against cost including the
~125 bps curve fees and the tx fee), let the rest ride a -7% trailing stop
from the peak since entry, and close everything at -6% net or after
225 slots (~90s) without a new peak.

Guardrail quota: the competition ranks entries below everyone else unless
they complete a >=0.01 SOL round trip on >=20 distinct mints (and keep
drawdown <=50%). If, well into the 6h window, completed round trips plus
open positions are still short of that bar, the bot takes small quota
trades (0.02-0.05 SOL) on active, rising mints with tighter exits
(+6% / -5% / 300-slot max hold) until 22 round trips are secured.

Deterministic: no clock, no environment, no randomness. All iteration
that can affect orders is over sorted or insertion-ordered collections.
Event fields beyond the reserves are read defensively with .get(), so a
missing user/is_buy/sol_amount/creator/timestamp never crashes the bot.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy constants (slots; ~0.4s per slot) ---------------------------
RISE_WINDOW = 150          # 60s: the first wave must happen inside this
MIN_RISE = 1.10            # +10% from the pre-peak low to the peak
PULLBACK_MIN = 0.04        # pullback at least 4% below the peak ...
PULLBACK_MAX = 0.10        # ... and at most 10% (deeper = broken, skip)
RECLAIM_FRACTION = 0.5     # price reclaims half the pullback drop
BUYER_WINDOW = 50          # 20s of second-wave buyer flow
MIN_BUYERS = 4             # distinct non-creator buyers in that window
MAX_WALLET_SHARE = 0.35    # one wallet may not exceed 35% of buy volume

MAX_STAKE = SOL // 5               # 0.20 SOL
RESERVE_FRACTION_BPS = 60          # 0.6% of real quote reserves
MIN_STAKE = SOL // 50              # 0.02 SOL, else skip
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1000

TAKE_HALF_NET = 0.10       # sell half at +10% net
TRAIL_DROP = 0.07          # rest exits -7% from peak since entry
STOP_NET = -0.06           # close all at -6% net
STALE_SLOTS = 225          # 90s without a new peak -> close all
FEE_BPS_APPROX = 125       # protocol 95 + creator 30, for net estimates

# --- guardrail quota -------------------------------------------------------
QUOTA_START_ELAPSED = 15_000   # slots since the first batch (~40% of 6h is
                               # 21_600; 15_000 leaves room to actually fill)
QUOTA_TARGET = 22              # round trips to secure (bar is 20)
QUOTA_MIN_STAKE = SOL // 50    # 0.02 SOL
QUOTA_MAX_STAKE = SOL // 20    # 0.05 SOL
QUOTA_MIN_TRADES = 10
QUOTA_MIN_RESERVE = 2 * SOL
QUOTA_RISE_WINDOW = 75
QUOTA_TAKE_NET = 0.06
QUOTA_STOP_NET = -0.05
QUOTA_MAX_HOLD = 300

HISTORY_KEEP_SLOTS = 600


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0 or virtual_quote <= 0:
        return 0.0
    return virtual_quote / virtual_token


class MintTrack:
    """Per-mint memory: price points, recent buyers, creator, attempt flag."""

    __slots__ = ("history", "buyers", "creator", "attempted")

    def __init__(self):
        self.history = []   # [(slot, price)] in arrival order
        self.buyers = []    # [(slot, user, sol_amount)] buys only
        self.creator = None
        self.attempted = False


class PositionTrack:
    """What we remember about a position we opened (or are opening)."""

    __slots__ = ("kind", "entry_slot", "peak_price", "peak_slot",
                 "half_sold", "sell_pending", "last_sell_was_half")

    def __init__(self, kind, slot, price):
        self.kind = kind                # "strategy" or "quota"
        self.entry_slot = slot
        self.peak_price = price
        self.peak_slot = slot
        self.half_sold = False
        self.sell_pending = False
        self.last_sell_was_half = False


class Bot:
    def __init__(self):
        self.tracks = {}          # mint -> MintTrack, first-seen order
        self.positions = {}       # mint -> PositionTrack (intent or held)
        self.buy_filled = set()   # mints with a filled buy
        self.round_trips = set()  # mints with buy fill + later sell fill
        self.first_slot = None

    # -- bookkeeping --------------------------------------------------------
    def track(self, mint):
        t = self.tracks.get(mint)
        if t is None:
            t = MintTrack()
            self.tracks[mint] = t
        return t

    def observe(self, batch):
        """Fold events/marks into per-mint history, defensively."""
        touched = []
        seen = set()
        for e in batch.get("events") or []:
            if not isinstance(e, dict):
                continue
            mint = e.get("mint")
            if not isinstance(mint, str):
                continue
            slot = _int(e.get("slot"), batch.get("slot", 0))
            t = self.track(mint)
            creator = e.get("creator")
            if isinstance(creator, str) and creator:
                t.creator = creator
            price = _price(_int(e.get("virtual_quote_reserves")),
                           _int(e.get("virtual_token_reserves")))
            if price > 0:
                t.history.append((slot, price))
            if e.get("event") == "TradeEvent" and e.get("is_buy") is True:
                user = e.get("user")
                if isinstance(user, str) and user:
                    t.buyers.append((slot, user, _int(e.get("sol_amount"))))
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
        for m in batch.get("marks") or []:
            if not isinstance(m, dict):
                continue
            mint = m.get("mint")
            if not isinstance(mint, str):
                continue
            slot = _int(m.get("slot"), batch.get("slot", 0))
            price = _price(_int(m.get("virtual_quote_reserves")),
                           _int(m.get("virtual_token_reserves")))
            if price > 0:
                self.track(mint).history.append((slot, price))
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
        return touched

    def observe_fills(self, batch):
        for f in batch.get("fills") or []:
            if not isinstance(f, dict):
                continue
            mint = f.get("mint")
            if not isinstance(mint, str):
                continue
            side = f.get("side")
            status = f.get("status")
            if side == "buy" and status == "filled":
                self.buy_filled.add(mint)
            elif side == "sell" and status == "filled":
                if mint in self.buy_filled:
                    self.round_trips.add(mint)
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.sell_pending = False
            elif side == "sell" and status == "rejected":
                # Retry next batch; a rejected half-sale is not a half-sale.
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.sell_pending = False
                    if pos.last_sell_was_half:
                        pos.half_sold = False
                        pos.last_sell_was_half = False
            elif side == "buy" and status == "rejected":
                # The attempt is spent (one per mint) but no position exists.
                self.positions.pop(mint, None)

    # -- signal -------------------------------------------------------------
    def second_wave(self, t, now, current_price):
        """True when history shows rise -> 4-10% pullback -> half reclaim,
        with broad, unconcentrated second-wave buying."""
        window = [(s, p) for (s, p) in t.history if s >= now - RISE_WINDOW]
        if len(window) < 3 or current_price <= 0:
            return False
        peak_slot, peak = max(window, key=lambda sp: sp[1])
        if peak_slot >= now:
            return False
        pre_low = min(p for (s, p) in window if s <= peak_slot)
        if peak < pre_low * MIN_RISE:
            return False
        after = [(s, p) for (s, p) in window if s > peak_slot]
        if not after:
            return False
        trough_slot, trough = min(after, key=lambda sp: sp[1])
        if trough_slot >= now:
            return False
        drop = (peak - trough) / peak
        if drop < PULLBACK_MIN or drop > PULLBACK_MAX:
            return False
        reclaim_level = trough + RECLAIM_FRACTION * (peak - trough)
        if current_price < reclaim_level:
            return False
        # Second-wave flow: distinct non-creator buyers, no whale dominance.
        recent = [(u, amt) for (s, u, amt) in t.buyers
                  if s >= now - BUYER_WINDOW and u != t.creator]
        if len({u for (u, _amt) in recent}) < MIN_BUYERS:
            return False
        wave = [(u, amt) for (s, u, amt) in t.buyers
                if s >= max(now - BUYER_WINDOW, trough_slot) and u != t.creator]
        if sum(amt for (_u, amt) in wave) > 0:
            recent = wave
        volume = {}
        total = 0
        for user, amount in recent:
            volume[user] = volume.get(user, 0) + amount
            total += amount
        if total > 0 and max(volume.values()) > MAX_WALLET_SHARE * total:
            return False
        return True

    def quota_candidate(self, state, mint, t, now, current_price, elapsed=0):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        # Progressive relaxation: the later the shortfall persists, the
        # thinner the activity bar, so the guardrail is met before the
        # window ends instead of expiring unfilled.
        min_trades, min_reserve = QUOTA_MIN_TRADES, QUOTA_MIN_RESERVE
        if elapsed > 42_000:
            min_trades, min_reserve = 4, SOL // 2
        elif elapsed > 30_000:
            min_trades, min_reserve = 6, SOL
        if curve.trades < min_trades:
            return False
        if curve.real_quote_reserves < min_reserve:
            return False
        past = [p for (s, p) in t.history if s <= now - QUOTA_RISE_WINDOW]
        if not past:
            past = [p for (s, p) in t.history if s >= now - QUOTA_RISE_WINDOW]
            if not past:
                return False
            return current_price > past[0]
        return current_price > past[-1]

    # -- exits --------------------------------------------------------------
    def net_ratio(self, state, holding, price):
        """Approximate net PnL ratio if sold now at the curve price."""
        cost = holding.cost_lamports
        if cost <= 0 or price <= 0:
            return 0.0
        gross = holding.token_amount * price
        net = gross * (1.0 - FEE_BPS_APPROX / 10_000.0) - state.tx_fee_lamports()
        return net / cost - 1.0

    def exit_orders(self, state, now, budget):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            holding = state.positions.get(mint)
            if holding is None or holding.token_amount <= 0:
                continue
            if pos.sell_pending:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            price = _price(curve.virtual_quote_reserves,
                           curve.virtual_token_reserves)
            if price <= 0:
                continue
            if price > pos.peak_price:
                pos.peak_price = price
                pos.peak_slot = now
            net = self.net_ratio(state, holding, price)
            sell_all = False
            sell_half = False
            if pos.kind == "quota":
                if (net >= QUOTA_TAKE_NET or net <= QUOTA_STOP_NET
                        or now - pos.entry_slot >= QUOTA_MAX_HOLD):
                    sell_all = True
            else:
                if net <= STOP_NET or now - pos.peak_slot >= STALE_SLOTS:
                    sell_all = True
                elif pos.half_sold and price <= pos.peak_price * (1.0 - TRAIL_DROP):
                    sell_all = True
                elif not pos.half_sold and net >= TAKE_HALF_NET:
                    sell_half = True
            if sell_all:
                amount = holding.token_amount
                pos.last_sell_was_half = False
            elif sell_half:
                amount = holding.token_amount // 2
                if amount <= 0:
                    amount = holding.token_amount
                pos.half_sold = True
                pos.last_sell_was_half = True
            else:
                continue
            pos.sell_pending = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
        return orders

    # -- entries ------------------------------------------------------------
    def entry_orders(self, state, now, touched, budget, free):
        orders = []
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        slots_left = caps["max_open_positions"] - state.committed_position_count()
        elapsed = now - self.first_slot if self.first_slot is not None else 0
        committed = state.committed_position_count()
        quota_active = (elapsed > QUOTA_START_ELAPSED
                        and len(self.round_trips) + committed < QUOTA_TARGET)

        for mint in touched:
            if len(orders) >= budget or slots_left <= 0:
                break
            t = self.tracks[mint]
            if t.attempted or mint in self.positions or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            price = _price(curve.virtual_quote_reserves,
                           curve.virtual_token_reserves)
            if price <= 0:
                continue
            cap = state.max_buy_lamports(mint)
            if self.second_wave(t, now, price):
                amount = min(MAX_STAKE,
                             curve.real_quote_reserves * RESERVE_FRACTION_BPS // 10_000,
                             cap, free - tx)
                kind = "strategy"
                if amount < MIN_STAKE:
                    continue
            elif quota_active and self.quota_candidate(state, mint, t, now, price, elapsed):
                amount = min(QUOTA_MAX_STAKE, cap, free - tx)
                kind = "quota"
                # Very late, a 0.011 SOL round trip still clears the
                # 0.01 SOL guardrail minimum; prefer it over no trip.
                floor = SOL // 100 + SOL // 1000 if elapsed > 42_000 else QUOTA_MIN_STAKE
                if amount < floor:
                    continue
            else:
                continue
            t.attempted = True
            self.positions[mint] = PositionTrack(kind, now, price)
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            slots_left -= 1
        return orders

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        now = _int(batch.get("slot"), state.slot)
        if self.first_slot is None:
            self.first_slot = now
        self.observe_fills(batch)
        touched = self.observe(batch)
        for mint in touched:
            t = self.tracks[mint]
            if len(t.history) > 64:
                t.history = [(s, p) for (s, p) in t.history
                             if s >= now - HISTORY_KEEP_SLOTS]
            if len(t.buyers) > 64:
                t.buyers = [(s, u, a) for (s, u, a) in t.buyers
                            if s >= now - BUYER_WINDOW - 10]
        # Drop position memory for mints fully closed and no longer held,
        # unless a buy is still in flight (pending) for them.
        pending_buys = {p.order["mint"] for p in state.pending.values()
                        if p.order.get("side") == "buy"}
        for mint in list(self.positions):
            if mint not in state.positions and mint not in pending_buys \
                    and mint in self.round_trips:
                del self.positions[mint]
        budget = state.hello["caps"]["max_orders_per_batch"]
        orders = self.exit_orders(state, now, budget)
        if len(orders) < budget:
            orders += self.entry_orders(state, now, touched,
                                        budget - len(orders),
                                        state.free_cash_lamports())
        return orders[:budget]


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
