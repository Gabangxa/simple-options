"""Option chains and daily and hourly price history: live from Bybit's public API, or synthetic demo data.

Both sources return the same ``Chain`` and ``PriceHistory`` shapes so the app
does not care which one it is talking to. Demo data is priced with the core itself, using a
volatility smile and term structure that look like a crypto market; it is
for learning the tool and for working offline, not for trading.
"""

from __future__ import annotations

import json
import math
import random
import statistics
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone

from .black76 import DAYS_PER_YEAR, OptionType, greeks
from .fetch import get_body
from .symbols import from_millis, parse_symbol, year_fraction

BYBIT_URL = "https://api.bybit.com"
CACHE_SECONDS = 15.0
# A completed candle never changes, and a new one appears only once an hour
# (hourly) or once a day (daily), so history can be cached far longer than
# option prices.
HISTORY_CACHE_SECONDS = 300.0
# Bybit's "params error". The only kline parameter that varies is the symbol.
BYBIT_PARAMS_ERROR = 10001
# Days of perpetual funding, positioning and open interest read for the market read.
CROWD_DAYS = 7
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000


@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float
    mark: float
    mark_iv: float           # decimal
    bid_iv: float
    ask_iv: float
    delta: float
    gamma: float
    vega: float
    theta: float
    open_interest: float
    model_price: float       # the core's price at Bybit's mark IV
    tick: float

    @property
    def spread_iv_points(self) -> float | None:
        if self.bid_iv > 0 and self.ask_iv > 0:
            return (self.ask_iv - self.bid_iv) * 100
        return None


@dataclass
class StrikeRow:
    strike: float
    call: Quote | None = None
    put: Quote | None = None


@dataclass
class Expiry:
    code: str
    expiry: datetime
    days: float
    forward: float
    rows: list[StrikeRow] = field(default_factory=list)


@dataclass
class Chain:
    coin: str
    source: str              # "live" or "demo"
    as_of: datetime
    expiries: list[Expiry]

    def find(self, symbol: str) -> tuple[Expiry, Quote]:
        for exp in self.expiries:
            for row in exp.rows:
                for q in (row.call, row.put):
                    if q is not None and q.symbol == symbol:
                        return exp, q
        raise KeyError(symbol)

    def to_dict(self) -> dict:
        def quote(q: Quote | None):
            if q is None:
                return None
            d = asdict(q)
            d["spread_iv_points"] = q.spread_iv_points
            return d

        return {
            "coin": self.coin,
            "source": self.source,
            "as_of": self.as_of.isoformat(),
            "expiries": [
                {
                    "code": e.code,
                    "expiry": e.expiry.isoformat(),
                    "days": e.days,
                    "forward": e.forward,
                    "rows": [
                        {"strike": r.strike, "call": quote(r.call), "put": quote(r.put)}
                        for r in e.rows
                    ],
                }
                for e in self.expiries
            ],
        }


@dataclass(frozen=True)
class DailyClose:
    date: date               # the UTC day the candle covers
    close: float


@dataclass(frozen=True)
class HourlyClose:
    hour: datetime           # the UTC hour the candle covers, by its start; the close is struck an hour later
    close: float


@dataclass
class PriceHistory:
    coin: str
    symbol: str              # the USDT perpetual the closes come from
    source: str              # "live" or "demo"
    as_of: datetime
    # completed candles only, oldest first: daily from history(), hourly from hourly_history()
    closes: list[DailyClose] | list[HourlyClose]


@dataclass(frozen=True)
class Reading:
    at: datetime
    value: float


@dataclass
class PerpCrowd:
    """What traders of the coin's USDT perpetual are doing: context for a view, not a forecast."""
    coin: str
    symbol: str
    source: str              # "live" or "demo"
    funding: list[Reading]         # each settled funding rate, a decimal per funding interval, oldest first
    long_share: list[Reading]      # daily: the share of accounts holding the perpetual that are net long
    open_interest: list[Reading]   # daily: the perpetual's open contracts, in coins


@dataclass(frozen=True)
class PerpTicker:
    """The coin's USDT perpetual now and over the last 24 hours: context for the market read."""
    coin: str
    symbol: str
    source: str              # "live" or "demo"
    as_of: datetime
    last: float
    prev_24h: float          # the price 24 hours ago
    high_24h: float
    low_24h: float


def perpetual_symbol(coin: str) -> str:
    return f"{coin}USDT"


def _check_history_count(count: int, unit: str) -> None:
    # Bybit returns at most 1000 candles, and one of them is still forming.
    if not 1 <= count <= 999:
        raise ValueError(f"{unit} must be between 1 and 999")


def _f(row: dict, key: str) -> float:
    try:
        return float(row.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def build_chain(coin: str, source: str, tickers: list[dict], ticks: dict[str, float], now: datetime) -> Chain:
    """Group raw Bybit-shaped ticker rows into expiries and strikes."""
    by_expiry: dict[datetime, dict] = {}
    for t in tickers:
        try:
            s = parse_symbol(t["symbol"])
        except (KeyError, ValueError):
            continue
        if s.expiry <= now:
            continue
        bucket = by_expiry.setdefault(s.expiry, {"code": s.expiry_code, "forwards": [], "rows": {}})
        fwd = _f(t, "underlyingPrice")
        if fwd > 0:
            bucket["forwards"].append(fwd)
        iv = _f(t, "markIv")
        if iv > 5:           # guard against percent units
            iv /= 100
        years = year_fraction(s.expiry, now)
        model = greeks(fwd, s.strike, years, iv, s.option_type).price if fwd > 0 and iv > 0 else 0.0
        q = Quote(
            symbol=t["symbol"], bid=_f(t, "bid1Price"), ask=_f(t, "ask1Price"), mark=_f(t, "markPrice"),
            mark_iv=iv, bid_iv=_f(t, "bid1Iv"), ask_iv=_f(t, "ask1Iv"),
            delta=_f(t, "delta"), gamma=_f(t, "gamma"), vega=_f(t, "vega"), theta=_f(t, "theta"),
            open_interest=_f(t, "openInterest"), model_price=model, tick=ticks.get(t["symbol"], 0.0),
        )
        row = bucket["rows"].setdefault(s.strike, StrikeRow(s.strike))
        if s.option_type is OptionType.CALL:
            row.call = q
        else:
            row.put = q

    expiries = []
    for exp_dt in sorted(by_expiry):
        b = by_expiry[exp_dt]
        if not b["forwards"]:
            continue
        expiries.append(Expiry(
            code=b["code"], expiry=exp_dt,
            days=(exp_dt - now).total_seconds() / 86400.0,
            forward=statistics.median(b["forwards"]),
            rows=[b["rows"][k] for k in sorted(b["rows"])],
        ))
    return Chain(coin=coin, source=source, as_of=now, expiries=expiries)


def _completed_klines(body: dict, interval_ms: int) -> list[tuple[int, float]]:
    """(start in ms, close) of the completed candles in a Bybit ``/v5/market/kline`` body, oldest first.

    Bybit lists candles newest first, and the newest is the one still in
    progress: its "close" is only the latest price, so it is dropped. A candle
    counts as completed once its interval has ended by Bybit's own clock.
    """
    try:
        server_ms = int(body["time"])
        candles = sorted((int(row[0]), float(row[4])) for row in body["result"]["list"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Bybit kline data was not in the expected shape ({exc!r})") from exc
    completed = []
    for start_ms, close in candles:
        if start_ms + interval_ms > server_ms:
            continue
        if not math.isfinite(close) or close <= 0:
            raise RuntimeError(f"Bybit kline close of {close} is not a price")
        completed.append((start_ms, close))
    return completed


def parse_readings(body: dict, value_key: str, time_key: str) -> list[Reading]:
    """The rows of a Bybit list body as readings of ``value_key`` at ``time_key``, oldest first."""
    try:
        readings = [Reading(from_millis(row[time_key]), float(row[value_key])) for row in body["result"]["list"]]
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Bybit {value_key} data was not in the expected shape ({exc!r})") from exc
    if any(not math.isfinite(r.value) for r in readings):
        raise RuntimeError(f"Bybit sent a {value_key} that is not a number")
    return sorted(readings, key=lambda r: r.at)


def parse_ticker(body: dict, coin: str, source: str) -> PerpTicker:
    """The perpetual's row of a Bybit linear tickers body. KeyError if Bybit lists no such perpetual."""
    rows = (body.get("result") or {}).get("list")
    symbol = perpetual_symbol(coin)
    if isinstance(rows, list) and not any(isinstance(r, dict) and r.get("symbol") == symbol for r in rows):
        raise KeyError(f"No USDT perpetual for {coin}")
    try:
        row = next(r for r in rows if r.get("symbol") == symbol)
        values = [float(row[k]) for k in ("lastPrice", "prevPrice24h", "highPrice24h", "lowPrice24h")]
        as_of = from_millis(body["time"])
    except (KeyError, TypeError, ValueError, StopIteration) as exc:
        raise RuntimeError(f"Bybit's ticker for {perpetual_symbol(coin)} was not in the expected shape ({exc!r})") from exc
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise RuntimeError(f"Bybit sent a {perpetual_symbol(coin)} price that is not a positive number")
    return PerpTicker(coin, perpetual_symbol(coin), source, as_of, *values)


def parse_daily_klines(body: dict) -> list[DailyClose]:
    """Completed daily candles from a Bybit ``/v5/market/kline`` body, oldest first."""
    return [DailyClose(from_millis(start_ms).date(), close) for start_ms, close in _completed_klines(body, _DAY_MS)]


def parse_hourly_klines(body: dict) -> list[HourlyClose]:
    """Completed hourly candles from a Bybit ``/v5/market/kline`` body, oldest first, every hour present.

    A replay steps from each close to the next as one hour's move, so a hole
    in the data would quietly turn several hours into one. That is refused
    rather than stitched over.
    """
    candles = _completed_klines(body, _HOUR_MS)
    for (a, _), (b, _) in zip(candles, candles[1:]):
        if b - a != _HOUR_MS:
            when = from_millis(a + _HOUR_MS if b > a else b)
            what = "missing" if b > a else "listed twice"
            raise RuntimeError(
                f"Bybit's hourly prices have the {when:%d %b %H:%M} UTC hour {what}, "
                "so the past moves cannot be replayed hour by hour."
            )
    return [HourlyClose(from_millis(start_ms), close) for start_ms, close in candles]


# ---------------------------------------------------------------------------
# Live source


# instruments-info pages of 1000 options: far more pages than any coin needs
MAX_PAGES = 20


def _has_options(row: dict) -> bool:
    """Whether a row of Bybit's option coin list names a coin with options listed; False for one sent incomplete."""
    try:
        return bool(row["baseCoin"]) and int(row.get("hasSymbol", 0)) == 1
    except (KeyError, TypeError, ValueError):
        return False


class BybitError(RuntimeError):
    """Bybit answered, but with an error code instead of data."""

    def __init__(self, path: str, code: object, message: object):
        super().__init__(f"Bybit {path} returned {code}: {message}")
        self.code = code


class BybitSource:
    name = "live"

    def __init__(self, base_url: str = BYBIT_URL, cache_seconds: float = CACHE_SECONDS):
        self.base_url = base_url
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _get(self, path: str, params: dict) -> dict:
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        raw = get_body(lambda: urllib.request.Request(url, headers={"User-Agent": "simple-options/0.2"}))
        try:
            body = json.loads(raw)
        except ValueError as exc:   # e.g. an HTML error page from a proxy in front of Bybit
            raise RuntimeError(f"Bybit {path} did not answer with JSON") from exc
        # valid JSON can still be a list or null, which has no retCode to read
        if not isinstance(body, dict):
            raise RuntimeError(f"Bybit {path} did not answer with a JSON object")
        if body.get("retCode") != 0:
            raise BybitError(path, body.get("retCode"), body.get("retMsg"))
        return body

    def _cached(self, key: str, loader, ttl: float | None = None):
        ttl = self.cache_seconds if ttl is None else ttl
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        value = loader()
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def coins(self) -> list[str]:
        def load():
            body = self._get("/v5/market/option-base-coins", {"underlyingType": 0})
            return [c["baseCoin"] for c in body["result"]["list"] if _has_options(c)]
        return self._cached("coins", load)

    def chain(self, coin: str) -> Chain:
        def load():
            tickers = self._get("/v5/market/tickers", {"category": "option", "baseCoin": coin})
            ticks: dict[str, float] = {}
            cursor, followed = "", set()
            for _ in range(MAX_PAGES):
                params = {"category": "option", "baseCoin": coin, "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                page = self._get("/v5/market/instruments-info", params)
                rows = page["result"]["list"]
                for i in rows:
                    tick = i.get("priceFilter", {}).get("tickSize")
                    if tick:
                        ticks[i["symbol"]] = float(tick)
                cursor = page["result"].get("nextPageCursor", "")
                # the end of the list, or a cursor already followed, which would otherwise loop forever
                if not cursor or not rows or cursor in followed:
                    break
                followed.add(cursor)
            now = datetime.fromtimestamp(int(tickers["time"]) / 1000, tz=timezone.utc)
            return build_chain(coin, "live", tickers["result"]["list"], ticks, now)
        return self._cached(f"chain:{coin}", load)

    def _perpetual(self, coin: str, path: str, params: dict) -> dict:
        try:
            return self._get(path, {"category": "linear", "symbol": perpetual_symbol(coin), **params})
        except BybitError as exc:
            if exc.code == BYBIT_PARAMS_ERROR:
                raise KeyError(f"No USDT perpetual for {coin}") from exc
            raise

    def _klines(self, coin: str, interval: str, count: int) -> dict:
        # One extra candle, because the newest one is still forming and is dropped.
        return self._perpetual(coin, "/v5/market/kline", {"interval": interval, "limit": count + 1})

    def crowd(self, coin: str) -> PerpCrowd:
        """Funding, the long/short account ratio and open interest of the coin's USDT perpetual, over a week."""
        def load():
            # Funding settles every 1 to 8 hours depending on the coin, so 200 covers a week of any.
            funding = self._perpetual(coin, "/v5/market/funding/history", {"limit": 200})
            daily = {"limit": CROWD_DAYS + 1}
            ratio = self._perpetual(coin, "/v5/market/account-ratio", {"period": "1d", **daily})
            interest = self._perpetual(coin, "/v5/market/open-interest", {"intervalTime": "1d", **daily})
            return PerpCrowd(
                coin=coin, symbol=perpetual_symbol(coin), source="live",
                funding=parse_readings(funding, "fundingRate", "fundingRateTimestamp"),
                long_share=parse_readings(ratio, "buyRatio", "timestamp"),
                open_interest=parse_readings(interest, "openInterest", "timestamp"),
            )
        # Funding settles at most hourly and the other two are daily, so the candles' lifetime fits.
        return self._cached(f"crowd:{coin}", load, ttl=HISTORY_CACHE_SECONDS)

    def ticker(self, coin: str) -> PerpTicker:
        """The coin's USDT perpetual: its last price, and its price, high and low over 24 hours."""
        return self._cached(f"ticker:{coin}", lambda: parse_ticker(self._perpetual(coin, "/v5/market/tickers", {}),
                                                                    coin, "live"))

    def history(self, coin: str, days: int = 31) -> PriceHistory:
        """The last ``days`` completed daily closes of the coin's USDT perpetual, oldest first.

        The default of 31 closes gives a month of 30 daily moves.
        """
        _check_history_count(days, "days")

        def load():
            body = self._klines(coin, "D", days)
            # Parse first: it turns a malformed body into a Bybit error, not a missing key.
            closes = parse_daily_klines(body)
            return PriceHistory(
                coin=coin, symbol=perpetual_symbol(coin), source="live", as_of=from_millis(body["time"]),
                closes=closes[-days:],
            )
        return self._cached(f"history:{coin}:{days}", load, ttl=HISTORY_CACHE_SECONDS)

    def hourly_history(self, coin: str, hours: int) -> PriceHistory:
        """The last ``hours`` completed hourly closes of the coin's USDT perpetual, oldest first.

        The newest is the hour that ended most recently by Bybit's clock. Fewer
        come back when the perpetual has not traded that long.
        """
        _check_history_count(hours, "hours")

        def load():
            body = self._klines(coin, "60", hours)
            closes = parse_hourly_klines(body)
            return PriceHistory(
                coin=coin, symbol=perpetual_symbol(coin), source="live", as_of=from_millis(body["time"]),
                closes=closes[-hours:],
            )
        return self._cached(f"hourly:{coin}:{hours}", load, ttl=HISTORY_CACHE_SECONDS)


# ---------------------------------------------------------------------------
# Demo source


_DEMO_MARKETS = {
    # coin: (forward, base ATM vol, skew per unit log-moneyness, smile curvature)
    "BTC": (108_250.0, 0.46, 0.10, 0.9),
    "ETH": (3_915.0, 0.62, 0.12, 0.9),
    "SOL": (191.4, 0.78, 0.15, 1.0),
    "XRP": (2.43, 0.82, 0.18, 1.1),
}
# Implied volatility usually trades a little above what the market then
# realizes, so the demo price path moves somewhat less than its options imply.
_DEMO_REALIZED_TO_IMPLIED = 0.9


def _nice_step(x: float) -> float:
    exp = math.floor(math.log10(x))
    for m in (1, 2, 2.5, 5, 10):
        if m * 10 ** exp >= x:
            return m * 10 ** exp
    return 10 ** (exp + 1)


def _demo_expiries(now: datetime) -> list[datetime]:
    base = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if base <= now:
        base += timedelta(days=1)
    out = {base, base + timedelta(days=1), base + timedelta(days=2)}
    friday = base + timedelta(days=(4 - base.weekday()) % 7)
    out.update(friday + timedelta(weeks=w) for w in range(4))
    for m in range(1, 4):
        year, month = now.year + (now.month + m - 1) // 12, (now.month + m - 1) % 12 + 1
        first_next = datetime(year + (month == 12), month % 12 + 1, 1, 8, tzinfo=timezone.utc)
        last_day = first_next - timedelta(days=1)
        out.add(last_day - timedelta(days=(last_day.weekday() - 4) % 7))
    return sorted(e for e in out if e > now)


def _demo_walk(coin: str, count: int, periods_per_year: float, seed: str) -> list[float]:
    """``count`` synthetic closes of ``coin``, newest first, one period apart.

    Seeded, so every request sees the same path. It is walked backwards from
    the demo spot so the newest close sits where the chain trades.
    """
    if coin not in _DEMO_MARKETS:
        raise KeyError(f"No demo market for {coin}")
    spot, atm, _, _ = _DEMO_MARKETS[coin]
    rng = random.Random(seed)
    sd = _DEMO_REALIZED_TO_IMPLIED * atm / math.sqrt(periods_per_year)
    newest_first = [spot]
    for _ in range(count - 1):
        newest_first.append(newest_first[-1] * math.exp(-rng.gauss(0.0, sd)))
    return newest_first


# The most open contracts at one demo strike, in USDT; Deribit's demo holds ten times as many.
DEMO_OPEN_INTEREST_USD = 2e7


def demo_open_interest(
    seed: str, strike: float, forward: float, years: float, step: float, kind: OptionType, scale: float,
) -> float:
    """Open contracts at one strike, in coins, shaped like a real book.

    Most sit near the price and on round strikes, and most are out of the
    money: calls above the price, puts below. Seeded, so each refresh agrees.
    """
    rng = random.Random(f"{seed}-{strike}-{kind.value}")
    lm = math.log(strike / forward) / max(math.sqrt(years), 0.1)
    out_of_the_money = lm > 0 if kind is OptionType.CALL else lm < 0
    weight = math.exp(-0.5 * (lm / 0.35) ** 2) * (1.0 if out_of_the_money else 0.35)
    if round(strike / step) % 4 == 0:
        weight *= 2.5
    return round(scale * weight * rng.uniform(0.5, 1.5), 4)


class DemoSource:
    name = "demo"
    # The one clock the demo market follows. The tests hold it still, so that two requests in
    # one test see the same market; otherwise a price can step a tick between them.
    clock = staticmethod(time.time)

    def _now(self) -> datetime:
        return datetime.fromtimestamp(int(self.clock()), tz=timezone.utc)

    def crowd(self, coin: str) -> PerpCrowd:
        """A synthetic week of funding, the long/short account ratio and open interest."""
        if coin not in _DEMO_MARKETS:
            raise KeyError(f"No demo market for {coin}")
        spot = _DEMO_MARKETS[coin][0]
        rng = random.Random(f"{coin}-crowd")
        now = self._now()
        settled = now.replace(hour=now.hour - now.hour % 8, minute=0, second=0)
        today = now.replace(hour=0, minute=0, second=0)
        funding = [Reading(settled - timedelta(hours=8 * n), rng.gauss(0.0001, 0.00006)) for n in range(CROWD_DAYS * 3)]
        days = [today - timedelta(days=n) for n in range(CROWD_DAYS + 1)]
        long_share = [Reading(d, min(max(rng.gauss(0.62, 0.04), 0.3), 0.85)) for d in days]
        contracts, interest = 3e9 / spot, []
        for d in days:
            interest.append(Reading(d, round(contracts, 3)))
            contracts *= math.exp(-rng.gauss(0.0, 0.03))
        return PerpCrowd(
            coin=coin, symbol=perpetual_symbol(coin), source="demo",
            funding=funding[::-1], long_share=long_share[::-1], open_interest=interest[::-1],
        )

    def coins(self) -> list[str]:
        return list(_DEMO_MARKETS)

    def chain(self, coin: str) -> Chain:
        if coin not in _DEMO_MARKETS:
            raise KeyError(f"No demo market for {coin}")
        spot, atm, skew, curve = _DEMO_MARKETS[coin]
        now = self._now()
        # a slow, gentle drift so the screen is not frozen
        spot *= 1 + 0.004 * math.sin(now.timestamp() / 300.0)
        rows: list[dict] = []
        for exp in _demo_expiries(now):
            years = year_fraction(exp, now)
            days = years * 365
            forward = spot * math.exp(0.06 * years)       # crypto basis is usually positive
            term_vol = atm * (1 + 0.12 / math.sqrt(max(days, 0.5)))
            width = min(0.6, 0.06 + 2.2 * term_vol * math.sqrt(years))
            step = _nice_step(forward * (0.01 if days < 3 else 0.025))
            first = math.floor(forward * (1 - width) / step)
            last = math.ceil(forward * (1 + width) / step)
            for n in range(max(first, 1), last + 1):
                k = round(n * step, 10)
                if k > 0:
                    lm = math.log(k / forward) / max(math.sqrt(years), 0.05)
                    iv = max(term_vol + skew * lm * 0.1 + curve * 0.01 * lm * lm, 0.15)
                    for kind in (OptionType.CALL, OptionType.PUT):
                        g = greeks(forward, k, years, iv, kind)
                        half = max(g.price * 0.01, forward * 0.0001)
                        tick = _nice_step(forward * 0.00005)
                        bid = max(round((g.price - half) / tick) * tick, 0.0)
                        ask = round((g.price + half) / tick) * tick + tick
                        strike_txt = f"{k:.8f}".rstrip("0").rstrip(".")
                        rows.append({
                            "symbol": f"{coin}-{exp.day}{exp.strftime('%b').upper()}{exp:%y}-{strike_txt}-{kind.value}-USDT",
                            "bid1Price": bid, "ask1Price": ask, "markPrice": round(g.price, 6),
                            "markIv": iv, "bid1Iv": iv - 0.012 if bid > 0 else 0, "ask1Iv": iv + 0.012,
                            "underlyingPrice": forward, "delta": g.delta, "gamma": g.gamma,
                            "vega": g.vega, "theta": g.theta,
                            "openInterest": demo_open_interest(f"{coin}-{exp:%Y%m%d}", k, forward, years, step, kind,
                                                               DEMO_OPEN_INTEREST_USD / spot),
                        })
        return build_chain(coin, "demo", rows, {}, now)

    def ticker(self, coin: str) -> PerpTicker:
        """The demo perpetual: the chain's spot now, and the demo's hourly path for the 24 hours before."""
        if coin not in _DEMO_MARKETS:
            raise KeyError(f"No demo market for {coin}")
        now = self._now()
        last = _DEMO_MARKETS[coin][0] * (1 + 0.004 * math.sin(now.timestamp() / 300.0))
        day = _demo_walk(coin, 25, DAYS_PER_YEAR * 24, seed=f"{coin}-hourly")    # newest first, as hourly_history
        return PerpTicker(coin, perpetual_symbol(coin), "demo", now, last, day[-1],
                          max(*day, last), min(*day, last))

    def history(self, coin: str, days: int = 31) -> PriceHistory:
        """Synthetic completed daily closes, oldest first, ending yesterday (UTC).

        The default of 31 closes gives a month of 30 daily moves.
        """
        _check_history_count(days, "days")
        # seeded by coin alone; yesterday's close sits where the chain trades
        newest_first = _demo_walk(coin, days, DAYS_PER_YEAR, seed=coin)
        now = self._now()
        today = now.date()
        closes = [
            DailyClose(today - timedelta(days=age), close)
            for age, close in enumerate(newest_first, start=1)
        ]
        closes.reverse()
        return PriceHistory(coin=coin, symbol=perpetual_symbol(coin), source="demo", as_of=now, closes=closes)

    def hourly_history(self, coin: str, hours: int) -> PriceHistory:
        """Synthetic completed hourly closes, oldest first, ending with the hour that has just ended (UTC)."""
        _check_history_count(hours, "hours")
        # its own seed, so the hourly moves are not the daily moves at a smaller scale
        newest_first = _demo_walk(coin, hours, DAYS_PER_YEAR * 24, seed=f"{coin}-hourly")
        now = self._now()
        this_hour = now.replace(minute=0, second=0)
        closes = [
            HourlyClose(this_hour - timedelta(hours=age), close)
            for age, close in enumerate(newest_first, start=1)
        ]
        closes.reverse()
        return PriceHistory(coin=coin, symbol=perpetual_symbol(coin), source="demo", as_of=now, closes=closes)
