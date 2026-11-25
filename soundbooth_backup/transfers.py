"""One paced transfer lane shared by interactive, backup, and background work."""

from contextlib import contextmanager
from itertools import count
import threading
from collections.abc import Callable

from .errors import Cancelled


class TransferQueue:
    def __init__(self):
        self._condition = threading.Condition()
        self._tickets = count()
        self._waiting: dict[int, Callable[[], int]] = {}
        self._owner: int | None = None
        self.last_start: float | None = None
        self.last_interval = 0.0

    def wake(self):
        with self._condition:
            self._condition.notify_all()

    @contextmanager
    def slot(self, priority: int | Callable[[], int], cancel: threading.Event):
        thread = threading.get_ident()
        with self._condition:
            nested = self._owner == thread
            if not nested:
                ticket = next(self._tickets)
                self._waiting[ticket] = priority if callable(priority) else lambda: priority
                try:
                    while True:
                        if cancel.is_set():
                            raise Cancelled("Transfer cancelled")
                        first = min(self._waiting, key=lambda key: (self._waiting[key](), key))
                        if self._owner is None and first == ticket:
                            self._owner = thread
                            break
                        self._condition.wait(0.1)
                finally:
                    del self._waiting[ticket]
                    self._condition.notify_all()
        try:
            yield
        finally:
            if not nested:
                with self._condition:
                    self._owner = None
                    self._condition.notify_all()
