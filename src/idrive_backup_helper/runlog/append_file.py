"""An append-only log file kept open for the whole run.

Opening and closing a file per line cost about 10 ms per line on Windows,
where an on-access scanner checks the file on every close. A log line goes
to up to three files, so queueing a folder with 3,000 subfolders spent
minutes on opens and closes. Each line is still flushed, so a reader that
follows the file sees it at once.
"""

import atexit
from pathlib import Path
from typing import TextIO


class AppendFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: TextIO | None = None
        atexit.register(self.close)

    def write_line(self, text: str) -> None:
        """Append one line. Raises OSError like a plain open-and-write would."""
        if self._handle is None:
            self._handle = self.path.open("a", encoding="utf-8")
        try:
            self._handle.write(text + "\n")
            self._handle.flush()
        except OSError:
            self.close()
            raise

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
