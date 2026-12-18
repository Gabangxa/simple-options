"""The market read: what option prices, open contracts and the perpetual say about one coin.

Context for choosing an expiry and a strike, read per expiry. None of it is a
forecast, and none of it changes a price or a result anywhere else in the app.

* **Volatility, cheap or rich.** At-the-money implied volatility against the
  volatility the price actually showed over a matching number of past days
  (7 to 90). Implied usually runs a little above what follows, which is what
  sellers of options are paid for, so "usual" spans IV from 10% below
  realized to 20% above it. Below that band, options price less movement
  than the price has been making; above it, more. For BTC and ETH, Deribit's
  volatility index (DVOL) places today's level within its past year.
* **Skew.** The 25-delta risk reversal: the implied volatility of the call
  with a delta of 0.25 less that of the put with a delta of -0.25. Negative
  means the market pays more for protection against a fall than for a bet on
  a rise. The butterfly is the two's average less at-the-money: how much more
  big moves either way are priced at than small ones.
* **Positioning.** Open contracts per strike on Bybit and Deribit, the
  put/call ratio, the strikes holding the most calls and the most puts, and
  max pain: the settlement price at which open options would pay their
  holders the least.
* **The crowd on the perpetual.** Funding, the share of accounts net long,
  and open interest, over a week.
* **The price.** The perpetual's move over 24 hours and 7 days, where it sits
  in its range of the last 30 days, and, for coins other than BTC, the same
  for BTC with Deribit's BTC volatility index: how the market as a whole is
  moving and how much movement it is pricing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Sequence

from .black76 import OptionType
from .deribit import VenueInterest
from .gamma import realized_vol
from .market import CROWD_DAYS, Expiry, PerpCrowd, PerpTicker, Reading
from .smile import Smile

# IV from 10% below realized to 20% above it reads as usual: implied tends to sit a little above what follows.
USUAL_LOW, USUAL_HIGH = 0.9, 1.2
# Calls and puts within a vol point of each other read as balanced.
SKEW_BALANCED_POINTS = 1.0
# Each expiry is compared with as many past days as it has left, within these bounds.
LOOKBACK_MIN, LOOKBACK_MAX = 7, 90
# The windows shown for the coin as a whole.
REALIZED_WINDOWS = (7, 30, 90)
# The price's range is read over this many daily closes, and its move over this many days.
RANGE_DAYS, MOVE_DAYS = 30, 7
# The coin the rest of the crypto market is read against.
BENCHMARK = "BTC"


@dataclass
class StrikeInterest:
    strike: float
    calls: float               # open contracts in coins, Bybit and Deribit together
    puts: float
    deribit_calls: float
    deribit_puts: float
    listed: bool               # Bybit lists this strike, so it is in the chain


@dataclass
class ExpiryRead:
    code: str
    days: float
    forward: float
    # volatility
    atm_iv: float | None                  # decimal, from the smile at the forward
    lookback_days: int
    realized_vol: float | None            # decimal, over the last lookback_days daily moves
    iv_to_realized: float | None
    vol_tag: str | None                   # "cheap", "usual" or "rich"
    # skew
    call_25d_iv: float | None
    put_25d_iv: float | None
    risk_reversal_points: float | None    # call less put, in vol points
    butterfly_points: float | None        # their average less at-the-money, in vol points
    skew_tag: str | None                  # "puts", "calls" or "balanced": which side costs more
    # positioning
    call_oi: float
    put_oi: float
    deribit_oi: float
    put_call: float | None
    max_pain: float | None
    most_calls: float | None
    most_puts: float | None
    on_deribit: bool
    strikes: list[StrikeInterest] = field(default_factory=list)


@dataclass
class VolIndexRead:
    name: str
    value: float          # in vol points
    low: float
    high: float
    percentile: float     # share of the past year's daily closes at or below today's, in percent
    days: int


@dataclass
class CrowdRead:
    symbol: str
    days: int
    funding_rate: float | None             # the latest settled rate, decimal per interval
    funding_hours: float | None            # the interval it settled over
    funding_annual: float | None           # that rate as a yearly rate
    funding_week_annual: float | None      # the week's funding as a yearly rate
    long_share: float | None               # share of accounts net long, today
    long_share_before: float | None        # a week earlier
    open_interest: float | None            # in coins, today
    open_interest_before: float | None     # a week earlier


@dataclass
class PriceRead:
    symbol: str
    last: float
    change_24h_pct: float
    high_24h: float
    low_24h: float
    change_7d_pct: float | None     # over the last 7 completed days
    low_30d: float | None           # over the last 30 daily closes and the price now
    high_30d: float | None
    place_30d: float | None         # where the price now sits between them: 0 at the low, 1 at the high


@dataclass
class BenchmarkRead:
    coin: str
    last: float
    change_24h_pct: float
    change_7d_pct: float | None
    lead_7d_points: float | None    # the coin's 7-day move less the benchmark's, in percentage points
    vol_index: VolIndexRead | None


def change_pct(closes: Sequence[float] | None, days: int) -> float | None:
    """The move over the last ``days`` completed daily closes, in percent; None without enough of them."""
    if not closes or len(closes) <= days or closes[-1 - days] <= 0:
        return None
    return 100.0 * (closes[-1] / closes[-1 - days] - 1)


def read_price(ticker: PerpTicker, closes: Sequence[float] | None) -> PriceRead:
    """The perpetual's price now, against 24 hours ago and its last 30 daily closes (oldest first)."""
    low = high = place = None
    if closes:
        window = [*closes[-RANGE_DAYS:], ticker.last]
        low, high = min(window), max(window)
        place = (ticker.last - low) / (high - low) if high > low else None
    return PriceRead(
        symbol=ticker.symbol, last=ticker.last, change_24h_pct=100.0 * (ticker.last / ticker.prev_24h - 1),
        high_24h=ticker.high_24h, low_24h=ticker.low_24h, change_7d_pct=change_pct(closes, MOVE_DAYS),
        low_30d=low, high_30d=high, place_30d=place,
    )


def read_benchmark(ticker: PerpTicker, closes: Sequence[float] | None, coin_closes: Sequence[float] | None,
                   vol_index: VolIndexRead | None) -> BenchmarkRead:
    """The benchmark coin's moves, and the read coin's 7-day move against it."""
    mine, theirs = change_pct(coin_closes, MOVE_DAYS), change_pct(closes, MOVE_DAYS)
    return BenchmarkRead(
        coin=ticker.coin, last=ticker.last, change_24h_pct=100.0 * (ticker.last / ticker.prev_24h - 1),
        change_7d_pct=theirs, lead_7d_points=mine - theirs if mine is not None and theirs is not None else None,
        vol_index=vol_index,
    )


def iv_at_delta(points: Sequence[tuple[float, float]], target: float) -> float | None:
    """The IV at ``target`` delta, read straight across between the two quotes either side of it."""
    pts = sorted(points)
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d0 <= target <= d1 and d1 > d0:
            return v0 + (v1 - v0) * (target - d0) / (d1 - d0)
    return None


def vol_tag(ratio: float | None) -> str | None:
    if ratio is None:
        return None
    return "cheap" if ratio < USUAL_LOW else "rich" if ratio > USUAL_HIGH else "usual"


def skew_tag(risk_reversal_points: float | None) -> str | None:
    if risk_reversal_points is None:
        return None
    if risk_reversal_points <= -SKEW_BALANCED_POINTS:
        return "puts"
    return "calls" if risk_reversal_points >= SKEW_BALANCED_POINTS else "balanced"


def lookback_days(days_to_expiry: float) -> int:
    return min(max(round(days_to_expiry), LOOKBACK_MIN), LOOKBACK_MAX)


def max_pain(strikes: Sequence[StrikeInterest]) -> float | None:
    """The listed strike at which every open option settling there would pay its holders the least."""
    if not any(s.calls > 0 or s.puts > 0 for s in strikes):
        return None

    def paid(price: float) -> float:
        return sum(s.calls * max(price - s.strike, 0.0) + s.puts * max(s.strike - price, 0.0) for s in strikes)
    return min((s.strike for s in strikes), key=paid)


def _key(strike: float) -> float:
    return round(strike, 8)


def strike_interest(expiry: Expiry, deribit: Sequence[VenueInterest]) -> list[StrikeInterest]:
    """Open contracts at each strike of ``expiry``, Bybit's from the chain and Deribit's on the same date."""
    table: dict[float, StrikeInterest] = {}
    for row in expiry.rows:
        table[_key(row.strike)] = StrikeInterest(
            row.strike, row.call.open_interest if row.call else 0.0, row.put.open_interest if row.put else 0.0,
            0.0, 0.0, listed=True,
        )
    day = expiry.expiry.date()
    for r in deribit:
        if r.expiry != day:
            continue
        s = table.setdefault(_key(r.strike), StrikeInterest(r.strike, 0.0, 0.0, 0.0, 0.0, listed=False))
        if r.kind is OptionType.CALL:
            s.calls += r.open_interest
            s.deribit_calls += r.open_interest
        else:
            s.puts += r.open_interest
            s.deribit_puts += r.open_interest
    return [table[k] for k in sorted(table)]


def read_expiry(
    expiry: Expiry, now: datetime, closes: Sequence[float] | None, deribit: Sequence[VenueInterest],
) -> ExpiryRead:
    """Everything the market read says about one expiry. ``closes`` are daily closes, oldest first."""
    smile = Smile.from_expiry(expiry, now)
    atm = smile.iv(expiry.forward) if smile else None
    lookback = lookback_days(expiry.days)
    realized = realized_vol(closes, lookback) if closes else None
    ratio = atm / realized if atm and realized else None

    calls = [(q.delta, q.mark_iv) for r in expiry.rows if (q := r.call) and q.mark_iv > 0 and 0 < q.delta < 1]
    puts = [(q.delta, q.mark_iv) for r in expiry.rows if (q := r.put) and q.mark_iv > 0 and -1 < q.delta < 0]
    call_25, put_25 = iv_at_delta(calls, 0.25), iv_at_delta(puts, -0.25)
    rr = bf = None
    if call_25 is not None and put_25 is not None:
        rr = (call_25 - put_25) * 100
        if atm is not None:
            bf = ((call_25 + put_25) / 2 - atm) * 100

    strikes = strike_interest(expiry, deribit)
    call_oi = sum(s.calls for s in strikes)
    put_oi = sum(s.puts for s in strikes)
    deribit_oi = sum(s.deribit_calls + s.deribit_puts for s in strikes)
    most_calls = max(strikes, key=lambda s: s.calls, default=None)
    most_puts = max(strikes, key=lambda s: s.puts, default=None)
    return ExpiryRead(
        code=expiry.code, days=expiry.days, forward=expiry.forward,
        atm_iv=atm, lookback_days=lookback, realized_vol=realized, iv_to_realized=ratio, vol_tag=vol_tag(ratio),
        call_25d_iv=call_25, put_25d_iv=put_25, risk_reversal_points=rr, butterfly_points=bf, skew_tag=skew_tag(rr),
        call_oi=call_oi, put_oi=put_oi, deribit_oi=deribit_oi,
        put_call=put_oi / call_oi if call_oi > 0 else None,
        max_pain=max_pain(strikes),
        most_calls=most_calls.strike if most_calls and most_calls.calls > 0 else None,
        most_puts=most_puts.strike if most_puts and most_puts.puts > 0 else None,
        on_deribit=deribit_oi > 0,
        strikes=strikes,
    )


def realized_by_window(closes: Sequence[float] | None) -> dict[str, float | None]:
    return {str(days): realized_vol(closes, days) if closes else None for days in REALIZED_WINDOWS}


def read_vol_index(closes: Sequence[float], name: str = "DVOL") -> VolIndexRead | None:
    """Where the latest close sits within the rest; None without any."""
    if not closes:
        return None
    now = closes[-1]
    return VolIndexRead(
        name=name, value=now, low=min(closes), high=max(closes),
        percentile=100.0 * sum(c <= now for c in closes) / len(closes), days=len(closes),
    )


def _week_before(readings: Sequence[Reading]) -> float | None:
    """The reading closest to a week before the latest, if one is within half a day of it."""
    if not readings:
        return None
    target = readings[-1].at - timedelta(days=CROWD_DAYS)
    nearest = min(readings, key=lambda r: abs(r.at - target))
    return nearest.value if abs(nearest.at - target) <= timedelta(hours=12) else None


def read_crowd(crowd: PerpCrowd) -> CrowdRead:
    funding = crowd.funding
    rate = funding[-1].value if funding else None
    hours = (funding[-1].at - funding[-2].at).total_seconds() / 3600 if len(funding) >= 2 else None
    annual = rate * 24 * 365 / hours if rate is not None and hours else None
    week_annual = None
    # Each rate pays for the interval that ends when it settles, so the oldest covers one interval before it.
    if len(funding) >= 2 and (funding[-1].at - funding[0].at) + (funding[1].at - funding[0].at) >= timedelta(days=CROWD_DAYS):
        # Summed rather than averaged, so a change of interval during the week is counted right.
        start = funding[-1].at - timedelta(days=CROWD_DAYS)
        week_annual = sum(r.value for r in funding if r.at > start) * 365 / CROWD_DAYS
    return CrowdRead(
        symbol=crowd.symbol, days=CROWD_DAYS,
        funding_rate=rate, funding_hours=hours, funding_annual=annual, funding_week_annual=week_annual,
        long_share=crowd.long_share[-1].value if crowd.long_share else None,
        long_share_before=_week_before(crowd.long_share),
        open_interest=crowd.open_interest[-1].value if crowd.open_interest else None,
        open_interest_before=_week_before(crowd.open_interest),
    )

