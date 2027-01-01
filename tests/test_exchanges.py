"""Live-path tests: pagination, the bot loop, and exchange-data parity.

The question these answer is the practical one: given only what a venue
will actually hand a bot — 1000 candles per request, paged backwards —
do the strategies produce the same decisions the backtest validated?
"""

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tradebot.bot import BotConfig, step
from tradebot.broker import MarketSpec
from tradebot.data import load_dataset
from tradebot.exchanges.base import Balance
from tradebot.exchanges.binance import BinanceSpot
from tradebot.exchanges.bitstamp import BitstampSpot
from tradebot.exchanges.replay import ReplayExchange
from tradebot.live import LiveAccount, compute_signal
from tradebot.registry import get_strategy
from tradebot.strategy import Context

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
# The top three by final balance — the ones anyone would actually deploy.
TOP3 = ["kelly_regime_v4", "kelly_regime_v3", "kelly_regime_v2"]


@pytest.fixture(scope="module")
def real():
    df, label = load_dataset(DATA_DIR, "spot")
    # fail rather than skip: silently dropping the exchange-parity checks
    # would leave a green suite that has verified nothing about the live path
    assert label != "SYNTHETIC", (
        "the committed real dataset is missing - the exchange-data parity "
        "checks would be silently skipped")
    return df


# ------------------------------------------------------------------ pagination

def test_fetch_history_pages_to_the_requested_depth(real):
    """A 100-day warmup needs ~29 pages of 1000 candles; stitching must be exact."""
    window = real.iloc[-40_000:]
    ex = ReplayExchange(window, max_candles_per_request=1000)
    got = ex.fetch_history("BTCUSD", bars=29_000)

    assert len(got) == 29_000
    assert got.index.is_monotonic_increasing
    assert not got.index.has_duplicates
    # stitched pages must equal the underlying series exactly
    expected = window.iloc[-29_000:]
    assert got.index.equals(expected.index)
    np.testing.assert_array_equal(got["close"].to_numpy(), expected["close"].to_numpy())


def test_fetch_history_stops_when_venue_runs_out(real):
    ex = ReplayExchange(real.iloc[-5_000:], max_candles_per_request=1000)
    got = ex.fetch_history("BTCUSD", bars=29_000)
    assert len(got) == 5_000  # all the venue has, no crash, no duplicates
    assert not got.index.has_duplicates


class _FormingCandleVenue(ReplayExchange):
    """A venue whose first page comes back short - exactly what
    ``BitstampSpot``/``BinanceSpot`` do in production: page one has no
    ``end_ms``, so it is fetched up to *now* and ``_drop_forming`` trims
    the still-open bar (and, observed live against Bitstamp, an extra row
    now and then - a duplicate tick right at the boundary). Every later
    page's ``end`` is already in the past and comes back full, same as
    the real adapters. ReplayExchange itself never drops a bar, so this
    is the only way to reproduce the real-venue shape offline.

    ``short_by`` controls how many rows page one loses, so the test below
    can check both the common case (1, the forming candle alone) and the
    jitter case (2, observed live) in one sweep.
    """

    def __init__(self, *args, short_by: int = 1, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.short_by = short_by

    def fetch_candles(self, symbol="BTCUSD", minutes=5, limit=1000, end_ms=None):
        chunk = super().fetch_candles(symbol, minutes=minutes, limit=limit, end_ms=end_ms)
        if end_ms is None and not chunk.empty:
            chunk = chunk.iloc[: max(0, len(chunk) - self.short_by)]
        return chunk


@pytest.mark.parametrize("short_by", [1, 2])
def test_fetch_history_pages_past_a_short_first_page(real, short_by):
    """Regression: a live venue's first page comes back short of
    ``max_candles_per_request`` (the forming candle, always dropped, plus
    occasional boundary jitter) even with plenty more history behind it.
    Reading that shortfall as "venue exhausted" truncated every real
    multi-page cold start to a single page - a bug only a real venue
    could expose, since the mock used everywhere else never drops a bar.
    Discovered running B-06's paper recorder against live Bitstamp
    (docs/LEDGER.md); pinned here so it cannot regress silently again.
    """
    ex = _FormingCandleVenue(real.iloc[-5_000:], max_candles_per_request=1000,
                             short_by=short_by)
    got = ex.fetch_history("BTCUSD", bars=3_500)
    assert len(got) == 3_500
    assert got.index.is_monotonic_increasing
    assert not got.index.has_duplicates


def test_page_limit_is_respected(real):
    ex = ReplayExchange(real.iloc[-5_000:], max_candles_per_request=1000)
    assert len(ex.fetch_candles("BTCUSD", limit=5_000)) == 1_000


# ------------------------------------------------- exchange data == backtest data

@pytest.mark.parametrize("name", TOP3)
def test_strategy_signal_matches_backtest_on_exchange_data(real, name):
    """The decision from paged exchange data must equal the backtest's.

    Builds the candle window the way a bot must (1000-bar pages) and
    compares the resulting target against the same strategy's target
    computed from the contiguous frame.
    """
    strategy = get_strategy(name)
    bars = strategy.warmup + 500
    window = real.iloc[-(bars + 10):]

    ex = ReplayExchange(window, max_candles_per_request=1000)
    paged = ex.fetch_history("BTCUSD", bars=bars)
    contiguous = window.iloc[-bars:]

    # the paged window IS the contiguous window - pagination must be lossless
    assert paged.index.equals(contiguous.index)

    account = LiveAccount(position=0.0, equity_quote=1_000.0, market=MarketSpec.spot())
    from_paged = compute_signal(get_strategy(name), paged, account)
    from_contig = compute_signal(get_strategy(name), contiguous, account)

    assert [(o.target, o.qty, o.side) for o in from_paged] == \
           [(o.target, o.qty, o.side) for o in from_contig]


@pytest.mark.parametrize("name", TOP3)
def test_exchange_decisions_match_the_backtest_bar_for_bar(real, name):
    """Walk the venue forward and compare EVERY decision, not just the last.

    One matching bar proves little: page boundaries fall at a different
    offset on each new candle, so a stitching bug shows up at some
    alignments and not others. This steps the replay clock bar by bar,
    fetches through the 1000-candle page limit each time as a bot must,
    and requires the target to equal the one the backtest engine computed
    from the contiguous frame at that same bar.
    """
    steps = 30
    strategy = get_strategy(name)
    bars = strategy.warmup + 500
    window = real.iloc[-(bars + steps):]
    market = MarketSpec.spot()

    # what the ranked backtest decides at each bar, from one batch prepare
    engine_strategy = get_strategy(name)
    prepared = engine_strategy.prepare(window.copy())
    account = LiveAccount(position=0.0, equity_quote=1_000.0, market=market)

    ex = ReplayExchange(window, max_candles_per_request=1000)
    live_strategy = get_strategy(name)

    compared = 0
    for i in range(len(window) - steps, len(window)):
        ctx = Context(prepared, i, account)
        engine_strategy.on_bar(ctx)
        expected = [(o.side, o.qty, o.target) for o in ctx.orders]

        ex.set_now(i)
        candles = ex.fetch_history("BTCUSD", bars=bars)
        assert candles.index[-1] == window.index[i], "venue served the wrong last bar"
        got = [(o.side, o.qty, o.target)
               for o in compute_signal(live_strategy, candles, account)]

        assert got == expected, (
            f"{name}: bar {window.index[i]} decided {got} from paged exchange "
            f"data but {expected} in the backtest")
        compared += 1

    assert compared == steps


def test_replay_never_serves_a_bar_past_the_clock(real):
    """The guard behind the test above: a venue that leaked future bars
    would make every parity check pass for the wrong reason."""
    window = real.iloc[-5_000:]
    ex = ReplayExchange(window, max_candles_per_request=1000)
    ex.set_now(3_000)
    candles = ex.fetch_history("BTCUSD", bars=2_000)
    assert candles.index[-1] == window.index[3_000]
    assert len(candles) == 2_000
    assert (candles.index <= window.index[3_000]).all()


@pytest.mark.parametrize("name", TOP3)
def test_warmup_requirement_is_documented_and_reachable(name):
    """A cold start must be feasible within a sane number of API calls."""
    strategy = get_strategy(name)
    bars = strategy.warmup + 500
    calls = -(-bars // 1000)  # ceil
    assert calls <= 40, f"{name} needs {calls} API calls to warm up"


# ------------------------------------------------------------------ signing
# These pin the Bitstamp v2 auth contract. It cannot be exercised against the
# venue from CI, and every mistake in it fails the same way - "invalid
# signature" - so the construction is asserted directly instead.

def test_bitstamp_signed_message_has_the_exact_v2_layout():
    ex = BitstampSpot(api_key="KEY", api_secret="SECRET")
    msg = ex._signed_message("/api/v2/balance/", "foo=bar", "NONCE", "123")
    assert msg == ("BITSTAMP KEYPOSTwww.bitstamp.net/api/v2/balance/"
                   "application/x-www-form-urlencodedNONCE123v2foo=bar")


def test_bitstamp_signature_is_lowercase_hex():
    """Bitstamp compares the digest verbatim; upper-casing it fails every call."""
    import hashlib
    import hmac as _hmac

    ex = BitstampSpot(api_key="KEY", api_secret="SECRET")
    msg = ex._signed_message("/api/v2/balance/", "foo=bar", "NONCE", "123")
    expected = _hmac.new(b"SECRET", msg.encode(), hashlib.sha256).hexdigest()
    assert expected == expected.lower()

    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.headers)
        captured["body"] = req.data.decode()

        class R:
            def read(self):
                return b'{"btc_available": "0.5", "usd_available": "100.0"}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()

    import tradebot.exchanges.bitstamp as bs

    original = bs.urllib.request.urlopen
    bs.urllib.request.urlopen = fake_urlopen
    try:
        bal = ex.fetch_balance("btcusd")
    finally:
        bs.urllib.request.urlopen = original

    sig = captured["headers"]["X-auth-signature"]
    assert sig == sig.lower() and len(sig) == 64
    assert bal.base == 0.5 and bal.quote == 100.0


def test_bitstamp_never_sends_an_empty_post_body():
    """An empty body is rejected with API0020, so /balance/ must still send one."""
    ex = BitstampSpot(api_key="KEY", api_secret="SECRET")
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["body"] = req.data.decode()

        class R:
            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()

    import tradebot.exchanges.bitstamp as bs

    original = bs.urllib.request.urlopen
    bs.urllib.request.urlopen = fake_urlopen
    try:
        ex.fetch_balance("btcusd")
    finally:
        bs.urllib.request.urlopen = original
    assert captured["body"], "empty POST body triggers Bitstamp API0020"


def test_bitstamp_surfaces_an_error_body_instead_of_returning_it():
    """Bitstamp reports failures inside a 200 response.

    Unread, a rejected order returns as a successful OrderResult with an
    empty id and the bot believes it holds a position it does not.
    """
    from tradebot.exchanges.bitstamp import _raise_for_error

    with pytest.raises(RuntimeError, match="Minimum order size"):
        _raise_for_error({"status": "error",
                          "reason": {"__all__": ["Minimum order size is 10.0 USD."]}},
                         "/api/v2/buy/market/btcusd/")
    with pytest.raises(RuntimeError, match="API0004"):
        _raise_for_error({"status": "error", "reason": "Invalid nonce",
                          "code": "API0004"}, "/api/v2/balance/")
    assert _raise_for_error({"btc_available": "1"}, "/x") == {"btc_available": "1"}


def test_signed_calls_refuse_to_run_without_credentials():
    with pytest.raises(RuntimeError, match="needs credentials"):
        BitstampSpot().fetch_balance("btcusd")


# ------------------------------------------------------------------- bot loop

def test_bot_step_buys_then_holds_then_sells(real):
    """Drive the loop end to end and check it moves the wallet sensibly."""
    strategy = get_strategy("kelly_regime_v3")
    bars = strategy.warmup + 600
    window = real.iloc[-(bars + 2_000):]
    ex = ReplayExchange(window, max_candles_per_request=1000, quote=10_000.0)

    cfg = BotConfig(symbol="BTCUSD", strategy="kelly_regime_v3", verbose=False)
    result = step(ex, cfg, strategy)

    assert 0.0 <= result.target <= 1.0  # spot: long or flat, never short
    assert result.equity > 0
    if result.order is not None:
        bal = ex.fetch_balance("BTCUSD")
        assert bal.base > 0 and bal.quote >= 0
        # position moved toward the target
        assert abs(bal.base * result.price / bal.equity(result.price)
                   - result.target) < 0.05


def test_bot_step_refuses_without_enough_history(real):
    ex = ReplayExchange(real.iloc[-500:], max_candles_per_request=1000)
    strategy = get_strategy("kelly_regime_v3")
    res = step(ex, BotConfig(strategy="kelly_regime_v3", verbose=False), strategy)
    assert res.order is None
    assert "insufficient history" in res.reason


def test_bot_step_respects_deadband(real):
    """Already at target => no order, no fees."""
    strategy = get_strategy("kelly_regime_v3")
    bars = strategy.warmup + 600
    window = real.iloc[-(bars + 2_000):]
    ex = ReplayExchange(window, max_candles_per_request=1000, quote=10_000.0)
    cfg = BotConfig(symbol="BTCUSD", strategy="kelly_regime_v3", verbose=False)

    step(ex, cfg, strategy)          # first call may trade
    before = len(ex.orders)
    second = step(ex, cfg, strategy)  # immediately again: nothing should change
    assert len(ex.orders) == before
    assert second.order is None


# ------------------------------------------------------- adapter shape/safety

def test_adapters_default_to_dry_run():
    """Nobody should be able to trade real money by forgetting a flag."""
    assert BinanceSpot().dry_run is True
    assert BitstampSpot().dry_run is True


def test_binance_symbol_split():
    assert BinanceSpot._split_symbol("BTCUSDT") == ("BTC", "USDT")
    assert BinanceSpot._split_symbol("ETHUSD") == ("ETH", "USD")
    with pytest.raises(ValueError):
        BinanceSpot._split_symbol("NOTAPAIR")


def test_adapters_reject_bad_orders():
    for ex in (BinanceSpot(), BitstampSpot()):
        with pytest.raises(ValueError):
            ex.place_market_order("BTCUSD", "sideways", 1.0)
        with pytest.raises(ValueError):
            ex.place_market_order("BTCUSD", "buy", 0.0)


def test_drop_forming_candle_removes_the_open_bar():
    """The forming candle is the future; it must never reach a strategy."""
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    idx = pd.date_range(end=now, periods=5, freq="5min", tz="UTC")
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                       "volume": 1.0}, index=idx)
    for adapter in (BinanceSpot, BitstampSpot):
        trimmed = adapter._drop_forming(df, 5)
        assert len(trimmed) == 4
        assert trimmed.index[-1] < now


def test_balance_equity():
    assert Balance(base=2.0, quote=100.0).equity(50.0) == 200.0


def test_binance_quantity_is_rounded_down_to_the_lot_size(monkeypatch):
    """Binance answers -1013 LOT_SIZE to a BTCUSDT quantity finer than 0.00001."""
    ex = BinanceSpot(api_key="KEY", api_secret="SECRET", dry_run=False)
    sent = {}
    monkeypatch.setattr(ex, "_get", lambda path, params=None, signed=False: (
        {"price": "50000"} if "ticker" in path else
        {"symbols": [{"filters": [{"filterType": "LOT_SIZE", "stepSize": "0.00001000"}]}]}))
    monkeypatch.setattr(ex, "_post", lambda path, params: sent.update(params) or {"orderId": 1})
    assert ex.place_market_order("BTCUSDT", "buy", 0.123456789).qty == 0.12345
    assert sent["quantity"].rstrip("0") == "0.12345"
    with pytest.raises(ValueError, match="lot size"):
        ex.place_market_order("BTCUSDT", "buy", 0.000001)
