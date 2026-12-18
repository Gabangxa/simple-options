import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from simple_options import price  # noqa: E402
from simple_options.account import (  # noqa: E402
    AccountError,
    BybitAccount,
    Credentials,
    Fill,
    DemoAccount,
    HeldOption,
    entry_from_fills,
    find_credentials,
    read_env_file,
    sign,
)
from simple_options.alerts import AlertSetup, AlertStore, DiscordWebhook  # noqa: E402
from simple_options.app.server import create_app  # noqa: E402
from simple_options.market import DemoSource  # noqa: E402
from simple_options.symbols import parse_symbol, year_fraction  # noqa: E402

KEY, SECRET = "testkey0000abcd", "never-show-this-secret"
NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
DAY_MS = 86_400_000


def ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


# ---------------------------------------------------------------------------
# signing and credentials


def test_signature_is_bybits_hmac_of_timestamp_key_window_and_query():
    # the order Bybit's docs give for a GET: timestamp, API key, receive window, query string
    query = "category=option&symbol=BTC-29JUL22-25000-C"
    expected = hmac.new(b"secret", f"1658384314791XXXXXXXXXX5000{query}".encode(), hashlib.sha256).hexdigest()
    assert sign("secret", 1658384314791, "XXXXXXXXXX", 5000, query) == expected


def test_credentials_from_the_environment_win_over_the_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BYBIT_API_KEY=fromfile\nBYBIT_API_SECRET=filesecret\n")
    creds = find_credentials({"BYBIT_API_KEY": "fromenv", "BYBIT_API_SECRET": "envsecret"}, env_file)
    assert (creds.api_key, creds.api_secret) == ("fromenv", "envsecret")


def test_credentials_from_a_dotenv_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Bybit, read-only\n\nexport BYBIT_API_KEY='abcd1234wxyz'\nBYBIT_API_SECRET=\"s3cr=t\"\nOTHER=1\n"
    )
    creds = find_credentials({}, env_file)
    assert (creds.api_key, creds.api_secret) == ("abcd1234wxyz", "s3cr=t")
    assert creds.fingerprint == "abcd…wxyz"


def test_a_comment_after_a_dotenv_value_is_not_part_of_it(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=abc123  # read-only key\nB='quoted # kept' # note\nC=ab#cd\nD=\"x\"\n")
    assert read_env_file(env) == {"A": "abc123", "B": "quoted # kept", "C": "ab#cd", "D": "x"}


def test_no_credentials_anywhere_is_none(tmp_path):
    assert find_credentials({}, tmp_path / "missing.env") is None
    assert find_credentials({}, None) is None


def test_a_key_without_its_secret_is_named(tmp_path):
    with pytest.raises(AccountError, match="BYBIT_API_SECRET"):
        find_credentials({"BYBIT_API_KEY": "abc"}, None)


def test_the_secret_is_not_in_the_repr():
    assert SECRET not in repr(Credentials(KEY, SECRET))
    assert SECRET not in repr(BybitAccount(Credentials(KEY, SECRET)))


# ---------------------------------------------------------------------------
# rebuilding the entry from fills

SYMBOL = "BTC-27NOV26-110000-C-USDT"
OPTION = parse_symbol(SYMBOL)


def fill(side: int, qty: float, days_ago: float, price_: float = 1000.0, fee: float = 3.0,
         index: float = 100_000.0, underlying: float = 100_500.0) -> Fill:
    return Fill(side=side, qty=qty, price=price_, fee=fee, time=NOW - timedelta(days=days_ago),
                index_price=index, underlying_price=underlying)


def held(side: int = 1, size: float = 1.0, avg: float = 1000.0) -> HeldOption:
    return HeldOption(symbol=SYMBOL, side=side, size=size, avg_price=avg, mark_price=1100.0,
                      unrealised_pnl=0.0, created=None)


def test_entry_from_a_single_buy():
    entry = entry_from_fills([fill(1, 1.0, 3, fee=4.5, index=99_000.0)], held())
    assert entry.complete
    assert entry.opened == NOW - timedelta(days=3)
    assert entry.fees == pytest.approx(4.5)
    assert entry.index_price == pytest.approx(99_000.0)


def test_entry_iv_is_implied_by_the_fill_price():
    # a fill priced at 60% volatility, at the underlying price and time left when it filled
    t = year_fraction(OPTION.expiry, NOW - timedelta(days=2))
    paid = price(100_500.0, OPTION.strike, t, 0.60, OPTION.option_type)
    entry = entry_from_fills([fill(1, 1.0, 2, price_=paid)], held(avg=paid))
    assert entry.iv == pytest.approx(0.60, abs=1e-6)


def test_an_earlier_round_trip_in_the_same_option_is_not_part_of_the_entry():
    fills = [fill(1, 2.0, 1, fee=6.0, index=101_000.0),       # newest first: the current position
             fill(-1, 1.0, 10, fee=3.0), fill(1, 1.0, 12, fee=3.0, index=90_000.0)]
    entry = entry_from_fills(fills, held(size=2.0))
    assert entry.complete
    assert entry.opened == NOW - timedelta(days=1)
    assert entry.fees == pytest.approx(6.0)
    assert entry.index_price == pytest.approx(101_000.0)


def test_a_partial_close_leaves_the_fees_of_what_is_still_held():
    fills = [fill(-1, 1.0, 1, fee=2.0), fill(1, 2.0, 5, fee=8.0)]
    entry = entry_from_fills(fills, held(size=1.0))
    assert entry.complete
    assert entry.opened == NOW - timedelta(days=5)
    assert entry.fees == pytest.approx(4.0)          # half of the 8 paid to open two


def test_adds_at_different_times_are_weighted_by_size():
    fills = [fill(1, 3.0, 1, fee=3.0, index=110_000.0), fill(1, 1.0, 4, fee=1.0, index=100_000.0)]
    entry = entry_from_fills(fills, held(size=4.0))
    assert entry.opened == NOW - timedelta(days=4)
    assert entry.fees == pytest.approx(4.0)
    assert entry.index_price == pytest.approx(107_500.0)


def test_a_sale_that_flips_a_long_into_a_short_opens_only_the_short_part():
    # long 1, then sell 3: short 2, opened by two thirds of that one sale
    fills = [fill(-1, 3.0, 1, fee=9.0), fill(1, 1.0, 6, fee=3.0)]
    entry = entry_from_fills(fills, held(side=-1, size=2.0))
    assert entry.complete
    assert entry.opened == NOW - timedelta(days=1)
    assert entry.fees == pytest.approx(6.0)


def test_history_that_runs_out_marks_the_entry_incomplete():
    entry = entry_from_fills([fill(1, 1.0, 2)], held(size=3.0))
    assert not entry.complete
    assert entry_from_fills([], held()) is None


# ---------------------------------------------------------------------------
# the client, against a local fake of Bybit


def ok(result: dict) -> dict:
    return {"retCode": 0, "retMsg": "OK", "result": result, "time": ms(NOW)}


def key_info(read_only: int = 1, expires: str = "2027-01-25T14:23:38Z") -> dict:
    return ok({"readOnly": read_only, "expiredAt": expires, "apiKey": KEY, "secret": ""})


def position_row(symbol: str, side: str = "Buy", size: str = "1", avg: str = "1000",
                 mark: str = "1100", created: datetime = NOW - timedelta(days=3)) -> dict:
    return {"symbol": symbol, "side": side, "size": size, "avgPrice": avg, "markPrice": mark,
            "unrealisedPnl": "100", "createdTime": str(ms(created)), "delta": "0.5"}


def execution_row(symbol: str, side: str, qty: str, when: datetime, price_: str = "1000",
                  fee: str = "3", underlying: str = "100500", exec_id: str = "e1", kind: str = "Trade") -> dict:
    return {"symbol": symbol, "side": side, "execQty": qty, "execPrice": price_, "execFee": fee,
            "execTime": str(ms(when)), "execId": exec_id, "execType": kind,
            "indexPrice": "100000", "underlyingPrice": underlying, "tradeIv": "0.5", "markIv": "0.5"}


def order_row(symbol: str, side: str = "Sell", qty: str = "2", left: str = "2", price_: str = "1500",
              place_type: str = "price", iv: str = "", reduce_only: bool = False) -> dict:
    return {"orderId": "o1", "symbol": symbol, "side": side, "qty": qty, "leavesQty": left,
            "cumExecQty": str(float(qty) - float(left)), "price": price_, "orderIv": iv, "placeType": place_type,
            "orderType": "Limit", "orderStatus": "New", "timeInForce": "GTC", "reduceOnly": reduce_only,
            "createdTime": str(ms(NOW - timedelta(hours=2)))}


@pytest.fixture
def account(fake_bybit):
    url, state = fake_bybit
    return BybitAccount(Credentials(KEY, SECRET), base_url=url, clock=lambda: NOW.timestamp()), state


def test_requests_are_signed_and_never_carry_the_secret(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = key_info()
    acct.key_info()
    path, headers = state["requests"][0], state["headers"][0]
    query = urlsplit(path).query
    assert headers["X-BAPI-API-KEY"] == KEY
    assert headers["X-BAPI-TIMESTAMP"] == str(ms(NOW))
    expected = sign(SECRET, ms(NOW), KEY, int(headers["X-BAPI-RECV-WINDOW"]), query)
    assert headers["X-BAPI-SIGN"] == expected
    assert SECRET not in path and SECRET not in str(headers)


def test_key_info_reads_read_only_and_expiry(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = key_info(1, "2027-01-25T14:23:38Z")
    info = acct.key_info()
    assert info.read_only
    assert info.expires == datetime(2027, 1, 25, 14, 23, 38, tzinfo=timezone.utc)


def test_a_key_bound_to_ip_addresses_has_no_expiry(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = key_info(0, "1970-01-01T00:00:00Z")
    info = acct.key_info()
    assert not info.read_only
    assert info.expires is None


def test_positions_follow_the_cursor_and_skip_empty_rows(account):
    acct, state = account

    def pages(query):
        assert query["category"] == "option"
        if query.get("cursor") == "page2":
            return ok({"list": [position_row("ETH-27NOV26-4000-P-USDT", "Sell", "2", "150")], "nextPageCursor": ""})
        return ok({"list": [position_row(SYMBOL), position_row("BTC-27NOV26-90000-P-USDT", "", "0")],
                   "nextPageCursor": "page2"})

    state["routes"]["/v5/position/list"] = pages
    held_now = acct.positions()
    assert [(h.symbol, h.side, h.size, h.avg_price) for h in held_now] == [
        (SYMBOL, 1, 1.0, 1000.0), ("ETH-27NOV26-4000-P-USDT", -1, 2.0, 150.0)]
    assert held_now[0].created == NOW - timedelta(days=3)


def test_fills_are_read_back_in_seven_day_windows_until_the_entry_is_found(account):
    acct, state = account
    opened = NOW - timedelta(days=9)

    def executions(query):
        start, end = int(query["startTime"]), int(query["endTime"])
        assert end - start <= 7 * DAY_MS
        rows = [execution_row(SYMBOL, "Buy", "1", opened, exec_id="open")] if start <= ms(opened) <= end else []
        return ok({"list": rows, "nextPageCursor": ""})

    state["routes"]["/v5/execution/list"] = executions
    entry = acct.entry(HeldOption(SYMBOL, 1, 1.0, 1000.0, 1100.0, 0.0, NOW - timedelta(days=30)))
    assert entry.complete and entry.opened == opened
    windows = [parse_qs(urlsplit(p).query) for p in state["requests"]]
    assert windows[0]["baseCoin"] == ["BTC"]          # Bybit would otherwise not look past BTC
    assert len(windows) == 2                          # found in the second week back: no third request
    assert int(windows[1]["endTime"][0]) < int(windows[0]["startTime"][0])   # no overlap


def test_the_entry_is_fetched_once_while_the_position_is_unchanged(account):
    acct, state = account
    state["routes"]["/v5/execution/list"] = ok({"list": [execution_row(SYMBOL, "Buy", "1", NOW - timedelta(days=1))],
                                                "nextPageCursor": ""})
    position = HeldOption(SYMBOL, 1, 1.0, 1000.0, 1100.0, 0.0, NOW - timedelta(days=2))
    acct.entry(position)
    acct.entry(position)
    assert len(state["requests"]) == 1


def test_funding_rows_do_not_change_the_size(account):
    acct, state = account
    state["routes"]["/v5/execution/list"] = ok({"list": [
        execution_row(SYMBOL, "Sell", "5", NOW - timedelta(hours=1), kind="Funding", exec_id="f"),
        execution_row(SYMBOL, "Buy", "1", NOW - timedelta(days=1), exec_id="b"),
    ], "nextPageCursor": ""})
    entry = acct.entry(HeldOption(SYMBOL, 1, 1.0, 1000.0, 1100.0, 0.0, NOW - timedelta(days=2)))
    assert entry.complete and entry.opened == NOW - timedelta(days=1)


def test_open_orders_are_read_in_every_coin_and_skip_what_has_nothing_left(account):
    acct, state = account

    def pages(query):
        if query.get("cursor") != "next":
            return ok({"list": [order_row(SYMBOL),
                                order_row("HYPE-25DEC26-60-P-USDT", "Buy", "10", "4", "3.6", "iv", "0.82")],
                       "nextPageCursor": "next"})
        return ok({"list": [order_row(SYMBOL, left="0")], "nextPageCursor": ""})

    state["routes"]["/v5/order/realtime"] = pages
    by_price, by_iv = acct.open_orders()
    queries = [parse_qs(urlsplit(p).query) for p in state["requests"]]
    assert len(queries) == 2
    # no coin named, so Bybit answers for every coin, HYPE included
    assert all(q["category"] == ["option"] and "baseCoin" not in q for q in queries)
    assert (by_price.symbol, by_price.side, by_price.left, by_price.filled, by_price.iv) == (SYMBOL, -1, 2.0, 0.0, None)
    assert by_price.created == NOW - timedelta(hours=2)
    assert (by_iv.side, by_iv.qty, by_iv.left, by_iv.filled, by_iv.iv) == (1, 10.0, 4.0, 6.0, 0.82)


@pytest.mark.parametrize("status", [200, 401])
def test_a_key_bybit_refuses_reads_as_advice(account, status):
    acct, state = account
    state["status"] = status
    state["routes"]["/v5/user/query-api"] = {"retCode": 10003, "retMsg": "API key is invalid.", "result": {}}
    with pytest.raises(AccountError, match="does not recognise this API key"):
        acct.key_info()


def test_an_unauthorised_answer_without_a_body_still_reads_as_advice(account):
    acct, state = account
    state["status"], state["body"] = 401, b""
    with pytest.raises(AccountError, match="did not accept"):
        acct.key_info()


def test_a_cut_off_answer_is_asked_for_again_with_a_fresh_signature(fake_bybit):
    url, state = fake_bybit
    ticks = []

    def clock():     # a second later on every reading, so each signature has its own timestamp
        ticks.append(None)
        return NOW.timestamp() + len(ticks)

    acct = BybitAccount(Credentials(KEY, SECRET), base_url=url, clock=clock)
    state["routes"]["/v5/user/query-api"] = key_info()
    state["cut_off"]["/v5/user/query-api"] = 1
    assert acct.key_info().read_only
    assert len(state["requests"]) == 2
    stamps = [h["X-BAPI-TIMESTAMP"] for h in state["headers"]]
    assert stamps[0] != stamps[1]
    for path, headers in zip(state["requests"], state["headers"]):
        window = int(headers["X-BAPI-RECV-WINDOW"])
        assert headers["X-BAPI-SIGN"] == sign(SECRET, int(headers["X-BAPI-TIMESTAMP"]), KEY, window,
                                              urlsplit(path).query)


def out_of_date(late_ms: int) -> dict:
    """Bybit's refusal of a stamp, in Bybit's words: it got the request ``late_ms`` after its stamp."""
    sent = ms(NOW)
    return {"retCode": 10002, "result": {}, "retMsg": "invalid request, please check your server timestamp or "
            f"recv_window param: req_timestamp[{sent}],server_timestamp[{sent + late_ms}],recv_window[5000]"}


def bybit_time(ahead_ms: int) -> dict:
    """Bybit's public time, ``ahead_ms`` ahead of this computer's clock."""
    now = ms(NOW) + ahead_ms
    return ok({"timeSecond": str(now // 1000), "timeNano": str(now * 1_000_000)})


def test_a_refused_stamp_is_asked_again_by_bybits_clock(account):
    # this computer's clock 7.6 s behind Bybit's, as the trading laptop once was after waking
    acct, state = account
    answers = iter([out_of_date(7_700), key_info()])
    state["routes"]["/v5/user/query-api"] = lambda query: next(answers)
    state["routes"]["/v5/market/time"] = bybit_time(7_600)
    state["routes"]["/v5/position/list"] = ok({"list": [], "nextPageCursor": ""})
    assert acct.key_info().read_only
    assert [urlsplit(p).path for p in state["requests"]] == ["/v5/user/query-api", "/v5/market/time",
                                                            "/v5/user/query-api"]
    again = state["headers"][2]
    assert again["X-BAPI-TIMESTAMP"] == str(ms(NOW) + 7_600)
    assert again["X-BAPI-SIGN"] == sign(SECRET, ms(NOW) + 7_600, KEY, int(again["X-BAPI-RECV-WINDOW"]),
                                        urlsplit(state["requests"][2]).query)
    assert "X-BAPI-API-KEY" not in state["headers"][1]       # the time is public: the key is not sent for it
    acct.positions()                                          # and later requests keep Bybit's clock
    assert state["headers"][3]["X-BAPI-TIMESTAMP"] == str(ms(NOW) + 7_600)


def test_refused_twice_with_the_clock_off_says_so(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = out_of_date(11_700)
    state["routes"]["/v5/market/time"] = bybit_time(11_600)
    with pytest.raises(AccountError) as refused:
        acct.key_info()
    assert str(refused.value) == ("Bybit refused the request twice: it reached Bybit 11.7 s after it was stamped, "
                                  "and Bybit allows 10. This computer's clock is 11.6 s behind Bybit's: check that "
                                  "it keeps time (chronyc tracking). It is asked again on the next refresh.")


def test_refused_twice_with_the_clock_right_blames_the_connection(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = out_of_date(6_200)
    state["routes"]["/v5/market/time"] = bybit_time(30)
    with pytest.raises(AccountError, match=r"reached Bybit 6\.2 s after it was stamped.* This computer's clock "
                                           r"agrees with Bybit's, so the connection to Bybit is slow right now"):
        acct.key_info()


def test_a_stamp_ahead_of_bybit_is_named(account):
    acct, state = account
    state["routes"]["/v5/user/query-api"] = out_of_date(-1_500)
    state["routes"]["/v5/market/time"] = bybit_time(-1_400)
    with pytest.raises(AccountError, match=r"stamped 1\.5 s ahead of Bybit's clock, and Bybit allows 1\. "
                                           r"This computer's clock is 1\.4 s ahead of Bybit's"):
        acct.key_info()


def test_when_bybits_clock_cannot_be_read_it_still_asks_again(account):
    acct, state = account
    answers = iter([out_of_date(5_400), key_info()])
    state["routes"]["/v5/user/query-api"] = lambda query: next(answers)
    state["garbled"]["/v5/market/time"] = 2          # both tries
    assert acct.key_info().read_only
    assert state["headers"][-1]["X-BAPI-TIMESTAMP"] == str(ms(NOW))      # its own clock, unchanged
    state["routes"]["/v5/user/query-api"] = out_of_date(5_400)
    state["garbled"]["/v5/market/time"] = 2
    acct2 = BybitAccount(Credentials(KEY, SECRET), base_url=acct.base_url, clock=lambda: NOW.timestamp())
    with pytest.raises(AccountError, match="could not read Bybit's clock to tell whether this computer's clock "
                                           "is off or the connection to Bybit is slow"):
        acct2.key_info()


def test_a_slow_reading_of_bybits_clock_is_not_trusted(fake_bybit):
    url, state = fake_bybit
    ticks = []

    def clock():      # two seconds pass on every reading: too slow to tell where Bybit read its clock
        ticks.append(None)
        return NOW.timestamp() + 2 * len(ticks)

    acct = BybitAccount(Credentials(KEY, SECRET), base_url=url, clock=clock)
    state["routes"]["/v5/user/query-api"] = out_of_date(5_400)
    state["routes"]["/v5/market/time"] = bybit_time(9_000)
    with pytest.raises(AccountError, match="could not read Bybit's clock"):
        acct.key_info()
    stamps = [int(h["X-BAPI-TIMESTAMP"]) for h in state["headers"] if "X-BAPI-TIMESTAMP" in h]
    assert stamps[1] - stamps[0] < 9_000             # not moved by the untrusted reading


# ---------------------------------------------------------------------------
# the /api/account endpoint


def test_without_a_key_the_panel_says_how_to_connect(fake_bybit):
    url, state = fake_bybit
    data = TestClient(create_app(demo=False)).get("/api/account").json()
    assert data == {"connected": False, "reason": "no_key"}     # the page says where the key goes, no path
    assert state["requests"] == []


def test_a_credentials_problem_is_shown_on_the_page():
    data = TestClient(create_app(demo=False, account_problem="BYBIT_API_SECRET is not set.")).get("/api/account").json()
    assert data["connected"] is False and data["reason"] == "problem"
    assert "BYBIT_API_SECRET" in data["message"]


def test_demo_positions_are_valued_after_fees():
    data = TestClient(create_app(demo=True)).get("/api/account?fee_rate_pct=0.03").json()
    assert data["connected"] and data["source"] == "demo"
    legs = [leg for g in data["groups"] for leg in g["legs"]]
    assert legs and any(leg["side"] == "sell" for leg in legs)
    for leg in legs:
        assert leg["pnl"] == pytest.approx(leg["value"] - leg["paid"] - leg["closing_fees"])
        assert leg["entry"]["iv"] > 0 and leg["iv_now"] > 0
    t = data["totals"]
    assert t["pnl"] == pytest.approx(sum(leg["pnl"] for leg in legs))
    assert t["value"] == pytest.approx(sum(leg["value"] for leg in legs))


def demo_symbols(coin: str = "BTC"):
    """A call and a put a little out of the money, in a demo expiry at least five days away."""
    chain = DemoSource().chain(coin)
    expiry = next(e for e in chain.expiries if e.days >= 5)
    call = next(r.call.symbol for r in expiry.rows if r.strike >= expiry.forward * 1.03)
    put = next(r.put.symbol for r in reversed(expiry.rows) if r.strike <= expiry.forward * 0.97)
    return call, put


def account_app(url: str, state: dict, alerts: AlertSetup | None = None) -> TestClient:
    """The app on demo prices, reading positions through the real client from the fake Bybit."""
    acct = BybitAccount(Credentials(KEY, SECRET), base_url=url)
    state["routes"]["/v5/user/query-api"] = key_info(1, (datetime.now(timezone.utc) + timedelta(days=60))
                                                     .strftime("%Y-%m-%dT%H:%M:%SZ"))
    state["routes"]["/v5/execution/list"] = ok({"list": [], "nextPageCursor": ""})
    state["routes"]["/v5/order/realtime"] = ok({"list": [], "nextPageCursor": ""})
    return TestClient(create_app(demo=True, account=acct, alerts=alerts))


@pytest.fixture
def live_account(fake_bybit):
    url, state = fake_bybit
    return account_app(url, state), state


@pytest.fixture
def alerting_account(fake_bybit):
    """As live_account, with alerts posted to a webhook on the fake server."""
    url, state = fake_bybit
    setup = AlertSetup(AlertStore(None), DiscordWebhook(f"{url}/api/webhooks/1/abc"))
    return account_app(url, state, setup), state


def test_live_positions_are_grouped_by_expiry(live_account):
    client, state = live_account
    call, put = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call, avg="900"), position_row(put, "Sell", "1", "500")],
                                               "nextPageCursor": ""})
    data = client.get("/api/account").json()
    assert data["connected"] and data["source"] == "bybit"
    assert data["key"]["read_only"] and 59 < data["key"]["days_left"] <= 60
    [group] = data["groups"]
    assert {leg["symbol"] for leg in group["legs"]} == {call, put}
    assert group["view"]["ok"] is False            # a sold put on its own cannot be viewed with the call
    sold = next(leg for leg in group["legs"] if leg["symbol"] == put)
    assert sold["side"] == "sell" and sold["paid"] == pytest.approx(-500.0)
    # no fills came back, so there is no entry to show and no entry fees to count
    assert sold["entry"] is None and sold["entry_fees"] is None


def test_each_order_says_what_it_would_do_to_what_you_hold(live_account):
    client, state = live_account
    call, put = demo_symbols()
    eth_call, _ = demo_symbols("ETH")
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call, size="2"),
                                                        position_row(put, "Sell", "1", "500")], "nextPageCursor": ""})
    state["routes"]["/v5/order/realtime"] = ok({"list": [
        order_row(eth_call, "Buy", "1", "1"),
        order_row(call, "Sell", "1", "1"),
        order_row(call, "Buy", "1", "1"),
        order_row(put, "Buy", "3", "3"),
        order_row(put, "Buy", "3", "3", reduce_only=True),
    ], "nextPageCursor": ""})
    data = client.get("/api/account").json()
    assert data["orders_problem"] is None
    orders = data["orders"]
    effect = {(o["symbol"], o["side"], o["reduce_only"]): (o["effect"], o["held_size"]) for o in orders}
    assert effect == {
        (call, "sell", False): ("closes", 2.0),       # half of what is held
        (call, "buy", False): ("adds", 2.0),
        (put, "buy", False): ("flips", 1.0),          # buys back the one sold, then holds two
        (put, "buy", True): ("closes", 1.0),          # reduce-only stops at buying back the one sold
        (eth_call, "buy", False): ("opens", None),    # a coin with no position, priced all the same
    }
    [group] = data["groups"]
    assert {o["key"] for o in orders if o["coin"] == "BTC"} == {group["key"]}
    assert all(o["mark"] > 0 for o in orders)
    assert [o["coin"] for o in orders] == ["BTC"] * 4 + ["ETH"]


def test_orders_that_cannot_be_read_leave_your_positions_on_show(live_account):
    client, state = live_account
    call, _ = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call)], "nextPageCursor": ""})
    state["routes"]["/v5/order/realtime"] = {"retCode": 10006, "retMsg": "Too many visits!", "result": {}}
    data = client.get("/api/account").json()
    assert data["connected"] and data["groups"][0]["legs"][0]["symbol"] == call
    assert data["orders"] == []
    assert data["orders_problem"].startswith("Your open orders could not be read") and "10006" in data["orders_problem"]


def test_demo_orders_show_a_take_profit_and_an_order_placed_by_volatility():
    data = TestClient(create_app(demo=True)).get("/api/account").json()
    orders = data["orders"]
    assert any(o["effect"] == "closes" and o["reduce_only"] for o in orders)
    assert any(o["iv"] and o["effect"] == "opens" and o["filled"] > 0 for o in orders)
    assert all(o["mark"] > 0 for o in orders)


def test_a_bought_option_can_be_viewed_at_its_entry(live_account):
    client, state = live_account
    call, _ = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call, avg="900")], "nextPageCursor": ""})
    group = client.get("/api/account").json()["groups"][0]
    assert group["view"] == {"ok": True, "reason": None}


def test_a_key_that_can_trade_is_refused_before_positions_are_read(live_account):
    client, state = live_account
    state["routes"]["/v5/user/query-api"] = key_info(read_only=0)
    data = client.get("/api/account").json()
    assert data["connected"] is False and data["reason"] == "not_read_only"
    assert not any("/v5/position/list" in p for p in state["requests"])


def test_an_option_missing_from_the_chain_does_not_hide_the_others(live_account):
    client, state = live_account
    call, _ = demo_symbols()
    gone = "BTC-2JAN26-100000-C-USDT"
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call), position_row(gone)], "nextPageCursor": ""})
    data = client.get("/api/account").json()
    legs = {leg["symbol"]: leg for g in data["groups"] for leg in g["legs"]}
    assert legs[call]["priced"] and not legs[gone]["priced"]
    assert data["totals"]["unpriced"] == 1
    assert data["totals"]["value"] == pytest.approx(legs[call]["value"])


def test_bybit_refusing_the_key_is_shown_without_the_secret(live_account):
    client, state = live_account
    state["routes"]["/v5/user/query-api"] = {"retCode": 33004, "retMsg": "Your api key has expired", "result": {}}
    r = client.get("/api/account")
    assert r.status_code == 200
    data = r.json()
    assert data["connected"] is False and data["reason"] == "problem"
    assert "expired" in data["message"]
    assert SECRET not in r.text


def test_other_bybit_errors_are_a_bad_gateway(live_account):
    client, state = live_account
    state["routes"]["/v5/position/list"] = {"retCode": 10006, "retMsg": "Too many visits!", "result": {}}
    r = client.get("/api/account")
    assert r.status_code == 502
    assert "10006" in r.json()["detail"] and SECRET not in r.text


# ---------------------------------------------------------------------------
# viewing a held position in the what-if tools


def test_analyze_uses_your_entry_prices_and_the_fees_you_paid():
    call, _ = demo_symbols()
    client = TestClient(create_app(demo=True))
    body = {"coin": "BTC", "legs": [{"symbol": call, "side": "buy", "quantity": 2, "entry_price": 123.0}],
            "entry_fees": 7.5}
    data = client.post("/api/analyze", json=body).json()
    assert data["legs"][0]["entry_price"] == 123.0
    assert data["max_loss"] == pytest.approx(2 * 123.0 + 7.5, rel=1e-6)


def test_the_app_answers_only_to_its_own_host_names():
    client = TestClient(create_app(demo=True, allowed_hosts=["127.0.0.1", "localhost"]), base_url="http://127.0.0.1:8000")
    assert client.get("/api/account").status_code == 200
    # a page on another site, pointed at this computer by DNS rebinding, names its own host
    assert client.get("/api/account", headers={"Host": "attacker.example:8000"}).status_code == 400


def test_a_position_too_large_for_the_builder_is_shown_but_not_viewable(live_account):
    client, state = live_account
    call, _ = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call, size="20000")], "nextPageCursor": ""})
    group = client.get("/api/account").json()["groups"][0]
    assert group["legs"][0]["priced"] and group["view"]["ok"] is False
    assert "10,000" in group["view"]["reason"]


def test_positions_bybit_keeps_cutting_off_read_as_unreachable(live_account):
    client, state = live_account
    state["routes"]["/v5/position/list"] = ok({"list": [], "nextPageCursor": ""})
    state["cut_off"]["/v5/position/list"] = 99
    r = client.get("/api/account")
    assert r.status_code == 503 and "Could not reach Bybit" in r.json()["detail"]


def test_a_demo_entry_holds_when_its_strike_leaves_the_demo_chain():
    # near expiry the demo chain lists finer strikes, so a strike picked earlier can drop out
    call, _ = demo_symbols()
    strike = parse_symbol(call).strike
    off_list = call.replace(f"-{strike:g}-", f"-{strike + 1:g}-")
    held_off = HeldOption(symbol=off_list, side=1, size=1.0, avg_price=500.0, mark_price=500.0,
                          unrealised_pnl=0.0, created=None)
    entry = DemoAccount(DemoSource()).entry(held_off)
    assert entry is not None and entry.complete


# ---------------------------------------------------------------------------
# Discord alerts through the app


def hold_cheap_call(state) -> str:
    """A demo call held at 1 USDT, so it is far above its profit level."""
    call, _ = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(call, avg="1")], "nextPageCursor": ""})
    return call


def test_each_position_carries_its_result_and_alert_levels(alerting_account):
    client, state = alerting_account
    call = hold_cheap_call(state)
    data = client.get("/api/account").json()
    g = data["groups"][0]
    assert g["key"] == f"BTC-{call.split('-')[1]}" and g["pnl_pct"] > 100
    assert (g["alerts"]["profit_pct"], g["alerts"]["loss_pct"]) == (100, -50)
    assert data["alerts"]["sending"] and not data["alerts"]["checking"]


def test_a_position_past_its_level_alerts_discord_once(alerting_account):
    client, state = alerting_account
    hold_cheap_call(state)
    first = client.post("/api/alerts/check", json={}).json()
    again = client.post("/api/alerts/check", json={}).json()
    assert len(first["sent"]) == 1 and again["sent"] == []
    assert [path for path, _ in state["posted"]] == ["/api/webhooks/1/abc"]
    assert state["posted"][0][1]["content"].startswith("**Profit alert: BTC")
    assert client.get("/api/account").json()["groups"][0]["alerts"]["profit_fired"]


def test_alerts_switched_off_send_nothing(alerting_account):
    client, state = alerting_account
    hold_cheap_call(state)
    assert client.put("/api/alerts", json={"enabled": False}).json()["enabled"] is False
    assert client.post("/api/alerts/check", json={}).json()["sent"] == []
    assert state["posted"] == []


def test_alert_levels_are_set_for_one_position(alerting_account):
    client, _ = alerting_account
    r = client.put("/api/alerts/HYPE-25DEC26", json={"profit_pct": 60, "loss_on": False})
    assert r.status_code == 200 and r.json()["profit_pct"] == 60 and not r.json()["loss_on"]
    assert client.get("/api/alerts").json()["positions"]["HYPE-25DEC26"]["profit_pct"] == 60
    refused = client.put("/api/alerts/HYPE-25DEC26", json={"loss_pct": 20})
    assert refused.status_code == 422 and refused.json()["detail"] == "The loss level must be between -100% and 0%."
    assert client.put("/api/alerts/not-a-position", json={"profit_pct": 60}).status_code == 422


def test_a_test_message_reaches_the_webhook(alerting_account):
    client, state = alerting_account
    assert client.post("/api/alerts/test", json={}).json() == {"sent": True}
    assert "Simple Options can post here" in state["posted"][0][1]["content"]


def test_without_a_webhook_the_page_is_told_why():
    setup = AlertSetup(AlertStore(None), problem="Add DISCORD_WEBHOOK_URL to .env and restart Simple Options to send alerts.")
    client = TestClient(create_app(demo=True, alerts=setup))
    r = client.post("/api/alerts/test", json={})
    assert r.status_code == 409 and "DISCORD_WEBHOOK_URL" in r.json()["detail"]
    assert client.get("/api/account").json()["alerts"]["sending"] is False


def test_another_site_cannot_make_the_app_post_to_discord(alerting_account):
    # a form or plain-text POST is what a page elsewhere can send without the browser asking first
    client, state = alerting_account
    for headers in ({"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}, {}):
        assert client.post("/api/alerts/test", content=b"{}", headers=headers).status_code == 415
        assert client.post("/api/alerts/check", content=b"{}", headers=headers).status_code == 415
    assert state["posted"] == []


def test_the_alert_timer_runs_with_the_server_only(fake_bybit, monkeypatch):
    # building the app starts nothing; serving it starts the checks, and stopping it ends them
    monkeypatch.setattr("simple_options.app.server.FIRST_CHECK_SECONDS", 0)
    url, state = fake_bybit
    hold_cheap_call(state)
    setup = AlertSetup(AlertStore(None), DiscordWebhook(f"{url}/api/webhooks/1/abc"), checking=True)
    client = account_app(url, state, setup)
    assert state["posted"] == []
    with client:
        for _ in range(100):
            if state["posted"]:
                break
            time.sleep(0.05)
    assert len(state["posted"]) == 1 and state["posted"][0][1]["content"].startswith("**Profit alert: BTC")


# ---------------------------------------------------------------------------
# what each position needs from the price


def test_the_outlook_is_worked_out_only_when_asked_for():
    client = TestClient(create_app(demo=True))
    plain = client.get("/api/account").json()
    assert plain["books"] is None and all("outlook" not in g for g in plain["groups"])
    data = client.get("/api/account?outlook=true").json()
    for g in data["groups"]:
        o = g["outlook"]
        assert g["outlook_problem"] is None and o["expiry"] == g["expiry"]
        assert any(lv["kind"] == "breakeven" for lv in o["levels"])
        assert 0 < o["chance_of_profit"] < 1 and len(o["market_range"]) == 5
        assert o["decay"][-1]["at_expiry"] and o["decay"][-1]["at"] == g["expiry"]
        # today's result, read the way the panel reads it, to within the model's distance from Bybit's marks
        assert o["pnl_now"] == pytest.approx(g["pnl"], abs=0.02 * g["cost"])


def test_a_coin_held_on_two_dates_is_also_shown_all_together():
    data = TestClient(create_app(demo=True)).get("/api/account?outlook=true").json()
    btc = [g["key"] for g in data["groups"] if g["coin"] == "BTC"]
    [book] = data["books"]
    assert book["coin"] == "BTC" and book["keys"] == btc and book["left_out"] == []
    first = next(g for g in data["groups"] if g["key"] == btc[0])
    assert book["horizon"] == first["expiry"]
    for row in book["rows"]:
        assert row["total"] == pytest.approx(sum(row["pnls"])) and len(row["pnls"]) == 2
    assert book["pnl_now"] == pytest.approx(sum(g["outlook"]["pnl_now"] for g in data["groups"] if g["coin"] == "BTC"))


def test_the_profit_alert_level_follows_the_alert_setting():
    client = TestClient(create_app(demo=True))
    eth = next(g for g in client.get("/api/account").json()["groups"] if g["coin"] == "ETH")
    client.put(f"/api/alerts/{eth['key']}", json={"profit_pct": 20})
    g = next(g for g in client.get("/api/account?outlook=true").json()["groups"] if g["key"] == eth["key"])
    [level] = [lv for lv in g["outlook"]["levels"] if lv["kind"] == "profit_alert"]
    assert level["pnl"] == pytest.approx(0.2 * g["cost"])
    client.put(f"/api/alerts/{eth['key']}", json={"profit_on": False})
    g = next(g for g in client.get("/api/account?outlook=true").json()["groups"] if g["key"] == eth["key"])
    assert not [lv for lv in g["outlook"]["levels"] if lv["kind"] == "profit_alert"]


def test_a_position_the_builder_cannot_take_says_why_it_has_no_outlook(live_account):
    client, state = live_account
    _, put = demo_symbols()
    state["routes"]["/v5/position/list"] = ok({"list": [position_row(put, side="Sell")], "nextPageCursor": ""})
    data = client.get("/api/account?outlook=true").json()
    [g] = data["groups"]
    assert g["outlook"] is None and g["outlook_problem"] == g["view"]["reason"] and g["outlook_problem"]
    assert data["books"] == []
