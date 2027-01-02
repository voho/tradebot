"""R-197: three portfolios of the same five strategies, split by perceived risk.

Each strategy ("sleeve") runs on a paper account replayed from the candles. Once
a day the portfolio looks at those accounts and decides how much of its money
each sleeve manages. The three differ only in what they take for risk:

- ``r197_balanced_risk``: how much a sleeve swings, and with which others;
- ``r197_bad_day_budget``: how much it loses on its worst days;
- ``r197_loss_limit``: how close it is to the largest loss it is allowed.

Everything trades one coin, so the bot places one net order for all five. How
the five were picked: ``experiments/r197_select.py``, on results before 2023.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from experiments.r195_strategies import SIGNAL_COST, WARMUP_DAYS, complete_days
from tradebot.strategy import Context, Strategy

DEADBAND = .10
MIN_ACTIVE_DAYS = 30
SLEEVES = (
    "eprocess_regime",  # holds while a running statistical test favours the trend
    "kelly_regime",  # trend vote, sized by volatility
    "r195_bubble_exit_game",  # rides a bubble and sells before the crowd
    "r195_high_trailing_stop",  # one-year highs with a trailing stop
    "r196_evidence_switch",  # cash, hold, trend or reversion, whichever has the evidence
)

PARAMS = {  # name: (parameter, primary, low neighbour, high neighbour)
    "r197_balanced_risk": ("window", 120, 60, 250),
    "r197_bad_day_budget": ("window", 250, 125, 500),
    "r197_loss_limit": ("limit", .5, .35, .65),
}
PRIMARY_NAMES = tuple(PARAMS)
EQUAL_SPLIT = "r197_equal_split"  # the control: a fifth each, whatever happens
CONFIGS = {name + suffix: (name, {spec[0]: value})
           for name, spec in PARAMS.items()
           for suffix, value in zip(("", "_low", "_high"), spec[1:])} | {EQUAL_SPLIT: (EQUAL_SPLIT, {})}


def sleeve_targets(df: pd.DataFrame) -> np.ndarray:
    """What each sleeve wants to hold at every bar, as a fraction of its budget."""
    from experiments.all_strategies_rank import make

    return np.column_stack([np.nan_to_num(make(name).prepare(df.copy())["target"].to_numpy(dtype=float))
                            for name in SLEEVES])


def paper_returns(df: pd.DataFrame, targets: np.ndarray, cost: float = SIGNAL_COST) -> pd.DataFrame:
    """Daily return of each sleeve's paper account, after trading costs."""
    move = df["close"].pct_change().fillna(0.).to_numpy()[:, None]
    held = np.vstack((np.zeros((1, targets.shape[1])), targets[:-1]))
    traded = np.abs(np.diff(held, axis=0, prepend=0.))
    growth = pd.DataFrame(np.log1p(np.maximum(held * move - cost * traded, -.99)))
    days = df.index.tz_convert("UTC").normalize()
    daily = np.expm1(growth.groupby(days).sum())
    daily.index = daily.index + pd.Timedelta(hours=23, minutes=55)
    return daily.loc[complete_days(df).index]


# ------------------------------------------------------------ perceived risk

def _risk(returns: pd.DataFrame, statistic) -> np.ndarray:
    """Each sleeve's risk on its own days in the market, pulled halfway to the average.

    A sleeve that sits in cash, or holds next to nothing, looks riskless and would
    be given nearly all of the money (that happened in R-126). Counting only its
    active days cures the first, the pull towards the average (shrinkage, Ledoit &
    Wolf 2004) the second. A sleeve too new to judge counts as average.
    """
    out = pd.DataFrame({c: statistic(r[r != 0.]) for c, r in returns.items()}, index=returns.index).ffill()
    average = out.mean(axis=1)
    return out.T.fillna(average).add(average).div(2).T.fillna(1.).to_numpy()


def balanced_risk(returns: pd.DataFrame, window: int) -> np.ndarray:
    """Every sleeve contributes the same share of the portfolio's variance.

    Equal risk contribution (Maillard, Roncalli & Teiletche 2010, J. Portfolio
    Management 36(4)), solved by cyclical coordinate descent (Griveau-Billion,
    Richard & Roncalli 2013). Sleeves that move together share one budget.
    """
    vol = _risk(returns, lambda r: r.rolling(window, min_periods=MIN_ACTIVE_DAYS).std())
    n = returns.shape[1]
    corr = returns.rolling(365, min_periods=MIN_ACTIVE_DAYS).corr().to_numpy().reshape(-1, n, n)
    corr = np.where(np.isfinite(corr), corr, 0.)
    corr[:, range(n), range(n)] = 1.
    # Budgets for unit-variance sleeves first; dividing by vol scales them back.
    x = np.ones((len(returns), n)) / n
    for _ in range(100):
        for i in range(n):
            others = (corr[:, i] * x).sum(axis=1) - x[:, i]
            x[:, i] = (np.sqrt(others ** 2 + 4 / n) - others) / 2
    budget = x / vol
    return budget / budget.sum(axis=1, keepdims=True)


def bad_day_budget(returns: pd.DataFrame, window: int) -> np.ndarray:
    """Money in inverse proportion to the average loss on the worst 5% of days.

    Expected shortfall (Rockafellar & Uryasev 2000, J. Risk 2(3)) as the risk
    budget (Boudt, Carl & Peterson 2013, J. Risk 15(3)). Unlike volatility it
    does not punish a sleeve for its large gains.
    """
    def shortfall(r: pd.Series) -> pd.Series:
        return r.rolling(window, min_periods=MIN_ACTIVE_DAYS).apply(
            lambda x: -np.sort(x)[:max(1, len(x) // 20)].mean(), raw=True)

    budget = 1 / np.maximum(_risk(returns, shortfall), 1e-3)
    return budget / budget.sum(axis=1, keepdims=True)


def loss_limit(returns: pd.DataFrame, limit: float) -> np.ndarray:
    """A fifth each, cut in step as a sleeve nears its largest allowed loss.

    Grossman & Zhou (1993, Math. Finance 3(3)): the bet is proportional to the
    room left above the floor. The loss is measured from the sleeve's high of
    the last year, so that an old high cannot lock it out (R-196). What is
    taken away stays in cash instead of going to the other sleeves.
    """
    wealth = (1 + returns).cumprod()
    loss = 1 - wealth / wealth.rolling(365, min_periods=1).max()
    return np.clip(1 - loss / limit, 0., 1.).to_numpy() / returns.shape[1]


def equal_split(returns: pd.DataFrame) -> np.ndarray:
    """A fifth of the money each."""
    return np.full(returns.shape, 1 / returns.shape[1])


SPLITS = {"r197_" + f.__name__: f for f in (balanced_risk, bad_day_budget, loss_limit, equal_split)}


# ---------------------------------------------------------------- strategy

def _hold(wanted: np.ndarray) -> np.ndarray:
    """The net position behind the 10% no-trade band; a full exit always trades."""
    out, held = np.zeros(len(wanted)), 0.
    for t, w in enumerate(wanted):
        if w == 0. or abs(w - held) > DEADBAND:
            held = w
        out[t] = held
    return out


class RiskBudgetPortfolio(Strategy):
    """Five strategies under one account, their budgets set daily by perceived risk."""

    warmup = WARMUP_DAYS * 288
    full_history = True  # paper accounts, and sleeves that learn from all of it

    def __init__(self, name: str) -> None:
        self.name = name
        self.family, self.params = CONFIGS[name]

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        raw = sleeve_targets(df)
        ts = df.index.tz_convert("UTC")
        # Spot can neither borrow nor short; on futures a sleeve may use 2x its budget.
        for column, low, high in (("target", 0., 1.), ("target_levered", -2., 2.)):
            sleeves = np.clip(raw, low, high)
            returns = paper_returns(df, sleeves)
            budget = pd.DataFrame(SPLITS[self.family](returns, **self.params), index=returns.index)
            budget = budget.reindex(ts, method="ffill").fillna(0.).to_numpy()
            df[column] = _hold((budget * sleeves).sum(axis=1))
        return df

    def on_bar(self, ctx: Context) -> None:
        column = "target_levered" if ctx.market.leverage > 1 else "target"
        target = float(ctx.bar[column])
        if abs(target - float(ctx.prev[column])) > 1e-9:
            ctx.order_notional(target)


def make_strategy(name: str) -> RiskBudgetPortfolio:
    return RiskBudgetPortfolio(name)
