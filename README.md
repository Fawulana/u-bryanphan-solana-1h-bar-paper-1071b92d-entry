# u-bryanphan-solana-1h-bar-paper-1071b92d-entry
[![make.fun · u-bryanphan-solana-1h-bar-paper-1071b92d](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/Fawulana/u-bryanphan-solana-1h-bar-paper-1071b92d-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/Fawulana/u-bryanphan-solana-1h-bar-paper-1071b92d-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`), written in pure Python 3 standard library.
It reads newline-delimited JSON on stdin (hello, batch..., done) and writes
one reply line per batch on stdout.

## Strategy

Equal-weight core across the whole universe with a binary, hysteresis
exposure switch driven by an equal-weight index of the universe:

- Enter at 95% exposure on the first tradable bar; top up to 100% at bar 6
  if no exit has triggered (this also guarantees the minimum trade count).
- Exit to 20% exposure when the index falls 2.0% from its running peak,
  confirmed by the fast (4-bar) EMA below the slow (12-bar) EMA. While
  defensive, the residual 20% is tilted toward the symbols trading furthest
  below their own 12-bar EMA, so a bounce is still partly captured.
- Re-enter to 100% when the index recovers 0.9% from its trough since the
  exit. The 2.0% / 0.9% hysteresis band keeps switches rare, which matters
  because every switch pays fees, slippage and pool impact on both sides.
- A hard stop switches defensive if equity itself draws down 12% from its
  peak, well inside the 25% guardrail.
- No exposure-raising trade starts in bars 64-71 of the expected 72-bar
  window (a late round trip cannot pay for its costs); if the window runs
  longer, normal rules resume from bar 72.
- Per-symbol weight is capped at 24%, target changes under 0.5% of equity
  are ignored, and an under-funded target (sell proceeds cannot fund buys
  in the same reply) is re-issued on the following batches.

Cross-sectional momentum/reversal tilts, per-symbol stops, dip ladders and
continuous trend-scaled exposure were all tested against this core on the
dev window, its mirror image and block-bootstrap paths; after costs they
consistently lost to the plain switch, so the shipped bot keeps only the
switch plus the defensive dip tilt.

## Validation (dev dataset, own simulator with fees/slippage/impact)

- 17 overlapping 72-bar slices of the dev window: median margin over
  buy-and-hold +$119, beat rate 82%, median 28 trades, worst max drawdown
  7.9%.
- Mirror-image (bull) version of the same slices: median margin -$22,
  beat rate 29% - the known cost of the defensive switch in a straight
  rally, paid for by the downside protection above.
- Full 136-bar dev window: margin +$610 over buy-and-hold, max drawdown
  4.9%.
- Two runs over the same bar stream produce byte-identical replies.

## Run

```sh
python3 main.py
```

The bot speaks the bars-replay/v1 line protocol on stdin/stdout; it needs
no network, no files and no environment variables.
