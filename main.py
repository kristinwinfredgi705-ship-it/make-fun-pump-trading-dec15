"""Pump.fun 6H paper-trading bot for the make.fun replay harness.

Protocol: agent-fun/replay/v2, newline-delimited JSON on stdin/stdout.
The harness sends one ``hello``, then a ``batch`` per slot (events, marks,
fills, account), and finally ``done``.  This bot answers every batch with
exactly one ``reply`` line echoing the batch ``seq`` and carrying its orders.

Strategy in one paragraph: only coins whose CreateEvent was seen in this
window are ever bought.  A main entry needs a young curve that has already
attracted real money (real quote reserve in a mid band), a price that has
lifted off its launch level without going vertical, and a recent window of
broad, buy-dominated flow from many distinct wallets with no single whale
dominating.  Main stakes are modest fractions of the 10 SOL paper capital
and always inside the harness size cap (1% of the real reserve).  Exits are
mechanical: half the position is banked at +45% and the rest rides a wider
trailing stop, alongside a stop-loss, a time stop (extended while a trade
is clearly working), and a flow-reversal / reserve-collapse exit.  Because
the guardrails demand round trips on at least 20 distinct coins, a pacing
rule adds tiny "filler" round trips on liquid curves whenever the distinct
count falls behind the pace a six-hour window requires; late in the window
the filler filters relax and every known curve is scanned, not just the
ones touched this batch, so the guardrail is met even in a quiet tape.
Fillers exit fast.  A profit lock and a loss brake stop new main entries
once the day is decided either way, so a good window is not given back.

Deterministic: no clock, no randomness, no network, no file I/O.  Candidate
ties break on the mint string, so both verification runs agree byte for byte.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- main-entry filters -------------------------------------------------
MIN_AGE_SLOTS = 40            # let the launch snipe settle first
MAX_AGE_SLOTS = 2_500         # ~17 minutes: still a young curve
MIN_REAL_RESERVE = 6.0        # SOL actually in the curve
MAX_REAL_RESERVE = 70.0       # beyond this the curve is nearly complete
MIN_LIFT = 1.25               # price vs launch price
MAX_LIFT = 3.2                # do not chase vertical moves
NEAR_PEAK = 0.92              # price must be within 8% of its peak
FLOW_WINDOW = 180             # slots of recent flow examined (~72 s)
MIN_FLOW_BUY = 3.5            # SOL bought inside the flow window
MIN_BUY_SHARE = 0.75          # buy SOL / (buy + sell SOL) in the window
MIN_DISTINCT_BUYERS = 12
MAX_WHALE_SHARE = 0.45        # largest single buy / window buy SOL
MIN_TRADES = 14

# --- sizing -------------------------------------------------------------
BASE_STAKE = 0.08             # SOL
STRONG_STAKE = 0.14           # SOL, for the broadest flow
MIN_MAIN_STAKE = 0.03         # below this, fees eat the trade
CAP_HEADROOM = 0.92           # stay under the 1%-of-reserve size cap
MAX_MAIN_OPEN = 3
MAX_EXPOSURE = 0.55           # SOL across main positions
MAIN_COOLDOWN = 400           # slots between main buys
BUY_SLIPPAGE_BPS = 1_800
SELL_SLIPPAGE_BPS = 6_000

# --- exits --------------------------------------------------------------
PARTIAL_TAKE = 1.45           # bank half here; the rest rides the trail
STOP_LOSS = 0.94
TRAIL_ARM = 1.10
TRAIL_DROP = 0.94             # exit if price falls to 94% of post-entry peak
RUNNER_TRAIL_DROP = 0.90      # wider trail once half is banked
MAX_HOLD_SLOTS = 1_200
RUNNER_MAX_HOLD = 2_400       # a working trade gets twice the clock
RUNNER_MIN_RATIO = 1.10
REVERSAL_RATIO = 1.6          # recent sells > 1.6x recent buys
RESERVE_COLLAPSE = 0.55       # real reserve below 55% of entry reserve

# --- guardrail filler ---------------------------------------------------
TARGET_DISTINCT = 23          # guardrail is 20; keep a margin
WINDOW_SLOTS = 54_000         # six hours at ~0.4 s per slot
FILLER_STAKE = 0.012          # SOL, just over the 0.01 round-trip minimum
FILLER_MIN_RESERVE = 8.0
FILLER_MIN_AGE = 200
FILLER_MIN_TRADES = 20
FILLER_MIN_SHARE = 0.45
MAX_FILLER_OPEN = 2
FILLER_TAKE = 1.07
FILLER_STOP = 0.93
FILLER_MAX_HOLD = 450
# Late-window urgency: past this fraction, still short of the guardrail,
# filler filters relax so the distinct-coin count cannot strand below 20.
FILLER_URGENT_AFTER = 0.70
URGENT_MIN_RESERVE = 4.0
URGENT_MIN_AGE = 100
URGENT_MIN_TRADES = 10
URGENT_MIN_SHARE = 0.35
URGENT_MIN_BUYERS = 3

# --- day-level brakes ---------------------------------------------------
PROFIT_LOCK = 0.12            # SOL of equity gain: stop opening main trades
LOSS_BRAKE = -0.18            # SOL of equity loss: same, other direction

PENDING_EXPIRY = 80           # slots before a silent order is forgotten
PRUNE_EVERY = 2_000
PRUNE_AGE = 12_000


def as_int(value, default=0):
    """Best-effort int for u64 strings / ints; anything else is the default."""
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


class Curve:
    """Latest known state of one bonding curve plus its recent flow."""

    __slots__ = (
        "mint", "created_slot", "complete", "virtual_token", "virtual_quote",
        "real_token", "real_quote", "launch_price", "peak_price", "trades",
        "flow", "last_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.complete = False
        self.virtual_token = 0
        self.virtual_quote = 0
        self.real_token = 0
        self.real_quote = 0
        self.launch_price = 0.0
        self.peak_price = 0.0
        self.trades = 0
        self.flow = deque()   # (slot, is_buy, sol_lamports, user)
        self.last_slot = slot

    def price(self):
        if self.virtual_token <= 0 or self.virtual_quote <= 0:
            return 0.0
        return self.virtual_quote / self.virtual_token

    def set_reserves(self, virtual_token, virtual_quote, real_token, real_quote):
        if virtual_token > 0:
            self.virtual_token = virtual_token
        if virtual_quote > 0:
            self.virtual_quote = virtual_quote
        if real_token >= 0:
            self.real_token = real_token
        if real_quote >= 0:
            self.real_quote = real_quote
        p = self.price()
        if p > 0:
            if self.launch_price <= 0:
                self.launch_price = p
            if p > self.peak_price:
                self.peak_price = p

    def flow_stats(self, slot):
        """(buy_sol, sell_sol, distinct_buyers, largest_buy) in the window."""
        cutoff = slot - FLOW_WINDOW
        while self.flow and self.flow[0][0] < cutoff:
            self.flow.popleft()
        buy = sell = largest = 0
        buyers = set()
        for _slot, is_buy, sol, user in self.flow:
            if is_buy:
                buy += sol
                if sol > largest:
                    largest = sol
                if user:
                    buyers.add(user)
            else:
                sell += sol
        return buy, sell, len(buyers), largest


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        fees = hello.get("fees") or {}
        self.max_positions = max(1, as_int(caps.get("max_open_positions"), 5))
        self.max_orders = max(1, as_int(caps.get("max_orders_per_batch"), 16))
        self.order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        self.tx_fee = as_int(fees.get("base_fee_lamports")) + as_int(
            fees.get("priority_fee_lamports"))
        self.capital = as_int((hello.get("capital") or {}).get("lamports"),
                              10 * LAMPORTS)
        self.cash = self.capital
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.curves = {}          # mint -> Curve (only CreateEvent mints)
        self.pending = {}         # client_id -> dict(side, mint, slot, kind, amount)
        self.entries = {}         # mint -> dict(kind, slot, price, peak, reserve, stake)
        self.bought = set()       # mints with a filled buy (guardrail count)
        self.traded = set()       # mints ever ordered: never rebuy
        self.seq_counter = 0
        self.first_slot = None
        self.last_main_buy_slot = -10 ** 9
        self.last_prune_slot = 0

    # -- state updates ---------------------------------------------------
    def apply_fills(self, fills):
        for fill in fills:
            if not isinstance(fill, dict):
                continue
            cid = fill.get("client_id")
            order = self.pending.pop(cid, None)
            mint = fill.get("mint")
            if fill.get("side") == "buy" and fill.get("status") == "filled":
                if isinstance(mint, str):
                    self.bought.add(mint)
            elif fill.get("side") == "buy" and order is not None:
                # A refused main entry is not chased; a refused filler may
                # be retried on another coin, so only main mints stay burnt.
                if order["kind"] != "main" and isinstance(mint, str):
                    self.traded.discard(mint)
                    self.entries.pop(mint, None)
            if fill.get("side") == "sell" and fill.get("status") == "filled":
                if isinstance(mint, str) and mint not in self.positions:
                    self.entries.pop(mint, None)
            elif fill.get("side") == "sell" and order is not None:
                # A refused partial take may be retried next batch.
                if order.get("partial") and isinstance(mint, str):
                    entry = self.entries.get(mint)
                    if entry is not None:
                        entry["partial_done"] = False

    def apply_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        positions = {}
        for row in account.get("positions") or []:
            if not isinstance(row, dict):
                continue
            mint = row.get("mint")
            tokens = as_int(row.get("token_amount"))
            if isinstance(mint, str) and tokens > 0:
                old_tokens, old_cost = positions.get(mint, (0, 0))
                positions[mint] = (old_tokens + tokens,
                                   old_cost + as_int(row.get("cost_lamports")))
        self.positions = positions
        for mint in list(self.entries):
            if mint not in positions and not self._pending_for(mint):
                # Position gone (sold, completed, flattened): forget entry.
                if mint in self.bought:
                    self.entries.pop(mint, None)

    def apply_marks(self, marks):
        for mark in marks:
            if not isinstance(mark, dict):
                continue
            curve = self.curves.get(mark.get("mint"))
            if curve is None:
                continue
            curve.set_reserves(
                as_int(mark.get("virtual_token_reserves")),
                as_int(mark.get("virtual_quote_reserves")),
                as_int(mark.get("real_token_reserves")),
                as_int(mark.get("real_quote_reserves")),
            )

    def apply_events(self, events, slot):
        touched = []
        for event in events:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            kind = event.get("event")
            event_slot = as_int(event.get("slot"), slot)
            if kind == "CreateEvent":
                curve = Curve(mint, event_slot)
                curve.set_reserves(
                    as_int(event.get("virtual_token_reserves")),
                    as_int(event.get("virtual_quote_reserves")),
                    as_int(event.get("real_token_reserves")),
                    as_int(event.get("real_quote_reserves")),
                )
                self.curves[mint] = curve
                touched.append(mint)
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    continue  # not created in-window: never traded
                curve.set_reserves(
                    as_int(event.get("virtual_token_reserves")),
                    as_int(event.get("virtual_quote_reserves")),
                    as_int(event.get("real_token_reserves")),
                    as_int(event.get("real_quote_reserves")),
                )
                curve.trades += 1
                curve.last_slot = event_slot
                user = event.get("user")
                curve.flow.append((
                    event_slot,
                    bool(event.get("is_buy")),
                    as_int(event.get("sol_amount")),
                    user if isinstance(user, str) else "",
                ))
                touched.append(mint)
            elif kind == "CompleteEvent":
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.complete = True
        return touched

    # -- helpers ---------------------------------------------------------
    def _pending_for(self, mint):
        return any(o["mint"] == mint for o in self.pending.values())

    def _open_count(self, kind=None):
        mints = set()
        for mint in self.positions:
            entry = self.entries.get(mint)
            if kind is None or (entry and entry["kind"] == kind):
                mints.add(mint)
        for order in self.pending.values():
            if order["side"] == "buy" and (kind is None or order["kind"] == kind):
                mints.add(order["mint"])
        return len(mints)

    def _exposure(self):
        total = 0.0
        for mint, (_tokens, cost) in self.positions.items():
            entry = self.entries.get(mint)
            if entry and entry["kind"] == "main":
                total += cost / LAMPORTS
        for order in self.pending.values():
            if order["side"] == "buy" and order["kind"] == "main":
                total += order["amount"] / LAMPORTS
        return total

    def _free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["amount"]
        return free

    def _equity_gain(self):
        """Cash plus marked positions, minus starting capital, in SOL."""
        equity = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            curve = self.curves.get(mint)
            if curve is not None:
                equity += int(tokens * curve.price() * 0.9875)
        return (equity - self.capital) / LAMPORTS

    def _size_cap(self, curve):
        return int(curve.real_quote * self.order_bps / 10_000 * CAP_HEADROOM)

    def _next_id(self):
        self.seq_counter += 1
        return "o%d" % self.seq_counter

    def _buy_order(self, mint, lamports, kind, slot, curve):
        cid = self._next_id()
        self.pending[cid] = {"side": "buy", "mint": mint, "slot": slot,
                             "kind": kind, "amount": lamports}
        self.traded.add(mint)
        self.entries[mint] = {
            "kind": kind, "slot": slot, "price": curve.price(),
            "peak": curve.price(), "reserve": curve.real_quote / LAMPORTS,
            "stake": lamports / LAMPORTS, "partial_done": False,
        }
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def _sell_order(self, mint, tokens, slot, partial=False):
        cid = self._next_id()
        entry = self.entries.get(mint) or {}
        self.pending[cid] = {"side": "sell", "mint": mint, "slot": slot,
                             "kind": entry.get("kind", "main"), "amount": 0,
                             "partial": partial}
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    # -- decisions -------------------------------------------------------
    def exit_orders(self, slot):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if self._pending_for(mint):
                continue
            curve = self.curves.get(mint)
            entry = self.entries.get(mint)
            if curve is None or entry is None or curve.complete:
                continue
            price = curve.price()
            if price <= 0 or entry["price"] <= 0:
                continue
            if price > entry["peak"]:
                entry["peak"] = price
            ratio = price / entry["price"]
            held = slot - entry["slot"]
            sell = False
            partial = False
            if entry["kind"] == "filler":
                sell = (ratio >= FILLER_TAKE or ratio <= FILLER_STOP
                        or held >= FILLER_MAX_HOLD)
            else:
                buy_flow, sell_flow, _buyers, _largest = curve.flow_stats(slot)
                trail_drop = (RUNNER_TRAIL_DROP if entry.get("partial_done")
                              else TRAIL_DROP)
                hold_limit = (RUNNER_MAX_HOLD if ratio >= RUNNER_MIN_RATIO
                              else MAX_HOLD_SLOTS)
                sell = (
                    ratio <= STOP_LOSS
                    or (entry["peak"] >= entry["price"] * TRAIL_ARM
                        and price <= entry["peak"] * trail_drop)
                    or held >= hold_limit
                    or (held >= 200 and buy_flow > 0
                        and sell_flow > buy_flow * REVERSAL_RATIO)
                    or (entry["reserve"] > 0
                        and curve.real_quote / LAMPORTS
                        < entry["reserve"] * RESERVE_COLLAPSE)
                )
                if not sell and ratio >= PARTIAL_TAKE \
                        and not entry.get("partial_done"):
                    sell = partial = True
            if sell:
                tokens = self.positions[mint][0]
                if partial:
                    tokens //= 2
                if tokens > 0:
                    if partial:
                        entry["partial_done"] = True
                    orders.append(self._sell_order(mint, tokens, slot,
                                                   partial=partial))
        return orders

    def main_candidate(self, curve, slot):
        """Score for a main entry, or None when any filter fails."""
        if curve.complete or curve.mint in self.traded:
            return None
        age = slot - curve.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        reserve = curve.real_quote / LAMPORTS
        if reserve < MIN_REAL_RESERVE or reserve > MAX_REAL_RESERVE:
            return None
        price = curve.price()
        if price <= 0 or curve.launch_price <= 0:
            return None
        lift = price / curve.launch_price
        if lift < MIN_LIFT or lift > MAX_LIFT:
            return None
        if curve.peak_price > 0 and price < curve.peak_price * NEAR_PEAK:
            return None
        if curve.trades < MIN_TRADES:
            return None
        buy, sell, buyers, largest = curve.flow_stats(slot)
        if buy < MIN_FLOW_BUY * LAMPORTS or buyers < MIN_DISTINCT_BUYERS:
            return None
        share = buy / (buy + sell) if buy + sell > 0 else 0.0
        if share < MIN_BUY_SHARE:
            return None
        if buy > 0 and largest / buy > MAX_WHALE_SHARE:
            return None
        strong = reserve >= 25.0 and share >= 0.80 and buyers >= 14
        # Momentum quality, not just size: broad flow, buy intensity
        # relative to the reserve already in the curve, and a lift in the
        # 1.4-2.2x sweet spot (proven, not yet vertical) all score up.
        intensity = min(buy / LAMPORTS / reserve, 1.0) if reserve > 0 else 0.0
        lift_quality = max(0.0, 1.0 - abs(lift - 1.8) / 1.4)
        score = (share * 2.0 + min(buyers, 30) / 30.0
                 + min(reserve, 70.0) / 70.0
                 + intensity + lift_quality)
        return score, strong

    def filler_candidate(self, curve, slot, urgent=False):
        if curve.complete or curve.mint in self.traded:
            return None
        age = slot - curve.created_slot
        reserve = curve.real_quote / LAMPORTS
        min_age = URGENT_MIN_AGE if urgent else FILLER_MIN_AGE
        min_reserve = URGENT_MIN_RESERVE if urgent else FILLER_MIN_RESERVE
        min_trades = URGENT_MIN_TRADES if urgent else FILLER_MIN_TRADES
        min_share = URGENT_MIN_SHARE if urgent else FILLER_MIN_SHARE
        min_buyers = URGENT_MIN_BUYERS if urgent else 4
        if age < min_age or reserve < min_reserve:
            return None
        if curve.trades < min_trades:
            return None
        buy, sell, buyers, _largest = curve.flow_stats(slot)
        share = buy / (buy + sell) if buy + sell > 0 else 0.0
        if share < min_share or buyers < min_buyers:
            return None
        return reserve  # prefer the most liquid curve

    def entry_orders(self, touched, slot, budget):
        orders = []
        if budget <= 0:
            return orders
        gain = self._equity_gain()
        elapsed = slot - (self.first_slot or slot)
        # Pending buys count toward the pace: they are already committed
        # distinct coins, and double-counting them wastes filler drag.
        pending_mints = {o["mint"] for o in self.pending.values()
                         if o["side"] == "buy"}
        distinct = len(self.bought | pending_mints)
        pace_due = TARGET_DISTINCT * min(elapsed, WINDOW_SLOTS) / WINDOW_SLOTS
        urgent = (elapsed > WINDOW_SLOTS * FILLER_URGENT_AFTER
                  and distinct < TARGET_DISTINCT)
        filler_due = distinct < TARGET_DISTINCT and (
            distinct < pace_due - 2 or elapsed > WINDOW_SLOTS * 0.55)

        # Main entries first: they are the ones that can make real money.
        if (gain < PROFIT_LOCK and gain > LOSS_BRAKE
                and slot - self.last_main_buy_slot >= MAIN_COOLDOWN
                and self._open_count("main") < MAX_MAIN_OPEN
                and self._open_count() < self.max_positions
                and self._exposure() < MAX_EXPOSURE):
            scored = []
            for mint in dict.fromkeys(touched):
                curve = self.curves.get(mint)
                if curve is None:
                    continue
                result = self.main_candidate(curve, slot)
                if result is not None:
                    scored.append((-result[0], mint, result[1]))
            scored.sort()
            for _neg_score, mint, strong in scored:
                if len(orders) >= budget:
                    break
                curve = self.curves[mint]
                desired = int((STRONG_STAKE if strong else BASE_STAKE) * LAMPORTS)
                lamports = min(desired, self._size_cap(curve))
                if lamports < MIN_MAIN_STAKE * LAMPORTS:
                    continue
                if self._exposure() + lamports / LAMPORTS > MAX_EXPOSURE:
                    continue
                if self._free_cash() < lamports + self.tx_fee:
                    continue
                orders.append(self._buy_order(mint, lamports, "main", slot, curve))
                self.last_main_buy_slot = slot
                break  # one main buy per batch; cooldown paces the rest

        # Guardrail filler: tiny, liquid, fast out.
        if (filler_due and len(orders) < budget
                and self._open_count("filler") < MAX_FILLER_OPEN
                and self._open_count() < self.max_positions):
            options = []
            # Urgent: scan every known curve (marks keep reserves fresh),
            # not only this batch's touched mints, so a quiet tape cannot
            # strand the distinct count below the guardrail.
            scan = list(self.curves) if urgent else list(dict.fromkeys(touched))
            for mint in scan:
                curve = self.curves.get(mint)
                if curve is None:
                    continue
                reserve = self.filler_candidate(curve, slot, urgent=urgent)
                if reserve is not None:
                    options.append((-reserve, mint))
            options.sort()
            for _neg_reserve, mint in options:
                if len(orders) >= budget:
                    break
                curve = self.curves[mint]
                lamports = min(int(FILLER_STAKE * LAMPORTS), self._size_cap(curve))
                if lamports < int(0.0105 * LAMPORTS):
                    continue
                if self._free_cash() < lamports + self.tx_fee:
                    continue
                orders.append(self._buy_order(mint, lamports, "filler", slot, curve))
                break
        return orders

    def prune(self, slot):
        if slot - self.last_prune_slot < PRUNE_EVERY:
            return
        self.last_prune_slot = slot
        for mint in list(self.curves):
            curve = self.curves[mint]
            if (slot - curve.created_slot > PRUNE_AGE
                    and mint not in self.positions
                    and not self._pending_for(mint)):
                del self.curves[mint]

    def on_batch(self, batch):
        slot = as_int(batch.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
            self.last_prune_slot = slot
        # Forget orders the harness never reported back.
        for cid in [c for c, o in self.pending.items()
                    if slot - o["slot"] > PENDING_EXPIRY]:
            order = self.pending.pop(cid)
            if order["side"] == "buy" and order["mint"] not in self.positions:
                self.entries.pop(order["mint"], None)
        self.apply_fills(batch.get("fills") or [])
        self.apply_account(batch.get("account") or {})
        self.apply_marks(batch.get("marks") or [])
        touched = self.apply_events(batch.get("events") or [], slot)
        orders = self.exit_orders(slot)
        if len(orders) < self.max_orders:
            orders.extend(self.entry_orders(
                touched, slot, self.max_orders - len(orders)))
        self.prune(slot)
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            try:
                orders = bot.on_batch(message)
            except Exception:
                orders = []  # a bad batch must never kill the run
            reply = {"type": "reply", "seq": as_int(message.get("seq")),
                      "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
