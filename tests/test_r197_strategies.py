"""R-197: the budgets against their definitions, causality, and the net order."""

import numpy as np
import pandas as pd
import pytest

from conftest import make_ohlcv
from experiments import r197_strategies as r197
from experiments.r197_select import most_different
from experiments.r197_strategies import (
    EQUAL_SPLIT, PRIMARY_NAMES, SPLITS, CONFIGS, make_strategy, paper_returns,
)
from tradebot.broker import MarketSpec
from tradebot.engine import run_backtest

DAYS = 500


def _returns(vols, days=DAYS, seed=197):
    rng = np.random.default_rng(seed)
    index = pd.date_range("2020-01-01 23:55", periods=days, tz="UTC")
    return pd.DataFrame(rng.standard_normal((days, len(vols))) * vols, index=index)


@pytest.fixture(scope="module")
def frame():
    rng = np.random.default_rng(197)
    drift = np.select([np.arange(DAYS) < 330, np.arange(DAYS) < 400], [.006, -.012], default=.007)
    bars = np.repeat((drift + .03 * rng.standard_normal(DAYS)) / 288, 288)
    return make_ohlcv(100 * np.exp(np.cumsum(bars + .0005 * rng.standard_normal(DAYS * 288))))


@pytest.fixture(scope="module")
def prepared(frame):
    return {name: make_strategy(name).prepare(frame.copy()) for name in (*PRIMARY_NAMES, EQUAL_SPLIT)}


def test_balanced_risk_equalises_risk_contributions():
    returns = _returns([.01, .02, .03, .04, .05])
    returns[1] += returns[0]  # a correlated pair has to share
    budget = r197.balanced_risk(returns, 365)[-1]
    vol = r197._risk(returns, lambda r: r.rolling(365).std())[-1]
    share = budget * (np.outer(vol, vol) * returns.iloc[-365:].corr().to_numpy() @ budget)
    np.testing.assert_allclose(share / share.sum(), .2, atol=1e-6)


def test_bad_day_budget_ignores_gains_and_shrinks_with_losses():
    returns = _returns([.01])[0]
    wins = returns.where(returns < 0, returns * 5)
    budget = r197.bad_day_budget(pd.concat([returns, wins, 2 * returns], axis=1, keys=range(3)), 250)[-1]
    risk = np.array([1., 1., 2.]) + 4 / 3  # half its own, half the average
    np.testing.assert_allclose(budget, 1 / risk / (1 / risk).sum())


def test_loss_limit_cuts_in_step_and_leaves_cash():
    returns = _returns([0.] * 5)
    returns.iloc[100, 0], returns.iloc[100, 1] = -.25, -.60
    budget = r197.loss_limit(returns, .5)
    np.testing.assert_allclose(budget[99], .2)
    np.testing.assert_allclose(budget[100], [.1, 0., .2, .2, .2])
    np.testing.assert_allclose(budget[100 + 365], .2)  # the old high is forgotten


@pytest.mark.parametrize("split", [r197.balanced_risk, r197.bad_day_budget])
def test_a_sleeve_in_cash_is_not_mistaken_for_a_safe_one(split):
    returns = _returns([.02] * 5)
    returns.iloc[-200:, 0] = 0.
    assert split(returns, 120)[-1, 0] < .3
    returns.iloc[-200:, 0] = 1e-6  # holds next to nothing
    assert .2 < split(returns, 120)[-1, 0] < .4


@pytest.mark.parametrize("name", CONFIGS)
def test_budgets_are_causal_and_never_exceed_the_account(name):
    returns = _returns([.01, .02, .03, .04, .05])
    family, params = CONFIGS[name]
    full = SPLITS[family](returns, **params)
    assert np.isfinite(full).all() and full.min() >= 0 and full.sum(axis=1).max() <= 1 + 1e-9
    for cut in (20, 200, 430):
        np.testing.assert_allclose(full[:cut], SPLITS[family](returns.iloc[:cut], **params), atol=1e-9)


def test_paper_account_pays_for_its_trades():
    df = make_ohlcv(np.r_[np.full(288, 100.), np.full(288, 110.), np.full(288, 110.)])
    target = np.zeros((len(df), 1))
    target[100:500] = 1.
    got = paper_returns(df, target)[0].to_numpy()
    cost = r197.SIGNAL_COST
    np.testing.assert_allclose(got, [-cost, 1.1 * (1 - cost) - 1, 0.], atol=1e-9)


def test_portfolio_ignores_later_bars(frame, prepared):
    cut = 450 * 288 + 137
    spiked = frame.copy()
    spiked.iloc[cut + 1:, :4] *= 3.
    later = make_strategy("r197_balanced_risk").prepare(spiked)
    for column in ("target", "target_levered"):
        np.testing.assert_allclose(prepared["r197_balanced_risk"][column].iloc[:cut + 1],
                                   later[column].iloc[:cut + 1], atol=1e-9)


def test_net_position_respects_each_market(frame, prepared):
    for name, out in prepared.items():
        assert out["target"].between(0, 1).all() and out["target_levered"].between(-2, 2).all(), name
        assert np.ptp(out["target"]) > .2, name
    result = run_backtest(make_strategy("r197_loss_limit"), frame, MarketSpec.spot(), 1_000.)
    assert result.fills


def test_selection_finds_the_least_alike_set():
    rng = np.random.default_rng(1)
    names = list("abcdefgh")
    raw = np.corrcoef(rng.standard_normal((8, 12)))
    corr = pd.DataFrame(raw, names, names)
    from itertools import combinations
    worst = {s: max(corr.loc[a, b] for a, b in combinations(s, 2)) for s in combinations(names, 5)}
    assert tuple(most_different(corr)) == min(worst, key=worst.get)
