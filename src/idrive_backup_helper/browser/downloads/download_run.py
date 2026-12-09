from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
import time
from typing import cast

from playwright.sync_api import Page

from idrive_backup_helper.browser.downloads.download_cache import (
    load_resume_success_relative_paths,
)
from idrive_backup_helper.browser.downloads.download_diagnostics import (
    BrowserCrashContext,
    browser_cmdline_markers,
    capture_resource_snapshot,
    render_crash_report,
)
from idrive_backup_helper.browser.downloads.download_filters import (
    matching_exclude_pattern,
)
from idrive_backup_helper.browser.downloads.download_manifest import (
    StreamingManifestWriter,
    build_manifest_path,
    ensure_destination_dir,
    relative_path_from_destination,
)
from idrive_backup_helper.browser.downloads.download_models import (
    DownloadFolderReport,
    FailedFile,
    FolderTask,
    ManifestFileRecord,
    OverwriteMode,
    RemoteFile,
    SkippedFile,
)
from idrive_backup_helper.browser.downloads.download_page import (
    BrowserClosedError,
    BrowserHungError,
    FolderUnavailableError,
    ensure_folder_loaded_for_download,
    load_folder_entries_with_retry,
)
from idrive_backup_helper.browser.downloads.download_progress import (
    ProgressEventLogger,
    build_progress_log_path,
)
from idrive_backup_helper.browser.downloads.download_transfer import (
    transfer_remote_file_to_destination,
)
from idrive_backup_helper.browser.engine import BrowserConfig, BrowserEngine
from idrive_backup_helper.filesystem.listing import existing_entry_names
from idrive_backup_helper.filesystem.moves import (
    clear_driver_temp_dir,
    clear_staging_dir,
)
from idrive_backup_helper.filesystem.paths import (
    driver_temp_dir_for_profile,
    staging_dir_for_destination,
)
from idrive_backup_helper.browser.downloads.folder_urls import (
    expected_name_from_url,
    normalized_folder_url,
)
from idrive_backup_helper.browser.downloads.download_failures import failure_fields
from idrive_backup_helper.browser.session import raise_if_signed_out
from idrive_backup_helper.runlog.console import log


def _precheck_overwrite_conflicts(
    remote_files: list[RemoteFile],
    existing_names: set[str],
    overwrite: OverwriteMode,
) -> None:
    if overwrite != "fail":
        return

    conflicting_files = [
        remote_file.file_name
        for remote_file in remote_files
        if remote_file.file_name in existing_names
    ]
    if conflicting_files:
        joined_names = ", ".join(conflicting_files)
        raise RuntimeError(f"Destination already contains files: {joined_names}")


# A tab death under memory pressure (renderer OOM/hang kill, Memory Saver
# discard) is recoverable while the browser itself stays alive: reopen a page and
# retry the folder. The cap keeps a folder that reliably kills its renderer from
# looping the run forever; every death still writes a crash-diagnostics report.
TAB_DEATH_RECOVERY_LIMIT = 10
# Reopening a tab fixes a dead renderer but not a browser that is itself sick. If
# this many recoveries in a row buy no progress — not one folder completes between
# them — stop reopening tabs and relaunch the browser process from scratch.
RESTART_AFTER_RECOVERIES_WITHOUT_PROGRESS = 2
# Resource samples are throttled so cache-driven resume runs (many folders per
# second) do not pay a process scan per folder.
RESOURCE_SAMPLE_MIN_INTERVAL_SECONDS = 30.0


def _capture_browser_crash_diagnostics(
    *,
    engine: BrowserEngine,
    downloads_dir: Path,
    run_started_monotonic: float,
    folders_processed: int,
    current_folder: FolderTask,
    manifest_writer: StreamingManifestWriter,
    progress_logger: ProgressEventLogger,
    error: BrowserClosedError | BrowserHungError,
    cmdline_markers: Sequence[str],
    death_number: int,
) -> None:
    # Fully best-effort: diagnostics must never mask or replace the tab-death
    # handling they describe, so any failure here is logged and swallowed.
    try:
        counts = manifest_writer.counts
        context = BrowserCrashContext(
            error=str(error),
            elapsed_seconds=time.monotonic() - run_started_monotonic,
            folders_processed=folders_processed,
            current_folder_url=current_folder.url,
            current_folder_destination=str(current_folder.destination),
            discovered=counts.discovered,
            downloaded=counts.downloaded,
            skipped=counts.skipped,
            failed=counts.failed,
        )
        health = engine.describe_browser_health()
        resources = capture_resource_snapshot(cmdline_markers)
        captured_at = datetime.now()
        report_text = render_crash_report(
            context=context,
            health=health,
            resources=resources,
            captured_at=captured_at,
        )
        # Named by death time plus death number: several deaths in one run (each
        # possibly recovered) each keep their own report, even within one second.
        timestamp = captured_at.strftime("%Y-%m-%dT%H-%M-%S")
        report_path = (
            downloads_dir / f"download-folder-crash-{timestamp}-{death_number}.md"
        )
        report_path.write_text(report_text, encoding="utf-8")
        log(
            "download-folder",
            "Browser tab died mid-run; wrote crash diagnostics: {report_path}",
            report_path=report_path,
        )
        progress_logger.log(
            "browser_crash_diagnostics",
            reportPath=str(report_path),
            browserMode=health.mode,
            cdpReachable=health.cdp_reachable,
            detachedExitCode=health.detached_exit_code,
            elapsedSeconds=round(context.elapsed_seconds, 1),
            foldersProcessed=folders_processed,
            processRssMb=(round(resources.process_rss_mb, 1) if resources else None),
            browserRssMb=(
                round(resources.browser_rss_mb, 1)
                if resources and resources.browser_rss_mb is not None
                else None
            ),
            systemAvailableMb=(
                round(resources.system_available_mb, 1) if resources else None
            ),
        )
    except Exception as diagnostics_error:
        log(
            "download-folder",
            "Failed to capture browser-crash diagnostics: {diagnostics_error}",
            diagnostics_error=diagnostics_error,
        )


def _recover_page(
    engine: BrowserEngine,
    dead_page: Page,
    *,
    recoveries_without_progress: int,
) -> Page | None:
    # The engine escalates on its own (fresh tab -> reconnect -> relaunch), but it
    # cannot see whether the recoveries it hands back are actually getting anywhere.
    # The run can: when tab after tab dies or wedges with no folder completing in
    # between, the browser itself is the problem, so skip the gentle rungs.
    try:
        if recoveries_without_progress >= RESTART_AFTER_RECOVERIES_WITHOUT_PROGRESS:
            log(
                "download-folder",
                "{recoveries_without_progress} recoveries bought no progress; restarting the browser from scratch",
                recoveries_without_progress=recoveries_without_progress,
            )
            return engine.restart_browser()
        return engine.recover_page(dead_page)
    except Exception as recovery_error:
        log(
            "download-folder",
            "Browser recovery failed: {recovery_error}",
            recovery_error=recovery_error,
        )
        return None


def _log_resource_sample(
    progress_logger: ProgressEventLogger, cmdline_markers: Sequence[str]
) -> None:
    # One sample per (throttled) folder turns the crash report's point-in-time
    # numbers into a growth curve across the run.
    snapshot = capture_resource_snapshot(cmdline_markers)
    if snapshot is None:
        return
    progress_logger.log(
        "resource_sample",
        processRssMb=round(snapshot.process_rss_mb, 1),
        browserRssMb=(
            round(snapshot.browser_rss_mb, 1)
            if snapshot.browser_rss_mb is not None
            else None
        ),
        browserProcessCount=snapshot.browser_process_count,
        systemAvailableMb=round(snapshot.system_available_mb, 1),
        systemUsedPercent=snapshot.system_used_percent,
    )


def _process_folder_task(
    *,
    page: Page,
    folder_task: FolderTask,
    folder_queue: list[FolderTask],
    base_destination: Path,
    staging_dir: Path,
    downloads_dir: Path,
    overwrite_mode: OverwriteMode,
    successful_from_logs: set[str],
    manifest_writer: StreamingManifestWriter,
    progress_logger: ProgressEventLogger,
    timeout_ms: int,
    cooldown_ms: int,
    headless: bool,
    use_folder_cache: bool,
    exclude_patterns: Sequence[str],
) -> None:
    """List one folder, queue its children, and download its missing files.

    Raises ``BrowserClosedError`` if the page dies mid-folder so the caller can
    attempt recovery on a fresh page (or abort when the browser is truly gone).
    """
    remote_entries = load_folder_entries_with_retry(
        page,
        downloads_dir=downloads_dir,
        target_url=folder_task.url,
        timeout_ms=timeout_ms,
        allow_interactive_login=not headless,
        expected_folder_name=folder_task.expected_folder_name,
        use_folder_cache=use_folder_cache,
    )
    progress_logger.log(
        "folder_entries_loaded",
        folderUrl=folder_task.url,
        fileCount=len(remote_entries.files),
        folderCount=len(remote_entries.folders),
    )
    # Excluded files are recorded as skipped but never as discovered: verify and
    # retry work from the discovered inventory, so they would otherwise report
    # every excluded file as missing and download it after all.
    included_files: list[tuple[RemoteFile, Path, str]] = []
    excluded_in_folder = 0
    for remote_file in remote_entries.files:
        final_path = folder_task.destination / remote_file.file_name
        relative_path = relative_path_from_destination(base_destination, final_path)
        excluding_pattern = matching_exclude_pattern(
            exclude_patterns,
            file_name=remote_file.file_name,
            relative_path=relative_path,
        )
        if excluding_pattern is not None:
            manifest_writer.record_skipped(
                SkippedFile(
                    file_name=remote_file.file_name,
                    reason=f"excluded by --exclude {excluding_pattern}",
                    final_path=final_path,
                )
            )
            excluded_in_folder += 1
            continue
        included_files.append((remote_file, final_path, relative_path))

    # One scandir of this folder's destination replaces a per-file stat.
    # Existence checks dominate resume runs and a stat per file is ~1s on slow
    # destinations (external USB, network mounts).
    folder_existing_names = existing_entry_names(folder_task.destination)
    _precheck_overwrite_conflicts(
        [remote_file for remote_file, _, _ in included_files],
        folder_existing_names,
        overwrite_mode,
    )
    folder_page_loaded_for_download = False

    for remote_folder in remote_entries.folders:
        child_destination = folder_task.destination / remote_folder.folder_name
        log(
            "download-folder",
            "Queueing child folder: {folder_name} -> {child_destination}",
            folder_name=remote_folder.folder_name,
            child_destination=child_destination,
        )
        progress_logger.log(
            "folder_queued",
            folderUrl=remote_folder.href,
            destination=str(child_destination),
        )
        folder_queue.append(
            FolderTask(
                url=remote_folder.href,
                destination=child_destination,
                expected_folder_name=remote_folder.folder_name,
            )
        )

    # Partition pass: decide skip-vs-download for every file with no per-file
    # printing or progress write. On a fully covered folder the old per-file
    # print + ndjson write cost ~100-200ms each over a slow terminal, so this is
    # summarized in a single line per folder.
    files_to_download: list[tuple[RemoteFile, Path, str]] = []
    skipped_in_folder = 0
    for remote_file, final_path, relative_path in included_files:
        manifest_writer.record_discovered(
            ManifestFileRecord(
                folder_url=folder_task.url,
                relative_path=relative_path,
                file_name=remote_file.file_name,
                final_path=final_path,
                server_size_text=remote_file.server_size_text,
                server_modified_text=remote_file.server_modified_text,
            )
        )

        if overwrite_mode == "skip" and remote_file.file_name in folder_existing_names:
            reason = (
                "previous run success"
                if relative_path in successful_from_logs
                else "destination exists"
            )
            manifest_writer.record_skipped(
                SkippedFile(
                    file_name=remote_file.file_name,
                    reason=reason,
                    final_path=final_path,
                )
            )
            skipped_in_folder += 1
            continue

        files_to_download.append((remote_file, final_path, relative_path))

    progress_logger.log(
        "folder_files_partitioned",
        folderUrl=folder_task.url,
        skippedExisting=skipped_in_folder,
        excluded=excluded_in_folder,
        toDownload=len(files_to_download),
    )
    excluded_note = f", {excluded_in_folder} excluded" if excluded_in_folder else ""
    if not files_to_download:
        log(
            "download-folder",
            "All {skipped_in_folder} file(s) already present{excluded_note} in {folder_destination}; nothing to download",
            skipped_in_folder=skipped_in_folder,
            excluded_note=excluded_note,
            folder_destination=folder_task.destination,
        )
    else:
        log(
            "download-folder",
            "{skipped_in_folder} file(s) already present{excluded_note}, {files_to_download_count} to download in {folder_destination}",
            skipped_in_folder=skipped_in_folder,
            excluded_note=excluded_note,
            files_to_download_count=len(files_to_download),
            folder_destination=folder_task.destination,
        )

    for remote_file, final_path, relative_path in files_to_download:
        if not folder_page_loaded_for_download:
            log(
                "download-folder",
                "Loading folder page before first download attempt: {folder_url}",
                folder_url=folder_task.url,
            )
            ensure_folder_loaded_for_download(
                page,
                target_url=folder_task.url,
                timeout_ms=timeout_ms,
                allow_interactive_login=not headless,
                expected_folder_name=folder_task.expected_folder_name,
            )
            folder_page_loaded_for_download = True

        log(
            "download-folder",
            "Attempting IDrive download for remote file: {relative_path}",
            relative_path=relative_path,
        )
        progress_logger.log(
            "file_download_started",
            fileName=remote_file.file_name,
            relativePath=relative_path,
        )
        try:
            downloaded_file = transfer_remote_file_to_destination(
                page=page,
                remote_file=remote_file,
                staging_dir=staging_dir,
                destination_dir=folder_task.destination,
                replace_existing=overwrite_mode == "replace",
                cooldown_ms=cooldown_ms,
            )
            log(
                "download-folder",
                "Moved download to destination: {final_path}",
                final_path=downloaded_file.final_path,
            )
        except BrowserClosedError:
            # The page is gone: this file is blameless, and every remaining file
            # would "fail" the same way. Propagate so the caller can recover on a
            # fresh page (re-queuing this folder) or abort cleanly.
            raise
        except (OSError, RuntimeError) as error:
            # A file that fails because IDrive signed out is blameless, and every
            # later file would fail the same way: stop the run instead.
            raise_if_signed_out(page)
            details = failure_fields(
                error,
                expected_size=remote_file.server_size_text,
                destination_dir=folder_task.destination,
            )
            log(
                "download-folder",
                "Failed file download: {file_name} ({error}) [{failure_kind}; expected size {expected_size}; destination free {destination_free_bytes} bytes]",
                file_name=remote_file.file_name,
                error=error,
                failure_kind=details["failureKind"],
                expected_size=details["expectedSize"],
                destination_free_bytes=details["destinationFreeBytes"],
            )
            progress_logger.log(
                "file_failed",
                fileName=remote_file.file_name,
                relativePath=relative_path,
                reason=str(error),
                **details,
            )
            manifest_writer.record_failed(
                FailedFile(
                    file_name=remote_file.file_name,
                    reason=str(error),
                    final_path=final_path,
                )
            )
            continue

        progress_logger.log(
            "file_downloaded",
            fileName=remote_file.file_name,
            relativePath=relative_path,
            stagedPath=str(downloaded_file.staged_path),
            finalPath=str(downloaded_file.final_path),
        )
        manifest_writer.record_downloaded(downloaded_file)


def download_current_folder(
    *,
    profile_dir: Path,
    downloads_dir: Path,
    url: str,
    destination: Path,
    headless: bool,
    timeout_ms: int,
    cooldown_ms: int,
    overwrite: str,
    browser_debug_url: str | None = None,
    use_folder_cache: bool = True,
    resume_from_logs: bool = True,
    exclude_patterns: Sequence[str] = (),
) -> DownloadFolderReport:
    overwrite_mode = cast(OverwriteMode, overwrite)
    destination = ensure_destination_dir(destination)
    staging_dir = staging_dir_for_destination(destination)
    cleared_staging = clear_staging_dir(staging_dir)
    if cleared_staging:
        log(
            "download-folder",
            "Cleared {cleared_staging_count} leftover staging file(s) in {staging_dir}",
            cleared_staging_count=len(cleared_staging),
            staging_dir=staging_dir,
        )
    driver_temp_dir = driver_temp_dir_for_profile(profile_dir)
    cleared_driver_temp = clear_driver_temp_dir(driver_temp_dir)
    if cleared_driver_temp:
        log(
            "download-folder",
            "Cleared {cleared_count} leftover download artifact(s) in {driver_temp_dir}",
            cleared_count=len(cleared_driver_temp),
            driver_temp_dir=driver_temp_dir,
        )
    config = BrowserConfig(
        profile_dir=profile_dir,
        staging_dir=staging_dir,
        headless=headless,
        timeout_ms=timeout_ms,
        browser_debug_url=browser_debug_url,
    )
    started_at = datetime.now()
    run_started_monotonic = time.monotonic()
    progress_log_path = build_progress_log_path(
        downloads_dir,
        started_at,
        prefix="download-folder-progress",
    )
    progress_logger = ProgressEventLogger(progress_log_path)
    progress_logger.log(
        "run_started",
        mode="download-folder",
        url=url,
        destination=str(destination),
        overwrite=overwrite_mode,
        useFolderCache=use_folder_cache,
        resumeFromLogs=resume_from_logs,
        excludePatterns=list(exclude_patterns),
    )

    manifest_path = build_manifest_path(downloads_dir, started_at)
    # The start folder's view is checked by name too: a page left on another
    # folder must not be listed (and cached) as this one.
    folder_queue: list[FolderTask] = [
        FolderTask(
            url=url,
            destination=destination,
            expected_folder_name=expected_name_from_url(url),
        )
    ]
    visited_destinations: set[Path] = set()
    # Each IDrive folder is processed once per run, whatever destination a
    # listing assigned it: a folder reached again means a listing was wrong.
    visited_urls: set[str] = set()
    successful_from_logs: set[str] = set()

    if resume_from_logs and overwrite_mode == "skip":
        successful_from_logs = load_resume_success_relative_paths(
            downloads_dir,
            url=url,
            destination=destination,
        )
        progress_logger.log(
            "resume_index_loaded",
            successfulCount=len(successful_from_logs),
        )
        if successful_from_logs:
            log(
                "download-folder",
                "Resume log index loaded: {successful_from_logs_count} previously successful file(s)",
                successful_from_logs_count=len(successful_from_logs),
            )

    manifest_writer = StreamingManifestWriter(
        manifest_path=manifest_path,
        url=url,
        destination=destination,
        started_at=started_at,
        progress_log_path=progress_log_path,
        exclude_patterns=exclude_patterns,
    )
    folders_processed = 0
    folders_unavailable = 0
    recoveries_used = 0
    recoveries_without_progress = 0
    last_resource_sample_at = 0.0
    cmdline_markers = browser_cmdline_markers(profile_dir, browser_debug_url)
    try:
        with BrowserEngine(config) as engine:
            page = engine.current_page_or_new_page()
            while folder_queue:
                folder_task = folder_queue.pop(0)
                if folder_task.destination in visited_destinations:
                    log(
                        "download-folder",
                        "Skipping already visited destination: {folder_destination}",
                        folder_destination=folder_task.destination,
                    )
                    progress_logger.log(
                        "folder_skipped_visited",
                        folderUrl=folder_task.url,
                        destination=str(folder_task.destination),
                    )
                    continue

                folder_key = normalized_folder_url(folder_task.url)
                if folder_key in visited_urls:
                    log(
                        "download-folder",
                        "Skipping folder already processed in this run: {folder_url} -> {folder_destination}",
                        folder_url=folder_task.url,
                        folder_destination=folder_task.destination,
                    )
                    progress_logger.log(
                        "folder_skipped_visited",
                        folderUrl=folder_task.url,
                        destination=str(folder_task.destination),
                        reason="folder URL already processed",
                    )
                    continue

                visited_destinations.add(folder_task.destination)
                visited_urls.add(folder_key)
                folders_processed += 1
                ensure_destination_dir(folder_task.destination)
                log(
                    "download-folder",
                    "Processing folder: {folder_url} -> {folder_destination} (queue remaining: {folder_queue_count})",
                    folder_url=folder_task.url,
                    folder_destination=folder_task.destination,
                    folder_queue_count=len(folder_queue),
                )
                progress_logger.log(
                    "folder_started",
                    folderUrl=folder_task.url,
                    destination=str(folder_task.destination),
                    queueRemaining=len(folder_queue),
                )
                if (
                    time.monotonic() - last_resource_sample_at
                    >= RESOURCE_SAMPLE_MIN_INTERVAL_SECONDS
                ):
                    _log_resource_sample(progress_logger, cmdline_markers)
                    last_resource_sample_at = time.monotonic()

                try:
                    _process_folder_task(
                        page=page,
                        folder_task=folder_task,
                        folder_queue=folder_queue,
                        base_destination=destination,
                        staging_dir=staging_dir,
                        downloads_dir=downloads_dir,
                        overwrite_mode=overwrite_mode,
                        successful_from_logs=successful_from_logs,
                        manifest_writer=manifest_writer,
                        progress_logger=progress_logger,
                        timeout_ms=timeout_ms,
                        cooldown_ms=cooldown_ms,
                        headless=headless,
                        use_folder_cache=use_folder_cache,
                        exclude_patterns=exclude_patterns,
                    )
                except FolderUnavailableError as error:
                    # IDrive would not open this folder even after a few quick
                    # retries. Skip it (and its whole subtree) and keep the run
                    # going instead of failing the run or looping for a long time.
                    folders_unavailable += 1
                    log(
                        "download-folder",
                        "Skipping folder IDrive would not open: {folder_url} ({error})",
                        folder_url=folder_task.url,
                        error=error,
                    )
                    progress_logger.log(
                        "folder_unavailable",
                        folderUrl=folder_task.url,
                        destination=str(folder_task.destination),
                        reason=str(error),
                    )
                    continue
                except (BrowserClosedError, BrowserHungError) as error:
                    recoveries_used += 1
                    recoveries_without_progress += 1
                    # Every death or hang is evidence: capture diagnostics whether or
                    # not recovery succeeds.
                    _capture_browser_crash_diagnostics(
                        engine=engine,
                        downloads_dir=downloads_dir,
                        run_started_monotonic=run_started_monotonic,
                        folders_processed=folders_processed,
                        current_folder=folder_task,
                        manifest_writer=manifest_writer,
                        progress_logger=progress_logger,
                        error=error,
                        cmdline_markers=cmdline_markers,
                        death_number=recoveries_used,
                    )
                    if recoveries_used > TAB_DEATH_RECOVERY_LIMIT:
                        log(
                            "download-folder",
                            "Tab death recovery limit reached ({recovery_limit}); aborting the run",
                            recovery_limit=TAB_DEATH_RECOVERY_LIMIT,
                        )
                        raise
                    recovered_page = _recover_page(
                        engine,
                        page,
                        recoveries_without_progress=recoveries_without_progress,
                    )
                    if recovered_page is None:
                        # Not even a relaunched browser gave us a page to work on.
                        raise
                    page = recovered_page
                    # Retry the interrupted folder: it was blameless, and under
                    # overwrite=skip any files it already downloaded are skipped on
                    # the second pass (their discovered records repeat in the
                    # journal — acceptable).
                    visited_destinations.discard(folder_task.destination)
                    visited_urls.discard(normalized_folder_url(folder_task.url))
                    folder_queue.insert(0, folder_task)
                    progress_logger.log(
                        "tab_death_recovered",
                        recoveryNumber=recoveries_used,
                        recoveryLimit=TAB_DEATH_RECOVERY_LIMIT,
                        recoveriesWithoutProgress=recoveries_without_progress,
                        hung=isinstance(error, BrowserHungError),
                        folderUrl=folder_task.url,
                    )
                    log(
                        "download-folder",
                        "Recovered from browser death/hang {recoveries_used}/{recovery_limit}; retrying folder: {folder_url}",
                        recoveries_used=recoveries_used,
                        recovery_limit=TAB_DEATH_RECOVERY_LIMIT,
                        folder_url=folder_task.url,
                    )
                else:
                    # A folder came through whole, so whatever we recovered onto is
                    # working: stop counting toward a browser restart.
                    recoveries_without_progress = 0

    except Exception as error:
        # A BrowserClosedError arriving here already wrote its crash-diagnostics
        # report in the folder loop (every tab death does, recovered or not).
        progress_logger.log("run_failed", reason=str(error))
        # Leave the partial journal on disk; do not publish a final manifest.
        manifest_writer.close()
        raise

    finished_at = datetime.now()
    counts = manifest_writer.finalize(finished_at)
    if folders_unavailable:
        log(
            "download-folder",
            "{folders_unavailable} folder(s) skipped because IDrive would not open them (see folder_unavailable events in the progress log)",
            folders_unavailable=folders_unavailable,
        )
    report = DownloadFolderReport(
        url=url,
        destination=destination,
        started_at=started_at,
        finished_at=finished_at,
        counts=counts,
        manifest_path=manifest_path,
        progress_log_path=progress_log_path,
        folders_unavailable=folders_unavailable,
    )
    progress_logger.log(
        "run_finished",
        downloadedCount=counts.downloaded,
        skippedCount=counts.skipped,
        failedCount=counts.failed,
        foldersUnavailable=folders_unavailable,
        manifestPath=str(manifest_path),
        exitCode=report.exit_code,
    )
    return report
