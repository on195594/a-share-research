"""Count active operations and bound concurrent writes and collections."""
from contextlib import contextmanager, nullcontext
import threading


class ControlError(RuntimeError):
    def __init__(self, code, message=None, status=503):
        super().__init__(message or code)
        self.code, self.status = code, status


class Gate:
    def __init__(self, limit=2):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError('limit must be a positive integer')
        self._slots = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._in_flight = 0

    @contextmanager
    def slot(self):
        """Reserve capacity for an already admitted write or collection."""
        if not self._slots.acquire(blocking=False):
            raise ControlError('busy')
        try:
            yield
        finally:
            self._slots.release()

    @contextmanager
    def acquire(self, *, limited=True):
        with self.slot() if limited else nullcontext():
            with self._lock:
                self._in_flight += 1
            try:
                yield
            finally:
                with self._lock:
                    self._in_flight -= 1

    def status(self):
        with self._lock:
            return {'in_flight': self._in_flight}
