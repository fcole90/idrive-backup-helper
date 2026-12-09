"""Describe a failed file download well enough to tell its causes apart.

The failure reason alone does not separate a destination that refused the
write from a download Chromium canceled or one that never started, and those
need different fixes. These fields go next to the reason in `file_failed`.
"""

import shutil
from pathlib import Path
from typing import Literal

FailureKind = Literal[
    "destination-write",
    "download-canceled",
    "download-failed",
    "start-timeout",
    "trigger",
    "other",
]

# Prefixes of the messages download_page raises; this tool writes them itself.
_TRIGGER_PREFIXES = (
    "File row not found",
    "File menu not found",
    "Download action unavailable",
    "Download trigger failed",
)


def failure_kind(error: BaseException) -> FailureKind:
    if isinstance(error, OSError):
        return "destination-write"
    text = str(error)
    if text.startswith("Timed out waiting for browser download to start"):
        return "start-timeout"
    if text.startswith("Download canceled by browser/session"):
        return "download-canceled"
    if text.startswith("Download failed:"):
        # Chromium's own failure string closes the message, e.g. "(canceled)".
        return "download-canceled" if text.endswith("(canceled)") else "download-failed"
    if text.startswith(_TRIGGER_PREFIXES):
        return "trigger"
    return "other"


def free_bytes(path: Path) -> int | None:
    """Free space on the volume holding path, or None when it cannot be read."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def failure_fields(
    error: BaseException, *, expected_size: str | None, destination_dir: Path
) -> dict[str, object]:
    """Extra `file_failed` fields: kind, IDrive's listed size, and free space."""
    return {
        "failureKind": failure_kind(error),
        "expectedSize": expected_size,
        "destinationFreeBytes": free_bytes(destination_dir),
    }
