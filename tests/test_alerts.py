import pytest

from simple_options.alerts import AlertStore, DeliveryError, DiscordWebhook, check, webhook_from

KEY = "HYPE-25DEC26"


def position(pct: float, key: str | None = KEY, cost: float = 20.0) -> dict:
    """A held position as /api/account gives it: a put spread, up or down ``pct`` after fees."""
    return {"key": key, "coin": "HYPE", "code": "25DEC26", "days_to_expiry": 12.5,
            "cost": cost, "pnl": cost * pct / 100, "pnl_pct": pct,
            "legs": [{"side": "buy", "size": 8.0, "strike": 60.0, "type": "P", "forward": 57.9},
                     {"side": "sell", "size": 8.0, "strike": 52.0, "type": "P", "forward": 57.9}]}


class Outbox:
    """Stands in for Discord: keeps what is sent, or turns it away."""

    def __init__(self, refuse: bool = False):
        self.sent: list[str] = []
        self.refuse = refuse

    def send(self, text: str) -> None:
        if self.refuse:
            raise DeliveryError("Could not reach Discord")
        self.sent.append(text)


def test_a_profit_alert_is_sent_once_and_again_only_after_moving_back(tmp_path):
    store, out = AlertStore(tmp_path / "alerts.json"), Outbox()
    for pct in (99, 104, 120, 95):        # crosses +100% once; 95 is within 10 points of it
        check([position(pct)], store, out.send)
    assert len(out.sent) == 1 and out.sent[0].startswith("**Profit alert: HYPE 25DEC26 is up 104%**")
    for pct in (89, 101):                 # back below +90%, then across again
        check([position(pct)], store, out.send)
    assert len(out.sent) == 2


def test_a_loss_alert_at_the_default_level_names_the_legs():
    out = Outbox()
    check([position(-52)], AlertStore(None), out.send)
    assert len(out.sent) == 1
    text = out.sent[0]
    assert text.startswith("**Loss alert: HYPE 25DEC26 is down 52%** (-10.40 USDT after fees)")
    assert "Bought 8 × 60 put, sold 8 × 52 put" in text
    assert "Paid 20.00 USDT, worth 9.60 if closed now. HYPE at 57.9, 12.5 days left." in text
    assert "Alert at -50%: it can alert again once back above -40%." in text


def test_a_switched_off_level_and_alerts_turned_off_send_nothing():
    store, out = AlertStore(None), Outbox()
    store.update(KEY, profit_on=False)
    check([position(150)], store, out.send)
    store.update(KEY, profit_on=True)
    store.set_enabled(False)
    check([position(150)], store, out.send)
    assert out.sent == []
    store.set_enabled(True)
    check([position(150)], store, out.send)
    assert len(out.sent) == 1


def test_a_changed_level_is_checked_afresh():
    store, out = AlertStore(None), Outbox()
    check([position(105)], store, out.send)
    store.update(KEY, profit_pct=50)
    check([position(105)], store, out.send)
    assert len(out.sent) == 2 and "Alert at +50%" in out.sent[1]


def test_positions_that_cannot_be_measured_do_not_alert():
    out = Outbox()
    unpriced = {**position(0), "cost": None, "pnl": None, "pnl_pct": None}
    unreadable = position(500, key=None)
    check([unpriced, unreadable], AlertStore(None), out.send)
    assert out.sent == []


def test_an_alert_discord_did_not_take_is_tried_at_the_next_check():
    store = AlertStore(None)
    result = check([position(110)], store, Outbox(refuse=True).send)
    assert result.sent == [] and result.failed == [f"{KEY} profit: Could not reach Discord"]
    out = Outbox()
    check([position(110)], store, out.send)
    assert len(out.sent) == 1


def test_a_position_no_longer_held_goes_back_to_the_defaults(tmp_path):
    path = tmp_path / "alerts.json"
    AlertStore(path).update(KEY, profit_pct=40)
    AlertStore(path).update("BTC-26DEC26", loss_pct=-20)
    check([position(0, key="BTC-26DEC26")], AlertStore(path), Outbox().send)
    reread = AlertStore(path)            # as another copy of the app sees the file
    assert reread.levels("BTC-26DEC26").loss_pct == -20
    assert reread.levels(KEY).profit_pct == 100


def test_a_damaged_settings_file_is_set_aside_not_lost(tmp_path):
    path = tmp_path / "alerts.json"
    path.write_text("{not json")
    assert AlertStore(path).levels(KEY).profit_pct == 100
    assert (tmp_path / "alerts.json.bad").read_text() == "{not json"


def test_levels_outside_their_range_are_refused():
    store = AlertStore(None)
    with pytest.raises(ValueError, match="loss level"):
        store.update(KEY, loss_pct=10)
    with pytest.raises(ValueError, match="profit level"):
        store.update(KEY, profit_pct=0)


def test_the_webhook_posts_the_text_and_pings_no_one(fake_bybit):
    url, state = fake_bybit
    DiscordWebhook(f"{url}/api/webhooks/1/abc").send("up 104% @everyone")
    assert state["posted"] == [("/api/webhooks/1/abc", {"content": "up 104% @everyone", "allowed_mentions": {"parse": []}})]


def test_a_refused_message_says_why_without_the_address(fake_bybit):
    url, state = fake_bybit
    state["post_status"] = 404
    with pytest.raises(DeliveryError) as err:
        DiscordWebhook(f"{url}/api/webhooks/1/secret-token").send("x")
    assert "404" in str(err.value) and "deleted" in str(err.value)
    # the address is a secret: it is in neither the message nor an attached cause
    assert "secret-token" not in str(err.value) and err.value.__cause__ is None and err.value.__suppress_context__
    assert "secret-token" not in repr(DiscordWebhook("https://discord.com/api/webhooks/1/secret-token"))


def test_only_a_discord_webhook_address_is_used():
    hook, problem = webhook_from("")
    assert hook is None and "DISCORD_WEBHOOK_URL" in problem
    hook, problem = webhook_from("https://example.com/api/webhooks/1/abc")
    assert hook is None and "example.com" not in problem
    assert webhook_from(" https://discord.com/api/webhooks/123/AbC-_d ")[0] is not None
