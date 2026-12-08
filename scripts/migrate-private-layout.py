"""Merge the old .agents/local/playground private folders into secrets/idrive/.

Use this when the CLI stops with "Both ... hold files". Preview first:

    uv run python scripts/migrate-private-layout.py --dry-run

Run files are merged one by one; a file that differs from the one already in
the new place is kept beside it as `<name>.from-playground`. Two browser
profiles cannot be mixed, so when both exist pick one with --keep-profile:

- old: keep the playground profile (the one a pre-upgrade Chromium kept using,
  so usually the most recent sign-in). The new one is set aside as
  `idrive-chromium.replaced`.
- new: keep the secrets/ profile. The old one is set aside as
  `idrive-chromium.from-playground`.

Nothing is deleted except exact duplicates and empty folders. Close every
Chromium the tool started before running this.
"""

import argparse
import sys
from typing import cast

from idrive_backup_helper.browser.engine import browser_processes_on_profile
from idrive_backup_helper.filesystem.layout_migration import (
    ProfileChoice,
    ProfileChoiceNeededError,
    merge_private_layout,
)
from idrive_backup_helper.filesystem.paths import (
    browser_profile_dir,
    find_repo_root,
    legacy_browser_profile_dir,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--keep-profile",
        choices=("old", "new"),
        help="Which browser profile to keep when both exist.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the plan; change nothing."
    )
    args = parser.parse_args()
    keep_profile = cast(ProfileChoice | None, args.keep_profile)
    dry_run = cast(bool, args.dry_run)

    repo_root = find_repo_root()
    profiles = (legacy_browser_profile_dir(repo_root), browser_profile_dir(repo_root))
    pids = sorted({p.pid for d in profiles for p in browser_processes_on_profile(d)})
    if pids and not dry_run:
        print(
            "A Chromium is still running on a browser profile "
            f"(pid {', '.join(map(str, pids))}). Close it, then run again.",
            file=sys.stderr,
        )
        return 2

    try:
        actions = merge_private_layout(
            repo_root, keep_profile=keep_profile, dry_run=dry_run
        )
    except ProfileChoiceNeededError as error:
        print(error, file=sys.stderr)
        return 2

    if not actions:
        print("Nothing to migrate: no old playground folders remain.")
        return 0
    for action in actions:
        source = action.source.relative_to(repo_root)
        target = action.target.relative_to(repo_root) if action.target else "-"
        print(f"{action.kind:<15} {source} -> {target}")
    if dry_run:
        print("Dry run: nothing changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
