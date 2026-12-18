import json
import math
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from simple_options import delta, price, year_fraction  # noqa: E402
from simple_options.account import BybitAccount, Credentials  # noqa: E402
from simple_options.app.server import create_app  # noqa: E402
from simple_options.deribit import DeribitSource  # noqa: E402
from simple_options.hedging import PATHS  # noqa: E402
from simple_options.market import BybitSource, DemoSource  # noqa: E402
from simple_options.smile import Smile  # noqa: E402

client = TestClient(create_app(demo=True))


def pick(coin="BTC"):
    chain = DemoSource().chain(coin)
    exp = next(e for e in chain.expiries if e.days >= 7)
    above = [r for r in exp.rows if r.strike > exp.forward]
    return exp, above


def test_page_and_status():
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/icon.svg").status_code == 200
    # so an updated app is never shown with yesterday's script
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/api/status").json() == {"source": "demo"}
    assert "BTC" in client.get("/api/coins").json()["coins"]


def test_faq_page_is_served_and_linked_from_the_desk():
    r = client.get("/faq")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "Frequently asked questions" in r.text
    assert 'href="/faq"' in client.get("/").text


def test_chain_shape():
    data = client.get("/api/chain/ETH").json()
    assert data["source"] == "demo"
    e = data["expiries"][0]
    assert e["forward"] > 0 and e["rows"]
    q = e["rows"][0]["call"]
    assert {"bid", "ask", "mark", "mark_iv", "delta", "model_price"} <= set(q)


def test_analyze_debit_spread():
    _, above = pick()
    body = {"coin": "BTC", "legs": [
        {"symbol": above[0].call.symbol, "side": "buy", "quantity": 1},
        {"symbol": above[3].call.symbol, "side": "sell", "quantity": 1},
    ], "move_pct": 5, "days_elapsed": 3, "iv_change": -5}
    a = client.post("/api/analyze", json=body).json()
    assert a["net_premium"] == pytest.approx(above[0].call.ask - above[3].call.bid)
    assert a["max_gain"] is not None
    assert len(a["grid_pnl"]) == len(a["grid_days"])
    assert a["scenario"]["iv_change"] == -5


def test_analyze_rejects_naked_short():
    _, above = pick()
    r = client.post("/api/analyze", json={"coin": "BTC", "legs": [
        {"symbol": above[0].call.symbol, "side": "sell", "quantity": 1}]})
    assert r.status_code == 422
    assert "premium" in r.json()["detail"]


def test_unknown_symbol_and_coin():
    r = client.post("/api/analyze", json={"coin": "BTC", "legs": [
        {"symbol": "BTC-1JAN20-1000-C-USDT", "side": "buy", "quantity": 1}]})
    assert r.status_code == 409
    assert client.get("/api/chain/NOPE").status_code == 404


def put_below(coin="BTC"):
    exp, _ = pick(coin)
    row = max((r for r in exp.rows if r.strike < exp.forward * 0.97), key=lambda r: r.strike)
    return exp, row.put.symbol


def test_analyze_lets_iv_follow_the_skew_by_default():
    _, symbol = put_below()
    body = {"coin": "BTC", "legs": [{"symbol": symbol, "side": "buy", "quantity": 1}],
            "move_pct": -8, "days_elapsed": 2}
    skew = client.post("/api/analyze", json=body).json()
    strike = client.post("/api/analyze", json={**body, "vol_rule": "strike"}).json()
    assert skew["vol_rule"] == "skew" and strike["vol_rule"] == "strike"
    assert skew["smile_used"] and strike["smile_used"]
    # today is the same under every rule; the what-if is not
    # (the demo price drifts slowly, so two requests can see slightly different prices)
    assert skew["now"]["pnl"] == pytest.approx(strike["now"]["pnl"], rel=1e-3)
    assert skew["prob_profit_at_expiry"] == pytest.approx(strike["prob_profit_at_expiry"], rel=1e-3)
    # under "strike" the put keeps its IV; under "skew" it moves as the expiry's smile says
    leg = skew["legs"][0]
    assert strike["scenario"]["ivs"][0] == pytest.approx(leg["mark_iv"])
    exp, _ = pick()
    smile = Smile.from_expiry(exp, DemoSource().chain("BTC").as_of)
    expected = leg["mark_iv"] + smile.iv_after_move(leg["strike"], skew["scenario"]["forward"], "skew") - smile.iv(leg["strike"])
    assert skew["scenario"]["ivs"][0] == pytest.approx(expected, abs=1e-4)


def test_analyze_rejects_an_unknown_vol_rule():
    _, symbol = put_below()
    r = client.post("/api/analyze", json={"coin": "BTC", "vol_rule": "sticky",
                                          "legs": [{"symbol": symbol, "side": "buy", "quantity": 1}]})
    assert r.status_code == 422


def test_analyze_gamma_trading_for_a_bought_call():
    _, above = pick()
    a = client.post("/api/analyze", json={"coin": "BTC", "legs": [
        {"symbol": above[0].call.symbol, "side": "buy", "quantity": 1}]}).json()
    g = a["gamma_trading"]
    assert g["long_gamma"] is True
    assert g["gamma"] > 0 > g["theta"]
    assert g["breakeven_move"] == pytest.approx(g["breakeven_move_pct"] / 100 * a["forward"])
    # one option's break-even daily move is its implied volatility as a daily move
    iv = a["legs"][0]["mark_iv"]
    assert g["breakeven_move_pct"] == pytest.approx(100 * iv / math.sqrt(365), rel=1e-6)


def test_analyze_gamma_trading_is_read_at_todays_price_whatever_the_what_if():
    _, above = pick()
    legs = [{"symbol": above[0].call.symbol, "side": "buy", "quantity": 1}]
    today = client.post("/api/analyze", json={"coin": "BTC", "legs": legs}).json()
    what_if = client.post("/api/analyze", json={
        "coin": "BTC", "legs": legs, "move_pct": 10, "days_elapsed": 5, "iv_change": 10}).json()
    assert what_if["scenario"]["gamma"] != pytest.approx(today["scenario"]["gamma"], rel=1e-3)
    g, g_if = today["gamma_trading"], what_if["gamma_trading"]
    assert g_if["long_gamma"] is g["long_gamma"] is True
    # the demo price drifts a little between requests, far less than the levers move it
    for key in ("breakeven_move", "breakeven_move_pct", "gamma", "theta"):
        assert g_if[key] == pytest.approx(g[key], rel=1e-3)


def test_analyze_gamma_trading_off_when_not_long_gamma():
    exp, _ = pick()
    below = [r for r in exp.rows if r.strike < exp.forward]
    # a debit call spread with the price above its short strike is short gamma
    a = client.post("/api/analyze", json={"coin": "BTC", "legs": [
        {"symbol": below[0].call.symbol, "side": "buy", "quantity": 1},
        {"symbol": below[-1].call.symbol, "side": "sell", "quantity": 1},
    ]}).json()
    g = a["gamma_trading"]
    assert g["gamma"] < 0
    assert g["long_gamma"] is False
    assert g["breakeven_move"] is None and g["breakeven_move_pct"] is None


def test_analyze_gamma_trading_off_when_the_legs_nearly_cancel():
    exp, above = pick()
    below = [r for r in exp.rows if r.strike < exp.forward]
    bought = below[-2].call
    sold = min(exp.rows, key=lambda r: abs(r.strike - exp.forward)).call
    # sell just enough of the option nearer the money to cancel 95% of the bought option's gamma
    q = 0.95 * bought.gamma / sold.gamma
    a = client.post("/api/analyze", json={"coin": "BTC", "legs": [
        {"symbol": bought.symbol, "side": "buy", "quantity": 1},
        {"symbol": sold.symbol, "side": "sell", "quantity": q},
    ]}).json()
    g = a["gamma_trading"]
    assert g["gamma"] > 0
    assert g["long_gamma"] is False
    assert g["breakeven_move"] is None and g["breakeven_move_pct"] is None


def test_history_shape():
    data = client.get("/api/history/btc").json()
    assert (data["coin"], data["symbol"], data["source"]) == ("BTC", "BTCUSDT", "demo")
    datetime.fromisoformat(data["as_of"])
    days = data["days"]
    assert len(days) == 30
    dates = [date.fromisoformat(d["date"]) for d in days]
    assert all(b - a == timedelta(days=1) for a, b in zip(dates, dates[1:]))
    assert dates[-1] == datetime.now(timezone.utc).date() - timedelta(days=1)
    for prev, day in zip(days, days[1:]):
        assert day["move_pct"] == pytest.approx(100 * (day["close"] / prev["close"] - 1))
    returns = [math.log(1 + d["move_pct"] / 100) for d in days]
    assert data["realized_vol_30d"] == pytest.approx(math.sqrt(365 * sum(r * r for r in returns) / 30))
    assert data["realized_vol_7d"] == pytest.approx(math.sqrt(365 * sum(r * r for r in returns[-7:]) / 7))
    moves = [d["move_pct"] for d in days]
    assert data["rms_daily_move_pct_30d"] == pytest.approx(math.sqrt(sum(m * m for m in moves) / 30))


def test_history_unknown_coin():
    r = client.get("/api/history/NOPE")
    assert r.status_code == 404
    assert "NOPE" in r.json()["detail"]


@pytest.fixture
def live_client(fake_bybit, monkeypatch):
    """The app in live mode, talking to the local fake Bybit instead of the real one."""
    url, state = fake_bybit
    monkeypatch.setattr("simple_options.app.server.BybitSource", lambda: BybitSource(base_url=url))
    # Deribit's paths answer on the same fake server, so no test reaches the real Deribit either
    monkeypatch.setattr("simple_options.app.server.DeribitSource", lambda: DeribitSource(base_url=url))
    return TestClient(create_app(demo=False)), state


@pytest.mark.parametrize("path", ["/api/history/BTC", "/api/chain/BTC"])
def test_bybit_answering_with_an_error_status_is_a_bad_gateway(live_client, path):
    live, state = live_client
    state["status"], state["body"] = 403, {"retCode": 10006, "retMsg": "access too frequent"}
    r = live.get(path)
    # Bybit was reached, so this must not read as a lost internet connection
    assert r.status_code == 502
    assert "403" in r.json()["detail"]


@pytest.mark.parametrize("path", ["/api/history/BTC", "/api/chain/BTC"])
def test_bybit_answering_with_a_web_page_is_a_bad_gateway(live_client, path):
    live, state = live_client
    state["body"] = b"<html><body>502 Bad Gateway</body></html>"
    r = live.get(path)
    assert r.status_code == 502
    assert "JSON" in r.json()["detail"]


def test_fees_on_by_default_and_can_be_switched_off():
    _, above = pick()
    legs = [{"symbol": above[0].call.symbol, "side": "buy", "quantity": 1}]
    on = client.post("/api/analyze", json={"coin": "BTC", "legs": legs}).json()
    off = client.post("/api/analyze", json={"coin": "BTC", "legs": legs, "include_fees": False}).json()
    assert on["fees_included"] and not off["fees_included"]
    assert on["entry_fees"] > 0 and off["entry_fees"] == 0
    assert on["max_loss"] == pytest.approx(off["max_loss"] + on["entry_fees"])
    cheaper = client.post("/api/analyze", json={"coin": "BTC", "legs": legs, "fee_rate_pct": 0.02}).json()
    assert cheaper["entry_fees"] < on["entry_fees"]


# ---- hedge simulator --------------------------------------------------------


def hedge_request(legs, **settings):
    body = {"coin": "BTC", "legs": legs, "mode": "simulated", "days": 3, "rule": "time", "vol": 0.5}
    body.update(settings)
    return body


def bought_call():
    _, above = pick()
    return [{"symbol": above[0].call.symbol, "side": "buy", "quantity": 1}]


def test_hedge_sim_simulated():
    r = client.post("/api/hedge-sim", json=hedge_request(bought_call()))
    assert r.status_code == 200
    d = r.json()
    assert (d["mode"], d["coin"], d["source"]) == ("simulated", "BTC", "demo")
    datetime.fromisoformat(d["as_of"])
    assert d["forward"] > 0 and d["premium"] > 0
    assert (d["days"], d["rule"], d["every_hours"], d["band"], d["vol"]) == (3, "time", 24, 0.10, 0.5)
    assert (d["fee_pct"], d["funding_pct"]) == (0.055, 0.01)
    assert d["paths"] == PATHS
    for side in ("hedged", "unhedged"):
        s, finals = d[side], d["finals"][side]
        assert len(finals) == PATHS
        assert (s["worst"], s["best"]) == (min(finals), max(finals))
        assert s["worst"] <= s["p5"] <= s["median"] <= s["p95"] <= s["best"]
        assert 0 <= s["prob_profit"] <= 1
    # the option alone never loses more than its premium
    assert d["unhedged"]["worst"] >= -d["premium"]
    assert d["worst_exceeds_premium"] is (d["hedged"]["worst"] < -d["premium"])
    assert d["costs"]["trades"] == 4
    assert d["costs"]["fees"] > 0 and d["costs"]["funding"] < 0
    assert "path" not in d and "window" not in d


def test_hedge_sim_replay_walks_every_hour_of_the_window():
    r = client.post("/api/hedge-sim", json=hedge_request(
        bought_call(), mode="replay", days=2, rule="band", band=0.05))
    assert r.status_code == 200
    d = r.json()
    assert (d["mode"], d["rule"], d["band"], d["vol"]) == ("replay", "band", 0.05, None)
    path = d["path"]
    assert path["hours"] == list(range(49))
    assert len(path["price"]) == len(path["hedged"]) == len(path["unhedged"]) == 49
    assert path["price"][0] == pytest.approx(d["forward"])
    assert (d["hedged"], d["unhedged"]) == (path["hedged"][-1], path["unhedged"][-1])
    start, end = (datetime.fromisoformat(d["window"][k]) for k in ("start", "end"))
    # the closes run up to the end of the last completed hour
    assert end == datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    assert end - start == timedelta(hours=48)
    assert d["worst_exceeds_premium"] is (d["hedged"] < -d["premium"])
    assert isinstance(d["costs"]["trades"], int) and d["costs"]["trades"] >= 2
    assert "finals" not in d and "paths" not in d


@pytest.mark.parametrize("change", [
    {"rule": "weekly"}, {"band": 0.15}, {"every_hours": 2}, {"days": 0}, {"days": 31},
    {"mode": "forecast"}, {"vol": 0.01}, {"vol": 3.5}, {"fee_pct": -0.01}, {"funding_pct": 1.5},
])
def test_hedge_sim_refuses_settings_outside_the_menu(change):
    assert client.post("/api/hedge-sim", json=hedge_request(bought_call(), **change)).status_code == 422


@pytest.mark.parametrize("vol", [0.01, 5.0])
def test_hedge_sim_checks_the_volatility_only_where_it_is_used(vol):
    r = client.post("/api/hedge-sim", json=hedge_request(bought_call(), vol=vol))
    assert r.status_code == 422
    assert r.json()["detail"] == "Choose a volatility from 5% to 300%."
    # a replay moves at the past's own volatility, so whatever is sent is ignored
    r = client.post("/api/hedge-sim", json=hedge_request(bought_call(), vol=vol, mode="replay", days=1))
    assert r.status_code == 200
    assert r.json()["vol"] is None


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("field", ["vol", "fee_pct", "funding_pct", "quantity"])
def test_hedge_sim_refuses_numbers_that_are_not_finite(field, value):
    body = hedge_request(bought_call())
    (body["legs"][0] if field == "quantity" else body)[field] = "NOT_A_NUMBER"
    # JSON has no NaN or Infinity, but Python's parser, and so the server's, reads them
    raw = json.dumps(body).replace('"NOT_A_NUMBER"', value)
    r = client.post("/api/hedge-sim", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert r.json()["detail"]


def test_hedge_sim_needs_a_volatility_only_to_simulate():
    body = hedge_request(bought_call())
    del body["vol"]
    r = client.post("/api/hedge-sim", json=body)
    assert r.status_code == 422
    assert "volatility" in r.json()["detail"]
    body["mode"] = "replay"
    assert client.post("/api/hedge-sim", json=body).status_code == 200


def test_hedge_sim_cannot_run_past_expiry():
    chain = DemoSource().chain("BTC")
    exp = next(e for e in chain.expiries if 2.05 < e.days < 29.95)
    whole = math.floor(exp.days)
    atm = min(exp.rows, key=lambda row: abs(row.strike - exp.forward)).call
    legs = [{"symbol": atm.symbol, "side": "buy", "quantity": 1}]
    r = client.post("/api/hedge-sim", json=hedge_request(legs, days=whole + 1))
    assert r.status_code == 422
    # The server reads the clock a moment after this test did. Every demo expiry is at 08:00 UTC, so
    # just before then that moment can take it below a whole day, and its limit is one day less.
    limit = whole if f"at most {whole} days" in r.json()["detail"] else whole - 1
    assert f"at most {limit} day" in r.json()["detail"]
    assert client.post("/api/hedge-sim", json=hedge_request(legs, days=limit)).status_code == 200
    assert client.post("/api/hedge-sim", json=hedge_request(legs, days=limit + 1)).status_code == 422


def test_hedge_sim_moves_the_prices_at_the_volatility_it_is_given():
    calm, wild = (client.post("/api/hedge-sim", json=hedge_request(bought_call(), vol=vol)).json()["unhedged"]
                  for vol in (0.3, 0.9))
    assert wild["p95"] - wild["p5"] > 2 * (calm["p95"] - calm["p5"])


def test_hedge_sim_gives_positions_of_more_legs_fewer_paths():
    # each leg is one more delta per hour on every path, so the run takes about as long
    exp, _ = pick()
    near = sorted(exp.rows, key=lambda row: abs(row.strike - exp.forward))[:2]
    legs = [{"symbol": q.symbol, "side": "buy", "quantity": 1} for row in near for q in (row.call, row.put)]
    r = client.post("/api/hedge-sim", json=hedge_request(legs))
    assert r.status_code == 200
    d = r.json()
    assert d["paths"] == PATHS // 2
    assert len(d["finals"]["hedged"]) == len(d["finals"]["unhedged"]) == PATHS // 2


def test_hedge_sim_shares_the_position_checks_with_analyze():
    gone = [{"symbol": "BTC-1JAN20-1000-C-USDT", "side": "buy", "quantity": 1}]
    assert client.post("/api/hedge-sim", json=hedge_request(gone)).status_code == 409
    _, above = pick()
    naked = [{"symbol": above[0].call.symbol, "side": "sell", "quantity": 1}]
    r = client.post("/api/hedge-sim", json=hedge_request(naked))
    assert r.status_code == 422
    assert "premium" in r.json()["detail"]
    r = client.post("/api/hedge-sim", json=hedge_request(bought_call(), coin="NOPE"))
    assert r.status_code == 404


# A live market on the fake Bybit: one expiry, calls only, and an hourly perpetual path.
FAKE_EXPIRY = datetime(2026, 11, 20, 8, tzinfo=timezone.utc)
FAKE_FORWARD = 100_000.0


def millis(when):
    return int(when.timestamp() * 1000)


def fake_market(as_of, strikes, closes, iv=0.5):
    """Routes for the fake Bybit: calls at ``strikes`` valued at ``iv``, and ``closes`` as the
    completed hours before ``as_of``, oldest first, with the forming hour on top."""
    t = year_fraction(FAKE_EXPIRY, as_of)
    tickers = []
    for strike in strikes:
        mark = price(FAKE_FORWARD, strike, t, iv, "C")
        tickers.append({
            "symbol": f"BTC-20NOV26-{strike:g}-C-USDT", "underlyingPrice": str(FAKE_FORWARD),
            "markPrice": str(mark), "bid1Price": str(0.98 * mark), "ask1Price": str(1.02 * mark),
            "markIv": str(iv), "bid1Iv": str(iv - 0.01), "ask1Iv": str(iv + 0.01),
        })
    forming = as_of.replace(minute=0, second=0, microsecond=0)
    rows = [[str(millis(forming)), "1", "1", "1", "1", "0", "0"]]
    for age, close in enumerate(reversed(closes), start=1):
        rows.append([str(millis(forming - timedelta(hours=age))), "1", "1", "1", str(close), "0", "0"])
    ok = {"retCode": 0, "retMsg": "OK", "time": millis(as_of)}
    return {
        "/v5/market/tickers": {**ok, "result": {"list": tickers}},
        "/v5/market/instruments-info": {**ok, "result": {"list": [], "nextPageCursor": ""}},
        "/v5/market/kline": {**ok, "result": {"list": rows}},
    }


def fake_call(strike):
    return [{"symbol": f"BTC-20NOV26-{strike:g}-C-USDT", "side": "buy", "quantity": 1}]


def test_hedge_sim_reports_a_hedged_loss_beyond_the_premium(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=3.2)
    # an out-of-the-money call whose forward gaps to the strike in the first hour, then sits there
    state["routes"] = fake_market(as_of, [105_000], [100.0] + [105.0] * 72)
    r = live.post("/api/hedge-sim", json=hedge_request(
        fake_call(105_000), mode="replay", price_at="mark", fee_pct=0, funding_pct=0))
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "live"
    assert d["unhedged"] > -d["premium"]
    assert d["hedged"] < -d["premium"]
    assert d["worst_exceeds_premium"] is True
    assert d["path"]["price"][1] == pytest.approx(1.05 * FAKE_FORWARD)
    end = as_of.replace(minute=0, second=0, microsecond=0)
    assert d["window"] == {"start": (end - timedelta(hours=72)).isoformat(), "end": end.isoformat()}


def test_hedge_sim_gives_the_same_numbers_for_the_same_request(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    body = hedge_request(fake_call(100_000), rule="band", band=0.10, vol=0.7)
    first, again = live.post("/api/hedge-sim", json=body), live.post("/api/hedge-sim", json=body)
    assert first.status_code == 200
    assert first.json() == again.json()


def test_hedge_sim_with_a_missing_hour_from_bybit_is_a_bad_gateway(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    del state["routes"]["/v5/market/kline"]["result"]["list"][5]
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), mode="replay"))
    assert r.status_code == 502
    assert "missing" in r.json()["detail"]


def test_hedge_sim_with_a_bybit_error_on_the_hourly_prices_is_a_bad_gateway(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    state["routes"]["/v5/market/kline"].update(retCode=10006, retMsg="Too many visits")
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), mode="replay"))
    assert r.status_code == 502
    assert "10006" in r.json()["detail"]


def test_hedge_sim_flags_simulated_paths_that_lose_more_than_the_premium(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=3.2)
    state["routes"] = fake_market(as_of, [105_000], [100.0] * 73)
    # out of the money, hours from expiry at the end, and re-hedged only once a day while prices swing hard
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(105_000), vol=1.0))
    assert r.status_code == 200
    d = r.json()
    assert d["worst_exceeds_premium"] is True
    assert d["hedged"]["worst"] < -d["premium"] <= d["unhedged"]["worst"]


def test_hedge_sim_charges_the_fee_and_funding_it_is_given(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.5)
    state["routes"] = fake_market(as_of, [100_000], [100.0] * 73)
    # a still price and a wide band: the hedge is opened and closed, and never traded in between
    r = live.post("/api/hedge-sim", json=hedge_request(
        fake_call(100_000), mode="replay", rule="band", band=0.10, fee_pct=0.1, funding_pct=0.03))
    assert r.status_code == 200
    costs = r.json()["costs"]
    opening = delta(FAKE_FORWARD, 100_000, year_fraction(FAKE_EXPIRY, as_of), 0.5, "C")
    assert costs["trades"] == 2
    assert costs["fees"] == pytest.approx(0.001 * FAKE_FORWARD * 2 * opening, rel=1e-9)
    # nine funding times in three days, all on the short hedge, which a positive rate pays
    assert costs["funding"] == pytest.approx(-9 * opening * FAKE_FORWARD * 0.0003, rel=1e-9)


def test_hedge_sim_enters_at_the_prices_it_is_asked_for(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    body = hedge_request(fake_call(100_000))
    market, mark = (live.post("/api/hedge-sim", json={**body, "price_at": p}).json() for p in ("market", "mark"))
    assert market["premium"] == pytest.approx(1.02 * mark["premium"])     # the fake asks 2% over mark
    # every path is the same, so each result differs by exactly the difference in what was paid
    paid_more = market["premium"] - mark["premium"]
    for at_mark, at_market in zip(mark["finals"]["unhedged"], market["finals"]["unhedged"], strict=True):
        assert at_mark - at_market == pytest.approx(paid_more, rel=1e-9)


@pytest.mark.parametrize("closes, days, message", [
    (38, 3, "only 37 hours of BTCUSDT price moves, fewer than 3 days. Choose fewer days."),
    (2, 1, "only 1 hour of BTCUSDT price moves, less than a day"),
    (1, 3, "no hourly price moves for BTCUSDT yet"),
    (0, 3, "no hourly price moves for BTCUSDT yet"),
])
def test_hedge_sim_replay_with_too_little_history_says_so(live_client, closes, days, message):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * closes)
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), mode="replay", days=days))
    assert r.status_code == 422
    assert message in r.json()["detail"]


@pytest.mark.parametrize("days_left, days, message", [
    (0.5, 1, "expires in less than a day"),
    (1.5, 2, "at most 1 day. Choose fewer days."),
])
def test_hedge_sim_near_expiry_says_how_long_is_left(live_client, days_left, days, message):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=days_left), [100_000], [100.0] * 73)
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), days=days))
    assert r.status_code == 422
    assert message in r.json()["detail"]


def test_hedge_sim_with_an_hourly_close_that_is_not_a_price_is_a_bad_gateway(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 72 + [math.nan])
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), mode="replay"))
    assert r.status_code == 502
    assert "not a price" in r.json()["detail"]


def test_bybit_answering_with_json_that_is_not_an_object_is_a_bad_gateway(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    state["routes"]["/v5/market/kline"] = [1, 2, 3]
    r = live.post("/api/hedge-sim", json=hedge_request(fake_call(100_000), mode="replay"))
    assert r.status_code == 502
    assert "JSON object" in r.json()["detail"]


@pytest.mark.parametrize("path", ["/api/analyze", "/api/hedge-sim"])
def test_a_quote_without_an_implied_volatility_cannot_be_valued(live_client, path):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.5), [100_000], [100.0] * 73)
    state["routes"]["/v5/market/tickers"]["result"]["list"][0]["markIv"] = "0"
    # analyze reads only the coin and the legs of this body
    r = live.post(path, json=hedge_request(fake_call(100_000)))
    assert r.status_code == 409
    assert "no implied volatility" in r.json()["detail"]


# ---- trade finder ------------------------------------------------------------------

def test_find_trades_for_a_view_and_load_the_best_one():
    exp, _ = pick()
    r = client.post("/api/find-trades", json={
        "coin": "BTC", "expiry": exp.code, "low": exp.forward * 1.05, "high": exp.forward * 1.15})
    assert r.status_code == 200
    found = r.json()
    assert found["expiry_code"] == exp.code and found["source"] == "demo" and found["fees_included"]
    assert 0 < found["market_chance_in_range"] < 1
    lo, hi = found["market_range"]
    assert lo < found["forward"] < hi
    best = found["ideas"][0]
    assert best["kind"] in ("call", "call_spread") and best["expected_pnl"] > 0
    # the builder takes the idea as it is, and agrees on what it costs and can lose
    a = client.post("/api/analyze", json={"coin": "BTC", "legs": best["legs"]}).json()
    assert a["net_premium"] == pytest.approx(best["net_premium"], rel=1e-3)
    assert a["max_loss"] == pytest.approx(best["max_loss"], rel=1e-3)
    assert a["prob_profit_at_expiry"] == pytest.approx(best["chance_market"], abs=1e-3)


def test_find_trades_rejects_an_upside_down_range():
    exp, _ = pick()
    r = client.post("/api/find-trades", json={"coin": "BTC", "expiry": exp.code, "low": 120_000, "high": 100_000})
    assert r.status_code == 422 and "low end" in r.json()["detail"]


def test_find_trades_for_an_expiry_that_is_gone():
    r = client.post("/api/find-trades", json={"coin": "BTC", "expiry": "1JAN20", "low": 1, "high": 2})
    assert r.status_code == 404 and "Pick another date" in r.json()["detail"]


def test_find_trades_needs_positive_prices():
    exp, _ = pick()
    r = client.post("/api/find-trades", json={"coin": "BTC", "expiry": exp.code, "low": 0, "high": 2})
    assert r.status_code == 422


# ---- the market read ---------------------------------------------------------

def test_market_read_has_a_reading_for_every_expiry():
    chain = client.get("/api/chain/BTC").json()
    d = client.get("/api/market-read/BTC").json()
    assert [e["code"] for e in d["expiries"]] == [e["code"] for e in chain["expiries"]]
    for e in d["expiries"]:
        assert e["vol_tag"] in ("cheap", "usual", "rich")
        assert e["skew_tag"] in ("puts", "calls", "balanced")
        assert e["call_oi"] > 0 and e["put_oi"] > 0
        assert e["max_pain"] in {s["strike"] for s in e["strikes"]}
        assert [s["strike"] for s in e["strikes"]] == sorted(s["strike"] for s in e["strikes"])
    assert set(d["realized"]) == {"7", "30", "90"}
    assert d["vol_index"]["name"] == "DVOL" and 0 <= d["vol_index"]["percentile"] <= 100
    assert d["crowd"]["symbol"] == "BTCUSDT" and d["crowd"]["funding_annual"] is not None
    assert d["positioning_problem"] is None and d["crowd_problem"] is None


def test_market_read_says_when_a_coin_has_no_volatility_index():
    d = client.get("/api/market-read/SOL").json()
    assert d["vol_index"] is None
    assert "BTC and ETH only" in d["vol_index_problem"]


def test_market_read_has_the_price_and_btc_for_the_market_as_a_whole():
    d = client.get("/api/market-read/ETH").json()
    p = d["price"]
    assert p["symbol"] == "ETHUSDT" and d["price_problem"] is None
    assert p["low_24h"] <= p["last"] <= p["high_24h"]
    assert p["low_30d"] <= p["last"] <= p["high_30d"] and 0 <= p["place_30d"] <= 1
    b = d["benchmark"]
    assert b["coin"] == "BTC" and b["vol_index"]["name"] == "DVOL" and d["benchmark_problem"] is None
    assert b["lead_7d_points"] == pytest.approx(p["change_7d_pct"] - b["change_7d_pct"])
    # BTC is the market as a whole: its own readings say it
    btc = client.get("/api/market-read/BTC").json()
    assert btc["price"]["symbol"] == "BTCUSDT" and btc["benchmark"] is None and btc["benchmark_problem"] is None


def test_market_read_unknown_coin():
    assert client.get("/api/market-read/NOPE").status_code == 404


def fake_reads(as_of, routes, deribit_book):
    """Add the perpetual's crowd, daily closes and Deribit to ``routes`` for the fake exchanges.

    Funding every 8 hours at 0.01%, daily closes 1% apart, and ``deribit_book`` as
    Deribit's book summary by currency.
    """
    ok = {"retCode": 0, "retMsg": "OK", "time": millis(as_of)}
    today = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=age) for age in range(92)]      # today's candle is still forming
    routes["/v5/market/kline"] = {**ok, "result": {"list": [
        [str(millis(d)), "1", "1", "1", str(100 * 1.01 ** -age), "0", "0"] for age, d in enumerate(days)]}}
    settled = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
    routes["/v5/market/funding/history"] = {**ok, "result": {"list": [
        {"fundingRate": "0.0001", "fundingRateTimestamp": str(millis(settled - timedelta(hours=8 * n)))}
        for n in range(30)]}}
    routes["/v5/market/account-ratio"] = {**ok, "result": {"list": [
        {"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": str(millis(d))} for d in days[:8]]}}
    routes["/v5/market/open-interest"] = {**ok, "result": {"list": [
        {"openInterest": "5000", "timestamp": str(millis(d))} for d in days[:8]]}}
    routes["/public/get_book_summary_by_currency"] = lambda q: {"result": [
        {"instrument_name": name, "open_interest": oi} for name, oi in deribit_book.get(q["currency"], [])]}
    routes["/public/get_volatility_index_data"] = {"result": {"data": [
        [millis(d), 1, 1, 1, 50 + age % 20] for age, d in enumerate(days * 4)]}}
    return routes


def test_market_read_adds_deribit_to_bybit(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.4)
    routes = fake_market(as_of, [95_000, 100_000, 105_000], [100.0] * 2)
    for t in routes["/v5/market/tickers"]["result"]["list"]:
        t["openInterest"] = "10"
    state["routes"] = fake_reads(as_of, routes, {
        "BTC": [("BTC-20NOV26-100000-P", 50), ("BTC-27NOV26-100000-C", 99)],
        "USDC": [("BTC_USDC-20NOV26-110000-C", 5), ("ETH_USDC-20NOV26-4000-C", 7)],
    })
    r = live.get("/api/market-read/BTC")
    assert r.status_code == 200
    d = r.json()
    assert d["positioning_problem"] is None and d["history_problem"] is None
    [e] = d["expiries"]
    assert (e["call_oi"], e["put_oi"], e["deribit_oi"]) == (35, 50, 55)
    assert e["most_puts"] == 100_000
    assert {s["strike"]: s["listed"] for s in e["strikes"]}[110_000] is False
    assert e["lookback_days"] == 10
    assert e["realized_vol"] == pytest.approx(math.sqrt(365) * math.log(1.01))
    assert e["atm_iv"] == pytest.approx(0.5)
    assert d["crowd"]["funding_annual"] == pytest.approx(0.0001 * 3 * 365)
    assert d["crowd"]["long_share"] == pytest.approx(0.6)
    assert d["vol_index"]["days"] == 365


def test_market_read_without_deribit_shows_bybit_alone(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.4)
    routes = fake_market(as_of, [100_000], [100.0] * 2)
    routes["/v5/market/tickers"]["result"]["list"][0]["openInterest"] = "10"
    routes = fake_reads(as_of, routes, {})
    routes["/public/get_book_summary_by_currency"] = b"<html>503 Service Unavailable</html>"
    routes["/public/get_volatility_index_data"] = {"jsonrpc": "2.0", "error": {"code": 10028, "message": "too_many_requests"}}
    state["routes"] = routes
    r = live.get("/api/market-read/BTC")
    assert r.status_code == 200
    d = r.json()
    assert "Deribit" in d["positioning_problem"] and "Bybit's alone" in d["positioning_problem"]
    assert d["expiries"][0]["call_oi"] == 10 and d["expiries"][0]["deribit_oi"] == 0
    assert d["vol_index"] is None and "10028" in d["vol_index_problem"]
    assert d["crowd"] is not None


def test_market_read_reads_the_perpetuals_price_from_bybit(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.4)
    routes = fake_reads(as_of, fake_market(as_of, [100_000], [100.0] * 2), {})
    options = routes["/v5/market/tickers"]
    linear = {"retCode": 0, "retMsg": "OK", "time": millis(as_of), "result": {"list": [
        {"symbol": "BTCUSDT", "lastPrice": "101", "prevPrice24h": "100", "highPrice24h": "102", "lowPrice24h": "99"}]}}
    routes["/v5/market/tickers"] = lambda q: options if q.get("category") == "option" else linear
    state["routes"] = routes
    d = live.get("/api/market-read/BTC").json()
    assert d["price"]["last"] == 101 and d["price"]["change_24h_pct"] == pytest.approx(1.0)
    # the fake's daily closes rise 1% a day
    assert d["price"]["change_7d_pct"] == pytest.approx(100 * (1.01 ** 7 - 1))
    assert any("category=linear" in r and "symbol=BTCUSDT" in r for r in state["requests"])


def test_market_read_without_a_perpetual_still_reads_the_options(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.4)
    routes = fake_reads(as_of, fake_market(as_of, [100_000], [100.0] * 2), {})
    no_symbol = {"retCode": 10001, "retMsg": "params error: Symbol Invalid", "result": {"list": []}}
    for path in ("/v5/market/kline", "/v5/market/funding/history"):
        routes[path] = no_symbol
    state["routes"] = routes
    d = live.get("/api/market-read/BTC").json()
    assert d["crowd"] is None and "no BTC USDT perpetual" in d["crowd_problem"]
    assert d["price"] is None and "no BTC USDT perpetual" in d["price_problem"]
    assert "no BTC USDT perpetual" in d["history_problem"]
    assert d["expiries"][0]["atm_iv"] == pytest.approx(0.5) and d["expiries"][0]["vol_tag"] is None


# ---- answers the exchange cuts off part way ------------------------------------

def test_an_answer_cut_off_once_is_asked_for_again(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.4), [100_000], [100.0] * 2)
    state["cut_off"]["/v5/market/tickers"] = 1
    r = live.get("/api/chain/BTC")
    assert r.status_code == 200 and r.json()["expiries"]
    assert sum(urlsplit(p).path == "/v5/market/tickers" for p in state["requests"]) == 2


def test_bybit_cutting_off_every_answer_reads_as_unreachable(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.4), [100_000], [100.0] * 2)
    state["cut_off"]["/v5/market/tickers"] = 99
    r = live.get("/api/chain/BTC")
    assert r.status_code == 503 and "Could not reach Bybit" in r.json()["detail"]


def test_deribit_cutting_off_every_answer_leaves_bybits_open_contracts(live_client):
    live, state = live_client
    as_of = FAKE_EXPIRY - timedelta(days=10.4)
    routes = fake_market(as_of, [100_000], [100.0] * 2)
    routes["/v5/market/tickers"]["result"]["list"][0]["openInterest"] = "10"
    state["routes"] = fake_reads(as_of, routes, {"BTC": [("BTC-20NOV26-100000-C", 50)]})
    state["cut_off"]["/public/get_book_summary_by_currency"] = 99
    r = live.get("/api/market-read/BTC")
    assert r.status_code == 200
    d = r.json()
    assert d["positioning_problem"].startswith("Could not reach Deribit.")
    assert d["expiries"][0]["call_oi"] == 10 and d["expiries"][0]["deribit_oi"] == 0


def test_a_garbled_answer_from_bybit_reads_as_unreachable(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.4), [100_000], [100.0] * 2)
    state["garbled"]["/v5/market/tickers"] = 99
    r = live.get("/api/chain/BTC")
    assert r.status_code == 503 and "Could not reach Bybit" in r.json()["detail"]


# ---- the coin list -------------------------------------------------------------

def test_a_bybit_error_on_the_coin_list_is_explained(live_client):
    live, state = live_client
    state["routes"] = {"/v5/market/option-base-coins": {"retCode": 10006, "retMsg": "Too many visits!", "result": {}}}
    r = live.get("/api/coins")
    assert r.status_code == 502 and "10006" in r.json()["detail"]


def test_coin_rows_bybit_sends_incomplete_are_skipped(live_client):
    live, state = live_client
    rows = [{"baseCoin": "BTC", "hasSymbol": True}, {"baseCoin": "ODD", "hasSymbol": "maybe"}, {"hasSymbol": True}]
    state["routes"] = {"/v5/market/option-base-coins": {"retCode": 0, "retMsg": "OK", "result": {"list": rows}}}
    assert live.get("/api/coins").json()["coins"] == ["BTC"]


def test_a_cursor_bybit_repeats_ends_the_instrument_list(live_client):
    live, state = live_client
    state["routes"] = fake_market(FAKE_EXPIRY - timedelta(days=10.4), [100_000], [100.0] * 2)
    state["routes"]["/v5/market/instruments-info"] = {"retCode": 0, "retMsg": "OK", "result": {
        "list": [{"symbol": "BTC-20NOV26-100000-C-USDT", "priceFilter": {"tickSize": "5"}}], "nextPageCursor": "same"}}
    assert live.get("/api/chain/BTC").status_code == 200
    assert sum(urlsplit(p).path == "/v5/market/instruments-info" for p in state["requests"]) == 2


# ---- a held option Bybit cannot value --------------------------------------------

def test_a_held_option_without_implied_volatility_is_not_valued(fake_bybit, monkeypatch):
    url, state = fake_bybit
    monkeypatch.setattr("simple_options.app.server.BybitSource", lambda: BybitSource(base_url=url))
    monkeypatch.setattr("simple_options.app.server.DeribitSource", lambda: DeribitSource(base_url=url))
    as_of = FAKE_EXPIRY - timedelta(days=5)
    ok = {"retCode": 0, "retMsg": "OK"}
    state["routes"] = fake_market(as_of, [110_000], [100.0] * 2, iv=0)
    state["routes"]["/v5/user/query-api"] = {**ok, "result": {"readOnly": 1, "expiredAt": "2099-01-01T00:00:00Z"}}
    state["routes"]["/v5/execution/list"] = {**ok, "result": {"list": [], "nextPageCursor": ""}}
    state["routes"]["/v5/position/list"] = {**ok, "result": {"nextPageCursor": "", "list": [{
        "symbol": "BTC-20NOV26-110000-C-USDT", "side": "Buy", "size": "1", "avgPrice": "500", "markPrice": "0",
        "unrealisedPnl": "0", "createdTime": str(millis(as_of - timedelta(days=1)))}]}}
    client = TestClient(create_app(demo=False, account=BybitAccount(Credentials("k" * 16, "s" * 16), base_url=url)))
    leg = client.get("/api/account").json()["groups"][0]["legs"][0]
    assert not leg["priced"] and "no implied volatility" in leg["reason"]
