import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from simple_options.alerts import AlertSetup, AlertStore, DiscordWebhook  # noqa: E402
from simple_options.app.server import create_app  # noqa: E402
from simple_options.discord_bot import (  # noqa: E402
    NOT_OWNER,
    AppClient,
    alert_set_reply,
    alert_switch_reply,
    alerts_reply,
    build_bot,
    outlook_reply,
    outlook_text,
    positions_reply,
    split_message,
)


@pytest.fixture
def app() -> AppClient:
    """The bot's view of the app on demo positions, with alerts set up (nothing is sent in these tests)."""
    setup = AlertSetup(AlertStore(None), DiscordWebhook("https://discord.com/api/webhooks/1/never-called"), checking=True)
    client = TestClient(create_app(demo=True, alerts=setup))

    def transport(method, path, body):
        r = client.request(method, path, json=body)
        return r.status_code, r.json()

    return AppClient("http://testserver", transport)


def keys(app: AppClient) -> dict[str, str]:
    return {g["coin"]: g["key"] for g in app.call("GET", "/api/account")["groups"]}


def test_positions_show_each_result_after_fees_and_its_alerts(app):
    text = "\n".join(positions_reply(app))
    for key in keys(app).values():
        assert f"**{key}**" in text
    assert "after fees" in text and "- Bought" in text and "- Sold" in text
    assert "Alerts: profit at +100%, loss at -50%" in text


def test_a_level_set_from_discord_is_the_apps_own(app):
    eth = keys(app)["ETH"]
    assert alert_set_reply(app, eth.lower().replace("-", " "), 60, None) == f"**{eth}**: profit at +60%, loss at -50%."
    assert app.call("GET", "/api/alerts")["positions"][eth]["profit_pct"] == 60


def test_a_coin_alone_names_its_only_position(app):
    eth = keys(app)["ETH"]
    assert alert_set_reply(app, "eth", None, -30) == f"**{eth}**: profit at +100%, loss at -30%."


def test_a_level_out_of_range_is_explained(app):
    assert alert_set_reply(app, keys(app)["ETH"], None, 20) == "The loss level must be between -100% and 0%."
    assert alert_set_reply(app, keys(app)["ETH"], None, None).startswith("Give a profit level")


def test_an_unknown_position_lists_the_ones_held(app):
    reply = alert_set_reply(app, "DOGE-1JAN27", 50, None)
    assert reply.startswith("You hold no position called DOGE-1JAN27. Your positions: ")
    assert all(key in reply for key in keys(app).values())


def test_alerts_switched_from_discord(app):
    btc = keys(app)["BTC"]
    assert alert_switch_reply(app, False, None, "both") == "Discord alerts are now off for every position."
    assert alerts_reply(app)[0].startswith("Discord alerts are off for every position.")
    assert alert_switch_reply(app, True, None, "both") == "Discord alerts are now on for every position."
    assert alert_switch_reply(app, False, btc, "loss") == f"**{btc}**: profit at +100%, loss alert off."
    assert f"**{btc}**: profit at +100%, loss alert off (now " in alerts_reply(app)[0]


def test_the_outlook_says_what_a_position_needs_day_by_day(app):
    eth = keys(app)["ETH"]
    text = "\n".join(outlook_reply(app, eth))
    assert text.startswith(f"**{eth}**, ")
    assert "To make money it needs ETH below **" in text and "option prices put the chance at **" in text
    assert "Prices that matter on " in text and "break-even" in text and "your profit alert (+100%)" in text
    assert "Day by day: break-even / to keep today's result / result if ETH stays at " in text
    assert ", expiry: " in text and "not a forecast" in text
    # ETH is held on one date only, so there is nothing to put together
    assert "positions together" not in text


def test_the_outlook_of_a_coin_held_on_two_dates_adds_them_together(app):
    btc = next(g["key"] for g in app.call("GET", "/api/account")["groups"] if g["coin"] == "BTC")
    text = "\n".join(outlook_reply(app, btc))
    assert "All your BTC positions together on " in text


def test_the_outlook_of_a_position_not_held_lists_the_ones_held(app):
    assert outlook_reply(app, "DOGE-1JAN27")[0].startswith("You hold no position called DOGE-1JAN27.")


def test_two_break_evens_say_whether_it_needs_the_price_outside_or_between_them():
    def group(high_side):
        low_side = "below" if high_side == "above" else "above"
        level = lambda price, side: {"kind": "breakeven", "price": price, "move_pct": 0.0, "pnl": 0.0,
                                     "side": side, "chance": None}
        decay = [{"at": "2026-12-25T08:00:00+00:00", "at_expiry": True, "breakevens": [60.0, 68.0], "hold": [],
                  "pnl_unchanged": 1.0}]
        return {"key": "HYPE-25DEC26", "coin": "HYPE", "pnl_pct": None, "alerts": None, "outlook": {
            "expiry": "2026-12-25T08:00:00+00:00", "days_to_expiry": 6.8, "pnl_now": -1.0, "forward": 64.0,
            "theta_now": -0.1, "chance_of_profit": 0.4, "market_range": [],
            "levels": [level(68.0, high_side), level(60.0, low_side)], "decay": decay}}
    # a straddle makes money outside its break-evens, a butterfly between them
    assert "needs HYPE below **60** or above **68**" in outlook_text(group("above"))
    assert "needs HYPE between **60** and **68**" in outlook_text(group("below"))


def test_when_the_app_is_not_running_the_bot_says_so():
    assert positions_reply(AppClient("http://127.0.0.1:9")) == [
        "Simple Options is not answering at http://127.0.0.1:9: is it running?"]


def test_a_long_reply_is_split_between_lines():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(100))
    pieces = split_message(text)
    assert len(pieces) > 1 and all(len(p) <= 2000 for p in pieces) and "\n".join(pieces) == text
    assert [len(p) for p in split_message("y" * 4500)] == [2000, 2000, 500]


# ---- the Discord side ------------------------------------------------------------

discord = pytest.importorskip("discord")


class Response:
    def __init__(self):
        self.sent = []

    async def send_message(self, content, ephemeral=False):
        self.sent.append((content, ephemeral))


def interaction(user_id: int):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), type=discord.InteractionType.application_command,
                           response=Response())


def test_only_the_owner_is_answered():
    _, tree = build_bot(AppClient(), owner_id=42)
    stranger, owner = interaction(7), interaction(42)
    assert asyncio.run(tree.interaction_check(stranger)) is False
    assert stranger.response.sent == [(NOT_OWNER, True)]
    assert asyncio.run(tree.interaction_check(owner)) is True and owner.response.sent == []


def test_the_commands_discord_shows():
    _, tree = build_bot(AppClient(), owner_id=42)
    commands = {c.name: c for c in tree.get_commands()}
    assert set(commands) == {"positions", "outlook", "alerts", "alert"}
    alert = commands["alert"]
    assert {c.name for c in alert.commands} == {"set", "on", "off"}
    kind = next(p for p in alert.get_command("on").parameters if p.name == "kind")
    assert [c.value for c in kind.choices] == ["both", "profit", "loss"]
