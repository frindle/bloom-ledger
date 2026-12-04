"""Test support: a DB_LOCK stand-in that knows whether it is held, so a test can fail a build that runs under it."""
import threading


class ProbeLock:
    def __init__(self):
        self._l = threading.Lock()
        self.owner = None

    @property
    def held(self):
        return self.owner is not None

    def acquire(self, *a, **k):
        ok = self._l.acquire(*a, **k)
        if ok:
            self.owner = threading.get_ident()
        return ok

    def release(self):
        self.owner = None
        self._l.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *a):
        self.release()

    def guard(self, fn):
        """fn wrapped so it raises when called while this lock is held (by any thread)."""
        def wrapped(*a, **k):
            assert not self.held, "built while DB_LOCK was held"
            return fn(*a, **k)
        return wrapped
