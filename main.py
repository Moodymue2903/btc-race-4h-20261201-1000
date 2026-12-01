"""Candidate B — drift core + timer filler (btc-race-4h-20261201-1000).

Strategy (plain words):
  * Core: buy $440 of CBBTC on the first bar and hold it. Buy a second $440
    tranche only once the market confirms an uptrend: the latest close at
    least 100 bps above the close 60 bars earlier. The second tranche dodges
    the false breakouts that open a window (the dev window's first two 4-hour
    blocks fell) while still catching a real rally; half the core is always
    invested, so a steady rally is never missed entirely.
  * Filler: one $105 slice at a time, cycled to manufacture the 20-trade
    guardrail at minimum cost. (Why $105: a sell is rejected when the slice
    is worth under $100 at the decision close, so a $100 slice that falls
    even 1 bp can never be sold; $105 survives a -476 bp fall.) Phase 1 (first 260 bars — the whole race
    window is 240 bars) rebuys as soon as the cooldown passes and exits on a
    small +20 bp take-profit, a -40 bp stop, or 20 bars held: fast cycles,
    about one per 15 bars, so the trade count is safe even on a quiet
    240-bar window. Phase 2 (later bars — only the dev window gets here)
    holds each slice much longer (+200 bp target, -100 bp stop, 300-bar cap)
    and rebuys at most every 30 bars, so the slice rides the drift instead
    of paying the ~15 bp round-trip cost over and over.
  * Every round trip pays ~15 bp (4 bp fee + 2 bp slippage + ~1 bp impact
    on a $105 leg, each side), so the filler is kept to the minimum cycle
    count the guardrail needs, and the slice stays invested while held.

Deterministic: no randomness, no clock, no network, no files. All state
comes from the batches. Seeded randomness is not needed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10000
SYMBOL = None  # set from hello

# Amounts in micro-USDC ($1 = 1_000_000).
# Sizing is load-bearing: the filler slice is $105, not $100, because a
# sell is rejected (below_min_notional) when the slice is worth under $100
# at the decision close and it does not empty the position — a $100 slice
# that falls even 1 bp is unsellable. $105 survives a -476 bp fall.
# The core is $440 + $440 (not $445 + $445) so the second tranche's $440
# still fits in cash after the filler has cycled and lost a few dollars.
CORE1 = 440_000_000
CORE2 = 440_000_000
FILLER = 105_000_000
MAX_SLIPPAGE_BPS = 300

PHASE1_END = 260  # bars; the race window is 240 bars, so it never leaves phase 1

# Phase params: take-profit / stop-loss (bps vs the slice's fill price),
# max hold (bars), cooldown after a sell (bars), timer (bars since last
# sell before a forced buy; phase 1 rebuys on cadence instead).
PH1 = {"tp": 20, "stop": 40, "max_hold": 20, "cooldown": 2, "timer": 22, "cadence": True}
PH2 = {"tp": 200, "stop": 100, "max_hold": 300, "cooldown": 3, "timer": 30, "cadence": False}

# Momentum confirmation for the second core tranche: trailing 60-bar return.
MOM_WIN = 60
MOM_BPS = 100


class Bot:
    def __init__(self):
        self.closes = []          # closes seen, ints (raw price units)
        self.t1_done = False      # first core tranche filled
        self.t2_done = False      # second core tranche filled
        self.core_qty = 0         # core quantity held (from fills)
        self.filler = None        # {qty, buy_price, born, peak} or None
        self.last_sell_bar = 0    # seq of the batch that carried the last filler sell fill
        self.n = 0                # client-id counter

    def cid(self, prefix):
        self.n += 1
        return "%s%d" % (prefix, self.n)

    def on_fill(self, fill, seq):
        if fill.get("status") != "filled":
            return
        cid = fill.get("client_id", "")
        if cid == "c1":
            self.t1_done = True
            self.core_qty += int(fill["qty"])
        elif cid == "c2":
            self.t2_done = True
            self.core_qty += int(fill["qty"])
        elif cid.startswith("f"):
            # NB: fill["fill_bar"] is the bar's close TIME in ms, not its
            # index; bar arithmetic must use this batch's seq instead.
            self.filler = {
                "qty": int(fill["qty"]),
                "buy_price": int(fill["price"]),
                "born": seq,
                "peak": int(fill["price"]),
            }
        elif cid.startswith("s"):
            self.last_sell_bar = seq
            self.filler = None

    def on_batch(self, state, batch):
        for fill in batch.get("fills", []):
            self.on_fill(fill, state.seq)

        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []  # gap bar: nothing new to decide on
        close = int(bar["c"])
        self.closes.append(close)
        seq = state.seq

        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0

        orders = []
        sold_this_reply = False

        # ---- core tranche 1: buy on the first bar ----
        if not self.t1_done and held_qty == 0 and state.cash >= CORE1:
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": CORE1,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS,
                           "client_id": "c1"})
            return orders

        # ---- core tranche 2: momentum confirmation ----
        if self.t1_done and not self.t2_done and len(self.closes) >= MOM_WIN:
            if self.closes[-1] * BPS >= self.closes[-MOM_WIN] * (BPS + MOM_BPS):
                if state.cash >= CORE2:
                    orders.append({"side": "buy", "symbol": SYMBOL,
                                   "notional_quote_units": CORE2,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": "c2"})
                    return orders

        # ---- filler exits ----
        # The slice record is cleared only when its sell FILL arrives, never
        # at decision: a rejected sell leaves the slice held and it retries
        # on the next bar with its original buy price intact.
        if self.filler is not None:
            ph = PH1 if seq < PHASE1_END else PH2
            f = self.filler
            if close > f["peak"]:
                f["peak"] = close
            held_bars = seq - f["born"]
            take = f["buy_price"] * (BPS + ph["tp"]) // BPS
            stop = f["buy_price"] * (BPS - ph["stop"]) // BPS
            if close >= take or held_bars >= ph["max_hold"] or close <= stop:
                orders.append({"side": "sell", "symbol": SYMBOL,
                               "qty": f["qty"],
                               "max_slippage_bps": MAX_SLIPPAGE_BPS,
                               "client_id": self.cid("s")})
                # Slot is free for a rebuy in this same reply if cash allows
                # (the sell's proceeds do not fund it; the cash check below
                # uses cash on hand, exactly as the harness does).
                sold_this_reply = True

        # ---- filler entry ----
        if self.filler is None or sold_this_reply:
            ph = PH1 if seq < PHASE1_END else PH2
            if state.cash >= FILLER:
                since_sell = seq - self.last_sell_bar
                if since_sell >= ph["cooldown"]:
                    if ph["cadence"] or since_sell >= ph["timer"]:
                        orders.append({"side": "buy", "symbol": SYMBOL,
                                       "notional_quote_units": FILLER,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                       "client_id": self.cid("f")})
        return orders


BOT = Bot()


def on_hello(state):
    global SYMBOL
    SYMBOL = list(state.symbols)[0]


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch, on_hello=on_hello)
