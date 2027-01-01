"""The live trading loop: fetch closed candles, decide, place the delta order.

One function, :func:`step`, does a single iteration and is what a
scheduler should call just after each candle closes. It is deliberately
stateless — the position lives in the exchange balance, not in memory —
so a restarted bot picks up exactly where it left off.

Spot only: targets are clamped to [0, 1] of equity, so the bot is long
or flat and can never be liquidated.

    from tradebot.bot import BotConfig, step
    from tradebot.exchanges.binance import BinanceSpot
    from tradebot.registry import get_strategy

    ex = BinanceSpot(api_key, api_secret, dry_run=True)   # start in dry run
    cfg = BotConfig(symbol="BTCUSDT", strategy="kelly_regime_v3")
    step(ex, cfg, get_strategy(cfg.strategy))
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

import pandas as pd

from tradebot.broker import MarketSpec
from tradebot.exchanges.base import Exchange
from tradebot.live import LiveAccount, compute_signal
from tradebot.strategy import Strategy


@dataclass
class BotConfig:
    symbol: str = "BTCUSDT"
    strategy: str = "kelly_regime_v3"
    minutes: int = 5
    #: extra bars fetched beyond the strategy's warmup, for indicator stability
    warmup_slack: int = 500
    #: fetch at least this much. A latched position can be older than the
    #: warmup: on the warmup alone kelly_regime_v4 held a different position
    #: from its backtest on 20% of sampled bars, and on two years on none
    #: (experiments/bot_readiness.py).
    history_days: int = 730
    #: first candle for strategies marked ``full_history``, as in the ranking.
    #: Binance lists BTCUSDT only from August 2017; Bitstamp has all of it.
    history_start: str = "2015-01-01"
    #: don't trade unless the position needs to move by this fraction of equity
    min_rebalance: float = 0.10
    #: refuse orders below the venue's minimum notional
    min_notional: float = 10.0
    verbose: bool = True


@dataclass
class StepResult:
    target: float  # desired fraction of equity in base asset, [0, 1]
    current: float  # current fraction
    equity: float
    price: float
    order: object | None = None
    reason: str = ""


def raw_desired_target(strategy: Strategy, candles) -> float | None:
    """The strategy's raw desired stance as of the latest closed candle,
    read directly from ``prepare()`` — bypassing ``on_bar``'s change gate.

    18 of this project's registered strategies (the whole ``kelly_regime``
    family among them) only call ``ctx.order_target`` when the current
    bar's precomputed target differs from the *immediately preceding* bar's
    (``abs(t - prev) > 1e-9``). That comparison is correct only when
    something asks the strategy on every closed bar. This loop does not
    make that guarantee — a scheduler invoked slower than the bar interval
    (or one that simply misses a run) skips the intermediate candles
    entirely, so a target change landing on one of them is silently lost:
    by the next invocation the edge gate is comparing two bars that both
    already reflect the new target, so it never fires, and the account is
    left holding a stance the strategy abandoned candles ago.

    R-78 diagnosed and fixed the identical defect in
    ``scripts/paper_trade.py`` (see ``level_resync_order`` there): the fix
    is level-triggered rather than edge-triggered — ask what the strategy
    wants *now*, independent of whether any particular candle was actually
    presented to ``on_bar``. Returns ``None`` for the ~5 strategies with no
    ``target`` column (they decide from ``ctx.position`` directly and have
    nothing to read ahead of time); those keep the pre-existing
    edge-triggered behaviour via ``compute_signal``'s orders.
    """
    prepared = strategy.prepare(candles.copy())
    if "target" not in prepared.columns:
        return None
    return float(prepared["target"].to_numpy()[-1])


def step(exchange: Exchange, config: BotConfig, strategy: Strategy) -> StepResult:
    """Run one decision cycle. Returns what was decided and why."""
    bars = max(strategy.warmup + config.warmup_slack,
               config.history_days * 24 * 60 // config.minutes)
    if strategy.full_history:
        age = pd.Timestamp.now(tz="UTC") - pd.Timestamp(config.history_start, tz="UTC")
        bars = max(bars, int(age / pd.Timedelta(minutes=config.minutes)))
    candles = exchange.fetch_history(config.symbol, bars=bars,
                                     minutes=config.minutes,
                                     progress=config.verbose)
    if len(candles) < strategy.warmup:
        return StepResult(0.0, 0.0, 0.0, 0.0, None,
                          f"insufficient history: {len(candles)}/{strategy.warmup} bars")

    price = float(candles["close"].iloc[-1])
    balance = exchange.fetch_balance(config.symbol)
    equity = balance.equity(price)
    if equity <= 0:
        return StepResult(0.0, 0.0, equity, price, None, "no equity")
    current = balance.base * price / equity

    # The strategy sees the same Context the backtester gives it. Spot means
    # 1x, long-only; the account view carries the real balances.
    account = LiveAccount(position=balance.base, equity_quote=equity,
                          market=MarketSpec.spot(fee_rate=exchange.taker_fee))
    orders = compute_signal(strategy, candles, account)

    # Level-triggered whenever possible (see raw_desired_target, R-78/B-39):
    # this is immune to a scheduler slower than the bar interval. Only the
    # ~5 strategies with no target column fall back to the edge-triggered
    # orders compute_signal() already returned.
    desired = raw_desired_target(strategy, candles)
    if desired is not None:
        target = min(1.0, max(0.0, desired))
    else:
        target = current
        for order in orders:
            if order.target is None:
                continue  # qty orders are venue-specific; targets are the live API
            # order_notional() already divides by leverage, which is 1.0 on spot
            target = min(1.0, max(0.0, float(order.target)))

    delta_frac = target - current
    delta_notional = delta_frac * equity
    closing = target == 0.0 and current > 0.0  # the backtest always closes in full
    if abs(delta_frac) < config.min_rebalance and not closing:
        return StepResult(target, current, equity, price, None,
                          f"inside deadband ({delta_frac:+.3f})")
    if abs(delta_notional) < config.min_notional:
        return StepResult(target, current, equity, price, None,
                          f"below min notional (${abs(delta_notional):.2f})")

    side = "buy" if delta_frac > 0 else "sell"
    if side == "buy":
        # Leave room for the fee and a 0.1% price move, or a venue rejects
        # the order for insufficient funds whenever the target is fully long.
        delta_notional = min(delta_notional, balance.quote * (1 - exchange.taker_fee - 0.001))
    qty = abs(delta_notional) / price
    if side == "sell":
        qty = balance.base if closing else min(qty, balance.base)
    result = exchange.place_market_order(config.symbol, side, qty)
    if config.verbose:
        tag = "DRY RUN" if getattr(result, "dry_run", False) else "LIVE"
        print(f"[{tag}] {side} {qty:.8f} @ ~{price:,.2f} "
              f"({current:.2f} -> {target:.2f} of equity)", file=sys.stderr)
    return StepResult(target, current, equity, price, result, "traded")
