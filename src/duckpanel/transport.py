import gzip
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def should_retry(url: str, body: bytes, timeout: float) -> bool:
    try:
        request = Request(
            url,
            data=gzip.compress(body, mtime=0),
            headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"},
        )
        with build_opener(NoRedirect).open(request, timeout=timeout) as response:
            status = response.status
    except HTTPError as error:
        status = error.code
        error.close()
    except (OSError, HTTPException, ValueError, OverflowError):
        return True
    return bool(status == 429 or 500 <= status < 600)
