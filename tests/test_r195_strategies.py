"""R-195: causality, clock and mechanics, plus the shared fair protocol."""

import numpy as np
import pandas as pd
import pytest

from conftest import make_ohlcv
from experiments.fair_protocol import StartInSync, funding_series, run_fair
from experiments.r195_strategies import (
    CONFIGS, PRIMARY_NAMES, SIGNALS, WARMUP_DAYS, _switching_thresholds, complete_days,
    make_strategy,
)
from tradebot.broker import MarketSpec
from tradebot.strategy import Strategy

DAYS = 900


@pytest.fixture(scope="module")
def frame():
    rng = np.random.default_rng(195)
    drift = np.select([np.arange(DAYS) < 300, np.arange(DAYS) < 420, np.arange(DAYS) < 700],
                      [.006, -.012, .007], default=-.004)
    daily = drift + .03 * rng.standard_normal(DAYS)
    bars = np.repeat(daily / 288, 288) + .0005 * rng.standard_normal(DAYS * 288)
    df = make_ohlcv(100 * np.exp(np.cumsum(bars)))
    df["volume"] = np.repeat(rng.lognormal(size=DAYS), 288)
    return df


@pytest.mark.parametrize("name", PRIMARY_NAMES)
def test_signal_at_every_day_ignores_later_days(name, frame):
    family, params = CONFIGS[name]
    day = complete_days(frame)
    full = SIGNALS[family](day, **params)
    assert np.isfinite(full).all() and full.min() >= 0 and full.max() <= 1
    assert np.ptp(full[WARMUP_DAYS:]) > .05
    for cut in (WARMUP_DAYS + 3, 366, 431, 650, 731, 800):  # includes policy refit days
        np.testing.assert_array_equal(full[:cut], SIGNALS[family](day.iloc[:cut], **params))


@pytest.mark.parametrize("name", PRIMARY_NAMES)
def test_target_waits_for_the_day_to_close(name, frame):
    cut = 700 * 288 + 137
    full = make_strategy(name).prepare(frame.copy())["target"]
    spiked = frame.copy()
    spiked.iloc[cut + 1:, :4] *= 3.
    later = make_strategy(name).prepare(spiked)["target"]
    np.testing.assert_array_equal(full.iloc[:cut + 1], later.iloc[:cut + 1])
    changed = np.flatnonzero(full.diff().fillna(0.) != 0)
    assert len(changed) and (changed % 288 == 287).all()


def test_an_incomplete_day_is_skipped(frame):
    gap = frame.drop(frame.index[500 * 288 + 7])
    assert len(complete_days(gap)) == DAYS - 1


def test_switching_band_leaves_room_for_the_cost():
    buy, sell = _switching_thresholds(.08, 1 - 1 / 365.25)
    assert 0 < sell < buy < 1


class _Standing(Strategy):
    """Goes long once, long before the account opens."""

    name, warmup = "_standing", 0

    def on_bar(self, ctx):
        if ctx.i == 3:
            ctx.order_target(1.0)


def test_account_opens_in_the_position_the_strategy_already_wants():
    df = make_ohlcv(np.linspace(100, 200, 50))
    result = run_fair(_Standing(), df, MarketSpec.spot(), start=df.index[20])
    assert [f.ts for f in result.fills] == [df.index[21]]
    assert result.equity.index[0] == df.index[20] and result.equity.iloc[0] == 1_000.0


def test_no_opening_order_when_the_standing_target_is_flat():
    class Flat(_Standing):
        def prepare(self, df):
            return df.assign(target=0.)

    df = make_ohlcv(np.linspace(100, 200, 50))
    assert not run_fair(Flat(), df, MarketSpec.spot(), start=df.index[20]).fills
    assert StartInSync(Flat(), 20).name == "_standing"


def test_funding_covers_the_whole_ranking_period_every_eight_hours():
    index = pd.date_range("2017-01-01", "2026-08-12", freq="5min", tz="UTC")
    funding = funding_series(index)
    assert funding.index.is_monotonic_increasing and not funding.index.has_duplicates
    assert funding.loc[:index[-1]].index.to_series().diff().max() <= pd.Timedelta("16h")


def test_cppi_account_clock_starts_with_the_account():
    from experiments.kelly_regime_v12_cppi_conservative import KellyRegimeV12CPPIConservative as CPPI
    strategy = CPPI()
    df = make_ohlcv(np.linspace(100, 300, strategy.warmup + 600))
    run_fair(strategy, df, MarketSpec.spot(), start=df.index[strategy.warmup + 300])
    assert strategy._t0 == strategy.warmup + 300
