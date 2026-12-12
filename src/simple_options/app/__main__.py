"""Start the Simple Options web app.

    python3 -m simple_options.app            # live Bybit data
    python3 -m simple_options.app --demo     # sample data, works offline

Your option positions are read from Bybit when a read-only API key is set, in
BYBIT_API_KEY and BYBIT_API_SECRET or in a .env file in the folder you start from.
With --alerts and DISCORD_WEBHOOK_URL set the same way, it also checks them every few
minutes and posts to Discord when one crosses its profit or loss level.
"""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser(prog="python3 -m simple_options.app", description="Simple Options web app")
    ap.add_argument("--demo", action="store_true", help="use sample data instead of live Bybit prices")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    ap.add_argument("--alerts", action="store_true",
                    help="check your positions every few minutes and post Discord alerts (the background app does)")
    args = ap.parse_args()

    import uvicorn

    from ..account import AccountError, BybitAccount, find_credentials, read_env_file
    from ..alerts import CHECK_SECONDS, AlertSetup, AlertStore, webhook_from
    from .server import create_app

    account = problem = None
    env_file = Path.cwd() / ".env"
    if not args.demo:
        try:
            credentials = find_credentials(os.environ, env_file)
        except AccountError as exc:
            credentials, problem = None, str(exc)
        if credentials:
            account = BybitAccount(credentials)
            print(f"Reading your Bybit positions with API key {credentials.fingerprint}.")
        else:
            print(problem or "No Bybit API key found, so your positions are not shown. "
                  "Set BYBIT_API_KEY and BYBIT_API_SECRET, or put them in a .env file here.")

    # Settings live with the app's other data, so every copy shares them; demo ones are not kept.
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    store = AlertStore(None if args.demo else data_home / "simple-options" / "alerts.json")
    webhook = os.environ.get("DISCORD_WEBHOOK_URL") or read_env_file(env_file).get("DISCORD_WEBHOOK_URL", "")
    notifier, alerts_problem = webhook_from(webhook)
    # demo mode brings its own sample positions, which can be used to try the alerts out
    checking = args.alerts and notifier is not None and (account is not None or args.demo)
    if checking:
        print(f"Checking your positions for Discord alerts every {CHECK_SECONDS // 60} minutes.")
    elif args.alerts:
        print(f"Alerts are not checked: {alerts_problem or 'no Bybit API key, so there are no positions to check.'}")

    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if account and not loopback:
        print(f"Warning: anyone who can reach {args.host}:{args.port} can see your Bybit positions.")

    host_in_url = f"[{args.host}]" if ":" in args.host else args.host     # an IPv6 address goes in brackets
    url = f"http://{host_in_url}:{args.port}/"
    print(f"Simple Options running at {url} ({'demo data' if args.demo else 'live Bybit data'}). Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # a page that points its own name at this machine is turned away (DNS rebinding)
    app = create_app(demo=args.demo, account=account, account_problem=problem,
                     allowed_hosts=["127.0.0.1", "localhost", "[::1]"] if loopback else None,
                     alerts=AlertSetup(store, notifier, checking, alerts_problem))
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
