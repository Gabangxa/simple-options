"""Your open option positions on Bybit, read with a read-only API key.

Nothing here can trade. It sends signed GET requests to four read endpoints: the key's
own description, your option positions, your open orders, and your trade history. The app refuses a key
that is allowed to trade. The secret stays in memory and is never sent, logged or
returned: each request carries an HMAC signature made from it instead.

For each position, Bybit gives the size and the average price. When it was opened, the
underlying price then, the implied volatility you paid and the fees are rebuilt from your
fills, walking back from now until the fills add up to what you hold.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .black76 import implied_vol
from .black76 import price as option_price
from .fetch import get_body, read_body
from .market import BYBIT_URL, BybitError, DemoSource
from .symbols import from_millis, parse_symbol, year_fraction

ENV_KEY, ENV_SECRET = "BYBIT_API_KEY", "BYBIT_API_SECRET"
RECV_WINDOW_MS = 10000
# Bybit refuses a signed request stamped more than RECV_WINDOW_MS behind its clock or more than a
# second ahead of it. A clock out of step and a request held up on the way get this same answer.
# 10 s, not Bybit's usual 5: in December 2026 requests from this host reached Bybit 5.3 to 8.1 s after
# their stamp while the clock was 0.0 s off, so the connection stalls, not the clock. The app only
# reads, so a wider window lets nothing through that could trade.
OUT_OF_DATE = 10002
TIME_PATH = "/v5/market/time"
# Bybit's answer to the time could have been stamped at any moment of its round trip, so a reading
# that took longer than this cannot say whether this computer's clock is a second off
MAX_CLOCK_TRIP_SECONDS = 1.0
_STAMPS = re.compile(r"req_timestamp\[(\d+)\].*?server_timestamp\[(\d+)\]")
_DAY_MS = 86_400_000
# Bybit returns at most seven days of trade history per request, and keeps two years of it
FILLS_WINDOW_MS = 7 * _DAY_MS
FILLS_HISTORY_MS = 730 * _DAY_MS
KEY_INFO_CACHE_SECONDS = 3600.0
# the page asks every 15 seconds; this only spares Bybit a second request for the same moment
POSITIONS_CACHE_SECONDS = 5.0
MAX_PAGES = 50
# funding moves money but not the size of a position
SIZE_NEUTRAL_EXEC_TYPES = frozenset({"Funding"})

# Bybit's refusals of a key, in words a person can act on
_KEY_ERRORS = {
    10003: "Bybit does not recognise this API key. Check BYBIT_API_KEY, and that the key was made "
           "on bybit.com rather than on testnet or demo trading.",
    10004: "Bybit rejected the request's signature. Check that BYBIT_API_SECRET belongs to this key.",
    10005: "This API key is not allowed to read your positions. Check its permissions on Bybit.",
    10010: "This API key only works from other IP addresses than this computer's.",
    33004: "This API key has expired. Create a new read-only key on Bybit and restart Simple Options.",
}


class AccountError(RuntimeError):
    """The account could not be read, for a reason the person can fix; the message says how."""


@dataclass(frozen=True)
class Credentials:
    api_key: str
    api_secret: str = field(repr=False)

    @property
    def fingerprint(self) -> str:
        # first and last four only: enough to tell keys apart, not enough to rebuild one
        return f"{self.api_key[:4]}…{self.api_key[-4:]}"


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a .env file. Comment lines, comments after a value and quotes around one are dropped."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]      # a quoted value ends at its closing quote
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].rstrip()   # " # ..." starts a comment
        values[key.strip()] = value
    return values


def find_credentials(environ: Mapping[str, str], env_file: Path | None) -> Credentials | None:
    """The key and secret from the environment, or else from ``env_file``; None when neither has them.

    Raises AccountError when only one of the two is set, which is always a mistake.
    """
    found = {name: environ.get(name, "").strip() for name in (ENV_KEY, ENV_SECRET)}
    if not any(found.values()) and env_file is not None:
        in_file = read_env_file(env_file)
        found = {name: in_file.get(name, "").strip() for name in (ENV_KEY, ENV_SECRET)}
    key, secret = found[ENV_KEY], found[ENV_SECRET]
    if not key and not secret:
        return None
    if not key or not secret:
        missing = ENV_SECRET if key else ENV_KEY
        raise AccountError(f"{missing} is not set. Simple Options needs both the API key and its secret.")
    return Credentials(key, secret)


def sign(secret: str, timestamp_ms: int, api_key: str, recv_window: int, query: str) -> str:
    """Bybit's HMAC-SHA256 signature of a GET: timestamp, key, receive window and query string, in that order."""
    payload = f"{timestamp_ms}{api_key}{recv_window}{query}"
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class KeyInfo:
    read_only: bool
    expires: datetime | None     # None when Bybit sets no expiry, as for a key bound to IP addresses


@dataclass(frozen=True)
class HeldOption:
    symbol: str
    side: int                    # +1 bought, -1 sold
    size: float
    avg_price: float
    mark_price: float
    unrealised_pnl: float        # Bybit's own figure, before fees
    created: datetime | None     # when a position in this option was first opened


@dataclass(frozen=True)
class OpenOrder:
    symbol: str
    side: int                    # +1 buy, -1 sell
    qty: float                   # as placed
    filled: float
    left: float                  # still waiting to fill
    price: float                 # for an order placed by volatility, the price Bybit set for it
    iv: float | None             # the implied volatility it was placed at, decimal; None if placed by price
    reduce_only: bool
    created: datetime | None


def order_effect(order: OpenOrder, held: HeldOption | None) -> str:
    """What the order would do to your position in its option if what is left of it filled.

    "opens" a new position, "adds" to the one held, "closes" some or all of it, or "flips" it:
    closes all of it and opens the rest the other way. A reduce-only order never goes past closing.
    """
    if held is None:
        return "opens"
    if order.side == held.side:
        return "adds"
    return "closes" if order.reduce_only or order.left <= held.size * (1 + 1e-9) else "flips"


@dataclass(frozen=True)
class Fill:
    side: int
    qty: float
    price: float
    fee: float
    time: datetime
    index_price: float
    underlying_price: float


@dataclass(frozen=True)
class Entry:
    opened: datetime
    fees: float                     # paid to open what is still held
    index_price: float | None       # weighted by size, over the fills that opened it
    underlying_price: float | None
    iv: float | None                # implied by your fill prices, decimal
    complete: bool                  # False when the history ran out before the fills added up


def _weighted(pairs: list[tuple[float, float]]) -> float | None:
    """Size-weighted mean of (value, size) pairs, ignoring values Bybit left empty."""
    known = [(v, w) for v, w in pairs if v > 0]
    total = sum(w for _, w in known)
    return sum(v * w for v, w in known) / total if total > 0 else None


def _fill_iv(f: Fill, symbol: str) -> float:
    option = parse_symbol(symbol)
    t = year_fraction(option.expiry, f.time)
    forward = f.underlying_price or f.index_price
    try:
        return implied_vol(f.price, forward, option.strike, t, option.option_type)
    except ValueError:
        return 0.0      # a price outside what any volatility gives, such as a fill at intrinsic


def entry_from_fills(fills_newest_first: list[Fill], held: HeldOption) -> Entry | None:
    """How the position held now was opened, from fills in that option, newest first.

    Walking back from now, the position was ``held.size`` and each fill undoes itself. Where
    the size reaches zero, the position held now began; fills before that belong to earlier
    positions in the same option. A fill that flipped the side opened only its excess.
    """
    remaining = held.size
    opening: list[tuple[Fill, float]] = []
    complete = False
    for f in fills_newest_first:
        remaining -= f.side * held.side * f.qty
        if f.side == held.side:
            # the part of this fill beyond zero belonged to the opposite position, now closed
            opening.append((f, f.qty + min(remaining, 0.0)))
        if remaining <= held.size * 1e-9:
            complete = True
            break
    if not opening:
        return None
    opened_qty = sum(q for _, q in opening)
    # fees for what is still held: any part sold since took its share of the opening fees with it
    fees = sum(f.fee * q / f.qty for f, q in opening) * min(held.size / opened_qty, 1.0)
    return Entry(
        opened=min(f.time for f, _ in opening),
        fees=fees,
        index_price=_weighted([(f.index_price, q) for f, q in opening]),
        underlying_price=_weighted([(f.underlying_price, q) for f, q in opening]),
        iv=_weighted([(_fill_iv(f, held.symbol), q) for f, q in opening]),
        complete=complete,
    )


def _number(row: dict, key: str) -> float:
    try:
        value = float(row.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _side(text: object) -> int:
    return {"Buy": 1, "Sell": -1}.get(str(text), 0)


def _millis_time(text: object) -> datetime | None:
    return from_millis(int(str(text))) if str(text or "").isdigit() else None


def _bybit_time(text: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    # Bybit writes the start of 1970 for "never"
    return None if when.year <= 1970 else when


@dataclass(frozen=True)
class BybitClock:
    """Bybit's clock minus this computer's, in milliseconds, as one reading of Bybit's time found it."""
    offset_ms: int        # the best guess: Bybit read its clock half way through the round trip
    # The least it can be. Stamps made with it are never ahead of Bybit's clock, which Bybit allows
    # by a second only, and at most a round trip behind it, which it allows by five.
    stamp_offset_ms: int


def _late_ms(body: dict) -> int | None:
    """How long after its stamp a refused request reached Bybit, by Bybit's clock, from Bybit's message."""
    found = _STAMPS.search(str(body.get("retMsg") or ""))
    return int(found[2]) - int(found[1]) if found else None


def _gap_words(offset_ms: int) -> str:
    """Where this computer's clock is, for a Bybit clock ``offset_ms`` ahead of it: "7.6 s behind Bybit's"."""
    return f"{abs(offset_ms) / 1000:.1f} s {'behind' if offset_ms > 0 else 'ahead of'} Bybit's"


def _late_words(late_ms: int) -> str:
    """What was wrong with a refused stamp, from how long after it the request reached Bybit."""
    if late_ms >= 0:
        allowed = RECV_WINDOW_MS / 1000
        return f"it reached Bybit {late_ms / 1000:.1f} s after it was stamped, and Bybit allows {allowed:g}"
    return f"it was stamped {-late_ms / 1000:.1f} s ahead of Bybit's clock, and Bybit allows 1"


def out_of_date_message(late_ms: int | None, clock: BybitClock | None) -> str:
    """Why Bybit refused a request twice as out of date, as far as the numbers can tell."""
    if late_ms is None:
        what = "Bybit refused the request twice as out of date."
    else:
        what = f"Bybit refused the request twice: {_late_words(late_ms)}."
    if clock is None:
        why = ("Simple Options could not read Bybit's clock to tell whether this computer's clock is off "
               "or the connection to Bybit is slow.")
    elif abs(clock.offset_ms) >= 1000:
        why = f"This computer's clock is {_gap_words(clock.offset_ms)}: check that it keeps time (chronyc tracking)."
    else:
        why = "This computer's clock agrees with Bybit's, so the connection to Bybit is slow right now."
    return f"{what} {why} It is asked again on the next refresh."


class BybitAccount:
    name = "bybit"

    def __init__(self, credentials: Credentials, base_url: str = BYBIT_URL, clock=time.time):
        self._credentials = credentials
        self.base_url = base_url
        self._clock = clock
        # Bybit's clock minus this computer's: 0 until Bybit refuses a stamp, then as last measured
        self._offset_ms = 0
        self._lock = threading.Lock()
        self._key_info: tuple[float, KeyInfo] | None = None
        self._positions: tuple[float, list[HeldOption]] | None = None
        self._orders: tuple[float, list[OpenOrder]] | None = None
        self._entries: dict[tuple, Entry | None] = {}

    def __repr__(self) -> str:
        return f"BybitAccount({self.fingerprint})"

    @property
    def fingerprint(self) -> str:
        return self._credentials.fingerprint

    def _now_ms(self) -> int:
        """Now by Bybit's clock, as far as it is known."""
        return int(self._clock() * 1000) + self._offset_ms

    def _get(self, path: str, params: dict) -> dict:
        body = self._signed_get(path, params)
        if body.get("retCode") == OUT_OF_DATE:
            # Stamp by Bybit's own clock from now on and ask once more: that answers a clock out of
            # step, and the fresh stamp answers a request that was held up on the way.
            late = _late_ms(body)
            clock = self._read_bybit_clock()
            if clock is not None:
                self._offset_ms = clock.stamp_offset_ms
            why = f": {_late_words(late)}" if late is not None else ""
            compared = (f"this computer's clock is {_gap_words(clock.offset_ms)}" if clock is not None
                        else "Bybit's clock could not be read")
            print(f"Bybit refused {path} as out of date{why}; {compared}. Asking again.")
            body = self._signed_get(path, params)
            if body.get("retCode") == OUT_OF_DATE:
                raise AccountError(out_of_date_message(_late_ms(body), clock))
        code = body.get("retCode")
        if code != 0:
            if code in _KEY_ERRORS:
                raise AccountError(_KEY_ERRORS[code])
            raise BybitError(path, code, body.get("retMsg"))
        return body

    def _read_bybit_clock(self) -> BybitClock | None:
        """Bybit's clock against this computer's, from Bybit's public time; None if it cannot be read well."""
        url = f"{self.base_url}{TIME_PATH}"
        before = self._clock()
        try:
            raw = get_body(lambda: urllib.request.Request(url, headers={"User-Agent": "simple-options/0.2"}),
                           timeout=10)
            bybit_ms = int(json.loads(raw)["result"]["timeNano"]) // 1_000_000
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Could not read Bybit's clock: {exc}")
            return None
        after = self._clock()
        if after - before > MAX_CLOCK_TRIP_SECONDS:
            print(f"Bybit's clock took {after - before:.1f} s to read, too long to compare clocks by.")
            return None
        return BybitClock(offset_ms=bybit_ms - round((before + after) * 500),
                          stamp_offset_ms=bybit_ms - round(after * 1000))

    def _signed_get(self, path: str, params: dict) -> dict:
        """Bybit's JSON answer to a signed GET, whatever its retCode."""
        query = urllib.parse.urlencode(params)

        def signed_request() -> urllib.request.Request:
            # signed for each try, so a second try after a cut-off answer carries a current timestamp
            timestamp = self._now_ms()
            key = self._credentials.api_key
            headers = {
                "X-BAPI-API-KEY": key,
                "X-BAPI-TIMESTAMP": str(timestamp),
                "X-BAPI-RECV-WINDOW": str(RECV_WINDOW_MS),
                "X-BAPI-SIGN": sign(self._credentials.api_secret, timestamp, key, RECV_WINDOW_MS, query),
                "User-Agent": "simple-options/0.2",
            }
            return urllib.request.Request(f"{self.base_url}{path}?{query}", headers=headers)

        try:
            raw = get_body(signed_request)
        except urllib.error.HTTPError as exc:
            # Bybit sends some refusals of a key as an HTTP error with Bybit's own JSON body
            raw = read_body(exc)
            if exc.code == 401 and not raw.strip():
                raise AccountError("Bybit did not accept this API key (HTTP 401). Check BYBIT_API_KEY and "
                                   "BYBIT_API_SECRET.") from exc
            try:
                json.loads(raw)
            except ValueError:
                raise exc from None
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError(f"Bybit {path} did not answer with JSON") from exc
        if not isinstance(body, dict):
            raise RuntimeError(f"Bybit {path} did not answer with a JSON object")
        return body

    def _pages(self, path: str, params: dict) -> Iterator[dict]:
        """Every row of a paged list, following Bybit's cursor."""
        cursor = ""
        for _ in range(MAX_PAGES):
            body = self._get(path, {**params, "cursor": cursor} if cursor else params)
            result = body.get("result") or {}
            rows = result.get("list") or []
            yield from rows
            cursor = result.get("nextPageCursor") or ""
            if not cursor or not rows:
                return
        raise RuntimeError(f"Bybit {path} kept returning pages past {MAX_PAGES}")

    def key_info(self) -> KeyInfo:
        with self._lock:
            if self._key_info and time.monotonic() - self._key_info[0] < KEY_INFO_CACHE_SECONDS:
                return self._key_info[1]
        result = self._get("/v5/user/query-api", {}).get("result") or {}
        info = KeyInfo(read_only=str(result.get("readOnly")) == "1", expires=_bybit_time(result.get("expiredAt")))
        with self._lock:
            self._key_info = (time.monotonic(), info)
        return info

    def positions(self) -> list[HeldOption]:
        with self._lock:
            if self._positions and time.monotonic() - self._positions[0] < POSITIONS_CACHE_SECONDS:
                return self._positions[1]
        held = []
        for row in self._pages("/v5/position/list", {"category": "option", "limit": 200}):
            side, size = _side(row.get("side")), _number(row, "size")
            if side == 0 or size <= 0:
                continue
            held.append(HeldOption(
                symbol=str(row.get("symbol")), side=side, size=size,
                avg_price=_number(row, "avgPrice"), mark_price=_number(row, "markPrice"),
                unrealised_pnl=_number(row, "unrealisedPnl"), created=_millis_time(row.get("createdTime")),
            ))
        with self._lock:
            self._positions = (time.monotonic(), held)
        return held

    def open_orders(self) -> list[OpenOrder]:
        """Your option orders still waiting to fill, newest first."""
        with self._lock:
            if self._orders and time.monotonic() - self._orders[0] < POSITIONS_CACHE_SECONDS:
                return self._orders[1]
        orders = []
        # Without a coin Bybit answers with option orders in every coin, unlike the trade history.
        # It lists only orders still open (openOnly=0), 50 at most to a page.
        for row in self._pages("/v5/order/realtime", {"category": "option", "limit": 50}):
            side, left = _side(row.get("side")), _number(row, "leavesQty")
            if side == 0 or left <= 0:
                continue
            iv = _number(row, "orderIv")
            orders.append(OpenOrder(
                symbol=str(row.get("symbol")), side=side, qty=_number(row, "qty"),
                filled=_number(row, "cumExecQty"), left=left, price=_number(row, "price"),
                iv=iv if row.get("placeType") == "iv" and iv > 0 else None,
                reduce_only=row.get("reduceOnly") is True, created=_millis_time(row.get("createdTime")),
            ))
        with self._lock:
            self._orders = (time.monotonic(), orders)
        return orders

    def _fills(self, symbol: str, since_ms: int) -> Iterator[Fill]:
        """Fills in ``symbol``, newest first, a week at a time back to ``since_ms``."""
        end = self._now_ms()
        while end > since_ms:
            start = max(end - FILLS_WINDOW_MS, since_ms)
            # Bybit reads option history for BTC unless told the coin, even when given the symbol
            params = {"category": "option", "baseCoin": parse_symbol(symbol).base, "symbol": symbol,
                      "startTime": start, "endTime": end, "limit": 100}
            rows = [r for r in self._pages("/v5/execution/list", params)
                    if r.get("execType") not in SIZE_NEUTRAL_EXEC_TYPES and _number(r, "execQty") > 0]
            # Bybit sorts by time alone, so fills in the same millisecond come in no fixed order
            rows.sort(key=lambda r: (int(_number(r, "execTime")), str(r.get("execId"))), reverse=True)
            for r in rows:
                yield Fill(
                    side=_side(r.get("side")), qty=_number(r, "execQty"), price=_number(r, "execPrice"),
                    fee=_number(r, "execFee"), time=from_millis(int(_number(r, "execTime"))),
                    index_price=_number(r, "indexPrice"), underlying_price=_number(r, "underlyingPrice"),
                )
            end = start - 1     # both ends are inclusive

    def entry(self, held: HeldOption) -> Entry | None:
        """How ``held`` was opened. Kept until its size or average price changes, as then it was added to."""
        key = (held.symbol, held.side, held.size, held.avg_price)
        with self._lock:
            if key in self._entries:
                return self._entries[key]
        floor = self._now_ms() - FILLS_HISTORY_MS
        if held.created is not None:
            # a minute's slack, in case the position's time and its first fill's differ
            floor = max(floor, int(held.created.timestamp() * 1000) - 60_000)
        fills: list[Fill] = []
        remaining = held.size
        # read only as far back as needed: most positions are found in the first week
        for f in self._fills(held.symbol, floor):
            fills.append(f)
            remaining -= f.side * held.side * f.qty
            if remaining <= held.size * 1e-9:
                break
        found = entry_from_fills(fills, held)
        with self._lock:
            self._entries[key] = found
        return found


class DemoAccount:
    """Sample positions on the demo chain, so the panel can be tried without a key.

    A bought BTC call, an ETH put spread so that a sold option is on show too, and a bought BTC
    put on a later date, so that the BTC positions are also shown together.
    """

    name = "demo"
    fingerprint = "demo"

    def __init__(self, source: DemoSource):
        self._source = source
        self._held: list[HeldOption] = []
        self._lock = threading.Lock()

    def key_info(self) -> KeyInfo:
        return KeyInfo(read_only=True, expires=None)

    def _build(self) -> list[HeldOption]:
        now = datetime.now(timezone.utc)
        held = []
        # coin, the fewest days the expiry is away, and each option: side, call or put, strike over forward, size
        for coin, days, picks in (("BTC", 5, [(1, "C", 1.05, 0.5)]),
                                  ("ETH", 5, [(1, "P", 0.95, 2.0), (-1, "P", 0.88, 2.0)]),
                                  ("BTC", 20, [(1, "P", 0.92, 0.5)])):
            chain = self._source.chain(coin)
            expiry = next(e for e in chain.expiries if e.days >= days)
            for side, kind, moneyness, size in picks:
                row = min(expiry.rows, key=lambda r: abs(r.strike - expiry.forward * moneyness))
                quote = row.call if kind == "C" else row.put
                # bought a little cheaper, or sold a little dearer, than today's mark
                avg = quote.mark * (1 - 0.12 * side)
                held.append(HeldOption(quote.symbol, side, size, avg, quote.mark,
                                       side * size * (quote.mark - avg), now - timedelta(days=3)))
        return held

    def positions(self) -> list[HeldOption]:
        with self._lock:
            # rebuilt once an expiry passes, as its options then leave the demo chain
            now = datetime.now(timezone.utc)
            if not self._held or any(parse_symbol(h.symbol).expiry <= now for h in self._held):
                self._held = self._build()
            return list(self._held)

    def open_orders(self) -> list[OpenOrder]:
        """An order to take profit on half the BTC call, and one placed by volatility to open an ETH call."""
        now = datetime.now(timezone.utc)
        held = self.positions()
        btc_call = next(h for h in held if h.symbol.startswith("BTC-"))
        orders = [OpenOrder(btc_call.symbol, -1, btc_call.size / 2, 0.0, btc_call.size / 2,
                            btc_call.mark_price * 1.4, None, True, now - timedelta(days=1))]
        eth_put = parse_symbol(next(h.symbol for h in held if h.symbol.startswith("ETH-")))
        chain = self._source.chain("ETH")
        expiry = next((e for e in chain.expiries if e.expiry == eth_put.expiry), None)
        if expiry is not None:      # gone from the demo chain once it expires, until positions are rebuilt
            row = min(expiry.rows, key=lambda r: abs(r.strike - expiry.forward * 1.05))
            # five points of volatility under the mark, and the price Bybit would set for that
            iv = row.call.mark_iv - 0.05
            bid = option_price(expiry.forward, row.strike, year_fraction(expiry.expiry, chain.as_of), iv, "C")
            orders.append(OpenOrder(row.call.symbol, 1, 3.0, 1.0, 2.0, bid, iv, False, now - timedelta(hours=5)))
        return orders

    def entry(self, held: HeldOption) -> Entry | None:
        option = parse_symbol(held.symbol)
        # by date, not by symbol: near expiry the demo chain lists finer strikes, and a held one can drop out
        expiry = next((e for e in self._source.chain(option.base).expiries if e.expiry == option.expiry), None)
        if expiry is None:
            return None
        underlying = expiry.forward * 0.97
        fee = min(0.0003 * underlying, 0.07 * held.avg_price) * held.size
        opened = held.created or datetime.now(timezone.utc)
        return entry_from_fills([Fill(held.side, held.size, held.avg_price, fee, opened, underlying, underlying)], held)
