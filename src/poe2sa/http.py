"""The one HTTP client every collector must use.

It exists so the tool can never look like a bot hammering GGG or poe.ninja:

* identifies itself with a User-Agent that includes a contact email
* waits a minimum interval between calls to the same host
* reads GGG's X-Rate-Limit-* headers and slows down *before* hitting a limit
* on 429 waits Retry-After, then backs off further
* never retries other 4xx errors (repeated 4xx gets access restricted)
* sends ETag / Last-Modified so unchanged data costs the server nothing
* trips a per-host circuit breaker after repeated failures and stays off for a day
* logs every request so request volume can be audited

Only GET is supported on purpose: this tool reads public data and nothing else.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import httpx

from .config import SafetyConfig

log = logging.getLogger(__name__)

# Hosts this tool is allowed to call. Anything else is refused outright.
ALLOWED_HOSTS = {"web.poecdn.com", "poe.ninja", "assets.poe.ninja"}

# Fraction of a rate-limit window we allow ourselves to use.
RATE_LIMIT_HEADROOM = 0.5


class SourceUnavailable(Exception):
    """The host's circuit breaker is open, or the request failed for good."""


@dataclass
class Response:
    status: int
    body: str
    from_cache: bool
    content: bytes = b""

    def json(self):
        return json.loads(self.body)


def parse_rule(value: str) -> list[tuple[int, int, int]]:
    """Parse 'a:b:c,d:e:f' into [(a, b, c), (d, e, f)]."""
    out = []
    for part in value.split(","):
        bits = part.strip().split(":")
        if len(bits) == 3 and all(b.strip().isdigit() for b in bits):
            out.append(tuple(int(b) for b in bits))  # type: ignore[arg-type]
    return out


def rate_limit_wait(headers: httpx.Headers) -> float:
    """Seconds to wait so we stay inside GGG's advertised rate limits.

    X-Rate-Limit-{rule}        -> max_hits:period:restrict_time
    X-Rate-Limit-{rule}-State  -> current_hits:period:active_restriction
    """
    rules = headers.get("x-rate-limit-rules")
    if not rules:
        return 0.0
    wait = 0.0
    for rule in rules.split(","):
        rule = rule.strip().lower()
        limits = parse_rule(headers.get(f"x-rate-limit-{rule}", ""))
        states = parse_rule(headers.get(f"x-rate-limit-{rule}-state", ""))
        for (max_hits, period, _), (hits, _p, restricted) in zip(limits, states):
            if restricted > 0:
                wait = max(wait, float(restricted))
            elif max_hits > 0 and hits >= max_hits * RATE_LIMIT_HEADROOM:
                # Past our self-imposed share of the window: sit out the window.
                wait = max(wait, float(period))
    return wait


class SafeClient:
    def __init__(
        self,
        conn: sqlite3.Connection,
        user_agent: str,
        safety: SafetyConfig,
        min_intervals: dict[str, float],
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if "contact:" not in user_agent:
            raise ValueError("User-Agent must include a contact")
        self.conn = conn
        self.safety = safety
        self.min_intervals = min_intervals
        self.clock = clock
        self.sleep = sleep
        self._last_call: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}
        self.http = httpx.Client(
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            timeout=safety.request_timeout_seconds,
            follow_redirects=False,  # never get bounced to a host we didn't choose
            transport=transport,
        )

    # ---- circuit breaker -------------------------------------------------

    def _health(self, host: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM source_health WHERE host=?", (host,)
        ).fetchone()

    def breaker_open(self, host: str) -> bool:
        row = self._health(host)
        return bool(row and row["open_until"] > self.clock())

    def _record_ok(self, host: str) -> None:
        self.conn.execute(
            "INSERT INTO source_health(host, consecutive_errors, open_until, last_ok_at) "
            "VALUES(?, 0, 0, ?) ON CONFLICT(host) DO UPDATE SET "
            "consecutive_errors=0, open_until=0, last_ok_at=excluded.last_ok_at",
            (host, int(self.clock())),
        )
        self.conn.commit()

    def _record_error(self, host: str, message: str) -> None:
        row = self._health(host)
        errors = (row["consecutive_errors"] if row else 0) + 1
        open_until = 0
        if errors >= self.safety.max_consecutive_errors:
            open_until = int(self.clock() + self.safety.breaker_hours * 3600)
            log.warning("Circuit breaker OPEN for %s until %s: %s", host, open_until, message)
        self.conn.execute(
            "INSERT INTO source_health(host, consecutive_errors, open_until, last_error) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(host) DO UPDATE SET "
            "consecutive_errors=excluded.consecutive_errors, open_until=excluded.open_until, "
            "last_error=excluded.last_error",
            (host, errors, open_until, message[:500]),
        )
        self.conn.commit()

    def reset_breaker(self, host: str) -> None:
        self.conn.execute(
            "UPDATE source_health SET consecutive_errors=0, open_until=0 WHERE host=?", (host,)
        )
        self.conn.commit()

    # ---- pacing ----------------------------------------------------------

    def _pace(self, host: str) -> None:
        now = self.clock()
        ready_at = max(
            self._last_call.get(host, 0.0) + self.min_intervals.get(host, 5.0),
            self._blocked_until.get(host, 0.0),
        )
        if ready_at > now:
            self.sleep(ready_at - now)
        self._last_call[host] = self.clock()

    def _log(self, host: str, path: str, status: int | None, from_cache: bool, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO request_log(ts, host, path, status, from_cache, note) VALUES(?,?,?,?,?,?)",
            (int(self.clock()), host, path, status, int(from_cache), note[:200]),
        )
        self.conn.commit()

    # ---- the only public request method ----------------------------------

    def get_bytes(self, url: str) -> bytes:
        """Download a small static file (an item icon). Same pacing, limits and breaker."""
        return self.get(url, binary=True).content

    def get(self, url: str, params: dict | None = None, binary: bool = False) -> Response:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https" or host not in ALLOWED_HOSTS:
            raise ValueError(f"Refusing to call {url}: not an allowed HTTPS host")
        if self.breaker_open(host):
            raise SourceUnavailable(f"{host} is paused by the circuit breaker")

        full_url = str(httpx.URL(url, params=params))
        cached = None if binary else self.conn.execute(
            "SELECT * FROM http_cache WHERE url=?", (full_url,)
        ).fetchone()

        attempt = 0
        while True:
            attempt += 1
            self._pace(host)
            headers = {}
            if cached is not None:
                if cached["etag"]:
                    headers["If-None-Match"] = cached["etag"]
                if cached["last_modified"]:
                    headers["If-Modified-Since"] = cached["last_modified"]
            try:
                r = self.http.get(full_url, headers=headers)
            except httpx.HTTPError as exc:
                self._log(host, parts.path, None, False, f"network: {exc!r}")
                if attempt <= self.safety.max_retries:
                    self.sleep(min(300.0, 10.0 * 2 ** (attempt - 1)))
                    continue
                self._record_error(host, f"network: {exc!r}")
                raise SourceUnavailable(f"{host} unreachable: {exc!r}") from exc

            # Respect advertised limits for the *next* call, whatever this one returned.
            wait = rate_limit_wait(r.headers)
            if wait:
                self._blocked_until[host] = max(
                    self._blocked_until.get(host, 0.0), self.clock() + wait
                )
                log.info("Rate-limit headroom reached on %s; next call waits %.0fs", host, wait)

            if r.status_code == 304 and cached is not None:
                self._log(host, parts.path, 304, True)
                self._record_ok(host)
                return Response(200, cached["body"], True)

            if r.status_code == 200 and binary:
                self._log(host, parts.path, 200, False)
                self._record_ok(host)
                return Response(200, "", False, r.content)

            if r.status_code == 200:
                self._log(host, parts.path, 200, False)
                self.conn.execute(
                    "INSERT INTO http_cache(url, etag, last_modified, body, fetched_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET etag=excluded.etag, "
                    "last_modified=excluded.last_modified, body=excluded.body, "
                    "fetched_at=excluded.fetched_at",
                    (full_url, r.headers.get("etag"), r.headers.get("last-modified"),
                     r.text, int(self.clock())),
                )
                self.conn.commit()
                self._record_ok(host)
                return Response(200, r.text, False)

            if r.status_code == 429:
                retry_after = _retry_after_seconds(r.headers)
                self._log(host, parts.path, 429, False, f"retry-after {retry_after}")
                # Honour Retry-After, then add our own backoff on top.
                backoff = retry_after + 30.0 * attempt
                self._blocked_until[host] = self.clock() + backoff
                if attempt <= self.safety.max_retries:
                    continue
                self._record_error(host, "429 rate limited repeatedly")
                raise SourceUnavailable(f"{host} kept rate limiting us; backing off")

            if 500 <= r.status_code < 600:
                self._log(host, parts.path, r.status_code, False)
                if attempt <= self.safety.max_retries:
                    self.sleep(min(300.0, 15.0 * 2 ** (attempt - 1)))
                    continue
                self._record_error(host, f"HTTP {r.status_code}")
                raise SourceUnavailable(f"{host} returned {r.status_code}")

            # Any other 4xx: our request is wrong. Never retry; count it.
            self._log(host, parts.path, r.status_code, False, "client error, not retried")
            self._record_error(host, f"HTTP {r.status_code} on {parts.path}")
            raise SourceUnavailable(f"{host} returned {r.status_code} for {parts.path}")

    def close(self) -> None:
        self.http.close()


def _retry_after_seconds(headers: httpx.Headers) -> float:
    value = headers.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except ValueError:
        return 60.0  # unknown format: be conservative
