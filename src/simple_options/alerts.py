"""Discord alerts when a position you hold gains or loses a set share of what you paid for it.

Each position (the options you hold in one coin and expiry, so a spread counts once) has a
profit level and a loss level, each with its own switch. A level alerts once when the position
crosses it, and again only after the position has moved REARM_POINTS back and crossed it anew,
so a position sitting on the line does not alert at every check.

Profit and loss are the app's own: what closing at Bybit's marks would bring, less the fees to
open and close, against what you paid. Only positions you paid for can alert: one that took in
premium has no cost to measure against.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

DEFAULT_PROFIT_PCT = 100.0
DEFAULT_LOSS_PCT = -50.0
REARM_POINTS = 10.0
CHECK_SECONDS = 300
# the first check waits for the app to settle after a restart
FIRST_CHECK_SECONDS = 30
KINDS = ("profit", "loss")
# a position as the app names it: coin and expiry code, such as HYPE-25DEC26
POSITION_KEY = r"^[A-Z0-9]{2,12}-\d{1,2}[A-Z]{3}\d{2}$"
WEBHOOK_URL = re.compile(r"https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")
# Discord turns a longer message away
MAX_MESSAGE = 2000
MAX_LEGS_LISTED = 6


@dataclass
class Levels:
    """One position's alert levels, in percent of what you paid, and whether each has alerted."""

    profit_on: bool = True
    profit_pct: float = DEFAULT_PROFIT_PCT
    loss_on: bool = True
    loss_pct: float = DEFAULT_LOSS_PCT
    profit_fired: bool = False
    loss_fired: bool = False


class AlertStore:
    """Alert settings, kept in a small JSON file shared by every copy of the app on this computer.

    ``path`` None keeps them in memory, for demo mode and tests. The file is read again for
    every call, so a change made through one copy of the app is seen by the background one.
    """

    def __init__(self, path: Path | None):
        self.path = path
        self._memory: dict = {"enabled": True, "positions": {}}
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        with self._lock:
            return bool(self._load()["enabled"])

    def set_enabled(self, on: bool) -> None:
        with self._lock:
            data = self._load()
            data["enabled"] = bool(on)
            self._save(data)

    def levels(self, key: str) -> Levels:
        with self._lock:
            return self._levels(self._load(), key)

    def all_levels(self) -> dict[str, Levels]:
        with self._lock:
            data = self._load()
            return {key: self._levels(data, key) for key in data["positions"]}

    def update(self, key: str, **changes) -> Levels:
        """Change one position's levels or switches. A changed level, or a switch turned on, alerts afresh."""
        unknown = set(changes) - {"profit_on", "profit_pct", "loss_on", "loss_pct"}
        if unknown:
            raise ValueError(f"Not an alert setting: {', '.join(sorted(unknown))}")
        if "profit_pct" in changes and not 0 < changes["profit_pct"] <= 10_000:
            raise ValueError("The profit level must be above 0%.")
        if "loss_pct" in changes and not -100 < changes["loss_pct"] < 0:
            raise ValueError("The loss level must be between -100% and 0%.")
        with self._lock:
            data = self._load()
            levels = self._levels(data, key)
            for name, value in changes.items():
                kind = name.split("_")[0]
                if getattr(levels, name) != value and (name.endswith("_pct") or value):
                    setattr(levels, f"{kind}_fired", False)
                setattr(levels, name, value)
            data["positions"][key] = asdict(levels)
            self._save(data)
            return levels

    def mark(self, key: str, kind: str, fired: bool) -> None:
        with self._lock:
            data = self._load()
            levels = self._levels(data, key)
            setattr(levels, f"{kind}_fired", fired)
            data["positions"][key] = asdict(levels)
            self._save(data)

    def keep_only(self, keys: set[str]) -> None:
        """Forget positions no longer held, so one opened later in the same expiry starts from the defaults."""
        with self._lock:
            data = self._load()
            gone = set(data["positions"]) - keys
            if gone:
                for key in gone:
                    del data["positions"][key]
                self._save(data)

    @staticmethod
    def _levels(data: dict, key: str) -> Levels:
        stored = data["positions"].get(key) or {}
        names = {f.name for f in fields(Levels)}
        return Levels(**{k: v for k, v in stored.items() if k in names})

    def _load(self) -> dict:
        if self.path is None:
            return json.loads(json.dumps(self._memory))     # a copy, as a file read would give
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"enabled": True, "positions": {}}
        except (OSError, ValueError) as exc:
            return self._set_aside(self.path, f"could not be read ({exc})")
        if not isinstance(data, dict) or not isinstance(data.get("positions"), dict):
            return self._set_aside(self.path, "is not an alert settings file")
        data.setdefault("enabled", True)
        return data

    @staticmethod
    def _set_aside(path: Path, why: str) -> dict:
        # kept, not deleted, so nothing you set is lost without a trace; the app starts again from the defaults
        aside = path.with_suffix(".json.bad")
        print(f"The alert settings file {why}: moved it to {aside.name} and started again from the defaults.")
        try:
            path.replace(aside)
        except OSError as exc:
            print(f"Could not move it aside either ({exc}); fix or delete {path}.")
        return {"enabled": True, "positions": {}}

    def _save(self, data: dict) -> None:
        if self.path is None:
            self._memory = data
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # written whole and then swapped in, so a reader never sees half a file
        tmp = self.path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.path)


@dataclass
class CheckResult:
    sent: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def check(groups: list[dict], store: AlertStore, send: Callable[[str], None]) -> CheckResult:
    """Alert for each position that has crossed one of its levels since the last check.

    ``groups`` are the positions as /api/account gives them, from a read that succeeded: any
    position not among them is forgotten. A message that could not be sent is tried again at
    the next check.
    """
    result = CheckResult()
    held = {g["key"] for g in groups if g.get("key")}
    if store.enabled():
        for g in groups:
            if g.get("key") and g.get("pnl_pct") is not None:
                _check_one(g, store, send, result)
    store.keep_only(held)
    return result


def _check_one(g: dict, store: AlertStore, send: Callable[[str], None], result: CheckResult) -> None:
    pct = g["pnl_pct"]
    levels = store.levels(g["key"])
    for kind in KINDS:
        level = getattr(levels, f"{kind}_pct")
        crossed = pct >= level if kind == "profit" else pct <= level
        moved_back = pct < level - REARM_POINTS if kind == "profit" else pct > level + REARM_POINTS
        fired = getattr(levels, f"{kind}_fired")
        if fired and moved_back:
            store.mark(g["key"], kind, False)
        elif not fired and crossed and getattr(levels, f"{kind}_on"):
            text = alert_message(kind, g, level)
            try:
                send(text)
            except DeliveryError as exc:
                result.failed.append(f"{g['key']} {kind}: {exc}")
                continue
            store.mark(g["key"], kind, True)
            result.sent.append(text)


def alert_message(kind: str, g: dict, level: float) -> str:
    pct, pnl, cost = g["pnl_pct"], g["pnl"], g["cost"]
    head = (f"**{'Profit' if kind == 'profit' else 'Loss'} alert: {g['coin']} {g['code']} is "
            f"{'up' if pnl >= 0 else 'down'} {abs(pct):.0f}%** ({pnl:+.2f} USDT after fees)")
    legs = [f"{'bought' if leg['side'] == 'buy' else 'sold'} {fmt_number(leg['size'])} × "
            f"{fmt_number(leg['strike'])} {'call' if leg['type'] == 'C' else 'put'}" for leg in g["legs"]]
    if len(legs) > MAX_LEGS_LISTED:
        legs = legs[:MAX_LEGS_LISTED] + [f"and {len(legs) - MAX_LEGS_LISTED} more"]
    what = ", ".join(legs)
    forward = next((leg["forward"] for leg in g["legs"] if leg.get("forward")), None)
    where = f" {g['coin']} at {fmt_number(forward)}," if forward else ""
    rearm = level - REARM_POINTS if kind == "profit" else level + REARM_POINTS
    lines = [
        head,
        what[:1].upper() + what[1:],
        f"Paid {cost:.2f} USDT, worth {cost + pnl:.2f} if closed now.{where} {g['days_to_expiry']:.1f} days left.",
        f"Alert at {level:+g}%: it can alert again once back {'below' if kind == 'profit' else 'above'} {rearm:+g}%.",
    ]
    return "\n".join(lines)[:MAX_MESSAGE]


def fmt_number(x: float) -> str:
    """A price or size as a person would write it: 115,000, 57.9, 0.0123."""
    if abs(x) >= 1000:
        return f"{x:,.0f}"
    if abs(x) >= 1:
        return f"{x:,.2f}".rstrip("0").rstrip(".")
    return f"{x:.4g}"


class DeliveryError(RuntimeError):
    """Discord did not take the message."""


class DiscordWebhook:
    """Posts messages to one Discord channel through its webhook.

    The address is a secret: anyone holding it can post to the channel. So it is never shown,
    logged or put in an error message, and errors are raised without the request attached.
    """

    def __init__(self, url: str):
        self._url = url

    def __repr__(self) -> str:
        return "DiscordWebhook(address hidden)"

    def send(self, text: str) -> None:
        body = json.dumps({"content": text[:MAX_MESSAGE], "allowed_mentions": {"parse": []}}).encode()
        # Discord's edge refuses Python's default user agent
        headers = {"Content-Type": "application/json",
                   "User-Agent": "simple-options/0.2 (+https://github.com/Gabangxa/simple-options)"}
        req = urllib.request.Request(self._url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            why = {401: "the webhook address is wrong", 404: "the webhook was deleted or its address is wrong",
                   429: "too many messages, so Discord asked to wait"}.get(exc.code, "")
            raise DeliveryError(f"Discord answered HTTP {exc.code}{': ' + why if why else ''}") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            raise DeliveryError("Could not reach Discord") from None


def webhook_from(url: str) -> tuple[DiscordWebhook | None, str | None]:
    """The webhook for ``url``, or None and why not, said without repeating the address."""
    url = url.strip()
    if not url:
        return None, "Add DISCORD_WEBHOOK_URL to .env and restart Simple Options to send alerts."
    if not WEBHOOK_URL.fullmatch(url):
        return None, ("DISCORD_WEBHOOK_URL is not a Discord webhook address. Copy it again from the channel's "
                      "Integrations, Webhooks, Copy Webhook URL.")
    return DiscordWebhook(url), None


@dataclass
class AlertSetup:
    """How this copy of the app handles alerts."""

    store: AlertStore
    notifier: DiscordWebhook | None = None   # None: nowhere to send
    checking: bool = False                   # whether this copy checks your positions on a timer
    problem: str | None = None               # why alerts cannot be sent, shown on the page
