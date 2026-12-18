# CLAUDE.md

Simple Options is a read-only crypto options desk for Bybit. It has three parts:

- a pricing core on the standard library (`src/simple_options`)
- a FastAPI app and web page (`src/simple_options/app`)
- a Discord bot (`src/simple_options/discord_bot.py`)

README.md describes the features and the package. CONTRIBUTING.md covers setup and the pull request flow.

## Ground rules

The six ground rules in CONTRIBUTING.md are hard constraints, not preferences:

- it only reads
- keys stay on the user's computer
- tests never touch the network
- positions are long premium only
- the core has no dependencies
- plain words on screen

In practice:

- No code path, endpoint, flag or bot command may place, change or cancel an order, on any exchange.
- `.env` holds the Bybit key and secret and the Discord token. Never print, cat or commit it. To check that a variable is set: `grep -c '^NAME=.' .env`.
- A new package outside `app/` and the bot is a no. Inside them, it needs a sentence on why.

## Commands

- All tests, offline: `.venv/bin/python -m pytest -q`. CI runs the same on Python 3.11 to 3.13.
- One file: `.venv/bin/python -m pytest -q tests/test_outlook.py`
- Front-end syntax check (there are no JS tests and no linter): `node --check src/simple_options/app/static/app.js`
- The app on sample data, beside a copy already on port 8000: `.venv/bin/simple-options --demo --port 8001 --no-browser`

## Writing tests

- Endpoints: use `TestClient(create_app(demo=True))`.
- Live-mode paths:
  - The `live_client` fixture in `tests/test_app.py` points Bybit and Deribit at the fake exchange.
  - `account_app` and the `live_account` fixture in `tests/test_account.py` do the same for a key's positions.
- `fake_bybit` (`tests/conftest.py`) answers by URL path only. `state["routes"][path]` is a dict, bytes, or a function of the query dict. Use a function where two Bybit categories share a path, such as `/v5/market/tickers` for options and for the perpetual.
- An autouse fixture freezes the demo market's clock for each test. A test that needs time to pass must move it itself.
- Discord tests sit behind `pytest.importorskip("discord")`.

## Quirks the code does not show

- Pydantic's `ValidationError` is a `ValueError`. In an `except` chain, catch it first.
- A FastAPI route function called directly receives its `Query(...)` defaults as objects, which are truthy. Pass every argument. For example, `run_alert_check` calls `held_positions` this way.
- Expiry payoffs include Bybit's settlement fees, so a spread's flat ends are not exactly flat, and its best case is not exactly at the strike sold. Compare payoffs with a tolerance, never exactly. See `NOTCH` in `outlook.py`.
- Market reads use two errors:
  - `KeyError` means Bybit lists no such perpetual.
  - `RuntimeError` means Bybit's answer was malformed.

  The server turns each into a `*_problem` sentence instead of failing the request. Keep that split for new reads.
- Every chance on screen comes from the expiry's volatility smile (`Smile.prob_above`, skew included). It is what option prices imply. Never present one as a forecast.

## Text on screen and in replies

- Plain words, short sentences, and each term explained where it first appears. No em dashes in on-screen text or docs.
- Write an option position leg by leg: buy or sell, size, full symbol. For example: buy 8 x HYPE-25DEC26-60-P-USDT, sell 8 x HYPE-25DEC26-52-P-USDT. Never use shorthand such as "the 60/52 put".
- A change people can see also updates README.md and the FAQ (`src/simple_options/app/static/faq.html`), in the same change.
