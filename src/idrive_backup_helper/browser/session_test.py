from typing import cast

import pytest
from playwright.sync_api import Error as PlaywrightError, Page

from idrive_backup_helper.browser import session
from idrive_backup_helper.browser.session import (
    AuthenticationRequiredError,
    ensure_authenticated_page,
    requires_login,
    sign_in_problem,
)

APP_URL = "https://www.idrive.com/idrive/home/device/folder"


class FakeCount:
    def __init__(self, count: int) -> None:
        self._count = count

    def count(self) -> int:
        return self._count


class FakeSignInPage:
    def __init__(self, url: str = APP_URL, *, otp_banner: bool = False) -> None:
        self.url = url
        self.context = None
        self._otp_banner = otp_banner

    def locator(self, selector: str, **_kwargs: object) -> FakeCount:
        assert "info_block" in selector
        return FakeCount(1 if self._otp_banner else 0)


class FakeDeadPage(FakeSignInPage):
    def locator(self, selector: str, **_kwargs: object) -> FakeCount:
        raise PlaywrightError("Target page, context or browser has been closed")


def test_requires_login_detects_login_form_url() -> None:
    assert requires_login("https://www.idrive.com/idrive/login/loginForm") is True


def test_requires_login_detects_login_path_case_insensitively() -> None:
    assert requires_login("https://www.idrive.com/IDrive/Login/step2") is True


def test_requires_login_ignores_home_url() -> None:
    assert requires_login("https://www.idrive.com/idrive/home") is False


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (FakeSignInPage(), None),
        (FakeSignInPage("https://www.idrive.com/idrive/login/loginForm"), "signed-out"),
        # The banner shows on the folder view after a download click.
        (FakeSignInPage(otp_banner=True), "otp-limit"),
        (FakeDeadPage(), None),
    ],
)
def test_sign_in_problem_reads_the_banner_and_the_url(
    page: FakeSignInPage, expected: str | None
) -> None:
    assert sign_in_problem(cast(Page, page)) == expected


def test_unattended_run_stops_instead_of_waiting_for_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With no terminal, input() would wait forever and the run would look stuck.
    monkeypatch.setattr(session.sys.stdin, "isatty", lambda: False)

    def no_input(_prompt: str) -> str:
        raise AssertionError("must not wait for Enter")

    monkeypatch.setattr("builtins.input", no_input)

    with pytest.raises(AuthenticationRequiredError, match="uv run main auth"):
        ensure_authenticated_page(
            cast(Page, FakeSignInPage("https://www.idrive.com/idrive/login/loginForm")),
            target_url=APP_URL,
            allow_interactive_login=True,
        )


def test_otp_limit_stops_even_at_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session.sys.stdin, "isatty", lambda: True)

    def no_input(_prompt: str) -> str:
        raise AssertionError("must not wait for Enter")

    monkeypatch.setattr("builtins.input", no_input)

    with pytest.raises(AuthenticationRequiredError, match="24 hours"):
        ensure_authenticated_page(
            cast(Page, FakeSignInPage(otp_banner=True)),
            target_url=APP_URL,
            allow_interactive_login=True,
        )
