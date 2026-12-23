import re

_ID = re.compile(
    r"[0-9]+"
    r"|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"|(?=.*[0-9])[0-9a-f]{12,}"
    r"|(?=.*[0-9])[a-z0-9_-]{16,}",
    re.ASCII | re.IGNORECASE,
)


def route_name(route: str) -> str:
    path = route.partition("?")[0].partition("#")[0] or "/"
    return "/".join("*" if _ID.fullmatch(part) else part for part in path.split("/"))
