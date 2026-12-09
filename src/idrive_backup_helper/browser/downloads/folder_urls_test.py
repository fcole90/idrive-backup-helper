import pytest

from idrive_backup_helper.browser.downloads.folder_urls import (
    expected_name_from_url,
    is_direct_child_url,
)

HOME = "https://www.idrive.com/idrive/home"


@pytest.mark.parametrize(
    ("parent", "child", "expected"),
    [
        (f"{HOME}/dev/F/a/", f"{HOME}/dev/F/a/b", True),
        (f"{HOME}/dev/F/a", f"{HOME}/dev/F/a/My%20Docs", True),
        # A real subfolder may share its parent's name.
        (f"{HOME}/dev/F/a", f"{HOME}/dev/F/a/a", True),
        # A sibling: the parent's listing, not this folder's.
        (f"{HOME}/dev/F/a/", f"{HOME}/dev/F/b", False),
        (f"{HOME}/dev/F/a", f"{HOME}/dev/F/a", False),
        (f"{HOME}/dev/F/a", f"{HOME}/dev/F/a/b/c", False),
        (f"{HOME}/dev/F/a", f"{HOME}/dev/F/ab", False),
    ],
)
def test_is_direct_child_url(parent: str, child: str, expected: bool) -> None:
    assert is_direct_child_url(parent, child) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{HOME}/DEV_D0178/F/cities/diskcache/", "diskcache"),
        (f"{HOME}/DEV_D0178/F/My%20Docs", "My Docs"),
        # Device and drive levels are not checked by name.
        (f"{HOME}/DEV_D0178/F", None),
        (f"{HOME}/DEV_D0178", None),
        ("https://example.com/a/b/c", None),
    ],
)
def test_expected_name_from_url(url: str, expected: str | None) -> None:
    assert expected_name_from_url(url) == expected
