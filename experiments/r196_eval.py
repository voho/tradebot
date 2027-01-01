#!/usr/bin/env python
"""R-196 evaluation: ``train`` first, then, once committed, ``holdout``.

Protocol and decision rule: ``experiments/r196_protocol.md``.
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

from experiments.all_strategies_rank import make
from experiments.fair_protocol import MARKETS, funding_series, run_fair
from experiments.r195_eval import CELLS, _frame
from experiments.r196_strategies import CONFIGS, PARENTS, PRIMARY_NAMES
from tradebot.inference import annualized_sharpe, daily_returns, paired_bootstrap
from tradebot.metrics import compute_metrics

OUT = ROOT / "reports/r196_strategies"
CONTROLS = ("buy_and_hold", *dict.fromkeys(PARENTS.values()))


def one(job):
    name, (cell, asset, market, start, end) = job
    df = _frame(asset)
    result = run_fair(make(name), df, MARKETS[market], pd.Timestamp(start, tz="UTC"),
                      pd.Timestamp(end, tz="UTC") if end else None,
                      funding_series(df.index) if market == "futures_5x" else None)
    metrics, returns = compute_metrics(result), daily_returns(result.equity)
    return (dict(strategy=name, cell=cell, final_balance=metrics.final_balance,
                 sharpe=annualized_sharpe(returns.to_numpy()),
                 max_drawdown_pct=metrics.max_drawdown_pct, fills=len(result.fills),
                 in_market_pct=metrics.time_in_market_pct, liquidated=metrics.liquidated),
            returns.rename(f"{name}|{cell}"))


def run(stage: str, workers: int) -> None:
    jobs = [(name, cell) for name in (*CONTROLS, *CONFIGS) for cell in CELLS[stage]]
    with ProcessPoolExecutor(workers) as pool:
        results = list(pool.map(one, jobs, chunksize=3))
    frame = pd.DataFrame([row for row, _ in results])
    OUT.mkdir(parents=True, exist_ok=True)
    frame.to_csv(OUT / f"{stage}_cells.csv", index=False)
    print(frame[frame.strategy.isin((*CONTROLS, *PRIMARY_NAMES))].pivot(
        index="strategy", columns="cell", values=["final_balance", "sharpe"]).round(2).to_string())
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
                                annualized_sharpe, mean_block=30., n_boot=10_000, seed=196, level=level).diff

    for name in PRIMARY_NAMES:
        parent = PARENTS[name]
        diff, over = versus(name, "buy_and_hold", .9975), versus(name, parent, .95)
        family = [name, name + "_low", name + "_high"]
        gates = dict(
            edge_validation=sharpe.loc[name, "validation"] > hold["validation"] + .2,
            edge_holdout=sharpe.loc[name, "holdout"] > hold["holdout"] + .2,
            interval=diff.lo > 0,
            eth=sharpe.loc[name, "holdout_eth"] >= hold["holdout_eth"],
            bitstamp=sharpe.loc[name, "holdout_bitstamp"] >= hold["holdout_bitstamp"],
            plateau=bool(np.ptp(sharpe.loc[family, "holdout"]) <= .2
                         and (final.loc[family, "holdout"] > 1_000).all()),
            parent=sharpe.loc[name, "holdout"] > sharpe.loc[parent, "holdout"])
        rows.append(dict(strategy=name, d_sharpe=diff.point, lo=diff.lo, hi=diff.hi,
                         d_parent_validation=sharpe.loc[name, "validation"] - sharpe.loc[parent, "validation"],
                         d_parent=over.point, d_parent_lo=over.lo, d_parent_hi=over.hi, **gates,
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
