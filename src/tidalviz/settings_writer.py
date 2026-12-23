"""One worker thread that writes the newest settings snapshot, off the caller's thread.

At most one write is in flight; snapshots submitted meanwhile collapse to the newest, so a burst
costs at most one more write and writes can never land out of order. The thread blocks on a
condition while idle (no polling) and is a daemon, so a stuck disk cannot hang process exit;
`close` flushes with a bounded wait.
"""

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Write = Callable[[Path, Any], None]


class LatestWriter:
    def __init__(self, path: Path, write: Callable[[], Write]) -> None:
        self._path = path
        self._write = write  # looked up per write, so it is never a stale reference
        self._cond = threading.Condition()
        self._pending: Any = None
        self._has_pending = False
        self._closing = False
        self._busy = False
        self._thread: threading.Thread | None = None

    def submit(self, snapshot: Any) -> bool:
        """Queue the snapshot; False if the writer is closing (the caller writes itself)."""
        with self._cond:
            if self._closing:
                return False
            self._pending, self._has_pending = snapshot, True
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="tidalviz-settings-writer", daemon=True
                )
                self._thread.start()
            self._cond.notify_all()
            return True

    def flush(self, timeout: float) -> bool:
        """Wait until nothing is pending or in flight. False if `timeout` ran out first."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._has_pending and not self._busy, timeout)

    def close(self, timeout: float) -> bool:
        """Flush what is pending and stop the thread. False if it did not finish in `timeout`."""
        with self._cond:
            self._closing = True
            self._cond.notify()
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        if thread.is_alive():
            log.warning("settings write to %s still running after %.1f s", self._path, timeout)
            return False
        return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._has_pending and not self._closing:
                    self._cond.wait()
                if not self._has_pending:
                    return  # closing and nothing left to flush
                snapshot, self._pending, self._has_pending = self._pending, None, False
                self._busy = True
            try:
                self._write()(self._path, snapshot)
            except BaseException as exc:  # the next change retries; never kill the writer
                log.warning("could not save settings to %s: %r", self._path, exc)
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()
