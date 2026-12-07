# Trading Research Memory

## Current Strategy

Live N-set on BingX since 2026-12-05 15:08 UTC (test balance ~$33): N1 funding squeeze short, N2 zone sweep long,
N3 thin spike short, N4 funding short, N5 4h AMD, N6 EMA40 short, N7 deep-dip long. Specs: chart-connector vm branch.

## Latest Experiment

EXP001 (2026-12-07) - capitulation / rebound study (Faisal: after a news dump the EMA-based shorts keep selling into the bottom).
Code: chart-connector vm branch `vm/rb_state.py` (hourly market state, Binance 2020-2026), `vm/rb_gen.py`
(N1, N3-N7 trade lists with the validated generators, Binance 2021-2026 yearly + BingX Dec25-Dec26).
Results files: chart-connector results branch `results/rb_*`.

## Latest Results

- Breadth thrust after a deep dump (share of alts above 1h EMA50 jumps from <20% to >60%) is NOT a reliable V-bottom:
  55 events 2020-2026, median alt next 7d -1.6%, 14d -1.5%, 30d -8.4%, only ~42% positive.
- What hurts the trend shorts is shorting INTO capitulation: breadth (alts below 1h EMA800) >= 90% OR the median liquid alt
  >= 40% below its 30-day high. Trades opened then (live gates applied, cap 10, one per coin):
  - Binance 2021-24: N1 -53.8R (1537 tr), N5 -20.0R, N6 -40.1R; Binance 2025-26: N1 -28.3R, N5 -0.6R, N6 -46.2R
  - BingX Dec25-Dec26: N6 -7.6R (26 tr, -0.29R each), N5 -1.5R, N1 +3.6R (25 tr)
  - N3, N4, N7 are positive in the same hours (N4 +0.14..+0.24R per trade) -> keep them on
  - day-level permutation test: p = 0.004 (2021-24), p < 0.001 (2025-26); 76% of a 6x7 threshold grid helps in both periods
  - all 4 live N6 shorts of 2026-12-05 (HBAR, USELESS, HYPE, ATOM) were opened inside this state
- $33 account replay (pause on): BingX Dec25-Dec26 +$1003 (low $25.9); fresh 3-month starts on Binance 2021-2026:
  8 of 23 wiped at the live sizes (N5 $10 risk = 30% of the account), 5 of 23 with all sizes / 3.

## What Worked

- Capitulation pause for N1, N5 short side, N6 (no new entries while breadth >= 90% or median alt <= -40% from 30d high).

## What Failed

- Breadth-thrust / Fear&Greed / funding "rebound detectors": no reliable forward edge; thrust is not bad for N6.

## Important Decisions

- 2026-12-07: code prepared on branch `rebound-fixes` (not deployed): capitulation pause, N4 settled-print retry,
  N5 margin ceiling = live equity + 15-min backoff, isolated margin, SIGTERM entry guard, orphan sweep,
  liquidation PnL in the journal. Waiting for Faisal's go-ahead.

## Next Experiment

- Sizing for the $33 test (ruin risk), decided by Faisal.
