# tradesim 1.6.0: fixes of the 2026-12-23 audit

Never read this as "the engine is correct". It lists what was found, fixed and measured, and what was not looked at.
LLM2 side and per-pair tables: `Xxobster/llm2`, `docs/reports/live/BACKTEST_ENGINE_AUDIT_2026-12-23.md`.

## The switch

`SimConfig.engine_rules` is `"1.6"` by default. `"1.5"`, or the environment variable `TRADESIM_ENGINE_RULES=1.5`,
runs the behaviour of 1.5.1. Checked: same trades, field by field, on 750 random configurations (about 11,650 trades).
A job pinned to a **source hash** or to `ENGINE_VERSION == "1.5.1"` still sees new files: run it from commit `a5b0a72`.

## What changes under the 1.6 rules

| # | 1.5.1 | 1.6 | Who can meet it |
|---|---|---|---|
| 1 | Two take-profit legs, the first gapped at the open, the second hit in the same bar: an empty position stays open and blocks the symbol | The second leg closes the position | half-exit strategies, very rare |
| 2 | Fill minute that opens beyond the target: the target could be paid although the stop was in the same minute | The path after the fill starts at the fill; the stop wins | resting limits, 1 trade in 13,149 on real EMA runs |
| 3 | Entry bar with missing minutes: resolved on the minutes that remain, can pay a target | `SKIP_TOUCH_INCOMPLETE` | callers without a hole check (LLM2 loaders already refuse holes) |
| 4 | Several symbols in one wallet: an entry could be sized on a profit another symbol makes later in the same bar | Every symbol enters before any symbol exits | multi-symbol wallets |
| 5 | Take-profit already behind the fill (absolute targets): booked as a target | `SKIP_INVALID_TARGET_GEOMETRY` | strategies with absolute targets |
| 6 | Trailing stop, price-triggered break-even, MFE and MAE used prices printed before a limit fill | Only the part of the bar after the fill | trailing, MFE/MAE studies |
| 7 | `size_mult = 0` meant full size | No trade | sizing overlays |
| 8 | Slippage report left protective exits out | Included. Reporting only, PnL unchanged | reports |
| 9 | Duplicate leg labels, duplicate symbol streams, limit with `max_hold_bars < 1`: silently wrong | `ValueError` / `DataValidationError` | caller errors |
| 10 | `tradesim.episode`: stop price depended on a rejected rung; buffered stop compared unbuffered with a rung; funding boundary ignored | Fixed | no caller yet; needed before the LLM2 multi-order replay |

Tests: `packages/tradesim/tests/test_engine_rules_1_6.py`, each shows the old and the new result.

## Measured effect

Real one-minute data 2022-01 to 2026-11, live one-order rule, maker and stress costs, 11 EMA long, 3 EMA short and
5 tweaked settings: no total (trades, R, profit factor) changes on any of them. Past negative results are not explained
by these defects.

## Left as they are, on purpose

- A market entry exactly at a funding settlement pays it (FUND-005). Live enters some seconds later and does not. About 0.8 to
  1.7 bp per settlement, mostly 4h market entries.
- Maximum hold: the Last mode charges funding for the whole expiry bar, the Mark mode does not.
- A stop inside the fill minute counts even when it may have come before the fill (EXEC-022): conservative by design.

## Not checked

Real Mark data, Bybit prices, cross margin, partial fills on real order books, data after 2026-11-30.

## leakage 1.1.0

`check_prefix_invariance` compared a few evenly spaced prefixes (3 by default), so a leak of a few bars in a signal that rarely fires passed.
It now adds 20 random cuts and 20 cuts on bars where a sparse column has an event, compares text columns, and flags a
value the full history withholds. On 20 real SOL windows, five planted sparse leaks passed 6 to 18 times out of 20
before, 0 now; the causal control still passes 20 out of 20. `tail_cuts=0` gives the previous cuts. The builder runs
up to 40 more times.
A dataset that passed before can now fail: that is the point; read the finding before using the old verdict.
