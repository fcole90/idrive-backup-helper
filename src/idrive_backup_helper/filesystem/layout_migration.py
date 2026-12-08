"""Merge the old playground folders into the private secrets/ layout.

`paths.migrate_private_layout` moves an old folder only when its new place is
missing or holds no files. When both hold files, this module merges them:

- Plain files (run logs, manifests, caches) move one by one. A file that
  already exists with the same bytes is dropped; one with different bytes is
  kept next to it under a `.from-playground` name, so nothing is lost.
- A Chromium profile is a set of databases that only make sense together, so
  two profiles are never mixed. The caller picks one to keep; the other is set
  aside as a backup folder next to it, never deleted.
"""

import filecmp
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from idrive_backup_helper.filesystem.paths import (
    browser_profile_dir,
    is_empty_tree,
    legacy_browser_profile_dir,
    legacy_moves,
    remove_empty_tree,
)

ProfileChoice = Literal["old", "new"]
ActionKind = Literal["move", "drop-duplicate", "keep-both", "set-aside"]
CONFLICT_SUFFIX = ".from-playground"
REPLACED_SUFFIX = ".replaced"


class ProfileChoiceNeededError(RuntimeError):
    pass


@dataclass(frozen=True)
class MergeAction:
    kind: ActionKind
    source: Path
    target: Path | None


def merge_private_layout(
    repo_root: Path,
    *,
    keep_profile: ProfileChoice | None,
    dry_run: bool = False,
) -> list[MergeAction]:
    """Merge every old playground folder into its new place.

    Raises ProfileChoiceNeededError, before changing anything, when both the old
    and the new browser profile hold files and keep_profile is None.
    """
    old_profile = legacy_browser_profile_dir(repo_root)
    new_profile = browser_profile_dir(repo_root)
    if keep_profile is None and _has_files(old_profile) and _has_files(new_profile):
        raise ProfileChoiceNeededError(
            f"Both {old_profile.relative_to(repo_root)} and "
            f"{new_profile.relative_to(repo_root)} hold a browser profile. "
            "Choose which one to keep with --keep-profile old or --keep-profile new."
        )

    merger = _Merger(
        old_profile=old_profile,
        new_profile=new_profile,
        keep_profile=keep_profile,
        dry_run=dry_run,
    )
    for old, new in legacy_moves(repo_root):
        if not old.exists():
            continue
        if not new.exists() or is_empty_tree(new):
            if not dry_run:
                remove_empty_tree(new)
            merger.move(old, new)
            continue
        merger.merge_dir(old, new)
    return merger.actions


def _has_files(path: Path) -> bool:
    return path.exists() and not is_empty_tree(path)


def _free_name(target: Path, suffix: str) -> Path:
    candidate = target.with_name(target.name + suffix)
    index = 2
    while candidate.exists():
        candidate = target.with_name(f"{target.name}{suffix}-{index}")
        index += 1
    return candidate


@dataclass
class _Merger:
    old_profile: Path
    new_profile: Path
    keep_profile: ProfileChoice | None
    dry_run: bool

    def __post_init__(self) -> None:
        self.actions: list[MergeAction] = []

    def move(self, source: Path, target: Path, kind: ActionKind = "move") -> None:
        self.actions.append(MergeAction(kind, source, target))
        if not self.dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)

    def merge_dir(self, source: Path, target_dir: Path) -> None:
        for entry in sorted(source.iterdir()):
            target = target_dir / entry.name
            if entry == self.old_profile and target.exists():
                self._merge_profile(entry, target)
            elif not target.exists():
                self.move(entry, target)
            elif entry.is_dir() and target.is_dir():
                self.merge_dir(entry, target)
            elif (
                entry.is_file()
                and target.is_file()
                and filecmp.cmp(entry, target, shallow=False)
            ):
                self.actions.append(MergeAction("drop-duplicate", entry, target))
                if not self.dry_run:
                    entry.unlink()
            else:
                self.move(entry, _free_name(target, CONFLICT_SUFFIX), "keep-both")
        if not self.dry_run:
            remove_empty_tree(source)

    def _merge_profile(self, old: Path, new: Path) -> None:
        if not _has_files(old):
            self.actions.append(MergeAction("drop-duplicate", old, new))
            if not self.dry_run:
                remove_empty_tree(old)
            return
        if not _has_files(new):
            if not self.dry_run:
                remove_empty_tree(new)
            self.move(old, new)
            return
        if self.keep_profile == "new":
            self.move(old, _free_name(new, CONFLICT_SUFFIX), "set-aside")
        elif self.keep_profile == "old":
            self.move(new, _free_name(new, REPLACED_SUFFIX), "set-aside")
            self.move(old, new)
        else:  # Checked up front; kept so a profile is never mixed by accident.
            raise ProfileChoiceNeededError("Choose which browser profile to keep.")
