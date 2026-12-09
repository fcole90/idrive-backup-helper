from collections.abc import Callable
from typing import cast

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Response

from idrive_backup_helper.browser.web_trust import (
    forget_web_trust_problem,
    watch_web_trust,
    web_trust_problem,
)

BASE = "https://www.idrive.com/idrive/home/trusted"


class FakeResponse:
    def __init__(self, url: str, body: str | None) -> None:
        self.url = url
        self._body = body

    def text(self) -> str:
        if self._body is None:
            raise PlaywrightError("Response body is unavailable")
        return self._body


class FakeContext:
    def __init__(self) -> None:
        self.handlers: list[Callable[[Response], None]] = []

    def on(self, _event: str, handler: Callable[[Response], None]) -> None:
        self.handlers.append(handler)

    def receive(self, url: str, body: str | None) -> None:
        for handler in self.handlers:
            handler(cast(Response, FakeResponse(url, body)))


def _watched() -> tuple[FakeContext, BrowserContext]:
    fake = FakeContext()
    context = cast(BrowserContext, fake)
    watch_web_trust(context)
    return fake, context


def test_no_trust_traffic_is_no_problem() -> None:
    fake, context = _watched()
    fake.receive("https://www.idrive.com/idrive/home/device/folder", "<html>")

    assert web_trust_problem(context) is None
    assert web_trust_problem(None) is None


def test_trusted_ip_is_no_problem() -> None:
    fake, context = _watched()
    fake.receive(
        f"{BASE}/checkWEBip", '{"message":"SUCCESS","desc":{"is_trusted":true}}'
    )

    assert web_trust_problem(context) is None


def test_untrusted_ip_asks_for_2fa_without_leaving_the_page() -> None:
    fake, context = _watched()
    fake.receive(
        f"{BASE}/checkWEBip", '{"message":"ERROR","desc":{"is_trusted":false}}'
    )

    assert web_trust_problem(context) == "untrusted-ip"


def test_a_code_request_stops_the_run_even_when_it_went_through() -> None:
    fake, context = _watched()
    fake.receive(f"{BASE}/sendWEBOTP", "SUCCESS")

    assert web_trust_problem(context) == "untrusted-ip"


def test_a_rate_limited_code_request_is_the_otp_limit() -> None:
    fake, context = _watched()
    fake.receive(
        f"{BASE}/checkWEBip", '{"message":"ERROR","desc":{"is_trusted":false}}'
    )
    fake.receive(f"{BASE}/sendWEBOTP", "RATE_LIMITER_BLOCKED")

    assert web_trust_problem(context) == "otp-limit"


def test_an_unreadable_code_response_still_counts_as_a_code_request() -> None:
    fake, context = _watched()
    fake.receive(f"{BASE}/sendWEBOTP", None)

    assert web_trust_problem(context) == "untrusted-ip"


def test_watching_twice_records_once_and_forget_clears() -> None:
    fake, context = _watched()
    watch_web_trust(context)
    assert len(fake.handlers) == 1

    fake.receive(f"{BASE}/sendWEBOTP", "SUCCESS")
    forget_web_trust_problem(context)

    assert web_trust_problem(context) is None


def test_a_code_request_stays_until_forgotten() -> None:
    # When IDrive runs the trust check again is not known, so a later "trusted"
    # answer must not quietly undo a code request.
    fake, context = _watched()
    fake.receive(f"{BASE}/sendWEBOTP", "SUCCESS")
    fake.receive(
        f"{BASE}/checkWEBip", '{"message":"SUCCESS","desc":{"is_trusted":true}}'
    )

    assert web_trust_problem(context) == "untrusted-ip"
