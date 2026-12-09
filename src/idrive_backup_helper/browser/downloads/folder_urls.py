from urllib.parse import parse_qsl, unquote, urlparse, urlunparse

IDRIVE_HOME_PATH = "/idrive/home"
IDRIVE_HOST_NAMES = {"idrive.com", "www.idrive.com"}


def is_idrive_url(url: str) -> bool:
    parsed_url = urlparse(url)
    host_name = parsed_url.hostname
    return host_name is not None and host_name.lower() in IDRIVE_HOST_NAMES


def normalized_folder_url(url: str) -> str:
    parsed_url = urlparse(url)
    path = unquote(parsed_url.path).rstrip("/")
    query = ""
    if not (is_idrive_url(url) and path.startswith(IDRIVE_HOME_PATH)):
        query_pairs = sorted(parse_qsl(parsed_url.query, keep_blank_values=True))
        query = "&".join(f"{key}={value}" for key, value in query_pairs)
    return urlunparse(
        (
            parsed_url.scheme.lower(),
            parsed_url.netloc.lower(),
            path,
            "",
            query,
            "",
        )
    )


def is_direct_child_url(parent_url: str, child_url: str) -> bool:
    """Whether child_url is exactly one path segment below parent_url."""
    parent = normalized_folder_url(parent_url)
    child = normalized_folder_url(child_url)
    if not child.startswith(parent + "/"):
        return False
    rest = child[len(parent) + 1 :]
    return bool(rest) and "/" not in rest


def expected_name_from_url(url: str) -> str | None:
    """The folder name a folder URL ends with, when it is safe to check.

    Only from the third segment under /idrive/home onward: the first is the
    device (its URL part carries an ID suffix the page does not show) and the
    second the drive, whose breadcrumb title is not known to match.
    """
    if not is_idrive_url(url):
        return None
    path = unquote(urlparse(url).path)
    if not path.startswith(IDRIVE_HOME_PATH + "/"):
        return None
    parts = [part for part in path[len(IDRIVE_HOME_PATH) :].split("/") if part]
    return parts[-1] if len(parts) >= 3 else None
