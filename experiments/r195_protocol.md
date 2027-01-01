# R-195 frozen design: ten daily strategies

Operator request (2027-01-01): "experiment with 10 new, promising state-of-the-art
strategies, might be based on game theory or not, apply learning so far", then
check the evaluation logic and that every strategy could become a Binance or
Bitstamp bot. Written before any R-195 backtest. Only signal shapes (mean,
turnover) on 2015-2022 had been looked at; the context tree went from half- to
quarter-Kelly at that point because it sat at its cap on nearly every day.

## What the ledger's lessons decided

| lesson | consequence here |
|---|---|
| Deciding *how much* to hold works; predicting the next bar loses to fees | Every signal is an exposure in [0, 1] held for weeks |
| COST: each fast rule died on the 0.10% taker (R-188) | One decision a day, 10% no-trade band |
| R-62: the slow trend vote carries v4 | Four rules are gated by a slow trend; six replace it with something else |
| R-193, R-194: learned drift on one price series does not beat a mean | No neural network; the two learners are tabular and shrink hard |
| L-14 to L-16: never proxy missing data out of price | Candle volume is used as volume, never as signed order flow |
| R-33: holding less is not an edge | Judged on Sharpe difference, which leverage cannot move |

## The ten

Mechanism and citation are in each function's docstring in
[`r195_strategies.py`](r195_strategies.py). One parameter each gets a low and a
high neighbour, so 30 configurations. Nothing is selected.

| strategy | kind | closest earlier round, and the difference |
|---|---|---|
| `r195_bubble_exit_game` | game theory | none; R-141 (LPPLS) fitted a crash date, this times others' awareness |
| `r195_gains_overhang` | behavioural game | MVRV rounds used on-chain cost basis; this rebuilds it from candles |
| `r195_belief_switching` | game theory | R-188 `level_k`, which was intraday and died on fees |
| `r195_minimax_call` | game theory | L-11 `universal_kelly`; the regret target here is a call, not a fixed mix |
| `r195_context_tree` | statistics | L-18 trained on 5-minute signs; this averages over memory lengths daily |
| `r195_optimal_switching` | stochastic control | R-01/R-82 judged filters on detection lag; thresholds here price the cost |
| `r195_thompson_matching` | bandit | R-104 discounted v4's vote; this is standalone |
| `r195_trend_grid` | rebalancing | R-61 reversion had no uptrend floor of 50% |
| `r195_high_trailing_stop` | trend | R-117 used channel exits; this uses an ATR trail |
| `r195_pessimistic_q` | offline RL | none |

Named failure modes: most are long in bull markets, so they collapse onto a
slow trend filter and tie it; the overhang and grid rules trade too often at
40bp; the learners see three regimes and learn "be long".

## Evaluation

[`fair_protocol.py`](fair_protocol.py): warm from 2015, fresh $1,000 per cell, 1bp
slippage, funding charged on futures. Train 2017-2020, validation 2021-2022,
holdout from 2023. Cells: Binance spot 0.10%, Bitstamp spot 0.40%, 5x futures
0.05%, ETH spot 0.10%.

**PROMOTED** only if every gate passes, otherwise **NEGATIVE**:

1. spot Sharpe more than 0.20 above `buy_and_hold` on validation **and** holdout;
2. the paired 30-day block-bootstrap 95% interval of the holdout Sharpe
   difference is above zero;
3. ETH holdout Sharpe at least that of holding ETH;
4. the same at Bitstamp's 0.40%;
5. all three family members profitable on the holdout, Sharpe spread at most 0.20.

Either way the ten are added to the README ranking, as the operator asked.
