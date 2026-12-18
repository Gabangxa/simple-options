"""Trade finder: the long-premium trades that best fit your view of the price at expiry.

A view is a range: "on this expiry date the price will be between ``low`` and
``high``". It is read as an 80% range of a lognormal distribution, so a narrow
range says you are sure and a wide one says you are not.

Every single call and put, call and put debit spread, straddle and strangle in
that expiry is priced as you would trade it (ask to buy and bid to sell, or the
mark), with Bybit's fees, and scored by its expected profit under your view per
unit of the most it can lose. The best of each kind is returned, with its
chance of profit under your view and under the market's smile.

At expiry an option position's payoff, fees included, is a straight line
between a few kink points (the strikes, and where each leg's settlement fee
switches from its price cap to its index cap). That makes break-evens, the most
it can lose and gain, and its expectation under a lognormal view exact, with no
grid: the finder can score thousands of candidates quickly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .black76 import OptionType, norm_cdf
from .market import Chain, Expiry, Quote
from .position import FeeSchedule, Leg, Position, PositionError, prob_of_profit
from .smile import Smile
from .symbols import year_fraction

# An 80% range spans this many standard deviations on each side of the median.
Z80 = 1.2815515655446004
# A range of one price is read as about +/-0.6%, so a view is never a single point.
MIN_VIEW_SD = 0.005
# Options this far out of or into the money are left out: they add candidates, not ideas.
MIN_ABS_DELTA, MAX_ABS_DELTA = 0.02, 0.98

KINDS = ("call", "put", "call_spread", "put_spread", "straddle", "strangle")


@dataclass(frozen=True)
class View:
    low: float
    high: float

    def __post_init__(self) -> None:
        if not (0 < self.low <= self.high and math.isfinite(self.high)):
            raise ValueError("A view needs a low price above zero and a high price at or above it.")

    @property
    def median(self) -> float:
        return math.sqrt(self.low * self.high)

    @property
    def sd(self) -> float:
        """Standard deviation of the log price at expiry."""
        return max(math.log(self.high / self.low) / (2 * Z80), MIN_VIEW_SD)

    def _z(self, x: float) -> float:
        return math.log(x / self.median) / self.sd

    def below(self, x: float) -> float:
        if x <= 0:
            return 0.0
        if not math.isfinite(x):
            return 1.0
        return norm_cdf(self._z(x))

    def above(self, x: float) -> float:
        return 1.0 - self.below(x)

    def _price_below(self, x: float) -> float:
        """E[S; S < x] for the lognormal view."""
        if x <= 0:
            return 0.0
        mean = self.median * math.exp(0.5 * self.sd ** 2)
        if not math.isfinite(x):
            return mean
        return mean * norm_cdf(self._z(x) - self.sd)

    def expect_line(self, a: float, b: float, x0: float, x1: float) -> float:
        """E[(a + b S); x0 < S < x1]: a straight-line payoff over one price interval."""
        return a * (self.below(x1) - self.below(x0)) + b * (self._price_below(x1) - self._price_below(x0))


@dataclass
class Idea:
    kind: str
    title: str
    legs: list[dict]                     # symbol, side, quantity: what the builder takes
    net_premium: float
    entry_fees: float
    max_loss: float
    max_gain: float | None               # None means unlimited
    breakevens: list[float]
    expected_pnl: float                  # under your view, after fees
    expected_return: float               # expected_pnl / max_loss
    chance_view: float = 0.0             # of ending in profit, under your view
    chance_market: float | None = None   # the same, under the market's smile


@dataclass
class Found:
    coin: str
    expiry_code: str
    expiry: str
    days: float
    forward: float
    low: float
    high: float
    median: float
    market_chance_in_range: float | None     # what the market's smile gives your range
    market_range: list[float] | None         # the market's own 80% range, from its smile
    considered: int
    ideas: list[Idea] = field(default_factory=list)


@dataclass
class _Option:
    quote: Quote
    strike: float
    kind: OptionType
    buy: float | None      # price to buy at, None if there is none
    sell: float | None     # price to sell at


def _options(expiry: Expiry, price_at: str) -> tuple[list[_Option], list[_Option]]:
    """Calls and puts of one expiry the finder may use, each sorted by strike."""
    calls, puts = [], []
    for row in expiry.rows:
        for q, kind, out in ((row.call, OptionType.CALL, calls), (row.put, OptionType.PUT, puts)):
            if q is None or q.mark_iv <= 0 or not (MIN_ABS_DELTA <= abs(q.delta) <= MAX_ABS_DELTA):
                continue
            if price_at == "mark":
                buy = sell = q.mark if q.mark > 0 else None
            else:
                buy = q.ask if q.ask > 0 else None
                sell = q.bid if q.bid > 0 else None
            out.append(_Option(q, row.strike, kind, buy, sell))
    return calls, puts


def _kinks(position: Position) -> list[float]:
    """Prices where the expiry payoff, fees included, can change slope."""
    points = set(position.strikes)
    fees = position.fees
    if position.fees_on and fees.charge_delivery and fees.delivery_rate > 0:
        cap, rate = fees.delivery_cap, fees.delivery_rate
        for leg in position.legs:
            # where delivery_rate x S equals delivery_cap x intrinsic
            if leg.option_type is OptionType.CALL:
                points.add(cap * leg.strike / (cap - rate))
            else:
                points.add(cap * leg.strike / (cap + rate))
    return sorted(points)


@dataclass
class _Shape:
    """The expiry payoff as straight lines between kink points."""
    xs: list[float]          # 0, the kinks, and a far point; the last line runs on past it
    ys: list[float]
    tail_slope: float

    @classmethod
    def of(cls, position: Position) -> "_Shape":
        kinks = _kinks(position)
        far = max(position.strikes) * 5      # as far as Position.breakevens scans
        xs = [0.0, *kinks, far]
        ys = [position.payoff_at_expiry(max(x, 1e-9)) for x in xs]
        tail = (position.payoff_at_expiry(far * 2) - ys[-1]) / far
        return cls(xs, ys, tail)

    def breakevens(self) -> list[float]:
        found = []
        for (x0, y0), (x1, y1) in zip(zip(self.xs, self.ys), zip(self.xs[1:], self.ys[1:])):
            if y0 == 0 and x0 > 0:
                found.append(x0)
            elif y0 * y1 < 0:
                found.append(x0 + (x1 - x0) * (-y0) / (y1 - y0))
        if self.ys[-1] == 0:
            found.append(self.xs[-1])
        elif self.ys[-1] < 0 < self.tail_slope:
            found.append(self.xs[-1] - self.ys[-1] / self.tail_slope)
        return found

    def worst(self) -> float:
        return min(self.ys)

    def best(self) -> float | None:
        return None if self.tail_slope > 1e-12 else max(self.ys)

    def expectation(self, view: View) -> float:
        total = 0.0
        for (x0, y0), (x1, y1) in zip(zip(self.xs, self.ys), zip(self.xs[1:], self.ys[1:])):
            b = (y1 - y0) / (x1 - x0)
            total += view.expect_line(y0 - b * x0, b, x0, x1)
        x_end, y_end = self.xs[-1], self.ys[-1]
        return total + view.expect_line(y_end - self.tail_slope * x_end, self.tail_slope, x_end, math.inf)


def _legs(expiry: datetime, parts: list[tuple[_Option, int]]) -> list[Leg]:
    """One contract of each part, bought at its buy price or sold at its sell price; [] if one has none."""
    legs = []
    for opt, side in parts:
        entry = opt.buy if side == 1 else opt.sell
        if entry is None:
            return []
        legs.append(Leg(opt.kind, opt.strike, expiry, 1.0, side, entry, opt.quote.mark_iv, opt.quote.symbol))
    return legs


def _candidates(calls: list[_Option], puts: list[_Option]):
    """(kind, title, legs) for every long-premium shape the finder knows."""
    def k(x: float) -> str:
        return f"{x:,.8f}".rstrip("0").rstrip(".")

    for c in calls:
        yield "call", f"Buy the {k(c.strike)} call", [(c, 1)]
    for p in puts:
        yield "put", f"Buy the {k(p.strike)} put", [(p, 1)]
    for i, lo in enumerate(calls):
        for hi in calls[i + 1:]:
            yield "call_spread", f"Buy the {k(lo.strike)} call, sell the {k(hi.strike)} call", [(lo, 1), (hi, -1)]
    for i, lo in enumerate(puts):
        for hi in puts[i + 1:]:
            yield "put_spread", f"Buy the {k(hi.strike)} put, sell the {k(lo.strike)} put", [(hi, 1), (lo, -1)]
    by_strike = {p.strike: p for p in puts}
    for c in calls:
        p = by_strike.get(c.strike)
        if p is not None:
            yield "straddle", f"Buy the {k(c.strike)} call and put", [(c, 1), (p, 1)]
    for p in puts:
        for c in calls:
            if c.strike > p.strike:
                yield "strangle", f"Buy the {k(p.strike)} put and the {k(c.strike)} call", [(p, 1), (c, 1)]


def find_trades(
    chain: Chain, expiry_code: str, view: View, price_at: str = "market", fee_rate: float | None = 0.0003,
) -> Found:
    """The best trade of each kind for ``view`` in the expiry ``expiry_code``.

    ``fee_rate`` is Bybit's option trading fee rate as a decimal; None leaves fees out.
    Raises KeyError if the chain has no such expiry.
    """
    expiry = next((e for e in chain.expiries if e.code == expiry_code), None)
    if expiry is None:
        raise KeyError(expiry_code)
    smile = Smile.from_expiry(expiry, chain.as_of)
    calls, puts = _options(expiry, price_at)
    fees = FeeSchedule.bybit(chain.coin, expiry.expiry, fee_rate) if fee_rate is not None else None

    best: dict[str, tuple[float, Idea, Position, _Shape]] = {}
    considered = 0
    for kind, title, parts in _candidates(calls, puts):
        legs = _legs(expiry.expiry, parts)
        if not legs:
            continue
        try:
            position = Position(legs, fees, index=expiry.forward, smile=smile)
        except PositionError:
            continue      # pays nothing up front, so it is not a long-premium trade
        considered += 1
        shape = _Shape.of(position)
        max_loss = -shape.worst()
        max_gain = shape.best()
        if max_loss <= 0 or (max_gain is not None and max_gain <= 0):
            continue      # cannot lose (a mispriced quote) or cannot win after costs
        ev = shape.expectation(view)
        score = ev / max_loss
        if kind not in best or score > best[kind][0]:
            idea = Idea(
                kind=kind, title=title,
                legs=[{"symbol": l.symbol, "side": "buy" if l.side == 1 else "sell", "quantity": l.quantity}
                      for l in legs],
                net_premium=position.net_premium, entry_fees=position.entry_fees,
                max_loss=max_loss, max_gain=max_gain, breakevens=shape.breakevens(),
                expected_pnl=ev, expected_return=score,
            )
            best[kind] = (score, idea, position, shape)

    t = year_fraction(expiry.expiry, chain.as_of)
    ideas = []
    for score, idea, position, shape in sorted(best.values(), key=lambda b: b[0], reverse=True):
        payoff = position.payoff_at_expiry
        idea.chance_view = prob_of_profit(payoff, idea.breakevens, view.above)
        if smile is not None and t > 0:
            idea.chance_market = prob_of_profit(payoff, idea.breakevens, smile.prob_above)
        ideas.append(idea)

    in_range = market_range = None
    if smile is not None and t > 0:
        in_range = smile.prob_between(view.low, view.high)
        market_range = [smile.quantile(0.1), smile.quantile(0.9)]
    return Found(
        coin=chain.coin, expiry_code=expiry.code, expiry=expiry.expiry.isoformat(), days=expiry.days,
        forward=expiry.forward, low=view.low, high=view.high, median=view.median,
        market_chance_in_range=in_range, market_range=market_range, considered=considered, ideas=ideas,
    )
