from pathlib import Path

import pytest

from idrive_backup_helper.filesystem.layout_migration import (
    ProfileChoiceNeededError,
    merge_private_layout,
)
from idrive_backup_helper.filesystem.paths import (
    browser_profile_dir,
    legacy_browser_profile_dir,
    playground_dir,
    runs_dir,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _old_runs(repo_root: Path) -> Path:
    return playground_dir(repo_root) / "downloads"


def test_merge_moves_old_folders_when_the_new_ones_hold_no_files(
    tmp_path: Path,
) -> None:
    _write(legacy_browser_profile_dir(tmp_path) / "Cookies", "old")
    _write(_old_runs(tmp_path) / "run-1.ndjson", "{}")
    (browser_profile_dir(tmp_path) / "Default").mkdir(parents=True)
    runs_dir(tmp_path).mkdir(parents=True)

    actions = merge_private_layout(tmp_path, keep_profile=None)

    assert [a.kind for a in actions] == ["move", "move"]
    assert (browser_profile_dir(tmp_path) / "Cookies").read_text() == "old"
    assert (runs_dir(tmp_path) / "run-1.ndjson").exists()
    assert not (playground_dir(tmp_path) / "browser-state").exists()
    assert not _old_runs(tmp_path).exists()


def test_merge_combines_run_files_without_losing_any(tmp_path: Path) -> None:
    _write(_old_runs(tmp_path) / "only-old.ndjson", "a")
    _write(_old_runs(tmp_path) / "same.ndjson", "same")
    _write(_old_runs(tmp_path) / "sub" / "differs.json", "old")
    _write(runs_dir(tmp_path) / "same.ndjson", "same")
    _write(runs_dir(tmp_path) / "sub" / "differs.json", "new")

    merge_private_layout(tmp_path, keep_profile=None)

    runs = runs_dir(tmp_path)
    assert (runs / "only-old.ndjson").read_text() == "a"
    assert (runs / "same.ndjson").read_text() == "same"
    assert (runs / "sub" / "differs.json").read_text() == "new"
    assert (runs / "sub" / "differs.json.from-playground").read_text() == "old"
    assert not _old_runs(tmp_path).exists()


def test_merge_asks_which_profile_to_keep_before_changing_anything(
    tmp_path: Path,
) -> None:
    _write(legacy_browser_profile_dir(tmp_path) / "Cookies", "old")
    _write(browser_profile_dir(tmp_path) / "Cookies", "new")
    _write(_old_runs(tmp_path) / "run-1.ndjson", "{}")

    with pytest.raises(ProfileChoiceNeededError, match="--keep-profile"):
        merge_private_layout(tmp_path, keep_profile=None)

    assert (_old_runs(tmp_path) / "run-1.ndjson").exists()
    assert not runs_dir(tmp_path).exists()


def test_merge_keeps_the_old_profile_and_sets_the_new_one_aside(
    tmp_path: Path,
) -> None:
    _write(legacy_browser_profile_dir(tmp_path) / "Cookies", "old")
    _write(browser_profile_dir(tmp_path) / "Cookies", "new")

    merge_private_layout(tmp_path, keep_profile="old")

    profile = browser_profile_dir(tmp_path)
    assert (profile / "Cookies").read_text() == "old"
    replaced = profile.with_name(profile.name + ".replaced")
    assert (replaced / "Cookies").read_text() == "new"
    assert not (playground_dir(tmp_path) / "browser-state").exists()


def test_merge_keeps_the_new_profile_and_sets_the_old_one_aside(
    tmp_path: Path,
) -> None:
    _write(legacy_browser_profile_dir(tmp_path) / "Cookies", "old")
    _write(browser_profile_dir(tmp_path) / "Cookies", "new")

    merge_private_layout(tmp_path, keep_profile="new")

    profile = browser_profile_dir(tmp_path)
    assert (profile / "Cookies").read_text() == "new"
    aside = profile.with_name(profile.name + ".from-playground")
    assert (aside / "Cookies").read_text() == "old"


def test_merge_dry_run_changes_nothing(tmp_path: Path) -> None:
    _write(legacy_browser_profile_dir(tmp_path) / "Cookies", "old")
    _write(browser_profile_dir(tmp_path) / "Cookies", "new")
    _write(_old_runs(tmp_path) / "run-1.ndjson", "{}")

    actions = merge_private_layout(tmp_path, keep_profile="old", dry_run=True)

    assert {a.kind for a in actions} == {"move", "set-aside"}
    assert (legacy_browser_profile_dir(tmp_path) / "Cookies").read_text() == "old"
    assert (browser_profile_dir(tmp_path) / "Cookies").read_text() == "new"
    assert (_old_runs(tmp_path) / "run-1.ndjson").exists()
