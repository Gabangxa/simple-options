"""The volatility smile of one expiry, read from the chain, and what it implies.

Bybit quotes a mark implied volatility for every strike. Across strikes those
IVs form a curve, the smile (in crypto often a one-sided skew). This module
joins them into a smooth curve and uses it for two things:

* **How IV responds when the price moves**, for what-if scenarios. Three rules
  of thumb (Derman, "Regimes of Volatility", 1999) cover the usual choices:

  - ``skew``: each strike's IV moves along today's skew as the price moves
    ("sticky local volatility"). With puts priced above calls, a falling price
    lifts every strike's IV; with calls priced above puts, a rising one does.
  - ``strike``: each strike keeps its IV whatever the price does.
  - ``moneyness``: the smile slides with the price, so an option the same
    distance from the price has the same IV, and at-the-money IV stays put.

  All three are one formula: the new IV at strike K is today's IV at log
  moneyness ``ln(K/F) + shift * ln(F'/F)``, with shift +1, 0 or -1.

* **The chance the price ends above a level**, as the market prices it. Under
  Black-76 with a smile, P(F_T > x) is minus the slope of the call price across
  strikes, which is N(d2) less vega times the smile's slope at x. A single
  volatility for every strike gives only the N(d2) part.

The curve is a monotone cubic (Fritsch-Carlson) through the quoted IVs in log
moneyness. It passes through every quote, never overshoots between them, and
has a continuous slope, so the probabilities have no jumps. Beyond the last
listed strike on each side the IV is held flat. Bending a sloped smile flat
there implies a little negative probability in the outermost strike interval,
and small wiggles in the quotes themselves can do the same between strikes, so
``prob_above`` can rise slightly in places. Callers that add up intervals hold
it to a running minimum (``position.prob_of_profit``). Standard library only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Sequence

from .black76 import norm_cdf, norm_pdf
from .symbols import year_fraction

if TYPE_CHECKING:
    from .market import Expiry


class VolRule(str, Enum):
    SKEW = "skew"
    STRIKE = "strike"
    MONEYNESS = "moneyness"


_SHIFT = {VolRule.SKEW: 1.0, VolRule.STRIKE: 0.0, VolRule.MONEYNESS: -1.0}


def _pchip_slopes(xs: Sequence[float], ys: Sequence[float]) -> list[float]:
    """Fritsch-Carlson slopes at each node, zero at both ends.

    Zero end slopes join the curve smoothly to the flat extrapolation beyond the
    last strikes, so the smile's slope (and the probabilities built on it) stay
    continuous there too.
    """
    n = len(xs)
    if n < 3:
        return [0.0] * n
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    d = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    m = [0.0] * n
    for i in range(1, n - 1):
        if d[i - 1] * d[i] > 0:
            w1, w2 = 2 * h[i] + h[i - 1], h[i] + 2 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])
    return m


@dataclass(frozen=True)
class Smile:
    forward: float
    t: float                       # years to expiry
    ks: tuple[float, ...]          # log moneyness ln(K/F), ascending
    vols: tuple[float, ...]        # decimal IV at each node
    slopes: tuple[float, ...]      # dIV/dk at each node

    @classmethod
    def from_points(cls, forward: float, t: float, strikes: Sequence[float], vols: Sequence[float]) -> "Smile":
        if forward <= 0:
            raise ValueError("forward must be positive")
        pairs = sorted({math.log(k / forward): v for k, v in zip(strikes, vols) if k > 0 and v > 0}.items())
        if not pairs:
            raise ValueError("a smile needs at least one strike with a positive IV")
        ks = tuple(k for k, _ in pairs)
        vs = tuple(v for _, v in pairs)
        return cls(forward, max(t, 0.0), ks, vs, tuple(_pchip_slopes(ks, vs)))

    @classmethod
    def from_expiry(cls, expiry: "Expiry", now: datetime) -> "Smile | None":
        """The smile of one expiry of a chain, from out-of-the-money mark IVs.

        Puts below the forward and calls above it are the options the smile is
        usually read from; where one side has no IV the other stands in.
        None if no strike has an IV.
        """
        strikes, vols = [], []
        for row in expiry.rows:
            preferred, other = (row.put, row.call) if row.strike < expiry.forward else (row.call, row.put)
            for q in (preferred, other):
                if q is not None and q.mark_iv > 0:
                    strikes.append(row.strike)
                    vols.append(q.mark_iv)
                    break
        if not strikes:
            return None
        return cls.from_points(expiry.forward, year_fraction(expiry.expiry, now), strikes, vols)

    # ---- the curve ------------------------------------------------------

    def _at(self, k: float) -> tuple[float, float]:
        """IV and dIV/dk at log moneyness ``k``."""
        ks, vs, ms = self.ks, self.vols, self.slopes
        if k <= ks[0]:
            return vs[0], 0.0
        if k >= ks[-1]:
            return vs[-1], 0.0
        lo, hi = 0, len(ks) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if ks[mid] <= k:
                lo = mid
            else:
                hi = mid
        h = ks[hi] - ks[lo]
        s = (k - ks[lo]) / h
        s2, s3 = s * s, s * s * s
        y0, y1, m0, m1 = vs[lo], vs[hi], ms[lo], ms[hi]
        value = (2 * s3 - 3 * s2 + 1) * y0 + (s3 - 2 * s2 + s) * h * m0 + (-2 * s3 + 3 * s2) * y1 + (s3 - s2) * h * m1
        slope = ((6 * s2 - 6 * s) * y0 + (3 * s2 - 4 * s + 1) * h * m0
                 + (-6 * s2 + 6 * s) * y1 + (3 * s2 - 2 * s) * h * m1) / h
        return value, slope

    def iv(self, strike: float) -> float:
        return self._at(math.log(strike / self.forward))[0]

    def iv_after_move(self, strike: float, new_forward: float, rule: VolRule | str) -> float:
        """The IV at ``strike`` once the forward has moved to ``new_forward``, under ``rule``."""
        k = math.log(strike / self.forward) + _SHIFT[VolRule(rule)] * math.log(new_forward / self.forward)
        return self._at(k)[0]

    # ---- what the market prices -----------------------------------------

    def prob_above(self, x: float) -> float:
        """The market's chance that the price at expiry ends above ``x``, skew included."""
        if x <= 0:
            return 1.0
        if self.t <= 0:
            return 1.0 if self.forward > x else 0.0
        k = math.log(x / self.forward)
        vol, dvol_dk = self._at(k)
        sd = vol * math.sqrt(self.t)
        d1 = (-k + 0.5 * sd * sd) / sd
        d2 = d1 - sd
        vega = self.forward * norm_pdf(d1) * math.sqrt(self.t)     # per unit of volatility
        p = norm_cdf(d2) - vega * dvol_dk / x                     # dIV/dK = dIV/dk / K
        return min(max(p, 0.0), 1.0)

    def prob_between(self, low: float, high: float) -> float:
        return max(self.prob_above(low) - self.prob_above(high), 0.0)

    def quantile(self, chance_below: float) -> float:
        """The price the market gives a ``chance_below`` chance of ending below, by bisection."""
        lo, hi = self.forward * 1e-3, self.forward * 1e3
        for _ in range(100):
            mid = math.sqrt(lo * hi)
            if 1.0 - self.prob_above(mid) < chance_below:
                lo = mid
            else:
                hi = mid
            if hi / lo < 1 + 1e-9:
                break
        return math.sqrt(lo * hi)
