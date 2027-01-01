#!/usr/bin/env python
"""Would a bot on Binance or Bitstamp decide what the backtest decided?

For every ranked strategy, on sampled 2018-2026 bars, the target a bot computes
from the candles it would fetch is compared with the full backtest's target on
spot, [0, 1]. ``tests/test_live.py`` cannot see this: its "backtest" side is cut
to the same short window as the live side.

A strategy whose target differs by more than the bot's own 10% no-trade band on
any sampled bar needs more candles than its warmup. Writes
``reports/all_strategies/bot_readiness.csv``.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from all_strategies_rank import OUT, candidates, make, registered
from fair_protocol import START, load_btc

BARS = 20
BAND = 0.10  # tradebot.bot.BotConfig.min_rebalance
WINDOWS = {"warmup": 0, "2 years": 2 * 365 * 288}
# Decisions that read the account, so nothing can be precomputed. Checked by hand.
ACCOUNT = {
    "buy_and_hold": "ready", "macd_cross": "ready", "macd_rsi": "ready", "rsi_reversion": "ready",
    "r128_conservative_ev_band": "ready", "r128_novel_adaptive_band": "ready",
    "kelly_regime_v12_cppi_conservative": "must save state", "kelly_regime_v12_cppi_hurst": "must save state",
    "r93_gz_scaled_kelly": "must save state", "r129_conservative_per_expert_band": "must save state",
    "r129_novel_bucket_band": "must save state", "r130_cape_commission_avoidant": "must save state",
}
_DF = None


def one(name: str) -> dict:
    global _DF
    if _DF is None:
        _DF = load_btc()  # from 2015, exactly what the ranking runs on
    strategy = make(name)
    row = dict(strategy=name, warmup_bars=strategy.warmup)
    if name in ACCOUNT:
        return row | dict(candles=ACCOUNT[name])
    full = strategy.prepare(_DF.copy())["target"].clip(0, 1).to_numpy()
    first = int(_DF.index.searchsorted(START))
    sample = np.random.default_rng(195).integers(first + 365 * 288, len(_DF), BARS)
    for label, bars in WINDOWS.items():
        bars = max(bars, strategy.warmup + 500)
        gaps = [abs(np.clip(make(name).prepare(_DF.iloc[max(0, t + 1 - bars):t + 1].copy())
                            ["target"].iloc[-1], 0, 1) - full[t]) for t in sample]
        row[f"wrong_on_{label}"] = float(np.mean(np.array(gaps) > BAND))
        if max(gaps) <= BAND:
            return row | dict(candles=label)
    return row | dict(candles="full history")


if __name__ == "__main__":
    with ProcessPoolExecutor(4) as pool:
        table = pd.DataFrame(pool.map(one, [*registered(), *candidates()]))
    table.to_csv(OUT / "bot_readiness.csv", index=False)
    print(table.candles.value_counts().to_string())
    print(table[table.candles == "full history"].to_string(index=False))
