"""Local file locking for concurrent-write integrity only.

SECURITY BOUNDARY: This lock exists solely to prevent torn writes across
concurrent local processes/worktrees. It is NOT an access control or
authorization boundary.
"""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

from dgs.paths import LockTimeoutError


class FileLock:
    """POSIX flock (exclusive or shared) with timeout and fault-injection support."""

    def __init__(
        self,
        path: Path,
        timeout: float = 2.0,
        poll_interval: float = 0.02,
        *,
        shared: bool = False,
    ):
        self.path = path
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.shared = shared
        self._fd: int | None = None

    def acquire(self) -> None:
        state_dir = self.path.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        if (state_dir / ".fault-lock-timeout").exists():
            raise LockTimeoutError("Fault-injected lock timeout on governance state.")

        mode = (fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
        deadline = time.monotonic() + self.timeout
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            try:
                fcntl.flock(fd, mode)
                self._fd = fd
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise LockTimeoutError(
                        f"Timed out after {self.timeout:.2f}s waiting for local state lock."
                    )
                time.sleep(self.poll_interval)

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
