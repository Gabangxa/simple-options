"""FastAPI server: serves the web app and a small JSON API over the core."""

from __future__ import annotations

import contextlib
import threading
import traceback
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from ..account import AccountError, DemoAccount, HeldOption, KeyInfo, OpenOrder, order_effect
from ..alerts import (
    CHECK_SECONDS,
    FIRST_CHECK_SECONDS,
    POSITION_KEY,
    REARM_POINTS,
    AlertSetup,
    AlertStore,
    DeliveryError,
    DiscordWebhook,
)
from ..alerts import check as check_positions
from ..black76 import greeks
from ..deribit import DemoDeribit, DeribitSource
from ..finder import View, find_trades
from ..gamma import breakeven_move, daily_moves_pct, gross_gamma, realized_vol, rms_move_pct
from ..hedging import (
    FUNDING_PCT,
    MAX_DAYS,
    TAKER_FEE_PCT,
    HedgeCosts,
    HedgeRule,
    paths_for,
    replay,
    simulate,
    whole_days_left,
)
from ..market import BybitSource, Chain, DemoSource
from ..marketread import (
    BENCHMARK,
    LOOKBACK_MAX,
    read_benchmark,
    read_crowd,
    read_expiry,
    read_price,
    read_vol_index,
    realized_by_window,
)
from ..outlook import Book, Outlook, book_outlook, position_outlook
from ..position import FeeSchedule, Leg, Position, PositionError
from ..smile import Smile, VolRule
from ..symbols import parse_symbol, year_fraction

STATIC = Path(__file__).parent / "static"
# sorts after every real expiry
LAST = datetime.max.replace(tzinfo=timezone.utc)
# Daily moves shown against the break-even line; one more close than that is fetched.
HISTORY_MOVES = 30


class LegIn(BaseModel):
    symbol: str
    side: str = Field(pattern="^(buy|sell)$")
    quantity: float = Field(gt=0, le=10_000)
    # the price you got, for a position already held; None prices it at today's market
    entry_price: float | None = Field(None, ge=0, le=1e9)


class AnalyzeIn(BaseModel):
    coin: str
    legs: list[LegIn]
    move_pct: float = Field(0.0, ge=-95, le=500)
    days_elapsed: float = Field(0.0, ge=0)
    iv_change: float = Field(0.0, ge=-90, le=200)
    price_at: str = Field("market", pattern="^(market|mark)$")
    include_fees: bool = True
    fee_rate_pct: float = Field(0.03, ge=0, le=1)   # trading fee rate, percent of the index price
    entry_fees: float | None = Field(None, ge=0, le=1e9)   # what was paid to open a position already held
    # how each leg's IV responds when the what-if price moves; see simple_options.smile
    vol_rule: VolRule = VolRule.SKEW


class FindIn(BaseModel):
    coin: str
    expiry: str = Field(min_length=1, max_length=16)    # expiry code, such as 27DEC26
    low: float = Field(gt=0, le=1e12)                   # your range for the price at expiry
    high: float = Field(gt=0, le=1e12)
    price_at: str = Field("market", pattern="^(market|mark)$")
    include_fees: bool = True
    fee_rate_pct: float = Field(0.03, ge=0, le=1)


class AlertsIn(BaseModel):
    enabled: bool


class LevelsIn(BaseModel):
    """A position's alert levels in percent of what you paid; a field left out stays as it is.

    The ranges are checked by the alert settings, which say in words what a level must be.
    """
    profit_on: bool | None = None
    profit_pct: float | None = None
    loss_on: bool | None = None
    loss_pct: float | None = None


class HedgeSimIn(BaseModel):
    coin: str
    legs: list[LegIn]
    price_at: str = Field("market", pattern="^(market|mark)$")
    mode: str = Field(pattern="^(simulated|replay)$")
    days: int = Field(ge=1, le=MAX_DAYS)
    rule: str = Field(pattern="^(time|band)$")
    every_hours: Literal[1, 4, 8, 24] = 24
    band: Literal[0.05, 0.10, 0.20] = 0.10        # delta per bought option
    vol: float | None = None     # decimal; checked, and used, in simulated mode only
    fee_pct: float = Field(TAKER_FEE_PCT, ge=0, le=1)
    funding_pct: float = Field(FUNDING_PCT, ge=-1, le=1)


def position_from_legs(
    chain: Chain, legs: list[LegIn], price_at: str, fee_rate: float | None = None,
    entry_fees: float | None = None, vol_rule: VolRule | None = None,
) -> tuple[Position, float, list[dict]]:
    """The position the legs describe, entered at today's prices, with its forward and each leg's details.

    Analyze and the hedge simulator both build positions here, so they price them the same way.
    ``fee_rate`` is Bybit's option trading fee rate as a decimal; None leaves option fees out.
    A leg with an ``entry_price`` is entered at that price, and ``entry_fees`` replaces the
    worked-out opening fees: both describe a position already held.
    ``vol_rule`` gives the position its expiry's smile, for the chance of profit and for how
    IV responds to the price; None leaves each leg at its own IV, as the hedge simulator needs.
    """
    built: list[Leg] = []
    forward = None
    smile = None
    details = []
    for item in legs:
        try:
            expiry, quote = chain.find(item.symbol)
        except KeyError as exc:
            raise HTTPException(
                409, f"{item.symbol} is no longer listed. Remove it and pick another strike."
            ) from exc
        if quote.mark_iv <= 0:
            raise HTTPException(
                409,
                f"Bybit has no implied volatility for {item.symbol} right now, so it cannot be valued. "
                "Try another strike.",
            )
        parsed = parse_symbol(item.symbol)
        side = 1 if item.side == "buy" else -1
        if item.entry_price is not None:
            entry = item.entry_price
        elif price_at == "mark":
            entry = quote.mark
        else:
            entry = quote.ask if side == 1 else quote.bid
            if entry <= 0:
                raise HTTPException(
                    409,
                    f"Nobody is currently {'selling' if side == 1 else 'bidding for'} "
                    f"{item.symbol}, so there is no price to {item.side} at. Try another strike "
                    "or switch pricing to mark.",
                )
        built.append(Leg(parsed.option_type, parsed.strike, parsed.expiry, item.quantity,
                         side, entry, quote.mark_iv, item.symbol))
        forward = expiry.forward
        if vol_rule is not None and smile is None:
            smile = Smile.from_expiry(expiry, chain.as_of)
        details.append({
            "symbol": item.symbol, "side": item.side, "quantity": item.quantity,
            "strike": parsed.strike, "type": parsed.option_type.value,
            "entry_price": entry, "mark": quote.mark, "mark_iv": quote.mark_iv,
            "spread_iv_points": quote.spread_iv_points,
        })
    fees = FeeSchedule.bybit(chain.coin, built[0].expiry, fee_rate) if fee_rate is not None and built else None
    try:
        position = Position(built, fees, index=forward, entry_fees=entry_fees,
                            smile=smile, vol_rule=vol_rule or VolRule.STRIKE)
    except PositionError as exc:
        raise HTTPException(422, str(exc)) from exc
    return position, forward, details


def create_app(
    demo: bool = False, account=None, account_problem: str | None = None,
    allowed_hosts: list[str] | None = None, alerts: AlertSetup | None = None,
) -> FastAPI:
    """The app. ``account`` reads your Bybit positions; demo mode brings its own sample one.

    ``account_problem`` is why no account could be set up, such as a key without its secret,
    shown on the page in place of your positions. ``allowed_hosts`` limits the host names
    the app answers to. ``alerts`` is where alert settings are kept and sent; without one they
    are kept in memory and nothing is sent.
    """
    source = DemoSource() if demo else BybitSource()
    # read only, for the market read: where traders hold options, and the implied volatility index
    deribit = DemoDeribit() if demo else DeribitSource()
    if account is None and demo:
        account = DemoAccount(source)
    alerts = alerts or AlertSetup(AlertStore(None))
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # Checking starts with the server, not with the app object, so building one (as the
        # tests do) never starts a timer that posts to Discord.
        stop = threading.Event()
        if alerts.checking and alerts.notifier is not None and account is not None:
            threading.Thread(target=keep_checking, args=(stop,), name="alerts", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="Simple Options", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    if allowed_hosts:
        # A web page on another site can point its own name at 127.0.0.1 and then read this
        # app as if it were that site (DNS rebinding). Answering only to the names the app is
        # opened by stops that, and keeps your positions on this computer.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    @app.middleware("http")
    async def revalidate(request, call_next):
        # The page's files carry no lifetime of their own, so a browser may keep running an old
        # script for a while after the app is updated and restarted. "no-cache" makes it check
        # first, which on this computer costs nothing.
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc: RequestValidationError):
        # FastAPI's own answer repeats the input, and a NaN or Infinity from the body cannot be
        # written back as JSON, so the request would fail with a 500. Where and why is all the page reads.
        detail = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    def from_source(fetch, not_found: str):
        # One mapping from source errors to HTTP errors, shared by every endpoint that reads the market.
        try:
            return fetch()
        except AccountError:
            raise     # a key Bybit refused: the caller shows it as advice, not as an outage
        except KeyError as exc:
            raise HTTPException(404, not_found) from exc
        except urllib.error.HTTPError as exc:
            # Before URLError, which it subclasses: Bybit was reached and answered with an error status.
            raise HTTPException(502, f"Bybit answered with an error: HTTP {exc.code} {exc.reason}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HTTPException(
                503,
                "Could not reach Bybit. Check your internet connection, or start the app "
                "with --demo to use sample data.",
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc

    def load_chain(coin: str):
        return from_source(lambda: source.chain(coin.upper()), f"No options found for {coin}.")

    @app.get("/api/status")
    def status():
        return {"source": source.name}

    @app.get("/api/coins")
    def coins():
        return {"source": source.name, "coins": from_source(source.coins, "Bybit did not list any option coins.")}

    @app.get("/api/chain/{coin}")
    def chain(coin: str):
        return load_chain(coin).to_dict()

    @app.get("/api/history/{coin}")
    def history(coin: str):
        coin = coin.upper()
        past = from_source(
            lambda: source.history(coin, days=HISTORY_MOVES + 1),
            f"No daily price history found for {coin}.",
        )
        closes = [c.close for c in past.closes]
        moves = daily_moves_pct(closes)
        # Each move belongs to the day it ended on, so the oldest close only anchors the first move.
        shown = list(zip(past.closes[1:], moves))[-HISTORY_MOVES:]
        return {
            "coin": past.coin,
            "symbol": past.symbol,
            "source": past.source,
            "as_of": past.as_of.isoformat(),
            "days": [{"date": c.date.isoformat(), "close": c.close, "move_pct": m} for c, m in shown],
            "realized_vol_7d": realized_vol(closes, 7),
            "realized_vol_30d": realized_vol(closes, 30),
            "rms_daily_move_pct_30d": rms_move_pct(closes, 30),
        }

    def attempt(fetch, venue: str, missing: str):
        """(what ``fetch`` returns, None), or (None, why not) for a market read that can do without it."""
        try:
            return fetch(), None
        except KeyError:
            return None, missing
        except urllib.error.HTTPError as exc:
            return None, f"{venue} answered with an error: HTTP {exc.code} {exc.reason}."
        except (urllib.error.URLError, TimeoutError, OSError):
            return None, f"Could not reach {venue}."
        except RuntimeError as exc:
            return None, str(exc)

    @app.get("/api/market-read/{coin}")
    def market_read(coin: str):
        coin = coin.upper()
        no_perpetual = f"Bybit has no {coin} USDT perpetual"
        # The market as a whole, read through BTC; for BTC itself its own readings say it.
        benchmark = None if coin == BENCHMARK else BENCHMARK
        # Up to eight reads from two exchanges, each about a second when not cached: side by side, not in turn.
        with ThreadPoolExecutor(max_workers=8) as pool:
            reads = [pool.submit(attempt, *a) for a in (
                (lambda: source.history(coin, days=LOOKBACK_MAX + 1), "Bybit",
                 f"{no_perpetual}, so there are no past moves to compare with."),
                (lambda: source.crowd(coin), "Bybit", f"{no_perpetual} to read."),
                (lambda: deribit.open_interest(coin), deribit.name, f"Deribit lists no {coin} options."),
                (lambda: deribit.vol_index(coin), deribit.name, f"Deribit has no volatility index for {coin}."),
                (lambda: source.ticker(coin), "Bybit", f"{no_perpetual} to read its price from."),
            )]
            if benchmark:
                bench_reads = [pool.submit(attempt, *a) for a in (
                    (lambda: source.ticker(benchmark), "Bybit", f"Bybit has no {benchmark} USDT perpetual."),
                    (lambda: source.history(benchmark, days=LOOKBACK_MAX + 1), "Bybit",
                     f"Bybit has no {benchmark} USDT perpetual."),
                    (lambda: deribit.vol_index(benchmark), deribit.name,
                     f"Deribit has no volatility index for {benchmark}."),
                )]
            chain = load_chain(coin)
        ((past, history_problem), (crowd, crowd_problem), (held, positioning_problem), (index, index_problem),
         (ticker, price_problem)) = (r.result() for r in reads)
        closes = [c.close for c in past.closes] if past else None
        bench, bench_problem = None, None
        if benchmark:
            (bench_ticker, bench_problem), (bench_past, _), (bench_index, _) = (r.result() for r in bench_reads)
            if bench_ticker is not None:
                # its 7-day move and volatility index are extra: the 24-hour move stands without them
                bench = asdict(read_benchmark(
                    bench_ticker, [c.close for c in bench_past.closes] if bench_past else None, closes,
                    read_vol_index(bench_index) if bench_index else None))
        if positioning_problem:
            positioning_problem += " Open contracts shown are Bybit's alone."
        elif not held:
            positioning_problem = f"Deribit lists no {coin} options, so open contracts shown are Bybit's alone."
        if index is None and index_problem is None:
            index_problem = "Deribit publishes a volatility index for BTC and ETH only."
        return {
            "coin": chain.coin,
            "source": chain.source,
            "as_of": chain.as_of.isoformat(),
            "realized": realized_by_window(closes),
            "history_problem": history_problem,
            "vol_index": asdict(read_vol_index(index)) if index else None,
            "vol_index_problem": index_problem,
            "crowd": asdict(read_crowd(crowd)) if crowd else None,
            "crowd_problem": crowd_problem,
            "price": asdict(read_price(ticker, closes)) if ticker else None,
            "price_problem": price_problem,
            "benchmark": bench,
            "benchmark_problem": bench_problem,
            "positioning_problem": positioning_problem,
            "expiries": [asdict(read_expiry(e, chain.as_of, closes, held or [])) for e in chain.expiries],
        }

    @app.post("/api/analyze")
    def analyze(body: AnalyzeIn):
        chain = load_chain(body.coin)
        fee_rate = body.fee_rate_pct / 100 if body.include_fees else None
        position, forward, details = position_from_legs(
            chain, body.legs, body.price_at, fee_rate, body.entry_fees, body.vol_rule,
        )
        fees = position.fees if position.fees_on else None

        result = position.analyze(
            forward, chain.as_of, move_pct=body.move_pct,
            days_elapsed=body.days_elapsed, iv_change=body.iv_change,
        )
        # Optional overlay, read from today's Greeks. It only adds numbers; the position is unchanged.
        today = result.now
        move = breakeven_move(today.gamma, today.theta, gross_gamma(position, forward, chain.as_of))
        out = asdict(result)
        out.update({
            "legs": details,
            "forward": forward,
            "expiry": position.expiry.astimezone(timezone.utc).isoformat(),
            "as_of": chain.as_of.isoformat(),
            "reference_iv": position.reference_vol(),
            "vol_rule": position.vol_rule.value,
            "smile_used": position.smile is not None,
            "source": chain.source,
            "gamma_trading": {
                "long_gamma": move is not None,
                "breakeven_move": move,
                "breakeven_move_pct": None if move is None else 100.0 * move / forward,
                "gamma": today.gamma,
                "theta": today.theta,
            },
            "fee_rate_pct": body.fee_rate_pct if fees else 0.0,
            "delivery_fee_rate_pct": fees.delivery_rate * 100 if fees else 0.0,
            "delivery_fee_applies": bool(fees and fees.charge_delivery),
        })
        return out

    def key_out(info: KeyInfo) -> dict:
        days_left = None
        if info.expires is not None:
            days_left = (info.expires - datetime.now(timezone.utc)).total_seconds() / 86400.0
        return {
            "fingerprint": account.fingerprint, "read_only": info.read_only,
            "expires": info.expires.isoformat() if info.expires else None, "days_left": days_left,
        }

    def chain_for(coin: str, chains: dict) -> Chain | HTTPException:
        """The coin's chain, read once for the whole panel; why it could not be read, if it could not."""
        if coin not in chains:
            try:
                chains[coin] = load_chain(coin)
            except HTTPException as exc:
                chains[coin] = exc
        return chains[coin]

    def held_leg(held: HeldOption, chains: dict, fee_rate: float) -> dict:
        """One option you hold, valued at Bybit's mark as if closed now, after the fees to open and close it."""
        try:
            option = parse_symbol(held.symbol)
        except ValueError:
            option = None
        leg = {
            "symbol": held.symbol, "side": "buy" if held.side == 1 else "sell", "size": held.size,
            "avg_price": held.avg_price, "bybit_pnl": held.unrealised_pnl,
            "coin": option.base if option else None, "strike": option.strike if option else None,
            "type": option.option_type.value if option else None,
            "priced": False, "reason": None, "entry": None, "entry_fees": None, "entry_problem": None,
        }
        premium = held.side * held.size * held.avg_price
        if option is None:
            leg.update(reason=f"{held.symbol} is not an option symbol Simple Options can read.", paid=premium)
            return leg
        try:
            entry = account.entry(held)
        except AccountError:
            raise
        except (OSError, RuntimeError) as exc:
            # the trade history is extra detail: the value and profit still stand without it
            entry, leg["entry_problem"] = None, f"Your fills could not be read: {exc}"
        if entry is not None:
            leg["entry_fees"] = entry.fees
            leg["entry"] = {
                "opened": entry.opened.isoformat(), "index_price": entry.index_price,
                "underlying_price": entry.underlying_price, "iv": entry.iv, "complete": entry.complete,
            }
        # fees not found in your history are left out, rather than guessed
        leg["paid"] = premium + (entry.fees if entry else 0.0)

        chain = chain_for(option.base, chains)
        if isinstance(chain, HTTPException):
            leg["reason"] = chain.detail
            return leg
        no_iv = "Bybit has no implied volatility for it right now, so it cannot be valued."
        try:
            expiry, quote = chain.find(held.symbol)
        except KeyError:
            leg["reason"] = "Not in Bybit's list of options right now: it may be expiring or settling."
            return leg
        # greeks() takes a volatility of zero (and returns the payoff's), so a missing one is caught here
        if not quote.mark_iv > 0:
            leg["reason"] = no_iv
            return leg
        try:
            g = greeks(expiry.forward, option.strike, year_fraction(expiry.expiry, chain.as_of),
                       quote.mark_iv, option.option_type)
        except ValueError:
            leg["reason"] = no_iv
            return leg
        signed = held.side * held.size
        closing = FeeSchedule.bybit(option.base, option.expiry, fee_rate).trade(expiry.forward, quote.mark, held.size)
        value = signed * quote.mark
        pnl = value - leg["paid"] - closing
        leg.update({
            "priced": True, "mark": quote.mark, "iv_now": quote.mark_iv, "forward": expiry.forward,
            "value": value, "closing_fees": closing, "pnl": pnl,
            "pnl_pct": 100.0 * pnl / abs(premium) if premium else None,
            "delta": signed * g.delta, "gamma": signed * g.gamma, "theta": signed * g.theta,
        })
        return leg

    def held_group(legs: list[dict], chains: dict, fee_rate: float) -> tuple[dict, tuple[Position, float] | None]:
        """The options you hold in one coin and expiry, and whether the what-if tools can take them together.

        With the group comes the position they make, at your entry prices with its expiry's smile, and
        its forward; None when the what-if tools cannot take it.
        """
        if legs[0]["coin"] is None:
            # a symbol that could not be read sits alone, with the reason on its row
            return {"coin": None, "code": legs[0]["symbol"], "expiry": None, "days_to_expiry": None,
                    "entry_fees": 0.0, "legs": legs, "key": None, "cost": None, "pnl": None, "pnl_pct": None,
                    "view": {"ok": False, "reason": legs[0]["reason"]}}, None
        first = parse_symbol(legs[0]["symbol"])
        chain = chains.get(first.base)
        view = {"ok": False, "reason": "Some of these options cannot be valued right now."}
        built = None
        if isinstance(chain, Chain) and all(leg["priced"] for leg in legs):
            try:
                as_legs = [LegIn(symbol=leg["symbol"], side=leg["side"], quantity=leg["size"],
                                 entry_price=leg["avg_price"]) for leg in legs]
                position, forward, _ = position_from_legs(chain, as_legs, "market", fee_rate,
                                                          sum(leg["entry_fees"] or 0.0 for leg in legs), VolRule.SKEW)
                built = (position, forward)
                view = {"ok": True, "reason": None}
            except HTTPException as exc:
                view = {"ok": False, "reason": exc.detail}
            except ValidationError:
                # held on Bybit, but beyond what the builder takes, such as more than 10,000 contracts
                view = {"ok": False, "reason": "Too large for the what-if tools, which take up to 10,000 of each option."}
            except ValueError as exc:
                # after ValidationError, which is one too: Bybit's quotes for this expiry could not make a smile
                view = {"ok": False, "reason": f"These options cannot be valued right now: {exc}"}
        priced = all(leg["priced"] for leg in legs)
        cost = sum(leg["paid"] for leg in legs) if priced else None
        pnl = sum(leg["pnl"] for leg in legs) if priced else None
        code = legs[0]["symbol"].split("-")[1]
        return {
            "coin": first.base, "code": code, "key": f"{first.base}-{code}",
            # the whole position after fees, against what you paid: a position that took in
            # premium has no cost to measure a share of
            "cost": cost, "pnl": pnl, "pnl_pct": 100 * pnl / cost if priced and cost > 0 else None,
            "expiry": first.expiry.isoformat(),
            "days_to_expiry": max((first.expiry - datetime.now(timezone.utc)).total_seconds() / 86400.0, 0.0),
            "entry_fees": sum(leg["entry_fees"] or 0.0 for leg in legs),
            "legs": sorted(legs, key=lambda leg: (leg["strike"], leg["type"])),
            "view": view,
        }, built

    def order_out(order: OpenOrder, held: dict[str, HeldOption], chains: dict) -> dict:
        """One order waiting to fill: what it would do to what you hold, and the option's mark now."""
        mine = held.get(order.symbol)
        out = {
            "symbol": order.symbol, "side": "buy" if order.side == 1 else "sell", "qty": order.qty,
            "filled": order.filled, "left": order.left, "price": order.price, "iv": order.iv,
            "reduce_only": order.reduce_only, "created": order.created.isoformat() if order.created else None,
            "effect": order_effect(order, mine), "held_size": mine.size if mine else None,
            "coin": None, "strike": None, "type": None, "key": None, "expiry": None, "days_to_expiry": None,
            "mark": None, "forward": None,
        }
        try:
            option = parse_symbol(order.symbol)
        except ValueError:
            return out      # shown as Bybit names it, without a mark
        code = order.symbol.split("-")[1]
        out.update({
            "coin": option.base, "strike": option.strike, "type": option.option_type.value,
            "key": f"{option.base}-{code}", "expiry": option.expiry.isoformat(),
            "days_to_expiry": max((option.expiry - datetime.now(timezone.utc)).total_seconds() / 86400.0, 0.0),
        })
        chain = chain_for(option.base, chains)
        if isinstance(chain, Chain):
            try:
                expiry, quote = chain.find(order.symbol)
                out.update(mark=quote.mark, forward=expiry.forward)
            except KeyError:
                pass        # not listed right now, such as on its expiry day: the order shows without a mark
        return out

    def open_orders(held: list[HeldOption], chains: dict) -> tuple[list[dict], str | None]:
        """Your open orders, soonest expiry first, or why they could not be read.

        They are extra detail beside your positions, so a failure to read them is shown in their place
        and the positions stay on screen.
        """
        try:
            orders = from_source(account.open_orders, "Bybit returned no orders.")
        except AccountError as exc:
            return [], f"Your open orders could not be read: {exc}"
        except HTTPException as exc:
            return [], f"Your open orders could not be read: {exc.detail}"
        by_symbol = {h.symbol: h for h in held}
        out = [order_out(o, by_symbol, chains) for o in orders]
        out.sort(key=lambda o: (o["expiry"] is None, o["expiry"] or "", o["coin"] or "", o["strike"] or 0.0,
                                o["type"] or "", o["side"], o["symbol"]))
        return out, None

    def outlook_out(o: Outlook) -> dict:
        out = asdict(o)
        out["expiry"] = o.expiry.isoformat()
        for row in out["decay"]:
            row["at"] = row["at"].isoformat()
        return out

    def book_out(b: Book) -> dict:
        out = asdict(b)
        out["horizon"] = b.horizon.isoformat()
        return out

    def add_outlooks(groups: list[tuple[dict, tuple[Position, float] | None]], chains: dict) -> list[dict]:
        """What each position needs from the price, in its group; and, per coin held in more than one
        expiry, what all of it does together. Returns the books."""
        by_coin: dict[str, list[tuple[str, Position, float]]] = {}
        for g, built in groups:
            g["outlook"], g["outlook_problem"] = None, None
            if built is None:
                g["outlook_problem"] = g["view"]["reason"] if g["key"] else None
                continue
            position, forward = built
            levels = g.get("alerts")
            target = None
            if levels and levels["profit_on"] and g["cost"] and g["cost"] > 0:
                target = g["cost"] * levels["profit_pct"] / 100.0
            try:
                g["outlook"] = outlook_out(position_outlook(position, forward, chains[g["coin"]].as_of, target))
                by_coin.setdefault(g["coin"], []).append((g["key"], position, forward))
            except (ValueError, ArithmeticError) as exc:
                print(f"Outlook for {g['key']} could not be worked out: {exc!r}")
                g["outlook_problem"] = f"Could not be worked out: {exc}"
        books = []
        for coin, parts in by_coin.items():
            if len(parts) < 2:
                continue
            left_out = [g["key"] for g, built in groups if g["coin"] == coin and g["outlook"] is None]
            try:
                out = book_out(book_outlook(coin, parts, chains[coin].as_of))
            except (ValueError, ArithmeticError) as exc:
                print(f"Book for {coin} could not be worked out: {exc!r}")
                out = {"coin": coin, "problem": f"Could not be worked out: {exc}"}
            out["left_out"] = left_out
            books.append(out)
        return books

    @app.get("/api/account")
    def held_positions(fee_rate_pct: float = Query(0.03, ge=0, le=1), outlook: bool = Query(False)):
        if account is None:
            if account_problem:
                return {"connected": False, "reason": "problem", "message": account_problem}
            # no file path here: the page names the folder in words, so no local path leaves the server
            return {"connected": False, "reason": "no_key"}
        fee_rate = fee_rate_pct / 100
        try:
            info = from_source(account.key_info, "Bybit did not describe this API key.")
            if not info.read_only:
                return {
                    "connected": False, "reason": "not_read_only", "key": key_out(info),
                    "message": "This API key is allowed to trade. Simple Options only reads your account, so "
                               "create a read-only key on Bybit and use that one instead.",
                }
            held = from_source(account.positions, "Bybit returned no positions.")
            chains: dict = {}
            groups: dict[tuple, list] = {}
            for h in held:
                leg = held_leg(h, chains, fee_rate)
                # soonest expiry first; a symbol that could not be read goes last, on its own
                key = (parse_symbol(h.symbol).expiry, leg["coin"]) if leg["coin"] else (LAST, h.symbol)
                groups.setdefault(key, []).append(leg)
        except AccountError as exc:
            return {"connected": False, "reason": "problem", "message": str(exc)}
        orders, orders_problem = open_orders(held, chains)
        built = [held_group(legs, chains, fee_rate) for _, legs in sorted(groups.items(), key=lambda kv: kv[0])]
        out = [g for g, _ in built]
        for g in out:
            g["alerts"] = asdict(alerts.store.levels(g["key"])) if g["key"] else None
        # what each position needs from the price, read from option prices; the panel asks, the alert checks do not
        books = add_outlooks(built, chains) if outlook else None
        priced = [leg for legs in groups.values() for leg in legs if leg["priced"]]
        return {
            "connected": True, "source": account.name, "key": key_out(info), "alerts": alerts_status(),
            "as_of": datetime.now(timezone.utc).isoformat(), "fee_rate_pct": fee_rate_pct,
            "groups": out, "orders": orders, "orders_problem": orders_problem, "books": books,
            "totals": {
                "paid": sum(leg["paid"] for leg in priced),
                "value": sum(leg["value"] for leg in priced),
                "closing_fees": sum(leg["closing_fees"] for leg in priced),
                "pnl": sum(leg["pnl"] for leg in priced),
                "bybit_pnl": sum(leg["bybit_pnl"] for leg in priced),
                "theta": sum(leg["theta"] for leg in priced),
                "unpriced": sum(not leg["priced"] for legs in groups.values() for leg in legs),
            },
        }

    def alerts_status() -> dict:
        return {
            "enabled": alerts.store.enabled(), "sending": alerts.notifier is not None,
            "checking": alerts.checking, "problem": alerts.problem,
            "every_minutes": CHECK_SECONDS / 60, "rearm_points": REARM_POINTS,
        }

    def run_alert_check() -> dict:
        """One check of your positions against their alert levels, as the background app makes every few minutes."""
        notifier = need_notifier()
        view = held_positions(fee_rate_pct=0.03, outlook=False)
        if not view.get("connected"):
            return {"sent": [], "failed": [], "skipped": view.get("message") or "Your Bybit account is not connected."}
        result = check_positions(view["groups"], alerts.store, notifier.send)
        for text in result.sent:
            print(f"Alert sent to Discord: {text.splitlines()[0].replace('**', '')}")
        for why in result.failed:
            print(f"Could not send an alert to Discord: {why}")
        return {"sent": result.sent, "failed": result.failed, "skipped": None}

    def json_only(request: Request) -> None:
        # Another site's page can send this app a plain form or text POST without asking first,
        # but not one marked as JSON: the browser checks with the app, which says no. So an action
        # that posts to Discord takes JSON only, and a page you visit cannot fill your channel.
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Send this as JSON.")

    def need_notifier() -> DiscordWebhook:
        if alerts.notifier is None:
            raise HTTPException(409, alerts.problem or "Discord alerts are not set up.")
        return alerts.notifier

    @app.get("/api/alerts")
    def alert_settings():
        return {"status": alerts_status(),
                "positions": {key: asdict(levels) for key, levels in alerts.store.all_levels().items()}}

    @app.put("/api/alerts")
    def switch_alerts(body: AlertsIn):
        alerts.store.set_enabled(body.enabled)
        return alerts_status()

    @app.put("/api/alerts/{key}")
    def set_levels(body: LevelsIn, key: str = PathParam(pattern=POSITION_KEY)):
        changes = body.model_dump(exclude_none=True)
        if not changes:
            raise HTTPException(422, "Nothing to change.")
        try:
            return asdict(alerts.store.update(key, **changes))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/alerts/test", dependencies=[Depends(json_only)])
    def test_alert():
        notifier = need_notifier()
        try:
            notifier.send("Simple Options can post here: alerts for your positions will arrive in this channel.")
        except DeliveryError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"sent": True}

    @app.post("/api/alerts/check", dependencies=[Depends(json_only)])
    def check_alerts_now():
        return run_alert_check()

    def keep_checking(stop: threading.Event) -> None:
        stop.wait(FIRST_CHECK_SECONDS)
        while not stop.is_set():
            try:
                run_alert_check()
            except HTTPException as exc:
                print(f"Alerts: could not read your positions this time: {exc.detail}")
            except Exception:   # a fault in one check must not end the checks for good
                traceback.print_exc()
            stop.wait(CHECK_SECONDS)

    @app.post("/api/find-trades")
    def find(body: FindIn):
        # Read-only: it ranks trades for a view and places nothing.
        if body.low > body.high:
            raise HTTPException(422, "The low end of your range is above the high end.")
        chain = load_chain(body.coin)
        fee_rate = body.fee_rate_pct / 100 if body.include_fees else None
        try:
            found = find_trades(chain, body.expiry, View(body.low, body.high), body.price_at, fee_rate)
        except KeyError as exc:
            raise HTTPException(
                404, f"No {chain.coin} options expire on {body.expiry} any more. Pick another date.",
            ) from exc
        out = asdict(found)
        out.update({"source": chain.source, "as_of": chain.as_of.isoformat(),
                    "price_at": body.price_at, "fees_included": fee_rate is not None})
        return out

    @app.post("/api/hedge-sim")
    def hedge_sim(body: HedgeSimIn):
        # Optional analysis: it runs the position along price paths and changes nothing about it.
        if body.mode == "simulated":
            if body.vol is None:
                raise HTTPException(422, "Choose a volatility for the simulated prices to move at.")
            # written so that NaN fails it too
            if not 0.05 <= body.vol <= 3.0:
                raise HTTPException(422, "Choose a volatility from 5% to 300%.")
        chain = load_chain(body.coin)
        position, forward, _ = position_from_legs(chain, body.legs, body.price_at)
        days_left = whole_days_left(position, chain.as_of)
        if body.days > days_left:
            raise HTTPException(422, _too_close_to_expiry(days_left))
        rule = HedgeRule(body.rule, body.every_hours, body.band)
        costs = HedgeCosts(fee_rate=body.fee_pct / 100.0, funding_rate=body.funding_pct / 100.0)
        premium = position.net_premium
        out = {
            "mode": body.mode,
            "coin": chain.coin,
            "source": chain.source,
            "as_of": chain.as_of.isoformat(),
            "forward": forward,
            "premium": premium,
            "days": body.days,
            "rule": body.rule,
            "every_hours": body.every_hours,
            "band": body.band,
            "vol": body.vol if body.mode == "simulated" else None,
            "fee_pct": body.fee_pct,
            "funding_pct": body.funding_pct,
        }

        if body.mode == "simulated":
            sim = simulate(position, chain.as_of, forward, body.vol, body.days, rule, costs, paths=paths_for(position))
            out.update({
                # A bought option alone never loses more than its premium; hedged, it can.
                "worst_exceeds_premium": sim.hedged.worst < -premium,
                "paths": sim.paths,
                "hedged": asdict(sim.hedged),
                "unhedged": asdict(sim.unhedged),
                "costs": {"fees": sim.fees, "funding": sim.funding, "trades": sim.trades},
                "finals": {"hedged": sim.hedged_finals, "unhedged": sim.unhedged_finals},
            })
            return out

        hours = 24 * body.days
        # One more close than hours: the oldest only anchors the first move.
        past = from_source(
            lambda: source.hourly_history(chain.coin, hours=hours + 1),
            f"No hourly price history found for {chain.coin}.",
        )
        if len(past.closes) < hours + 1:
            raise HTTPException(422, _too_little_history(len(past.closes) - 1, past.symbol, body.days))
        run = replay(position, chain.as_of, forward, [c.close for c in past.closes], rule, costs)
        # Each candle's close is struck at the end of its hour.
        struck = [c.hour + timedelta(hours=1) for c in past.closes]
        out.update({
            "worst_exceeds_premium": run.hedged < -premium,
            "window": {"start": struck[0].isoformat(), "end": struck[-1].isoformat()},
            "hedged": run.hedged,
            "unhedged": run.unhedged,
            "costs": {"fees": run.fees, "funding": run.funding, "trades": run.trades},
            "path": {
                "hours": list(range(hours + 1)),
                "price": run.prices,
                "hedged": run.hedged_marks,
                "unhedged": run.unhedged_marks,
            },
        })
        return out

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/faq")
    def faq():
        return FileResponse(STATIC / "faq.html")

    return app


def _too_little_history(moves: int, symbol: str, days: int) -> str:
    # a perpetual listed within the hour has no completed move at all
    if moves < 1:
        return f"Bybit has no hourly price moves for {symbol} yet, so there is nothing to replay."
    hours = "1 hour" if moves == 1 else f"{moves} hours"
    if days == 1:
        return f"Bybit has only {hours} of {symbol} price moves, less than a day, so there is nothing to replay yet."
    return f"Bybit has only {hours} of {symbol} price moves, fewer than {days} days. Choose fewer days."


def _too_close_to_expiry(days_left: int) -> str:
    # In whole days: "expires in 2.0 days, at most 1 day" is what rounding 1.97 days would say.
    if days_left < 1:
        return "This position expires in less than a day, so there is no whole day left to hedge over."
    plural = "" if days_left == 1 else "s"
    return (
        f"This position expires in under {days_left + 1} days, so the hedge can be simulated for "
        f"at most {days_left} day{plural}. Choose fewer days."
    )
