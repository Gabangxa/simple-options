"""Reading an exchange's answer over HTTP, where the connection can drop or garble one.

A dropped connection leaves http.client.IncompleteRead, and a garbled answer another
http.client.HTTPException such as BadStatusLine. None of them is an OSError, so they escaped
every "could not reach the exchange" handler and became an internal server error. Here they
become BrokenAnswer, a ConnectionError, after one more try.
"""

from __future__ import annotations

import http.client
import urllib.request
from collections.abc import Callable

# A broken answer is usually a passing network fault, so it is asked for once more.
TRIES = 2


class BrokenAnswer(ConnectionError):
    """The answer was cut off, or was not valid HTTP."""


def read_body(stream) -> bytes:
    """Every byte of ``stream``, a response or an HTTPError carrying one; BrokenAnswer if it stops early."""
    try:
        return stream.read()
    except http.client.IncompleteRead as exc:
        raise BrokenAnswer(f"the answer stopped after {len(exc.partial)} bytes") from exc


def get_body(make_request: Callable[[], urllib.request.Request], timeout: float = 15) -> bytes:
    """The whole body of the answer to ``make_request()``.

    The request is built again for the second try, so a signed one carries a fresh
    timestamp. An HTTPError passes through untouched, for the caller to read.
    """
    for _ in range(TRIES - 1):
        try:
            return _once(make_request, timeout)
        except BrokenAnswer:
            pass
    return _once(make_request, timeout)


def _once(make_request: Callable[[], urllib.request.Request], timeout: float) -> bytes:
    try:
        with urllib.request.urlopen(make_request(), timeout=timeout) as resp:
            return read_body(resp)
    except http.client.HTTPException as exc:
        # a garbled status line or headers: urllib passes these on as they are
        raise BrokenAnswer(f"the answer was not valid HTTP ({type(exc).__name__})") from exc
