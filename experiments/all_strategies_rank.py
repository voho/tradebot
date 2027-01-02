#!/usr/bin/env python
"""Rank every reproducible strategy tried in this repo, by profit.

One dataset and one protocol for all rows, in ``experiments/fair_protocol.py``:
BTC 5-minute bars, warmed up on 2015-2016, a fresh $1,000 on 2017-01-01, 1bp
slippage, and three markets: Binance spot (0.10%), Bitstamp spot (0.40%) and 5x
futures (0.05%) with funding charged. Until R-195 every strategy started cold
and futures paid no funding; ``--reproduce`` still checks the registered rows
against ``reports/comparison.csv``, which keeps that older protocol.

Rows:
- the registered single-asset strategies;
- the frozen candidates from R-188 and R-190 to R-197;
- 44 older candidates (R-28 to R-179) that build from their shipped defaults,
  run on the BTC series alone and read no other file (probed empirically).

Older classes that need external data, per-round calibration or a
multi-asset universe are not reconstructable here and are not ranked.

Intervals use ``scripts/inference.py``'s procedure on full-period spot: a
paired stationary bootstrap against ``buy_and_hold`` (30-day blocks, 2,000
resamples, seed 7, 95%) for log growth and max drawdown.

These full-period runs read the 2023+ holdout, so they count as holdout
consultations (docs/LEDGER.md). No verdict is changed by them.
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

from tradebot.broker import MarketSpec
from tradebot.data import load_ohlcv_csv
from tradebot.engine import run_backtest
from experiments.fair_protocol import MARKETS, funding_series, load_btc, run_fair
from tradebot.inference import (annualized_sharpe, daily_returns, max_drawdown_from_returns,
                                paired_bootstrap, stationary_bootstrap_indices,
                                total_log_return)
from tradebot.metrics import compute_metrics

OUT = ROOT / "reports/all_strategies"
FULL_HISTORY = ROOT / "data/btcusd_spot_5m.csv.gz"
COMPARISON_MARKETS = {"spot": MarketSpec.spot(fee_rate=0.001),
                      "futures_5x": MarketSpec.futures(leverage=5.0, fee_rate=0.0005)}
HOLDOUT = pd.Timestamp("2023-01-01", tz="UTC")
BENCHMARK = "buy_and_hold"
R188 = ("robust_kelly", "coin_betting", "level_k", "focal_levels", "mfg_crowding",
        "noise_area_breakout", "intraday_momentum", "session_drift",
        "vwap_reversion", "jump_momentum")
# Older strategies that rebuild faithfully from their shipped defaults on the
# BTC series alone (empirically probed: they construct, trade, and read no
# file but BTC prices). Controls, ablations, harness helpers and anything that
# needs funding, on-chain, basis, MVRV or per-round calibration are excluded.
# Also excluded: classes whose shipped defaults switch their mechanism off
# (they reproduce kelly_regime_v4 bit for bit, so the row would not be the
# strategy their round tested): R-101 static jackknife, R-141, R-142, R-165.
OLDER = (  # (module, strategy name, round)
    ("eprocess_regime", "eprocess_regime", "R-28"),
    ("kelly_regime_v5_bayes", "kelly_regime_v5_bayes", "R-34"),
    ("kelly_regime_v5_damp", "kelly_regime_v5_damp", "R-34"),
    ("kelly_regime_v6_state_kelly", "kelly_regime_v6_state_kelly", "R-37"),
    ("kelly_regime_v7_crra", "kelly_regime_v7_crra", "R-38"),
    ("kelly_regime_v7_ddcap", "kelly_regime_v7_ddcap", "R-38"),
    ("kelly_regime_v8_ladder_bag", "kelly_regime_v8_ladder_bag", "R-40"),
    ("kelly_regime_v8_uncertainty_shrink", "kelly_regime_v8_uncertainty_shrink", "R-40"),
    ("kelly_regime_v11_robust_ladder", "kelly_regime_v11_robust_ladder", "R-45"),
    ("kelly_regime_v12_cppi_conservative", "kelly_regime_v12_cppi_conservative", "R-46"),
    ("kelly_regime_v12_cppi_hurst", "kelly_regime_v12_cppi_hurst", "R-46"),
    ("r59_novel_relative_vol_scale", "kelly_regime_v58_relvol", "R-59"),
    ("r60_novel_cusum_vote", "kelly_regime_r60_cusum_vote", "R-60"),
    ("r61_conservative_zscore_reversion", "kelly_regime_v61_zscore_reversion", "R-61"),
    ("r61_novel_hurst_gated_reversion", "kelly_regime_v61_hurst_gated_reversion", "R-61"),
    ("r62_conservative_voltarget_only", "r62_conservative_voltarget_only", "R-62"),
    ("r62_novel_vote_constant_exposure", "r62_novel_vote_constant_exposure", "R-62"),
    ("r64_novel_aim_partial_adjustment", "r64_novel_gp_aim_partial_adjustment", "R-64"),
    ("r64_conservative_trade_to_boundary", "r64_conservative_trade_to_boundary", "R-64"),
    ("r66_novel_scaled_band", "r66_novel_scaled_band", "R-66"),
    ("r66_conservative_snap_to_flat", "r66_conservative_snap_to_flat", "R-66"),
    ("r80_conservative_hitrate_confirm", "r80_conservative_hitrate_confirm", "R-80"),
    ("r80_novel_metalabel_logistic", "kelly_regime_v80_metalabel", "R-80"),
    ("r84_conservative_volume_confirm", "r84_conservative_volume_confirm", "R-84"),
    ("r87_conservative_aci_confidence", "kelly_regime_v4_aci_conservative", "R-87"),
    ("r87_novel_aci_conformal_scale", "kelly_regime_aci_conformal", "R-87"),
    ("r93_shared", "r93_gz_scaled_kelly", "R-93"),
    ("r101_novel_jackknife_causal", "kelly_regime_v4_jackknife_causal", "R-101"),
    ("r125_novel_cvar_kelly", "r125_novel_cvar_kelly", "R-125"),
    ("r128_conservative_ev_band", "r128_conservative_ev_band", "R-128"),
    ("r128_novel_adaptive_band", "r128_novel_adaptive_band", "R-128"),
    ("r129_conservative_per_expert_band", "r129_conservative_per_expert_band", "R-129"),
    ("r129_novel_bucket_band", "r129_novel_bucket_band", "R-129"),
    ("r130_novel_commission_avoidant", "r130_cape_commission_avoidant", "R-130"),
    ("r131_conservative_turnover_band", "r131_conservative_turnover_band", "R-131"),
    ("r131_novel_turnover_throttle", "r131_novel_turnover_throttle", "R-131"),
    ("r133_mechanisms", "r133_conservative_turnover_band", "R-133"),
    ("r133_mechanisms", "r133_novel_turnover_throttle", "R-133"),
    ("r136_conservative_har_rv_scale", "r136_conservative_har_rv_scale", "R-136"),
    ("r157_elliott_confidence_novel", "elliott_confidence_kelly_v4", "R-157"),
    ("r177_conservative_signed_vote", "r177_conservative_signed_vote", "R-177"),
    ("r177_novel_state_kelly_short", "r177_novel_state_kelly_short", "R-177"),
    ("r179_conservative", "r179_conservative_meta_veto", "R-179"),
    ("r179_novel", "r179_novel_meta_sigmoid", "R-179"),
)


def _older_classes() -> dict[str, tuple[type, str]]:
    import importlib
    out = {}
    for module, name, label in OLDER:
        mod = importlib.import_module(module)
        cls = next(c for c in vars(mod).values()
                   if isinstance(c, type) and getattr(c, "name", None) == name and c.__module__ == mod.__name__)
        out[name] = (cls, label)
    return out


def verdicts() -> dict[str, str]:
    """Round label -> the verdict word(s) of its ledger heading."""
    import re
    out = {}
    for line in (ROOT / "docs/LEDGER.md").read_text().splitlines():
        m = re.match(r"### (R-\d+) · [^·]+ · ([A-Z][A-Z-]*)", line)
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2)
    return out


def registered() -> list[str]:
    return sorted(pd.read_csv(ROOT / "reports/comparison.csv").strategy.unique())


def candidates() -> dict[str, str]:
    """Unregistered candidate -> round label."""
    from experiments.r190_variations import CONFIGS
    from experiments.r191_strategies import PRIMARY_NAMES as R191
    from experiments.r192_strategies import PRIMARY_NAMES as R192
    from experiments.r193_strategies import PRIMARY_NAMES as R193
    from experiments.r194_strategies import PRIMARY_NAMES as R194
    from experiments.r195_strategies import PRIMARY_NAMES as R195
    from experiments.r196_strategies import PRIMARY_NAMES as R196
    from experiments.r197_strategies import PRIMARY_NAMES as R197
    out = {name: label for name, (_, label) in _older_classes().items()}
    out.update({name: "R-188" for name in R188})
    out.update({config[0]: "R-190" for config in CONFIGS})
    for label, names in (("R-191", R191), ("R-192", R192), ("R-193", R193), ("R-194", R194),
                         ("R-195", R195), ("R-196", R196), ("R-197", R197)):
        out.update({name: label for name in names})
    return out


def make(name: str):
    from tradebot.registry import available_strategies, get_strategy
    if name in available_strategies():
        return get_strategy(name)
    older = _older_classes()
    if name in older:
        return older[name][0]()
    if name in R188:
        from r188_shared import _cls, frozen_params
        return _cls(name)(**frozen_params()[name])
    module = {"r190": "r190_variations", "r191": "r191_strategies", "r192": "r192_strategies",
              "r193": "r193_strategies", "r194": "r194_strategies", "r195": "r195_strategies",
              "r196": "r196_strategies", "r197": "r197_strategies"}[name[:4]]
    return __import__(f"experiments.{module}", fromlist=["make_strategy"]).make_strategy(name)


_DF = _FUNDING = None


def one(job):
    global _DF, _FUNDING
    name, market = job
    if _DF is None:
        _DF = load_btc()
        _FUNDING = funding_series(_DF.index)
    result = run_fair(make(name), _DF, MARKETS[market], funding=_FUNDING)
    m, returns = compute_metrics(result), daily_returns(result.equity)
    since = (1_000.0 * m.final_balance / result.equity.loc[:HOLDOUT].iloc[-1]
             if result.equity.loc[:HOLDOUT].iloc[-1] > 0 else 0.0)
    row = dict(strategy=name, market=market, final_balance=m.final_balance,
               since_2023=since, num_trades=m.num_trades, fills=len(result.fills),
               max_drawdown_pct=m.max_drawdown_pct,
               sharpe=annualized_sharpe(returns.to_numpy()), liquidated=bool(m.liquidated))
    return row, returns.rename(f"{name}|{market}")


def _read_curves() -> pd.DataFrame:
    """Saved daily returns with a real UTC date index.

    The CSV round trip returns text dates; merging those with fresh
    DatetimeIndex columns would double the rows and pad every series with
    zeros. Normalise, then collapse any rows that share a date.
    """
    curves = pd.read_csv(OUT / "daily_returns.csv.gz", index_col=0)
    curves.index = pd.to_datetime(curves.index, utc=True)
    return curves.groupby(level=0).first()


def run(workers: int, add: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    names = [*registered(), *candidates()]
    if add:
        done_frame = pd.read_csv(OUT / "runs.csv")
        done_curves = _read_curves()
        names = [n for n in names if n not in set(done_frame.strategy)]
    jobs = sorted(((n, k) for n in names for k in MARKETS),
                  key=lambda j: "transformer" not in j[0])  # slowest first
    with ProcessPoolExecutor(workers) as pool:
        results = list(pool.map(one, jobs))
    frame = pd.DataFrame([row for row, _ in results])
    curves = pd.concat([curve for _, curve in results], axis=1)
    curves.index = pd.to_datetime(curves.index, utc=True)
    if add:
        frame = pd.concat([done_frame, frame], ignore_index=True)
        curves = pd.concat([done_curves, curves], axis=1)
    OUT.mkdir(parents=True, exist_ok=True)
    frame.to_csv(OUT / "runs.csv", index=False)
    curves.to_csv(OUT / "daily_returns.csv.gz")
    return frame, curves


def _comparison_balance(key) -> float:
    global _DF
    if _DF is None:
        _DF = load_ohlcv_csv(FULL_HISTORY)
    return run_backtest(make(key[0]), _DF, COMPARISON_MARKETS[key[1]], 1_000.0).final_balance


def reproduce(workers: int) -> pd.DataFrame:
    """Every registered row must still reproduce reports/comparison.csv."""
    table = pd.read_csv(ROOT / "reports/comparison.csv").set_index(["strategy", "market"])
    with ProcessPoolExecutor(workers) as pool:
        mine = list(pool.map(_comparison_balance, table.index))
    check = pd.DataFrame([dict(strategy=k[0], market=k[1], rerun=a, committed=b,
                               ok=abs(a - b) <= max(1.0, 1e-6 * abs(b)))
                          for k, a, b in zip(table.index, mine, table.final_balance)])
    check.to_csv(OUT / "reproduction_check.csv", index=False)
    return check


def intervals(curves: pd.DataFrame, names: list[str]) -> pd.DataFrame:
    """Paired bootstrap vs spot buy-and-hold, exactly as scripts/inference.py."""
    window = curves.dropna(how="all")
    bench = window[f"{BENCHMARK}|spot"].fillna(0.).to_numpy()
    idx = stationary_bootstrap_indices(len(window), 30.0, 2_000, np.random.default_rng(7))
    rows = []
    for name in names:
        r = window[f"{name}|spot"].fillna(0.).to_numpy()
        growth = paired_bootstrap(r, bench, total_log_return, indices=idx, level=.95)
        dd = paired_bootstrap(r, bench, max_drawdown_from_returns, indices=idx, level=.95)
        rows.append(dict(strategy=name, d_log_growth=growth.diff.point,
                         d_log_growth_lo=growth.diff.lo, d_log_growth_hi=growth.diff.hi,
                         d_max_dd_pp=dd.diff.point, d_max_dd_lo=dd.diff.lo, d_max_dd_hi=dd.diff.hi))
    return pd.DataFrame(rows)


def build(frame: pd.DataFrame, curves: pd.DataFrame) -> pd.DataFrame:
    labels = candidates()
    verdict = verdicts()
    rows = []
    for name, group in frame.groupby("strategy"):
        g = group.set_index("market")
        # Bitstamp is the same spot bet at a higher fee, so it never picks the market.
        best = g.final_balance[["spot", "futures_5x"]].idxmax()
        rows.append(dict(
            strategy=name, origin=labels.get(name, "registered"),
            status=(f"evaluated, {verdict.get(labels[name].split()[0], 'NEGATIVE')}"
                    if name in labels else "registered"),
            spot=g.loc["spot", "final_balance"], bitstamp=g.loc["bitstamp", "final_balance"],
            futures_5x=g.loc["futures_5x", "final_balance"],
            profit=g.loc[best, "final_balance"] - 1_000.0, best_market=best,
            profit_since_2023=g.loc[best, "since_2023"] - 1_000.0, sharpe=g.loc[best, "sharpe"],
            max_dd=g.loc[best, "max_drawdown_pct"], trades=int(g.loc[best, "num_trades"])))
    ranked = pd.DataFrame(rows).merge(intervals(curves, list(frame.strategy.unique())), on="strategy")
    ranked = ranked.sort_values("profit", ascending=False).reset_index(drop=True)
    ranked.insert(0, "rank", ranked.index + 1)
    ranked.to_csv(OUT / "ranked.csv", index=False)
    return ranked


def money(x: float) -> str:
    sign = "-" if x < 0 else ""
    x = abs(x)
    return f"{sign}${x / 1000:,.1f}K" if x >= 10_000 else f"{sign}${x:,.0f}" if x >= 100 else f"{sign}${x:,.2f}"


def source_path(name: str) -> str:
    """Repository-relative path of the file that implements ``name``."""
    import inspect
    return Path(inspect.getsourcefile(type(make(name)))).resolve().relative_to(ROOT).as_posix()


def markdown(ranked: pd.DataFrame) -> str:
    lines = ["| # | strategy | from | profit | Sharpe | profit since 2023 | max drawdown "
             "| Binance spot | Bitstamp spot | futures 5x |",
             "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in ranked.itertuples():
        lines.append(f"| {r.rank} | [{r.strategy}]({source_path(r.strategy)}) | {r.origin} | "
                     f"{money(r.profit)} | {r.sharpe:.2f} | {money(r.profit_since_2023)} | "
                     f"{r.max_dd:.0f}% | {money(r.spot)} | {money(r.bitstamp)} | {money(r.futures_5x)} |")
    return "\n".join(lines)


README_BEGIN = "<!-- comparison:begin -->"
README_END = "<!-- comparison:end -->"


def write_readme(table: str) -> None:
    """Replace the README ranking between its markers (the only ranking table)."""
    path = ROOT / "README.md"
    text = path.read_text()
    head, rest = text.split(README_BEGIN)
    _, tail = rest.split(README_END)
    path.write_text(f"{head}{README_BEGIN}\n{table}\n{README_END}{tail}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--reuse", action="store_true", help="rebuild from saved runs")
    parser.add_argument("--add", action="store_true", help="run only strategies missing from saved runs")
    parser.add_argument("--reproduce", action="store_true",
                        help="only check the registered rows against reports/comparison.csv")
    args = parser.parse_args()
    if args.reproduce:
        check = reproduce(args.workers)
        print(check[~check.ok].to_string(index=False) if not check.ok.all()
              else f"all {len(check)} registered rows reproduce reports/comparison.csv")
        sys.exit(not check.ok.all())
    if args.reuse:
        frame, curves = pd.read_csv(OUT / "runs.csv"), _read_curves()
    else:
        frame, curves = run(args.workers, args.add)
    frame = frame[frame.strategy.isin([*registered(), *candidates()])]
    ranked = build(frame, curves)
    table = markdown(ranked)
    (OUT / "table.md").write_text(table + "\n")
    write_readme(table)
    print(table)
