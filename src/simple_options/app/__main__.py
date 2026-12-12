"""Start the Simple Options web app.

    python3 -m simple_options.app            # live Bybit data
    python3 -m simple_options.app --demo     # sample data, works offline

Your option positions are read from Bybit when a read-only API key is set, in
BYBIT_API_KEY and BYBIT_API_SECRET or in a .env file in the folder you start from.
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
    args = ap.parse_args()

    import uvicorn

    from ..account import AccountError, BybitAccount, find_credentials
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
                     allowed_hosts=["127.0.0.1", "localhost", "[::1]"] if loopback else None)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
