#!/usr/bin/env python
"""R-197 evaluation: ``train`` first, then, once committed, ``holdout``.

Protocol and decision rule: ``experiments/r197_protocol.md``.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "experiments")]

import numpy as np
import pandas as pd

from experiments import r197_strategies as r197
from experiments.all_strategies_rank import make
from experiments.fair_protocol import MARKETS, funding_series, run_fair
from experiments.r195_eval import CELLS, _frame
from experiments.r197_strategies import CONFIGS, EQUAL_SPLIT, PRIMARY_NAMES, SLEEVES
from tradebot.inference import annualized_sharpe, daily_returns, paired_bootstrap
from tradebot.metrics import compute_metrics

OUT = ROOT / "reports/r197_portfolios"
CONTROLS = ("buy_and_hold", *SLEEVES)


def one(job):
    (cell, asset, market, start, end), names = job
    df = _frame(asset).loc[:end]
    # Every portfolio holds the same sleeves, so they are computed once per job.
    if any(name in CONFIGS for name in names):
        sleeves = r197.sleeve_targets(df)
        r197.sleeve_targets = lambda _: sleeves
    funding = funding_series(df.index) if market == "futures_5x" else None
    results = []
    for name in names:
        strategy = r197.make_strategy(name) if name in CONFIGS else make(name)
        result = run_fair(strategy, df, MARKETS[market], pd.Timestamp(start, tz="UTC"), funding=funding)
        metrics, returns = compute_metrics(result), daily_returns(result.equity)
        results.append((dict(strategy=name, cell=cell, final_balance=metrics.final_balance,
                             sharpe=annualized_sharpe(returns.to_numpy()),
                             max_drawdown_pct=metrics.max_drawdown_pct, fills=len(result.fills),
                             in_market_pct=metrics.time_in_market_pct, liquidated=metrics.liquidated),
                        returns.rename(f"{name}|{cell}")))
    return results


def run(stage: str, workers: int) -> None:
    names = tuple(CONFIGS)
    jobs = [(cell, part) for cell in CELLS[stage] for part in (names[:5], names[5:], CONTROLS)]
    # A fresh process per job, because a job replaces sleeve_targets.
    with ProcessPoolExecutor(workers, max_tasks_per_child=1) as pool:
        results = [pair for part in pool.map(one, jobs) for pair in part]
    frame = pd.DataFrame([row for row, _ in results])
    OUT.mkdir(parents=True, exist_ok=True)
    frame.to_csv(OUT / f"{stage}_cells.csv", index=False)
    print(frame[~frame.strategy.str.endswith(("_low", "_high"))].pivot(
        index="strategy", columns="cell", values=["final_balance", "sharpe", "max_drawdown_pct"]
    ).round(2).to_string())
    if stage == "holdout":
        decide(frame, {curve.name: curve for _, curve in results})


def decide(holdout: pd.DataFrame, curves: dict) -> None:
    """The frozen rule. Anything short of every gate is NEGATIVE."""
    cells = pd.concat([pd.read_csv(OUT / "train_cells.csv"), holdout])
    sharpe = cells.pivot(index="strategy", columns="cell", values="sharpe")
    final = cells.pivot(index="strategy", columns="cell", values="final_balance")
    hold, rows = sharpe.loc["buy_and_hold"], []

    def versus(name, other, level):
        return paired_bootstrap(curves[f"{name}|holdout"].to_numpy(), curves[f"{other}|holdout"].to_numpy(),
                                annualized_sharpe, mean_block=30., n_boot=10_000, seed=197, level=level).diff

    for name in PRIMARY_NAMES:
        diff, over = versus(name, "buy_and_hold", 1 - .05 / 3), versus(name, EQUAL_SPLIT, .95)
        family = [name, name + "_low", name + "_high"]
        gain = sharpe.loc[name] - sharpe.loc[EQUAL_SPLIT]
        gates = dict(
            edge_validation=sharpe.loc[name, "validation"] > hold["validation"] + .2,
            edge_holdout=sharpe.loc[name, "holdout"] > hold["holdout"] + .2,
            interval=diff.lo > 0,
            eth=sharpe.loc[name, "holdout_eth"] >= hold["holdout_eth"],
            bitstamp=sharpe.loc[name, "holdout_bitstamp"] >= hold["holdout_bitstamp"],
            plateau=bool(np.ptp(sharpe.loc[family, "holdout"]) <= .2
                         and (final.loc[family, "holdout"] > 1_000).all()),
            equal_split=gain["validation"] > 0 and gain["holdout"] > 0)
        rows.append(dict(strategy=name, d_sharpe=diff.point, lo=diff.lo, hi=diff.hi,
                         d_equal_validation=gain["validation"], d_equal=over.point,
                         d_equal_lo=over.lo, d_equal_hi=over.hi, **gates,
                         verdict="PROMOTED" if all(gates.values()) else "NEGATIVE"))
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "decision.csv", index=False)
    print(table.round(3).to_string(index=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=tuple(CELLS))
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    run(args.stage, args.workers)
