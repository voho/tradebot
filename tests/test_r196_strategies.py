"""R-196: causality, clock, and the algorithms against their definitions."""

import numpy as np
import pandas as pd
import pytest

from conftest import make_ohlcv
from experiments.r191_strategies import _sticky_targets
from experiments.r195_strategies import complete_days
from experiments.r196_strategies import (
    CONFIGS, PARENTS, PRIMARY_NAMES, SIGNALS, WARMUP_DAYS, Cushion, _experts, _protect, _rewards, _sticky,
    make_strategy,
)
from tradebot.broker import MarketSpec
from tradebot.engine import run_backtest

DAYS = 900


@pytest.fixture(scope="module")
def frame():
    rng = np.random.default_rng(196)
    drift = np.select([np.arange(DAYS) < 300, np.arange(DAYS) < 420, np.arange(DAYS) < 700],
                      [.006, -.012, .007], default=-.004)
    daily = drift + .03 * rng.standard_normal(DAYS)
    bars = np.repeat(daily / 288, 288) + .0005 * rng.standard_normal(DAYS * 288)
    return make_ohlcv(100 * np.exp(np.cumsum(bars)))


def _exposure(name, day, cap=2.):
    family, params = CONFIGS[name]
    signal = SIGNALS[family](day, **params)
    return _protect(signal, day["close"].to_numpy(), cap) if isinstance(signal, Cushion) else signal


def test_there_are_twenty_with_a_parent_each():
    assert len(PRIMARY_NAMES) == 20 and set(PARENTS) == set(PRIMARY_NAMES) and len(CONFIGS) == 60


@pytest.mark.parametrize("name", PRIMARY_NAMES)
def test_signal_at_every_day_ignores_later_days(name, frame):
    day = complete_days(frame)
    full = _exposure(name, day)
    assert np.isfinite(full).all() and full.min() >= 0 and full.max() <= 2
    assert np.ptp(full[WARMUP_DAYS:]) > .05
    for cut in (WARMUP_DAYS + 3, 366, 431, 650, 800):
        np.testing.assert_allclose(full[:cut], _exposure(name, day.iloc[:cut]), atol=1e-9)


@pytest.mark.parametrize("name", PRIMARY_NAMES)
def test_target_waits_for_the_day_to_close(name, frame):
    cut = 700 * 288 + 137
    full = make_strategy(name).prepare(frame.copy())
    spiked = frame.copy()
    spiked.iloc[cut + 1:, :4] *= 3.
    later = make_strategy(name).prepare(spiked)
    for column in ("target", "target_levered"):
        np.testing.assert_allclose(full[column].iloc[:cut + 1], later[column].iloc[:cut + 1], atol=1e-9)
        changed = np.flatnonzero(full[column].diff().fillna(0.) != 0)
        assert len(changed) and (changed % 288 == 287).all()
    assert full["target"].max() <= 1


def test_sticky_rule_reproduces_the_parent(frame):
    close = complete_days(frame)["close"]
    experts = _experts(close)
    np.testing.assert_array_equal(
        _sticky(experts, _rewards(experts, close)),
        _sticky_targets(close, close.pct_change().to_numpy(), .01, WARMUP_DAYS))


def test_cushion_stops_at_the_floor_and_a_rolling_peak_lets_it_back_in():
    close = np.concatenate((np.full(5, 100.), np.linspace(100, 30, 60), np.linspace(30, 300, 200)))
    always, four = np.ones(len(close)), np.full(len(close), 4.)
    ratchet = _protect(Cushion(always, four, .65, None), close, 1.)
    rolling = _protect(Cushion(always, four, .65, 90), close, 1.)
    assert ratchet[4] == 1. and ratchet[64] < .3
    assert rolling[-1] > .9 and ratchet[100] < rolling[200]


def test_levered_target_is_used_on_futures_only(frame):
    most = {}
    for market in (MarketSpec.spot(), MarketSpec.futures(leverage=5.)):
        result = run_backtest(make_strategy("r196_hurst_moments"), frame, market, 1_000.)
        held = np.cumsum([f.qty * (1 if f.side.name == "BUY" else -1) for f in result.fills])
        most[market.leverage] = max(q * f.price / result.equity[f.ts] for q, f in zip(held, result.fills))
    assert most[1.] <= 1.01 and most[5.] > 1.3
