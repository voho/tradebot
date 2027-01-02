#!/usr/bin/env python
"""Pick the five sleeves of the R-197 portfolios, from results before 2023 only.

Reads the spot daily returns that ``all_strategies_rank.py`` saves for every
ranked strategy and applies the rule of ``experiments/r197_protocol.md``:

- good: before 2023, a higher Sharpe than ``buy_and_hold``, and money made in
  both 2017-2020 and 2021-2022;
- usable: the decision is a ``target`` column computed from candles alone, so a
  portfolio can hold the strategy without giving it an account of its own.
  Checked by replaying that column: it must earn what the strategy earned;
- very different: of all sets of five, the one whose most similar pair is
  least correlated.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from itertools import combinations
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "experiments")]

import numpy as np
import pandas as pd

from experiments.all_strategies_rank import BENCHMARK, HOLDOUT, _read_curves, make
from experiments.bot_readiness import ACCOUNT
from experiments.fair_protocol import MARKETS, START, load_btc
from experiments.r197_strategies import paper_returns
from tradebot.inference import annualized_sharpe

OUT = ROOT / "reports/r197_portfolios"
SLEEVES = 5
SAME = .98  # correlation at which a replay counts as the strategy itself


def qualified(returns: pd.DataFrame) -> pd.DataFrame:
    rows = [dict(strategy=name, sharpe=annualized_sharpe(r.to_numpy()),
                 train=float((1 + r.loc[:"2020"]).prod()), validation=float((1 + r.loc["2021":]).prod()))
            for name, r in returns.items()]
    table = pd.DataFrame(rows).set_index("strategy")
    good = ((table.sharpe > table.sharpe[BENCHMARK]) & (table.train > 1) & (table.validation > 1)
            & ~table.index.isin(ACCOUNT))
    return table[good].sort_values("sharpe", ascending=False)


def replay(name: str) -> pd.Series:
    """Daily returns before 2023 of an account that only follows ``target``."""
    df = load_btc().loc[:HOLDOUT - pd.Timedelta(minutes=5)]
    target = np.clip(np.nan_to_num(make(name).prepare(df.copy())["target"].to_numpy(dtype=float)), 0, 1)
    cost = MARKETS["spot"].fee_rate + 1e-4
    returns = paper_returns(df, target[:, None], cost)[0].loc[START + pd.Timedelta(days=7):]
    return returns.set_axis(returns.index.normalize()).rename(name)


def most_different(corr: pd.DataFrame, size: int = SLEEVES) -> list[str]:
    """Add pairs from the least correlated up until ``size`` names are all linked."""
    pairs = sorted((corr.loc[a, b], a, b) for a, b in combinations(corr.index, 2))
    linked = {name: set() for name in corr.index}
    for _, a, b in pairs:
        # Any set completed by this pair contains it, so search only its common neighbours.
        for rest in combinations(sorted(linked[a] & linked[b]), size - 2):
            if all(y in linked[x] for x, y in combinations(rest, 2)):
                return sorted((a, b, *rest))
        linked[a].add(b)
        linked[b].add(a)
    raise ValueError(f"fewer than {size} strategies")


if __name__ == "__main__":
    curves = _read_curves().filter(like="|spot").loc[:HOLDOUT - pd.Timedelta(days=1)]
    curves.columns = curves.columns.str.removesuffix("|spot")
    table = qualified(curves.fillna(0.))
    with ProcessPoolExecutor(4) as pool:
        replays = pd.concat(pool.map(replay, table.index), axis=1)
    table["replay_corr"] = replays.corrwith(curves[table.index])
    corr = curves[table.index[table.replay_corr >= SAME]].corr()
    chosen = most_different(corr)
    table["chosen"] = table.index.isin(chosen)
    OUT.mkdir(parents=True, exist_ok=True)
    table.to_csv(OUT / "selection.csv")
    print(f"{len(table)} of {curves.shape[1]} are good, {len(corr)} of them usable\n{table[table.chosen].round(2).to_string()}")
    print(corr.loc[chosen, chosen].round(2).to_string())
