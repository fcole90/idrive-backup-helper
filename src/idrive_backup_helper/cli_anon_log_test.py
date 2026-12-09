"""End-to-end leak test for --with-anon-log.

Drives a real download-folder run (browser faked) whose folders, files, URLs,
and errors carry made-up private names, then checks that none of them reach
the anonymized log or the terminal, while the raw logs in the secrets folder
keep them.
"""

import json
from pathlib import Path

import pytest

from idrive_backup_helper.browser.downloads import download_run
from idrive_backup_helper.browser.session import AuthenticationRequiredError
from idrive_backup_helper.browser.downloads.download_models import (
    DownloadedFile,
    RemoteEntries,
    RemoteFile,
    RemoteFolder,
)
from idrive_backup_helper.browser.downloads.download_run_test import (
    FakeBrowserEngine,
)
from idrive_backup_helper import cli
from idrive_backup_helper.cli import main
from idrive_backup_helper.filesystem.paths import default_anon_log_dir, runs_dir

ROOT_URL = "https://www.idrive.com/idrive/home/JANES-LAPTOP/D/Private%20Docs"
CHILD_URL = f"{ROOT_URL}/Family%20Holiday"
PRIVATE_STRINGS = (
    "JANES-LAPTOP",
    "Private Docs",
    "Private%20Docs",
    "Tax Return",
    "Medical Records",
    "Family Holiday",
    "Family%20Holiday",
    "beach-with-Jane",
    "Janes Backup",
)


def _file(name: str, row: int) -> RemoteFile:
    return RemoteFile(
        file_name=name, row_index=row, server_size_text=None, server_modified_text=None
    )


def _fake_entries(page: object, *, target_url: str, **_: object) -> RemoteEntries:
    if target_url.rstrip("/") == ROOT_URL:
        return RemoteEntries(
            files=[_file("Tax Return 2025.pdf", 1), _file("Medical Records.docx", 2)],
            folders=[RemoteFolder(folder_name="Family Holiday", href=CHILD_URL)],
        )
    return RemoteEntries(files=[_file("beach-with-Jane.jpg", 1)], folders=[])


def _fake_transfer(
    *, remote_file: RemoteFile, staging_dir: Path, destination_dir: Path, **_: object
) -> DownloadedFile:
    if remote_file.file_name == "Medical Records.docx":
        raise RuntimeError(
            "Timeout 30000ms exceeded.\nCall log:\n"
            f'  - waiting for locator("text=\\"{remote_file.file_name}\\"")\n'
            f"  - page at {ROOT_URL}\n"
            '  - server replied {"desc":"INVALID PATH"}'
        )
    destination_dir.mkdir(parents=True, exist_ok=True)
    final_path = destination_dir / remote_file.file_name
    final_path.write_text("x", encoding="utf-8")
    return DownloadedFile(
        file_name=remote_file.file_name,
        staged_path=staging_dir / remote_file.file_name,
        final_path=final_path,
    )


def _no_op(*_: object, **__: object) -> None:
    return None


@pytest.fixture
def fake_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.chdir(repo_root)
    monkeypatch.setattr(download_run, "BrowserEngine", FakeBrowserEngine)
    monkeypatch.setattr(download_run, "load_folder_entries_with_retry", _fake_entries)
    monkeypatch.setattr(download_run, "ensure_folder_loaded_for_download", _no_op)
    monkeypatch.setattr(download_run, "raise_if_signed_out", _no_op)
    monkeypatch.setattr(
        download_run, "transfer_remote_file_to_destination", _fake_transfer
    )
    return repo_root


def _run(repo_root: Path, *extra: str) -> int:
    destination = repo_root.parent / "Janes Backup"
    return main(
        [
            "download-folder",
            "--url",
            ROOT_URL,
            "--to",
            str(destination),
            "--browser-debug-url",
            "http://127.0.0.1:9222",
            "--no-resume-logs",
            *extra,
        ]
    )


def _assert_no_private(text: str) -> None:
    for private in PRIVATE_STRINGS:
        assert private.lower() not in text.lower(), private


def test_anon_log_and_terminal_hold_no_private_names(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = _run(fake_repo, "--with-anon-log")

    captured = capsys.readouterr()
    anon_logs = list(default_anon_log_dir(fake_repo).glob("*.anon.ndjson"))
    assert exit_code != 0  # one file failed
    assert len(anon_logs) == 1
    anon_text = anon_logs[0].read_text(encoding="utf-8")
    _assert_no_private(anon_text)
    _assert_no_private(captured.out + captured.err)

    events = [json.loads(line) for line in anon_text.splitlines()]
    names = {event["event"] for event in events}
    assert {"console", "run_started", "file_downloaded", "file_failed"} <= names
    failed = next(event for event in events if event["event"] == "file_failed")
    assert "INVALID PATH" in failed["reason"]
    assert "Timeout 30000ms exceeded." in failed["reason"]
    assert "Anonymized log: .agents" in captured.out

    raw_console = next(runs_dir(fake_repo).glob("download-folder-console-*.log"))
    assert "Medical Records" in raw_console.read_text(encoding="utf-8")


def test_without_the_flag_the_terminal_stays_raw(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(fake_repo)

    assert "Family Holiday" in capsys.readouterr().out
    assert not default_anon_log_dir(fake_repo).exists()


def test_custom_anon_dir_is_used(fake_repo: Path, tmp_path: Path) -> None:
    anon_dir = tmp_path / "monitor-logs"

    _run(fake_repo, f"--with-anon-log={anon_dir}")

    assert len(list(anon_dir.glob("*.anon.ndjson"))) == 1


def test_unexpected_errors_keep_their_traceback_out_of_the_terminal(
    fake_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def crash(*_: object, **__: object) -> RemoteEntries:
        raise ValueError(f"cannot parse listing at {ROOT_URL}")

    monkeypatch.setattr(download_run, "load_folder_entries_with_retry", crash)

    exit_code = _run(fake_repo, "--with-anon-log")

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Unexpected ValueError" in captured.err
    _assert_no_private(captured.out + captured.err)
    raw_console = next(runs_dir(fake_repo).glob("download-folder-console-*.log"))
    raw_text = raw_console.read_text(encoding="utf-8")
    assert "Traceback" in raw_text
    assert "JANES-LAPTOP" in raw_text


def _save_profile(repo_root: Path, *extra: str) -> None:
    destination = repo_root.parent / "Janes Backup"
    exit_code = main(
        [
            "config",
            "save",
            "family",
            "download-folder",
            "--url",
            ROOT_URL,
            "--to",
            str(destination),
            "--browser-debug-url",
            "http://127.0.0.1:9222",
            "--no-resume-logs",
            "--exclude",
            "Family Holiday/**",
            *extra,
        ]
    )
    assert exit_code == 0


def test_profile_run_logs_anonymized_by_default(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_profile(fake_repo)
    main(["config", "show", "family"])
    capsys.readouterr()

    main(["run", "--profile", "family"])

    captured = capsys.readouterr()
    _assert_no_private(captured.out + captured.err)
    anon_logs = list(default_anon_log_dir(fake_repo).glob("*.anon.ndjson"))
    assert len(anon_logs) == 1
    _assert_no_private(anon_logs[0].read_text(encoding="utf-8"))


def test_profile_save_and_show_print_no_private_values(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_profile(fake_repo)
    main(["config", "show", "family"])
    main(["config", "list"])

    output = capsys.readouterr().out
    _assert_no_private(output)
    assert "url: set" in output
    assert "family: download-folder" in output


def test_profile_raw_log_opts_out(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_profile(fake_repo)
    capsys.readouterr()

    main(["run", "--profile", "family", "--raw-log"])

    assert "Janes Backup" in capsys.readouterr().out
    assert not default_anon_log_dir(fake_repo).exists()


def test_profile_retry_uses_the_newest_manifest(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save_profile(fake_repo)
    main(["run", "--profile", "family"])
    retries: list[Path] = []

    def fake_retry(*, manifest_path: Path, **_: object) -> int:
        retries.append(manifest_path)
        return 0

    monkeypatch.setattr(cli, "_run_retry_manifest", fake_retry)

    assert main(["run", "--profile", "family", "--retry"]) == 0
    assert len(retries) == 1
    assert retries[0].parent == runs_dir(fake_repo)
    assert retries[0].name.startswith("download-folder-run-")


def test_profile_retry_without_a_manifest_fails_cleanly(
    fake_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_profile(fake_repo)

    assert main(["run", "--profile", "family", "--retry"]) == 2
    assert "No download manifest found for profile 'family'" in capsys.readouterr().err


def test_a_sign_out_stops_the_run_instead_of_failing_every_file(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def signed_out(_page: object) -> None:
        raise AuthenticationRequiredError("IDrive signed this browser out.")

    monkeypatch.setattr(download_run, "raise_if_signed_out", signed_out)

    assert _run(fake_repo, "--with-anon-log") == 2

    anon_log = next(default_anon_log_dir(fake_repo).glob("*.anon.ndjson"))
    events = [json.loads(line) for line in anon_log.read_text().splitlines()]
    kinds = [event.get("event") for event in events]
    assert "run_failed" in kinds
    # It stopped at the first failing file: the child folder never started.
    assert kinds.count("file_failed") == 0
    assert "signed this browser out" in capsys.readouterr().err


def test_a_folder_listed_again_under_itself_is_processed_once(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A wrong listing named the folder itself as one of its children. Before
    # the visited-URL guard, each level queued it again one level deeper.
    def looping_entries(page: object, *, target_url: str, **_: object) -> RemoteEntries:
        return RemoteEntries(
            files=[_file("beach-with-Jane.jpg", 1)],
            folders=[RemoteFolder(folder_name="Private Docs", href=ROOT_URL)],
        )

    monkeypatch.setattr(download_run, "load_folder_entries_with_retry", looping_entries)

    assert _run(fake_repo, "--with-anon-log") == 0

    anon_log = next(default_anon_log_dir(fake_repo).glob("*.anon.ndjson"))
    events = [json.loads(line) for line in anon_log.read_text().splitlines()]
    kinds = [event.get("event") for event in events]
    assert kinds.count("folder_started") == 1
    assert kinds.count("folder_skipped_visited") == 1
