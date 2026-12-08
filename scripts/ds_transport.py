"""Endpoint validation and redirect policy shared by DolphinScheduler clients."""

from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(*handlers):
    return build_opener(ProxyHandler({}), NoRedirect(), *handlers)


def validate_endpoint(url: str, *, offline: bool = False) -> str:
    if not isinstance(url, str):
        raise TypeError("DS_URL must be a string")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in url
        or "#" in url
        or "\\" in url
        or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        raise ValueError("DS_URL must be a credential-free DS service root")
    _ = parsed.port
    if (
        not offline
        and parsed.scheme == "http"
        and parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
    ):
        raise ValueError(f"HTTPS required for remote DS credentials: {url}")
    return url.rstrip("/")
