"""Defer termination while unwinding the relay fixture."""

from __future__ import annotations

import signal
from contextlib import ExitStack, contextmanager


@contextmanager
def _fixture_signals():
    """Unwind the live stack on termination even when unittest imported it."""
    tearing_down = False
    interrupted = False
    pending = None

    def defer():
        nonlocal tearing_down
        tearing_down = True

    def interrupt(signum, frame):
        nonlocal interrupted, pending
        if interrupted:
            return
        interrupted = True
        if not tearing_down:
            raise KeyboardInterrupt(signal.Signals(signum).name)
        pending = signal.Signals(signum).name

    def propagate():
        if pending is not None:
            raise KeyboardInterrupt(pending)

    with ExitStack() as restore:
        restore.callback(propagate)  # LIFO: restore both handlers before raising.
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, interrupt)
            restore.callback(signal.signal, sig, previous)
        yield defer
