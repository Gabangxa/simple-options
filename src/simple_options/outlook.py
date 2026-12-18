"""What the positions you hold need from the price, as the market prices it, and what time takes.

Read only: nothing here changes a position. Everything is read from option prices today, so it
is the market's view of each outcome, not a forecast.

* **One position** (``position_outlook``), all its options on one expiry:

  - *Levels at expiry*: each break-even, the price at which the result would equal today's,
    your profit alert's level, and the strikes where the most it can make or lose begins. Each
    comes with the market's chance, read from the expiry's smile, of the price ending on the
    side of it where the position does better.
  - *The market's range*: the prices the smile gives a 10%, 25%, 50%, 75% and 90% chance of
    ending below.
  - *Decay*: for each day left (a few days apart on a long-dated expiry), that day's
    break-even, the price at which the result would still be today's, and the result if the
    price does not move. Implied volatility is held at today's, each strike following today's
    skew as the price moves (``VolRule.SKEW`` on the position).

* **Everything held in one coin** (``book_outlook``), across expiries: the result of all of it
  on the date the first of them expires, at the prices that matter. Options that expire later
  are valued then at today's implied volatility, following the skew, with the fees to close.
  Each expiry has its own forward, so a price on the first expiry is carried to the others in
  proportion to their forwards.

Standard library only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Sequence

from .position import Position, prob_of_profit

QUANTILES = (0.10, 0.25, 0.50, 0.75, 0.90)
# Day rows in a decay table; a long-dated expiry is shown a few days apart to stay within this.
MAX_DECAY_ROWS = 10
# A day row this close to expiry is left out: the expiry row says the same.
LAST_ROW_GAP = timedelta(hours=1)
# Before expiry, results are scanned at this many prices between these multiples of the forward,
# and each crossing is then pinned down by bisection.
SCAN_POINTS = 240
SCAN_LOW, SCAN_HIGH = 0.2, 5.0
# The worst price of a book is looked for between these market quantiles, where the price is likely to be.
WORST_WITHIN = (0.05, 0.95)
# A book's zones are looked for this far from the price, as multiples of the forward.
BOOK_FAR = (1e-3, 20.0)
# As a share of what a position can lose and make, a change in its expiry result too small to count
# as a turn of the payoff: settlement fees leave dips about this size.
NOTCH = 0.02


@dataclass
class Level:
    kind: str                 # "breakeven", "today", "profit_alert", "most_gain" or "most_loss"
    price: float
    move_pct: float           # from today's forward
    pnl: float                # the result at expiry if the price ends here, after fees
    side: str                 # "below" or "above": the side of this price where the position does better
    # the market's chance of the price ending on that side; None without a smile, or where that side
    # is not better all the way, as beyond a butterfly's peak
    chance: float | None


@dataclass
class Quantile:
    chance_below: float
    price: float


@dataclass
class DecayRow:
    at: datetime
    days_left: float
    at_expiry: bool
    breakevens: list[float]   # where the result that day would be zero, after fees
    hold: list[float]         # where it would equal today's result
    pnl_unchanged: float      # the result that day if the price is still today's


@dataclass
class Outlook:
    forward: float
    expiry: datetime
    days_to_expiry: float
    pnl_now: float
    theta_now: float                    # the result's change in a day, at today's price
    max_loss: float
    max_gain: float | None              # None means no limit
    chance_of_profit: float | None      # at expiry, as the market prices it
    market_range: list[Quantile] = field(default_factory=list)
    levels: list[Level] = field(default_factory=list)
    decay: list[DecayRow] = field(default_factory=list)


@dataclass
class BookRow:
    kind: str                     # "quantile", "forward", "edge" or "worst"
    price: float                  # on the first expiry
    move_pct: float
    pnls: list[float]             # each position's result, in the order of Book.keys
    total: float
    chance_below: float | None    # for a quantile row: the chance it stands for


@dataclass
class Zone:
    low: float | None             # None: from zero
    high: float | None            # None: no upper end
    chance: float | None          # the market's chance of the price ending in it


@dataclass
class Book:
    coin: str
    horizon: datetime             # when the first of the positions expires
    forward: float                # the first expiry's forward today
    keys: list[str]
    pnl_now: float
    rows: list[BookRow] = field(default_factory=list)
    zones: list[Zone] = field(default_factory=list)    # where the whole book is ahead on the horizon
    chance_ahead: float | None = None
    worst_price: float | None = None
    worst_pnl: float | None = None


# ---------------------------------------------------------------------------
# finding prices


def _scan_grid(forward: float, extra: Sequence[float] = ()) -> list[float]:
    lo, hi = forward * SCAN_LOW, forward * SCAN_HIGH
    dense = [lo * (hi / lo) ** (i / (SCAN_POINTS - 1)) for i in range(SCAN_POINTS)]
    return sorted({*dense, forward, *(x for x in extra if lo <= x <= hi)})


def _crossings(f: Callable[[float], float], xs: Sequence[float], ys: Sequence[float], target: float) -> list[float]:
    """The prices among ``xs`` (where ``f`` gave ``ys``) at which ``f`` crosses ``target``, lowest first."""
    gaps = [y - target for y in ys]
    found: list[float] = []
    for i, (x0, x1, g0, g1) in enumerate(zip(xs, xs[1:], gaps, gaps[1:])):
        if g0 == 0:
            if i == 0 or gaps[i - 1] != 0:
                found.append(x0)
        elif g0 * g1 < 0:
            a, b, ga = x0, x1, g0
            for _ in range(80):
                m = 0.5 * (a + b)
                gm = f(m) - target
                if gm == 0 or b - a < 1e-10 * b:
                    break
                if (gm < 0) == (ga < 0):
                    a, ga = m, gm
                else:
                    b = m
            found.append(0.5 * (a + b))
    if len(gaps) >= 2 and gaps[-1] == 0 and gaps[-2] != 0:
        found.append(xs[-1])
    return found


def _lowest(f: Callable[[float], float], a: float, b: float, iterations: int = 60) -> float:
    """Where ``f`` is lowest between ``a`` and ``b``, by golden-section search: exact for one dip between them."""
    ratio = (math.sqrt(5) - 1) / 2
    c, d = b - ratio * (b - a), a + ratio * (b - a)
    fc, fd = f(c), f(d)
    for _ in range(iterations):
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - ratio * (b - a)
            fc = f(c)
        else:
            a, c, fc = c, d, fd
            d = a + ratio * (b - a)
            fd = f(d)
    return (a + b) / 2


# ---------------------------------------------------------------------------
# one position


def _better_side(position: Position, x: float, expiry: "_AtExpiry") -> str | None:
    """Which side of ``x`` the expiry result is higher on, just past it; None if neither, or both."""
    here = position.payoff_at_expiry(x)
    below = position.payoff_at_expiry(max(x * 0.99, 1e-9)) - here
    above = position.payoff_at_expiry(x * 1.01) - here
    if below > expiry.tol and above > expiry.tol:
        return None     # the bottom of a V, such as a straddle's strike: its break-evens say more
    if below < -expiry.notch and above < -expiry.notch:
        return None     # the top of a peak, such as a butterfly's middle strike
    if abs(below - above) <= expiry.tol:
        return None
    return "below" if below > above else "above"


def _far_points(position: Position) -> list[float]:
    """Prices from near zero to past the top strike: the payoff is straight between these."""
    return [1e-9, *position.strikes, 2 * max(position.strikes)]


def _side_holds(position: Position, x: float, side: str, notch: float) -> bool:
    """Whether the result is at least the one at ``x`` everywhere on ``side`` of it, not just nearby."""
    here = position.payoff_at_expiry(x)
    points = [k for k in _far_points(position) if (k < x if side == "below" else k > x)]
    return all(position.payoff_at_expiry(k) >= here - notch for k in points)


def _one_way(position: Position, notch: float) -> bool:
    """Whether the expiry result only rises, or only falls, as the price rises: not a peak or a V."""
    ys = [position.payoff_at_expiry(k) for k in _far_points(position)]
    steps = [b - a for a, b in zip(ys, ys[1:])]
    return all(d >= -notch for d in steps) or all(d <= notch for d in steps)


def _chance(position: Position, side: str, x: float, expiry: "_AtExpiry") -> float | None:
    """The market's chance of ending on ``side`` of ``x``; None where that side is not better all the way."""
    if position.smile is None or not _side_holds(position, x, side, expiry.notch):
        return None
    above = position.smile.prob_above(x)
    return above if side == "above" else 1.0 - above


@dataclass
class _AtExpiry:
    """What the position's expiry payoff gives, worked out once: each takes a scan of the payoff."""
    max_loss: float
    max_gain: float | None
    breakevens: list[float]
    hold: list[float]            # where the result at expiry equals today's; none if only a range of prices gives it
    tol: float                   # a difference in results too small to count
    # A difference too small to change the payoff's shape: settlement fees leave dips of this
    # size, such as just past the strike a spread sells, that are not a peak or a turn.
    notch: float

    @classmethod
    def of(cls, position: Position, pnl_now: float) -> "_AtExpiry":
        max_loss, max_gain = position.max_loss(), position.max_gain()
        span = max_loss + (max_gain if max_gain is not None else max_loss)
        out = cls(max_loss, max_gain, position.breakevens(), [], 1e-9 * max(max_loss, 1.0), NOTCH * span)
        if out.reachable(pnl_now):
            out.hold = position.prices_at_expiry(pnl_now)
        return out

    def reachable(self, pnl: float) -> bool:
        # A result at or past what the position can make or lose is reached over a range of prices, not
        # at one; so, in effect, is one within a thousandth of it, as for options all but worthless.
        eps = 1e-3 * max(self.max_loss, 1.0)
        return -self.max_loss + eps < pnl and (self.max_gain is None or pnl < self.max_gain - eps)


def _levels(position: Position, forward: float, expiry: _AtExpiry, profit_target: float | None) -> list[Level]:
    levels: list[Level] = []

    def add(kind: str, x: float) -> None:
        side = _better_side(position, x, expiry)
        if side is not None:
            levels.append(Level(kind, x, 100.0 * (x / forward - 1), position.payoff_at_expiry(x), side,
                                _chance(position, side, x, expiry)))

    for x in expiry.breakevens:
        add("breakeven", x)
    for x in expiry.hold:
        add("today", x)
    if profit_target is not None and profit_target > 0 and expiry.reachable(profit_target):
        for x in position.prices_at_expiry(profit_target):
            add("profit_alert", x)
    if not _one_way(position, expiry.notch):
        # a butterfly's or a condor's most and least sit on both sides of the price: no one side to name
        levels.sort(key=lambda lv: lv.price, reverse=True)
        return levels
    payoffs = {k: position.payoff_at_expiry(k) for k in position.strikes}
    if expiry.max_gain is not None and expiry.max_gain > 0:
        # A spread's best case starts at the strike sold. Settlement fees take some of it off there,
        # so that strike can fall short of the most it can make, which is reached at a price of zero.
        best = max(payoffs, key=lambda k: payoffs[k])
        if payoffs[best] >= 0.5 * expiry.max_gain:
            add("most_gain", best)
    worst = min(payoffs.values())
    for k, y in payoffs.items():
        if y <= worst + expiry.tol:
            add("most_loss", k)
    levels.sort(key=lambda lv: lv.price, reverse=True)
    return levels


def _decay_row(position: Position, forward: float, at: datetime, pnl_now: float, hold: bool) -> DecayRow:
    days_left = max((position.expiry - at).total_seconds() / 86400.0, 0.0)
    xs = _scan_grid(forward, position.strikes)

    def f(x: float) -> float:
        return position.pnl(x, at)

    ys = [f(x) for x in xs]
    return DecayRow(at=at, days_left=days_left, at_expiry=False, breakevens=_crossings(f, xs, ys, 0.0),
                    hold=_crossings(f, xs, ys, pnl_now) if hold else [], pnl_unchanged=f(forward))


def _decay(position: Position, forward: float, now: datetime, pnl_now: float, expiry: _AtExpiry) -> list[DecayRow]:
    days = max((position.expiry - now).total_seconds() / 86400.0, 0.0)
    step = max(1, math.ceil(days / MAX_DECAY_ROWS))
    rows = []
    k = 0
    while position.expiry - (at := now + timedelta(days=k * step)) > LAST_ROW_GAP:
        # a result at what it can make or lose is kept over a range of prices: no one price to show
        rows.append(_decay_row(position, forward, at, pnl_now, expiry.reachable(pnl_now)))
        k += 1
    rows.append(DecayRow(at=position.expiry, days_left=0.0, at_expiry=True, breakevens=expiry.breakevens,
                         hold=expiry.hold, pnl_unchanged=position.payoff_at_expiry(forward)))
    return rows


def position_outlook(position: Position, forward: float, now: datetime,
                     profit_target: float | None = None) -> Outlook:
    """What ``position`` needs from the price by expiry, read at ``forward`` and ``now``.

    ``profit_target`` is the result, in USDT after fees, that the position's profit alert is
    set at; None leaves that level out. The position should carry its expiry's smile, for the
    market's chances and the skew; without one, chances are None.
    """
    today = position.evaluate(forward, now, 0.0, now)
    days = max((position.expiry - now).total_seconds() / 86400.0, 0.0)
    expiry = _AtExpiry.of(position, today.pnl)
    smile = position.smile
    chance, market_range = None, []
    if smile is not None and smile.t > 0:
        chance = prob_of_profit(position.payoff_at_expiry, expiry.breakevens,
                                lambda x: smile.prob_above(x) if math.isfinite(x) else 0.0)
        market_range = [Quantile(p, smile.quantile(p)) for p in QUANTILES]
    return Outlook(
        forward=forward, expiry=position.expiry, days_to_expiry=days, pnl_now=today.pnl, theta_now=today.theta,
        max_loss=expiry.max_loss, max_gain=expiry.max_gain, chance_of_profit=chance, market_range=market_range,
        levels=_levels(position, forward, expiry, profit_target),
        decay=_decay(position, forward, now, today.pnl, expiry),
    )


# ---------------------------------------------------------------------------
# everything held in one coin


def book_outlook(coin: str, parts: Sequence[tuple[str, Position, float]], now: datetime) -> Book:
    """Everything held in ``coin`` on the date the first of ``parts`` expires.

    Each part is (its key, such as HYPE-25DEC26; its position; its expiry's forward today).
    """
    if not parts:
        raise ValueError("a book needs at least one position")
    parts = sorted(parts, key=lambda p: p[1].expiry)
    first, horizon, f0 = parts[0][1], parts[0][1].expiry, parts[0][2]
    smile = first.smile

    def each(x: float) -> list[float]:
        # a price on the first expiry, carried to each later one in proportion to its forward
        return [pos.pnl(x * fwd / f0, horizon) for _, pos, fwd in parts]

    def total(x: float) -> float:
        return sum(each(x))

    # every strike, in the first expiry's prices, so the scan meets each kink of the payoff
    strikes = sorted({k * f0 / fwd for _, pos, fwd in parts for k in pos.strikes})
    # far ends too, so a zone well away from the price, such as below a deep put's strike, is not missed
    xs = sorted({f0 * BOOK_FAR[0], *_scan_grid(f0, strikes), f0 * BOOK_FAR[1]})
    ys = [total(x) for x in xs]
    edges = _crossings(total, xs, ys, 0.0)

    zones: list[Zone] = []
    bounds = [0.0, *edges, math.inf]
    for low, high in zip(bounds, bounds[1:]):
        mid = (low + high) / 2 if math.isfinite(high) else max(low * 2, f0 * BOOK_FAR[1])
        if total(mid) > 0:
            chance = None
            if smile is not None:
                upper = smile.prob_above(high) if math.isfinite(high) else 0.0
                chance = max(smile.prob_above(low) - upper, 0.0)
            zones.append(Zone(low if low > 0 else None, high if math.isfinite(high) else None, chance))
    chance_ahead = None if smile is None else sum(z.chance or 0.0 for z in zones)

    worst_price = worst_pnl = None
    if smile is not None and smile.t > 0:
        lo, hi = smile.quantile(WORST_WITHIN[0]), smile.quantile(WORST_WITHIN[1])
        candidates = sorted({lo, hi, *(x for x in [*xs, *strikes] if lo <= x <= hi)})
        values = [total(x) for x in candidates]
        i = min(range(len(candidates)), key=values.__getitem__)
        # the worst grid point, then the lowest point between its neighbours
        refined = _lowest(total, candidates[max(i - 1, 0)], candidates[min(i + 1, len(candidates) - 1)])
        worst_price = refined if total(refined) < values[i] else candidates[i]
        worst_pnl = total(worst_price)

    marked: dict[float, tuple[str, float | None]] = {}
    if smile is not None and smile.t > 0:
        for p in QUANTILES:
            marked[smile.quantile(p)] = ("quantile", p)
    marked.setdefault(f0, ("forward", None))
    for x in edges:
        marked.setdefault(x, ("edge", None))
    if worst_price is not None:
        marked[worst_price] = ("worst", None)    # shown as the worst even where it is also today's price
    rows = []
    for x in sorted(marked, reverse=True):
        kind, p = marked[x]
        pnls = each(x)
        rows.append(BookRow(kind, x, 100.0 * (x / f0 - 1), pnls, sum(pnls), p))

    pnl_now = sum(pos.evaluate(fwd, now, 0.0, now).pnl for _, pos, fwd in parts)
    return Book(coin=coin, horizon=horizon, forward=f0, keys=[k for k, _, _ in parts], pnl_now=pnl_now,
                rows=rows, zones=zones, chance_ahead=chance_ahead, worst_price=worst_price, worst_pnl=worst_pnl)
