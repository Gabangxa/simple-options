# Simple Options

A personal options desk for buying crypto options on Bybit: an option chain with live prices, a position builder, and a what-if tool that shows how price, time and volatility change the result. Positions are long premium only (single calls and puts, straddles, strangles and debit spreads), so the most a position itself can lose is the premium you paid plus Bybit's fees. (Hedging it with the perpetual future, which the optional hedge simulator explores, can lose more.)

## Launch the app

You need Python 3.11 or newer. On Ubuntu and Debian, use `python3`.

```bash
git clone https://github.com/Gabangxa/simple-options && cd simple-options
python3 -m venv .venv            # if this fails: sudo apt install python3-venv
source .venv/bin/activate
pip install -e ".[app]"
simple-options                   # live Bybit prices; opens http://127.0.0.1:8000
```

Other ways to start it:

```bash
simple-options --demo            # sample prices, works offline
simple-options --port 8080 --no-browser
python3 -m simple_options.app    # same as simple-options
```

Next time, only `cd simple-options`, `source .venv/bin/activate` and `simple-options` are needed. Stop the app with Ctrl+C.

### As a desktop app (Linux)

```bash
scripts/install-desktop.sh
```

It sets up the Python environment if there is none, then installs, in your home folder only:

- **A background service**, `simple-options.service` (systemd, per user), that runs the app from login on http://127.0.0.1:8000 and restarts it if it crashes. It calls Bybit only while a window is open.
- **A Simple Options entry in the applications menu**, with an icon. It opens the app in its own window, using Brave, Chrome, Chromium or Edge in app mode if you have one (no tabs or address bar), or else a tab in your default browser. The window keeps its own settings, separate from your browser's.
- **A `simple-options` command** that works from any folder and opens the same window. With options, such as `simple-options --demo --port 8001`, it runs a copy in that terminal as before; the background app holds port 8000, so a second copy needs another port.

The service starts in the repository folder, so it finds your `.env`. The command and the icon are links into the repository, so `git pull` updates them.

```bash
systemctl --user restart simple-options # after a pull that changes Python code
systemctl --user stop simple-options    # stop it until the next login
journalctl --user -u simple-options     # its log
scripts/install-desktop.sh --uninstall  # remove the service, menu entry, icon and command
```

With the virtual environment activated, `simple-options` is the app itself rather than this command, and it fails while the service holds port 8000.

## Using it

1. Choose an asset at the top and an expiry date on the left.
2. Click an **ask** price to buy that option. Click a **bid** to sell one, which is only allowed as part of a spread where a bought option covers it.
3. Your position shows what you pay, the most you can lose and gain, the break-even price, the market's chance of profit (read from its volatility skew), and what crossing the bid to ask spread costs you.
4. Move the **What if** levers (price change, days from now, volatility change), or click any cell in the price-by-day heatmap, and the sentence at the top explains the result in plain words, including the implied volatility each option is priced at.
5. **What matters most this week** ranks which assumption your result depends on most.

Not sure which trade to pick? **Find a trade for your view**, under your position, does it the other way round: you say where you think the price will be, and it shows the trades that pay best if you are right.

Prices refresh every 15 seconds. By default, buys are priced at the ask and sells at the bid, which is what you would actually trade at. Switch to "Price at mark" to see mid-market values.

Questions about using it are answered on the **FAQ** page, linked from the top bar (http://127.0.0.1:8000/faq).

### The market read

Under the forward price, five readings for the chosen expiry. Each shows a word or two; click it for the numbers, what they mean and a table across expiry dates.

- **Price**: the move over 24 hours and 7 days on the coin's USDT perpetual, and where the price sits in its 30-day range. For any coin but BTC, BTC's own moves are shown beside it for the market as a whole, with how many percentage points the coin did better or worse over the 7 days, and where Deribit's BTC volatility index sits in its past year.
- **Volatility**: whether options on that date are cheap or rich against the price's own recent moves. At-the-money implied volatility is compared with the realized volatility of as many past days as the date has left (7 to 90). From 10% below to 20% above reads as usual, because implied volatility tends to sit a little above the moves that follow. Every expiry tab carries its reading, so the cheapest dates stand out. For BTC and ETH, Deribit's volatility index (DVOL) shows where today's level sits in its past year.
- **Skew**: which side costs more, from the 25-delta call and put (the risk reversal), and how much the far strikes are priced above the middle.
- **Open contracts**: where traders hold options on that date, on Bybit and Deribit together. Each strike in the chain carries a bar of its open calls and puts, and the strikes with the most calls, the most puts and max pain (the settlement price at which those options would pay their holders the least) are labelled.
- **Perpetual**: funding, the share of accounts net long, and open interest on the coin's USDT perpetual over the past week.

None of it is a forecast, and none of it changes a price or a result elsewhere in the app. Deribit holds most of the crypto option market (about twelve times Bybit's open BTC contracts in December 2026), so its open contracts are added to Bybit's; for coins it does not list, such as XAUT, MNT and DOGE, the counts are Bybit's alone. Deribit is read through its public API with no key or account, and Simple Options never trades there. The read refreshes every minute.

### The volatility skew

Options at different strikes trade at different implied volatilities: the skew. The app joins each expiry's mark IVs into a smooth curve and uses it in two places.

- **Chance of profit** is the chance the market prices, skew included. A single volatility for every strike gets this wrong: on one live 10-day BTC expiry it gave a fall below 90% of the forward a 28% chance, where the skew prices it at 21%.
- **How implied volatility moves when the price does**, in the what-if tools. Choose one of three rules of thumb under the levers:
  - **Follows the skew** (the default): each strike's volatility moves along today's skew. When puts cost more than calls, a fall lifts volatility; when calls cost more, a rise does.
  - **Stays at each strike**: every option keeps today's volatility, as earlier versions did.
  - **Moves with the price**: the skew slides with the price, so at-the-money volatility stays where it is.

  None of the rules changes today's values, and the volatility lever adds on top of whichever you pick. These are rules of thumb from Emanuel Derman's "Regimes of Volatility" (1999), not forecasts. The hedge simulator keeps each option at today's volatility.

### Find a trade for your view

Pick an expiry date and type the range you think the price will be in on that date, or use one of the quick ranges, then press **Find trades**.

- Your range is read as 80% likely, so a narrow range says you are sure and a wide one that you are not.
- Every single call and put, call and put spread, straddle and strangle on that date is priced as you would trade it (ask to buy, bid to sell, or the mark), with Bybit's fees. Each is scored by its average profit at expiry if your view is right, per dollar it could lose.
- The best of each kind is shown with the most it can lose and gain, its break-evens, and its chance of profit on your view next to the market's. Kinds that lose money on average even if you are right are listed by name.
- The market's own odds for your range, and its own 80% range, are shown too. A trade can only pay on average if you are right and the market is not.
- **Load into the builder** puts one contract of each option in your position, where the what-if tools take over.

The finder looks at one expiry at a time and values trades at expiry. It places no orders.

### Gamma trading (optional)

This is off by default, and you can ignore it completely: buying an option works the same with it on or off. Turning it on changes nothing about your position. It adds two readings and a hedge simulator, places no orders and adds no hedge legs.

- **Break-even daily move.** If you hedged away the direction each day, a bought option would make money from the size of daily price moves and lose a little to time decay every day. This is the daily move at which the two balance, before trading fees and funding on the perpetual. For a single option it is the implied volatility written as a daily move, about 2.5% a day at 48% volatility. It does not apply when the position gains little or nothing from bigger moves, for example a debit spread with the price near or above the strike you sold.
- **Realized against implied.** The coin's last 30 daily moves on its USDT perpetual, drawn against the break-even line, with the volatility the price actually showed over 7 and 30 days next to the implied volatility your break-even stands for. Past moves are not a forecast.
- **Hedge simulator.** What delta-hedging the position with the coin's USDT perpetual could return after trading fees and funding, against just holding it. Choose how many days to hold (up to 30, and never past expiry) and when to re-hedge (every 1, 4 or 8 hours, once a day, or when delta drifts past ±0.05, ±0.10 or ±0.20 per bought option), then press **Run simulation**: nothing is calculated until you do. The prices come from one of two places:
  - **Simulated**: a few hundred made-up hourly price paths (fewer for positions of more than two options, so a run stays quick) at a volatility you choose, shown as how the final results spread out, hedged and not hedged. The volatility starts at the coin's realized volatility over the last 30 days when there is enough history, and otherwise at the volatility your break-even stands for. Simulated paths have no sudden price jumps.
  - **Replay recent days**: the coin's actual hourly moves over the last few days, applied to today's price and shown hour by hour.

  It charges a fee on every hedge trade (0.055%, Bybit's standard taker fee) and funding every 8 hours (0.01%), and you can change both. It leaves out the basis between the perpetual and the option's forward, the bid-ask spread when the option is closed, and Bybit's fees on the options themselves, and it keeps implied volatility at today's level. Once you hedge, you can lose more than the premium: fees, funding and price moves between re-hedges are losses of their own, so the simulator always shows the hedged worst case. Neither mode is a forecast.

### Your Bybit positions

With a read-only Bybit API key, the panel at the top shows the options you hold on Bybit. For each one:

- **Profit or loss after fees**: what it is worth at Bybit's mark, less what you paid, the fees you paid to open it, and the fee to close it at your fee rate. Bybit's own figure, before fees, is shown under it.
- **When you opened it**, the underlying price then, and the implied volatility you paid next to today's. These are rebuilt from your trade history, walking back from now until the fills add up to what you hold. The volatility is implied by your fill price with Black-76, like the rest of the app.
- **Delta and time decay**, from today's prices.
- **What it needs from the price**: one line under each group, such as "To make money it needs HYPE below 57.42 on 25 Dec (-9.7%): option prices put the chance at 14%." **What it needs, day by day** opens the detail: the prices that matter at expiry (break-even, the price that gives today's result, your profit alert level, where it makes the most and loses all), each with the market's chance of ending past it; the range option prices put the price in on that date; and a row for each day to expiry with that day's break-even, the price that keeps today's result, and the result if the price does not move.

The chances come from the expiry's volatility skew, the way the market prices each outcome today, so they are not a forecast. Before expiry, implied volatility follows the skew as the price moves, as in the what-if tools.

When you hold one coin on more than one expiry date, **all your positions in that coin together** are shown under the table, on the date the first of them expires: the prices at which they are ahead together, the market's chance of that, and the worst likely price to be at. Later positions are valued on that date at today's implied volatility, with their price moving in proportion to their own forward.

Under them, **open orders** lists your option orders still waiting to fill: the price (or the implied volatility an order was placed at), how far it is from the mark, what you would pay or receive, and what it would do to what you hold if it filled, such as "Closes 4 of the 8 you hold".

Options held in the same coin and expiry are grouped. **View in the what-if tools** loads a group into the builder at your average entry prices and the fees you paid, so the levers, charts and gamma tools work on what you actually hold. A group the builder cannot take, such as a sold option on its own, says why.

To connect, create a key on Bybit under API management: system-generated, with **Read-only** permission. Then put it in a `.env` file in the folder you start the app from:

```bash
BYBIT_API_KEY=your key
BYBIT_API_SECRET=your secret
```

Environment variables with the same names work too, and take precedence. `.env` is in `.gitignore`. Then restart the app.

- The app only reads. It calls four read endpoints (the key's own description, your option positions, your open orders, your trade history) and refuses a key that is allowed to trade.
- The secret is never sent, logged or shown. Each request carries an HMAC signature made from it, and the app shows only the key's first and last four characters.
- Bybit keys that are not bound to an IP address expire, typically after about three months. The panel shows the expiry date and warns two weeks ahead.
- The app answers only to `127.0.0.1` and `localhost`, so another website cannot read your positions through your browser.

`simple-options --demo` shows sample positions instead.

### Fees

Bybit's option fees are included by default, using the method on Bybit's [fee help page](https://www.bybit.com/en/help-center/article/Bybit-Option-Fees-Explained):

- Trading fee, when you open and when you close early: the smaller of (fee rate x index price) and (7% x option price), per contract. The default rate is 0.03%, the regular rate for orders that fill immediately; set 0.02% if you use limit orders that wait on the book, or your own VIP rate.
- Settlement fee, only on options that expire in the money: the smaller of (0.015% for BTC and ETH, 0.02% for other coins, x index price) and (12.5% x the option's value at expiry). Daily options have none; the app treats any expiry that is not on a Friday as a daily.

Every result (what you pay, the most you can lose and gain, break-evens, charts, the heatmap and the what-if sentence) is after fees. Untick "Include Bybit fees" to see results without them. The index price is approximated by the forward for that expiry. The hedge simulator is the exception: it charges its own fees on the perpetual trades and leaves the option fees out, as described above.

## Discord alerts and the Discord bot

Both are optional and only read: neither can place or change an order. Both work while the computer running Simple Options is on and awake.

**Alerts.** The background app checks your positions every 5 minutes and posts to a Discord channel when one crosses its profit level (+100% of what you paid, after fees, by default) or its loss level (-50%). Each position's levels and switches are in the positions panel, next to the position. A level alerts once, and again only after the position moves 10 points back and crosses it anew. To set it up:

1. In Discord, in a private server of your own, open a channel's settings: Integrations, Webhooks, New Webhook, Copy Webhook URL.
2. Add it to `.env` as `DISCORD_WEBHOOK_URL=...`. Treat it like a password: anyone with it can post to the channel.
3. Run `scripts/install-desktop.sh` again (or `systemctl --user restart simple-options`), then use "Send a test message" under your positions.

**The bot** answers you, and only you, with replies only you can see: `/positions`, `/outlook position` (what a position needs from the price, day by day, as under it in the app), `/alerts`, `/alert set position profit loss`, and `/alert on` or `/alert off` for one position or all of them. It connects out to Discord, so nothing on your computer is opened to the internet. To set it up:

1. At [discord.com/developers/applications](https://discord.com/developers/applications), create an application. On its Bot page, turn off Public Bot, then Reset Token and copy the token.
2. Under OAuth2, URL Generator, tick the `bot` and `applications.commands` scopes and no permissions, open the link and add the bot to your private server.
3. In Discord's settings, Advanced, turn on Developer Mode, then right-click your own name and Copy User ID.
4. Add both to `.env` as `DISCORD_BOT_TOKEN=...` and `DISCORD_OWNER_ID=...`, and run `scripts/install-desktop.sh` again. It installs discord.py and starts the bot as a second background service, `simple-options-discord`.

The first time, the slash commands can take a little while to appear in Discord.

## What is in the package

| Module | Does |
| --- | --- |
| `simple_options.black76` | Black-76 price on the forward, Greeks, implied vol solver |
| `simple_options.symbols` | Parses Bybit option symbols, time to the 08:00 UTC expiry |
| `simple_options.position` | Positions of legs, the long-premium rule, P&L grids, break-evens, probability of profit |
| `simple_options.smile` | Each expiry's volatility skew: IV between strikes, how IV moves with the price, and the chance the price ends above a level |
| `simple_options.finder` | Trade finder: ranks long-premium trades in one expiry for a price range you expect |
| `simple_options.market` | Live chains, daily and hourly closes, and the perpetual's funding, long/short ratio and open interest from Bybit's public API (no key needed), and demo data |
| `simple_options.deribit` | Open contracts per option and the DVOL volatility index from Deribit's public API (read only, no key), and demo data |
| `simple_options.marketread` | The market read: the price's recent moves against BTC's, volatility against past moves, skew, open contracts and max pain per expiry, and the perpetual's crowd |
| `simple_options.outlook` | What a held position needs from the price: the levels that matter at expiry with the market's chances, and day by day to expiry; and a coin's positions on several dates together |
| `simple_options.account` | Your open option positions, read from Bybit with a read-only key, and how each was opened |
| `simple_options.gamma` | Optional gamma-trading analysis: break-even daily move, realized volatility from daily closes |
| `simple_options.hedging` | Optional hedge simulator: delta-hedging a position with the perpetual along simulated or past hourly paths, after fees and funding |
| `simple_options.app` | FastAPI server and web page |
| `simple_options.validation` and `scripts/validate_bybit.py` | Checks the core's prices and Greeks against Bybit's marks |

Units, chosen to match Bybit: prices in USDT, volatility as a decimal, time on a 365-day calendar, vega per volatility point, theta per calendar day.

## Checking the maths against Bybit

```bash
python3 scripts/validate_bybit.py --coins BTC ETH --csv misses.csv --save-raw raw/
```

It prices every listed option with Bybit's own mark IV and checks that the result is within one tick of Bybit's mark price, and that the Greeks agree. It prints `PASS` or `FAIL`, plus a `UNITS?` line if a Greek differs by a fixed factor such as 100 or 365.

## Contributing

Contributions are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) has the ground rules (the app only reads, keys stay on your computer, tests never touch the network), how to set up and run the tests, and how pull requests are reviewed. Report security problems privately, as [SECURITY.md](SECURITY.md) explains. Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

```bash
pip install -e ".[dev]"
pytest
```

## Not yet included

- The dynamic premium cap from the project brief
- Implied volatility over time: as days pass in the what-if tools, each option keeps its own expiry's volatility rather than taking on that of shorter expiries
- Trades over more than one expiry in the finder, and butterflies
- Saved and compared scenarios

This is a learning and analysis tool, not trading advice. Check every number against Bybit before you trade.

## Licence

Apache License 2.0: see [LICENSE](LICENSE). It comes with no warranty, and contributions are accepted under the same licence.
