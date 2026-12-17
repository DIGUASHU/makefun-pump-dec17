"""Creator-light momentum scalper for the pump.fun 6-hour paper replay.

Idea, from studying the dev window: most new coins are pumped by their own
creator (or one dominant wallet) and then dumped back toward the launch
price, so those are filtered out.  The bot only buys young coins that show
broad, recent net buying (several distinct buyers, no single buyer or the
creator dominating volume, price not yet many multiples of launch), builds
the position in up to three capped orders while it is not losing, takes
partial profit into strength, trails the remainder, and cuts losers fast
with a stop, a time stop and a staleness exit.

The final window is six hours (about 100k slots at the dev slot rate), so
entries are paced against elapsed slots: enough round trips to clear the
20-coin guardrail, spread across the window instead of spent in the first
minutes, and everything is sold before the assumed end.  On a longer dev
window the same pacing simply stops after the target number of entries.

Deterministic: no clock, no randomness, no environment reads.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (tuned on the dev dataset, 6h slices) ---
STAKE_SOL = 0.35            # target position size, built in capped orders
MAX_ORDERS_PER_COIN = 3     # repeat buys toward the stake (cap is per batch)
ADD_MIN_RET = 0.05          # only add while the position is up at least this
MIN_REAL_SOL = 6.0          # real quote reserves needed before entry
MAX_MULT = 2.8              # price vs launch price ceiling
MAX_AGE_SLOTS = 2_000       # only young coins
MIN_BUYERS = 4              # distinct buyers so far
MIN_BUY_SHARE = 0.60        # buy volume / total volume
MAX_TOP_SHARE = 0.30        # largest single buyer / buy volume
MAX_CREATOR_SHARE = 0.10    # creator buys / buy volume
FLOW_SLOTS = 1_500          # recent-flow lookback
MIN_FLOW_SOL = 1.5          # net signed flow over the lookback
MAX_FLOW_RET = 0.6          # price rise over the lookback ceiling
STOP = -0.06
TP1, TP1_FRAC = 0.18, 0.3  # first partial take-profit
TP2, TP2_FRAC = 0.7, 0.4   # second partial take-profit
TRAIL_ARM, TRAIL_DROP = 0.30, 0.12
TIME_STOP_SLOTS = 6_000     # exit if still below +5% after this long
MAX_HOLD_SLOTS = 30_000
STALE_SLOTS = 12_000        # exit a losing position with no trades this long
TARGET_ENTRIES = 34
PACE_BASE = 6               # entries allowed at the start...
PACE_PER_SLOTS = 2_600      # ...plus one per this many elapsed slots
WINDOW_SLOTS = 100_600      # assumed 6h window, for pacing and final exit
SLIPPAGE_BPS = 10_000       # wide: fills are decided by the curve, not us


class Coin:
    __slots__ = ("created", "creator", "launch_price", "buy_vol", "sell_vol",
                 "buyers", "creator_buy", "last_trade", "complete", "hist")

    def __init__(self, slot, creator, launch_price):
        self.created = slot
        self.creator = creator
        self.launch_price = launch_price
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.buyers = {}
        self.creator_buy = 0.0
        self.last_trade = slot
        self.complete = False
        self.hist = deque()  # (slot, price, signed SOL flow)


class Position:
    __slots__ = ("entry_slot", "entry_price", "peak", "tp_stage",
                 "orders_done", "spent_sol", "orig_tokens")

    def __init__(self, slot, price, spent_sol, tokens):
        self.entry_slot = slot
        self.entry_price = price
        self.peak = price
        self.tp_stage = 0
        self.orders_done = 1
        self.spent_sol = spent_sol
        self.orig_tokens = tokens


coins = {}
positions = {}
traded = set()
entries_done = 0
first_slot = None


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            coins[mint] = Coin(slot, e.get("creator"), vq / vt if vt else 0.0)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue  # created before the window: never traded
            amount = int(e["sol_amount"]) / SOL
            coin.last_trade = slot
            if e["is_buy"]:
                coin.buy_vol += amount
                user = e["user"]
                coin.buyers[user] = coin.buyers.get(user, 0.0) + amount
                if user == coin.creator:
                    coin.creator_buy += amount
                flow = amount
            else:
                coin.sell_vol += amount
                flow = -amount
            price = curve_price(state.curves.get(mint))
            coin.hist.append((slot, price, flow))
            while coin.hist and coin.hist[0][0] < slot - 6_000:
                coin.hist.popleft()
            touched.append(mint)
        else:  # CompleteEvent
            coin = coins.get(mint)
            if coin is not None:
                coin.complete = True
    return touched


def note_fills(state, batch):
    """Keep our own position book in sync with reported fills."""
    global entries_done
    for f in batch["fills"]:
        if f["status"] != "filled" or f["client_id"].startswith("_"):
            continue
        mint = f["mint"]
        if f["side"] == "buy":
            spent = int(f["quote_lamports"]) / SOL
            tokens = int(f["token_amount"])
            # Fill price in lamports per raw token, same units as curve price.
            price = (int(f["quote_lamports"]) / tokens if tokens
                     else curve_price(state.curves.get(mint)))
            pos = positions.get(mint)
            if pos is None:
                positions[mint] = Position(batch["slot"], price, spent, tokens)
                entries_done += 1
            else:
                total = pos.spent_sol + spent
                if total > 0:
                    pos.entry_price = (pos.entry_price * pos.spent_sol
                                       + price * spent) / total
                pos.spent_sol = total
                pos.orig_tokens += tokens
                pos.orders_done += 1
        else:
            holding = state.positions.get(mint)
            if holding is None or holding.token_amount <= 0:
                positions.pop(mint, None)


def recent_flow(coin, slot):
    flow = 0.0
    old_price = None
    for s, price, signed in coin.hist:
        if s >= slot - FLOW_SLOTS:
            flow += signed
            if old_price is None:
                old_price = price
    return flow, old_price


def qualifies(coin, curve, slot):
    age = slot - coin.created
    if age > MAX_AGE_SLOTS or coin.complete or curve is None or curve.complete:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL:
        return None
    price = curve_price(curve)
    if price <= 0 or coin.launch_price <= 0:
        return None
    mult = price / coin.launch_price
    if mult > MAX_MULT:
        return None
    if len(coin.buyers) < MIN_BUYERS or coin.buy_vol <= 0:
        return None
    total = coin.buy_vol + coin.sell_vol
    if total <= 0 or coin.buy_vol / total < MIN_BUY_SHARE:
        return None
    if max(coin.buyers.values()) / coin.buy_vol > MAX_TOP_SHARE:
        return None
    if coin.creator_buy / coin.buy_vol > MAX_CREATOR_SHARE:
        return None
    flow, old_price = recent_flow(coin, slot)
    if flow < MIN_FLOW_SOL:
        return None
    if old_price and price / old_price - 1 > MAX_FLOW_RET:
        return None
    score = (math.log1p(real_sol) + 0.6 * math.log1p(len(coin.buyers))
             + math.log1p(flow) - 0.8 * abs(math.log(mult / 1.8)))
    return score


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    touched = note_events(state, batch)
    note_fills(state, batch)
    # Drop book entries the account no longer holds (flattened/completed).
    for mint in list(positions):
        if mint not in state.positions:
            positions.pop(mint, None)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # --- exits ---
    for mint, pos in list(positions.items()):
        if mint in pending_mints or not room():
            continue
        holding = state.positions.get(mint)
        coin = coins.get(mint)
        if holding is None or coin is None:
            continue
        price = curve_price(state.curves.get(mint))
        if price <= 0 or pos.entry_price <= 0:
            continue
        pos.peak = max(pos.peak, price)
        ret = price / pos.entry_price - 1
        hold = slot - pos.entry_slot
        sell_frac = None
        if coin.complete or elapsed > WINDOW_SLOTS - 2_500:
            sell_frac = 1.0
        elif ret <= STOP:
            sell_frac = 1.0
        elif (pos.peak / pos.entry_price - 1 >= TRAIL_ARM
              and price <= pos.peak * (1 - TRAIL_DROP)):
            sell_frac = 1.0
        elif hold > MAX_HOLD_SLOTS:
            sell_frac = 1.0
        elif hold > TIME_STOP_SLOTS and ret < 0.05:
            sell_frac = 1.0
        elif slot - coin.last_trade > STALE_SLOTS and ret < 0:
            sell_frac = 1.0
        elif pos.tp_stage == 0 and ret >= TP1:
            sell_frac, pos.tp_stage = TP1_FRAC, 1
        elif pos.tp_stage == 1 and ret >= TP2:
            sell_frac, pos.tp_stage = TP2_FRAC, 2
        if sell_frac:
            tokens = holding.token_amount if sell_frac >= 1.0 else int(
                pos.orig_tokens * sell_frac)
            tokens = min(tokens, holding.token_amount)
            if tokens > 0 and free >= tx:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": tokens,
                               "max_slippage_bps": SLIPPAGE_BPS})
                free -= tx
                pending_mints.add(mint)

    # --- top-up buys toward the stake, only while winning ---
    for mint, pos in list(positions.items()):
        if mint in pending_mints or not room():
            continue
        if pos.orders_done >= MAX_ORDERS_PER_COIN or pos.spent_sol >= STAKE_SOL:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or coin.complete or curve is None or curve.complete:
            continue
        price = curve_price(curve)
        if pos.entry_price <= 0 or price / pos.entry_price - 1 < ADD_MIN_RET:
            continue
        # Stay under the cap with headroom: reserves can shrink during the
        # two-slot latency, and an order over the execution-time cap is
        # rejected outright.
        amount = min(state.max_buy_lamports(mint) * 4 // 5,
                     int((STAKE_SOL - pos.spent_sol) * SOL))
        if amount >= SOL // 100 and free >= amount + tx:
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + tx
            pending_mints.add(mint)

    # --- new entries, paced across the assumed window ---
    allowed = min(TARGET_ENTRIES, PACE_BASE + elapsed // PACE_PER_SLOTS)
    pending_buys = sum(1 for p in state.pending.values()
                       if p.order["side"] == "buy" and p.order["mint"] not in positions)
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if (entries_done + pending_buys < allowed and slots_free > 0
            and elapsed < WINDOW_SLOTS - 9_000):
        candidates = []
        for mint in dict.fromkeys(touched):  # one decision per coin per batch
            if mint in traded or mint in positions or mint in pending_mints:
                continue
            coin = coins.get(mint)
            if coin is None:
                continue
            score = qualifies(coin, state.curves.get(mint), slot)
            if score is not None:
                candidates.append((score, mint))
        candidates.sort(reverse=True)
        for _score, mint in candidates:
            if not room() or slots_free <= 0:
                break
            if entries_done + pending_buys >= allowed:
                break
            amount = min(state.max_buy_lamports(mint) * 4 // 5,
                         int(STAKE_SOL * SOL))
            if amount < SOL // 25 or free < amount + tx + SOL // 2:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + tx
            slots_free -= 1
            pending_buys += 1
            traded.add(mint)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
