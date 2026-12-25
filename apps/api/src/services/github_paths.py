"""URL helpers for GitHub REST calls."""
import re
from urllib.parse import quote


def web_base(api_base: str) -> str:
    """GitHub's people-facing web origin, derived from the configured API base.

    OAuth authorize/token endpoints and the App-manifest form live on the web host, not the API host. Three
    shapes are known:

    * ``https://api.github.com`` → ``https://github.com`` (GitHub.com)
    * ``https://<host>/api/v3`` → ``https://<host>`` (GitHub Enterprise Server, trailing slash optional)
    * ``https://api.<sub>.ghe.com`` → ``https://<sub>.ghe.com`` (GitHub Enterprise Cloud with data residency,
      where the API is on ``api.<sub>.ghe.com`` but people use ``<sub>.ghe.com``)

    Anything else is returned unchanged (``.rstrip("/")`` applied), as before."""
    base = api_base.rstrip("/")
    if base == "https://api.github.com":
        return "https://github.com"
    enterprise_server = re.sub(r"/api/v3$", "", base)  # https://host/api/v3 -> https://host
    if enterprise_server != base:
        return enterprise_server
    # The subdomain is a DNS label: only letters, digits and hyphens, so a base whose path merely ends in
    # `.ghe.com` (e.g. https://api.internal/proxy.ghe.com) falls through to "unchanged" rather than matching.
    return re.sub(r"^https://api\.([A-Za-z0-9-]+\.ghe\.com)$", r"https://\1", base)


def quote_branch(branch: str, safe: str = "") -> str:
    """Percent-encode a branch name for use as a path segment.

    Git allows ``#``, ``?`` and ``%`` in branch names; unquoted they start a fragment/query or a bogus
    escape, so the request goes to a different URL. ``/`` is encoded too (``safe=""``) because the
    ``/branches/{branch}`` endpoints take the whole name as one segment; pass ``safe="/"`` where the name
    is a ref suffix (``git/ref/heads/...``), which keeps its slashes.
    """
    return quote(branch, safe=safe)


def quote_path(path: str) -> str:
    """Percent-encode a repository file path for the ``/contents/{path}`` endpoints, keeping its slashes.

    A file name may contain ``#``, ``?`` or ``%``; unquoted, the request goes to a different URL (a ``#``
    cuts the path, so GitHub answers for the directory)."""
    return quote(path, safe="/")
