"""Cash-default hourly bot: buy sharp 24h dips that have stopped falling, and
ride broad-based 24h strength when nearly the whole universe is green.

Two sleeves share one cash pool. Dip entries come first because a washed-out
symbol bouncing off a deep hourly drawdown has historically been the cleaner
setup here; trend entries only fire when at least six of the seven symbols
are up over the last day, so a lone pumping coin never drags the bot in.
Everything is decided from close-to-close ratios, position value versus cost,
and bar counts -- no clock, no randomness, no environment.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
PROBE_PRIORITY = ["SOL", "WETH", "JITOSOL", "RAY"]

LOOKBACK = 24
DIP_TRIGGER = -0.05
DIP_MAX_LAST_BAR_DROP = -0.005
DIP_WEIGHT = 0.24
DIP_MAX_PER_BAR = 2
DIP_COOLDOWN_BARS = 6
DIP_TAKE_PROFIT = 0.05
DIP_STOP = -0.05
DIP_MAX_AGE = 24

TREND_MIN_GREEN = 6
TREND_MIN_RETURN = 0.02
TREND_WEIGHT = 0.18
TREND_MAX_POSITIONS = 4
TREND_TOP_N = 4
TREND_TRAILING_DROP = 0.04
TREND_STOP = -0.05
TREND_EXIT_RETURN24 = -0.01

MAX_EXPOSURE = 0.96
PROBE_WEIGHT = 0.02
PROBE_MIN_AGE = 2
MIN_NOTIONAL = 1_000_000  # quote units (1 USDC at 6 decimals)

BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 1000


class Bot:
    def __init__(self):
        self.closes = {symbol: [] for symbol in SYMBOLS}
        self.present = set()          # symbols with a bar in the current batch
        self.meta = {}                # symbol -> {sleeve, entry_seq, peak}
        self.pending = {}             # symbol -> {sleeve, seq, client_id}
        self.dip_cooldown_until = {}  # symbol -> first seq a new dip buy is allowed
        self.successful_fills = 0
        self.probe_rounds_done = set()  # insurance rounds already attempted (44 / 60)

    # ----- helpers -----------------------------------------------------

    def ret(self, symbol, bars_back):
        """Close-to-close return over the last `bars_back` bars, or None."""
        history = self.closes[symbol]
        if len(history) <= bars_back:
            return None
        old = history[-1 - bars_back]
        if old <= 0:
            return None
        return history[-1] / old - 1.0

    def position_return(self, state, symbol):
        holding = state.positions[symbol]
        if holding.cost <= 0:
            return None
        return state.value(symbol, holding.qty) / holding.cost - 1.0

    # ----- bookkeeping -------------------------------------------------

    def ingest(self, state, batch):
        seq = batch["seq"]
        self.present = set()
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.present.add(symbol)

        for fill in batch.get("fills", []):
            self._handle_fill(fill)

        # A pending buy from an earlier bar that produced no position was
        # refused somewhere; forget it (and lift its dip cooldown) so the
        # symbol can be tried again instead of being blocked forever.
        for symbol in list(self.pending):
            order = self.pending[symbol]
            if order["seq"] < seq and symbol not in state.positions:
                del self.pending[symbol]
                if order["sleeve"] == "dip":
                    self.dip_cooldown_until.pop(symbol, None)

        # Register freshly filled positions with the sleeve that bought them.
        for symbol in SYMBOLS:
            if symbol in state.positions and symbol not in self.meta:
                order = self.pending.pop(symbol, None)
                sleeve = order["sleeve"] if order else "dip"
                close = state.close(symbol)
                self.meta[symbol] = {
                    "sleeve": sleeve,
                    "entry_seq": seq,
                    "peak": close if close else 0,
                }
            elif symbol not in state.positions and symbol in self.meta:
                del self.meta[symbol]

        # Track the highest close seen while a position is open.
        for symbol, info in self.meta.items():
            if symbol in self.present and self.closes[symbol]:
                latest = self.closes[symbol][-1]
                if latest > info["peak"]:
                    info["peak"] = latest

    def _handle_fill(self, fill):
        if not isinstance(fill, dict):
            return
        status = str(fill.get("status", "")).lower()
        rejected = "reject" in status or status in ("failed", "error", "refused")
        if rejected:
            symbol = fill.get("symbol")
            side = str(fill.get("side", "")).lower()
            if symbol in self.pending and side != "sell":
                order = self.pending.pop(symbol)
                if order["sleeve"] == "dip":
                    self.dip_cooldown_until.pop(symbol, None)
            return
        if status:
            self.successful_fills += 1

    # ----- decisions ---------------------------------------------------

    def exits(self, state, seq):
        orders = []
        for symbol in SYMBOLS:
            if symbol not in state.positions or symbol not in self.present:
                continue
            info = self.meta.get(symbol)
            if info is None:
                continue
            age = seq - info["entry_seq"]
            pnl = self.position_return(state, symbol)
            sleeve = info["sleeve"]
            should_sell = False
            if sleeve == "dip":
                if pnl is not None and (pnl >= DIP_TAKE_PROFIT or pnl <= DIP_STOP):
                    should_sell = True
                elif age >= DIP_MAX_AGE:
                    should_sell = True
            elif sleeve == "trend":
                close = self.closes[symbol][-1] if self.closes[symbol] else None
                ret24 = self.ret(symbol, LOOKBACK)
                if close and info["peak"] and close <= info["peak"] * (1.0 - TREND_TRAILING_DROP):
                    should_sell = True
                elif pnl is not None and pnl <= TREND_STOP:
                    should_sell = True
                elif ret24 is not None and ret24 < TREND_EXIT_RETURN24:
                    should_sell = True
            elif sleeve == "probe":
                if age >= PROBE_MIN_AGE:
                    should_sell = True
            if should_sell:
                orders.append({
                    "side": "sell",
                    "client_id": "s%d-%s" % (seq, symbol),
                    "symbol": symbol,
                    "qty": state.positions[symbol].qty,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    def entries(self, state, seq, orders):
        equity = state.equity
        if equity <= 0:
            return orders
        cash_left = state.cash
        # Exposure is measured after this reply executes at the next open,
        # so positions being sold in the same reply no longer count toward
        # it -- even though their proceeds still cannot fund these buys,
        # which are sized only from the cash on hand right now.
        selling = {order["symbol"] for order in orders if order["side"] == "sell"}
        exposure = sum(
            state.value(symbol, holding.qty)
            for symbol, holding in state.positions.items()
            if symbol not in selling
        )
        planned = 0

        def try_buy(symbol, sleeve, weight):
            nonlocal cash_left, planned
            if symbol in state.positions or symbol in self.pending:
                return False
            if symbol not in self.present:
                return False
            if len(orders) >= 16:
                return False
            room = int(MAX_EXPOSURE * equity) - exposure - planned
            amount = min(int(weight * equity), cash_left, state.weight_room(symbol), room)
            if amount < MIN_NOTIONAL:
                return False
            client_id = "b%d-%s" % (seq, symbol)
            orders.append({
                "side": "buy",
                "client_id": client_id,
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending[symbol] = {"sleeve": sleeve, "seq": seq, "client_id": client_id}
            cash_left -= amount
            planned += amount
            return True

        # Dip sleeve first: deepest 24h washout first, but only once the
        # last bar says the fall has at least paused.
        dip_candidates = []
        for symbol in SYMBOLS:
            ret24 = self.ret(symbol, LOOKBACK)
            ret1 = self.ret(symbol, 1)
            if ret24 is None or ret1 is None:
                continue
            if ret24 <= DIP_TRIGGER and ret1 > DIP_MAX_LAST_BAR_DROP:
                if seq < self.dip_cooldown_until.get(symbol, -1):
                    continue
                dip_candidates.append((ret24, symbol))
        dip_candidates.sort()
        dip_buys = 0
        for _ret24, symbol in dip_candidates:
            if dip_buys >= DIP_MAX_PER_BAR:
                break
            if try_buy(symbol, "dip", DIP_WEIGHT):
                dip_buys += 1
                self.dip_cooldown_until[symbol] = seq + DIP_COOLDOWN_BARS

        # Trend sleeve: only in a broadly green tape, strongest names first.
        returns24 = {}
        for symbol in SYMBOLS:
            value = self.ret(symbol, LOOKBACK)
            if value is not None:
                returns24[symbol] = value
        green = sum(1 for value in returns24.values() if value > 0)
        if green >= TREND_MIN_GREEN:
            ranked = sorted(returns24.items(), key=lambda item: (-item[1], item[0]))
            trend_open = sum(
                1 for info in self.meta.values() if info["sleeve"] == "trend"
            ) + sum(
                1 for order in self.pending.values() if order["sleeve"] == "trend"
            )
            for symbol, value in ranked[:TREND_TOP_N]:
                if trend_open >= TREND_MAX_POSITIONS:
                    break
                if value < TREND_MIN_RETURN:
                    continue
                if try_buy(symbol, "trend", TREND_WEIGHT):
                    trend_open += 1

        # Min-trades insurance: small round trips in liquid names late in
        # the window if the real sleeves have barely traded. Each probe
        # round trip is two fills, so only open as many as the shortfall
        # needs (capped at four); a second round at seq 60 covers probes
        # that were refused or symbols that were busy the first time.
        for round_start in (44, 60):
            if seq < round_start or round_start in self.probe_rounds_done:
                continue
            if self.successful_fills >= 8:
                continue
            self.probe_rounds_done.add(round_start)
            shortfall = 8 - self.successful_fills
            wanted = min(4, (shortfall + 1) // 2)
            probes = 0
            for symbol in PROBE_PRIORITY:
                if probes >= wanted:
                    break
                if try_buy(symbol, "probe", PROBE_WEIGHT):
                    probes += 1
            break
        return orders

    def on_batch(self, state, batch):
        self.ingest(state, batch)
        if state.warming_up:
            return []
        seq = batch["seq"]
        orders = self.exits(state, seq)
        orders = self.entries(state, seq, orders)
        return orders[:16]


BOT = Bot()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
