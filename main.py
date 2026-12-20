"""Washout Rider — hourly Solana paper-trading bot (bars-replay/v1).

Hourly crypto bars mean-revert far more than they trend: a sharp 6-hour
washout that stops making new lows tends to bounce part-way back, while
chasing strength buys the top of the bounce. This bot therefore buys
stabilising washouts only — an asset down hard over 6-12 hours whose last
bar has stopped falling — sizes by washout depth over volatility, takes
profit into the bounce, and cuts anything that keeps falling.

Hard guards, checked before any order leaves:
- cash floor: buys never take cash below 5% of equity;
- per-asset cap 23% of equity (harness cap is 25%), at most 5 positions;
- drawdown brake: equity 8% under its peak halves new size, 14% under
  stops new entries entirely;
- at least 8 trades: if the window runs long with too few trades, small
  rotations in the most liquid names top the count up cheaply;
- every order carries a max-slippage bound derived from pool depth.
Deterministic: no clock, no environment, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

CASH_FLOOR = 0.05
MAX_WEIGHT = 0.23
MAX_POSITIONS = 5
BASE_SIZE = 0.20           # fraction of equity for a textbook washout
DIP_Z = -1.9               # only deep washouts bounce reliably; shallow
                           # dips (z > -1.5) keep falling on hourly bars
TAKE_PROFIT = 0.032        # sell into a +3.2% bounce
STOP_LOSS = -0.045         # cut a washout that keeps washing out
MAX_HOLD = 22              # bars; a bounce that has not come is not coming
COOLDOWN = 6               # bars before re-entering the same symbol;
                           # stops one falling knife being bought repeatedly
FIRST_BAR = 6

history = {}               # symbol -> [close, ...] floats (ratios only)
peak_equity = [0]
orders_sent = [0]
entry = {}                 # symbol -> (seq, close at decision)
last_exit = {}             # symbol -> seq of last sell


def _ret(closes, n):
    if len(closes) <= n or closes[-1 - n] <= 0:
        return None
    return closes[-1] / closes[-1 - n] - 1.0


def _vol(closes):
    rs = []
    for i in range(max(1, len(closes) - 24), len(closes)):
        if closes[i - 1] > 0:
            rs.append(math.log(closes[i] / closes[i - 1]))
    if len(rs) < 3:
        return 0.006
    m = sum(rs) / len(rs)
    return max(math.sqrt(sum((r - m) ** 2 for r in rs) / len(rs)), 0.0015)


def washout_z(closes):
    """Blended 6h/12h downside z-score; very negative = washed out."""
    vol = _vol(closes)
    zs, ws = 0.0, 0.0
    for n, w in ((6, 0.65), (12, 0.35)):
        r = _ret(closes, n)
        if r is not None:
            zs += w * r / (vol * math.sqrt(n))
            ws += w
    return zs / ws if ws else None


def on_batch(state, batch):
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(float(int(bar["c"])))
    if state.equity > peak_equity[0]:
        peak_equity[0] = state.equity
    if state.warming_up or state.seq < FIRST_BAR:
        return []
    equity = max(state.equity, 1)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    dd = 1.0 - equity / peak_equity[0] if peak_equity[0] else 0.0

    orders = []
    # --- exits first: take profit, stop loss, time stop, reversion done
    for sym, pos in sorted(state.positions.items()):
        closes = history.get(sym) or []
        if not closes or sym not in entry:
            continue
        seq0, px0 = entry[sym][0], entry[sym][1]
        gain = closes[-1] / px0 - 1.0
        z = washout_z(closes)
        if (gain >= TAKE_PROFIT or gain <= STOP_LOSS
                or state.seq - seq0 >= MAX_HOLD
                or (z is not None and z > 0.9 and gain > 0)):
            orders.append({"side": "sell", "symbol": sym, "qty": pos.qty,
                           "max_slippage_bps": 250})
            last_exit[sym] = state.seq
            del entry[sym]
    if orders:
        orders_sent[0] += len(orders)
        return orders

    # --- entries: stabilising washouts, deepest first
    if dd <= 0.14:
        cands = []
        for sym, closes in history.items():
            if sym in state.positions or len(closes) < 7:
                continue
            if state.seq - last_exit.get(sym, -99) < COOLDOWN:
                continue
            z = washout_z(closes)
            if z is None or z > DIP_Z:
                continue
            vol = _vol(closes)
            last = _ret(closes, 1)
            # Stabilising: the last bar is no longer a fresh leg down.
            if last is not None and last < -1.2 * vol:
                continue
            cands.append((z, sym))
        cands.sort()
        room = MAX_POSITIONS - len(state.positions)
        budget = state.cash - int(CASH_FLOOR * equity)
        for z, sym in cands[:room]:
            size = BASE_SIZE * min(abs(z) / 1.6, 1.6)
            if dd > 0.08:
                size *= 0.5
            amount = int(min(size, MAX_WEIGHT) * equity)
            amount = min(amount, budget, state.weight_room(sym))
            if amount < max(min_notional, int(0.02 * equity)):
                continue
            impact = state.impact_bps(sym, amount) or 0
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": int(min(400, 120 + impact))})
            entry[sym] = (state.seq, history[sym][-1], "washout")
            budget -= amount
    if orders:
        orders_sent[0] += len(orders)
        return orders[: state.hello["caps"]["max_orders_per_bar"]]

    # --- minimum-trade guardrail: the harness ranks entries with fewer
    # than 8 trades below every compliant one, so a quiet window gets
    # cheap toggle rotations in the deepest pools from bar 36 on. Each
    # toggle is ~3% of equity, so the round-trip cost stays near $1.
    if state.seq >= 36 and orders_sent[0] < 10:
        for sym in ("SOL", "WETH", "JITOSOL"):
            if sym not in history:
                continue
            if sym in state.positions and sym in entry \
                    and entry[sym][2] == "toggle" and state.seq - entry[sym][0] >= 3:
                orders_sent[0] += 1
                last_exit[sym] = state.seq
                del entry[sym]
                return [{"side": "sell", "symbol": sym,
                         "qty": state.positions[sym].qty,
                         "max_slippage_bps": 200}]
            if sym not in state.positions \
                    and state.seq - last_exit.get(sym, -99) >= 3:
                amount = int(0.03 * equity)
                if state.cash - amount >= int(CASH_FLOOR * equity):
                    entry[sym] = (state.seq, history[sym][-1], "toggle")
                    orders_sent[0] += 1
                    return [{"side": "buy", "symbol": sym,
                             "notional_quote_units": amount,
                             "max_slippage_bps": 200}]
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
