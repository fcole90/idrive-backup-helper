from pathlib import Path
from types import SimpleNamespace

import pytest

from idrive_backup_helper import cli
from idrive_backup_helper.cli import DEFAULT_TIMEOUT_MS, build_parser
from idrive_backup_helper.filesystem.paths import (
    browser_profile_dir,
    legacy_browser_profile_dir,
)


def test_build_parser_accepts_auth_command() -> None:
    parser = build_parser()
    args = parser.parse_args(["auth"])

    assert args.command == "auth"
    assert args.url == "https://www.idrive.com/idrive/login/loginForm"
    assert args.browser_debug_url == "http://127.0.0.1:9222"


def test_build_parser_accepts_auth_url_override() -> None:
    parser = build_parser()
    args = parser.parse_args(["auth", "--url", "https://example.com"])

    assert args.command == "auth"
    assert args.url == "https://example.com"


def test_build_parser_accepts_browse_command() -> None:
    parser = build_parser()
    args = parser.parse_args(["browse"])

    assert args.command == "browse"
    assert args.url == "https://www.idrive.com/idrive/home"
    assert args.browser_debug_url == "http://127.0.0.1:9222"


def test_build_parser_accepts_browse_url_override() -> None:
    parser = build_parser()
    args = parser.parse_args(["browse", "--url", "https://example.com/home"])

    assert args.command == "browse"
    assert args.url == "https://example.com/home"


def test_build_parser_accepts_download_folder_command() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "download-folder",
            "--url",
            "https://example.com/folder",
            "--to",
            "/tmp/output",
        ]
    )

    assert args.command == "download-folder"
    assert args.url == "https://example.com/folder"
    assert args.to == Path("/tmp/output")
    assert args.headed is False
    assert args.timeout_ms == DEFAULT_TIMEOUT_MS
    assert args.cooldown_ms == 1_500
    assert args.overwrite == "skip"
    assert args.no_folder_cache is False
    assert args.no_resume_logs is False
    assert args.exclude == []
    assert args.browser_debug_url is None


def test_build_parser_accepts_download_folder_resume_and_cache_overrides() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "download-folder",
            "--url",
            "https://example.com/folder",
            "--to",
            "/tmp/output",
            "--no-folder-cache",
            "--no-resume-logs",
        ]
    )

    assert args.command == "download-folder"
    assert args.no_folder_cache is True
    assert args.no_resume_logs is True


def test_build_parser_collects_repeated_download_folder_excludes() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "download-folder",
            "--url",
            "https://example.com/folder",
            "--to",
            "/tmp/output",
            "--exclude",
            "*crypt*",
            "--exclude",
            "Videos/**",
        ]
    )

    assert args.exclude == ["*crypt*", "Videos/**"]


def test_build_parser_rejects_unsupported_exclude_pattern(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "download-folder",
                "--url",
                "https://example.com/folder",
                "--to",
                "/tmp/output",
                "--exclude",
                "/Videos/*",
            ]
        )

    assert "starts with '/'" in capsys.readouterr().err


def test_build_parser_accepts_verify_manifest_command() -> None:
    parser = build_parser()
    args = parser.parse_args(["verify-manifest", "--manifest", "/tmp/run.json"])

    assert args.command == "verify-manifest"
    assert args.manifest == Path("/tmp/run.json")


def test_build_parser_accepts_retry_manifest_command() -> None:
    parser = build_parser()
    args = parser.parse_args(["retry-manifest", "--manifest", "/tmp/run.json"])

    assert args.command == "retry-manifest"
    assert args.manifest == Path("/tmp/run.json")
    assert args.headed is False
    assert args.timeout_ms == DEFAULT_TIMEOUT_MS
    assert args.cooldown_ms == 1_500
    assert args.overwrite == "replace"
    assert args.browser_debug_url is None


def test_migration_stops_while_an_old_chromium_runs_on_the_legacy_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A detached Chromium from before the secrets/ move keeps recreating the old
    # profile folder, so the CLI must name it instead of asking for a merge.
    legacy_profile = legacy_browser_profile_dir(tmp_path)
    legacy_profile.mkdir(parents=True)
    browser_profile_dir(tmp_path).mkdir(parents=True)
    seen: list[Path] = []

    def fake_processes(profile_dir: Path) -> list[SimpleNamespace]:
        seen.append(profile_dir)
        return [SimpleNamespace(pid=4242)]

    monkeypatch.setattr(cli, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "browser_processes_on_profile", fake_processes)

    with pytest.raises(RuntimeError, match=r"still running .*pid 4242"):
        cli._migrate_private_layout()  # pyright: ignore[reportPrivateUsage]

    assert seen == [legacy_profile]
    assert legacy_profile.exists()


def test_migration_moves_the_legacy_profile_when_no_old_chromium_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    legacy_browser_profile_dir(tmp_path).mkdir(parents=True)
    monkeypatch.setattr(cli, "find_repo_root", lambda: tmp_path)

    def no_processes(_profile_dir: Path) -> list[SimpleNamespace]:
        return []

    monkeypatch.setattr(cli, "browser_processes_on_profile", no_processes)

    cli._migrate_private_layout()  # pyright: ignore[reportPrivateUsage]

    assert browser_profile_dir(tmp_path).exists()
    assert not legacy_browser_profile_dir(tmp_path).exists()


def test_migrate_layout_merges_even_when_the_automatic_move_would_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old_profile = legacy_browser_profile_dir(tmp_path)
    old_profile.mkdir(parents=True)
    (old_profile / "Cookies").write_text("old", encoding="utf-8")
    browser_profile_dir(tmp_path).mkdir(parents=True)
    (browser_profile_dir(tmp_path) / "Cookies").write_text("new", encoding="utf-8")

    def no_processes(_profile_dir: Path) -> list[SimpleNamespace]:
        return []

    monkeypatch.setattr(cli, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "browser_processes_on_profile", no_processes)

    assert cli.main(["migrate-layout"]) == 2
    assert cli.main(["migrate-layout", "--keep-profile", "old"]) == 0

    assert (browser_profile_dir(tmp_path) / "Cookies").read_text() == "old"
    assert not old_profile.exists()


def test_stop_browser_stops_both_profiles_without_running_the_migration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The automatic migration refuses to run while an old Chromium is up, so
    # stop-browser must work before it.
    running = {legacy_browser_profile_dir(tmp_path): [SimpleNamespace(pid=7)]}
    stopped: list[Path] = []

    def fake_processes(profile_dir: Path) -> list[SimpleNamespace]:
        return running.get(profile_dir, [])

    def fake_terminate(profile_dir: Path) -> int:
        stopped.append(profile_dir)
        return len(running.pop(profile_dir, []))

    monkeypatch.setattr(cli, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "browser_processes_on_profile", fake_processes)
    monkeypatch.setattr(cli, "terminate_browser_processes_on_profile", fake_terminate)

    assert cli.main(["stop-browser", "--list"]) == 0
    assert stopped == []
    assert cli.main(["stop-browser"]) == 0
    assert set(stopped) == {
        legacy_browser_profile_dir(tmp_path),
        browser_profile_dir(tmp_path),
    }


def test_migrate_layout_refuses_a_running_browser_unless_told_to_stop_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old_profile = legacy_browser_profile_dir(tmp_path)
    old_profile.mkdir(parents=True)
    (old_profile / "Cookies").write_text("old", encoding="utf-8")
    running = {old_profile: [SimpleNamespace(pid=7)]}

    def fake_processes(profile_dir: Path) -> list[SimpleNamespace]:
        return running.get(profile_dir, [])

    def fake_terminate(profile_dir: Path) -> int:
        return len(running.pop(profile_dir, []))

    monkeypatch.setattr(cli, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "browser_processes_on_profile", fake_processes)
    monkeypatch.setattr(cli, "terminate_browser_processes_on_profile", fake_terminate)

    assert cli.main(["migrate-layout"]) == 2
    assert old_profile.exists()
    assert cli.main(["migrate-layout", "--stop-browser"]) == 0
    assert (browser_profile_dir(tmp_path) / "Cookies").read_text() == "old"
