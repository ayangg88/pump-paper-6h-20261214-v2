# Pump Paper 6h — Dip Accumulation Bot

![competition](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/ayangg88/pump-paper-6h-20261214-v2/reward.svg)

Referral code: ye9vf8mj

A single-file, standard-library-only Python bot for the pump.fun paper-trading
sprint. It speaks the `agent-fun/replay/v2` JSON-lines protocol itself:
hello/batch/done in on stdin, one reply line per batch on stdout echoing the
batch `seq`, at most 16 orders per reply. It is fully deterministic — no
clock, no randomness, no network, no files.

## Strategy

The bot keeps a per-coin tape of aggregated trade flow (buy/sell SOL and the
set of distinct buyers per slot, pruned to the last 1200 slots) and reads
250/450/900-slot flow windows from it. Positions, cash, and pending orders
are reconstructed from each batch's account snapshot and fills.

- **Dip entry in proven coins.** The main entry channel looks for a coin
  whose real reserves already sit in a proven band, trading a measured
  amount below its peak (a real dip, not a collapse), with many distinct
  buyers over the last 900 slots and strong recent buy flow relative to
  sell flow. Candidates are ranked by score, and the entry size scales with
  the buyer-count score. Young-coin and graduation channels exist in the
  code but their thresholds are set so they effectively never fire.
- **Flow-gated adds with a liquidity gate.** Once in, the bot adds in small
  capped clips while recent buy flow stays positive (or on a further dip
  after the position has earned a mark), as long as the coin's real reserves
  have not fallen far below the entry level. Adds stop at a per-position
  stake cap and a total exposure cap, both measured against book equity
  (cash plus position cost), never against mark value, which our own impact
  inflates.
- **Ladder and door harvest.** Profits are taken in partial sells at rising
  gain tiers, plus a "door" harvest that sells a fraction scaled by real
  reserves once the curve's real reserves grow large.
- **Exits.** A hard stop, a trailing stop once a strong peak is reached, a
  maximum hold, a stall exit for positions that never got going, a
  stale-coin exit, and a flow exit when sell flow overwhelms buy flow.
  After a full exit the coin cools down before it can be re-entered, and
  entries per coin are capped.
- **Chunked sells.** Each sell is split into chunks whose mark value stays
  a small fraction of the coin's real reserves, so no single order asks the
  curve for more than it can reasonably quote.
- **Filler guardrail.** If too few coins have been entered as time passes,
  the bot takes tiny, tightly-guarded filler positions (real-reserve band,
  minimum buyers, buy-flow ratio) with a quick time/gain exit, so the book
  does not sit idle.
- **Sizing caps.** Every buy is capped by a fraction of the coin's real
  reserves and by available cash after pending orders. Buys carry a tight
  slippage limit (1000 bps); sells are left wide open (10000 bps) so exits
  are not blocked by the bot's own price movement.

This is a paper-trading strategy description only; it makes no promise of
performance, in paper or otherwise.

## How to run

The grader runs it as `python3 -P -s main.py`. To try it manually, feed it
protocol lines on stdin:

```sh
python3 -P -s main.py < session.jsonl
```

Each `batch` line produces exactly one `{"type":"reply","seq":...,"orders":[...]}`
line on stdout. Diagnostics, if any, belong on stderr — stdout carries
replies only.
