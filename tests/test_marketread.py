import math
from datetime import date, datetime, timedelta, timezone

import pytest

from simple_options import OptionType, greeks, year_fraction
from simple_options.deribit import DeribitError, DeribitSource, VenueInterest, parse_name
from simple_options.market import BybitSource, PerpCrowd, PerpTicker, Reading, build_chain, parse_ticker
from simple_options.marketread import (
    StrikeInterest,
    change_pct,
    iv_at_delta,
    lookback_days,
    max_pain,
    read_crowd,
    read_benchmark,
    read_expiry,
    read_price,
    read_vol_index,
    skew_tag,
    vol_tag,
)

NOW = datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc)
EXPIRY = datetime(2027, 1, 29, 8, tzinfo=timezone.utc)     # 53 days on
F = 100_000.0
STRIKES = range(60_000, 162_500, 2_500)


def chain_with(iv_at, oi=lambda k, kind: 0.0):
    """One expiry priced at ``iv_at(strike)``, with Bybit's deltas, and ``oi`` open contracts at each option."""
    t = year_fraction(EXPIRY, NOW)
    rows = []
    for k in STRIKES:
        for kind in (OptionType.CALL, OptionType.PUT):
            iv = iv_at(k)
            g = greeks(F, k, t, iv, kind)
            rows.append({
                "symbol": f"BTC-29JAN27-{k}-{kind.value}-USDT", "bid1Price": g.price * 0.99, "ask1Price": g.price * 1.01,
                "markPrice": g.price, "markIv": iv, "underlyingPrice": F, "delta": g.delta, "gamma": g.gamma,
                "vega": g.vega, "theta": g.theta, "openInterest": oi(k, kind),
            })
    return build_chain("BTC", "live", rows, {}, NOW)


def steady_closes(vol: float, count: int = 91) -> list[float]:
    """Daily closes that move by the same amount every day, so their realized volatility is ``vol``."""
    step = vol / math.sqrt(365)
    return [100 * math.exp(step * i) for i in range(count)]


# ---- volatility --------------------------------------------------------------

@pytest.mark.parametrize("ratio, tag", [(0.85, "cheap"), (0.9, "usual"), (1.1, "usual"), (1.2, "usual"),
                                        (1.25, "rich"), (None, None)])
def test_volatility_is_cheap_usual_or_rich_against_past_moves(ratio, tag):
    assert vol_tag(ratio) == tag


def test_each_expiry_is_compared_with_as_many_past_days_as_it_has_left():
    assert [lookback_days(d) for d in (0.3, 6.6, 7.4, 53.0, 120.0)] == [7, 7, 7, 53, 90]


def test_an_expiry_priced_above_what_the_price_has_been_doing_reads_rich():
    chain = chain_with(lambda k: 0.5)
    read = read_expiry(chain.expiries[0], NOW, steady_closes(0.4), [])
    assert read.lookback_days == 53
    assert read.atm_iv == pytest.approx(0.5)
    assert read.realized_vol == pytest.approx(0.4)
    assert read.iv_to_realized == pytest.approx(1.25)
    assert read.vol_tag == "rich"
    assert read_expiry(chain.expiries[0], NOW, steady_closes(0.6), []).vol_tag == "cheap"


def test_without_past_prices_volatility_has_no_verdict():
    read = read_expiry(chain_with(lambda k: 0.5).expiries[0], NOW, None, [])
    assert read.atm_iv == pytest.approx(0.5)
    assert read.realized_vol is None and read.vol_tag is None


# ---- skew --------------------------------------------------------------------

def test_iv_at_delta_reads_straight_across_between_quotes():
    assert iv_at_delta([(0.3, 0.5), (0.2, 0.6)], 0.25) == pytest.approx(0.55)
    assert iv_at_delta([(0.3, 0.5), (0.4, 0.6)], 0.25) is None      # nothing on the far side of 0.25


def test_a_flat_smile_has_no_skew_and_no_butterfly():
    read = read_expiry(chain_with(lambda k: 0.5).expiries[0], NOW, None, [])
    assert read.risk_reversal_points == pytest.approx(0.0, abs=1e-9)
    assert read.butterfly_points == pytest.approx(0.0, abs=1e-9)
    assert read.skew_tag == "balanced"


def test_skew_says_which_side_costs_more():
    puts_dearer = read_expiry(chain_with(lambda k: 0.5 - 0.2 * math.log(k / F)).expiries[0], NOW, None, [])
    assert puts_dearer.put_25d_iv > puts_dearer.call_25d_iv
    assert puts_dearer.risk_reversal_points == pytest.approx(
        (puts_dearer.call_25d_iv - puts_dearer.put_25d_iv) * 100)
    assert puts_dearer.risk_reversal_points < -1 and puts_dearer.skew_tag == "puts"
    calls_dearer = read_expiry(chain_with(lambda k: 0.5 + 0.2 * math.log(k / F)).expiries[0], NOW, None, [])
    assert calls_dearer.skew_tag == "calls"


def test_a_smile_prices_both_tails_above_the_middle():
    read = read_expiry(chain_with(lambda k: 0.5 + 0.8 * math.log(k / F) ** 2).expiries[0], NOW, None, [])
    assert read.butterfly_points > 1


@pytest.mark.parametrize("points, tag", [(-1.0, "puts"), (-0.99, "balanced"), (0.99, "balanced"), (1.0, "calls")])
def test_calls_and_puts_within_a_vol_point_are_balanced(points, tag):
    assert skew_tag(points) == tag


# ---- positioning -------------------------------------------------------------

def held(strike, calls=0.0, puts=0.0):
    return StrikeInterest(strike, calls, puts, 0.0, 0.0, listed=True)


def test_max_pain_is_where_open_options_pay_their_holders_least():
    strikes = [held(90, puts=30), held(100, calls=10, puts=5), held(110, calls=20)]
    # settling at 90 pays 5 x 10 = 50; at 100 nothing; at 110 calls 10 x 10 = 100 and puts 0
    assert max_pain(strikes) == 100
    assert max_pain([held(90), held(100)]) is None


def test_open_contracts_add_up_across_both_exchanges():
    def bybit_oi(k, kind):
        return {(100_000, OptionType.CALL): 12.0, (95_000, OptionType.PUT): 8.0}.get((k, kind), 0.0)
    expiry = chain_with(lambda k: 0.5, bybit_oi).expiries[0]
    on_the_day = date(2027, 1, 29)
    deribit = [
        VenueInterest("BTC", on_the_day, 100_000, OptionType.CALL, 30.0),
        VenueInterest("BTC", on_the_day, 90_000, OptionType.PUT, 50.0),
        VenueInterest("BTC", on_the_day, 101_000, OptionType.CALL, 7.0),      # a strike Bybit does not list
        VenueInterest("BTC", date(2027, 2, 26), 100_000, OptionType.CALL, 99.0),  # another date
    ]
    read = read_expiry(expiry, NOW, None, deribit)
    by_strike = {s.strike: s for s in read.strikes}
    assert by_strike[100_000].calls == 42 and by_strike[100_000].deribit_calls == 30
    assert by_strike[101_000].listed is False and by_strike[101_000].calls == 7
    assert by_strike[100_000].listed is True
    assert [s.strike for s in read.strikes] == sorted(by_strike)
    assert read.call_oi == 49 and read.put_oi == 58 and read.deribit_oi == 87
    assert read.put_call == pytest.approx(58 / 49)
    assert read.most_calls == 100_000 and read.most_puts == 90_000
    assert read.on_deribit is True
    assert read_expiry(expiry, NOW, None, []).on_deribit is False


def test_no_open_contracts_means_no_positioning_verdicts():
    read = read_expiry(chain_with(lambda k: 0.5).expiries[0], NOW, None, [])
    assert read.call_oi == 0 and read.put_call is None
    assert read.max_pain is None and read.most_calls is None and read.most_puts is None


# ---- the volatility index ----------------------------------------------------

def test_the_volatility_index_is_placed_within_its_past_year():
    read = read_vol_index([40.0, 60.0, 50.0, 70.0, 55.0])
    assert (read.value, read.low, read.high, read.days) == (55.0, 40.0, 70.0, 5)
    assert read.percentile == pytest.approx(60.0)      # 40, 50 and 55 are at or below 55
    assert read_vol_index([]) is None


# ---- the crowd on the perpetual ----------------------------------------------

def crowd(funding, long_share=(), interest=()):
    return PerpCrowd("BTC", "BTCUSDT", "live", list(funding), list(long_share), list(interest))


def every(hours, count, value, end=NOW):
    return [Reading(end - timedelta(hours=hours * n), value) for n in range(count)][::-1]


def test_funding_is_given_as_a_yearly_rate():
    read = read_crowd(crowd(every(8, 21, 0.0001)))
    assert read.funding_hours == 8
    assert read.funding_annual == pytest.approx(0.0001 * 3 * 365)
    assert read.funding_week_annual == pytest.approx(0.0001 * 3 * 365)
    hourly = read_crowd(crowd(every(1, 200, 0.00002)))
    assert hourly.funding_annual == pytest.approx(0.00002 * 24 * 365)
    assert hourly.funding_week_annual == pytest.approx(0.00002 * 24 * 365)


def test_a_change_of_funding_interval_during_the_week_is_counted_right():
    # four days at 8 hours, then three days at 4 hours, the same yearly rate throughout
    early = every(8, 12, 0.0002, end=NOW - timedelta(days=3))
    late = every(4, 18, 0.0001)
    read = read_crowd(crowd(early + late))
    assert read.funding_hours == 4
    assert read.funding_week_annual == pytest.approx(0.0001 * 6 * 365)


def test_less_than_a_week_of_funding_gives_no_weekly_rate():
    assert read_crowd(crowd(every(8, 20, 0.0001))).funding_week_annual is None
    assert read_crowd(crowd([])).funding_annual is None


def test_positioning_is_compared_with_a_week_earlier():
    days = [Reading(NOW - timedelta(days=n), 0.5 + n / 100) for n in range(8)][::-1]
    read = read_crowd(crowd([], days, days))
    assert read.long_share == pytest.approx(0.5) and read.long_share_before == pytest.approx(0.57)
    assert read.open_interest_before == pytest.approx(0.57)
    assert read_crowd(crowd([], days[-3:])).long_share_before is None


# ---- reading Bybit's perpetual ------------------------------------------------

def millis(when):
    return int(when.timestamp() * 1000)


def test_bybit_crowd_readings_come_back_oldest_first(fake_bybit):
    url, state = fake_bybit
    ok = {"retCode": 0, "retMsg": "OK"}
    state["routes"] = {
        "/v5/market/funding/history": {**ok, "result": {"list": [
            {"fundingRate": str(0.0001 * n), "fundingRateTimestamp": str(millis(NOW - timedelta(hours=8 * n)))}
            for n in range(3)]}},
        "/v5/market/account-ratio": {**ok, "result": {"list": [
            {"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": str(millis(NOW))},
            {"buyRatio": "0.7", "sellRatio": "0.3", "timestamp": str(millis(NOW - timedelta(days=1)))}]}},
        "/v5/market/open-interest": {**ok, "result": {"list": [
            {"openInterest": "1000", "timestamp": str(millis(NOW))}]}},
    }
    got = BybitSource(base_url=url).crowd("BTC")
    assert [r.value for r in got.funding] == [0.0002, 0.0001, 0.0]
    assert [r.value for r in got.long_share] == [0.7, 0.6]
    assert got.open_interest == [Reading(NOW, 1000.0)]
    asked = "\n".join(state["requests"])
    assert "symbol=BTCUSDT" in asked and "period=1d" in asked and "intervalTime=1d" in asked


def test_a_coin_with_no_bybit_perpetual_has_no_crowd(fake_bybit):
    url, state = fake_bybit
    state["body"] = {"retCode": 10001, "retMsg": "params error: Symbol Invalid", "result": {"list": []}}
    with pytest.raises(KeyError):
        BybitSource(base_url=url).crowd("NOPE")


# ---- reading Deribit ----------------------------------------------------------

def test_deribit_option_names():
    assert parse_name("BTC-1JAN27-50000-P") == ("BTC", date(2027, 1, 1), 50_000.0, OptionType.PUT)
    assert parse_name("XRP_USDC-26MAR27-1d45-C") == ("XRP", date(2027, 3, 26), 1.45, OptionType.CALL)
    for other in ("BTC-PERPETUAL", "BTC-26MAR27", "BTC-30FEB27-50000-C", "BTC-26XYZ27-50000-C"):
        assert parse_name(other) is None


def book(*rows):
    return {"jsonrpc": "2.0", "result": [{"instrument_name": n, "open_interest": oi} for n, oi in rows]}


def test_deribit_open_interest_adds_coin_and_usdc_settled_options(fake_bybit):
    url, state = fake_bybit
    state["routes"] = {"/public/get_book_summary_by_currency": lambda q: {
        "BTC": book(("BTC-29JAN27-100000-C", 30), ("BTC-29JAN27-90000-P", 0)),
        "USDC": book(("BTC_USDC-29JAN27-100000-C", 2.5), ("SOL_USDC-29JAN27-150-P", 40), ("ETH_USDC-29JAN27-4000-C", 9)),
    }[q["currency"]]}
    source = DeribitSource(base_url=url)
    btc = source.open_interest("BTC")
    assert sorted(r.open_interest for r in btc) == [2.5, 30]      # options with none open are left out
    assert [(r.coin, r.strike, r.kind) for r in source.open_interest("SOL")] == [("SOL", 150.0, OptionType.PUT)]
    assert source.open_interest("DOGE") == []
    assert source.vol_index("SOL") is None


def test_deribit_errors_are_reported_as_deribit_errors(fake_bybit):
    url, state = fake_bybit
    state["body"] = {"jsonrpc": "2.0", "error": {"code": 10028, "message": "too_many_requests"}}
    with pytest.raises(DeribitError, match="10028"):
        DeribitSource(base_url=url).open_interest("BTC")
    state["body"] = b"<html>busy</html>"
    with pytest.raises(DeribitError, match="JSON"):
        DeribitSource(base_url=url).open_interest("BTC")


def test_deribit_volatility_index_is_the_last_year_of_daily_closes(fake_bybit):
    url, state = fake_bybit
    days = [millis(NOW - timedelta(days=n)) for n in range(400)]
    state["body"] = {"result": {"data": [[ms, 1, 1, 1, 400 - n] for n, ms in enumerate(days)]}}
    closes = DeribitSource(base_url=url).vol_index("BTC")
    assert len(closes) == 365
    assert closes[-1] == 400 and closes[0] == 36      # oldest first
    assert "currency=BTC" in state["requests"][0] and "resolution=1D" in state["requests"][0]


# ---- the price, and the market as a whole -------------------------------------

def ticker(coin="HYPE", last=63.6, prev=66.0, high=66.8, low=62.2):
    return PerpTicker(coin, f"{coin}USDT", "live", NOW, last, prev, high, low)


def test_moves_are_read_over_whole_days_of_closes():
    closes = [100.0, 90.0, 95.0, 99.0, 100.0, 101.0, 102.0, 108.0]
    assert change_pct(closes, 7) == pytest.approx(8.0)
    assert change_pct(closes, 1) == pytest.approx(100 * (108 / 102 - 1))
    assert change_pct(closes[1:], 7) is None and change_pct(None, 7) is None


def test_the_price_against_a_day_ago_and_its_last_30_closes():
    closes = [60.0] * 40 + [58.0, 68.0] + [64.0] * 28      # the last 30 closes run from 58 to 68
    r = read_price(ticker(last=63.0), closes)
    assert r.change_24h_pct == pytest.approx(100 * (63 / 66 - 1))
    assert (r.low_30d, r.high_30d) == (58.0, 68.0)
    assert r.place_30d == pytest.approx(0.5)
    assert r.change_7d_pct == pytest.approx(0.0)
    # a price beyond the range widens it, so it sits at the edge rather than past it
    assert read_price(ticker(last=70.0), closes).place_30d == 1.0
    without = read_price(ticker(), None)
    assert without.low_30d is None and without.place_30d is None and without.change_7d_pct is None


def test_a_coin_is_read_against_btc_over_the_same_7_days():
    btc_closes = [100.0] * 7 + [95.0]          # BTC fell 5%
    coin_closes = [10.0] * 7 + [10.3]          # the coin rose 3%
    index = read_vol_index([50.0, 60.0, 70.0, 80.0])
    b = read_benchmark(ticker("BTC", 44_000.0, 45_000.0, 45_500.0, 43_800.0), btc_closes, coin_closes, index)
    assert b.coin == "BTC" and b.change_7d_pct == pytest.approx(-5.0)
    assert b.lead_7d_points == pytest.approx(8.0)
    assert b.change_24h_pct == pytest.approx(100 * (44 / 45 - 1))
    assert b.vol_index is index
    assert read_benchmark(ticker("BTC"), None, coin_closes, None).lead_7d_points is None


def test_bybits_ticker_is_read_and_a_missing_perpetual_is_a_missing_key():
    body = {"retCode": 0, "time": 1766059200000, "result": {"list": [
        {"symbol": "HYPEUSDT", "lastPrice": "63.6", "prevPrice24h": "66.2", "highPrice24h": "66.8", "lowPrice24h": "62.18"}]}}
    t = parse_ticker(body, "HYPE", "live")
    assert (t.symbol, t.last, t.prev_24h, t.high_24h, t.low_24h) == ("HYPEUSDT", 63.6, 66.2, 66.8, 62.18)
    with pytest.raises(KeyError):
        parse_ticker({**body, "result": {"list": []}}, "NOPE", "live")
    # a row for some other symbol is not this perpetual's
    with pytest.raises(KeyError):
        parse_ticker(body, "SOL", "live")
    broken = {**body, "result": {"list": [{"symbol": "HYPEUSDT", "lastPrice": "0"}]}}
    with pytest.raises(RuntimeError):
        parse_ticker(broken, "HYPE", "live")
