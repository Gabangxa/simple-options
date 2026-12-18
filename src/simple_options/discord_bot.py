"""A Discord bot that answers you, and only you, about the positions Simple Options reads.

It asks the app running on this computer (http://127.0.0.1:8000 by default), so its answers
match the positions panel and it changes the same alert settings. It connects out to Discord,
so nothing on this computer is opened to the internet. It only reads your account: no command
can place or change an order, and the Bybit key is read-only anyway.

    /positions                          each position, valued after fees, with its alert levels
    /outlook position                   what a position needs from the price, day by day, from option prices
    /alerts                             whether alerts are on, and each position's levels
    /alert set position profit loss     a position's levels, in percent of what you paid
    /alert on|off [position] [kind]     switch alerts, for one position or for all

Every reply is visible to you only. Set DISCORD_BOT_TOKEN and DISCORD_OWNER_ID (your own user
ID) in the environment or in .env, then run simple-options-discord.
"""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import re
import sys
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .account import read_env_file
from .alerts import fmt_number

APP_URL = "http://127.0.0.1:8000"
# Discord turns a longer message away
MAX_MESSAGE = 2000
NOT_OWNER = "This bot answers its owner only."

Transport = Callable[[str, str, dict | None], tuple[int, Any]]


class AppError(RuntimeError):
    """The app did not answer, or said no; the message says why in words."""


class AppClient:
    """The app's own JSON API, as the positions panel uses it."""

    def __init__(self, base_url: str = APP_URL, transport: Transport | None = None):
        self.base_url = base_url.rstrip("/")
        self._send = transport or self._urllib

    def call(self, method: str, path: str, body: dict | None = None) -> Any:
        status, data = self._send(method, path, body)
        if status >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            if isinstance(detail, list):
                detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
            raise AppError(str(detail or f"Simple Options answered HTTP {status}."))
        return data

    def _urllib(self, method: str, path: str, body: dict | None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"null")
            except ValueError:
                return exc.code, None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as exc:
            raise AppError(f"Simple Options is not answering at {self.base_url}: is it running?") from exc


# ---------------------------------------------------------------------------
# the replies, as plain text: each command is one of these, run off Discord's event loop


def positions_reply(app: AppClient) -> list[str]:
    try:
        return split_message(positions_text(app.call("GET", "/api/account")))
    except AppError as exc:
        return [str(exc)]


def outlook_reply(app: AppClient, position: str) -> list[str]:
    try:
        account = app.call("GET", "/api/account?outlook=true")
        if not account.get("connected"):
            return [not_connected(account)]
        key = find_key(position, [g["key"] for g in account["groups"] if g.get("key")])
    except AppError as exc:
        return [str(exc)]
    group = next(g for g in account["groups"] if g.get("key") == key)
    book = next((b for b in account.get("books") or [] if b.get("coin") == group["coin"]), None)
    return split_message(outlook_text(group, book))


def alerts_reply(app: AppClient) -> list[str]:
    try:
        return split_message(alerts_text(app.call("GET", "/api/account")))
    except AppError as exc:
        return [str(exc)]


def alert_set_reply(app: AppClient, position: str, profit: float | None, loss: float | None) -> str:
    if profit is None and loss is None:
        return "Give a profit level, a loss level or both, such as profit:100 loss:-50."
    changes: dict = {}
    if profit is not None:
        changes.update(profit_pct=profit, profit_on=True)
    if loss is not None:
        changes.update(loss_pct=loss, loss_on=True)
    try:
        key = find_key(position, held_keys(app))
        levels = app.call("PUT", f"/api/alerts/{key}", changes)
    except AppError as exc:
        return str(exc)
    return f"**{key}**: {levels_text(levels)}."


def alert_switch_reply(app: AppClient, on: bool, position: str | None, kind: str) -> str:
    try:
        if not position:
            status = app.call("PUT", "/api/alerts", {"enabled": on})
            return f"Discord alerts are now {'on' if status['enabled'] else 'off'} for every position."
        key = find_key(position, held_keys(app))
        kinds = ("profit", "loss") if kind == "both" else (kind,)
        levels = app.call("PUT", f"/api/alerts/{key}", {f"{k}_on": on for k in kinds})
    except AppError as exc:
        return str(exc)
    return f"**{key}**: {levels_text(levels)}."


def held_keys(app: AppClient) -> list[str]:
    account = app.call("GET", "/api/account")
    if not account.get("connected"):
        raise AppError(not_connected(account))
    return [g["key"] for g in account["groups"] if g.get("key")]


def find_key(query: str, keys: list[str]) -> str:
    """The held position ``query`` names: HYPE-25DEC26, hype 25dec26, or just HYPE when only one is held."""
    wanted = re.sub(r"[^A-Z0-9]", "", query.upper())
    for key in keys:
        if key.replace("-", "") == wanted:
            return key
    same_coin = [key for key in keys if key.split("-")[0] == wanted]
    if len(same_coin) == 1:
        return same_coin[0]
    held = ", ".join(keys) if keys else "none"
    raise AppError(f"You hold no position called {query}. Your positions: {held}.")


# ---------------------------------------------------------------------------
# text


def positions_text(account: dict) -> str:
    if not account.get("connected"):
        return not_connected(account)
    groups = account["groups"]
    if not groups:
        return "No open option positions on Bybit."
    t = account["totals"]
    lines = [f"Your Bybit options, at Bybit's marks after the fees to open and close. In all: paid "
             f"{t['paid']:.2f} USDT, worth {t['paid'] + t['pnl']:.2f}, {'up' if t['pnl'] >= 0 else 'down'} "
             f"{abs(t['pnl']):.2f}."]
    for g in groups:
        lines += [""] + group_lines(g)
    return "\n".join(lines)


def group_lines(g: dict) -> list[str]:
    if not g.get("key"):
        return [f"**{g['code']}**: {g['legs'][0].get('reason') or 'cannot be read'}"]
    days = f", {g['days_to_expiry']:.1f} days left" if g.get("days_to_expiry") is not None else ""
    if g.get("pnl") is None:
        why = next((leg["reason"] for leg in g["legs"] if not leg.get("priced") and leg.get("reason")), None)
        head = f"**{g['key']}**{days}: cannot be valued right now{': ' + why if why else ''}"
    elif g.get("pnl_pct") is None:
        head = (f"**{g['key']}**{days}: took in {-g['cost']:.2f} USDT, now {g['pnl']:+.2f} USDT after fees")
    else:
        head = (f"**{g['key']}**{days}: **{g['pnl_pct']:+.0f}%** ({g['pnl']:+.2f} USDT after fees). "
                f"Paid {g['cost']:.2f}, worth {g['cost'] + g['pnl']:.2f}")
    lines = [head]
    for leg in g["legs"]:
        kind = "call" if leg.get("type") == "C" else "put"
        mark = f", mark {fmt_number(leg['mark'])}" if leg.get("priced") else ""
        lines.append(f"- {'Bought' if leg['side'] == 'buy' else 'Sold'} {fmt_number(leg['size'])} × "
                     f"{fmt_number(leg['strike'])} {kind} at {fmt_number(leg['avg_price'])}{mark}")
    if g.get("alerts"):
        lines.append(f"Alerts: {levels_text(g['alerts'])}")
    return lines


def _day(iso: str, weekday: bool = False) -> str:
    when = datetime.fromisoformat(iso)
    return f"{when:%a} {when.day} {when:%b}" if weekday else f"{when.day} {when:%b}"


def _signed(x: float) -> str:
    """An amount with its sign; one that rounds to nothing, such as a break-even's, carries none."""
    text = f"{x:+.2f}"
    return "0.00" if float(text) == 0 else text


def _chance(c: float | None) -> str:
    if c is None:
        return "no market chance to read"
    p = 100 * c
    return "under 1%" if 0 < p < 1 else "over 99%" if 99 < p < 100 else f"{p:.0f}%"


def _prices(xs: list[float]) -> str:
    return " or ".join(fmt_number(x) for x in xs) if xs else "-"


LEVEL_WORDS = {
    "breakeven": "break-even",
    "today": "the same result as today",
    "profit_alert": "your profit alert",
    "most_gain": "the most it can make, at or {side} this",
    "most_loss": "at or {other} this, all you paid is lost",
}


def outlook_text(g: dict, book: dict | None = None) -> str:
    """What one position needs from the price, and, if you hold the coin on other dates too, all of it together."""
    key, coin, o = g["key"], g["coin"], g.get("outlook")
    if not o:
        return f"**{key}**: {g.get('outlook_problem') or 'cannot be worked out right now.'}"
    when = _day(o["expiry"])
    head = f"**{key}**, {o['days_to_expiry']:.1f} days left: {_signed(o['pnl_now'])} USDT after fees"
    if g.get("pnl_pct") is not None:
        head += f" ({g['pnl_pct']:+.0f}%)"
    lines = [head + "."]
    bes = [lv for lv in o["levels"] if lv["kind"] == "breakeven"]
    if len(bes) == 1:
        b = bes[0]
        lines.append(f"To make money it needs {coin} {b['side']} **{fmt_number(b['price'])}** on {when} "
                     f"({b['move_pct']:+.1f}%): option prices put the chance at **{_chance(b['chance'])}**.")
    elif len(bes) == 2 and bes[0]["side"] != bes[1]["side"]:
        high, low = (fmt_number(b["price"]) for b in bes)      # levels come highest price first
        where = (f"below **{low}** or above **{high}**" if bes[0]["side"] == "above"
                 else f"between **{low}** and **{high}**")
        lines.append(f"To make money it needs {coin} {where} on {when}: option prices put the chance at "
                     f"**{_chance(o['chance_of_profit'])}**.")
    elif bes:
        lines.append(f"It breaks even at {_prices([b['price'] for b in bes])} on {when}.")
    else:
        lines.append(f"No price on {when} gets back what you paid, after fees.")
    last = o["decay"][-1]
    lines.append(f"If {coin} stays at {fmt_number(o['forward'])}, the result goes from {_signed(o['pnl_now'])} today "
                 f"to {_signed(last['pnl_unchanged'])} at expiry; time decay {'costs' if o['theta_now'] <= 0 else 'earns'} "
                 f"about {abs(o['theta_now']):.2f} a day now.")
    lines += ["", f"Prices that matter on {when}:"]
    for lv in o["levels"]:
        words = LEVEL_WORDS.get(lv["kind"], lv["kind"]).format(
            side=lv["side"], other="above" if lv["side"] == "below" else "below")
        if lv["kind"] == "profit_alert" and g.get("alerts"):
            words += f" (+{g['alerts']['profit_pct']:g}%)"
        lines.append(f"- {fmt_number(lv['price'])} ({lv['move_pct']:+.1f}%): {_signed(lv['pnl'])}, "
                     f"{_chance(lv['chance'])} it ends {lv['side']}; {words}")
    if o["market_range"]:
        q = {round(x["chance_below"], 2): fmt_number(x["price"]) for x in o["market_range"]}
        lines.append(f"Option prices put {coin} on {when}: 10% below {q[0.1]}, 25% below {q[0.25]}, middle {q[0.5]}, "
                     f"75% below {q[0.75]}, 90% below {q[0.9]}.")
    lines += ["", f"Day by day: break-even / to keep today's result / result if {coin} stays at {fmt_number(o['forward'])}"]
    for r in o["decay"]:
        day = _day(r["at"], weekday=True) + (", expiry" if r["at_expiry"] else "")
        lines.append(f"- {day}: {_prices(r['breakevens'])} / {_prices(r['hold'])} / {_signed(r['pnl_unchanged'])}")
    if book and not book.get("problem"):
        lines += ["", book_line(book)]
    lines.append("From option prices today: what the market charges for each outcome, not a forecast.")
    return "\n".join(lines)


def book_line(b: dict) -> str:
    def zone(z: dict) -> str:
        if z["low"] is None and z["high"] is None:
            return "at any price"
        if z["low"] is None:
            return f"below {fmt_number(z['high'])}"
        if z["high"] is None:
            return f"above {fmt_number(z['low'])}"
        return f"between {fmt_number(z['low'])} and {fmt_number(z['high'])}"
    zones = [zone(z) for z in b["zones"]]
    ahead = ("behind at every price" if not zones else
             f"ahead only if {b['coin']} ends " + (zones[0] if len(zones) == 1 else f"{', '.join(zones[:-1])} or {zones[-1]}"))
    text = f"All your {b['coin']} positions together on {_day(b['horizon'])} are {ahead}"
    if zones and b.get("chance_ahead") is not None:
        text += f" ({_chance(b['chance_ahead'])})"
    text += "."
    if b.get("worst_price") is not None:
        text += f" The worst place to be is about {fmt_number(b['worst_price'])}, at {_signed(b['worst_pnl'])}."
    return text


def alerts_text(account: dict) -> str:
    if not account.get("connected"):
        return not_connected(account)
    s = account.get("alerts") or {}
    if not s.get("sending"):
        status = f"Discord alerts are not sent: {s.get('problem') or 'they are not set up.'}"
    elif not s.get("checking"):
        status = "The app answering here does not check for alerts: only the background app does."
    elif s.get("enabled"):
        status = f"Discord alerts are on: positions are checked every {s['every_minutes']:g} minutes."
    else:
        status = "Discord alerts are off for every position. Turn them on with /alert on."
    lines = [status]
    for g in account["groups"]:
        if g.get("key") and g.get("alerts"):
            now = f" (now {g['pnl_pct']:+.0f}%)" if g.get("pnl_pct") is not None else " (cannot be measured now)"
            lines.append(f"**{g['key']}**: {levels_text(g['alerts'])}{now}")
    if len(lines) == 1:
        lines.append("No positions held.")
    return "\n".join(lines)


def levels_text(levels: dict) -> str:
    def one(kind: str) -> str:
        if not levels[f"{kind}_on"]:
            return f"{kind} alert off"
        sent = " (sent)" if levels[f"{kind}_fired"] else ""
        return f"{kind} at {levels[f'{kind}_pct']:+g}%{sent}"
    return f"{one('profit')}, {one('loss')}"


def not_connected(account: dict) -> str:
    if account.get("reason") == "no_key":
        return "Simple Options has no Bybit API key, so it has no positions to show."
    return f"Simple Options cannot read your Bybit account: {account.get('message') or account.get('reason')}"


def split_message(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """``text`` in pieces Discord takes, broken between lines."""
    pieces, current = [], ""
    for line in text.split("\n"):
        # a single line longer than a message is cut; no reply here comes near one
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    pieces.append(current)
    return pieces


# ---------------------------------------------------------------------------
# Discord


def build_bot(app: AppClient, owner_id: int):
    """The Discord client and its commands. discord.py is needed only from here on."""
    import discord
    from discord import app_commands

    class OwnerOnlyTree(app_commands.CommandTree):
        async def interaction_check(self, interaction) -> bool:
            if interaction.user.id == owner_id:
                return True
            if interaction.type == discord.InteractionType.application_command:
                await interaction.response.send_message(NOT_OWNER, ephemeral=True)
            return False

        async def on_error(self, interaction, error) -> None:
            if isinstance(error, app_commands.CheckFailure):
                return     # someone else, already told
            traceback.print_exception(error)
            text = "Something went wrong answering that: the bot's log has the details."
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)

    class Bot(discord.Client):
        async def setup_hook(self) -> None:
            await tree.sync()

        async def on_ready(self) -> None:
            print(f"Connected to Discord as {self.user}. Commands: /positions, /outlook, /alerts, /alert.")

    # no intents: slash commands reach the bot whatever it is allowed to read, and it reads no messages
    client = Bot(intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none())
    tree = OwnerOnlyTree(client)

    async def reply(interaction, work, *args) -> None:
        # the app can take a few seconds, longer than Discord waits for a first answer
        await interaction.response.defer(ephemeral=True, thinking=True)
        answer = await asyncio.to_thread(work, app, *args)
        for piece in [answer] if isinstance(answer, str) else answer:
            await interaction.followup.send(piece, ephemeral=True)

    async def position_choices(interaction, current: str):
        try:
            keys = await asyncio.to_thread(held_keys, app)
        except AppError:
            return []
        typed = re.sub(r"[^A-Z0-9]", "", current.upper())
        return [app_commands.Choice(name=k, value=k) for k in keys if typed in k.replace("-", "")][:25]

    @tree.command(name="positions", description="Your Bybit option positions, valued after fees")
    async def positions(interaction) -> None:
        await reply(interaction, positions_reply)

    @tree.command(name="outlook", description="What a position needs from the price, day by day, from option prices")
    @app_commands.describe(position="The position, such as HYPE-25DEC26")
    @app_commands.autocomplete(position=position_choices)
    async def outlook(interaction, position: str) -> None:
        await reply(interaction, outlook_reply, position)

    @tree.command(name="alerts", description="Whether Discord alerts are on, and each position's levels")
    async def alerts(interaction) -> None:
        await reply(interaction, alerts_reply)

    alert = app_commands.Group(name="alert", description="Change your Discord alerts")

    @alert.command(name="set", description="Set a position's alert levels, in percent of what you paid")
    @app_commands.describe(position="The position, such as HYPE-25DEC26", profit="Alert when up this much, such as 100",
                           loss="Alert when down this much, such as -50")
    @app_commands.autocomplete(position=position_choices)
    async def alert_set(interaction, position: str, profit: float | None = None, loss: float | None = None) -> None:
        await reply(interaction, alert_set_reply, position, profit, loss)

    @alert.command(name="on", description="Turn alerts on, for one position or, left out, for all")
    @app_commands.describe(position="The position; leave out for all", kind="Profit, loss or both")
    @app_commands.autocomplete(position=position_choices)
    async def alert_on(interaction, position: str | None = None,
                       kind: Literal["both", "profit", "loss"] = "both") -> None:
        await reply(interaction, alert_switch_reply, True, position, kind)

    @alert.command(name="off", description="Turn alerts off, for one position or, left out, for all")
    @app_commands.describe(position="The position; leave out for all", kind="Profit, loss or both")
    @app_commands.autocomplete(position=position_choices)
    async def alert_off(interaction, position: str | None = None,
                        kind: Literal["both", "profit", "loss"] = "both") -> None:
        await reply(interaction, alert_switch_reply, False, position, kind)

    tree.add_command(alert)
    return client, tree


def main() -> None:
    ap = argparse.ArgumentParser(prog="simple-options-discord", description="Simple Options Discord bot")
    ap.add_argument("--app-url", default=APP_URL, help=f"where Simple Options answers (default {APP_URL})")
    args = ap.parse_args()
    settings = {**read_env_file(Path.cwd() / ".env"), **os.environ}
    token = settings.get("DISCORD_BOT_TOKEN", "").strip()
    owner = settings.get("DISCORD_OWNER_ID", "").strip()
    if not token:
        sys.exit("Set DISCORD_BOT_TOKEN, the bot's token from the Discord Developer Portal, in .env.")
    if not owner.isdigit():
        sys.exit("Set DISCORD_OWNER_ID in .env to your Discord user ID, a number: in Discord, turn on "
                 "Developer Mode, then right-click your name and Copy User ID.")
    try:
        client, _ = build_bot(AppClient(args.app_url), int(owner))
    except ImportError:
        sys.exit("The bot needs discord.py: install it with .venv/bin/pip install -e '.[discord]'")
    client.run(token)
