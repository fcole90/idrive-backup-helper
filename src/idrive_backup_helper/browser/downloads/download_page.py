from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import hashlib
import html
from pathlib import Path
import random
import time
from typing import Literal
from typing import Protocol
from typing import cast
from urllib.parse import unquote
from urllib.parse import urlparse
from urllib.parse import urlunparse

from playwright.sync_api import (
    BrowserContext,
    Download,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from idrive_backup_helper.browser.downloads.download_cache import (
    load_folder_entries_cache,
    write_folder_entries_cache,
)
from idrive_backup_helper.browser.downloads.folder_urls import (
    expected_name_from_url,
    IDRIVE_HOME_PATH,
    IDRIVE_HOST_NAMES,
    is_direct_child_url,
    is_idrive_url,
    normalized_folder_url,
)
from idrive_backup_helper.browser.downloads.download_entries import (
    ensure_raw_file_list,
    parse_remote_entries,
)
from idrive_backup_helper.browser.downloads.download_models import (
    RemoteEntries,
    RemoteFile,
    RemoteFolder,
)
from idrive_backup_helper.browser.session import (
    AuthenticationRequiredError,
    ensure_authenticated_page,
    raise_if_signed_out,
)
from idrive_backup_helper.runlog.console import log

# Settle polling backs off instead of waiting a fixed ~10s per folder: check at
# ~1s, then 2/4/8s, then cap at 10s until the folder is ready. A fast folder
# settles in ~1s; only a genuinely slow load pays the longer waits.
FOLDER_SETTLE_BACKOFF_MS = (1_000, 2_000, 4_000, 8_000)
FOLDER_SETTLE_MAX_INTERVAL_MS = 10_000
# Human-ish +/- jitter applied to each interval so the cadence is not robotic.
FOLDER_SETTLE_JITTER_MS = 200
# An empty listing is ambiguous with "not started", so confirm across this many
# consecutive loader-gone, zero-row checks before treating the folder as empty.
FOLDER_SETTLE_EMPTY_CONFIRM_CHECKS = 2
FOLDER_LOADER_LOG_INTERVAL_SECONDS = 10
FOLDER_LOAD_RETRY_INTERVAL_MS = 10_000
FOLDER_LOAD_RETRY_TIMEOUT_MS = 120 * 60 * 1_000
# A wedged page or browser fails every load the same way, so retrying it inside the
# full folder-load window burns hours on a page that will never answer. After this
# many load timeouts on one folder, report a hang so the caller can recycle the tab
# (and, if that does not help, the browser) and retry from something that works.
FOLDER_LOAD_TIMEOUT_LIMIT = 2
# A folder IDrive refuses to open ("There is some problem. Try later.") is retried
# only a few times with a short pause — the message claims to be transient — and
# then skipped, instead of burning the full folder-load retry window on a folder
# the backend will not open right now.
FOLDER_UNAVAILABLE_RETRY_LIMIT = 3
FOLDER_UNAVAILABLE_RETRY_INTERVAL_MS = 3_000
# When a folder click did not land on the target (the breadcrumb is still
# elsewhere), the outcome is not yet decided: IDrive may render its error banner a
# beat late, or the folder may simply finish loading a beat late. Poll briefly for
# either signal before treating it as an ordinary load miss. Sampling once raced the
# banner when the parent was already loaded — the view then "settles" instantly, so
# a single check looked before IDrive had rendered the banner. Only paid on folders
# that did not settle onto the target; a healthy folder matches on the first read.
FOLDER_OUTCOME_POLL_MS = 5_000
FOLDER_OUTCOME_POLL_INTERVAL_MS = 500
# When the tab URL already names the target but the view is still the parent's,
# IDrive is still fetching the listing: a folder with about 3,000 subfolders took
# 25-30 s to redraw, while a click that missed never redrew even after 90 s.
# Wait a little past the slowest seen redraw, then click again.
FOLDER_PENDING_LOAD_POLL_MS = 45_000
# Going back up into a parent with thousands of entries restored only part of
# its list (513-590 of 2,989 rows on the Alienware), which ended without the
# sibling's row, while a fresh load always held it. Above this many entries,
# reach a sibling from a fresh load instead of going back up.
LARGE_PARENT_ENTRY_COUNT = 500
# Backoff between retries is slept in short slices (page-independent time.sleep)
# so a mid-wait browser close is noticed promptly and the cooperatively-scheduled
# Playwright event loop is not frozen for the whole interval.
RETRY_SLEEP_SLICE_SECONDS = 1.0
DOWNLOAD_START_TIMEOUT_MS = 60_000
# While waiting for a download to start, look this often for IDrive asking for
# a 2FA code instead, so the run stops within a second rather than a minute.
DOWNLOAD_START_POLL_MS = 250
# IDrive opens the file download in a throwaway tab. A successful download turns
# the response into an attachment and the tab auto-closes; a rejected path
# (server replies with a JSON error such as {"desc":"INVALID PATH"}) renders in
# the tab, which then lingers. Match those leftover tabs by the download endpoint
# in their URL so a long run does not accumulate error tabs.
DOWNLOAD_ARTIFACT_URL_MARKER = "downloadFile"
IDRIVE_NAVIGATION_BUILD_ID = "ui-click-prefix-v3"
FOLDER_CLICK_SETTLE_MIN_MS = 700
FOLDER_CLICK_SETTLE_MAX_MS = 1_800
type SelectorState = Literal["attached", "detached", "hidden", "visible"]


class FolderViewPage(Protocol):
    def wait_for_selector(
        self,
        selector: str,
        *,
        state: SelectorState | None = None,
        timeout: float | None = None,
    ) -> object:
        pass

    def evaluate(self, expression: str) -> object:
        pass

    def wait_for_timeout(self, timeout: float) -> None:
        pass


def _js_asset_path(name: str) -> Path:
    return Path(__file__).resolve().parent / "js" / name


def _load_js_asset(name: str) -> str:
    asset_path = _js_asset_path(name)
    if not asset_path.exists():
        raise RuntimeError(f"Missing browser script asset: {asset_path}")

    script = asset_path.read_text(encoding="utf-8")
    digest = hashlib.sha256(script.encode("utf-8")).hexdigest()[:12]
    log(
        "download-folder",
        "Loaded browser script asset: {asset_path_name} sha256={digest}",
        asset_path_name=asset_path.name,
        digest=digest,
    )
    return script


def _ensure_trigger_result(raw_result: object, file_name: str) -> None:
    if not isinstance(raw_result, dict):
        return

    result_dict = cast(dict[object, object], raw_result)
    ok_value = result_dict.get("ok")
    if ok_value is True:
        return

    reason_value = result_dict.get("reason")
    if isinstance(reason_value, str) and reason_value:
        raise RuntimeError(reason_value)

    raise RuntimeError(f"Download trigger failed for {file_name}")


def _evaluate_current_folder_entries(page: Page) -> RemoteEntries:
    script = _load_js_asset("list_current_folder_files.js")
    raw_files: object = page.evaluate(
        script,
        {
            "scrollIntervalMs": 350,
            "maxIdleTicks": 3,
        },
    )
    return parse_remote_entries(ensure_raw_file_list(raw_files))


def idrive_folder_path_parts(url: str) -> list[str]:
    if not is_idrive_url(url):
        return []

    parsed_url = urlparse(url)
    path_parts = [unquote(part) for part in parsed_url.path.split("/") if part]
    if len(path_parts) < 2 or path_parts[:2] != ["idrive", "home"]:
        raise RuntimeError(
            "IDrive folder URLs must start with /idrive/home, " f"got: {url}"
        )

    return path_parts[2:]


def idrive_home_url(url: str) -> str:
    parsed_url = urlparse(url)
    return urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            IDRIVE_HOME_PATH,
            "",
            "",
            "",
        )
    )


def is_current_folder_url(current_url: str, target_url: str) -> bool:
    if not current_url or current_url == "about:blank":
        return False

    return normalized_folder_url(current_url) == normalized_folder_url(target_url)


def _human_delay_ms() -> int:
    return random.randint(FOLDER_CLICK_SETTLE_MIN_MS, FOLDER_CLICK_SETTLE_MAX_MS)


def _looks_like_idrive_device_id(value: str) -> bool:
    return len(value) >= 8 and value.isalnum() and any(char.isdigit() for char in value)


def _folder_click_name_candidates(path_part: str, path_index: int) -> list[str]:
    if path_index != 0:
        return [path_part]

    display_name, separator, suffix = path_part.rpartition("_")
    if not separator or not display_name or not _looks_like_idrive_device_id(suffix):
        return [path_part]

    return [display_name, path_part]


@dataclass(frozen=True)
class FolderViewState:
    loader_visible: bool
    content_row_count: int
    total_row_count: int


def _int_value(value: object | None) -> int:
    return value if isinstance(value, int) else 0


def _read_folder_view_state(page: FolderViewPage) -> FolderViewState:
    raw_state: object = page.evaluate("""
() => {
  const container = document.querySelector('#file_list_container');
  if (!container) {
    return { loaderVisible: false, contentRowCount: 0, totalRowCount: 0 };
  }

  const loader = container.querySelector('#loader, li.loader');
  const loaderStyle = loader ? window.getComputedStyle(loader) : null;
  const loaderVisible = Boolean(
    loader &&
    !loader.hidden &&
    loaderStyle &&
    loaderStyle.display !== 'none' &&
    loaderStyle.visibility !== 'hidden' &&
    loader.getClientRects().length > 0
  );

  const rows = [...container.querySelectorAll(':scope > li')];
  const contentRows = rows.filter(
    (row) => row.id !== 'loader' && !row.classList.contains('loader')
  );

  return {
    loaderVisible,
    contentRowCount: contentRows.length,
    totalRowCount: rows.length,
  };
}
""")
    if not isinstance(raw_state, Mapping):
        return FolderViewState(
            loader_visible=False,
            content_row_count=0,
            total_row_count=0,
        )

    return FolderViewState(
        loader_visible=raw_state.get("loaderVisible") is True,
        content_row_count=_int_value(raw_state.get("contentRowCount")),
        total_row_count=_int_value(raw_state.get("totalRowCount")),
    )


def _settle_backoff_intervals() -> Iterator[int]:
    yield from FOLDER_SETTLE_BACKOFF_MS
    while True:
        yield FOLDER_SETTLE_MAX_INTERVAL_MS


def _jittered(interval_ms: int) -> int:
    jitter = random.randint(-FOLDER_SETTLE_JITTER_MS, FOLDER_SETTLE_JITTER_MS)
    return max(FOLDER_SETTLE_JITTER_MS, interval_ms + jitter)


def wait_for_folder_view_settle(page: FolderViewPage, timeout_ms: int) -> None:
    page.wait_for_selector("#file_list_container", state="attached", timeout=timeout_ms)

    deadline = time.monotonic() + (timeout_ms / 1000)
    intervals = _settle_backoff_intervals()
    empty_checks = 0
    next_loader_log_at = 0.0

    # Wait before the first read so navigation has cleared the previous folder's
    # rows and shown the loader; checking at t=0 could otherwise settle on stale
    # content. A fast folder is then confirmed on that first ~1s check.
    while True:
        page.wait_for_timeout(_jittered(next(intervals)))
        view_state = _read_folder_view_state(page)
        now = time.monotonic()

        if view_state.loader_visible:
            empty_checks = 0
            if now >= next_loader_log_at:
                seconds_remaining = max(0, int(deadline - now))
                log(
                    "download-folder",
                    "Folder loader still visible; waiting ({content_row_count} content row(s), {total_row_count} total row(s), {seconds_remaining}s remaining)",
                    content_row_count=view_state.content_row_count,
                    total_row_count=view_state.total_row_count,
                    seconds_remaining=seconds_remaining,
                )
                next_loader_log_at = now + FOLDER_LOADER_LOG_INTERVAL_SECONDS
        elif view_state.content_row_count > 0:
            log(
                "download-folder",
                "Folder view settled ({content_row_count} content row(s), {total_row_count} total row(s))",
                content_row_count=view_state.content_row_count,
                total_row_count=view_state.total_row_count,
            )
            return
        else:
            empty_checks += 1
            if empty_checks >= FOLDER_SETTLE_EMPTY_CONFIRM_CHECKS:
                log(
                    "download-folder",
                    "Folder view settled empty after {empty_checks} check(s) (0 content row(s))",
                    empty_checks=empty_checks,
                )
                return

        if time.monotonic() >= deadline:
            raise FolderLoadTimeoutError(
                "Timed out waiting for folder loader to finish"
            )


def _read_breadcrumb_titles(page: Page) -> list[str]:
    raw_titles: object = page.evaluate("""
() => {
  const breadcrumb = document.querySelector('div.breadcrumb');
  if (!breadcrumb) {
    return [];
  }

  return [...breadcrumb.childNodes]
    .filter((node) => node.nodeType === 1)
    .map((node) => node.title || '')
    .filter((title) => title);
}
""")
    if not isinstance(raw_titles, list):
        return []

    typed_titles = cast(list[object], raw_titles)
    return [title for title in typed_titles if isinstance(title, str)]


def _read_error_banner_text(page: Page) -> str | None:
    # Mirror of the click script's banner scan (see click_folder_by_name.js): the
    # shown ".error_msg" is not always the first in the DOM, so check them all and
    # match the banner text. Used as the authoritative fallback when a folder click
    # left us on the parent (breadcrumb never reached the target).
    raw_text: object = page.evaluate("""
() => {
  const boxes = [...document.querySelectorAll('.error_msg')];
  for (const box of boxes) {
    const style = window.getComputedStyle(box);
    const visible =
      style.display !== 'none' &&
      style.visibility !== 'hidden' &&
      box.getClientRects().length > 0;
    if (!visible) {
      continue;
    }
    const text = (box.textContent || '').trim();
    if (/problem|try later/i.test(text)) {
      return text;
    }
  }
  return null;
}
""")
    return raw_text if isinstance(raw_text, str) and raw_text else None


def _ensure_expected_folder_loaded(
    page: Page, expected_folder_name: str | None
) -> None:
    if expected_folder_name is None:
        return

    # The target may not have committed yet at the instant we get here (the parent
    # view can "settle" immediately when it was already loaded). Poll for whichever
    # resolves first: the breadcrumb reaching the target (a slightly late load) or
    # IDrive's error banner (a folder it refuses to open, possibly rendered a beat
    # after the click script's short poll already returned). A healthy folder is
    # already there on the first read and returns without waiting.
    started = time.monotonic()
    deadline = started + (FOLDER_OUTCOME_POLL_MS / 1000)
    pending_logged = False
    breadcrumb_titles: list[str] = []
    while True:
        breadcrumb_titles = _read_breadcrumb_titles(page)
        # The last entry, not any entry: right after navigating, the tab URL can
        # already name the child while the view (and breadcrumb) is still the
        # parent's, and a child may share an ancestor's name.
        if breadcrumb_titles and breadcrumb_titles[-1] == expected_folder_name:
            return

        banner_text = _read_error_banner_text(page)
        if banner_text is not None:
            raise FolderUnavailableError(
                f"IDrive refused to open folder '{expected_folder_name}': {banner_text}"
            )

        if time.monotonic() >= deadline:
            if (
                pending_logged
                or expected_name_from_url(page.url) != expected_folder_name
            ):
                break
            pending_logged = True
            deadline = started + (FOLDER_PENDING_LOAD_POLL_MS / 1000)
            log(
                "download-folder",
                "Folder '{expected_folder_name}' is still loading (tab URL is on it, view is not); waiting up to {poll_seconds}s",
                expected_folder_name=expected_folder_name,
                poll_seconds=FOLDER_PENDING_LOAD_POLL_MS // 1000,
            )
        page.wait_for_timeout(FOLDER_OUTCOME_POLL_INTERVAL_MS)

    # Neither the folder nor the banner appeared within the window: treat as an
    # ordinary (retryable) load miss. Log the tab URL and breadcrumb so a recurring
    # miss can be diagnosed (e.g. whether the URL moved to the target while the view
    # stayed on the parent, or the banner simply never rendered).
    joined_titles = "/".join(breadcrumb_titles) if breadcrumb_titles else "<empty>"
    log(
        "download-folder",
        "Folder '{expected_folder_name}' did not load and no error banner appeared within {poll_seconds}s. Tab URL: {page_url}; breadcrumb: {breadcrumb_path}",
        expected_folder_name=expected_folder_name,
        poll_seconds=round(time.monotonic() - started),
        page_url=page.url,
        breadcrumb_path=joined_titles,
    )
    raise RuntimeError(
        "Loaded folder does not match expected path segment "
        f"'{expected_folder_name}'. Current breadcrumb: {joined_titles}"
    )


class FolderUnavailableError(RuntimeError):
    """IDrive refused to open a folder (the "There is some problem. Try later."
    error box), so its contents cannot be listed or downloaded right now.

    Distinct from a generic load failure so the caller retries only a few times and
    then skips the folder, instead of spending the full folder-load retry window on
    a folder the backend will not open.
    """


class FolderLoadTimeoutError(RuntimeError):
    """A folder view never finished loading within the timeout.

    A single one is ordinary (a slow folder, a slow network); several in a row on
    the same page mean the page or the browser has stopped responding, which is what
    ``FOLDER_LOAD_TIMEOUT_LIMIT`` counts.
    """


def _ensure_click_result(raw_result: object, folder_name: str) -> None:
    if not isinstance(raw_result, dict):
        return

    result_dict = cast(dict[object, object], raw_result)
    ok_value = result_dict.get("ok")
    if ok_value is True:
        return

    reason_value = result_dict.get("reason")
    reason = reason_value if isinstance(reason_value, str) and reason_value else None
    if result_dict.get("folderUnavailable") is True:
        raise FolderUnavailableError(
            reason or f"IDrive refused to open folder: {folder_name}"
        )

    if result_dict.get("rowNotFound") is True:
        raise FolderRowNotFoundError(reason or f"Folder row not found: {folder_name}")

    if reason is not None:
        raise RuntimeError(reason)

    raise RuntimeError(f"Folder click failed for {folder_name}")


class FolderRowNotFoundError(RuntimeError):
    """The parent's list ended without the folder's row.

    Seen on the Alienware: a 2,989-entry list stopped appending at 1,058 rows
    and stayed there across retries on the same page, so a retry reloads IDrive
    instead of searching the same list again.
    """


def _decode_html_entities_in_href(href: str) -> str:
    # IDrive sometimes builds folder hrefs with HTML character references left in
    # the path (for example an apostrophe encoded as &#39; instead of %27). The
    # bare '#' then gets parsed as a URL fragment delimiter, truncating the path
    # (".../Quando scatta l&" instead of ".../Quando scatta l'allerta - ...") and
    # the folder click later fails to find the row. Decode the entities back to
    # their characters before any URL parsing so the full path survives.
    decoded = html.unescape(href)
    if decoded != href:
        log(
            "download-folder",
            "Decoded HTML entities in folder href: {href!r} -> {decoded_href!r}",
            href=href,
            decoded_href=decoded,
        )
    return decoded


def normalize_folder_href(href: str) -> str:
    href = _decode_html_entities_in_href(href)
    parsed = urlparse(href)
    if parsed.hostname is None or parsed.hostname.lower() not in IDRIVE_HOST_NAMES:
        return href
    # Detect doubled /idrive/home prefix caused by relative href resolution against
    # the IDrive home page when the SPA navigates without updating window.location.
    if not unquote(parsed.path).startswith(IDRIVE_HOME_PATH * 2):
        return href
    fixed_path = parsed.path[len(IDRIVE_HOME_PATH) :]
    log(
        "download-folder",
        "Corrected doubled IDrive home prefix in href: {href!r}",
        href=href,
    )
    return urlunparse((parsed.scheme, parsed.netloc, fixed_path, "", "", ""))


def normalize_remote_entries_hrefs(entries: RemoteEntries) -> RemoteEntries:
    fixed_folders = [
        RemoteFolder(
            folder_name=f.folder_name,
            href=normalize_folder_href(f.href),
        )
        for f in entries.folders
    ]
    if fixed_folders == list(entries.folders):
        return entries
    return RemoteEntries(files=entries.files, folders=fixed_folders)


def _ensure_idrive_click_path(target_url: str, path_parts: list[str]) -> None:
    if not is_idrive_url(target_url) or not path_parts:
        return

    if path_parts[:2] == ["idrive", "home"]:
        raise RuntimeError(
            "Resolved IDrive click path includes the fixed /idrive/home prefix: "
            f"{path_parts}. Refusing to click the wrong folder."
        )


type NavigationAction = Literal[
    "click_down", "breadcrumb_up", "breadcrumb_climb", "go_home"
]


@dataclass(frozen=True)
class NavigationPlan:
    action: NavigationAction
    start_index: int
    hop_address_index: int | None = None


def plan_breadcrumb_navigation(
    current_parts: list[str],
    target_parts: list[str],
    visible_address_indexes: list[int],
) -> NavigationPlan:
    """Decide how to reach ``target_parts`` from the current folder.

    Both paths are the URL segments after ``/idrive/home`` (the URL is the reliable
    source of the full depth; the breadcrumb collapses leading folders on deep
    paths). ``visible_address_indexes`` are the ``addressindex`` values of the
    breadcrumb crumbs that are actually clickable right now — a crumb's addressindex
    is its position in the path, so it maps straight onto ``*_parts`` indexing.
    """
    common = 0
    for current_part, target_part in zip(current_parts, target_parts):
        if current_part != target_part:
            break
        common += 1

    if common == 0:
        # No shared ancestor (different root, or currently at home/blank): restart
        # from home and click the whole path down. The go_home branch skips the goto
        # when the tab is already at home.
        return NavigationPlan(action="go_home", start_index=0)

    if common == len(current_parts):
        # Current folder is an ancestor of (or equal to) the target: descend by
        # clicking straight down the remaining segments, no breadcrumb hop.
        return NavigationPlan(action="click_down", start_index=common)

    # Diverges below a shared ancestor. Hop up to the deepest still-clickable
    # breadcrumb crumb on the shared prefix, then click down from there. The exact
    # common ancestor may be collapsed on a deep path, but any visible shared
    # ancestor (the device crumb almost always survives) still avoids a home restart.
    hop_candidates = [index for index in visible_address_indexes if index <= common - 1]
    if hop_candidates:
        hop_index = max(hop_candidates)
        return NavigationPlan(
            action="breadcrumb_up",
            start_index=hop_index + 1,
            hop_address_index=hop_index,
        )

    # No shared ancestor is visible: every clickable crumb sits below the divergence
    # (the shared ones are hidden behind the ellipsis). Rather than fall straight
    # back to home, climb to the shallowest crumb still above the current folder;
    # from that shallower spot the breadcrumb re-renders more of the leading path,
    # and the caller re-plans — usually finding a shared ancestor after one or two
    # short hops instead of returning all the way to root.
    leaf_index = len(current_parts) - 1
    climb_candidates = [
        index for index in visible_address_indexes if index < leaf_index
    ]
    if not climb_candidates:
        return NavigationPlan(action="go_home", start_index=0)

    return NavigationPlan(
        action="breadcrumb_climb",
        start_index=0,
        hop_address_index=min(climb_candidates),
    )


def _read_breadcrumb_address_indexes(page: Page) -> list[int]:
    raw_indexes: object = page.evaluate("""
() => {
  const breadcrumb = document.querySelector('div.breadcrumb');
  if (!breadcrumb) {
    return [];
  }

  return [...breadcrumb.querySelectorAll('a.addfldr')]
    .map((el) => Number.parseInt(el.getAttribute('addressindex'), 10))
    .filter((index) => Number.isInteger(index));
}
""")
    if not isinstance(raw_indexes, list):
        return []

    typed_indexes = cast(list[object], raw_indexes)
    return [index for index in typed_indexes if isinstance(index, int)]


def _current_idrive_path_parts(url: str) -> list[str]:
    try:
        return idrive_folder_path_parts(url)
    except RuntimeError:
        return []


def _click_breadcrumb_by_index(page: Page, address_index: int) -> None:
    script = _load_js_asset("click_breadcrumb_by_index.js")
    result: object = page.evaluate(
        script,
        {
            "addressIndex": address_index,
            "settleMinMs": FOLDER_CLICK_SETTLE_MIN_MS,
            "settleMaxMs": FOLDER_CLICK_SETTLE_MAX_MS,
        },
    )
    _ensure_click_result(result, f"breadcrumb addressindex {address_index}")


def _view_depth(url_parts: list[str], breadcrumb_titles: list[str]) -> int | None:
    """How many URL path levels the view shows, from the breadcrumb's last name.

    None when the breadcrumb is unreadable or names none of the levels.
    """
    if not breadcrumb_titles:
        return None
    shown = breadcrumb_titles[-1]
    for depth in range(len(url_parts), 0, -1):
        if shown in _folder_click_name_candidates(url_parts[depth - 1], depth - 1):
            return depth
    return None


def _plan_navigation_reading_breadcrumb(
    page: Page, target_parts: list[str]
) -> NavigationPlan:
    current_parts = _current_idrive_path_parts(page.url)
    # The tab URL can run ahead of the view: after a click IDrive may change
    # the URL to the child while still showing the parent. The breadcrumb is
    # what is on screen, so cut the URL path back to the deepest level whose
    # name the breadcrumb ends with. Names, not counts: deep breadcrumbs
    # collapse their middle entries.
    view_depth = _view_depth(current_parts, _read_breadcrumb_titles(page))
    if view_depth is not None and view_depth < len(current_parts):
        log(
            "download-folder",
            "Tab URL is ahead of the view ({url_depth} vs {view_depth} levels); clicking from the view",
            url_depth=len(current_parts),
            view_depth=view_depth,
        )
        current_parts = current_parts[:view_depth]
    visible_address_indexes = _read_breadcrumb_address_indexes(page)
    return plan_breadcrumb_navigation(
        current_parts, target_parts, visible_address_indexes
    )


def navigate_to_folder_with_clicks(
    page: Page, target_url: str, timeout_ms: int, *, fresh_parent: bool = False
) -> None:
    log(
        "download-folder",
        "IDrive navigation implementation {build_id} from {module_path}",
        build_id=IDRIVE_NAVIGATION_BUILD_ID,
        module_path=Path(__file__).resolve(),
    )
    path_parts = idrive_folder_path_parts(target_url)
    _ensure_idrive_click_path(target_url, path_parts)
    if not path_parts:
        log(
            "download-folder",
            "Navigating folder page directly: {target_url}",
            target_url=target_url,
        )
        page.goto(target_url, wait_until="domcontentloaded")
        return

    target_display_parts = [
        _folder_click_name_candidates(path_part, index)[0]
        for index, path_part in enumerate(path_parts)
    ]
    if is_idrive_url(target_url):
        log(
            "download-folder",
            "Resolved IDrive click path: {target_display_path}",
            target_display_path=" / ".join(target_display_parts),
        )

    plan = _plan_navigation_reading_breadcrumb(page, path_parts)
    if fresh_parent and plan.action in ("breadcrumb_up", "breadcrumb_climb"):
        log(
            "download-folder",
            "Parent folder is large; loading it fresh instead of going back up",
        )
        plan = NavigationPlan(action="go_home", start_index=0)
    # No shared ancestor is clickable yet: climb to the shallowest visible crumb to
    # reveal more of the leading path, then re-plan from there. Each climb strictly
    # reduces the current depth, so this converges (bounded for safety in case the
    # tab URL fails to follow a click).
    climbs = 0
    while plan.action == "breadcrumb_climb":
        assert plan.hop_address_index is not None
        climbs += 1
        if climbs > len(path_parts) + 1:
            log(
                "download-folder",
                "Breadcrumb climb is not converging; restarting from home",
            )
            plan = NavigationPlan(action="go_home", start_index=0)
            break
        log(
            "download-folder",
            "Climbing to shallowest visible breadcrumb crumb (addressindex {hop_address_index}) to reveal a shared ancestor",
            hop_address_index=plan.hop_address_index,
        )
        _click_breadcrumb_by_index(page, plan.hop_address_index)
        page.wait_for_timeout(_human_delay_ms())
        wait_for_folder_view_settle(page, timeout_ms)
        plan = _plan_navigation_reading_breadcrumb(page, path_parts)

    start_index = plan.start_index

    if plan.action == "go_home":
        home_url = idrive_home_url(target_url)
        if is_current_folder_url(page.url, home_url):
            log(
                "download-folder",
                "Current tab is already at IDrive home: {home_url}",
                home_url=home_url,
            )
        else:
            log(
                "download-folder",
                "Navigating to IDrive home before folder clicks: {home_url}",
                home_url=home_url,
            )
            page.goto(home_url, wait_until="domcontentloaded")
            page.wait_for_timeout(_human_delay_ms())
    elif plan.action == "breadcrumb_up":
        assert plan.hop_address_index is not None
        log(
            "download-folder",
            "Traversing up via breadcrumb to common ancestor: {hop_folder_name} (addressindex {hop_address_index})",
            hop_folder_name=target_display_parts[plan.hop_address_index],
            hop_address_index=plan.hop_address_index,
        )
        _click_breadcrumb_by_index(page, plan.hop_address_index)
        page.wait_for_timeout(_human_delay_ms())
    elif start_index > 0:
        current_prefix = " / ".join(target_display_parts[:start_index])
        log(
            "download-folder",
            "Current tab is already at IDrive path prefix: {current_prefix_path}",
            current_prefix_path=current_prefix,
        )

    click_folder_script = _load_js_asset("click_folder_by_name.js")
    for index, folder_name in enumerate(path_parts[start_index:], start=start_index):
        folder_name_candidates = _folder_click_name_candidates(folder_name, index)
        display_folder_name = folder_name_candidates[0]
        wait_for_folder_view_settle(page, timeout_ms)
        if display_folder_name == folder_name:
            log(
                "download-folder",
                "Opening folder via UI click: {folder_name}",
                folder_name=folder_name,
            )
        else:
            log(
                "download-folder",
                "Opening folder via UI click: {display_folder_name} (URL segment: {folder_name})",
                display_folder_name=display_folder_name,
                folder_name=folder_name,
            )
        click_result: object = page.evaluate(
            click_folder_script,
            {
                "folderName": display_folder_name,
                "folderNameCandidates": folder_name_candidates,
                "settleMinMs": FOLDER_CLICK_SETTLE_MIN_MS,
                "settleMaxMs": FOLDER_CLICK_SETTLE_MAX_MS,
            },
        )
        _ensure_click_result(click_result, display_folder_name)
        page.wait_for_timeout(_human_delay_ms())


class BrowserClosedError(RuntimeError):
    """The browser page/context is gone; the run cannot continue and must abort.

    Distinct from a per-file failure so callers re-raise it instead of recording
    the (blameless) file as failed and marching on through a dead browser.
    """


class BrowserHungError(RuntimeError):
    """The page/browser is still open but has stopped answering: loads keep timing out.

    Distinct from ``BrowserClosedError`` because nothing is closed — the fix is to
    recycle the tab, and failing that the browser process — and distinct from an
    ordinary load failure so a wedged browser is not retried for the full folder-load
    window (two hours) before anyone notices.
    """


def _is_load_timeout(error: Exception) -> bool:
    return isinstance(error, PlaywrightTimeoutError | FolderLoadTimeoutError)


def _page_is_closed(page: Page) -> bool:
    try:
        return page.is_closed()
    except Exception:
        # A torn-down connection means the target is gone for our purposes.
        return True


def _abort_if_browser_closed(page: Page, last_error: Exception) -> None:
    # A closed page/context never recovers, so retrying for the full timeout
    # window is pointless and the page-based retry sleep would itself throw
    # TargetClosedError. Fail fast with an actionable message instead.
    if not _page_is_closed(page):
        return
    raise BrowserClosedError(
        "Browser was closed mid-run (the tab or window was closed, or the "
        "browser crashed/exited), so folder loading cannot continue. Aborting; "
        f"the partial run journal is preserved. Last error: {last_error}"
    ) from last_error


def _abort_if_browser_hung(
    timeout_failures: int, target_url: str, last_error: Exception
) -> None:
    # Checked only after _abort_if_browser_closed, so a browser that actually died
    # is still reported as closed rather than hung.
    if timeout_failures < FOLDER_LOAD_TIMEOUT_LIMIT:
        return
    raise BrowserHungError(
        f"Folder loading timed out {timeout_failures} time(s) on a browser that is "
        f"still open ({target_url}), so the page or the browser has stopped "
        f"responding. Recycling it instead of retrying. Last error: {last_error}"
    ) from last_error


def _sleep_before_retry(page: Page, interval_ms: int) -> None:
    # Sleep in short slices instead of one long block. time.sleep never touches
    # the page, so the wait itself cannot raise TargetClosedError; slicing keeps
    # the (cooperatively-scheduled) event loop from being frozen for the whole
    # interval and lets us bail the moment the browser goes away.
    remaining_seconds = interval_ms / 1000
    while remaining_seconds > 0:
        time.sleep(min(RETRY_SLEEP_SLICE_SECONDS, remaining_seconds))
        remaining_seconds -= RETRY_SLEEP_SLICE_SECONDS
        if _page_is_closed(page):
            return


def _load_folder_with_retry(
    page: Page,
    *,
    target_url: str,
    timeout_ms: int,
    allow_interactive_login: bool,
    expected_folder_name: str | None,
    fresh_parent: bool = False,
) -> None:
    deadline = time.monotonic() + (FOLDER_LOAD_RETRY_TIMEOUT_MS / 1000)
    last_error: Exception = RuntimeError("Folder load retry exhausted")
    attempt = 1
    unavailable_attempts = 0
    timeout_failures = 0
    # After a miss the tab URL can name the target while the view is the
    # parent's, so the URL no longer proves the tab is there: click again.
    previous_attempt_missed = False

    while True:
        try:
            if expected_folder_name is None:
                log(
                    "download-folder",
                    "Loading folder attempt {attempt}: {target_url}",
                    attempt=attempt,
                    target_url=target_url,
                )
            else:
                log(
                    "download-folder",
                    "Loading folder attempt {attempt}: {target_url} "
                    "(expecting '{expected_folder_name}')",
                    attempt=attempt,
                    target_url=target_url,
                    expected_folder_name=expected_folder_name,
                )
            if isinstance(last_error, FolderRowNotFoundError):
                home_url = idrive_home_url(target_url)
                log(
                    "download-folder",
                    "Reloading IDrive before retrying: the last folder list ended without the row",
                )
                page.goto(home_url, wait_until="domcontentloaded")
                last_error = RuntimeError("Folder load retry exhausted")
            if not previous_attempt_missed and is_current_folder_url(
                page.url, target_url
            ):
                log(
                    "download-folder",
                    "Current tab is already at target folder: {target_url}",
                    target_url=target_url,
                )
            else:
                log(
                    "download-folder",
                    "Navigating folder page by UI clicks from {page_url} to {target_url}",
                    page_url=page.url,
                    target_url=target_url,
                )
                if fresh_parent:
                    navigate_to_folder_with_clicks(
                        page, target_url, timeout_ms, fresh_parent=True
                    )
                else:
                    navigate_to_folder_with_clicks(page, target_url, timeout_ms)
            ensure_authenticated_page(
                page,
                target_url=target_url,
                allow_interactive_login=allow_interactive_login,
            )
            wait_for_folder_view_settle(page, timeout_ms)
            _ensure_expected_folder_loaded(page, expected_folder_name)
            log(
                "download-folder",
                "Folder load succeeded on attempt {attempt}: {target_url}",
                attempt=attempt,
                target_url=target_url,
            )
            return
        except AuthenticationRequiredError:
            raise
        except FolderUnavailableError as error:
            # IDrive actively refused to open the folder. Give it only a few quick
            # tries (the error claims to be transient) and then re-raise so the
            # caller skips it, rather than looping the full retry window.
            last_error = error
            previous_attempt_missed = True
            unavailable_attempts += 1
            _abort_if_browser_closed(page, error)
            log(
                "download-folder",
                "Folder unavailable (attempt {unavailable_attempts}/{retry_limit}): {target_url} ({error})",
                unavailable_attempts=unavailable_attempts,
                retry_limit=FOLDER_UNAVAILABLE_RETRY_LIMIT,
                target_url=target_url,
                error=error,
            )
            if unavailable_attempts >= FOLDER_UNAVAILABLE_RETRY_LIMIT:
                raise
            attempt += 1
            _sleep_before_retry(page, FOLDER_UNAVAILABLE_RETRY_INTERVAL_MS)
            continue
        except Exception as error:
            last_error = error
            previous_attempt_missed = True
            # A page redirected to sign-in or 2FA fails folder loads as plain
            # timeouts. Retrying (or restarting the browser as "hung") would
            # reload IDrive and can send another 2FA code each time.
            raise_if_signed_out(page)
            if _is_load_timeout(error):
                timeout_failures += 1
            log(
                "download-folder",
                "Folder load attempt {attempt} failed: {error}",
                attempt=attempt,
                error=error,
            )

        _abort_if_browser_closed(page, last_error)
        _abort_if_browser_hung(timeout_failures, target_url, last_error)

        if time.monotonic() >= deadline:
            break

        attempt += 1
        log(
            "download-folder",
            "Retrying folder load in {retry_seconds}s: {target_url}",
            retry_seconds=FOLDER_LOAD_RETRY_INTERVAL_MS // 1000,
            target_url=target_url,
        )
        _sleep_before_retry(page, FOLDER_LOAD_RETRY_INTERVAL_MS)

    raise RuntimeError(
        "Failed to load folder after retries "
        f"({FOLDER_LOAD_RETRY_TIMEOUT_MS // 1000}s limit): {last_error}"
    )


class FolderListingMismatchError(RuntimeError):
    """The page listed another folder's contents; retried like a load miss."""


def listing_belongs_to(target_url: str, entries: RemoteEntries) -> bool:
    """Whether every listed subfolder sits directly under target_url.

    IDrive's own anchors give each subfolder the folder's URL plus one segment,
    so a listing that fails this is another folder's. Files carry no URL, so a
    listing with no subfolders cannot be checked this way.
    """
    return all(
        is_direct_child_url(target_url, folder.href) for folder in entries.folders
    )


def _parent_is_large(downloads_dir: Path, target_url: str) -> bool:
    """Whether the cached listing of target_url's parent has many entries."""
    parent_url = normalized_folder_url(target_url).rsplit("/", 1)[0]
    cached = load_folder_entries_cache(downloads_dir, parent_url)
    if cached is None:
        return False
    entries = cached.entries
    return len(entries.files) + len(entries.folders) > LARGE_PARENT_ENTRY_COUNT


def load_folder_entries_with_retry(
    page: Page,
    *,
    downloads_dir: Path,
    target_url: str,
    timeout_ms: int,
    allow_interactive_login: bool,
    expected_folder_name: str | None,
    use_folder_cache: bool,
) -> RemoteEntries:
    if use_folder_cache:
        cached = load_folder_entries_cache(downloads_dir, target_url)
        if cached is not None and not listing_belongs_to(target_url, cached.entries):
            # A listing whose subfolders are not under this folder is another
            # folder's (usually the parent's), cached by an earlier load that
            # was never checked. Using it would queue the parent's folders again
            # under this one, nesting the tree inside itself.
            log(
                "download-folder",
                "Ignoring cached folder entries that belong to another folder: {target_url}",
                target_url=target_url,
            )
            cached = None
        if cached is not None:
            cached_entries = cached.entries
            if cached_entries.files or cached_entries.folders:
                cached_entries = normalize_remote_entries_hrefs(cached_entries)
                log(
                    "download-folder",
                    "Using cached folder entries: {target_url} ({files_count} file(s), {folders_count} folder(s))",
                    target_url=target_url,
                    files_count=len(cached_entries.files),
                    folders_count=len(cached_entries.folders),
                )
                return cached_entries
            if cached.confirmed_empty:
                log(
                    "download-folder",
                    "Using cached confirmed-empty folder: {target_url}",
                    target_url=target_url,
                )
                return cached_entries
            log(
                "download-folder",
                "Ignoring untrusted empty cache and reloading: {target_url}",
                target_url=target_url,
            )

    deadline = time.monotonic() + (FOLDER_LOAD_RETRY_TIMEOUT_MS / 1000)
    last_error: Exception = RuntimeError("Folder entries retry exhausted")
    attempt = 1
    timeout_failures = 0
    mismatched_listings = 0
    fresh_parent = _parent_is_large(downloads_dir, target_url)

    while True:
        try:
            _load_folder_with_retry(
                page,
                target_url=target_url,
                timeout_ms=timeout_ms,
                allow_interactive_login=allow_interactive_login,
                expected_folder_name=expected_folder_name,
                fresh_parent=fresh_parent,
            )
            entries = normalize_remote_entries_hrefs(
                _evaluate_current_folder_entries(page)
            )
            log(
                "download-folder",
                "Folder entries attempt {attempt}: found {files_count} file(s), {folders_count} folder(s)",
                attempt=attempt,
                files_count=len(entries.files),
                folders_count=len(entries.folders),
            )
            if not listing_belongs_to(target_url, entries):
                mismatched_listings += 1
                if mismatched_listings >= FOLDER_UNAVAILABLE_RETRY_LIMIT:
                    raise FolderUnavailableError(
                        "The page kept showing another folder's contents "
                        f"(subfolders not under {target_url})"
                    )
                raise FolderListingMismatchError(
                    f"Listed subfolders are not under {target_url}: the page shows "
                    "another folder"
                )
            if not entries.files and not entries.folders:
                log("download-folder", "Folder entries are empty after loader settled")

            write_folder_entries_cache(downloads_dir, target_url, entries)

            return entries
        except FolderUnavailableError, BrowserHungError:
            # Both are already-decided outcomes: _load_folder_with_retry exhausted its
            # quick retries on a folder IDrive will not open, or the page/browser stopped
            # responding. Neither is helped by spending this outer window on it, so
            # propagate — the caller skips the folder, or recycles the browser.
            raise
        except Exception as error:
            last_error = error
            if _is_load_timeout(error):
                timeout_failures += 1
            log(
                "download-folder",
                "Folder entries attempt {attempt} failed: {error}",
                attempt=attempt,
                error=error,
            )

        _abort_if_browser_closed(page, last_error)
        _abort_if_browser_hung(timeout_failures, target_url, last_error)

        if time.monotonic() >= deadline:
            break

        attempt += 1
        log(
            "download-folder",
            "Retrying folder entries in {retry_seconds}s: {target_url}",
            retry_seconds=FOLDER_LOAD_RETRY_INTERVAL_MS // 1000,
            target_url=target_url,
        )
        _sleep_before_retry(page, FOLDER_LOAD_RETRY_INTERVAL_MS)

    raise RuntimeError(
        "Failed to extract folder entries after retries "
        f"({FOLDER_LOAD_RETRY_TIMEOUT_MS // 1000}s limit): {last_error}"
    )


def ensure_folder_loaded_for_download(
    page: Page,
    *,
    target_url: str,
    timeout_ms: int,
    allow_interactive_login: bool,
    expected_folder_name: str | None,
) -> None:
    _load_folder_with_retry(
        page,
        target_url=target_url,
        timeout_ms=timeout_ms,
        allow_interactive_login=allow_interactive_login,
        expected_folder_name=expected_folder_name,
    )


def _looks_like_download_tab(url: str) -> bool:
    # Deliberately narrow: only reap tabs that clearly point at the download
    # endpoint (a lingering error page such as {"desc":"INVALID PATH"}). Never
    # touch about:blank or unknown tabs — in an attached real browser those may be
    # the user's own, and closing the wrong one can take the run's page down.
    return DOWNLOAD_ARTIFACT_URL_MARKER in url


def _close_leftover_download_tabs(context: BrowserContext, *, keep: Page) -> None:
    # Reap EVERY download-artifact tab (except the crawl page), not just ones opened
    # during the current download. A rejected path (INVALID PATH etc.) leaves a tab
    # showing the JSON error; if it is not caught on this sweep (its URL may not have
    # committed yet), it must still be reaped on a later one. The old "only new tabs"
    # rule left such tabs stranded across downloads, so they accumulated over a long
    # run and eventually destabilized the browser. A tab whose URL points at the
    # download endpoint is always our artifact, never the user's own tab, so closing
    # it regardless of when it opened is safe.
    #
    # Cleanup must never raise: a failure here would mask the real download error or
    # crash an otherwise healthy run, so swallow everything and just log.
    try:
        for tab in list(context.pages):
            if tab is keep:
                continue
            # Never close the last remaining tab; doing so can quit an attached
            # browser out from under the run.
            if len(context.pages) <= 1:
                break
            try:
                if tab.is_closed():
                    continue
                url = tab.url
            except PlaywrightError:
                continue
            if not _looks_like_download_tab(url):
                continue
            try:
                tab.close()
                log("download-folder", "Closed leftover download tab: {url}", url=url)
            except PlaywrightError as error:
                log(
                    "download-folder",
                    "Failed to close leftover download tab ({url}): {error}",
                    url=url,
                    error=error,
                )
    except Exception as error:
        log(
            "download-folder",
            "Skipped leftover download tab cleanup: {error}",
            error=error,
        )


def _wait_for_download_start(page: Page, started: list[Download]) -> Download:
    """Wait for the triggered download, stopping as soon as IDrive asks for 2FA.

    A download click can make IDrive check the IP address and send a 2FA code
    instead of downloading. Waiting out the full timeout would only delay the
    stop, so each poll checks for that first.
    """
    for _ in range(DOWNLOAD_START_TIMEOUT_MS // DOWNLOAD_START_POLL_MS):
        if started:
            return started[0]
        raise_if_signed_out(page)
        page.wait_for_timeout(DOWNLOAD_START_POLL_MS)
    if started:
        return started[0]
    raise_if_signed_out(page)
    raise PlaywrightTimeoutError(
        f"Download did not start within {DOWNLOAD_START_TIMEOUT_MS}ms"
    )


def download_one_file(
    page: Page,
    remote_file: RemoteFile,
    staging_dir: Path,
    cooldown_ms: int,
) -> Path:
    script = _load_js_asset("trigger_file_download.js")
    log(
        "download-folder",
        "Starting download: {file_name}",
        file_name=remote_file.file_name,
    )

    context = page.context
    started: list[Download] = []

    def on_download(download: Download) -> None:
        started.append(download)

    page.on("download", on_download)
    try:
        trigger_result: object = page.evaluate(
            script,
            {
                "fileName": remote_file.file_name,
                "rowIndex": remote_file.row_index,
                "cooldownMs": cooldown_ms,
            },
        )
        _ensure_trigger_result(trigger_result, remote_file.file_name)
        download = _wait_for_download_start(page, started)
    except AuthenticationRequiredError:
        _close_leftover_download_tabs(context, keep=page)
        raise
    except PlaywrightTimeoutError as error:
        _close_leftover_download_tabs(context, keep=page)
        raise RuntimeError(
            "Timed out waiting for browser download to start: "
            f"{remote_file.file_name}. IDrive may still have a stale or blocked "
            "download in progress from a previous interrupted run."
        ) from error
    except PlaywrightError as error:
        _close_leftover_download_tabs(context, keep=page)
        if _page_is_closed(page):
            raise BrowserClosedError(
                "Browser was closed mid-download while downloading "
                f"{remote_file.file_name}; aborting the run."
            ) from error
        raise RuntimeError(
            f"Download canceled by browser/session: {remote_file.file_name} ({error})"
        ) from error
    except Exception:
        # A trigger failure (e.g. the file row was never found) usually leaves no
        # download tab open, but close defensively so no stray tab survives.
        _close_leftover_download_tabs(context, keep=page)
        raise
    finally:
        page.remove_listener("download", on_download)

    failure = download.failure()
    if failure is not None:
        _close_leftover_download_tabs(context, keep=page)
        raise RuntimeError(f"Download failed: {remote_file.file_name} ({failure})")

    # Stage first: _stage_download_on_volume blocks on download.path() until the
    # artifact is fully written, so the download-carrying tab is done by the time
    # we sweep any leftover tabs.
    staged_path = _stage_download_on_volume(download, staging_dir, remote_file)
    _close_leftover_download_tabs(context, keep=page)
    log(
        "download-folder",
        "Staged download complete: {file_name} -> {staged_path}",
        file_name=remote_file.file_name,
        staged_path=staged_path,
    )
    return staged_path


def _stage_download_on_volume(
    download: Download, staging_dir: Path, remote_file: RemoteFile
) -> Path:
    # For an owned local browser, Playwright already wrote the artifact into the
    # configured downloads_path (staging_dir, on the destination volume), so we
    # hand back that path directly and let the caller rename it into place: one
    # write, one antivirus scan, no copy. download.path() is unavailable over a
    # CDP connection, so there we fall back to streaming a copy onto the staging
    # volume; the subsequent rename to the final name is still same-volume.
    try:
        return Path(download.path())
    except PlaywrightError:
        staged_path = staging_dir / download.suggested_filename
        try:
            download.save_as(str(staged_path))
        except PlaywrightError as error:
            raise RuntimeError(
                f"Failed saving download: {remote_file.file_name} ({error})"
            ) from error
        return staged_path
