"""A Discord bot that answers you, and only you, about the positions Simple Options reads.

It asks the app running on this computer (http://127.0.0.1:8000 by default), so its answers
match the positions panel and it changes the same alert settings. It connects out to Discord,
so nothing on this computer is opened to the internet. It only reads your account: no command
can place or change an order, and the Bybit key is read-only anyway.

    /positions                          each position, valued after fees, with its alert levels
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
            print(f"Connected to Discord as {self.user}. Commands: /positions, /alerts, /alert.")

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
