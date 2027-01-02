# R-197 frozen design: three portfolios of five strategies, split by perceived risk

Operator request (2027-01-02): "create 3 new strategies that will manage a
portfolio of 5 very different strategies (good ones) underneath and just
allocate their budget based on perceived risk". Written before any R-197
portfolio was backtested.

## The five

All three portfolios hold the same five, so only the allocation differs. The
rule was coded ([`r197_select.py`](r197_select.py)) before the returns it reads
were rebuilt, and it reads nothing after 2022:

- **good:** before 2023, a higher spot Sharpe than `buy_and_hold`, and money
  made in both 2017-2020 and 2021-2022;
- **usable:** decides from candles alone, without an account of its own. Checked
  by replaying its target column, which must correlate at 0.98 or more with its
  backtest;
- **very different:** of all sets of five, the one whose most similar pair is
  least correlated.

Of 147 ranked strategies 67 are good and 64 of those usable. The five, with
their spot results before 2023 (selection.csv has all 67):

| sleeve | idea | Sharpe | $1 in 2017-2020 | $1 in 2021-2022 |
|---|---|---:|---:|---:|
| `eprocess_regime` | holds while a running statistical test favours the trend | 1.71 | 7.46 | 1.05 |
| `kelly_regime` | 50/100-day trend vote, sized by volatility | 1.48 | 16.46 | 1.05 |
| `r195_bubble_exit_game` | rides a bubble, sells before the crowd | 1.31 | 11.48 | 1.04 |
| `r195_high_trailing_stop` | one-year highs with a trailing stop | 1.23 | 10.45 | 1.08 |
| `r196_evidence_switch` | cash, hold, trend or reversion, whichever has the evidence | 1.02 | 15.88 | 1.02 |

Their daily returns correlate between 0.57 and 0.80. That is as different as
five good strategies on this one coin get, and it is not very different.

**The list changed once, before any portfolio was backtested.** The first run took
`kelly_regime_ev_fast` and `r177_conservative_signed_vote`. Replaying the first
gave 0.81: it compares its target with its live position, so it is not usable and
the candle check had missed it. The replay test was added and the rule rerun.

**Hindsight that remains.** The candidates were designed over 196 rounds that
had read the holdout thousands of times, so the pool itself is not innocent. And
the training and validation years chose the five, so only the holdout judges
them, and the allocators are judged against an equal split of the same five.

## The three

Mechanism and citation are in each docstring in
[`r197_strategies.py`](r197_strategies.py). One parameter each gets a low and a
high neighbour: **9 configurations** plus the control `r197_equal_split` (a fifth
each), nothing selected.

| portfolio | what it takes for risk | money it does not hand out |
|---|---|---|
| balanced risk | swings, and which sleeves swing together | none |
| bad day budget | average loss on the worst 5% of days | none |
| loss limit | how near a sleeve is to a 50% loss from its one-year high | stays in cash |

Budgets change once a day. Sleeves trade on their own clock, and the account
holds the net of the five behind the usual 10% no-trade band.

Nearest earlier round: R-126 put equal risk contribution and a CVaR budget on the
members of `champions_council`, one of them always in cash. Its inverse-volatility
rule gave that member nearly half the money, because cash looks riskless. Here
risk is measured on days a sleeve was in the market and pulled halfway to the
average of the five. The pull was added before the freeze on the shape of the
budgets alone: without it `eprocess_regime`, which often holds next to nothing,
was given up to 96%. No portfolio return had been computed. Both R-126 rules passed on
BTC and inverted on ETH.

Named failure modes: all sleeves are long or flat on one coin, so there is
little to diversify; equal split is hard to beat with estimated weights
(DeMiguel, Garlappi & Uppal 2009); cutting after losses sells low.

## Evaluation

[`fair_protocol.py`](fair_protocol.py), and the cells of R-195: train 2017-2020,
validation 2021-2022, holdout from 2023; Binance spot 0.10%, Bitstamp spot
0.40%, 5x futures 0.05% with funding, ETH spot 0.10%.

**PROMOTED** only if every gate passes, otherwise **NEGATIVE**:

1. spot Sharpe more than 0.20 above `buy_and_hold` on validation **and** holdout;
2. the paired 30-day block-bootstrap interval of the holdout Sharpe difference
   against `buy_and_hold` is above zero, at 98.3% (95% shared by 3 tests);
3. ETH holdout Sharpe at least that of holding ETH;
4. the same at Bitstamp's 0.40%;
5. all three family members profitable on the holdout, Sharpe spread at most 0.20;
6. spot Sharpe above the equal split on validation **and** holdout.

Power, stated in advance: gate 2 needs a Sharpe gain of 0.6 or more, which is
unlikely. The useful reading is gate 6 and the drawdowns.

Either way the three are added to the README ranking, as the operator has asked
of every new strategy.
