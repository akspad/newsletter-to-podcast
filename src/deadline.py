"""A run-wide generation deadline, excluding the output finalization phase."""
from contextlib import contextmanager
from contextvars import ContextVar
import math
import os
import signal
import threading
import time


class Expired(BaseException):
    """Escape provider retry handlers; caught only at generation safe points."""


_end = ContextVar("generation_deadline", default=None)


@contextmanager
def run_limit():
    """Translate the workflow's absolute cutoff once into a monotonic deadline."""
    raw = os.environ.get("PODCAST_DEADLINE_EPOCH")
    end = None
    if raw is not None:
        try:
            epoch = float(raw)
        except ValueError:
            raise ValueError("Invalid generation deadline") from None
        if not math.isfinite(epoch) or epoch <= 0:
            raise ValueError("Invalid generation deadline")
        end = time.monotonic() + max(0.0, epoch - time.time())
    token = _end.set(end)
    try:
        yield
    finally:
        _end.reset(token)


def remaining():
    end = _end.get()
    return None if end is None else max(0.0, end - time.monotonic())


def check():
    if remaining() == 0:
        raise Expired()


def _interrupt(_signum, _frame):
    raise Expired()


@contextmanager
def guard():
    """Interrupt a bounded unit on the POSIX workflow runner.

    Never arm a timer while committing output or saving state; those operations
    have a separate reserved portion of the workflow's wall-clock allowance.
    An ordinary local run has no timer unless a deadline is supplied explicitly.
    """
    seconds = remaining()
    if seconds is None:
        yield
        return
    check()
    if (not hasattr(signal, "setitimer") or not hasattr(signal, "SIGALRM")
            or threading.current_thread() is not threading.main_thread()):
        raise RuntimeError("A generation deadline requires a POSIX main thread")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise RuntimeError("A generation deadline cannot replace an active timer")
    old = signal.signal(signal.SIGALRM, _interrupt)
    try:
        # A zero timer means disabled, not expired.
        seconds = remaining()
        if not seconds:
            raise Expired()
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
