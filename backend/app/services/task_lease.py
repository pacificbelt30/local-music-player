"""Renewable Redis leases shared by API, scheduler and worker processes."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Event, Thread

from redis.exceptions import LockError, RedisError

from app.config import settings

_current = ContextVar("task_lease", default=())


class LeaseLost(RuntimeError):
    pass


def check_lease():
    for lost, lock in _current.get():
        if lost.is_set() or not lock.owned():
            raise LeaseLost("Task lease expired; refusing to publish stale results")


@contextmanager
def renewed(lock, ttl):
    """Renew and finally release an acquired lock without hiding outer leases."""
    stopped, lost = Event(), Event()

    def renew():
        while not stopped.wait(ttl / 3):
            try:
                lock.extend(ttl, replace_ttl=True)
            except (RedisError, LockError):
                lost.set()
                return

    thread = Thread(target=renew, daemon=True)
    previous = _current.get()
    token = _current.set((*previous, (lost, lock)))
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=2)
        _current.reset(token)
        try:
            lock.release()
        except (RedisError, LockError):
            pass  # A dead worker's lease expires; never release another owner's lease.


def exclusive_task(client, namespace, on_busy=None):
    def decorate(fn):
        @wraps(fn)
        def run(self, record_id, *args, **kwargs):
            ttl = settings.sync_lock_timeout_seconds
            lock = client().lock(
                f"lmp:{namespace}:{record_id}", timeout=ttl, thread_local=False
            )
            try:
                if not lock.acquire(blocking=False):
                    if on_busy is not None:
                        return on_busy(self, record_id, *args, **kwargs)
                    return  # Another worker owns this exact operation.
            except RedisError as exc:
                raise self.retry(exc=exc, countdown=10)
            with renewed(lock, ttl):
                return fn(self, record_id, *args, **kwargs)

        return run

    return decorate
