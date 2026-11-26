"""One paced transfer lane shared by interactive, backup, and background work."""

from contextlib import contextmanager
from itertools import count
import threading
from collections.abc import Callable
from collections import deque
import time

from .errors import Cancelled


class TransferLease:
    """One explicit owner, retained across a logical task and yielded for retries."""

    def __init__(self, queue: "TransferQueue", priority: int | Callable[[], int], cancel: threading.Event):
        self.queue, self.priority, self.cancel = queue, priority, cancel
        self.owned = False

    def acquire(self):
        if self.owned:
            raise RuntimeError("Transfer lease is already owned")
        self.queue._acquire(self)
        self.owned = True

    def release(self):
        if self.owned:
            self.queue._release(self)
            self.owned = False

    def wait(self, sleep: Callable[[float], None], seconds: float):
        self.release()
        try:
            sleep(seconds)
        finally:
            self.acquire()


class TransferQueue:
    def __init__(self):
        self._condition = threading.Condition()
        self._tickets = count()
        self._waiting: dict[int, Callable[[], int]] = {}
        self._owner: TransferLease | None = None
        self.last_start: float | None = None
        self.last_interval = 0.0
        self._retry_at: dict[str, float] = {}
        self._bytes: deque[tuple[float, int]] = deque()

    def defer_host(self, host: str, deadline: float):
        with self._condition:
            self._retry_at[host] = max(deadline, self._retry_at.get(host, 0))

    def retry_at(self, host: str) -> float:
        with self._condition:
            return self._retry_at.get(host, 0)

    def record_bytes(self, size: int):
        now = time.monotonic()
        with self._condition:
            self._bytes.append((now, size))
            while self._bytes and self._bytes[0][0] < now - 3:
                self._bytes.popleft()

    def download_rate(self) -> float:
        now = time.monotonic()
        with self._condition:
            if self._owner is None or not self._bytes or now - self._bytes[-1][0] > 1.5:
                return 0.0
            recent = [(stamp, size) for stamp, size in self._bytes if stamp >= now - 3]
            return sum(size for _, size in recent) / max(1.0, now - recent[0][0]) if recent else 0.0

    def wake(self):
        with self._condition:
            self._condition.notify_all()

    def _acquire(self, lease: TransferLease):
        with self._condition:
            ticket = next(self._tickets)
            priority = lease.priority
            self._waiting[ticket] = priority if callable(priority) else lambda: priority
            try:
                while True:
                    if lease.cancel.is_set():
                        raise Cancelled("Transfer cancelled")
                    first = min(self._waiting, key=lambda key: (self._waiting[key](), key))
                    if self._owner is None and first == ticket:
                        self._owner = lease
                        return
                    self._condition.wait(0.1)
            finally:
                del self._waiting[ticket]
                self._condition.notify_all()

    def _release(self, lease: TransferLease):
        with self._condition:
            if self._owner is not lease:
                raise RuntimeError("Only the transfer lease owner can release the lane")
            self._owner = None
            self._condition.notify_all()

    @contextmanager
    def slot(self, priority: int | Callable[[], int], cancel: threading.Event):
        lease = TransferLease(self, priority, cancel)
        lease.acquire()
        try:
            yield lease
        finally:
            lease.release()
