"""The one protocol every row of the strategy ranking is run under (R-195).

Four things made the earlier ranking unlike for unlike:

- **Start date.** Every strategy got $1,000 on 2017-01-01, but could only trade
  after its own warmup (0 to 395 days), while 2017 was BTC's strongest year.
  Here everyone warms up on 2015-2016 prices and may trade from 2017-01-01.
- **Opening position.** Most strategies order only when their target *changes*,
  so one that is already long when the account opens stayed flat until its next
  change. ``StartInSync`` places the order it is already standing on, as a live
  bot does (``tradebot.bot.raw_desired_target``).
- **Funding.** The futures column charged none.
- **Slippage.** None was charged. Here it is 1bp per fill.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd

from tradebot.broker import MarketSpec
from tradebot.data import load_funding, load_funding_extended, load_ohlcv_csv
from tradebot.engine import BacktestResult, run_backtest
from tradebot.strategy import Strategy

DATA = Path(__file__).resolve().parents[1] / "data"
WARM_FROM = pd.Timestamp("2015-01-01", tz="UTC")
START = pd.Timestamp("2017-01-01", tz="UTC")
SLIPPAGE_BPS = 1.0
MARKETS = {
    "spot": MarketSpec.spot(fee_rate=0.001),  # Binance spot, regular user
    "bitstamp": replace(MarketSpec.spot(fee_rate=0.004), min_notional=10.0),  # entry tier
    "futures_5x": MarketSpec.futures(leverage=5.0, fee_rate=0.0005),  # Binance USD-M
}
# These order from the position they actually hold, and say nothing when it
# already suits them. An old warmup order is not a standing wish of theirs.
POSITION_GATED = ("macd_rsi", "rsi_reversion", "r128_conservative_ev_band",
                  "r128_novel_adaptive_band")
# Their floor grows from the first callback, so they must not see the warmup.
ACCOUNT_CLOCK = ("kelly_regime_v12_cppi_conservative", "kelly_regime_v12_cppi_hurst")


def load_btc() -> pd.DataFrame:
    early = load_ohlcv_csv(DATA / "btcusd_spot_5m_pre2017.csv.gz").loc[WARM_FROM:]
    return pd.concat([early, load_ohlcv_csv(DATA / "btcusd_spot_5m.csv.gz")])


def funding_series(index: pd.DatetimeIndex) -> pd.Series:
    """Observed rates from 2020 (Binance, then Deribit from 2024).

    There are none for 2017-2019, so the 2020-2023 Binance mean stands in, the
    assumption ``scripts/funding_study.py`` already uses.
    """
    real, _ = load_funding_extended(DATA)
    grid = pd.date_range(index[0].ceil("8h"), real.index[0], freq="8h", inclusive="left")
    return pd.concat([pd.Series(float(load_funding(DATA).mean()), index=grid), real])


class StartInSync(Strategy):
    """Delegate to ``inner``; at ``start`` place the order it already stands on."""

    def __init__(self, inner: Strategy, start: int) -> None:
        self.inner, self.start = inner, start
        self.name, self.warmup = inner.name, inner.warmup
        self._standing = None

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        return self.inner.prepare(df)

    def on_bar(self, ctx) -> None:
        if ctx.i < self.start and self.name in ACCOUNT_CLOCK:
            return
        self.inner.on_bar(ctx)
        if ctx.i > self.start:
            return
        if ctx.orders:
            self._standing = ctx.orders[-1]
        elif (ctx.i == self.start and self._standing is not None
              and self.name not in POSITION_GATED and ctx.bar.get("target", 1.0) != 0.0):
            ctx.submit(self._standing)


def run_fair(strategy: Strategy, df: pd.DataFrame, market: MarketSpec,
             start: pd.Timestamp = START, end: pd.Timestamp | None = None,
             funding: pd.Series | None = None) -> BacktestResult:
    """A fresh $1,000 from ``start``, warmed on every earlier bar of ``df``."""
    df = df.loc[:end]
    first = int(df.index.searchsorted(start))
    result = run_backtest(StartInSync(strategy, first), df, market, 1_000.0,
                          slippage_bps=SLIPPAGE_BPS, data_label="real",
                          trade_start=first, funding=funding)
    return replace(result, equity=result.equity.iloc[first:], df=result.df.iloc[first:])
