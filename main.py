"""Drawdown-controlled momentum scalp bot for the 6-hour Solana memecoin paper sprint.

Strategy, in one paragraph: two entry modes. (1) Momentum: only buy a memecoin
that is already moving — a mature curve (past its first bundled-launch
seconds) whose recent tape shows real buy pressure from several distinct
wallets, a rising price sitting near its window high, and inflow that is still
accelerating. The first buy is small; the bot adds once, into strength only.
(2) Early snipe: a coin in its first seconds with fresh buy pressure from
several wallets gets one small buy and a fast exit — it either pops or dies.
Every position carries a hard stop-loss, a partial take-profit, a trailing stop
once it is up, a fade exit when the tape turns against it, and a hard time
limit; snipes exit faster than momentum positions. A portfolio-level drawdown
brake sits above all of it: past 10% drawdown from the equity peak the bot
stops opening new trades, past 20% it flattens everything and waits for
recovery, and below 7 SOL of equity it stops trading for the rest of the run.
That is what keeps the 50% max-drawdown guardrail out of reach while the bot
still turns over enough coins to clear the 20-coin round-trip bar.

Deterministic by construction: no clock, no environment reads, no unseeded
randomness; every decision iterates insertion-ordered dicts fed by the batch
stream, so two runs produce byte-identical action logs.

The bot speaks agent-fun/replay/v2 through the kit's Python shim in vendor/.
It reads one hello message, then answers every batch with its orders for that
slot, and stops at done. A batch here is one slot of replayed chain data; the
orders it returns are the batch's buy/sell instructions to the harness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry: the tape window and the momentum bar ---------------------------
WINDOW_SLOTS = 120        # lookback for the entry tape, in slots (~48 s)
MIN_AGE_SLOTS = 40        # slots since CreateEvent before an entry is allowed
MIN_NET_SOL = 0.50        # net buy SOL (buys minus sells) over the window
MIN_BUYS = 6              # buy trades in the window
MIN_BUYERS = 5            # distinct buying wallets in the window
MIN_RISE = 0.10           # price now vs window start, at least +10%
MAX_RISE = 0.60           # ... but not more than +60% (already ran too far)
NEAR_HIGH = 0.92          # price now at least 92% of the window high
ACCEL = 1.20              # newer-half net inflow at least 1.2x the older half
MAX_BUYER_SHARE = 0.60    # largest single wallet's share of window buy SOL
MIN_REAL_SOL = 0.30       # curve real SOL bounds at entry
MAX_REAL_SOL = 80.0
MIN_BUY_SOL = 0.02        # smallest buy worth sending (also the size-cap floor)

# --- sizing ------------------------------------------------------------------
FIRST_BUY_SOL = 0.08      # first buy of a momentum position
ADD_BUY_SOL = 0.08        # one pyramid add, into strength only
MAX_STAKE_SOL = 0.16      # most SOL into one momentum position in total
SNIPE_BUY_SOL = 0.03      # one early-snipe buy (no pyramid on snipes)
PYRAMID_RISE = 1.05       # add only once the price is 5% above the last buy
BUY_SLIPPAGE_BPS = 500    # buys tolerate 5% slippage; sells go out wide open
SELL_SLIPPAGE_BPS = 10_000

# --- early-snipe entry: catch a coin in its first seconds -------------------
SNIPE_MIN_AGE = 4         # slots since CreateEvent
SNIPE_MAX_AGE = 40
SNIPE_MIN_NET_SOL = 0.30  # net buy SOL since creation (strict: only the strongest)
SNIPE_MIN_BUYS = 4
SNIPE_MIN_BUYERS = 4
SNIPE_MIN_RISE = 0.05
SNIPE_NEAR_HIGH = 0.97
SNIPE_MAX_BUYER_SHARE = 0.70

# --- exits -------------------------------------------------------------------
STOP_LOSS = 0.88          # sell all when mark value falls to 88% of cost
PARTIAL_AT = 1.30         # sell half the tokens at +30%
TRAIL_ARM = 1.15          # trailing stop arms once value reaches +15%
TRAIL_GIVEBACK = 0.90     # ... then sell all on a 10% pullback from the peak
FADE_NET_SOL = -0.50      # exit a losing position when recent net flow is this
FADE_WINDOW_SLOTS = 60
MAX_HOLD_SLOTS = 900      # hard time limit (~6 min); extended while up big
MAX_HOLD_EXTENDED = 1800
HOLD_IF_UP = 1.40         # extension applies while value is at least +40%
# Snipes exit faster: they are small, early, and either pop or die.
SNIPE_STOP_LOSS = 0.90
SNIPE_PARTIAL_AT = 1.20
SNIPE_TRAIL_ARM = 1.10
SNIPE_TRAIL_GIVEBACK = 0.93
SNIPE_MAX_HOLD_SLOTS = 300

# --- portfolio drawdown brake ------------------------------------------------
DD_HALT_NEW = 0.10        # past 10% drawdown from the equity peak: no new buys
DD_FLATTEN = 0.20         # past 20%: flatten every position, wait for recovery
DD_RECOVER = 0.05         # resume buying once drawdown is back under 5%
EQUITY_FLOOR_SOL = 7.0    # below 7 SOL of equity: stop trading for the run

# --- guardrail pacing --------------------------------------------------------
COOLDOWN_SLOTS = 300      # slots to wait after an exit before re-entering a coin
MAX_ENTRIES_PER_COIN = 2
RELAX_AFTER_BATCHES = 1200  # if still short of 20 round-trip coins by then,
MIN_NET_SOL_RELAXED = 0.15  # relax the momentum bar so the guardrail is met
MIN_RISE_RELAXED = 0.03


class Tape:
    """The recent trade tape of one curve, kept as a short rolling window."""

    __slots__ = ("created_slot", "create_price", "trades")

    def __init__(self, created_slot, create_price):
        self.created_slot = created_slot
        self.create_price = create_price
        # Each trade: (slot, price_sol_per_token, is_buy, sol_lamports, user).
        self.trades = []


class Position:
    """What the bot remembers about a position it opened."""

    __slots__ = ("entry_slot", "last_buy_price", "invested", "peak_value",
                 "partial_taken", "entries", "snipe")

    def __init__(self, entry_slot, last_buy_price, invested, snipe=False):
        self.entry_slot = entry_slot
        self.last_buy_price = last_buy_price
        self.invested = invested          # lamports spent on buys so far
        self.peak_value = 0               # best mark value seen, lamports
        self.partial_taken = False
        self.entries = 1
        self.snipe = snipe                # snipes exit faster (see SNIPE_*)

    def exit_params(self):
        if self.snipe:
            return (SNIPE_STOP_LOSS, SNIPE_PARTIAL_AT, SNIPE_TRAIL_ARM,
                    SNIPE_TRAIL_GIVEBACK, SNIPE_MAX_HOLD_SLOTS, 0, 0.0)
        return (STOP_LOSS, PARTIAL_AT, TRAIL_ARM, TRAIL_GIVEBACK,
                MAX_HOLD_SLOTS, MAX_HOLD_EXTENDED, HOLD_IF_UP)


class Bot:
    """State for one run. All of it is rebuilt from the batch stream."""

    def __init__(self):
        self.tapes = {}          # mint -> Tape, first-seen order
        self.positions = {}      # mint -> Position, for mints we hold
        self.cooldown_until = {}  # mint -> slot before which no re-entry
        self.entries_used = {}   # mint -> number of entries opened
        self.bought = set()      # mints with a filled buy (round-trip tracking)
        self.round_trips = set()  # mints with a filled buy AND a filled sell
        self.batches = 0
        self.peak_equity = 10 * LAMPORTS_PER_SOL  # 10 SOL starting capital
        self.flattened = False   # drawdown brake latched: flatten done, wait
        self.stopped = False     # equity floor hit: no more trading at all

    # -- tape -----------------------------------------------------------------
    def fold_events(self, batch):
        slot = batch["slot"]
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                price = self._price(int(e["virtual_quote_reserves"]),
                                    int(e["virtual_token_reserves"]))
                self.tapes[mint] = Tape(e["slot"], price)
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = Tape(e["slot"], 0.0)
                    self.tapes[mint] = tape
                price = self._price(int(e["virtual_quote_reserves"]),
                                    int(e["virtual_token_reserves"]))
                tape.trades.append((e["slot"], price, bool(e["is_buy"]),
                                    int(e["sol_amount"]), e["user"]))
                if len(tape.trades) > 400:
                    del tape.trades[: len(tape.trades) - 400]
            else:  # CompleteEvent: curve is done; drop its tape.
                self.tapes.pop(mint, None)

    @staticmethod
    def _price(vq, vt):
        return (vq / vt) if vt > 0 else 0.0

    def window_stats(self, tape, now_slot):
        """Net flow, buyers and price shape over the entry window."""
        start = now_slot - WINDOW_SLOTS
        mid = now_slot - WINDOW_SLOTS // 2
        buy_sol = 0
        sell_sol = 0
        net_new = 0
        net_old = 0
        n_buys = 0
        buyers = {}
        first_price = tape.create_price
        high = 0.0
        last_price = 0.0
        for (slot, price, is_buy, sol, user) in tape.trades:
            if slot < start:
                continue
            if first_price == 0.0:
                first_price = price
            if price > high:
                high = price
            last_price = price
            signed = sol if is_buy else -sol
            if slot >= mid:
                net_new += signed
            else:
                net_old += signed
            if is_buy:
                buy_sol += sol
                n_buys += 1
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
        if last_price == 0.0:
            return None
        top_buyer = 0
        for v in buyers.values():
            if v > top_buyer:
                top_buyer = v
        return {
            "net_sol": (buy_sol - sell_sol) / LAMPORTS_PER_SOL,
            "buy_sol": buy_sol / LAMPORTS_PER_SOL,
            "n_buys": n_buys,
            "n_buyers": len(buyers),
            "top_share": (top_buyer / buy_sol) if buy_sol > 0 else 0.0,
            "accel": (net_new / net_old) if net_old > 0 else (99.0 if net_new > 0 else 0.0),
            "first_price": first_price,
            "last_price": last_price,
            "high": high if high > 0 else last_price,
        }

    def fade_stats(self, tape, now_slot):
        """Net SOL over the short fade window (for exits)."""
        start = now_slot - FADE_WINDOW_SLOTS
        net = 0
        for (slot, _price, is_buy, sol, _user) in tape.trades:
            if slot < start:
                continue
            net += sol if is_buy else -sol
        return net / LAMPORTS_PER_SOL

    # -- portfolio ------------------------------------------------------------
    def mark_price(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return 0.0
        return self._price(curve.virtual_quote_reserves,
                           curve.virtual_token_reserves)

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            price = self.mark_price(state, mint)
            if price > 0:
                total += int(holding.token_amount * price)
            else:
                total += holding.cost_lamports
        return total

    # -- main decision ----------------------------------------------------------
    def on_batch(self, state, batch):
        self.batches += 1
        slot = batch["slot"]
        self.fold_events(batch)
        self._fold_fills(batch)

        orders = []
        caps = state.hello["caps"]
        tx_fee = state.tx_fee_lamports()

        # Portfolio drawdown brake: update the equity peak, then decide the mode.
        eq = self.equity(state)
        if eq > self.peak_equity:
            self.peak_equity = eq
        drawdown = (self.peak_equity - eq) / self.peak_equity if self.peak_equity > 0 else 0.0
        if eq < int(EQUITY_FLOOR_SOL * LAMPORTS_PER_SOL):
            self.stopped = True
        halt_new = self.stopped or drawdown > DD_HALT_NEW or self.flattened
        if self.flattened and drawdown < DD_RECOVER:
            self.flattened = False
            halt_new = False

        # 1) Exits first: every held position is re-checked against its stops.
        orders.extend(self._exits(state, batch, drawdown, tx_fee))

        # 2) Flatten on a deep drawdown: sell everything still held.
        if drawdown > DD_FLATTEN and not self.stopped:
            self.flattened = True
            for mint, holding in state.positions.items():
                if self._has_pending_sell(state, mint):
                    continue
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self._mark_exit(mint, slot)

        # 3) Entries: only coins that traded in this batch, in batch order.
        if not halt_new and len(orders) < caps["max_orders_per_batch"]:
            orders.extend(self._entries(state, batch, tx_fee))

        return orders

    def _fold_fills(self, batch):
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            mint = f["mint"]
            if f["side"] == "buy":
                self.bought.add(mint)
            elif f["side"] == "sell" and mint in self.bought:
                self.round_trips.add(mint)

    def _has_pending_sell(self, state, mint):
        for p in state.pending.values():
            if p.order["side"] == "sell" and p.order["mint"] == mint:
                return True
        return False

    def _has_pending_buy(self, state, mint):
        for p in state.pending.values():
            if p.order["side"] == "buy" and p.order["mint"] == mint:
                return True
        return False

    def _mark_exit(self, mint, slot):
        self.positions.pop(mint, None)
        self.cooldown_until[mint] = slot + COOLDOWN_SLOTS

    # -- exits ------------------------------------------------------------------
    def _exits(self, state, batch, drawdown, tx_fee):
        slot = batch["slot"]
        orders = []
        caps = state.hello["caps"]
        for mint, holding in state.positions.items():
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if self._has_pending_sell(state, mint):
                continue
            price = self.mark_price(state, mint)
            if price <= 0:
                continue
            cost = holding.cost_lamports
            if cost <= 0:
                continue
            value = int(holding.token_amount * price)
            ratio = value / cost
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(slot, price, cost)
                self.positions[mint] = pos
            if value > pos.peak_value:
                pos.peak_value = value
            held_slots = slot - pos.entry_slot
            stop_loss, partial_at, trail_arm, giveback, max_hold, max_hold_ext, hold_if_up = pos.exit_params()

            sell_all = False
            reason = ""
            if ratio <= stop_loss:
                sell_all, reason = True, "stop-loss"
            elif pos.peak_value > 0 and ratio >= trail_arm and value <= giveback * pos.peak_value:
                sell_all, reason = True, "trailing-stop"
            elif held_slots >= max_hold:
                if ratio < hold_if_up or held_slots >= max_hold_ext:
                    sell_all, reason = True, "time-limit"
            if not sell_all:
                tape = self.tapes.get(mint)
                if tape is not None and ratio < 1.0 and self.fade_stats(tape, slot) < FADE_NET_SOL:
                    sell_all, reason = True, "fade"

            if sell_all:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self._mark_exit(mint, slot)
                continue

            # Partial take-profit: sell half once, at the position's level.
            if not pos.partial_taken and ratio >= partial_at and holding.token_amount > 1:
                half = holding.token_amount // 2
                if half > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": half,
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    pos.partial_taken = True
        return orders

    # -- entries ----------------------------------------------------------------
    def _entries(self, state, batch, tx_fee):
        slot = batch["slot"]
        caps = state.hello["caps"]
        orders = []
        free = state.free_cash_lamports()
        open_slots = caps["max_open_positions"] - state.committed_position_count()

        # Relax the momentum bar late in the run if the 20-coin guardrail lags.
        min_net = MIN_NET_SOL
        min_rise = MIN_RISE
        if self.batches > RELAX_AFTER_BATCHES and len(self.round_trips) < 20:
            min_net = MIN_NET_SOL_RELAXED
            min_rise = MIN_RISE_RELAXED

        seen = set()
        for e in batch["events"]:
            if len(orders) >= caps["max_orders_per_batch"] or open_slots <= 0:
                break
            mint = e["mint"]
            if mint in seen:
                continue
            seen.add(mint)
            if mint in state.positions or self._has_pending_buy(state, mint):
                # Pyramid into strength on a coin we already hold.
                spent = self._maybe_pyramid(state, batch, mint, orders, free, tx_fee)
                free -= spent
                continue
            if self.entries_used.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
                continue
            if self.cooldown_until.get(mint, 0) > slot:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            age = slot - tape.created_slot
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            # Young coins go through the early-snipe path; mature ones through
            # the momentum path below.
            if age < MIN_AGE_SLOTS:
                spent = self._try_snipe(state, batch, mint, tape, age, orders, free, tx_fee)
                free -= spent
                if spent > 0:
                    open_slots -= 1
                continue
            real_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            stats = self.window_stats(tape, slot)
            if stats is None:
                continue
            if stats["net_sol"] < min_net or stats["n_buys"] < MIN_BUYS:
                continue
            if stats["n_buyers"] < MIN_BUYERS or stats["top_share"] > MAX_BUYER_SHARE:
                continue
            if stats["accel"] < ACCEL:
                continue
            rise = stats["last_price"] / stats["first_price"] - 1.0 if stats["first_price"] > 0 else 0.0
            if rise < min_rise or rise > MAX_RISE:
                continue
            if stats["last_price"] < NEAR_HIGH * stats["high"]:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(FIRST_BUY_SOL * LAMPORTS_PER_SOL))
            if amount < int(MIN_BUY_SOL * LAMPORTS_PER_SOL):
                continue
            if free < amount + tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx_fee
            open_slots -= 1
            self.entries_used[mint] = self.entries_used.get(mint, 0) + 1
            price = self.mark_price(state, mint)
            self.positions[mint] = Position(slot, price, amount)
        return orders

    def _try_snipe(self, state, batch, mint, tape, age, orders, free, tx_fee):
        """Early-snipe entry: a coin in its first seconds with fresh buy pressure.

        Returns the lamports committed (0 when no buy was sent).
        """
        slot = batch["slot"]
        if age < SNIPE_MIN_AGE or age > SNIPE_MAX_AGE:
            return 0
        if self.entries_used.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
            return 0
        if self.cooldown_until.get(mint, 0) > slot:
            return 0
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        real_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return 0
        stats = self.window_stats(tape, slot)
        if stats is None:
            return 0
        if stats["net_sol"] < SNIPE_MIN_NET_SOL or stats["n_buys"] < SNIPE_MIN_BUYS:
            return 0
        if stats["n_buyers"] < SNIPE_MIN_BUYERS or stats["top_share"] > SNIPE_MAX_BUYER_SHARE:
            return 0
        rise = stats["last_price"] / stats["first_price"] - 1.0 if stats["first_price"] > 0 else 0.0
        if rise < SNIPE_MIN_RISE:
            return 0
        if stats["last_price"] < SNIPE_NEAR_HIGH * stats["high"]:
            return 0
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(SNIPE_BUY_SOL * LAMPORTS_PER_SOL))
        if amount < int(MIN_BUY_SOL * LAMPORTS_PER_SOL):
            return 0
        if free < amount + tx_fee:
            return 0
        if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
            return 0
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        self.entries_used[mint] = self.entries_used.get(mint, 0) + 1
        price = self.mark_price(state, mint)
        self.positions[mint] = Position(slot, price, amount, snipe=True)
        return amount + tx_fee

    def _maybe_pyramid(self, state, batch, mint, orders, free, tx_fee):
        """Add once to a held position, only while the price is above the last buy.

        Returns the lamports committed (0 when no add was sent).
        """
        slot = batch["slot"]
        pos = self.positions.get(mint)
        if pos is None or pos.snipe:
            return 0
        if pos.invested >= int(MAX_STAKE_SOL * LAMPORTS_PER_SOL):
            return 0
        if self._has_pending_buy(state, mint):
            return 0
        price = self.mark_price(state, mint)
        if price <= 0 or price < PYRAMID_RISE * pos.last_buy_price:
            return 0
        tape = self.tapes.get(mint)
        if tape is not None and self.fade_stats(tape, slot) < 0:
            return 0
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(ADD_BUY_SOL * LAMPORTS_PER_SOL),
                     int(MAX_STAKE_SOL * LAMPORTS_PER_SOL) - pos.invested)
        if amount < int(MIN_BUY_SOL * LAMPORTS_PER_SOL):
            return 0
        if free < amount + tx_fee:
            return 0
        if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
            return 0
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pos.invested += amount
        pos.last_buy_price = price
        return amount + tx_fee


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


def on_done(state, done):
    cash = state.cash / LAMPORTS_PER_SOL
    pnl = (state.cash - int(state.hello["capital"]["lamports"])) / LAMPORTS_PER_SOL
    n_positions = len(state.positions)
    print(f"[bot] done: cash {cash:.4f} SOL, raw cash PnL {pnl:+.4f} SOL, "
          f"open positions {n_positions}, round-trip coins {len(BOT.round_trips)}, "
          f"batches {BOT.batches}", file=sys.stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
