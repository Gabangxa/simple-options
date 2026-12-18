from datetime import datetime, timedelta, timezone

import pytest

from simple_options import OptionType, price
from simple_options.outlook import MAX_DECAY_ROWS, QUANTILES, book_outlook, position_outlook
from simple_options.position import FeeSchedule, Leg, Position
from simple_options.smile import Smile, VolRule

NOW = datetime(2026, 12, 18, 11, 30, tzinfo=timezone.utc)
F = 64.0


def held(legs, days=6.85, forward=F, iv=0.7, skew=0.0, fees=True, smile=True, paid_more=1.0):
    """A position held on an expiry ``days`` away, bought at today's prices times ``paid_more``.

    ``skew`` tilts the smile: IV rises by that much per unit of log moneyness below the forward.
    """
    expiry = NOW + timedelta(days=days)
    t = days / 365
    strikes = [forward * m for m in (0.5, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.8)]
    vols = [iv - skew * (k / forward - 1) for k in strikes]
    curve = Smile.from_points(forward, t, strikes, vols) if smile else None
    built = []
    for kind, strike, side, qty in legs:
        k = OptionType.parse(kind)
        vol = curve.iv(strike) if curve else iv
        cost = price(forward, strike, t, vol, k) * (paid_more if side == 1 else 1.0)
        built.append(Leg(k, strike, expiry, qty, side, cost, vol))
    schedule = FeeSchedule.bybit("HYPE", expiry) if fees else None
    return Position(built, schedule, index=forward, smile=curve, vol_rule=VolRule.SKEW), forward


def put_spread(**kw):
    """Bought 8 x 60 put, sold 8 x 52 put: the shape of a bearish debit spread, bought dearer than today."""
    return held([("P", 60.0, 1, 8.0), ("P", 52.0, -1, 8.0)], paid_more=2.5, **kw)


def by_kind(outlook, kind):
    return [lv for lv in outlook.levels if lv.kind == kind]


def test_a_put_spread_needs_the_price_below_its_break_even_and_says_how_likely_that_is():
    pos, fwd = put_spread(skew=0.4)
    o = position_outlook(pos, fwd, NOW)
    [be] = by_kind(o, "breakeven")
    assert be.price == pytest.approx(pos.breakevens()[0])
    assert be.side == "below"
    assert pos.smile is not None
    assert be.chance == pytest.approx(1 - pos.smile.prob_above(be.price))
    assert be.chance == pytest.approx(o.chance_of_profit)
    assert be.pnl == pytest.approx(0.0, abs=1e-6)
    assert be.move_pct == pytest.approx(100 * (be.price / fwd - 1))
    # the most it can make starts at the strike sold, the most it can lose at the strike bought
    [best] = by_kind(o, "most_gain")
    [worst] = by_kind(o, "most_loss")
    assert (best.price, best.side, worst.price, worst.side) == (52.0, "below", 60.0, "below")
    assert worst.pnl == pytest.approx(-o.max_loss)
    assert best.chance < be.chance < worst.chance
    assert [lv.price for lv in o.levels] == sorted((lv.price for lv in o.levels), reverse=True)


def test_the_price_that_gives_todays_result_at_expiry():
    pos, fwd = put_spread()
    o = position_outlook(pos, fwd, NOW)
    [today] = by_kind(o, "today")
    assert today.pnl == pytest.approx(o.pnl_now)
    assert pos.payoff_at_expiry(today.price) == pytest.approx(o.pnl_now)
    # it was bought dearer than today's price, so it is behind, and only a fall brings it back
    assert o.pnl_now < 0 and today.price < fwd


def test_a_profit_alert_level_is_where_the_expiry_result_reaches_it():
    pos, fwd = put_spread()
    target = pos.net_premium     # +100% of what was paid
    o = position_outlook(pos, fwd, NOW, profit_target=target)
    [alert] = by_kind(o, "profit_alert")
    assert pos.payoff_at_expiry(alert.price) == pytest.approx(target)
    beyond = position_outlook(pos, fwd, NOW, profit_target=10 * pos.net_premium)
    assert by_kind(beyond, "profit_alert") == []


def test_a_straddle_has_a_break_even_on_each_side_and_no_single_worst_price():
    pos, fwd = held([("C", 64.0, 1, 1.0), ("P", 64.0, 1, 1.0)], paid_more=1.2)
    o = position_outlook(pos, fwd, NOW)
    low, high = sorted(by_kind(o, "breakeven"), key=lambda lv: lv.price)
    assert (low.side, high.side) == ("below", "above")
    assert low.chance + high.chance == pytest.approx(o.chance_of_profit)
    assert by_kind(o, "most_loss") == [] and by_kind(o, "most_gain") == []


def test_a_butterfly_makes_money_between_its_break_evens_and_names_no_one_side_for_its_best():
    pos, fwd = held([("C", 60.0, 1, 1.0), ("C", 64.0, -1, 2.0), ("C", 68.0, 1, 1.0)])
    o = position_outlook(pos, fwd, NOW)
    high, low = by_kind(o, "breakeven")
    assert (high.side, low.side) == ("below", "above")
    # past the far wing it loses again, so "it ends above the lower break-even" is not a chance of profit
    assert high.chance is None and low.chance is None
    assert not by_kind(o, "most_gain") and not by_kind(o, "most_loss")
    assert 0 < o.chance_of_profit < 1


def test_a_position_all_but_worthless_has_no_price_that_keeps_its_result():
    bought, fwd = held([("C", 200.0, 1, 8.0)], days=1.0)
    # bought for 0.5 each when it had weeks to run, worth nothing now
    leg = bought.legs[0]
    pos = Position([Leg(leg.option_type, leg.strike, leg.expiry, leg.quantity, leg.side, 0.5, leg.iv)], bought.fees,
                   index=fwd, smile=bought.smile, vol_rule=VolRule.SKEW)
    o = position_outlook(pos, fwd, NOW)
    assert o.pnl_now == pytest.approx(-o.max_loss, abs=1e-3 * o.max_loss)
    # every price up to far above the strike gives the same result: no one price to show
    assert all(row.hold == [] for row in o.decay)


def test_a_result_reached_over_a_run_of_prices_is_given_once():
    # two call spreads, 60 to 70 and 80 to 90: between 70 and 80 the result is the same
    pos, _ = held([("C", 60.0, 1, 1.0), ("C", 70.0, -1, 1.0), ("C", 80.0, 1, 1.0), ("C", 90.0, -1, 1.0)], fees=False)
    plateau = pos.payoff_at_expiry(75.0)
    assert len(pos.prices_at_expiry(plateau)) <= 2


def test_the_markets_range_reads_its_chances_off_the_smile():
    pos, fwd = put_spread(skew=0.4)
    o = position_outlook(pos, fwd, NOW)
    assert [q.chance_below for q in o.market_range] == list(QUANTILES)
    prices = [q.price for q in o.market_range]
    assert prices == sorted(prices)
    assert pos.smile is not None
    for q in o.market_range:
        assert 1 - pos.smile.prob_above(q.price) == pytest.approx(q.chance_below, abs=1e-6)


def test_without_a_smile_there_are_no_chances_to_give():
    pos, fwd = put_spread(smile=False)
    o = position_outlook(pos, fwd, NOW)
    assert o.chance_of_profit is None and o.market_range == []
    assert o.levels and all(lv.chance is None for lv in o.levels)


def test_decay_runs_a_day_at_a_time_to_expiry():
    pos, fwd = put_spread()
    o = position_outlook(pos, fwd, NOW)
    rows = o.decay
    assert [r.at for r in rows[:-1]] == [NOW + timedelta(days=d) for d in range(len(rows) - 1)]
    assert len(rows) == 8 and rows[-1].at_expiry and rows[-1].at == pos.expiry
    assert rows[-1].breakevens == pytest.approx(pos.breakevens())
    # today's row holds today's result at today's price
    assert rows[0].hold == [pytest.approx(fwd)]
    assert rows[0].pnl_unchanged == pytest.approx(o.pnl_now)
    for r in rows:
        for x in r.breakevens:
            assert pos.pnl(x, r.at) == pytest.approx(0.0, abs=1e-6)
        for x in r.hold:
            assert pos.pnl(x, r.at) == pytest.approx(o.pnl_now, abs=1e-6)
    # out of the money, the spread loses value every day the price stands still
    unchanged = [r.pnl_unchanged for r in rows]
    assert unchanged == sorted(unchanged, reverse=True)
    assert unchanged[-1] == pytest.approx(-o.max_loss)
    # and the price it needs to stand still walks down toward the strike bought
    holds = [r.hold[0] for r in rows]
    assert holds == sorted(holds, reverse=True) and holds[-1] < 60.0


def test_a_long_dated_expiry_is_shown_a_few_days_apart():
    pos, fwd = held([("C", 70.0, 1, 1.0)], days=41.85)
    rows = position_outlook(pos, fwd, NOW).decay
    assert len(rows) <= MAX_DECAY_ROWS + 1
    gaps = {(b.at - a.at) for a, b in zip(rows, rows[1:-1])}
    assert gaps == {timedelta(days=5)}


def test_hours_from_expiry_only_the_expiry_row_is_left():
    pos, fwd = put_spread(days=0.03)
    rows = position_outlook(pos, fwd, NOW).decay
    assert len(rows) == 1 and rows[0].at_expiry


# ---- everything held in one coin ----------------------------------------------

def test_a_book_of_one_position_is_its_result_on_its_expiry():
    pos, fwd = put_spread()
    b = book_outlook("HYPE", [("HYPE-25DEC26", pos, fwd)], NOW)
    assert b.horizon == pos.expiry and b.keys == ["HYPE-25DEC26"]
    for row in b.rows:
        assert row.total == pytest.approx(pos.payoff_at_expiry(row.price))
    [zone] = b.zones
    assert zone.low is None and zone.high == pytest.approx(pos.breakevens()[0])
    assert b.chance_ahead == pytest.approx(position_outlook(pos, fwd, NOW).chance_of_profit, abs=1e-9)


def test_a_book_across_expiries_values_the_later_one_on_the_first_date():
    spread, fwd = put_spread()
    call, call_fwd = held([("C", 66.0, 1, 8.0)], days=41.85, forward=64.2)
    b = book_outlook("HYPE", [("HYPE-29JAN27", call, call_fwd), ("HYPE-25DEC26", spread, fwd)], NOW)
    assert b.keys == ["HYPE-25DEC26", "HYPE-29JAN27"] and b.horizon == spread.expiry
    for row in b.rows:
        # the later expiry's price moves with the first's, in proportion to their forwards
        assert row.pnls == pytest.approx([spread.payoff_at_expiry(row.price),
                                          call.pnl(row.price * call_fwd / fwd, spread.expiry)])
        assert row.total == pytest.approx(sum(row.pnls))
    for row in b.rows:
        if row.kind == "edge":
            assert row.total == pytest.approx(0.0, abs=1e-6)
    # a bearish spread with a bullish call: ahead on a big move either way, behind in between
    assert len(b.zones) >= 2 and b.zones[-1].high is None
    assert b.chance_ahead == pytest.approx(sum(z.chance for z in b.zones))
    # the worst is looked for across the market's likely range, so no likely price shown is worse
    [worst] = [r for r in b.rows if r.kind == "worst"]
    assert worst.total == pytest.approx(b.worst_pnl)
    assert b.worst_pnl <= min(r.total for r in b.rows if r.kind in ("quantile", "forward"))
    assert b.pnl_now == pytest.approx(spread.evaluate(fwd, NOW, 0.0, NOW).pnl + call.evaluate(call_fwd, NOW, 0.0, NOW).pnl)


def test_a_book_needs_a_position():
    with pytest.raises(ValueError):
        book_outlook("HYPE", [], NOW)


def test_a_book_finds_a_zone_far_below_the_price():
    deep_put, fwd = held([("P", 10.0, 1, 50.0)], paid_more=1.0)
    call, call_fwd = held([("C", 64.0, 1, 1.0)], days=41.85)
    b = book_outlook("HYPE", [("HYPE-25DEC26", deep_put, fwd), ("HYPE-29JAN27", call, call_fwd)], NOW)
    assert b.zones[0].low is None and b.zones[0].high is not None and b.zones[0].high < 10.0
    assert b.zones[-1].high is None


def test_a_books_worst_price_lies_between_scan_points():
    straddle, fwd = held([("C", 64.0, 1, 1.0), ("P", 64.0, 1, 1.0)])
    later, later_fwd = held([("C", 66.0, 1, 1.0)], days=41.85)
    b = book_outlook("HYPE", [("A", straddle, fwd), ("B", later, later_fwd)], NOW)
    near = [b.worst_price * (1 + d) for d in (-0.004, -0.001, 0.001, 0.004)]
    total = lambda x: straddle.pnl(x, straddle.expiry) + later.pnl(x * later_fwd / fwd, straddle.expiry)
    assert all(total(x) >= b.worst_pnl - 1e-9 for x in near)
