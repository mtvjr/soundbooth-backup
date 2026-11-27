"""Bounded synchronous transfers. Only the service's network worker uses this client.

Clock injection needs monotonic(), time(), and sleep(seconds). HTTP transport
injection uses httpx.BaseTransport (including httpx.MockTransport).
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import io
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Annotated, BinaryIO, Callable, Protocol
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import Field, FiniteFloat

from .models import DomainValue, PositiveInt
from .transfers import TransferLease, TransferQueue

from .filesystem import replace_file
from .errors import (
    AuthenticationRequired,
    Cancelled,
    ExpiredLocation,
    InvalidMedia,
    PersistentNetworkFailure,
    ProviderSchemaChanged,
    StorageFailure,
    UnavailableContent,
)


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def time(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class NetworkSettings(DomainValue):
    interval: Annotated[FiniteFloat, Field(ge=0)] = 1.0
    mib_per_second: Annotated[FiniteFloat, Field(ge=0)] = 2.0
    retries: Annotated[int, Field(ge=0, le=20)] = 3
    max_asset_bytes: PositiveInt = 2 * 1024**3
    timeout: Annotated[FiniteFloat, Field(gt=0)] = 10.0


def validate_url(url: str) -> str:
    """Reject cleartext, userinfo, fragments and non-HTTPS targets without echoing them."""
    try:
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.password is not None
            or target.fragment
            or target.port not in (None, 443)
            or any(c.isspace() or ord(c) < 32 for c in url)
        ):
            raise ValueError
        # Also force HTTPX to validate the authority before entering a transfer.
        httpx.URL(url)
    except (ValueError, TypeError, httpx.InvalidURL):
        raise UnavailableContent("Invalid HTTPS transfer location") from None
    return url


class _RetryTransfer(Exception):
    def __init__(self, delay: float = 0):
        self.delay = delay


class NetworkClient:
    def __init__(
        self,
        token: str,
        settings: NetworkSettings | None = None,
        cancel: threading.Event | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Clock | None = None,
        coordinator: TransferQueue | None = None,
    ):
        if not isinstance(token, str) or any(ord(c) < 33 or ord(c) > 126 or c in ';,\\"' for c in token):
            raise ValueError("Invalid session token")
        self.settings = settings or NetworkSettings()
        self.coordinator = coordinator
        self.priority: int | Callable[[], int] = 10
        self._lease: TransferLease | None = None
        self._retry_at: dict[str, float] = {}
        self.cancel = cancel or threading.Event()
        self._token = token
        self._clock = clock or time
        self._last_start: float | None = None
        self._bandwidth_deadline = self._clock.monotonic()
        self._client = httpx.Client(
            transport=transport, timeout=self.settings.timeout, follow_redirects=False, trust_env=False
        )

    def __enter__(self) -> NetworkClient:
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self._client.close()
        self._token = ""

    def _check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled("Transfer cancelled")

    def _sleep(self, seconds: float):
        deadline = self._clock.monotonic() + max(0, seconds)
        while True:
            self._check_cancel()
            remaining = deadline - self._clock.monotonic()
            if remaining <= 0:
                return
            self._clock.sleep(min(remaining, 0.1))

    def _pace_request(self):
        self._check_cancel()
        last = self.coordinator.last_start if self.coordinator else self._last_start
        interval = (
            max(self.settings.interval, self.coordinator.last_interval)
            if self.coordinator
            else self.settings.interval
        )
        if last is not None:
            self._sleep(last + interval - self._clock.monotonic())
        self._last_start = self._clock.monotonic()
        if self.coordinator:
            self.coordinator.last_start = self._last_start
            self.coordinator.last_interval = self.settings.interval

    def _pace_bytes(self, size: int):
        if self.settings.mib_per_second:
            now = self._clock.monotonic()
            self._bandwidth_deadline = max(now, self._bandwidth_deadline) + (
                size / (self.settings.mib_per_second * 1024**2)
            )
            self._sleep(self._bandwidth_deadline - now)
        else:
            self._check_cancel()

    def _retry_after(self, value: str | None) -> float:
        if not value:
            return 0
        try:
            delay = float(value)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                delay = parsed.timestamp() - self._clock.time()
            except (ValueError, TypeError, OverflowError):
                return 0
        return max(0, delay) if math.isfinite(delay) else 0

    def _transfer(
        self,
        url: str,
        sink: BinaryIO,
        authenticated: bool,
        max_bytes: int,
        expected_types: tuple[str, ...] | None,
        on_headers: Callable[[int | None], None] | None = None,
        redirect_validator: Callable[[str], str] | None = None,
    ):
        current = validate_url(url)
        allow_auth = authenticated
        for redirects in range(11):
            target = urlsplit(current)
            host = target.hostname or ""
            retry_at = self.coordinator.retry_at(host) if self.coordinator else self._retry_at.get(host, 0)
            delay = retry_at - self._clock.monotonic()
            if delay > 0:
                raise _RetryTransfer(delay)
            self._pace_request()
            cookie_sent = allow_auth and target.hostname == "soundbooth.app" and bool(self._token)
            # Explicit request construction prevents server-set cookies from becoming
            # credentials on later requests. No cookies except this in-memory token.
            request = self._client.build_request(
                "GET",
                current,
                headers={
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    "User-Agent": "Soundbooth-Backup/0.1",
                },
            )
            request.headers.pop("Cookie", None)
            if cookie_sent:
                request.headers["Cookie"] = "__Secure-authjs.session-token=" + self._token
            with closing(self._client.send(request, stream=True)) as response:
                code = response.status_code
                if code in (301, 302, 303, 307, 308):
                    if redirects == 10 or not response.headers.get("location"):
                        raise UnavailableContent("Invalid transfer redirect")
                    next_url = validate_url(urljoin(current, response.headers["location"]))
                    if redirect_validator is not None:
                        redirect_validator(next_url)
                    if urlsplit(next_url).hostname != target.hostname:
                        allow_auth = False
                    if cookie_sent and urlsplit(next_url).path.rstrip("/") in (
                        "/login",
                        "/signin",
                        "/sign-in",
                        "/api/auth/signin",
                    ):
                        raise AuthenticationRequired("The provider session needs renewal")
                    current = next_url
                    continue
                if code in (408, 425, 429) or 500 <= code <= 599:
                    delay = self._retry_after(response.headers.get("Retry-After"))
                    deadline = self._clock.monotonic() + delay
                    if self.coordinator:
                        self.coordinator.defer_host(host, deadline)
                    else:
                        self._retry_at[host] = deadline
                    raise _RetryTransfer(delay)
                if code in (401, 403):
                    # Stream locations can expire independently of the session. The
                    # service refreshes them against the frozen book before retrying.
                    if cookie_sent and not target.path.startswith("/player/api/stream/"):
                        raise AuthenticationRequired("The provider session needs renewal")
                    raise ExpiredLocation("The requested source location is no longer available")
                if code != 200 or response.headers.get("Content-Range"):
                    raise UnavailableContent("The requested content did not return a complete response")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if expected_types and content_type not in expected_types:
                    raise InvalidMedia("Unexpected transfer content type")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise InvalidMedia("Unexpected transfer content encoding")
                length = response.headers.get("Content-Length")
                try:
                    expected = int(length) if length is not None else None
                    if expected is not None and expected < 0:
                        raise ValueError
                except ValueError:
                    raise InvalidMedia("Invalid transfer size header") from None
                if expected is not None and expected > max_bytes:
                    raise InvalidMedia("Transfer exceeds the configured size limit")
                if on_headers is not None:
                    on_headers(expected)
                total = 0
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    self._check_cancel()
                    total += len(chunk)
                    if total > max_bytes:
                        raise InvalidMedia("Transfer exceeds the configured size limit")
                    self._pace_bytes(len(chunk))
                    sink.write(chunk)
                    if self.coordinator:
                        self.coordinator.record_bytes(len(chunk))
                if expected is not None and total != expected:
                    raise _RetryTransfer()
                self._check_cancel()
                return
        raise UnavailableContent("Too many transfer redirects")

    @contextmanager
    def task(self, priority: int | Callable[[], int] | None = None):
        """Group related requests under one lease; retries still yield the lane."""
        if self._lease is not None:
            raise RuntimeError("Network tasks cannot be nested")
        if self.coordinator is None:
            yield
            return
        with self.coordinator.slot(self.priority if priority is None else priority, self.cancel) as lease:
            self._lease = lease
            try:
                yield
            finally:
                self._lease = None

    @contextmanager
    def _attempt(self):
        if self._lease is not None or self.coordinator is None:
            yield
        else:
            with self.coordinator.slot(self.priority, self.cancel):
                yield

    def _complete(
        self,
        url: str,
        sink: BinaryIO,
        authenticated: bool,
        max_bytes: int,
        expected_types: tuple[str, ...] | None,
        on_headers: Callable[[int | None], None] | None = None,
        refresh_url: Callable[[], str] | None = None,
        redirect_validator: Callable[[str], str] | None = None,
    ):
        if not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("Transfer byte limit must be positive")
        refreshed = False
        for attempt in range(self.settings.retries + 1):
            sink.seek(0)
            sink.truncate()
            try:
                with self._attempt():
                    self._transfer(
                        url, sink, authenticated, max_bytes, expected_types, on_headers, redirect_validator
                    )
                return
            except ExpiredLocation:
                # Location renewal is part of this complete transfer operation:
                # it never resets the body/status retry budget. Provider.refresh
                # owns compatibility checks before returning another location.
                if refreshed or refresh_url is None or attempt == self.settings.retries:
                    raise
                refreshed = True
                url = validate_url(refresh_url())
            except (_RetryTransfer, httpx.TransportError) as exc:
                delay = exc.delay if isinstance(exc, _RetryTransfer) else 0
                if delay > 60:
                    raise PersistentNetworkFailure(
                        f"Server requested a retry in {math.ceil(delay)} seconds; try again later"
                    ) from None
                if attempt == self.settings.retries:
                    raise PersistentNetworkFailure(
                        "Transfer failed after the complete-operation retry budget"
                    ) from None
                wait_seconds = max(delay, min(2**attempt, 30))
                if self._lease is not None:
                    self._lease.wait(self._sleep, wait_seconds)
                else:
                    self._sleep(wait_seconds)
            except (httpx.HTTPError, ValueError):
                raise UnavailableContent("The transfer could not be completed") from None

    def bytes(
        self,
        url: str,
        authenticated: bool = True,
        max_bytes: int = 8 * 1024**2,
        expected_types: tuple[str, ...] | None = None,
        redirect_validator: Callable[[str], str] | None = None,
    ) -> bytes:
        with io.BytesIO() as sink:
            self._complete(
                url, sink, authenticated, max_bytes, expected_types, redirect_validator=redirect_validator
            )
            return sink.getvalue()

    def json(
        self,
        url: str,
        authenticated: bool = True,
        max_bytes: int = 8 * 1024**2,
        expected_types: tuple[str, ...] | None = ("application/json",),
    ) -> dict:
        body = self.bytes(url, authenticated, max_bytes, expected_types)
        try:
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError):
            raise ProviderSchemaChanged("The provider returned invalid JSON metadata") from None

    def download(
        self,
        url: str,
        destination: Path,
        authenticated: bool = True,
        expected_types: tuple[str, ...] = ("audio/mpeg",),
        max_bytes: int | None = None,
        on_headers: Callable[[int | None], None] | None = None,
        refresh_url: Callable[[], str] | None = None,
    ) -> Path:
        destination = Path(destination)
        scratch: Path | None = None
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".transfer-", suffix=".partial", dir=destination.parent)
            scratch = Path(name)
            with os.fdopen(fd, "w+b") as sink:
                self._complete(
                    url,
                    sink,
                    authenticated,
                    self.settings.max_asset_bytes if max_bytes is None else max_bytes,
                    expected_types,
                    on_headers,
                    refresh_url,
                )
                sink.flush()
                os.fsync(sink.fileno())
            replace_file(scratch, destination)
            return destination
        except OSError:
            raise StorageFailure("Cannot write the transfer candidate") from None
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)
