# R-196 frozen design: twenty refinements of the best three

Operator request (2027-01-01): "take the best 3 strategies and create 20
strategies that refine them, taking the best known public state-of-art
algorithms, implement and backtest, insert into table". Written before any R-196
backtest. Only signal shapes (mean, turnover, number of changes, multiplier
range) on data before 2023 had been looked at. They changed three things: the
work function rule never traded because of its tie-break; the ratchet floor went
from 65% to 50% because it sat locked in cash; the evidence switch never
switched, so its bets and threshold were loosened.

## Which three

Places 1 and 2 of the ranking, the two `kelly_regime_v12_cppi_*` rules, have
daily spot returns correlated at 0.999: one strategy twice. So the parents are
places 1, 3 and 4. Place 3 is still close to place 1 (0.977, the same trend
vote sized differently); place 4 is the distinct one (0.85).

| parent | place | made of | refined here |
|---|---:|---|---|
| `kelly_regime_v12_cppi_hurst` | 1 | trend vote x CPPI cushion | the cushion, 7 ways |
| `r62_novel_vote_constant_exposure` | 3 | trend vote, full size | the vote, 6 ways |
| `r191_sticky_expert` | 4 | one of four rules, by past reward | the choice, 7 ways |

## The twenty

Mechanism and citation are in each docstring in
[`r196_strategies.py`](r196_strategies.py). One parameter each gets a low and a
high neighbour: **60 configurations**, nothing selected. Everything decides once
a day with a 10% no-trade band; the parents 1 and 3 check every five minutes.

Nearest earlier rounds: R-93 put a Grossman-Zhou drawdown scale on v4's
volatility target, here it is on the bare vote with an estimated bet; R-60 and
R-147 changed v4's vote and its weights under that same target; R-191 is the
sticky parent; R-188 `coin_betting` was intraday. Regime detectors (Kalman, HMM,
change points) and conditional volatility targeting are left out as already
tried (R-01 to R-03, R-82, R-83, L-02).

Named failure modes: every rule still reads one price series, so all collapse
onto the same slow trend; protection sells low and buys back high; richer
choice sets add turnover. The three parents were picked for their full-period
profit, holdout included, so the refinements inherit that hindsight.

## Evaluation

[`fair_protocol.py`](fair_protocol.py), and the cells of R-195: train 2017-2020,
validation 2021-2022, holdout from 2023; Binance spot 0.10%, Bitstamp spot
0.40%, 5x futures 0.05% with funding, ETH spot 0.10%.

**PROMOTED** only if every gate passes, otherwise **NEGATIVE**:

1. spot Sharpe more than 0.20 above `buy_and_hold` on validation **and** holdout;
2. the paired 30-day block-bootstrap interval of the holdout Sharpe difference
   against `buy_and_hold` is above zero, at 99.75% (95% shared by 20 tests);
3. ETH holdout Sharpe at least that of holding ETH;
4. the same at Bitstamp's 0.40%;
5. all three family members profitable on the holdout, Sharpe spread at most 0.20;
6. holdout spot Sharpe above its own parent's.

Power, stated in advance: R-195's 95% intervals were about +/-0.65 wide on this
holdout, so gate 2 needs a Sharpe gain near 1. No plausible refinement has that.
The useful reading is therefore the count that beats its parent on both
validation and holdout: chance alone gives about 5 of 20.

Either way the twenty are added to the README ranking, as the operator asked.
