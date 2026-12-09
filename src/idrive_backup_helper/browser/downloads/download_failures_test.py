from pathlib import Path

from idrive_backup_helper.browser.downloads.download_failures import (
    failure_fields,
    failure_kind,
    free_bytes,
)


def test_failure_kind_separates_the_causes() -> None:
    assert failure_kind(OSError(122, "Disk quota exceeded")) == "destination-write"
    assert (
        failure_kind(RuntimeError("Timed out waiting for browser download to start"))
        == "start-timeout"
    )
    assert (
        failure_kind(RuntimeError("Download failed: x (canceled)"))
        == "download-canceled"
    )
    assert (
        failure_kind(RuntimeError("Download failed: x (network)")) == "download-failed"
    )
    assert (
        failure_kind(RuntimeError("Download canceled by browser/session"))
        == "download-canceled"
    )
    assert failure_kind(RuntimeError("File row not found: x")) == "trigger"
    assert failure_kind(RuntimeError("something new")) == "other"


def test_free_bytes_reads_the_volume_and_tolerates_missing_paths(
    tmp_path: Path,
) -> None:
    assert (free_bytes(tmp_path) or 0) > 0
    assert free_bytes(tmp_path / "missing") is None


def test_failure_fields_carry_size_and_space(tmp_path: Path) -> None:
    fields = failure_fields(
        OSError("x"), expected_size="1.2 GB", destination_dir=tmp_path
    )
    assert fields["failureKind"] == "destination-write"
    assert fields["expectedSize"] == "1.2 GB"
    assert isinstance(fields["destinationFreeBytes"], int)
