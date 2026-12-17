"""Pump.fun 6H Paper Trading Sprint: fast recycling momentum desk.

Each coin gets a small book of its last few batches. A book remembers how many buys and
sells hit the curve, which wallets bought, and where the real SOL reserves stood. The desk
buys a coin only when its book shows rising reserves over two batches with several
distinct buyers behind the move, ranks every qualifying coin by that growth, and fills the
five slots with the strongest names first.

Positions leave quickly: a 25 percent take profit, a 12 percent stop, a short time limit
or a stagnation check, whichever comes first. The freed slot is offered to the next best
candidate on the same batch, so the desk keeps turning over instead of sitting in dead
coins.

Paper money only. No clock, no network, no random source.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = makefun_bot.BPS

STAKE_LAMPORTS = SOL // 50
MIN_STAKE_LAMPORTS = SOL // 80
SLIPPAGE_BPS = 10_000

TAKE_PROFIT_BPS = 2_800
STOP_LOSS_BPS = 1_000
TIME_LIMIT_SLOTS = 2_000
STAGNANT_SLOTS = 500
STAGNANT_MIN_BPS = 300
COOLDOWN_SLOTS = 300

MIN_RESERVES = 2 * SOL
MIN_BATCHES = 3
MIN_AGE_SLOTS = 6
MAX_AGE_SLOTS = 1_000
LOOKBACK = 3
MIN_BUYS = 12
MIN_BUY_SHARE_BPS = 6_000
MIN_BUYERS = 10
MIN_GROWTH_BPS = 4_500
MIN_TOTAL_BUYERS = 10

HISTORY = 6
BUYER_MEMORY = 300


class Book:
    """One coin's recent trading picture."""

    __slots__ = ("mint", "born", "last_slot", "batches", "buyers", "reserves", "finished", "opened", "peak", "peak_slot")

    def __init__(self, mint, slot):
        self.mint = mint
        self.born = slot
        self.last_slot = slot
        self.batches = deque(maxlen=HISTORY)
        self.buyers = set()
        self.reserves = 0
        self.finished = False
        self.opened = -1
        self.peak = 0
        self.peak_slot = slot

    def current(self, slot):
        if not self.batches or self.batches[-1][0] != slot:
            self.batches.append([slot, 0, 0, set(), self.reserves])
        return self.batches[-1]

    def note_trade(self, slot, event):
        self.reserves = int(event["real_quote_reserves"])
        self.last_slot = slot
        row = self.current(slot)
        row[4] = self.reserves
        if event["is_buy"]:
            row[1] += 1
            row[3].add(event["user"])
            if len(self.buyers) < BUYER_MEMORY:
                self.buyers.add(event["user"])
        else:
            row[2] += 1

    def window(self):
        return list(self.batches)[-LOOKBACK:]

    def recent_buyers(self):
        names = set()
        for row in self.window():
            names |= row[3]
        return len(names)

    def recent_buys(self):
        return sum(row[1] for row in self.window())

    def recent_sells(self):
        return sum(row[2] for row in self.window())

    def buy_share_bps(self):
        buys = self.recent_buys()
        sells = self.recent_sells()
        total = buys + sells
        return buys * BPS // total if total else 0

    def growth_bps(self):
        rows = list(self.batches)
        if len(rows) <= LOOKBACK:
            return 0
        base = rows[-1 - LOOKBACK][4]
        if base <= 0:
            return 0
        return (self.reserves - base) * BPS // base


desk = {}
cooldown = {}


def _value_lamports(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    quote = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    fees = state.hello["fees"]
    cut = int(fees["protocol_bps_fallback"]) + int(fees["creator_bps_fallback"])
    return quote - quote * cut // BPS


def _return_bps(state, mint, position):
    worth = _value_lamports(state, mint, position.token_amount)
    if worth is None or position.cost_lamports <= 0:
        return None
    return (worth - position.cost_lamports) * BPS // position.cost_lamports


def _exit_reason(state, book, position, slot):
    move = _return_bps(state, book.mint, position)
    if move is None:
        return None
    if move >= TAKE_PROFIT_BPS:
        return "take profit"
    if move <= -STOP_LOSS_BPS:
        return "stop"
    if book.opened >= 0 and slot - book.opened >= TIME_LIMIT_SLOTS:
        return "time"
    if book.reserves > book.peak:
        book.peak = book.reserves
        book.peak_slot = slot
    if slot - book.peak_slot >= STAGNANT_SLOTS and move < STAGNANT_MIN_BPS:
        return "stagnant"
    return None


def _qualifies(book, slot):
    if book.finished or len(book.buyers) < MIN_TOTAL_BUYERS:
        return False
    age = slot - book.born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    if book.reserves < MIN_RESERVES:
        return False
    if len(book.batches) <= LOOKBACK:
        return False
    if book.recent_buys() < MIN_BUYS:
        return False
    if book.buy_share_bps() < MIN_BUY_SHARE_BPS:
        return False
    if book.recent_buyers() < MIN_BUYERS:
        return False
    if book.growth_bps() < MIN_GROWTH_BPS:
        return False
    return True


def _record(batch):
    slot = batch["slot"]
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            book = desk.get(mint)
            if book is None:
                book = Book(mint, slot)
                desk[mint] = book
            book.born = slot
            book.current(slot)
        elif kind == "CompleteEvent":
            book = desk.get(mint)
            if book is not None:
                book.finished = True
        else:
            book = desk.get(mint)
            if book is not None:
                book.note_trade(slot, event)


def on_hello(state):
    desk.clear()
    cooldown.clear()


def on_batch(state, batch):
    _record(batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    per_batch = caps["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    cash = state.free_cash_lamports()
    free_slots = caps["max_open_positions"] - state.committed_position_count()

    selling = set()
    buying = set()
    for waiting in state.pending.values():
        if waiting.order["side"] == "sell":
            selling.add(waiting.order["mint"])
        else:
            buying.add(waiting.order["mint"])

    orders = []
    for mint in sorted(state.positions):
        if len(orders) >= per_batch:
            break
        if mint in selling:
            continue
        book = desk.get(mint)
        if book is None:
            continue
        reason = _exit_reason(state, book, state.positions[mint], slot)
        if reason is None:
            continue
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        selling.add(mint)
        cooldown[mint] = slot

    candidates = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] != "TradeEvent" or mint in seen:
            continue
        seen.add(mint)
        if mint in state.positions or mint in buying:
            continue
        if slot - cooldown.get(mint, -COOLDOWN_SLOTS) < COOLDOWN_SLOTS:
            continue
        book = desk.get(mint)
        if book is None or not _qualifies(book, slot):
            continue
        candidates.append((book.growth_bps(), len(book.buyers), mint, book))
    candidates.sort(key=lambda row: (-row[0], -row[1], row[2]))

    for _, _, mint, book in candidates:
        if len(orders) >= per_batch or free_slots <= 0:
            break
        stake = min(STAKE_LAMPORTS, state.max_buy_lamports(mint))
        if stake < MIN_STAKE_LAMPORTS or cash < stake + tx_fee:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        cash -= stake + tx_fee
        free_slots -= 1
        buying.add(mint)
        book.opened = slot
        book.peak = book.reserves
        book.peak_slot = slot
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
