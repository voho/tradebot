"""R-196: twenty frozen, unregistered refinements of the ranking's best three bets.

Each replaces one part of its parent with a published algorithm and keeps the rest:

- ``kelly_regime_v12_cppi_hurst``: trend vote x CPPI cushion. Here the cushion changes.
- ``r62_novel_vote_constant_exposure``: trend vote, full size. Here the vote changes.
- ``r191_sticky_expert``: one of four rules, chosen by past reward. Here the choice changes.

All decide once a day on complete UTC days and read BTC candles only. The CPPI
parent measures its floor on the live account, so a bot must save state. Here
the floor sits on a paper account replayed from the candles instead.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from experiments.r195_strategies import SIGNAL_COST, YEAR, _latch, _normal_cdf, _trend, complete_days
from tradebot.strategy import Context, Strategy

WARMUP_DAYS = 252
DEADBAND = .10

PARAMS = {  # name: (parameter, primary, low neighbour, high neighbour)
    # parent: kelly_regime_v12_cppi_hurst
    "r196_ratchet_floor": ("floor", .5, .35, .65),
    "r196_rolling_drawdown": ("window", 365, 180, 730),
    "r196_expectile_multiplier": ("tau", .01, .005, .02),
    "r196_tail_index_multiplier": ("years", 5., 2., 10.),
    "r196_hurst_moments": ("window", 250, 125, 500),
    "r196_kelly_drawdown": ("fraction", .5, .25, 1.),
    "r196_option_floor": ("floor", .8, .7, .9),
    # parent: r62_novel_vote_constant_exposure
    "r196_response_trend": ("gain", 2., 1., 3.),
    "r196_tstat_vote": ("full_at", 1., .5, 2.),
    "r196_l1_trend": ("smoothness", .05, .02, .1),
    "r196_horizon_grid": ("longest", 250, 160, 365),
    "r196_trend_continuity": ("gain", 5., 2.5, 10.),
    "r196_model_averaging": ("forgetting", .99, .98, .995),
    # parent: r191_sticky_expert
    "r196_work_function": ("switch_cost", .1, .05, .2),
    "r196_lazy_leader": ("budget", .25, .15, .4),
    "r196_restarting_coin_betting": ("shortest", 32, 16, 64),
    "r196_risk_averse_expert": ("aversion", 2., 1., 4.),
    "r196_expert_library": ("penalty", .01, .005, .02),
    "r196_optimistic_expert": ("optimism", 10., 5., 20.),
    "r196_evidence_switch": ("evidence", 5., 3., 10.),
}
PRIMARY_NAMES = tuple(PARAMS)
CONFIGS = {name + suffix: (name, {spec[0]: value})
           for name, spec in PARAMS.items()
           for suffix, value in zip(("", "_low", "_high"), spec[1:])}
PARENTS = {name: parent for names, parent in (
    (PRIMARY_NAMES[:7], "kelly_regime_v12_cppi_hurst"),
    (PRIMARY_NAMES[7:13], "r62_novel_vote_constant_exposure"),
    (PRIMARY_NAMES[13:], "r191_sticky_expert")) for name in names}


def _vote(close: pd.Series) -> np.ndarray:
    """The crowd vote of kelly_regime_v4, on daily closes."""
    return np.mean([_trend(close, days) for days in (20, 40, 80)], axis=0)


# ------------------------------------------- parent 1: what protects the gains

@dataclass
class Cushion:
    """``vote x multiplier x (1 - floor x peak / wealth)``, sized by ``_protect``."""

    vote: np.ndarray
    multiplier: np.ndarray
    floor: float = .65
    window: int | None = 365  # days the peak is remembered; None: for ever


def _protect(cushion: Cushion, close: np.ndarray, cap: float) -> np.ndarray:
    """Exposure, where wealth is that of a paper account following it at 41bp."""
    out, wealth = np.zeros(len(close)), np.ones(len(close))
    held = 0.
    for t in range(1, len(close)):
        now = max(wealth[t - 1] * (1 + held * (close[t] / close[t - 1] - 1)), 1e-9)
        first = 0 if cushion.window is None else max(0, t - cushion.window + 1)
        peak = max(now, wealth[first:t].max(initial=0.))
        room = max(1 - cushion.floor * peak / now, 0.)
        wanted = cushion.vote[t] * min(cushion.multiplier[t] * room, cap)
        if (wanted == 0. and held != 0.) or abs(wanted - held) > DEADBAND:
            now *= 1 - SIGNAL_COST * abs(wanted - held)
            held = wanted
        wealth[t], out[t] = now, held
    return out


def ratchet_floor(day: pd.DataFrame, floor: float) -> Cushion:
    """The floor follows the account's high for ever (TIPP).

    Estep & Kritzman (1988, J. Portfolio Management 14(4)). The parent's floor
    starts at 65% of the first deposit, so after 2017 it protects nothing.
    """
    return Cushion(_vote(day["close"]), np.full(len(day), 4.), floor, None)


def rolling_drawdown(day: pd.DataFrame, window: int) -> Cushion:
    """The floor follows the account's high of the last ``window`` days.

    Rolling economic drawdown control (Yang & Zhong 2013, China Finance Review
    International 3(2)): an old high is forgotten, so the account cannot be
    locked in cash as under TIPP.
    """
    return Cushion(_vote(day["close"]), np.full(len(day), 4.), window=window)


def expectile_multiplier(day: pd.DataFrame, tau: float) -> Cushion:
    """Multiplier = 1 / the expectile loss of a five-day return.

    Hamidi, Maillet & Prigent (2014, JEDC 46): the largest multiplier that keeps
    the floor through a tail move, re-estimated as the tail changes.
    """
    fiveday = day["close"].pct_change(5).to_numpy()
    out, e = np.full(len(day), 1.), -.1
    for t in range(WARMUP_DAYS, len(day)):
        x = fiveday[max(5, t - 729):t + 1]
        for _ in range(100):
            w = np.where(x < e, 1 - tau, tau)
            e, before = float(w @ x / w.sum()), e
            if abs(e - before) < 1e-10:
                break
        out[t] = np.clip(1 / max(-e, 1e-6), 1., 10.)
    return Cushion(_vote(day["close"]), out)


def tail_index_multiplier(day: pd.DataFrame, years: float) -> Cushion:
    """Multiplier = 1 / the daily crash expected once in ``years`` years.

    Bertrand & Prigent (2002, Finance 23(2)) and Cont & Tankov (2009, Math.
    Finance 19(3)) price the gap between two trades. The crash is extrapolated
    with Hill's tail index from the worst 5% of the last two years.
    """
    loss = -day["close"].pct_change().to_numpy()
    out = np.full(len(day), 1.)
    for t in range(WARMUP_DAYS, len(day)):
        x = np.sort(loss[max(1, t - 729):t + 1])[::-1]
        k = len(x) // 20
        index = 1 / np.mean(np.log(x[:k] / x[k]))
        crash = x[k] * (k / len(x) * YEAR * years) ** (1 / index)
        out[t] = np.clip(1 / crash, 1., 10.)
    return Cushion(_vote(day["close"]), out)


def hurst_moments(day: pd.DataFrame, window: int) -> Cushion:
    """The parent's 3-to-6 multiplier, on the generalised Hurst exponent.

    Di Matteo (2007, Quantitative Finance 7(1)): the slope of log E|move over
    tau| on log tau. Less biased in short samples than the parent's
    rescaled range, which reads above one half on a random walk.
    """
    price = np.log(day["close"])
    lags = np.arange(1, 20)
    moves = np.log(np.column_stack([price.diff(k).abs().rolling(window, min_periods=100).mean()
                                    for k in lags]))
    x = np.log(lags) - np.log(lags).mean()
    hurst = np.nan_to_num(moves @ x / (x @ x), nan=.5)
    return Cushion(_vote(day["close"]), 3 + 3 * np.clip((hurst - .45) / .1, 0., 1.))


def kelly_drawdown(day: pd.DataFrame, fraction: float) -> Cushion:
    """Multiplier = a fraction of the vote's own one-year Kelly bet.

    Grossman & Zhou (1993, Math. Finance 3(3)): under a drawdown limit the
    optimal bet is the Kelly bet times the cushion. Hsieh & Barmish (2017,
    Allerton) re-estimate it as a drawdown-modulated feedback gain.
    """
    close = day["close"]
    vote = _vote(close)
    earned = pd.Series(vote, index=day.index).shift(1) * close.pct_change()
    kelly = earned.rolling(365, min_periods=200).mean() / earned.rolling(365, min_periods=200).var()
    return Cushion(vote, np.clip(np.nan_to_num(fraction * kelly.to_numpy() / .35), 0., 10.))


def option_floor(day: pd.DataFrame, floor: float) -> np.ndarray:
    """The vote, hedged with a replicated three-month put below the year's high.

    Option-based portfolio insurance (Leland & Rubinstein 1976; compared with
    CPPI by Bertrand & Prigent 2005, Finance 26(1)): hold the Black-Scholes
    delta of coin plus put.
    """
    close = day["close"]
    sigma = np.log(close).diff().rolling(90).std() * np.sqrt(YEAR / 4)
    strike = floor * close.rolling(365, min_periods=200).max()
    d1 = (np.log(close / strike) / sigma + sigma / 2).fillna(0.)
    return _vote(close) * np.array([_normal_cdf(x) for x in d1])


# ------------------------------------------------ parent 2: what the trend is

def response_trend(day: pd.DataFrame, gain: float) -> np.ndarray:
    """Three normalised moving-average gaps that fade once overextended.

    Baz, Granger, Harvey, Le Roux & Rattray (2015, "Dissecting Investment
    Strategies"): the CTA signal x exp(-x^2/4), the input of most later deep
    trend models.
    """
    close, signal = day["close"], 0.
    for short in (8, 16, 32):
        gap = (close.ewm(alpha=1 / short, adjust=False).mean()
               - close.ewm(alpha=1 / (3 * short), adjust=False).mean())
        y = gap / close.rolling(63).std()
        z = y / y.rolling(252, min_periods=120).std()
        signal = signal + z * np.exp(-z ** 2 / 4) / .89 / 3
    return np.clip(np.nan_to_num(gain * signal.to_numpy()), 0., 1.)


def tstat_vote(day: pd.DataFrame, full_at: float) -> np.ndarray:
    """Each horizon votes with the t-statistic of its mean return, not its sign.

    Baltas & Kosowski (2020, "Demystifying Time-Series Momentum Strategies"):
    a weak trend gets a small position, which cuts turnover by about a third.
    """
    ret = np.log(day["close"]).diff()
    t = [ret.rolling(n).mean() / ret.rolling(n).std() * np.sqrt(n) for n in (20, 40, 80)]
    return np.mean([np.clip(np.nan_to_num(x.to_numpy() / full_at), 0., 1.) for x in t], axis=0)


def l1_trend(day: pd.DataFrame, smoothness: float) -> np.ndarray:
    """Long while the last straight piece of the filtered log price points up.

    L1 trend filtering (Kim, Koh, Boyd & Gorinevsky 2009, SIAM Review 51(2);
    Bruder, Dao, Richard & Roncalli 2011 for momentum), refitted daily on 120
    days by ADMM. ``smoothness`` is relative to the penalty that leaves one
    straight line.
    """
    n = 120
    price = np.log(day["close"].to_numpy())
    windows = np.lib.stride_tricks.sliding_window_view(price, n)
    windows = (windows - windows.mean(axis=1, keepdims=True)).T
    second = np.diff(np.eye(n), 2, axis=0)
    dual = np.linalg.solve(second @ second.T, second @ windows)
    penalty = smoothness * np.abs(dual).max(axis=0)
    # Scaled so that every window has the same penalty and can share one matrix.
    y, rho = windows / penalty, 100.
    solve = np.linalg.inv(np.eye(n) + rho * second.T @ second)
    z = u = np.zeros((n - 2, y.shape[1]))
    for _ in range(300):
        x = solve @ (y + rho * second.T @ (z - u))
        bend = second @ x
        z = np.sign(bend + u) * np.maximum(np.abs(bend + u) - 1 / rho, 0.)
        u = u + bend - z
    slope = np.zeros(len(price))
    slope[n - 1:] = (x[-1] - x[-2]) * penalty
    slope = pd.Series(slope, index=day.index)
    return _latch(slope > .0005, slope < -.0005)


def horizon_grid(day: pd.DataFrame, longest: int) -> np.ndarray:
    """Twelve trend horizons from 10 to ``longest`` days instead of three.

    Hurst, Ooi & Pedersen (2017, J. Portfolio Management 44(1)) pool horizons;
    averaging over the choice is also the standard cure for having picked it.
    """
    days = np.geomspace(10, longest, 12).round().astype(int)
    return np.mean([_trend(day["close"], int(n)) for n in days], axis=0)


def trend_continuity(day: pd.DataFrame, gain: float) -> np.ndarray:
    """Bet more on a trend made of many small steps than on one made of jumps.

    Da, Gurun & Warachka (2014, RFS 27(7), "Frog in the Pan"): investors miss
    gradual information, so continuous trends persist and jumpy ones do not.
    """
    ret = day["close"].pct_change()
    net_up = np.sign(ret).rolling(80).mean().fillna(0.).to_numpy()
    return _vote(day["close"]) * np.clip(.5 + gain * net_up, 0., 1.)


def model_averaging(day: pd.DataFrame, forgetting: float) -> np.ndarray:
    """Weight five trend horizons by how well each has predicted lately.

    Dynamic model averaging (Raftery, Karny & Ettler 2010, Technometrics
    52(1)). Each model expects a tenth of a day's volatility in the direction
    of its trend; old evidence is discounted by the forgetting factor.
    """
    close = day["close"]
    ret = np.log(close).diff()
    unit = (ret / ret.rolling(60).std().shift(1)).clip(-4, 4).fillna(0.).to_numpy()
    votes = np.column_stack([_trend(close, n) for n in (10, 20, 40, 80, 160)])
    log_weight, out = np.zeros(5), np.zeros(len(close))
    for t in range(1, len(close)):
        log_weight = forgetting * log_weight - .5 * (unit[t] - .1 * (2 * votes[t - 1] - 1)) ** 2
        log_weight -= log_weight.max()
        weight = np.exp(log_weight)
        out[t] = weight @ votes[t] / weight.sum()
    return out


# --------------------------------------------- parent 3: how a rule is chosen

def _experts(close: pd.Series) -> np.ndarray:
    """The parent's four: cash, hold, 20/80-day trend, 20-day reversion."""
    fast, slow = close.rolling(20).mean(), close.rolling(80).mean()
    return np.column_stack((np.zeros(len(close)), np.ones(len(close)), fast > slow, close < fast)).astype(float)


def _rewards(experts: np.ndarray, close: pd.Series) -> np.ndarray:
    """What each rule earned today on yesterday's decision, net of its own trades."""
    before = np.vstack((np.zeros((2, experts.shape[1])), experts))
    ret = close.pct_change().fillna(0.).to_numpy()[:, None]
    return before[1:-1] * ret - SIGNAL_COST * np.abs(before[1:-1] - before[:-2])


def _sticky(experts: np.ndarray, rewards: np.ndarray, penalty: float = .01,
            hints: float | np.ndarray = 0.) -> np.ndarray:
    """The parent's rule: best discounted reward, less a cost for moving."""
    hints = np.broadcast_to(hints, rewards.shape)
    out, scores, held = np.zeros(len(experts)), np.zeros(experts.shape[1]), 0.
    for t in range(WARMUP_DAYS, len(experts)):
        scores = .99 * scores + rewards[t]
        held = experts[t, np.argmax(scores + hints[t] - penalty * np.abs(experts[t] - held))]
        out[t] = held
    return out


def work_function(day: pd.DataFrame, switch_cost: float) -> np.ndarray:
    """Choose as the offline optimum would have, plus the cost of getting there.

    The work function algorithm for metrical task systems (Borodin, Linial &
    Saks 1992, JACM 39(4)): deterministic and worst-case optimal. It needs no
    discount, because no rule can fall behind by more than one switch. It
    leaves a rule once that rule is exactly one switch behind the best.
    """
    experts = _experts(day["close"])
    loss = -np.log1p(_rewards(experts, day["close"]))
    work, held, out = np.zeros(4), 0, np.zeros(len(day))
    for t in range(WARMUP_DAYS, len(day)):
        work = work + loss[t]
        work = np.minimum(work, work.min() + switch_cost)
        if work[held] >= work.min() + switch_cost:
            held = int(np.argmin(work))
        out[t] = experts[t, held]
    return out


def lazy_leader(day: pd.DataFrame, budget: float) -> np.ndarray:
    """Blend the rules by exponential weights, but move only on a large change.

    Lazy online convex optimisation (Sherman & Koren 2021, COLT): follow the
    regularised leader on a switching budget.
    """
    experts = _experts(day["close"])
    rewards = _rewards(experts, day["close"])
    scores, held, out = np.zeros(4), 0., np.zeros(len(day))
    for t in range(WARMUP_DAYS, len(day)):
        scores = .99 * scores + rewards[t]
        weight = np.exp(5 * (scores - scores.max()))
        wanted = float(weight @ experts[t] / weight.sum())
        if abs(wanted - held) > budget:
            held = wanted
        out[t] = held
    return out


def restarting_coin_betting(day: pd.DataFrame, shortest: int) -> np.ndarray:
    """Bet on each rule from several restart dates; let their winnings vote.

    Coin betting for changing environments (Jun, Orabona, Wright & Willett
    2017, EJS 11(2)): Krichevsky-Trofimov bettors restart on a doubling grid of
    intervals, so some bettor is always young enough to fit the current regime.
    """
    close = day["close"]
    experts = _experts(close)[:, 1:]
    limit = 3 * np.log(close).diff().rolling(60).std().bfill().to_numpy()
    ret = close.pct_change().fillna(0.).to_numpy()
    lengths = shortest * 2 ** np.arange(5)
    total = np.zeros((5, 3))
    wealth, out = np.ones((5, 3)), np.zeros(len(day))
    age = np.zeros(5)
    epoch_day = (day.index.normalize() - pd.Timestamp("2015-01-01", tz="UTC")).days.to_numpy()
    for t in range(1, len(day)):
        coin = np.clip(experts[t - 1] * ret[t] / limit[t - 1], -1, 1)
        wealth *= 1 + total / (age[:, None] + 1) * coin
        total, age = total + coin, age + 1
        fresh = epoch_day[t] % lengths == 0
        total[fresh], wealth[fresh], age[fresh] = 0., 1., 0.
        bet = np.clip(total / (age[:, None] + 1) / limit[t], 0., 1.)
        out[t] = (wealth * bet * experts[t]).sum() / wealth.sum()
    return out


def risk_averse_expert(day: pd.DataFrame, aversion: float) -> np.ndarray:
    """The parent, scoring reward minus variance.

    Even-Dar, Kearns & Wortman (2006, ALT, "Risk-Sensitive Online Learning").
    """
    experts = _experts(day["close"])
    rewards = _rewards(experts, day["close"])
    return _sticky(experts, rewards - aversion / 2 * rewards ** 2)


def expert_library(day: pd.DataFrame, penalty: float) -> np.ndarray:
    """The parent, choosing among ten rules instead of four.

    Best-expert regret grows only with the log of the number of rules
    (Cesa-Bianchi & Lugosi 2006), so a richer library should be nearly free.
    """
    close = day["close"]
    vol = np.log(close).diff().rolling(30).std()
    extra = (*(_trend(close, n) for n in (10, 40, 80, 160)),
             (close > .8 * close.rolling(365, min_periods=200).max()).to_numpy(dtype=float),
             (vol < vol.rolling(365, min_periods=200).median()).to_numpy(dtype=float))
    experts = np.column_stack((_experts(close), *extra))
    return _sticky(experts, _rewards(experts, close), penalty)


def optimistic_expert(day: pd.DataFrame, optimism: float) -> np.ndarray:
    """The parent, adding a guess of the next rewards to the past ones.

    Optimistic follow-the-regularised-leader (Rakhlin & Sridharan 2013, COLT).
    The guess is that the last ten days' mean reward lasts ``optimism`` days.
    """
    experts = _experts(day["close"])
    rewards = _rewards(experts, day["close"])
    recent = pd.DataFrame(rewards).rolling(10, min_periods=1).mean().to_numpy()
    return _sticky(experts, rewards, hints=optimism * recent)


def evidence_switch(day: pd.DataFrame, evidence: float) -> np.ndarray:
    """Leave the current rule only on anytime-valid evidence that another is better.

    E-detectors (Shin, Ramdas & Rinaldo 2023, NEJSDS 2(2)) on the reward
    difference, by betting (Waudby-Smith & Ramdas 2024, JRSS-B 86(1)). Evidence
    below one is reset, so a long good spell does not delay a later switch.
    """
    close = day["close"]
    experts = _experts(close)
    rewards = _rewards(experts, close)
    limit = 3 * np.log(close).diff().rolling(60).std().to_numpy()
    bets = np.array([.25, .5, .9])[:, None]
    e, held, out = np.ones((3, 4)), 0, np.zeros(len(day))
    for t in range(WARMUP_DAYS, len(day)):
        gap = np.clip((rewards[t] - rewards[t, held]) / limit[t - 1], -1, 1)
        e = np.maximum(e * (1 + bets * gap), 1.)
        best = int(np.argmax(e.mean(axis=0)))
        if e.mean(axis=0)[best] > evidence:
            held, e = best, np.ones((3, 4))
        out[t] = experts[t, held]
    return out


SIGNALS = {"r196_" + f.__name__: f for f in (
    ratchet_floor, rolling_drawdown, expectile_multiplier, tail_index_multiplier, hurst_moments,
    kelly_drawdown, option_floor, response_trend, tstat_vote, l1_trend, horizon_grid,
    trend_continuity, model_averaging, work_function, lazy_leader, restarting_coin_betting,
    risk_averse_expert, expert_library, optimistic_expert, evidence_switch)}


# ---------------------------------------------------------------- strategy

def _hold(signal: np.ndarray) -> np.ndarray:
    """The signal behind the 10% no-trade band; a full exit always trades."""
    out, held = np.zeros(len(signal)), 0.
    for t, wanted in enumerate(signal):
        if wanted == 0. or abs(wanted - held) > DEADBAND:
            held = wanted
        out[t] = held
    return out


class DailyRefinement(Strategy):
    """One R-196 refinement. Exposure is at most 1 on spot, and 2 on futures for
    the cushion rules, as in their parent."""

    warmup = WARMUP_DAYS * 288

    def __init__(self, name: str) -> None:
        self.name = name
        self.family, self.params = CONFIGS[name]
        # A paper account's high remembers its whole path (bot_readiness.py).
        self.full_history = self.family in PRIMARY_NAMES[:6]

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        day = complete_days(df)
        signal = SIGNALS[self.family](day, **self.params)
        if isinstance(signal, Cushion):
            signal.vote[:WARMUP_DAYS - 1] = 0.
            close = day["close"].to_numpy()
            targets = {"target": _protect(signal, close, 1.),
                       "target_levered": _protect(signal, close, 2.)}
        else:
            signal = np.where(np.arange(len(day)) < WARMUP_DAYS - 1, 0., signal)
            targets = dict.fromkeys(("target", "target_levered"), _hold(signal))
        ts = df.index.tz_convert("UTC")
        for column, values in targets.items():
            daily = pd.Series(values, index=day.index)
            df[column] = daily.reindex(ts, method="ffill").fillna(0.).to_numpy()
        return df

    def on_bar(self, ctx: Context) -> None:
        column = "target_levered" if ctx.market.leverage > 1 else "target"
        target = float(ctx.bar[column])
        if abs(target - float(ctx.prev[column])) > 1e-9:
            ctx.order_notional(target)


def make_strategy(name: str) -> DailyRefinement:
    return DailyRefinement(name)
