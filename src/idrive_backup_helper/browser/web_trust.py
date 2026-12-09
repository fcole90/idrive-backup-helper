"""Watch IDrive's IP-trust check, which asks for 2FA without leaving the page.

When a file download is triggered, the IDrive web app may call
`trusted/checkWEBip` (how often is not known). If the browser's IP address is not one IDrive trusts (a
VPN, a new network), it gets `is_trusted: false`, calls `trusted/sendWEBOTP` to
send a 2FA code, and shows a banner instead of downloading. That repeats on
every download attempt, so a run that keeps going sends code after code until
IDrive blocks it with `RATE_LIMITER_BLOCKED`. Nothing on the page or in
its URL says so, so this module listens to those responses instead.
"""

import json
from dataclasses import dataclass
from typing import Literal, cast
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Response

TRUST_CHECK_PATH = "/trusted/checkWEBip"
OTP_SEND_PATH = "/trusted/sendWEBOTP"
OTP_RATE_LIMITED = "RATE_LIMITER_BLOCKED"
WebTrustProblem = Literal["otp-limit", "untrusted-ip"]


@dataclass
class _TrustState:
    last_check: Response | None = None
    otp_send: Response | None = None


_states: WeakKeyDictionary[BrowserContext, _TrustState] = WeakKeyDictionary()


def watch_web_trust(context: BrowserContext) -> None:
    """Record IDrive's trust responses for every page of the context. Idempotent."""
    if context in _states:
        return
    state = _TrustState()
    _states[context] = state
    context.on("response", lambda response: _record(state, response))


def _record(state: _TrustState, response: Response) -> None:
    # Only remember the response here: reading a body inside a sync event
    # handler can deadlock, so bodies are read later, on demand.
    path = urlparse(response.url).path
    if path.endswith(OTP_SEND_PATH):
        state.otp_send = response
    elif path.endswith(TRUST_CHECK_PATH):
        state.last_check = response


def web_trust_problem(context: BrowserContext | None) -> WebTrustProblem | None:
    """A 2FA code request, or an "untrusted" IP check, seen since the last
    `forget_web_trust_problem`. Nothing clears it on its own: when IDrive runs
    the check again is not known, so a request stays until a person deals with
    it."""
    state = _states.get(context) if context is not None else None
    if state is None:
        return None
    if state.otp_send is not None:
        if OTP_RATE_LIMITED in _text(state.otp_send):
            return "otp-limit"
        return "untrusted-ip"
    if state.last_check is not None and _is_trusted(_text(state.last_check)) is False:
        return "untrusted-ip"
    return None


def forget_web_trust_problem(context: BrowserContext | None) -> None:
    """Clear what was seen, once a person has dealt with it in the window."""
    state = _states.get(context) if context is not None else None
    if state is not None:
        state.last_check = None
        state.otp_send = None


def _text(response: Response) -> str:
    try:
        return response.text()
    except PlaywrightError:
        return ""


def _is_trusted(body: str) -> bool | None:
    """The check's `is_trusted` value, or None when the body says neither."""
    try:
        parsed: object = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    desc = cast(dict[str, object], parsed).get("desc")
    if not isinstance(desc, dict):
        return None
    trusted = cast(dict[str, object], desc).get("is_trusted")
    return trusted if isinstance(trusted, bool) else None
