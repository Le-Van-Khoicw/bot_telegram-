"""Per-order locks shared by the webhook loop and the polling thread.

These locks protect a single process. Run one application process per store.
"""
import asyncio
import re
import threading
from contextlib import asynccontextmanager, contextmanager
from functools import wraps

_guard = threading.Lock()
_entries = {}


@contextmanager
def _entry(order_id):
    key = re.sub(r"[^A-Z0-9]", "", str(order_id).upper())
    with _guard:
        entry = _entries.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        yield entry[0]
    finally:
        with _guard:
            entry[1] -= 1
            if entry[1] == 0:
                _entries.pop(key, None)


@asynccontextmanager
async def order_lock(order_id):
    with _entry(order_id) as lock:
        while not lock.acquire(blocking=False):
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            lock.release()


def skip_busy_order(fn):
    """Expiry must not wait holding a storage lock needed by delivery."""
    @wraps(fn)
    def wrapped(order_id, *args, **kwargs):
        with _entry(order_id) as lock:
            if not lock.acquire(blocking=False):
                return 0
            try:
                return fn(order_id, *args, **kwargs)
            finally:
                lock.release()
    return wrapped
