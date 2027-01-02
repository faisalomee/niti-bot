# Trading Research Memory

## Current Strategy

Live N-set on BingX since 2026-12-05 15:08 UTC (test balance ~$33): N1 funding squeeze short, N2 zone sweep long,
N3 thin spike short, N4 funding short, N5 4h AMD, N6 EMA40 short, N7 deep-dip long. Specs: chart-connector vm branch.

## Latest Experiment

EXP002 (2026-12-23) - N2 rebuilt as a separate SHORT engine (Faisal 12-23: long and short can be separate engines,
short judged on bear hours only, regime switch). Code: chart-connector vm `vm/n2_ideas.py` (lane nser),
full check `vm/n2_omee_short.py` (results `n2_omee_y125c10_a/b/c`), hand check `vm/n2_handcheck.py`.
- Switch: BTC under a FALLING 200-day average. Signal: failed retest of a fresh 168h low (13 bars), alt breadth
  (close > 1h EMA720) <= 30%, BTC 30d < -5%, 7-day pause after a -20% BTC week, funding >= -0.01% unless BTC 30d < -8%,
  in deep falls (BTC 30d < -10%) BTC >= 12.5% under its 200d avg and 180d < +15%. Coins >= $1M/day, cap 10.
- Exit: stop 1.5 ATR14(1h); trail from +4.5R at max(+3R, best - 1R); after 5 days stop to entry and +3R take; no time limit.
- Results ($2 risk, cost 0.2% + 0.05% stop slip, short-only book): BingX live Dec25-Dec26 440 tr 10.6/wk 25% +0.40R
  $8.5/wk; Binance 2022 10.9/wk 22% +0.12R; 2025-26 12.6/wk 24% +0.27R; pooled 1428 tr +0.263R; wins >= 2R 97.5%,
  avg win +4.7R; BingX 247 coins (ex-top3 +109R); avg 3.6 open, peak margin $122; side flip -0.25R; random shorts -0.07R;
  cost x2 +0.23R, x4 +0.17R (BingX +0.37 / +0.31). Weak: 2022 ex-top3 only +7R; max losing run 46 (incl. scratches).
- Worked: 180-day path (live-like, no time limit) cleared the small market closes; own-side book (no shared cap).
- Failed: same signal at 10% under the 200d avg with cap 20 / $0.3M coins: +0.244R pooled.
- Next: paper (NV book, engine N2s, since 12-23); keep the N2 lane searching for a stronger 2022 side.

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

---

# EXP003 (2026-12-24) - N5 v4 live rules corrected

- Problem: live commit 86c3abe sent no N5 order (Fear & Greed > 22 switch, F&G 5-14) and its rules were not the approved v4.
- Change: market entry after the 4h expansion close, TP 2R, gate over-EMA50 share < 20% / > 80% + EMA800 share side rule,
  box/close <= 30%, stop >= 1.67%, no F&G, cap 40, risk $3 or 1.5% of equity, $17 margin left for N3.
- Result (chart-connector vm/n5_exact.py, $10 risk, cap 40, fees + 0.05% slip): old live -> v4, $/wk
  BingX live 1y +5.0 -> +15.7 (63% win, 8.2/wk); Binance 2022 +7.0 -> +11.6 (67%); 2020-21 +0.1 -> +3.2 (53%);
  2023-24 +11.4 -> +24.8 (59%); 2025-26 +9.0 -> +17.5 (58%). Avg win / avg loss 1.0-1.4. Flip loses in all five.
- Failed: few slots (cap 8-10) in 2025-26 is about flat; $10 risk on $200 dropped to $80.
- Next: compare the first live fills with the signal close (entry is 4-5 min after the 4h close).

---

# EXP004 (2026-12-24) - N1 v3 (paper)

- Why N1 lost: TP 0.4R gives 61-71% win but avg win is half the avg loss; at real costs R/trade is -0.02..-0.08 on Binance
  2020-24 and +0.01..+0.05 on 2025-26 / BingX. 4,032 stop/target/hold/switch/filter configs: none passed every train year.
- Change: same entry, TP 2R, 168 h, only while < 30% of liquid alts are over EMA50 and 55-92% under EMA800 (N5's gate).
- Result ($10 risk, chart-connector vm/n1_front2.py): BingX 5.4/wk 62% +$13.1/wk; Binance 2022 4.9/wk 58% +12.1;
  2020-21 2.4/wk 51% +1.3; 2023-24 4.8/wk 52% +2.5; 2025-26 11.3/wk 53% +6.4. Max DD 28R. Avg win/loss 1.0-1.4.
- Failed: matched control (random coin, same hours) earns about the same -> the edge is the gate, not N1's coin choice.
  Win >= 50% together with R:R >= 2 was not found in any config.
- Next: paper result; find a coin filter for N1 that beats the control inside the gate.

---

# EXP005 (2026-12-24) - N3 BTC gate (live)

- Baseline (exact live N3, $30 notional): profitable in all 5 sets, 61-65% win; a random coin shorted in the same hours loses in all 5.
- Change: live N3 skips new shorts while BTC 24h < -2%. Paper still takes all spikes (comparison).
- $/wk before -> after: BingX 1y +8.36 -> +9.41 (18.9/wk, 63%), 2025-26 +4.85 -> +5.03, 2023-24 +1.04 -> +1.03, 2020-21 +0.35 -> +0.83,
  2022 +0.62 -> +0.75. Max drawdown lower in all 5.
- Failed: 399 other exit / entry combinations: none better in all 5 sets. Upper-wick filter: fewer dollars.
- Next: compare live and paper N3 on the hours the gate was closed.

---

# EXP006 (2026-12-24) - new ideas for the N1 / N2 / N6 / N7 slots (chart-connector vm/n_angle.py, n_edge.py, n7_live.py)

- 28 new entry ideas, each vs a random coin in the same hour. Passed on 2020-24 and on unseen 2025-26 + BingX: N6 range breakdown.
- N6B (paper): short the first 1h close under a 7-day box, BTC 30d < 0, big coins, stop and target one box height.
  $10 risk $/wk: BingX 1y +3.2 (65%), 2025-26 +5.1 (55%), 2023-24 +2.8 (51%), 2020-21 +3.7 (62%), 2022 +9.9 (57%).
- Old N6 paper stopped (48 closes, -$45.63).
- Exact live N7: 67-70% win but avg win is 0.40-0.50 of avg loss: -0.015..-0.019R in 4 of 5 sets, +0.037R in 2023-24.
- Failed: slow / 8h / weekly pump fades, extreme funding, small and repeat spikes (N1); flash crashes, 4h / 24h crashes, wicks,
  7-day low sweeps (N2); washouts, uptrend dips, coin-only dips, new-leader pullbacks, volume breakouts (N7).

---

# EXP007 (2026-12-24) - range breaks for the N1 / N2 / N7 slots (chart-connector vm/n_edge.py R_*, n_range_ok.py)

- 9 new setups (3 short, 6 long), each vs a random coin in the same hour; long breaks also judged in bull tape only.
- N1B (paper, $1.5 risk): 48 h box <= 6%, first 1h close under it, > 9% under EMA800; stop and target one box height, 168 h.
  $10 risk: BingX 1y 22.1/wk 55% +$13.5/wk; 2025-26 18.0 57% +15.5; 2023-24 10.4 55% +4.5; 2020-21 2.0 67% +5.7; 2022 10.2 59% +14.6.
- Worked: entry 1 h late still positive in all 5; side flip loses in all 5; top 3 coins 15-38% of profit; neighbours positive except
  a few in 2023-24 (60h, 72h, 4%, 5% boxes about zero).
- Weak: avg win / avg loss 0.90-0.92; 2023-24 is thin (0.2% extra slippage makes it zero); at $3 risk on $200 max drawdown $208.
- 3-day box break short (72 h <= 20%, N5 gate, TP 1R): positive in all 5 (53-64% win) but only +0.01..+0.06R over a random coin. Not deployed.
- Failed: crowded longs + 24h low break (N1); 7-day / 3-day low reclaim, retest of a 7-day breakout (N2); 7-day, 3-day and quiet-box
  up breaks (N7). None held on unseen 2025-26 and BingX together, bull-only gates included.
- Next: first N1B paper trades against the test; N2 and N7 still have no passing version.

---

# NOTE (2026-12-24) - paper books lost and rebuilt

- 08:09 UTC: Supabase timed out while the bot restarted for the N1B push. The N-PAPER and NVPAPER books loaded empty and were saved over the real ones.
- Rebuilt from the Render logs (paper_restore_20261224.json): 82 closed trades one by one, 60 older ones as totals; equity $202.55, the same as the last log line.
- Not recoverable: entry / exit of the 60 older trades, NVPAPER cooldowns and its exact start time (4 closed trades and 7 waiting limits are back).
- Fix: reads retry, an unread paper book is never saved, failed saves are sent again every 45 s.
- Live N7 JOE long lost its N7 book entry in the same outage (stop stayed on BingX); put back so the +5% / 1.5% trail works.

---

# EXP008 (2026-12-24) - N1B taken off paper

- Faisal: not good enough for paper either. R:R 1:0.9, about +0.06R a trade on BingX, first half of the year flat, +0.04R over a random coin.
- Bar from now on for calling an engine fixed: win >= 50% AND realised R:R >= 1:2.

---

# EXP009 (2026-12-24) - small stops from 15m structure on box breaks (chart-connector vm/n_tight.py)

- Bar: win >= 50% AND realised avg win / avg loss >= 2. Binance only, picked on 2020-24, shown on unseen 2025-26. BingX not run because nothing passed.
- 3 boxes (48h, 72h, 160h) x 5 entries (at the break, limit at the level, 15m rejection, trap back inside the box, continuation), short and long.
  64,286 configs. Passed: 0 of the 48 best shown (12 by win rate and 12 by R, each side) held on 2025-26.
- Failed, main idea: 15m rejection at the broken level. Stop median 0.8%; at 2R 35-38% win and -0.15..-0.27R in all 4 sets (short), 31-34% (long).
  Reason: a stop that small sits inside normal 15m noise and costs take about a quarter of R.
- Best plain case: short the 7-day box break at once, 0.25 box stop, TP 2R: 51 / 42 / 43 / 43% win, realised 1:1.4-1.7. Under the bar.
- Next: leave box breaks. Look at big one-hour spikes, where N3 clearly beats a random coin.

---

# EXP010 (2026-12-25) - N1, N2 and N7 removed, slots empty (Faisal)

- No new N1 / N2 / N7 trade, live or paper (`N_REMOVED`). The open live and paper N7 JOE long runs to its own exit.
- Why: no version of the three held on unseen data (EXP007, EXP009). Paper scores stay in the book: N2 2 closed +$4.47, N7 3 closed -$0.79 (to 12-24).
- Running: live N3 (BTC gate) and N5 (v4, $3); paper N3, N5, N6B, NT. NVPAPER (N1v2, N6v3, N7v2, N5v2) belongs to the NSER tab and is unchanged.
- Next: new setups for the empty slots, starting with one-hour spikes that N3 does not take.

---

# NOTE (2026-12-25) - new engine names (Faisal)

- Rule: NS = short only, NL = long only, plain N = both sides; numbered in a row.
- NS1 = old N3 (live), N2 = old N5 (live), NS3 = old N6B (paper). N4 is on another account and tab, name unchanged.
- Telegram shows the new names; commands /ns1_start, /ns1_stop, /n2_start, /n2_stop. Code keys, logs, books and older EXP entries keep the old names.

---

# NOTE (2026-12-25) - /stop and /start (Faisal)

- Telegram /stop switches off every engine in this bot (live, all paper books, alerts); /start switches all of them on.
- The choice is saved (state key "switches") and kept after a restart or deploy. Before, every restart switched everything back on.
- Open trades are not closed by /stop: stop, target and time exit keep working. N4 on the VM is a separate bot and is not covered.

---

# EXP011 (2026-12-25) - NS4 added, PAPER only (from the GAP tab, their S2)

- Rule: only in the first 96 hours after BTC 1h closes above its 720h mean. BTC 24h > +2%, coin 24h < -2%, weakest 5% of liquid coins, under its 168h mean,
  7-day volume > $2M a day: short the coin and long the same dollars of BTC. Stop 5 x ATR24 (3-25%), TP 2 x stop, 168 h, cap 8. $3 risk, own paper book (`ns4_books`).
- GAP results at $3 risk, per calendar week, costs in: BingX 2025-26 3.0 trades, 56% win, R:R 1.26, +$2.19, max DD $35; Binance 2020-26 2.1 trades, 57%, 1.35, +$1.90, max DD $69.
- Checked here: signal code equals vm/e4_sig.py on synthetic data (1,686 signals, 0 mismatches). The results above were not rerun by this tab.
- Weak: R:R under 1:2, 3 trades a week, thin in 2026 on BingX, no trades in a bear market. BTC is under its mean now, so no trade is expected yet.
- Next: the pre-live check (last 14 days give no trades: engine off), size on the live account, first paper trades.

---

# EXP012 (2026-12-25) - NS3 and NS4 LIVE (Faisal: all four live, the bot trades too little)

- Live now: NS1 (N3), N2 (N5), NS3 (N6B), NS4. NS3 and NS4: $3 risk or 1.5% of live equity, $17 margin kept free for NS1.
- NS3: same signal as paper; market short, stop and target on BingX, 7 days, cap 10.
- NS4: coin short with stop and target on BingX + BTC long of the same dollars (4x isolated, no own stop, as in the spec). Both legs or none.
  When the coin leg ends, its BTC part is sold within about a minute; a failed sale is retried every minute. Cap 8.
- Tested on a simulated exchange: open, two at once, target hit, time exit, hedge refused, lost answer, no stop, small account, foreign BTC long, failed sale.
- Went live WITHOUT the usual paper period: NS3 and NS4 had no paper trade yet, and both miss the 1:2 R:R bar (NS3 1:1-1.24, NS4 1.26).
- Next: compare the first live trades of both with their paper books.

- 2026-12-25 (Faisal): N2, NS3 and NS4 are sized as on a $200 account = $3 risk a trade, while the balance is about $71 (he is adding money).
  Margin checks still use the real balance, so fewer trades fit at once until the money arrives. NS1 stays at $30.

## EXP013 (2026-12-25, NSET): search for 6 new edges, about 109 separate ideas, NONE passed the bar
Bar: win >= 50% and R:R >= 1:2 on realised trades. No bot change. Chosen on Binance 2020-24, shown on Binance 2025-26 and BingX. Scripts on chart-connector branch vm.
- **30 event ideas** (`n_new.py`: listing age, OI, whales vs crowd, premium, funding, all-time lows/highs, hedged or not). Two looked good; both fell later: "crowd extremely long" short earns no more than a random coin shorted in the same hour (BingX +0.24R vs +0.22R); "new low, BTC hedge" is the GAP tab's S1.
- **36 more with a same-hour random-coin control** (`n_new2.py`): none beats the control in both 2025-26 and BingX by a useful margin.
- **Far limit orders and 13 factors as 8 long / 8 short weekly baskets** (`n_new3.py`): short side 0 of 360 settings positive in all sets; factor baskets not stable.
- **Crash bid long** (`n_panic*.py`, 15m, 2020-26): every year 2020-24 positive, win 60-70%; 2025 35-45% and about 0R, 2026 about 0R. Many limits on 2025-10-10 were run through. Decayed, not for live.
- **30-alt basket as one trade, 28 ideas** (`n_index.py`, `n_index2.py`): one real lead. Short the basket when it breaks its 5-day low after a calm week (7-day hourly volatility in its own lowest 40% of 30 days), stop 4.5%, target 2R, 72 h: Binance 2020-26 188 trades, 53%, +0.23R, t 2.3; BingX 0.4/wk, 47%, 1:1.7, +0.19R (few trades). Opposite side loses (-0.30R on the 7-day version), random hours about 0, not-calm breaks about 0. Below the bar and only about 0.5 trades a week.
- **Worked:** the same-hour random control and unseen 2025-26 data removed every false edge. **Failed:** single-coin 1h signals of all kinds.
- **Next:** calm-week break as a filter or on smaller groups of coins to get more trades; not another sweep of single-coin 1h signals.

## EXP014 (2026-12-25, NSET): edge search goes on, learned model, funding error found, one near miss
No bot change. Scripts on chart-connector branch vm. Chosen on Binance 2020-24 unless said.
- **Funding error in older 1h tests:** `nfix_lane`, `n2_ideas`, `n_edge` and similar charge rate/8 per hour. Coins that settle every 1 or 4 h pay more. `vm/n_fund.py` gives the real settlements per hour; use it from now on. Live NS3 rechecked with it: BingX 1.7/wk, 66%, +0.244R, same as before.
- **Squeeze limit short on 1m bars** (`n_lim1m.py`, `n_sq.py`): first shown as +0.44R on BingX without funding. With funding and a 10-position cap about 0 (-0.08 to +0.10R), and 2020-24 mostly negative. Withdrawn. The two scripts also differ before funding; the cause was not found.
- **Near miss, "lonely squeeze" short** (`n_iso*.py`): coin up 5-30% in 24 h with funding <= -0.03%, limit 0.21% above the signal bar's high for 12 h, only if under 0.3% of traded coins filled the same way in 6 h and the 30-alt mean is down over 4 h; stop 8%, target 24%, 168 h. Real funding, R per trade: 2020 +0.21, 2021 +0.21, 2022 +0.57, 2023 +0.13, 2024 +0.20, 2025 +0.26, 2026 +0.36, BingX +0.41 (2.4/wk, 50%, 1:1.8). Binance win 36-52%. The 1m replay found only 13 trades (looser 0.5% version) and lost -0.23R, so not proven. Not live.
- **Learned model on 65 facts, every coin every 4 h** (`n_tab.py`, `n_ml.py`): no useful score on 2025-26 or BingX. That run used the old funding.
- **Running:** `vm/n_hunt.py`, repeat job in lane nser, on tables with real funding.
- **Next:** candidates from n_hunt must pass a minute replay with real funding before they are reported.

## EXP015 (2026-12-25, NSET; Faisal: build for the side and the market where the live engines are weak)
No bot change. Scripts on chart-connector branch vm: `n_gap.py`, `n_gap2.py`, `n_major.py`, `n_major2.py`. Rules chosen on Binance 2020-24, real funding.
- **Map (BingX, last year, share of hours):** old bull (BTC over its 30-day mean for 96 h+ and 30d > +5%) 19%, new bull 13%, flat (30d within 5%) 37%, bear 37%. LONG is allowed only through N2: 31% of old bull, 13% of new bull, 4% of flat, 0% of bear. The other three engines are short only. The gap is the long side.
- **Alt longs:** 1,264 rules by market type, then 8,307 switched on by the alts themselves. 194 were good in every year 2020-24, 1 held on 2025-26 and BingX (all rules: 5%). Alt longs broke in 2025-26.
- **Big coins, long:** over the 20-day high, BTC over its 200-day mean, stop 2.5 average day ranges, 168 h. Nine coins picked with today's list: 51% / 53% / BingX 47%, +0.23 / +0.30 / +0.34R (2R target).
  Same rule on the top 10 by volume AT THE TIME: 2020-24 400 trades 50% 1:1.7 +0.21R (weekly t 1.5), 2025-26 87 trades 46% 1:1.5 +0.10R, BingX 16 trades 44% 1:2.1 +0.21R. Every active year positive, but half the edge on unseen data came from hindsight in the coin list. Worst drawdown -12.3R. About 2 trades a week while on.
- **Not live:** under 50% win on unseen data, and it is off now (BTC 49,384, 200-day mean 68,556).
- **Bad control, do not reuse:** "other hour" in n_major2 draws from 15 days either side of the breakout, so it knows the rise. Use "other coin" (+0.09R / -0.01R).
- **Next:** stop 1.5 day ranges with a 3R target was better (+0.30 / +0.27 / +0.66R, 45% win) but was seen after the fact; it needs fresh data.

## EXP016 (2026-12-25, NSET; Faisal: fix NS4 first): NS4 off while BTC is deep under its 200-day mean, LIVE + paper
- **Remeasured the live rule** (own code `vm/n_ns4.py`, real funding, R per trade): Binance 2020-24 432 trades 57% +0.30; 2025-26 344 trades 53% +0.15; BingX 105 trades 51% +0.07. So the fade the BOT and GAP tabs saw is real.
- **Where it loses:** new bulls inside a deep bear. All loose entries with BTC more than 10% under its 200-day mean: 2023-24 -0.60, 2025-26 -0.14, BingX -0.23 (2020-22 +0.12).
- **Change:** no new NS4 trade while BTC is more than 10% under the mean of its last 200 finished daily closes; unknown mean = no trade. Open trades, exits, size, hedge unchanged.
- **After:** 2020-24 354 trades 59% 1:1.5 +0.37; 2025-26 222 trades 55% 1:1.3 +0.25; BingX 46 trades 48% 1:1.6 +0.18 (about 1 a week). At $3 risk per week: +$1.56 / +$1.60 / +$0.52.
- **Limits:** the level was looked at on all sets (0% gives BingX 0.00, -5% +0.06, -10% +0.18), so BingX is weak proof; without its best 3 coins BingX is +0.04. Still under the bar (50% and 1:2).
- **Failed:** 2,592 other versions (age, BTC move, weakness, funding, volume, exits). The best on 2020-24 gave about 0 on BingX. No hedge or half hedge: not better.
- **Effect now:** BTC is about 28% under its 200-day mean, so NS4 stays off until that shrinks to 10%.
- **Next:** compare the first live trades with paper.

## EXP017 (2026-12-26 NZ) Bull basket: first candidate for the long side
- **Changed:** no bot change. New test `vm/n_pair.py`, `n_pair2/3/5/6.py`: one trade = a basket of coins. The BingX test data was found broken and rebuilt (`vm/n_full.py`).
- **Rule:** BTC over its 200-day and its 30-day mean. At 00 UTC, from the 80 most traded coins (crypto only), LONG the 8 nearest their 30-day high, SHORT the 8 farthest, equal dollars. Basket stop 10% of one side, target 30%, at most 480 h, a 50% stop on every leg. New basket at most every 3 days, at most 3 open.
- **Result, every start day (overlapping), real funding and cost:** Binance 2020-24 698 starts 55% 1:2.0 +0.57R; 2025-26 195 starts 59% 1:1.7 +0.60R; BingX 52 starts 63% 1:1.9 +0.75R.
- **As a real book:** 2020-24 179 trades 55% 1:2.1 +0.64R, drawdown 12.1R; 2025-26 50 trades 64% 1:1.5 +0.66R, 4.5R; BingX 14 trades 50% 1:1.7 +0.36R, 4.7R.
- **Worked:** random coins give -0.06R; 2020, 21, 23, 24, 25, 26 all positive with the 8%/12% base; all 160 stop/target/hold sets positive on 2025-26; best 3 coins 18-19% of the profit.
- **Frozen rule on BingX prices not used before** (`n_pair7.py`, v3 1h, Jul 2024 - Nov 2025, 466 of 525 coins with Binance funding): 237 starts 59% 1:1.6 +0.54R, random coins -0.23R; book 63 trades 60% 1:1.6 +0.56R, drawdown 5.1R, about 0.9 a week, about $1.45 a week at $3 risk. Losing months: Sep 2024, Jul and Oct 2025. Same calendar months as the Binance test, so a second exchange, not a new period. Coins delisted before Nov 2025 are missing.
- **Stop on 15m closes** (`n_pair8.py`, Binance, funding left out): same result as hourly closes. Books 2020-21 58% 1:2.6, 2022-23 52% 1:1.7, 2024 46% 1:1.5 (+0.13R, the weak year), 2025-26 64% 1:1.8. A stopped trade loses 1.03-1.06R on average, worst 1.73R. BingX 1m could not be used (only 2-6 of 16 legs have prices in Sep-Oct 2026).
- **Account:** $3 risk = $30 a side, $3.75 a leg; 3 baskets = $180 notional, about $36 margin at 5x.
- **Weak:** the first BingX set has only Aug-Oct 2026 (14 trades, 3 months). 3 or 5 coins a side fail on BingX, so 16 legs are needed. The 10%/30%/480 h exit was one of four compared with all data in view. Hourly closes, no 1m replay. Off now (BTC far under the 200-day mean).
- **Data error found:** the shared BingX panel misses about 24% of the hours. NS4 with the 200-day rule on complete data: 52 trades 44% 1:1.7 +0.16R (EXP016 said 46, 48%, +0.18R); the part that is cut made +0.09R there, so BingX barely supports the fix, Binance does. NS3 on complete data: 1.6/wk 64% +0.21R.
- **Failed:** bear market baskets: 6 of 103 rules hold. Flat market: win over 50% but R:R only 1:1.1 to 1:1.3.
- **Next:** 1m replay of the basket stop, minimum order sizes for 16 legs, then paper. Big-coin long, lonely squeeze and N2 again on complete BingX data. The n_hunt table is being rebuilt on it.

## EXP018 (2026-12-26, NSET; Faisal: "eki jaigate keno khujcis", at least 10 trades a week, rethink every 30 minutes without an edge)
- **Changed:** no bot change. New way of working: after each 30 minutes without an edge, write down WHY, then search from that answer. Scripts on branch vm: `n_thin.py`, `n_fast.py`.
- **Checked first:** GAP_HUNT_LOG.md and DUET_RESULTS.md (n4paper). Liquidation, listing, delisting, unlock, funding settlement, BingX-Binance gap, 1m crash buying: already tested by other tabs, nearly all dead. Not repeated.
- **Round 1, thought: every search dropped coins under $1M a day, NS1 lives near them.** BingX coins $30k-$1M a day, 491 coins, Jun 2024 - Dec 2026, all rules of 1-3 facts (35.6M looked at). Chosen on Jul 2024 - Sep 2025, 3,983 books on unseen Oct 2025 - Dec 2026: 42% positive, 1% with win >= 50% and +0.25R, mean -0.00R (short) and -0.03R (long). **Failed.**
- **Round 2, thought: one coin's direction does not carry over, the ranking between coins does (EXP017), so make it fast for more trades.** Baskets of 8, held 12-72 h, 14 facts, 3 modes, 6 market types, 24,192 rules. Every year 2020-24 positive: 112; also positive on 2025-26 and BingX: 26; win >= 50% and +0.15R everywhere: 0. Best: flat market, short the 8 weakest of the last 24 h against BTC: 13/wk 51% +0.20R before 2025, 19/wk 44% -0.01R after. **Failed.**
- **Learned:** the ranking edge needs 2-3 weeks to pay; at 1-3 days cost and noise take it.
- **Next thought:** NS1 shorts fake spikes. The spikes that do NOT fall back within a day or so are the real ones (squeezed shorts must buy): test the LONG after a held spike, and NS1-type spikes on coins and stock perps it now skips.

## EXP019 (2026-12-26, NSET): rounds 3 and 4 of the 30-minute rethinking
No bot change. Scripts on branch vm: `n_spike.py`, `n_legs.py`. Chosen on Binance 2020-24, shown on Binance 2025-26, BingX Jun 2024 - Nov 2025 (BX1) and BingX last year (BX2).
- **Round 3, thought: a spike that holds is real, so go LONG after it** (12 spike sizes, 5 waiting times, 4 states, both sides, 36,672 rules). 231 good in every year 2020-24, 21 hold, 0 with win >= 50% everywhere. Best long (up 12% in 4 h, still at the high 3-6 h later): 14/wk 31% 1:2.2 +0.01R in 2025-26. **Failed.** Holding spikes neither fall nor rise reliably.
- **Round 4, thought: the 2-3 week ranking is what carries, so make every coin its own trade** (7 facts, both ends, 6 markets, 18,432 rules). 304 good before 2025, 166 (55%) hold: far better than single-coin signals. It is the SHORT side only, with BTC long beside it; longs: 1 of 40 hold.
  - 8 weakest of the last 7 days, BTC over its 200-day and 30-day mean, stop 20%, target 40%, 480 h: 54% 1:1.3 +0.18R / 56% 1:1.6 +0.36R / BX1 54% 1:1.5 +0.28R / BX2 54% 1:1.3 +0.19R. 3-5 trades a week, 1 a week on BX2. 2021 was -0.12R.
  - 8 farthest from the 30-day high, stop 30%, target 30%: 64-68% win, 1:0.9-1.0, +0.19 to +0.23R in all four, t 7.3, every year positive.
  - 4 weakest of the last 3 days, any market, no hedge, 12%/12%: 17-23 trades a week, 53-58% win, but 1:0.9 and only +0.02 to +0.09R.
- **Why not the bar:** 10 a week, 50% and 1:2 together means +0.5R x 10 a week. The stable effect is worth about +0.2 to +0.35R at 3-5 a week in a bull, or +0.05 to +0.09R at 20 a week in any market.
- **Overlap:** the bull version is a slower NS4, so it is a candidate to improve NS4, not a seventh engine.
- **Next thought:** all searches PICKED one rule; the weak effects are many and agree. Average them: one score per coin from all facts together, equal weights, short the bottom.
- **Do not restart Render while B10 (GAP, main account) holds trades:** the bot would adopt its shorts and put a 5% stop on its BTC long.

## EXP020 (2026-12-26, NSET): round 5, one averaged score per coin
No bot change. Script `vm/n_score.py`, same four sets as EXP019.
- **Thought:** picking the best rule picks luck, so average 8 facts with signs fixed beforehand, stops in units of the coin's own day range. 6 scores, both ends, 27,216 rules.
- **Result:** 459 good in every year 2020-24, 213 (46%) hold, 56 with win >= 50% and +0.12R in all four, none near 10 trades a week. Best by the weakest set: short the 2 weakest, BTC long beside, BTC over 200d and 30d mean, stop 1.5 day ranges, target 3x, 480 h: 51% 1:1.6 +0.23R / 63% 1:1.3 +0.39R / BX1 56% 1:1.6 +0.38R / BX2 64% 1:1.1 +0.27R at 0.5-2.4 a week. 2021 -0.10R. **Failed on trades and R:R.**
- **Learned:** averaging is no better than the single 7-day or 30-day-high ranking (EXP019). Longs of the strongest: +0.20 to +0.26R before 2025, -0.10R after. Four different roads (basket, legs, score, NS4) end at the same effect: weak alts lose to BTC in a bull, worth about +0.2 to +0.35R a trade.
- **Next thought:** the signal is not the limit, the PRICE is. Same weak-coin signals, but sell only into a bounce with a limit order: nearer stop, further target. The any-market signal of EXP019 (4 weakest of 3 days, 17-23 a week, 53-58% win, 1:0.9) has trades to spare for missed fills.

## EXP021 (2026-12-26, NSET): rounds 6 and 7, better entry price and US stock dips
No bot change. Scripts `vm/n_bounce.py`, `vm/n_stock.py`.
- **Round 6, thought: the signal is fine, the price is not. Sell weak coins only into a bounce (limit 0.3 / 0.6 / 1.0 day range up, 48 h).** 14,112 rules, 350 of the 509 that were good in every year 2020-24 hold. With 10+ trades a week and win >= 50% the best is still the market order: 4 weakest of 3 days, stop 1.2 day ranges, 1.5R, 168 h: 13-14 a week, 51-55%, 1:1.0-1.1, +0.03 to +0.08R. **Failed on R:R.**
  - Useful for NS4: 8 farthest from the 30-day high, BTC over 200d and 30d mean, BTC long beside, stop 1.2 day ranges, target 2R, 168 h. Limit +1.0: +0.20 / +0.23 / +0.35 / +0.49R, win 54-75%, every year 2020-26 positive, but 0.7-3 a week. Limit +0.6: +0.17 to +0.22R, 56-63%, 1.1-4.3 a week. Market order (1.5R): +0.12 / +0.26 / +0.23 / +0.13R.
- **Round 7, thought: leave crypto. US stock dips (27 of 27 years positive with a small target) with a limit and a wide target.** 632 stocks, 9 signals, 5,136 rules, 2000-2026. 0 rules with 10+ a week and win >= 50% in all periods; nothing at 10+ a week is above zero with a stop. Best: 5-day fall in an uptrend, limit 1.5 ATR lower: 2-3 a week, 53-54%, 1:1.0-1.1, +0.05 to +0.09R. **Failed.** The dip edge lives in the quick small exit; a wide target loses it.
- **After 7 rounds:** win rate and R:R trade against each other everywhere. Real effects on candles are worth +0.05 to +0.1R at 10+ a week or +0.2 to +0.4R at 1-5 a week in a bull. The bar (+0.5R at 10+ a week) is about five times that.
- **Next thought:** use what was proven to make the engines that already trade better: NS4 with the 30-day-high list and the limit entry, compared trade by trade with the live rule.

## EXP022 (2026-12-26, NSET): NS4 plus a second entry, a better NS4 (not live yet)
- **Changed:** no bot change. Script `vm/n_ns4c.py`. Live NS4 (with the -10% 200-day rule) against the EXP021 entry (daily 00 UTC, 8 of the 80 most traded farthest from their 30-day high, BTC over its 200-day and 30-day mean, limit +1.0 day range for 48 h, stop 1.2 day ranges, 2R, 168 h, BTC long beside) and both in one book (cap 12, one per coin).
- **$ a week at $3 risk, live alone -> both:** Binance 2020-24 +1.44 -> +2.88; 2025-26 +1.37 -> +3.15; BingX Jun 2024 - Nov 2025 +3.99 -> +6.78; BingX last year +0.42 -> +1.12.
- **Both:** 4.0 / 4.0 / 6.3 / 1.8 trades a week, win 56 / 57 / 59 / 55%, R:R 1:1.3 / 1.3 / 1.4 / 1.2. Every year 2020-26 positive.
- **Cost:** worst drawdown $83 -> $84, $25 -> $35, $19 -> $50, $18 -> $33. Up to 12 open = $36 at risk.
- **Limit +0.6 instead of +1.0:** more trades (2-7 a week), less per trade, BingX last year no gain. Prefer +1.0.
- **Limits:** the new entry was picked after seeing all four sets (EXP021). Hourly fills, no 1m replay. Off now (BTC 28% under its 200-day mean).
- **Lost time:** a job name already used on the VM is never run again. Always use a new name.
- **Next:** 1m or 15m check of the limit fills, then paper.

## EXP023 (2026-12-26) NS4 replaced: old weak-coin-only NS4 deleted, B10 is NS4 now (Faisal: "ns4 kono edge na totally dete kore okhane b10 boshe live hobe")
- Changed (niti-bot): old NS4 scan, live orders and paper book removed. NS4 = B10 on the VM (chart-connector vm/b10_live.py, service omee-b10-live, main account): O6 + weak coin (S2) + quiet 30-day-low break (A3), bull only (BTC over its 30-day mean), shared BTC-USDT LONG hedge, cap 16, $2 or 1% of equity.
- Changed (recognition): B10 opens CROSSED, this bot opens ISOLATED. A crossed coin SHORT or crossed BTC LONG that is in no book here = NS4: not adopted after a restart, no emergency stop from the sweep, coin blocked for N3/N5/N6B, open/close messages, journal and report line (tag nxs4). Close PnL: coin part from BingX income, BTC hedge part is estimated.
- Changed (switch): /stop, /start, /ns4_stop, /ns4_start reach B10 through the LONG leverage setting of NEO-USDC (3x = no new entries, 5x = go; a pair nobody trades, no order). B10 reads it before every entry; open trades keep stop, target and time exit.
- Changed (B10): the weak-coin leg takes no entry while BTC is more than 10% under its 200-day mean, unknown = no entry.
- Results: no new backtest. GAP's numbers for B10 without the 200-day rule, not re-run here: BingX 10.1 trades/wk, 52% win, RR 1:1.43, +0.24R, about +$4.77/wk at $2 risk, max drawdown $39; 2026 weak (Binance about +0.05R).
- Worked: offline test with fake positions (adopt, sweep, same-coin block, close message, failed position call, switch both ways, B10 routing with BTC -28% / -5%).
- Failed / open: a crossed position opened by hand would also be read as NS4 (shorts, or a BTC long). B10 trades only in a bull; the regime is BEAR now.
- Next: check the first real NS4 trade end to end (message, stop seen, journal PnL vs BingX income); re-run B10 on complete BingX data with the 200-day rule.

## EXP024 (2026-12-27, NSET): rounds 8 to 11, a real LONG edge but too few trades
No bot change. Scripts on branch vm: `n_sbk.py`, `n_idx.py`, `n_burst.py`, `n_burst2.py`, `n_burst_lane.py`. Sets: Binance 2020-24 (chosen here), Binance 2025-26, BingX Jun 2024 - Nov 2025, BingX last year.
- **Round 8, 632 US stocks, long-short baskets and earnings-size jumps, 2000-2026:** 3,132 rules, 0 with win >= 50% and 1:1.4 in all periods. Best: LONG after a jump to a 52-week high 2/wk 47-49% 1:1.6, only about +0.1R over random days of the same (surviving) stocks. **Failed.**
- **Round 9, trade the average of 60 alts as one market:** 0 at the bar, but after a sudden jump of the whole alt market LONG the leaders is positive in every year 2020-26, 1-2 events a month.
- **Round 10, every leader its own trade (28,800 rules):** jump of the alt index (4h >= 2.5 sd or 12h >= 2 sd or 1h >= 3 sd), alt index over its 30-day mean -> LONG the 5 coins nearest their 30-day high, stop 2.5 day moves, target 2R, 72 h. 3.4/wk 54% 1:1.55 +0.18R | 2.1/wk 50% 1:1.70 +0.18R | 3.3/wk 50% 1:1.70 +0.17R | 2.9/wk 53% 1:1.53 +0.19R. Every year positive, per-event t 4.6, random hours about 0. **Good edge, below the bar on trades and R:R.** Hourly bars, no minute check yet.
- **Learned:** the same pipeline on invented random prices gives t up to 3.8, so t under 4.5 means nothing here.
- **Round 11:** more events and market-based exits (`n_burst2_1227a`), then `n_burst_lane` keeps searching by itself in lane nser (replaces n_hunt: 3.9M ideas, 0 pass).
- **Next:** read results/n_burst_lane.txt; minute check of the best one.

## EXP025 (2026-12-29, NSET): N2 (code N5) live risk $3 -> $2, NS4 (B10) $2 -> $3 (Faisal)
- NS4: since 12-27 22:12 UTC $3 a trade, equity limit 1% -> 2% (it really risked $1.63 before). Loss halt unchanged (20% of equity).
- N2: `N5_RISK_USD` 3 -> 2. Why: four engines in one account with margin (`results/bot_margin/summary.txt`, start $156, NS4 at $2): four markets PnL +2538 -> +2523, loss 6440 -> 6101; BingX since 2026-09 PnL +161 -> +173, deepest fall 65 -> 48; Binance 2024-25 bull fall 171 -> 107; one market got worse (bear 107 -> 116).
- Alt-burst long: 335 runs, 2.9M settings, none meets the whole bar.

## EXP026 (2026-12-29, NSET): scalping for the weak market (Faisal: "ei bazar e trade kore emon scalping dekho")
No bot change. Scripts on branch vm: `n_sc1.py`, `n3_floor.py`. ZONE had already tested 1 minute follow, fade, nets and trees on big coins: nothing.
- **Fast spikes and drops traded back (4-12% in 15-60 min, out in 4-48 h, both sides, 93,312 rules, Binance 2021-26 + BingX Sep-Dec):** 87 positive in all three sets, 0 with win >= 50% and 10+/wk in all. Best: short 8%+ in 1 h with 5x volume while BTC is under its 30-day mean and calm: every year positive but only +0.01..+0.07R before funding. **Failed.**
- **NS1 with a lower volume floor (12% spike, BTC 24h >= -2% gate, 0.15% a side, no funding):** small-coin volume on BingX fell since November, so the $1M floor cuts most signals. Nov 1 - Dec 26: $1M 9.5/wk 68% 1:0.84 +0.23R, worst fall 3.6R -> $500k 21.4/wk 64% 1:0.80 +0.15R, worst fall 10.7R. Dec 2025 - Oct 2026: 19.7/wk +0.07R -> 21.7/wk +0.07R. The $500k-$1M coins alone: +0.11R since November, +0.01R before. Under $300k about 0. A 10% or 8% spike is weaker per trade.
- **Next:** if Faisal says yes, floor $500k with half size ($3) for the $500k-$1M coins.

## EXP027 (2026-12-29, NSET): NS1 (code N3) volume floor $1M -> $500k LIVE, half size under $1M (Faisal: "haa koro")
- `N3["min_q24"]` 1e6 -> 5e5. Coins with $500k-$1M a day on BingX trade $15 notional ($3 at the 20% stop), others $30 ($6) as before. Paper uses the same. Everything else unchanged (12% spike, BTC 24h gate, cap 10, 48 h).
- Expected from `vm/n3_floor.py` (no funding): since November about 21 trades a week, 64% win, about +$17/wk; Dec 2025 - Oct 2026 the added coins earned about 0.
- Check after about 20 closed trades of the added coins: if they lose, put the floor back to $1M.

## EXP028 (2026-12-29, ZONE): NS5 = paper engine NT / NP1 goes LIVE, $3 risk (Faisal: "ns5 kore np1 k live koro. 3 dollar risk rakho")
- **Rule unchanged from paper:** SHORT when 12h return < -4.401%, 24h return minus the coin mean > +4.561%, funding < 0.0004%. Stop 3 x ATR24, target 6 x ATR24, out after 24 h, closed when a BTC 1h candle rises 2% or more.
- **Size:** $3 / stop distance (paper: $20 notional, about $2.3), 4 trades at most, one engine per coin, BingX minimum order may not push the risk over $3.60. Own brake: no new trade once the realised NS5 result is -$20 (`NS5_MAX_LOSS`).
- **Paper copy off:** the NP1 place is empty for a new strategy. Open NT paper trades run to their own exit, history stays.
- **No trade without a stop:** if BingX fills the entry and refuses the stop or the close (109400) or a call times out, the position stays in the book and every 20 s the stop or the close is tried again (`ns5_guard`). Other engines still have the old path.
- **Evidence:** paper 12-20..12-28 35 closed, 63% win, +$24.04 (one trade +$8.55). BingX backtest 59% win, +$3.89/wk at $20. Binance 2024 negative. Weak spot: win/loss size about 1:1.24.
- **Tests:** 11 offline cases with a fake exchange (size, repeat signal, BTC guard, 24 h exit, stop refused, blocked coin, timeout, cap, held coin, minimum order, brake).
- **Next:** compare the first live fills with the signal price; look again after 30 closed trades.

## EXP029 (2026-12-29, NSET): a long that balances the short live set (Faisal: "tahole long khojo. balanced it")
Read-only tests on branch vm: `n_bal.py`, `n_balmin.py`, `n_baloff.py`. New paper service `omee-np1-paper` = NP1 (`np1_paper.py`), no orders. niti-bot unchanged.
- **Idea:** a long is judged inside the account with NS1 $6, N2 $2, NS3 $3, NS4 $3, NS5 $3 (BOT's trade lists, margin limit, start $164).
- **NP1 = alt jump long, 10 coins nearest their 30-day high, stop 2.5 day moves, 2.5R, 72 h, index over its 30d mean or BTC over its 200d mean.** Account $/wk without -> with NP1 at $2: 2020-21 4.30 -> 7.80, 2022 5.74 -> 6.17, 2023-24 8.46 -> 10.49, 2025-26 14.31 -> 15.61, BingX last year 14.60 -> 16.76. All: 9.35 -> 11.38. Deepest falls summed $510 -> $548.
- **It is an extra earner, not a real hedge:** weekly link with the rest about 0 (-0.21 .. +0.06). In the worst weeks of the live set it earned +$59, -$5, +$12, +$98, -$1.
- **Minute check:** entering 1-5 minutes late changes nothing, but only 14 trades had minute data (Sep-Nov 2026) and those lost, -0.24R.
- **Switch off (like now):** the same jumps earn about 0 (-0.20 .. +0.21R), so the switch stays.
- **Next:** a long for the bear state; NP2 (crash long, ZONE) is the one on paper for it.

## EXP030 (2026-12-29, NSET): no position without a stop (Faisal: "humm thik kor")
- **Changed:** NS1 (n3), N2 (n5), NS3 (n6b). A refused stop or a timeout after the entry: the real position is checked, kept in the book and stop/close is retried every 20-30 s with a Telegram alert. An exit is booked and its stop cancelled only after BingX shows the position closed, else retried (also NS5). Entries, exits, sizes unchanged.
- **Test:** 39 offline cases with fake BingX replies (13 per engine), all right. Not seen on a real refused stop yet.
- NP1 (EXP029) stays on paper. **Next:** a new edge.

## EXP031 (2026-12-29, NSET): new edge search, looking at our own shorts, a hedge, and groups of coins (Faisal: "new edge khoj")
No bot change. Scripts on branch vm: `n_fail.py`, `n_hedge.py`, `n_peer.py`, `n_mkt_lane.py`. Three separate ideas, none passed.
- **LONG a coin when our own short on it is stopped (2,268 rules, both ways, also after a win and after 3+ stops in 12 h):** any engine: about 0R. Best: after an NS5 stop with alts over their 30d mean, +0.15 / +0.23 / +0.25R but 31-37% win, under 1 a week. **Failed.**
- **A LONG leg (BTC or 10 leading alts) beside every naked short (180 versions):** profit now $9.35/wk, falls $510. Best $9.52 / $506. Full hedge $6.67-7.40/wk and falls $496-544. The naked shorts earn from the market fall itself, a hedge takes that away. **Failed.**
- **8 related coins jump together -> trade the coin (5,562 rules):** 0 good in every year. Best LONG +0.14..+0.22R at 1-4 a week. **Failed.**
- **Found on the way, NS5 (live, $3):** BOT's trade list with 4 places: Binance 2020-24 48-51% win, -0.03R; 2025-26 58% 1:0.82 +0.03R; BingX last year 59% 1:0.77 +0.02R (about $0.06 a trade). The 9 good paper days are not typical.
- **Next:** `n_mkt_lane` (repeat job, replaces n_burst_lane): random market events x coin rankings, LONG and SHORT. Read results/n_mkt_lane.txt.

## EXP032 (2026-12-29, ZONE): NS5 v2 LIVE, the repair (Faisal: "ns5 k fix kor")
- **Why v1 lost:** real funding was never charged in its old test, and in a weak alt market the short coin bounces with everything. With under 30% of coins over their 1h EMA50 it lost on all four Binance sets; almost no trade reached the 6 ATR target.
- **Changed:** 12h < -6%, 24h over the coin mean > 6% (was 4.4 / 4.6), only while > 30% of coins ($200k+ a day) are over their 1h EMA50, stop 2 x ATR24, target 3 x ATR24, 48 h (was 3 / 6 / 24 h). Same: funding < 0.0004%, market entry, BTC guard, 4 trades, $3 risk, brake -$20.
- **Results, all costs and real funding, $3 risk (v1 -> v2, $ a week):** BingX last year +0.70 -> +2.73 (6.1/wk, 60%, 1:0.96, worst fall $38); Binance 2025-26 +1.97 -> +2.66 (10.2/wk, 59%, $46); 2023-24 -0.69 -> +0.43 (2.3/wk, 56%, $50); 2022 -0.98 -> +1.32 (1.7/wk, 66%, $9); 2020-21 -0.51 -> +0.16 (0.6/wk, 54%, $22).
- **Checks:** all 20 neighbours around it (signal 4.4 to 8%, share 20 to 50%) positive in 2022, 2023-24, 2025-26 and BingX, 18 of 20 in 2020-21. For the 40% version: extra cost of 0.3% survives, 3 best coins out survives, a random calm coin in such hours loses.
- **Failed:** a limit entry 0.5 ATR higher looked like +$4/wk but was look-ahead (the book knew which limits fill); run hour by hour it loses on BingX and Binance 2025-26. Never judge a limit entry with a book that skips unfilled orders.
- **Limits:** win/loss size about 1:1, not the wanted 1:2. The share limit was picked after seeing all sets. The -$20 brake is inside a normal fall of this engine.
- **Next:** look again after 30 closed trades.

## EXP033 (2026-12-29, NSET): calm-coin long, alone and with NP1 in the live account (Faisal: "humm chalau")
No bot change. `vm/n_two.py calm`, event found by `n_mkt_lane` (1.2M rules tried, so the choice is partly luck).
- **Rule:** BTC over its 200d mean and up 2 sd in 72 h (pause 8 h) -> LONG the 10 calmest of the 120 biggest coins, stop 3 day moves, 2R, 120 h.
- **Result:** Binance 2020-24 2.3/wk 62% 1:1.73 +0.42R; 2025-26 1.4/wk 67% 1:1.90 +0.50R; BingX 24-25 2.1/wk 57% 1:1.78 +0.34R; BingX last year 0.9/wk 67% 1:2.09 +0.68R. Every active year positive, t 5.9. Random hours 36-49% win, about 0R. BingX best 3 coins 24% of the profit. Nearly all other rankings after the same event are positive too, so the event is the edge.
- **More trades cost the edge:** jump 1.5 sd 20 coins 2-7/wk +0.04..+0.35R; 1 sd 20 coins 3.5-12/wk -0.10..+0.13R.
- **With NP1:** together BingX last year 6.7/wk 52% 1:1.73 +0.25R. Account (NS5 v2 in it) live $10.55/wk falls $474 -> +NP1 $12.47 / $525 -> +both at $2 $13.44 / $559. On BingX last year $17.3 -> $18.9 -> $19.2.
- **Status:** candidate, under 10 trades a week, off now (BTC 28% under its 200d mean), no minute check.

## EXP034 (2026-12-29, NSET): LONG only while BTC is under its 200d mean (Faisal: "humm chalau")
No bot change. `vm/n_two.py bear 0|1|2` and `bacc`. 15 market events, 4,075 rules, judged on bear hours only.
- **Middle rule about 0R.** Buying after a fall (alts or BTC down 2.5 sd): 3 of 864 rules positive in all four sets. **Failed.**
- **Only lead:** alts up 2 sd in 24 h -> LONG the 20 of the 120 biggest coins farthest under their 30d high, stop 1.5 day moves, 2R, 72 h. BingX last year 5.1/wk 49% 1:1.65 +0.18R, Binance 2025-26 47% 1:1.71 +0.15R, 2020-24 49% 1:1.43 +0.14R, t 1.7.
- **Why it does not pass:** at 1.5 sd BingX last year is -0.04R and at 2.5 sd -0.02R, 12 h instead of 24 h -0.18R. Good at one setting only = probably luck. Win under 50%, only 27 events on BingX last year.
- **In the account at $2:** $10.55 -> $11.13/wk, falls $474 -> $517. It helped in the short set's bad weeks in 2022 (+$190), hardly elsewhere (+$13 BingX).
- **Next:** not another alt long in a bear. Look at other markets on BingX (gold, stock indexes) or at shorts that pay in the present market.

## EXP035 (2026-12-30, NSET): 10 trades a day in the present market (Faisal: "ei bazar e shob strategy milai minimum 10 ta trade")
No bot change. Scripts on branch vm: `n_quiet.py`, `n_clock.py`, `n_count.py`, `n_caps.py`, `n_ns5cap.py`, `n_ns5acct.py`. ZONE and SCALP1M have the same goal: a DAY, not a week.
- **Where we are:** the live set in BOT's lists since Nov 1: 5.6 a day (NS1 2.7, NS5 v2 2.0, N2 0.5, NS3 0.4, NS4 0.0), +$21.7/wk, middle day 5, 7% of days with 10+. Real life: 3 live entries 12-25..12-28, 7 on 12-29 after the NS1 floor and NS5 v2.
- **Failed, 5-12% one-hour moves of thin coins (up -> SHORT, down -> LONG), by market state:** 11,520 rules, 1 positive in all five sets and that is NS1's own 12% spike. The smaller spikes that paid since November (n3_floor, no funding) are about 0 with funding.
- **Failed, by the clock (every 4-48 h, 8 rankings, only BTC under its 200d mean):** 17,280 rules, 36 positive in all four, 0 in every year. Best about +0.02..+0.05R at 1.5-5 a day.
- **Works a little, NS5 milder signal and more places** (12h < -4%, 24h over the mean > 3%, 12 places, $2 instead of $3; rest unchanged). NS5 alone, last 60 days on BingX 4.1/day 59% 1:1.05 +0.185R, BingX year +0.086R, Binance 2025-26 +0.070R, 2023-24 -0.013R, 2022 +0.050R, 2020-21 +0.010R. In the $177 account, last 60 days: 5.4 -> 7.5 a day, $20.9 -> $22.0/wk, days with 10+ 7% -> 32%, fall $48 -> $59. All sets together $10.61 -> $10.39/wk: more trades, not more money.
- **Safer version** 5%/5%, 8 places, $3: 6.4 a day, $21.9/wk, all sets $10.98/wk.
- **Careful:** the last 60 days were looked at when choosing.
- **Next:** Faisal's yes or no for the milder NS5. Rest of the gap: NP6 basket (SCALP1M), ZONE's single legs, NP5.

## EXP036 (2027-01-01): NS5 v3, bigger wins than losses, $2 (Faisal's yes)
- Why: v2 average win $2.5 < average loss $2.8; entries while the coin was still falling earned about nothing.
- Changed (NS5 only): 12h fall 5-18%, 24h over coin mean 4-40%, last 1h candle green, ATR24 <= 10%, funding paid 8h > -0.6% and 72h > -10%,
  BingX funding < 0.0004% unless 0.02% above Binance, never 0.03% or more below Binance; stop 1.5 ATR, TP 6 ATR, 96 h, cap 8, risk $2.
  Same: > 30% alts over 1h EMA50, BTC guard, -$20 brake. Open v2 trades keep their own stop, TP and time.
- Binance funding: new Supabase edge function `bn-funding` (verify_jwt). If it is unreachable the rule runs on BingX funding only
  (that variant tested too: 8.6/wk, 51%, 1:1.51, $+5/wk at $2, worst fall $52, brake within 40 trades 26%).
- Test (BingX live 1h candles 2025-12-21..2026-12-20, real funding, live-like slippage): 9.9/wk, win 52%, 1:1.49, $+6/wk at $2,
  worst fall $39, brake within 40 trades 10%. Live code vs backtest signals: 777 of 779 the same, 0 extra.
- Weak spots: 15-20 Dec 2026 (unseen) 2 wins of 10; Binance 2025 win 40%; Binance 2023-24 about zero; BingX volume before 20 Nov 2026 was inflated.
- Next: first live trades against the backtest (entry price, stop fill); route line "[NS5 ROUTE]" in the log.

### EXP036 follow-up (2027-01-01): state saving fix
- Cause: one Supabase HTTP 500 (2026-12-31 07:56 UTC) made state_put stop saving until restart, so the restart loaded stale books.
- Fix: 408/429/5xx on save are retried; PROVE-USDT and CLAWDE-USDT (NS5 v2, 48h) put back into the NS5 book at startup.
- Next: confirm after deploy that both show in nx_books.ns5.open.

## EXP037 (2027-01-02): new N2 and new NS3 live, $2 each (Faisal: "n3 & n2 code lilhe live kore dau")
- Why: old N2 average win about equal to its average loss (stop too far away), old NS3 only 1 to 2 trades a week.
- Names: N2 = engine n5 (N5), NS3 = engine n6b (N6B). NS1 (N3), NS4, NS5 unchanged. Both are scanned every hour by `n23_scan`, before the other engines.
- N2 now: 4h bars rebuilt every hour from 1h bars, box 30 bars (was 40), coin volume >= $200k a day (was $1M), at least 2 coins and 1.5% of the liquid
  coins break the same way in the same hour, BTC over 0.5% / 1% (or ETH 0.75% / 1.5%) the same way in 4h / 24h, longs only with BTC over +5% in 72h,
  24h pause per coin and side, stop 0.4 x the old distance, target 5 x the stop (was 2R), 240h, 8 open a side. Same: box <= 30%, EMA50 and EMA800 shares.
- NS3 now: SHORT when a top-220 coin closes under its 168h box (box <= 20%) after paying funding over 72h, BTC under -1% in 4h and 24h and not over +3%
  in 7 days, 8h pause per coin, stop 0.6 box, target 2 boxes, 336h, 20 open. All new NS3 trades close when BTC is over +3% in 7 days.
- Both: no new short while yesterday's BTC close is more than 28% under its 200-day mean, or while BTC is restless (336h volatility over 1.25 x its
  90-day median) and 40% of the coins were washed out in the last 24h. At most 5 new an hour a side together, N2 first, names in order. Missing data =
  no new trade that hour. BingX minimum order may raise the risk to $3, not more. Trades of the old rules keep their own stop, target and time.
- Tests (BingX 1h candles, fees, funding, slippage), rules alone: N2 last year 13.2/wk 56% 1:2.01, mid 2024-2025 14.3/wk 59% 1:2.03, Binance 2022-26
  55-64%, 2020-21 loses (PF 0.82). NS3 last year 15.8/wk 52% 1:2.18, 2025 14.5/wk 55% 1:2.17, Binance 2023 loses (29% win).
- $200 account with NS1, NS4, NS5 as live: last year +$25.5/wk, worst fall $88 (before +$16.7 / $68); 2025 +$26.3 / $128 (before +$15.8 / $94).
  N2 and NS3 together 10.2 trades a week, 51-54% win, 1:2.1-2.2. Expect about 50% win live.
- Code check: the bot's own functions run over every hour of 2025-12-21..2026-12-14 give 1,243 of 1,248 tested N2 signals and 2,272 of 2,288 NS3
  signals, same stops and targets; 8 months of 2025 give 771 of 772 and 699 of 701. 37 tests of order, limits, restart and failures on a fake exchange passed. NS5 and the paper engines gave the same
  log lines in the old and the new file.
- Weak spots: slowly rising markets like 2021 and 2023; signals come in clusters; about 1 week in 5 has none. With BTC about 30% under its 200-day mean
  both take no new short now.
- Next: compare the first live trades with the tested entry, stop and target. Way back: commit 443852a.

### EXP037 follow-up (2027-01-02): EMA800 share of N2 right after a restart
- Found in the first live log: BingX gives 1,000 candles a call (1,440 asked), so an EMA800 that starts there is 8% off. On old data the share of
  coins under EMA800 was off by 2 points on average and 6% of the N2 signals could fall on the wrong side of the 45 / 55 / 92% limits after a restart.
- Fix: a background thread loads up to 2,000 older candles per coin once after a start (`n23_seed_step`), used only by N2. Replays that get 1,000
  candles a call now give the same signals as the full history (four periods, 607 of 607; without the fix 50 of 204 missing in September 2026).
- Rules, sizes, NS1, NS4 and NS5 unchanged.
