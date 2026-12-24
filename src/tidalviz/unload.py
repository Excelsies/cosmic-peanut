"""End the web process of a window that stays hidden, and load the page again when it is shown.

The setting `unloadHiddenSeconds`, where the host can end its web process (Linux). macOS needs a
private call for that, so there the shell unloads its plugins instead (web/shell/app.js).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from tidalviz.memory import release_free_memory

log = logging.getLogger(__name__)

SECOND_S = 1.0  # one second of the setting (tests scale it down)
# The web process goes away, and the host drops its side of it, in the moments after it is ended.
RELEASE_AFTER_S = 2.0
# Waits (seconds) before the last look is tried again after it could not confirm "hidden".
RETRY_AFTER_S = (5, 15, 45)


class WebProcess(Protocol):
    """The window's web process. Both calls only queue the work, in the order they are made."""

    def end_web_process(self) -> None: ...
    def reload_page(self) -> None: ...


class HiddenUnload:
    """The countdown, and whether the page is gone. Lives on the asyncio loop.

    Whoever changes what `seconds` or `blocked` answer calls `refresh`.
    """

    def __init__(
        self,
        process: WebProcess,
        *,
        seconds: Callable[[], int],
        blocked: Callable[[], bool],
        confirm_hidden: Callable[[], Awaitable[bool]],
        before_end: Callable[[], None],
    ) -> None:
        self._process = process
        self._seconds = seconds
        self._blocked = blocked
        self._confirm_hidden = confirm_hidden
        self._before_end = before_end
        self._hidden_since: float | None = None  # loop time
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task[None] | None = None  # the last looks; `refresh` cancels
        self._release: asyncio.TimerHandle | None = None  # the trim that follows an end
        self._ended = False
        self._closed = False

    def set_hidden(self, hidden: bool) -> None:
        if self._closed:
            return
        if not hidden:
            self._hidden_since = None
            self._cancel_release()  # on screen again: no pause now
        elif self._hidden_since is None:
            self._hidden_since = asyncio.get_running_loop().time()
        self.refresh()
        if not hidden and self._ended:
            self._ended = False
            log.info("window shown: reloading the page")
            self._process.reload_page()

    def refresh(self) -> None:
        """Start over from the current state: one timer, counting from when the window hid."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        since, seconds = self._hidden_since, self._seconds()
        if self._closed or self._ended or since is None or seconds <= 0 or self._blocked():
            return
        loop = asyncio.get_running_loop()
        self._timer = loop.call_at(since + seconds * SECOND_S, self._due)

    def close(self) -> None:
        """The window is closing or the app quitting: nothing is ended or reloaded from now on."""
        self._closed = True
        self.refresh()
        self._cancel_release()

    def _cancel_release(self) -> None:
        if self._release is not None:
            self._release.cancel()
            self._release = None

    def _due(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._end())

    async def _end(self) -> None:
        for wait in (*RETRY_AFTER_S, None):
            if await self._confirm_hidden():
                break
            if wait is None:
                log.info("could not confirm the window is hidden; keeping the web process")
                return
            await asyncio.sleep(wait * SECOND_S)
        self._ended = True
        log.info("window hidden for %d s: ending the web process", self._seconds())
        self._before_end()
        self._process.end_web_process()
        loop = asyncio.get_running_loop()
        self._release = loop.call_later(RELEASE_AFTER_S, release_free_memory)
