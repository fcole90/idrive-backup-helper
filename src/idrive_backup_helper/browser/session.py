import sys
from pathlib import Path
from typing import Literal

from playwright.sync_api import Error as PlaywrightError, Page

from idrive_backup_helper.browser.engine import (
    BrowserConfig,
    BrowserEngine,
    DEFAULT_BROWSER_DEBUG_URL,
)
from idrive_backup_helper.browser.web_trust import (
    forget_web_trust_problem,
    web_trust_problem,
)
from idrive_backup_helper.runlog.console import log

DEFAULT_AUTH_URL = "https://www.idrive.com/idrive/login/loginForm"
DEFAULT_BROWSE_URL = "https://www.idrive.com/idrive/home"


# IDrive shows its messages in `.info_block` boxes (`.error_msg`,
# `.error_upmsg`, `#info_blk`) that stay in the page and hide again after a
# second or two, so a box's text being in the DOM proves nothing: only a
# visible one does.
OTP_LIMIT_TEXT = "exceeded the maximum count for receiving OTP"
SignInProblem = Literal["otp-limit", "untrusted-ip", "signed-out"]


class AuthenticationRequiredError(RuntimeError):
    """IDrive wants a new sign-in. Retrying cannot fix this, and every retry
    that reaches the 2FA page can make IDrive send another code, so the run
    stops instead."""


def requires_login(url: str) -> bool:
    lowered_url = url.lower()
    return "/login/" in lowered_url or "loginform" in lowered_url


def sign_in_problem(page: Page) -> SignInProblem | None:
    """Whether IDrive wants a new sign-in or a 2FA code before going on.

    - A 2FA request seen in the network traffic (`web_trust`): IDrive asks for
      a code without leaving the folder view.
    - A visible OTP-limit banner. IDrive keeps hidden message boxes in its
      pages, so only a visible one counts.
    - A login URL.

    A page that cannot be read reports nothing: the caller's own error handling
    covers a dead page.
    """
    try:
        trust_problem = web_trust_problem(page.context)
        if trust_problem is not None:
            return trust_problem
        otp_banner = page.locator(".info_block:visible", has_text=OTP_LIMIT_TEXT)
        if otp_banner.count() > 0:
            return "otp-limit"
        if requires_login(page.url):
            return "signed-out"
    except PlaywrightError:
        return None
    return None


def authentication_error(problem: SignInProblem) -> AuthenticationRequiredError:
    if problem == "otp-limit":
        return AuthenticationRequiredError(
            "IDrive asked for a 2FA code and has hit its limit on sending them "
            "(the maximum count for receiving OTP). This happens when IDrive does "
            "not trust this network's IP address, for example when a VPN is on. "
            "Turn the VPN off if one is on. Otherwise wait 24 hours or contact "
            "IDrive support, then run again. Do not retry before then: each "
            "attempt can count against the limit."
        )
    if problem == "untrusted-ip":
        return AuthenticationRequiredError(
            "IDrive does not trust this network's IP address (for example a VPN "
            "is on, or the network changed), so it asks for a 2FA code on every "
            "page load. Turn the VPN off, or open `uv run main browse` and enter "
            "the code once, then run again."
        )
    return AuthenticationRequiredError(
        "IDrive signed this browser out. Sign in with `uv run main auth` "
        "(or `uv run main browse`), then run again. If IDrive says you exceeded "
        "the maximum count for receiving OTP, wait 24 hours before signing in: "
        "each attempt can count against that limit."
    )


def raise_if_signed_out(page: Page) -> None:
    problem = sign_in_problem(page)
    if problem is not None:
        raise authentication_error(problem)


def ensure_authenticated_page(
    page: Page,
    *,
    target_url: str,
    allow_interactive_login: bool,
) -> None:
    problem = sign_in_problem(page)
    if problem is None:
        return

    log(
        "browser-session",
        "IDrive sign-in required ({problem}); current page is: {page_url}",
        problem=problem,
        page_url=page.url,
    )
    # Waiting for Enter only works with a person at a terminal. An unattended
    # run (no TTY) would wait forever, looking stuck, so it stops instead.
    # The OTP limit cannot be solved in the window at all.
    if problem == "otp-limit" or not allow_interactive_login or not sys.stdin.isatty():
        raise authentication_error(problem)

    input(
        "IDrive needs login/2FA in this browser window. Complete it there, "
        "then press Enter here to continue: "
    )
    forget_web_trust_problem(page.context)

    if sign_in_problem(page) is not None:
        log(
            "browser-session",
            "Still on login page after prompt; navigating back to target: {target_url}",
            target_url=target_url,
        )
        page.goto(target_url, wait_until="domcontentloaded")

    problem = sign_in_problem(page)
    if problem is not None:
        raise authentication_error(problem)


def login_and_save_state(
    profile_dir: Path,
    downloads_dir: Path,
    start_url: str = DEFAULT_AUTH_URL,
    browser_debug_url: str = DEFAULT_BROWSER_DEBUG_URL,
) -> None:
    open_authenticated_browser(
        profile_dir=profile_dir,
        downloads_dir=downloads_dir,
        start_url=start_url,
        browser_debug_url=browser_debug_url,
    )


def open_authenticated_browser(
    profile_dir: Path,
    downloads_dir: Path,
    start_url: str = DEFAULT_BROWSE_URL,
    browser_debug_url: str = DEFAULT_BROWSER_DEBUG_URL,
) -> None:
    config = BrowserConfig(
        profile_dir=profile_dir,
        staging_dir=downloads_dir,
        headless=False,
        timeout_ms=120_000,
        browser_debug_url=browser_debug_url,
    )

    with BrowserEngine(config) as engine:
        page = engine.current_page_or_new_page()
        log(
            "browser-session", "Navigating browser to: {start_url}", start_url=start_url
        )
        page.goto(start_url, wait_until="domcontentloaded")
