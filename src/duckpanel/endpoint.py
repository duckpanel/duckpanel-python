from collections.abc import Callable
from urllib.parse import urlsplit

DEFAULT_ENDPOINT = "https://ingest.duckpanel.io"


def resolve_endpoint(
    value: object = None, warn: Callable[[str], None] | None = None
) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_ENDPOINT
    if isinstance(value, str) and not any(
        c in "?#\\" or c.isspace() or not c.isprintable() for c in value
    ):
        try:
            url = urlsplit(value)
            if url.scheme in ("http", "https") and url.hostname:
                _ = url.port  # Validate the port range and syntax.
                return value.rstrip("/")
        except ValueError:
            pass
    if warn:
        warn(
            "duckpanel: invalid endpoint; expected an http(s) base URL without query or fragment"
        )
    return None
