"""Detection and scheduling of missed-report recovery for Shioaji 1.2/1.3."""

import threading
import time
from enum import Enum
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from loguru import logger

# Solace session event codes delivered through the Shioaji event callback.
SESSION_UP = 0
SESSION_DOWN = 1
SESSION_RECONNECTING = 12
SESSION_RECONNECTED = 13

FOLLOW_UP_SECONDS = 5.0
MIN_INTERVAL_SECONDS = 1.0
RETRY_SECONDS = (2.0, 5.0, 10.0, 30.0, 60.0)
MAX_RECHECKS = 3
MAX_TRACKED_GAP = 1000

Missing = Tuple[str, str, int]


class RecoveryResult(Enum):
    """Outcome of one recovery attempt."""

    DONE = "done"
    RECHECK = "recheck"  # The answer was usable but should be confirmed.
    RETRY = "retry"  # The query failed or could not be applied.


class ReportSequenceTracker:
    """Find skipped sequence numbers in ``v1:<kind>:<producer>:<round>:<seq>`` IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._highest: Dict[Tuple[str, str, str], int] = {}
        self._missing: Dict[str, Set[Missing]] = {}

    def observe(self, account_key: str, event_id: object) -> bool:
        """Record a report and return whether it reveals a new gap.

        Reports without a trackable ID (for example over VPN) are ignored. A new
        round starts its own baseline, so relay restarts are not gaps.
        """
        parts = event_id.split(":") if isinstance(event_id, str) else []
        if len(parts) != 5 or parts[0] != "v1" or not parts[4].isdigit():
            return False
        kind, round_id, sequence = parts[1], parts[3], int(parts[4])
        stream = (account_key, kind, round_id)
        with self._lock:
            highest = self._highest.get(stream)
            missing = self._missing.setdefault(account_key, set())
            if highest is None:
                self._highest[stream] = sequence
                return False
            if sequence <= highest:
                missing.discard((kind, round_id, sequence))
                return False
            self._highest[stream] = sequence
            first = max(highest + 1, sequence - MAX_TRACKED_GAP)
            missing.update((kind, round_id, item) for item in range(first, sequence))
            return sequence > highest + 1

    def missing(self, account_key: str) -> FrozenSet[Missing]:
        """Return reports that were skipped and have not arrived late."""
        with self._lock:
            return frozenset(self._missing.get(account_key, ()))

    def resolve(self, account_key: str, items: Iterable[Missing]) -> None:
        """Forget gaps covered by a completed query."""
        with self._lock:
            self._missing.get(account_key, set()).difference_update(items)


class _Request:
    def __init__(self, due: float) -> None:
        self.due = due
        self.forced = False
        self.follow_up = False
        self.attempts = 0
        self.rechecks = 0
        self.revision = 0


class RecoveryScheduler:
    """Run account recoveries on one daemon thread, never while disconnected.

    Shioaji 1.3 can freeze the whole interpreter when a request is sent while the
    session is reconnecting, so requests are only kept, not executed, until the
    session is back.
    """

    def __init__(
        self,
        accounts: Callable[[], List[str]],
        needed: Callable[[str], bool],
        recover: Callable[[str], RecoveryResult],
    ) -> None:
        self._accounts = accounts
        self._needed = needed
        self._recover = recover
        self._cond = threading.Condition()
        self._requests: Dict[str, _Request] = {}
        self._all_accounts = False
        self._connected = True
        self._abandoned = False
        self._closed = False
        self._thread: Optional[threading.Thread] = None

    @property
    def connected(self) -> bool:
        """Return whether requests may be sent."""
        with self._cond:
            return self._connected and not self._closed

    def on_session_event(self, event_code: int) -> None:
        """Track the connection. Only sets flags, so it is safe in a callback."""
        with self._cond:
            if event_code == SESSION_RECONNECTING:
                self._connected = False
            elif event_code == SESSION_DOWN:
                # Shioaji gave up. The caller must log in and sync again.
                self._connected = False
                self._abandoned = True
                self._all_accounts = False
                self._requests.clear()
            elif event_code == SESSION_UP:
                self._connected = True
                self._abandoned = False
            elif event_code == SESSION_RECONNECTED:
                self._connected = True
                self._abandoned = False
                self._all_accounts = True
                self._start()
            self._cond.notify_all()

    def on_session_alive(self) -> None:
        """Leave the abandoned state once a new session has proven itself."""
        with self._cond:
            if self._abandoned:
                self._connected = True
                self._abandoned = False
                self._cond.notify_all()

    def request(self, account_key: str, delay: float, forced: bool = False) -> None:
        """Ask for an account to be recovered after ``delay`` seconds.

        Unless forced, the recovery is skipped if it is no longer needed by then.
        """
        with self._cond:
            if self._closed or self._abandoned:
                return
            self._add(account_key, delay, forced)
            self._start()
            self._cond.notify_all()

    def close(self) -> None:
        """Stop the worker, waiting briefly for a running recovery.

        The wait is bounded because close() may run in the Shioaji callback thread
        that would deliver the response the worker is waiting for.
        """
        with self._cond:
            self._closed = True
            self._requests.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=MIN_INTERVAL_SECONDS)

    def _add(self, account_key: str, delay: float, forced: bool) -> _Request:
        due = time.monotonic() + delay
        request = self._requests.get(account_key)
        if request is None:
            request = self._requests[account_key] = _Request(due)
        elif request.attempts == 0:
            request.due = min(request.due, due)
        request.forced = request.forced or forced
        request.revision += 1
        return request

    def _start(self) -> None:
        if self._thread is None and not self._closed:
            self._thread = threading.Thread(
                target=self._run, name="trade-recovery", daemon=True
            )
            self._thread.start()

    def _next(self) -> Optional[Tuple[str, _Request, int]]:
        """Wait for a due request. Return None when closed."""
        with self._cond:
            while not self._closed:
                if self._connected and self._all_accounts:
                    account_keys = self._accounts()
                    self._all_accounts = False
                    for account_key in account_keys:
                        request = self._add(account_key, 0.0, True)
                        request.due = time.monotonic()
                        request.attempts = 0
                        request.follow_up = True
                timeout = None
                if self._connected and self._requests:
                    account_key, request = min(
                        self._requests.items(), key=lambda item: item[1].due
                    )
                    timeout = request.due - time.monotonic()
                    if timeout <= 0:
                        return account_key, request, request.revision
                self._cond.wait(timeout)
            return None

    def _run(self) -> None:
        while True:
            try:
                item = self._next()
            except Exception as e:
                logger.error(f"Failed to schedule Trade recovery: {e}")
                time.sleep(MIN_INTERVAL_SECONDS)
                continue
            if item is None:
                return
            account_key, request, revision = item
            try:
                if request.forced or self._needed(account_key):
                    result = self._recover(account_key)
                else:
                    result = RecoveryResult.DONE
            except Exception as e:
                logger.error(f"Unexpected error in Trade recovery: {e}")
                result = RecoveryResult.RETRY
            self._finish(account_key, request, revision, result)

    def _finish(
        self,
        account_key: str,
        request: _Request,
        revision: int,
        result: RecoveryResult,
    ) -> None:
        with self._cond:
            if self._requests.get(account_key) is not request:
                return  # Cleared by session down or close.
            now = time.monotonic()
            if result is RecoveryResult.RETRY:
                step = min(request.attempts, len(RETRY_SECONDS) - 1)
                request.due = now + RETRY_SECONDS[step]
                request.attempts += 1
                request.forced = True
                return
            request.attempts = 0
            if result is RecoveryResult.RECHECK and request.rechecks < MAX_RECHECKS:
                request.rechecks += 1
                request.follow_up = True
            if request.follow_up:
                request.follow_up = False
                request.forced = True
                request.due = now + FOLLOW_UP_SECONDS
            elif request.revision != revision:
                request.due = now + MIN_INTERVAL_SECONDS
            else:
                del self._requests[account_key]
