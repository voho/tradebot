"""R-195: ten frozen, unregistered daily strategies, four of them game-theoretic.

They share everything except the signal, so the table compares ideas and not
sizing: a signal in [0, 1] from complete UTC days, times a slow volatility
scale (55% a year, at most 2x), behind v4's 10% no-trade band. They read BTC
candles only, go long or flat, and hold for weeks, so market orders on Binance
or Bitstamp can run them.
"""

from __future__ import annotations

from math import erf, sqrt

import numpy as np
import pandas as pd

from tradebot.strategy import Context, Strategy

WARMUP_DAYS = 252
TARGET_VOL, MAX_LEVERAGE, DEADBAND = .55, 2., .10
SIGNAL_COST = .0041  # Bitstamp's 40bp entry taker + 1bp, whatever the venue
YEAR = 365.25

PARAMS = {  # name: (parameter, primary, low neighbour, high neighbour)
    "r195_bubble_exit_game": ("onset", 2., 1.7, 2.4),
    "r195_gains_overhang": ("holding_days", 100, 50, 200),
    "r195_belief_switching": ("intensity", 1., .5, 2.),
    "r195_minimax_call": ("horizon", 365, 180, 730),
    "r195_context_tree": ("depth", 3, 2, 5),
    "r195_optimal_switching": ("regime_sharpe", 1.5, 1., 2.),
    "r195_thompson_matching": ("halflife", 60, 30, 120),
    "r195_trend_grid": ("slope", .25, .125, .5),
    "r195_high_trailing_stop": ("atr_multiple", 5., 3., 10.),
    "r195_pessimistic_q": ("pessimism", 1., .5, 2.),
}
PRIMARY_NAMES = tuple(PARAMS)
CONFIGS = {name + suffix: (name, {spec[0]: value})
           for name, spec in PARAMS.items()
           for suffix, value in zip(("", "_low", "_high"), spec[1:])}


def _latch(on: pd.Series, off: pd.Series) -> np.ndarray:
    """1 after ``on``, 0 after ``off``, otherwise the previous state."""
    state = pd.Series(np.where(on, 1., np.where(off, 0., np.nan)), index=on.index)
    return state.ffill().fillna(0.).to_numpy()


def _trend(close: pd.Series, days: int = 100, band: float = .01) -> np.ndarray:
    anchor = close.rolling(days).mean()
    return _latch(close > anchor * (1 + band), close < anchor * (1 - band))


def _normal_cdf(x: float) -> float:
    return .5 * (1. + erf(x / sqrt(2.)))


# ------------------------------------------------------------ game theory

def bubble_exit_game(day: pd.DataFrame, onset: float) -> np.ndarray:
    """Ride the bubble, then sell before the others coordinate on selling.

    Abreu & Brunnermeier (2003, Econometrica 71(1)): traders learn one after
    another that a price is a bubble, and it bursts once enough have sold. The
    price is a bubble from the day it passes ``onset`` times its 200-day mean.
    Awareness then spreads evenly over 60 days and exposure falls with it.
    """
    close, riding = day["close"], _trend(day["close"])
    multiple = (close / close.rolling(200).mean()).to_numpy()
    out, aware = np.zeros(len(close)), 0.
    for t in range(len(close)):
        if multiple[t] > onset or aware > 0:
            aware = min(aware + 1 / 60, 1.)
        if multiple[t] < 1.2:
            aware = 0.
        out[t] = riding[t] * (1. - aware)
    return out


def gains_overhang(day: pd.DataFrame, holding_days: float) -> np.ndarray:
    """Hold while the average holder is in profit (the disposition effect).

    Grinblatt & Han (2005, JFE 78(2)): holders sell winners too early, so price
    lags value while unrealised gains are positive. Their cost basis moves
    towards the price by the share of coins traded. Volume over its own
    one-year median stands in for turnover, which makes it venue-independent.
    """
    close = day["close"].to_numpy()
    relative = (day["volume"] / day["volume"].rolling(365, min_periods=60).median()).to_numpy()
    turnover = np.clip(np.nan_to_num(relative, nan=1.) / holding_days, 0., .5)
    basis = np.empty(len(close))
    basis[0] = close[0]
    for t in range(1, len(close)):
        basis[t] = turnover[t] * close[t] + (1 - turnover[t]) * basis[t - 1]
    basis = pd.Series(basis, index=day.index)
    return _latch(day["close"] > basis * 1.01, day["close"] < basis * .99)


def belief_switching(day: pd.DataFrame, intensity: float) -> np.ndarray:
    """Trade the net demand of chartists and fundamentalists who switch sides.

    Brock & Hommes (1998, JEDC 22): agents move to the forecasting rule that
    earned more lately, by a logit choice of the given intensity. Chartists buy
    above the 50-day mean; fundamentalists buy below the one-year mean.
    """
    close = day["close"]
    ret = np.log(close).diff().fillna(0.)
    demand = np.column_stack((np.sign(close / close.rolling(50).mean() - 1).fillna(0.),
                              np.sign(close.rolling(365, min_periods=200).mean() / close - 1).fillna(0.)))
    unit = (ret / ret.rolling(60).std()).fillna(0.).to_numpy()
    earned = pd.DataFrame(np.vstack((np.zeros(2), demand[:-1])) * unit[:, None])
    fitness = (earned.ewm(halflife=60).mean() * np.sqrt(YEAR)).to_numpy()
    weight = np.exp(intensity * (fitness - fitness.max(axis=1, keepdims=True)))
    weight /= weight.sum(axis=1, keepdims=True)
    return np.clip((weight * demand).sum(axis=1), 0., 1.)


def minimax_call(day: pd.DataFrame, horizon: int) -> np.ndarray:
    """Replicate calls on BTC, the no-regret answer to "hold or stay out?".

    DeMarzo, Kremer & Mansour (2006, STOC; 2016, JET 163): bounding regret
    against both holding and cash in a game with the market is the same as
    replicating a call. One at-the-money call is struck every 30 days; the
    signal is the mean Black-Scholes delta of those still alive.
    """
    close = day["close"].to_numpy()
    sigma = np.log(day["close"]).diff().rolling(90).std().to_numpy()
    # Strikes are fixed to calendar days so that a longer history does not move them.
    epoch_day = (day.index.normalize() - pd.Timestamp("2015-01-01", tz="UTC")).days.to_numpy()
    strikes = np.flatnonzero(epoch_day % 30 == 0)
    out = np.zeros(len(close))
    for t in range(len(close)):
        alive = strikes[(strikes < t) & (strikes > t - horizon)]
        if len(alive) and np.isfinite(sigma[t]) and sigma[t] > 0:
            spread = sigma[t] * np.sqrt(horizon - (t - alive))
            d1 = np.log(close[t] / close[alive]) / spread + spread / 2
            out[t] = np.mean([_normal_cdf(x) for x in d1])
    return out


# --------------------------------------------------- statistics and learning

def context_tree(day: pd.DataFrame, depth: int) -> np.ndarray:
    """Quarter-Kelly on a Bayesian mixture over every variable-memory Markov chain.

    Context-tree weighting (Willems, Shtarkov & Tjalkens 1995), or Bayesian
    Context Trees (Kontoyiannis et al. 2022, JRSS-B 84(4)). Days are coded as
    down, flat or up at half a standard deviation. The tree averages exactly
    over all memory lengths up to ``depth``, so unsupported patterns cancel.
    """
    ret = np.log(day["close"]).diff()
    sigma = ret.rolling(60).std().shift(1).to_numpy()
    ret = ret.to_numpy()
    with np.errstate(invalid="ignore"):
        unit = ret / sigma
    out = np.zeros(len(ret))
    nodes: dict[tuple, list] = {}  # context -> [counts, log Pe, log Pw]
    sums, seen = np.zeros(3), np.zeros(3)
    symbols: list[int] = []

    def leaf() -> list:
        return [np.zeros(3), 0., 0.]

    def add(context: tuple, symbol: int, commit: bool) -> float:
        """Log weighted probability at the root once ``symbol`` is added."""
        child_old = child_new = 0.
        for k in range(len(context), -1, -1):
            counts, log_pe, log_pw = nodes.get(context[:k]) or leaf()
            new_pe = log_pe + np.log((counts[symbol] + .5) / (counts.sum() + 1.5))
            if k == len(context):
                new_pw = new_pe
            else:
                children = child_new - child_old + sum(
                    nodes[context[:k] + (s,)][2] for s in range(3) if context[:k] + (s,) in nodes)
                new_pw = np.logaddexp(new_pe, children) + np.log(.5)
            if commit:
                counts = counts.copy()
                counts[symbol] += 1
                updates[context[:k]] = [counts, new_pe, new_pw]
            child_old, child_new = log_pw, new_pw
        return child_new

    for t in range(len(ret)):
        if not np.isfinite(unit[t]):
            continue
        symbol = 0 if unit[t] < -.5 else 2 if unit[t] > .5 else 1
        if len(symbols) >= depth:
            updates: dict[tuple, list] = {}
            add(tuple(symbols[:-depth - 1:-1]), symbol, commit=True)
            nodes.update(updates)
        symbols.append(symbol)
        sums[symbol] += unit[t]
        seen[symbol] += 1
        if len(symbols) > 100:
            context = tuple(symbols[:-depth - 1:-1])
            log_p = np.array([add(context, s, commit=False) for s in range(3)])
            p = np.exp(log_p - np.logaddexp.reduce(log_p))
            drift = float(p @ (sums / np.maximum(seen, 1)))
            out[t] = np.clip(.25 * (drift / sigma[t] + .5), 0., 1.)
    return out


def _switching_thresholds(daily_sharpe: float, stay: float) -> tuple[float, float]:
    """Bull probabilities at which buying and selling pay for their cost."""
    grid = np.linspace(0., 1., 201)
    nodes, weights = np.polynomial.hermite_e.hermegauss(15)
    weights = weights / weights.sum()
    sigma = .035  # a typical BTC day; only the cost is measured in these units
    prior = grid * stay + (1 - grid) * (1 - stay)
    # Tomorrow's return in sigmas under each regime, and the posterior it gives.
    next_p, chance = [], []
    for sign, mass in ((1, prior), (-1, 1 - prior)):
        x = sign * daily_sharpe + nodes
        odds = np.exp(2 * daily_sharpe * x)
        next_p.append(prior[:, None] * odds / (prior[:, None] * odds + 1 - prior[:, None]))
        chance.append(mass[:, None] * weights)
    growth = (2 * prior - 1) * daily_sharpe * sigma - sigma ** 2 / 2
    flat = long = np.zeros(len(grid))
    for _ in range(3_000):
        expect = [sum((c * np.interp(p, grid, v)).sum(axis=1) for p, c in zip(next_p, chance))
                  for v in (flat, long)]
        stay_flat, stay_long = .998 * expect[0], growth + .998 * expect[1]
        flat, long = (np.maximum(stay_flat, stay_long - SIGNAL_COST),
                      np.maximum(stay_long, stay_flat - SIGNAL_COST))
    buy = grid[stay_long - SIGNAL_COST > stay_flat]
    sell = grid[stay_flat - SIGNAL_COST > stay_long]
    return (float(buy.min()) if len(buy) else 1.1, float(sell.max()) if len(sell) else -.1)


def optimal_switching(day: pd.DataFrame, regime_sharpe: float) -> np.ndarray:
    """Buy and sell at the thresholds that are optimal after trading costs.

    Dai, Zhang & Zhu (2010, SIAM J. Financial Math. 1; 2016, MOR 41(2)): with an
    unobserved bull/bear drift, the optimal rule buys when the filtered bull
    probability passes one threshold and sells below a lower one. Regimes last
    a year on average and earn plus or minus ``regime_sharpe``.
    """
    ret = np.log(day["close"]).diff()
    unit = (ret / ret.rolling(60).std().shift(1)).to_numpy()
    edge, stay = regime_sharpe / np.sqrt(YEAR), 1 - 1 / YEAR
    buy, sell = _switching_thresholds(edge, stay)
    out, p, held = np.zeros(len(unit)), .5, 0.
    for t, x in enumerate(unit):
        if np.isfinite(x):
            p = p * stay + (1 - p) * (1 - stay)
            odds = np.exp(2 * edge * x)
            p = p * odds / (p * odds + 1 - p)
        held = 1. if p > buy else 0. if p < sell else held
        out[t] = held
    return out


def thompson_matching(day: pd.DataFrame, halflife: float) -> np.ndarray:
    """Hold in proportion to the probability that the drift is positive.

    Thompson (1933); Agrawal & Goyal (2012, COLT). Thompson sampling picks an
    arm with the probability that it is best. Holding that probability as a
    fraction is its average action without the random trades.
    """
    ret = np.log(day["close"]).diff()
    window = ret.ewm(halflife=halflife, min_periods=60)
    decay = .5 ** (1 / halflife)
    score = window.mean() / window.std() * np.sqrt((1 + decay) / (1 - decay))
    return np.array([_normal_cdf(x) if np.isfinite(x) else 0. for x in score])


def trend_grid(day: pd.DataFrame, slope: float) -> np.ndarray:
    """A grid bot that only runs in an uptrend: add on dips, trim on spikes.

    Constant-mix rebalancing earns the volatility premium (Fernholz & Shay
    1982, J. Finance 37(2)) and loses it in a crash. So 50-100% is held by the
    distance from the 20-day mean, and nothing below the 100-day mean.
    """
    close = day["close"]
    z = (close - close.rolling(20).mean()) / close.rolling(20).std()
    return _trend(close) * np.clip(.75 - slope * z.fillna(0.).to_numpy(), .5, 1.)


def high_trailing_stop(day: pd.DataFrame, atr_multiple: float) -> np.ndarray:
    """Buy a one-year high and leave on a trailing stop.

    Wilcox & Crittenden (2005); Zarattini, Pagani & Wilcox (2025), "Does Trend
    Following Still Work on Stocks?". The stop trails the highest close since
    entry by a multiple of the 42-day average true range and is checked at the
    daily close, so no resting stop order is needed.
    """
    close, previous = day["close"], day["close"].shift(1)
    spread = np.maximum(day["high"], previous) - np.minimum(day["low"], previous)
    atr = spread.rolling(42).mean().to_numpy()
    high = close.rolling(365, min_periods=200).max().to_numpy()
    price = close.to_numpy()
    out, peak = np.zeros(len(price)), None
    for t in range(len(price)):
        if peak is None:
            if np.isfinite(high[t]) and price[t] >= high[t]:
                peak = price[t]
        else:
            peak = max(peak, price[t])
            if price[t] < peak - atr_multiple * atr[t]:
                peak = None
        out[t] = peak is not None
    return out


def pessimistic_q(day: pd.DataFrame, pessimism: float) -> np.ndarray:
    """Offline reinforcement learning that distrusts what it has rarely seen.

    Pessimistic value iteration (Jin, Yang & Wang 2021, ICML). Eight states:
    above the 100-day mean, 20-day return up, volatility above its one-year
    median; the action is long or flat. On the first day of each year it solves
    the decision problem on past data, each mean return reduced by
    ``pessimism`` standard errors and every switch charged 41bp.
    """
    close = day["close"]
    ret = np.log(close).diff()
    vol = ret.rolling(20).std()
    state = (4 * (close > close.rolling(100).mean()) + 2 * (close > close.shift(20))
             + (vol > vol.rolling(365, min_periods=100).median())).to_numpy()
    ret, years = ret.to_numpy(), day.index.year
    out, held, policy = np.zeros(len(close)), 0, None
    for t in range(len(close)):
        if t >= WARMUP_DAYS - 1 and (policy is None or years[t] != years[t - 1]):
            first = 100
            now, later, earned = state[first:t], state[first + 1:t + 1], ret[first + 1:t + 1]
            reward, move = np.full(8, -1.), np.eye(8)
            for s in range(8):
                mine = now == s
                if mine.sum() > 1:
                    reward[s] = (earned[mine].mean()
                                 - pessimism * earned[mine].std(ddof=1) / np.sqrt(mine.sum()))
                    move[s] = np.bincount(later[mine], minlength=8) / mine.sum()
            value = np.zeros((8, 2))  # [state, currently long]
            for _ in range(2_000):
                follow = .99 * move @ value
                flat, long = follow[:, 0], reward + follow[:, 1]
                value = np.column_stack((np.maximum(flat, long - SIGNAL_COST),
                                         np.maximum(flat - SIGNAL_COST, long)))
            policy = np.column_stack((long - SIGNAL_COST > flat, long >= flat - SIGNAL_COST))
        if policy is not None:
            held = int(policy[state[t], held])
        out[t] = held
    return out


SIGNALS = {"r195_" + f.__name__: f for f in (
    bubble_exit_game, gains_overhang, belief_switching, minimax_call, context_tree,
    optimal_switching, thompson_matching, trend_grid, high_trailing_stop, pessimistic_q)}


# ---------------------------------------------------------------- strategy

def complete_days(df: pd.DataFrame) -> pd.DataFrame:
    """UTC daily candles of days with all 288 bars, stamped at their last bar."""
    ts = df.index.tz_convert("UTC")
    groups = df.groupby(ts.normalize())
    day = groups.agg({"open": "first", "high": "max", "low": "min",
                      "close": "last", "volume": "sum"})
    full = groups.size() == 288
    day.index = day.index + pd.Timedelta(hours=23, minutes=55)
    return day[full.to_numpy()]


class DailySignal(Strategy):
    """One R-195 signal under the shared size, band and daily clock."""

    warmup = WARMUP_DAYS * 288

    def __init__(self, name: str) -> None:
        self.name = name
        self.family, self.params = CONFIGS[name]
        self.full_history = self.family in ("r195_context_tree", "r195_pessimistic_q")

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        day = complete_days(df)
        signal = SIGNALS[self.family](day, **self.params)
        vol = (np.log(day["close"]).diff().rolling(90).std() * np.sqrt(YEAR)).to_numpy()
        target, held = np.zeros(len(day)), 0.
        for t in range(WARMUP_DAYS - 1, len(day)):
            if np.isfinite(vol[t]) and vol[t] > 0:
                desired = signal[t] * min(TARGET_VOL / vol[t], MAX_LEVERAGE)
                if desired == 0. or abs(desired - held) > DEADBAND:
                    held = desired
            target[t] = held
        daily = pd.Series(target, index=day.index)
        df["target"] = daily.reindex(df.index.tz_convert("UTC"), method="ffill").fillna(0.).to_numpy()
        return df

    def on_bar(self, ctx: Context) -> None:
        target = float(ctx.bar["target"])
        if abs(target - float(ctx.prev["target"])) > 1e-9:
            ctx.order_notional(target)


def make_strategy(name: str) -> DailySignal:
    return DailySignal(name)
