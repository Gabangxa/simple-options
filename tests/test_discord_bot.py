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
    assert set(commands) == {"positions", "alerts", "alert"}
    alert = commands["alert"]
    assert {c.name for c in alert.commands} == {"set", "on", "off"}
    kind = next(p for p in alert.get_command("on").parameters if p.name == "kind")
    assert [c.value for c in kind.choices] == ["both", "profit", "loss"]
