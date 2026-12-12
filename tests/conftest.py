import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from simple_options.market import DemoSource


@pytest.fixture(autouse=True)
def demo_market_holds_still(monkeypatch):
    # Each test sees one demo market. The demo moves with the clock, so a test that asks twice and
    # compares the answers would otherwise fail whenever a price stepped a tick in between.
    frozen = time.time()
    monkeypatch.setattr(DemoSource, "clock", staticmethod(lambda: frozen))


@pytest.fixture
def fake_bybit():
    """A local HTTP server that answers every request with what a test puts in ``state``.

    ``state["body"]`` is a dict sent as JSON, or bytes sent as they are; ``state["status"]``
    is the HTTP status. Like Bybit, a JSON list of rows is cut to the request's ``limit``.
    ``state["routes"]`` maps a URL path to its own body, for tests that need several
    endpoints to answer differently; any other path gets ``state["body"]``. A route can also
    be a function of the parsed query string, for an endpoint whose answer depends on it.
    ``state["headers"]`` keeps each request's headers, in the order of ``state["requests"]``.
    ``state["cut_off"]`` maps a URL path to how many of its next answers stop half way, as a
    dropped connection leaves them: the full length is announced and half the bytes sent.
    ``state["garbled"]`` does the same for answers that are not HTTP at all, as a broken proxy sends.
    A POST, as to a Discord webhook, is kept in ``state["posted"]`` as (path, JSON body) and
    answered with ``state["post_status"]`` and no body.
    """
    state = {"body": None, "status": 200, "requests": [], "headers": [], "routes": {}, "cut_off": {},
             "garbled": {}, "posted": [], "post_status": 204}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            state["headers"].append(self.headers)     # looked up without regard to case, as HTTP does
            parts = urlsplit(self.path)
            if state["garbled"].get(parts.path, 0) > 0:
                state["garbled"][parts.path] -= 1
                self.wfile.write(b"NOT HTTP AT ALL\r\n\r\n")
                self.close_connection = True
                return
            body = state["routes"].get(parts.path, state["body"])
            if callable(body):
                body = body({k: v[0] for k, v in parse_qs(parts.query).items()})
            if isinstance(body, bytes):
                payload, kind = body, "text/html"
            else:
                limit = parse_qs(urlsplit(self.path).query).get("limit")
                if limit and isinstance(body, dict) and "list" in (body.get("result") or {}):
                    rows = body["result"]["list"][:int(limit[0])]
                    body = {**body, "result": {**body["result"], "list": rows}}
                payload, kind = json.dumps(body).encode(), "application/json"
            sent = payload
            if state["cut_off"].get(parts.path, 0) > 0:
                state["cut_off"][parts.path] -= 1
                sent = payload[: len(payload) // 2]     # the connection closes after this answer
            self.send_response(state["status"])
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(sent)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw
            state["posted"].append((urlsplit(self.path).path, body))
            self.send_response(state["post_status"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):    # keep pytest output clean
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()
