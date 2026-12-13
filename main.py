"""Paper-trading bot for the pump.fun 6h sprint (agent-fun/replay/v2).

Single file, standard library only. Reads hello/batch/done JSON lines on
stdin and writes exactly one reply line per batch on stdout, echoing the
batch seq, with at most 16 orders. Deterministic: no clock, no randomness,
no network, no files.

Strategy outline
----------------
The bot keeps a per-coin tape of aggregated trade flow (buy/sell SOL and the
set of buyers per slot, pruned to the last 1200 slots) and decides from
250/450/900-slot flow windows. Entries come mainly from a "dip" channel: a
coin with real reserves already in a proven band, trading a measured amount
below its peak, with many distinct buyers over 900 slots and strong recent
buy flow. Young-coin and graduation channels are present in the code but
their thresholds are set so they effectively never fire. Position size
scales with the dip's buyer-count score.

Once in, the bot adds in small capped clips while buy flow stays positive
and the coin's real reserves have not fallen far below the entry level
(a liquidity gate), up to a per-position stake cap and a total exposure
cap, both measured against book equity (cash plus position cost), never
against mark value. Profits are taken through a gain ladder (partial
sells at rising gain tiers) and a "door" harvest once real reserves grow
large. Exits cover a hard stop, a trailing stop after a strong peak, a
maximum hold, a stall exit, a stale-coin exit, and a flow exit when sell
flow overwhelms buy flow. Sells are chunked so each chunk's mark value
stays a small fraction of real reserves. A filler guardrail takes tiny
guarded positions if too few coins have been entered as time passes.
Every buy is capped by a fraction of the coin's real reserves and by
available cash.
"""

import json
import math
import sys
from collections import deque
from types import SimpleNamespace

SOL = 1e9
NAN = float("nan")

# Strategy parameters: base defaults with the tuned override set merged in.
P = SimpleNamespace(
    maxPos=3, probeFrac=0.0095, stakeFrac=1.056583108727757,
    exposureFrac=0.9302197571650985,
    addEvery=0, addFrac=0.0095, addFlow=1,
    addGainMin=-0.4889643736641114, addDip=0.1, earnMark=0.22567766734392486,
    stop=-0.2709493000653815, trailArm=0.3595484605394928,
    trail=0.2809146359562874, harvestGain=1.2234980701402554,
    harvestFrac=0.17358904894010055, harvestEvery=0,
    maxHold=6500, stall=2751, cooldown=900, maxEntries=3,
    flowExit=1, flowExitFrac=0.026485782950453878,
    youngReal=10, youngRealHi=78, maxAgeYoung=2500, velMin=999,
    buyersMin=8, buyRatio=1.5,
    gradReal=92.54918594861087, gradVel=2.946318845710666, dipBuyers=16,
    dipLo=0.08623755830909331, dipHi=0.1689692027318953,
    dipReal=24.24601509246075, dipRealHi=120,
    sellChunkFrac=0.00664238457854388, sellChunks=16,
    buySlip=1000, sellSlip=10000, minReal=5,
    doorReal=70.95456724802062, doorFrac=0.46451216425592967,
    reentryDip=0, pipeAdds=1, buyCap=0.0095, fixZero=0, addCapFrac=0.0095,
    entryScoreGrad=0.15836086552478462, lateCutoff=0, doorMinGain=0,
    dipFlowRatio=2.5766858048390255, dipVelMin=5, dipScoreW=0.1,
    addMaxGain=0.38747253846669344, stakeBoost=0, gradScoreW=1,
    completeFrac=0, completeOnce=0, completeFall=0, doorOnce=0,
    ladderMode=2, entryScoreMode=0, addMode=0, addMaxHeld=999999,
    stakeScoreW=1.4571497063245342, stakeScoreMode=2, entryRealHi=80,
    youngStakeMult=1, gradStakeMult=1, youngReserve=0, addSizeMode=0,
    fillerOff=0, youngNoAdd=0, gradNoAdd=0, harvestRealMin=0, liqExit=0,
    dipAccelMin=0, maxPosDyn=0, harvestMark=0, stopFlowGate=0,
    fillerSizeMult=1, fillerGain=0.05, fillerHold=300, fillerBuyers=3,
    fillerTarget=22, fillerRealLo=10, fillerRealHi=72, fillerRatio=1.2,
    fillerCap=4, fillerRate=2200, doorEvery=-1, doorScale=1,
    youngStop=0, youngMaxHold=0, reentryMode=0, capRealOnly=0,
    addRealGate=0.8532608191485154, harvestScale=0, beStop=0,
)


def _num(value):
    """Float conversion mirroring JS Number(): missing/invalid becomes NaN."""
    if value is None:
        return NAN
    try:
        return float(value)
    except (TypeError, ValueError):
        return NAN


def _field(obj, *names):
    """First present key's value, else None (tolerates reserve field aliases)."""
    for name in names:
        if name in obj:
            return obj[name]
    return None


def _max(*args):
    """Math.max: NaN propagates."""
    result = args[0]
    for arg in args[1:]:
        if arg != arg or result != result:
            return NAN
        if arg > result:
            result = arg
    return result


def _min(*args):
    """Math.min: NaN propagates."""
    result = args[0]
    for arg in args[1:]:
        if arg != arg or result != result:
            return NAN
        if arg < result:
            result = arg
    return result


def _or(first, second):
    """JS `first || second`: 0 and NaN are falsy."""
    if first and first == first:
        return first
    return second


class Coin:
    __slots__ = ("first", "last", "price", "mark", "real", "mark_real",
                 "peak", "tape", "complete", "entries", "cool",
                 "last_exit_price", "last_exit_gain")

    def __init__(self, slot):
        self.first = slot
        self.last = slot
        self.price = 0.0
        self.mark = 0.0
        self.real = 0.0
        self.mark_real = 0.0
        self.peak = 0.0
        self.tape = deque()
        self.complete = False
        self.entries = 0
        self.cool = 0
        self.last_exit_price = 0.0
        self.last_exit_gain = 0.0


class Pos:
    __slots__ = ("entry_slot", "peak", "last_add_price", "last_add_slot",
                 "last_harvest_slot", "filler", "harvests", "channel",
                 "door_done", "complete_done", "score_mult", "ladder_tier",
                 "entry_real")

    def __init__(self, entry_slot, peak, last_add_price, filler, channel,
                 score_mult, entry_real):
        self.entry_slot = entry_slot
        self.peak = peak
        self.last_add_price = last_add_price
        self.last_add_slot = entry_slot
        self.last_harvest_slot = -9999
        self.filler = filler
        self.harvests = 0
        self.channel = channel
        self.door_done = False
        self.complete_done = False
        self.score_mult = score_mult
        self.ladder_tier = 0
        self.entry_real = entry_real


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class BotState:
    """Account snapshot kept current from each batch, as the SDK shim does.

    Fills retire pending orders, then the batch account replaces cash and
    positions. Orders we send stay pending until a fill reports them.
    """

    def __init__(self, hello=None):
        self.hello = hello or {}
        self.cash = 0
        capital = self.hello.get("capital") or {}
        if "lamports" in capital:
            self.cash = int(capital["lamports"])
        self.positions = {}
        self.pending = {}
        self._used_ids = set()
        self._next_id = 1

    def apply_batch(self, batch):
        for fill in batch.get("fills") or []:
            self.pending.pop(fill.get("client_id"), None)
        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        self.positions = {}
        for entry in account.get("positions") or []:
            tokens = int(entry["token_amount"])
            if tokens > 0:
                self.positions[entry["mint"]] = Holding(
                    tokens, int(entry["cost_lamports"]))

    def to_wire_orders(self, orders):
        """Assign client ids (o1, o2, ...) and serialize amounts as strings."""
        taken = set()
        wire = []
        for order in orders[:16]:
            while True:
                cid = "o%d" % self._next_id
                self._next_id += 1
                if cid not in self._used_ids and cid not in taken:
                    break
            taken.add(cid)
            amount_key = ("quote_lamports" if order["side"] == "buy"
                          else "token_amount")
            wire.append({
                "side": order["side"],
                "client_id": cid,
                "mint": order["mint"],
                amount_key: str(int(order[amount_key])),
                "max_slippage_bps": int(order["max_slippage_bps"]),
            })
        return wire

    def record_orders(self, wire_orders):
        for order in wire_orders:
            self._used_ids.add(order["client_id"])
            self.pending[order["client_id"]] = order


class Strategy:
    def __init__(self):
        self.coins = {}
        self.poss = {}
        self.entered = set()
        self.filler = set()
        self.pend_chan = {}
        self.first_slot = -1

    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(slot)
            self.coins[mint] = coin
        return coin

    def _new_pos(self, mint, slot):
        coin = self.coins.get(mint)
        pend = self.pend_chan.get(mint)
        # Peak starts at the mark if there is one, else the trade price.
        peak = _or(_or(coin.mark, coin.price), 0) if coin else 0
        return Pos(
            entry_slot=slot,
            peak=peak,
            last_add_price=coin.price if coin else 0,
            filler=mint in self.filler,
            channel=pend[0] if pend else "dip",
            score_mult=pend[1] if pend else 1,
            entry_real=coin.real if coin else 0,
        )

    def on_batch(self, state, batch):
        p = P
        slot = batch["slot"]
        if self.first_slot < 0:
            self.first_slot = slot
        coins = self.coins
        poss = self.poss

        # --- fold events into the per-coin tape ---------------------------
        touched = {}
        for ev in batch.get("events") or []:
            coin = self._coin(ev["mint"], slot)
            kind = ev.get("event")
            if kind == "CreateEvent":
                vt = _num(ev.get("virtual_token_reserves"))
                vs = _num(ev.get("virtual_quote_reserves"))
                if vt > 0:
                    coin.price = vs / vt
                    coin.peak = _max(coin.peak, coin.price)
            elif kind == "CompleteEvent":
                coin.complete = True
            elif kind == "TradeEvent":
                vt = _num(ev.get("virtual_token_reserves"))
                vs = _num(ev.get("virtual_quote_reserves"))
                if vt > 0:
                    coin.price = vs / vt
                    coin.real = _num(_field(ev, "real_sol_reserves",
                                             "real_quote_reserves")) / SOL
                    coin.last = slot
                    coin.peak = _max(coin.peak, coin.price)
                agg = touched.get(ev["mint"])
                if agg is None:
                    agg = [0.0, 0.0, set()]
                    touched[ev["mint"]] = agg
                amt = _num(_field(ev, "sol_amount", "quote_amount")) / SOL
                is_buy = ev["is_buy"] if "is_buy" in ev else ev.get("side") == "buy"
                if is_buy:
                    agg[0] += amt
                    user = _field(ev, "user", "trader", "wallet", "owner")
                    if user:
                        agg[2].add(user)
                else:
                    agg[1] += amt
        for mint, agg in touched.items():
            coin = coins[mint]
            coin.tape.append((slot, agg[0], agg[1], agg[2]))
            while coin.tape and coin.tape[0][0] < slot - 1200:
                coin.tape.popleft()
        for mark in batch.get("marks") or []:
            coin = coins.get(mark["mint"])
            if coin is None:
                continue
            vt = _num(mark.get("virtual_token_reserves"))
            vq = _num(mark.get("virtual_quote_reserves"))
            if vt > 0 and vq > 0:
                coin.mark = vq / vt
                coin.mark_real = _num(_field(mark, "real_quote_reserves",
                                              "real_sol_reserves")) / SOL

        # Flow-window stats, cached per batch (the tape is fixed mid-batch).
        stats_cache = {}

        def stats(coin, span):
            key = (id(coin), span)
            cached = stats_cache.get(key)
            if cached is not None:
                return cached
            buy = 0.0
            sell = 0.0
            buyers = set()
            for entry in reversed(coin.tape):
                if entry[0] < slot - span:
                    break
                buy += entry[1]
                sell += entry[2]
                buyers.update(entry[3])
            result = (buy, sell, len(buyers))
            stats_cache[key] = result
            return result

        # --- reconcile position bookkeeping with fills and the account ----
        for fill in batch.get("fills") or []:
            if fill.get("status") != "filled":
                continue
            mint = fill["mint"]
            if fill.get("side") == "buy":
                self.entered.add(mint)
                coin = coins.get(mint)
                if mint not in poss:
                    poss[mint] = self._new_pos(mint, slot)
                    if coin is not None:
                        coin.entries += 1
                elif coin is not None:
                    pos = poss[mint]
                    pos.last_add_price = coin.price
                    pos.last_add_slot = slot
            elif mint not in state.positions:
                poss.pop(mint, None)
                coin = coins.get(mint)
                if coin is not None:
                    coin.cool = slot + p.cooldown
                    coin.last_exit_price = coin.price
        for mint in list(poss):
            if mint not in state.positions:
                del poss[mint]
        for mint in state.positions:
            if mint not in poss:
                poss[mint] = self._new_pos(mint, slot)
                self.entered.add(mint)

        pend_sell = set()
        pend_buy = set()
        for order in state.pending.values():
            if order["side"] == "sell":
                pend_sell.add(order["mint"])
            else:
                pend_buy.add(order["mint"])
        exposure = 0.0
        cash = float(state.cash) / SOL
        for holding in state.positions.values():
            exposure += float(holding.cost_lamports) / SOL
        pending_spend = 0.0
        pend_amt = {}
        for order in state.pending.values():
            if order["side"] == "buy":
                amount = float(order["quote_lamports"]) / SOL
                pending_spend += amount
                pend_amt[order["mint"]] = pend_amt.get(order["mint"], 0.0) + amount
        # Book equity: mark is inflated by our own impact, never size off it.
        equity = cash + exposure
        spent_this_batch = 0.0
        orders = []

        def buy(mint, sol):
            nonlocal spent_this_batch
            coin = coins[mint]
            size = _min(
                sol,
                p.buyCap * (coin.real if p.capRealOnly
                            else _max(coin.real, coin.mark_real)),
                (cash - 0.1 - pending_spend - spent_this_batch) * 0.99,
            )
            if size < 0.01 or len(orders) >= 16:
                return 0
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": math.floor(size * SOL),
                           "max_slippage_bps": p.buySlip})
            spent_this_batch += size
            return size

        def sell_chunked(mint, frac):
            holding = state.positions.get(mint)
            coin = coins[mint]
            if holding is None:
                return False
            total = math.floor(float(holding.token_amount) * _min(frac, 1))
            if total <= 0:
                return False
            price = _or(coin.mark, coin.price)
            real_ref = _max(coin.mark_real, coin.real, 1)
            # Cap each chunk's mark value to sellChunkFrac * real reserves.
            chunk = total
            if price > 0:
                max_val = p.sellChunkFrac * real_ref
                max_tok = math.floor(max_val * SOL / price)
                if 0 < max_tok < chunk:
                    chunk = max_tok
                if p.fixZero and chunk <= 0:
                    chunk = total
            left = total
            placed = False
            count = 0
            while left > 0 and len(orders) < 16 and count < p.sellChunks:
                take = left if left < chunk else chunk
                if take <= 0:
                    break
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": take,
                               "max_slippage_bps": p.sellSlip})
                left -= take
                placed = True
                count += 1
            return placed

        # --- exits ---------------------------------------------------------
        selling = set()
        for mint in sorted(state.positions):
            if mint in pend_sell:
                continue
            holding = state.positions[mint]
            coin = coins.get(mint)
            pos = poss.get(mint)
            if coin is None or pos is None:
                continue
            price = _or(coin.price, coin.mark)
            if price <= 0:
                continue
            pos.peak = _max(pos.peak, price)
            entry = float(holding.cost_lamports) / float(holding.token_amount)
            if entry <= 0:
                continue
            gain = price / entry - 1
            peak_gain = pos.peak / entry - 1
            held = slot - pos.entry_slot
            frac = 0
            if pos.filler and (held > p.fillerHold or gain >= p.fillerGain
                               or gain <= -p.fillerGain):
                frac = 1
            elif pos.channel == "young" and (
                    (p.youngStop and gain <= p.youngStop)
                    or (p.youngMaxHold and held > p.youngMaxHold)):
                frac = 1
            elif coin.complete and p.completeFrac > 0:
                if not (p.completeOnce and pos.complete_done):
                    frac = p.completeFrac
                    pos.complete_done = True
                    pos.last_harvest_slot = slot
            elif coin.complete and not p.completeFall:
                frac = 0
            elif (p.liqExit > 0 and pos.entry_real > 0
                  and coin.real < pos.entry_real * p.liqExit and held > 100):
                frac = 1
            elif (coin.real >= p.doorReal and gain >= p.doorMinGain
                  and slot - pos.last_harvest_slot >= (
                      p.doorEvery if p.doorEvery >= 0 else p.harvestEvery)
                  and not (p.doorOnce and pos.door_done)):
                frac = (_min(0.95, p.doorFrac * coin.real / 85)
                        if p.doorScale else p.doorFrac)
                pos.last_harvest_slot = slot
                pos.door_done = True
            elif p.beStop and pos.harvests > 0 and gain < p.beStop:
                frac = 1
            elif gain <= p.stop and (not p.stopFlowGate
                                     or stats(coin, 250)[1] >= stats(coin, 250)[0]):
                frac = 1
            elif peak_gain >= p.trailArm and price <= pos.peak * (1 - p.trail):
                frac = 1
            elif held > p.maxHold:
                frac = 1
            elif held > p.stall and peak_gain < 0.25:
                frac = 1
            elif slot - coin.last > 900 and held > 300:
                frac = 1
            elif p.ladderMode > 0:
                if p.ladderMode == 1:
                    tiers = [(0.4, 0.25), (0.8, 0.35), (1.5, 0.5), (3, 0.6)]
                elif p.ladderMode in (2, 6):
                    tiers = [(0.25, 0.2), (0.6, 0.3), (1.2, 0.4), (2.5, 0.5)]
                elif p.ladderMode == 4:
                    tiers = [(0.2, 0.15), (0.5, 0.25), (1, 0.35),
                             (2, 0.45), (4, 0.55)]
                elif p.ladderMode == 5:
                    tiers = [(0.3, 0.3), (0.7, 0.4), (1.5, 0.5)]
                elif p.ladderMode == 7:
                    tiers = [(0.25, 0.1), (0.6, 0.2), (1.2, 0.3), (2.5, 0.4)]
                elif p.ladderMode == 8:
                    tiers = [(0.25, 0.35), (0.6, 0.45), (1.2, 0.55),
                             (2.5, 0.65)]
                elif p.ladderMode == 9:
                    tiers = [(0.25, 0.15), (0.6, 0.25), (1.2, 0.35),
                             (2.5, 0.45)]
                elif p.ladderMode == 10:
                    tiers = [(0.35, 0.2), (0.9, 0.35), (2, 0.5)]
                else:
                    tiers = [(1, 0.3), (2, 0.4), (4, 0.5), (8, 0.6)]
                tier = 0
                for tier_gain, _tier_frac in tiers:
                    if gain >= tier_gain:
                        tier += 1
                if (tier > pos.ladder_tier
                        and slot - pos.last_harvest_slot >= p.harvestEvery):
                    frac = tiers[tier - 1][1]
                    pos.ladder_tier = tier
                    pos.last_harvest_slot = slot
                    pos.harvests += 1
                elif (p.ladderMode == 6 and tier >= len(tiers)
                      and slot - pos.last_harvest_slot >= p.harvestEvery):
                    frac = tiers[-1][1]
                    pos.last_harvest_slot = slot
                    pos.harvests += 1
            elif ((coin.mark / entry - 1
                   if (p.harvestMark and coin.mark > 0) else gain)
                  >= p.harvestGain and coin.real >= p.harvestRealMin
                  and slot - pos.last_harvest_slot >= p.harvestEvery):
                frac = (_min(0.9, p.harvestFrac * gain)
                        if p.harvestScale else p.harvestFrac)
                pos.last_harvest_slot = slot
                pos.harvests += 1
            if not frac and p.flowExit and held > 100 and gain < 0.3:
                flow_buy, flow_sell, _buyers = stats(coin, 250)
                if (flow_sell > 2 * _max(flow_buy, 0.01)
                        and flow_sell > p.flowExitFrac * _max(coin.real, 1)):
                    frac = 1
            if frac > 0 and sell_chunked(mint, frac):
                selling.add(mint)
                if frac >= 1:
                    coin.last_exit_gain = gain

        # --- adds: flow-gated accumulation --------------------------------
        for mint in sorted(state.positions):
            if len(orders) >= 16:
                break
            if (mint in selling or mint in pend_sell
                    or (not p.pipeAdds and mint in pend_buy)):
                continue
            holding = state.positions[mint]
            coin = coins.get(mint)
            pos = poss.get(mint)
            if coin is None or pos is None or pos.filler or coin.complete \
                    or coin.price <= 0:
                continue
            if pos.channel == "young" and p.youngNoAdd:
                continue
            if pos.channel == "grad" and p.gradNoAdd:
                continue
            if slot - pos.entry_slot > p.addMaxHeld:
                continue
            if (p.addRealGate and pos.entry_real > 0
                    and coin.real < pos.entry_real * p.addRealGate):
                continue
            if slot - pos.last_add_slot < p.addEvery:
                continue
            cost = float(holding.cost_lamports) / SOL + (
                pend_amt.get(mint, 0.0) if p.pipeAdds else 0)
            chan_mult = (p.youngStakeMult if pos.channel == "young"
                         else p.gradStakeMult if pos.channel == "grad" else 1)
            stake_cap = (p.stakeFrac * pos.score_mult * chan_mult
                         * (1 + p.stakeBoost * _max(
                             0, math.log10(_max(equity, 1) / 10))) * equity)
            if cost >= stake_cap or exposure >= p.exposureFrac * equity:
                continue
            entry = float(holding.cost_lamports) / float(holding.token_amount)
            price = _or(coin.price, coin.mark)
            gain = price / entry - 1 if entry > 0 else 0
            peak_gain = pos.peak / entry - 1 if entry > 0 else 0
            flow_buy, flow_sell, _buyers = stats(coin, 250)
            flow = flow_buy - flow_sell
            dip_add = (p.addDip > 0 and peak_gain >= p.earnMark
                       and pos.last_add_price > 0
                       and coin.price <= pos.last_add_price * (1 - p.addDip)
                       and gain > -0.35)
            if gain > p.addMaxGain:
                continue
            if p.addMode == 1 and not dip_add:
                continue
            if p.addMode == 4 and pos.harvests > 0:
                continue
            if not dip_add:
                if gain < p.addGainMin:
                    continue
                if flow < p.addFlow:
                    continue
                if p.addMode == 2 and gain > 0.2:
                    continue
                if p.addMode == 3 and gain < 0:
                    continue
                if p.addMode == 5 and (gain < 0 or gain > 0.35):
                    continue
            want = _min(p.addCapFrac * _max(coin.real, coin.mark_real),
                        stake_cap - cost,
                        p.exposureFrac * equity - exposure)
            if p.addSizeMode == 1:
                want *= _min(2, _max(0.3, 1 + gain))
            elif p.addSizeMode == 2:
                want *= _min(1.5, _max(0.3, 1 - gain))
            elif p.addSizeMode == 3:
                want /= 1 + (slot - pos.entry_slot) / 1000
            placed = buy(mint, want)
            if placed > 0:
                exposure += placed

        # --- entries --------------------------------------------------------
        held_n = len(state.positions) + sum(
            1 for mint in pend_buy if mint not in state.positions)
        max_pos_eff = (p.maxPos + (1 if p.maxPosDyn and equity > 30 else 0)
                       + (1 if p.maxPosDyn and equity > 60 else 0))
        if (held_n < max_pos_eff and exposure < p.exposureFrac * equity
                and (not p.lateCutoff or slot - self.first_slot < p.lateCutoff)):
            cands = []
            for mint in touched:
                coin = coins[mint]
                if coin.complete or mint in state.positions or mint in pend_buy:
                    continue
                if coin.entries >= p.maxEntries or slot < coin.cool \
                        or coin.price <= 0:
                    continue
                if coin.real < p.minReal or coin.real > p.entryRealHi:
                    continue
                if (p.reentryDip > 0 and coin.entries > 0
                        and coin.last_exit_price > 0
                        and coin.price > coin.last_exit_price * (1 - p.reentryDip)):
                    continue
                if p.reentryMode == 1 and coin.entries > 0 \
                        and coin.last_exit_gain <= 0:
                    continue
                if p.reentryMode == 2 and coin.entries > 0 \
                        and coin.last_exit_gain > 0:
                    continue
                age = slot - coin.first
                buy250, sell250, buyers250 = stats(coin, 250)
                vel = buy250 - sell250
                drawdown = coin.price / coin.peak - 1 if coin.peak > 0 else 0
                ok = False
                score = 0
                chan = "dip"
                smult = 1
                if (age <= p.maxAgeYoung and coin.real >= p.youngReal
                        and coin.real <= p.youngRealHi and vel >= p.velMin
                        and buyers250 >= p.buyersMin
                        and buy250 > p.buyRatio * _max(sell250, 0.01)
                        and held_n < max_pos_eff - p.youngReserve):
                    ok = True
                    chan = "young"
                    score = vel + buyers250 * 0.2
                    if p.entryScoreMode == 2:
                        score = vel
                    elif p.entryScoreMode == 5:
                        score = vel / _max(coin.real, 1) * 10
                if (coin.real >= p.gradReal and vel >= p.gradVel
                        and buyers250 >= 6
                        and buy250 > 1.5 * _max(sell250, 0.01)):
                    grad_score = vel * p.gradScoreW + p.entryScoreGrad
                    if not ok or grad_score > score:
                        chan = "grad"
                    ok = True
                    score = _max(score, grad_score)
                if (coin.real >= p.dipReal and coin.real <= p.dipRealHi
                        and drawdown <= -p.dipLo and drawdown >= -p.dipHi):
                    buy900, sell900, buyers900 = stats(coin, 900)
                    accel_ok = (not p.dipAccelMin
                                or vel > p.dipAccelMin
                                * ((buy900 - sell900) * 250 / 900))
                    if (buyers900 >= p.dipBuyers
                            and buy250 > p.dipFlowRatio * sell250
                            and vel >= p.dipVelMin and accel_ok):
                        dip_score = 3 + buyers900 * p.dipScoreW
                        if p.entryScoreMode == 1:
                            dip_score = -drawdown * 100
                        elif p.entryScoreMode == 2:
                            dip_score = vel
                        elif p.entryScoreMode == 3:
                            dip_score = buyers900
                        elif p.entryScoreMode == 4:
                            dip_score = -drawdown * buyers900
                        elif p.entryScoreMode == 5:
                            dip_score = vel / _max(coin.real, 1) * 10
                        elif p.entryScoreMode == 6:
                            dip_score = -drawdown * 50 + vel
                        if not ok or dip_score >= score:
                            chan = "dip"
                        ok = True
                        score = _max(score, dip_score)
                        if p.stakeScoreW:
                            if p.stakeScoreMode == 2:
                                norm = _min(1, _max(-1, (buyers900 - 20) / 20))
                            else:
                                norm = (_min(1, _max(
                                    0, (-drawdown - p.dipLo)
                                    / _max(p.dipHi - p.dipLo, 0.01))) * 2 - 1)
                            smult = _max(0.25, 1 + p.stakeScoreW * norm)
                if ok:
                    cands.append((-score, mint, chan, smult))
            cands.sort(key=lambda cand: (cand[0], cand[1]))
            for _neg_score, mint, chan, smult in cands:
                if held_n >= max_pos_eff or len(orders) >= 16:
                    break
                coin = coins[mint]
                chan_mult = (p.youngStakeMult if chan == "young"
                             else p.gradStakeMult if chan == "grad" else 1)
                placed = buy(mint, p.probeFrac * _max(coin.real, 1)
                             * smult * chan_mult)
                if placed > 0:
                    held_n += 1
                    exposure += placed
                    self.pend_chan[mint] = (chan, smult)

        # --- filler guardrail ----------------------------------------------
        elapsed = slot - self.first_slot
        if (not p.fillerOff and len(self.entered) < p.fillerTarget
                and elapsed > 2500
                and len(self.entered) < _min(p.fillerTarget,
                                             elapsed / p.fillerRate)):
            held2 = len(state.positions) + sum(
                1 for mint in pend_buy if mint not in state.positions)
            for mint in sorted(touched):
                if held2 >= p.fillerCap or len(orders) >= 16:
                    break
                coin = coins[mint]
                if coin.complete or mint in state.positions \
                        or mint in self.entered or coin.entries:
                    continue
                if coin.real < p.fillerRealLo or coin.real > p.fillerRealHi \
                        or coin.price <= 0:
                    continue
                flow_buy, flow_sell, buyers = stats(coin, 450)
                if buyers < p.fillerBuyers \
                        or flow_buy < p.fillerRatio * _max(flow_sell, 0.01):
                    continue
                self.filler.add(mint)
                if buy(mint, 0.015 * p.fillerSizeMult) > 0:
                    held2 += 1

        if len(coins) >= 4000:
            for mint, coin in list(coins.items()):
                if mint not in state.positions and slot - coin.last > 12000:
                    del coins[mint]
        return orders[:16]


def run():
    """Speak agent-fun/replay/v2 on stdin/stdout until done (or EOF)."""
    strategy = Strategy()
    state = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is None:
                state = BotState(msg)
        elif kind == "batch":
            if state is None:
                state = BotState()
            state.apply_batch(msg)
            orders = strategy.on_batch(state, msg)
            wire = state.to_wire_orders(orders)
            text = json.dumps({"type": "reply", "seq": msg["seq"],
                               "orders": wire},
                              separators=(",", ":"), ensure_ascii=False)
            state.record_orders(wire)
            out.write(text + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
