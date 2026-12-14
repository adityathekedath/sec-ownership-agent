"""Rate-limited, retrying, thread-safe HTTP client for SEC EDGAR."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import requests

from secagent.config import Settings, get_settings

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})


def _is_s3_missing(resp: requests.Response) -> bool:
    """sec.gov Archives answers a missing file with 403 and S3's AccessDenied XML. A real
    block (too many requests) is 403 with an HTML page, which is retried instead."""
    return resp.status_code == 403 and (
        b"<Code>AccessDenied</Code>" in resp.content[:600] or b"<Code>NoSuchKey</Code>" in resp.content[:600]
    )


class SecError(RuntimeError):
    """A request to the SEC failed after all retries."""


class RateLimiter:
    """Spaces calls at least 1/rate seconds apart, across all threads sharing it."""

    def __init__(
        self,
        rate_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = 1.0 / rate_per_second
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.interval
        delay = slot - now
        if delay > 0:
            self._sleep(delay)


class SecClient:
    """GET requests to sec.gov with the required headers, rate limit and backoff."""

    def __init__(
        self,
        settings: Settings | None = None,
        session: requests.Session | None = None,
        max_retries: int = 5,
        backoff_base: float = 5.0,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        settings = settings or get_settings()
        user_agent = settings.require_user_agent()
        self.limiter = RateLimiter(settings.sec_requests_per_second, sleep=sleep)
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.timeout = timeout
        self._sleep = sleep
        self._local = threading.local()
        self._shared_session = session
        self.headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}

    def _session(self) -> requests.Session:
        if self._shared_session is not None:
            return self._shared_session
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def get(self, url: str, allow_404: bool = False) -> requests.Response | None:
        """GET url. Returns None on 404 when allow_404, else raises SecError on failure."""
        last_error = ""
        for attempt in range(self.max_retries + 1):
            self.limiter.wait()
            try:
                resp = self._session().get(url, headers=self.headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code == 200:
                    return resp
                if allow_404 and (resp.status_code == 404 or _is_s3_missing(resp)):
                    return None
                if resp.status_code not in RETRY_STATUSES:
                    raise SecError(f"HTTP {resp.status_code} for {url}")
                last_error = f"HTTP {resp.status_code}"
            if attempt < self.max_retries:
                delay = self.backoff_base * (2**attempt)
                log.warning("SEC %s for %s; retrying in %.0fs", last_error, url, delay)
                self._sleep(delay)
        raise SecError(f"{last_error} for {url} after {self.max_retries + 1} attempts")

    def get_json(self, url: str, allow_404: bool = False) -> Any:
        resp = self.get(url, allow_404=allow_404)
        return None if resp is None else resp.json()

    def get_text(self, url: str, allow_404: bool = False) -> str | None:
        resp = self.get(url, allow_404=allow_404)
        return None if resp is None else resp.text

    def get_bytes(self, url: str, allow_404: bool = False) -> bytes | None:
        resp = self.get(url, allow_404=allow_404)
        return None if resp is None else resp.content
