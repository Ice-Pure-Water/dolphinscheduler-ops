"""Endpoint validation and redirect policy shared by DolphinScheduler clients."""

import ipaddress
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

_TRUSTED_V4 = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
))
_TRUSTED_V6 = tuple(ipaddress.ip_network(value) for value in (
    "::1/128", "fc00::/7", "fe80::/10",
))


def _trusted_intranet_host(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")
    networks = _TRUSTED_V4 if address.version == 4 else _TRUSTED_V6
    return any(address in network for network in networks)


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
    trusted_intranet = _trusted_intranet_host(parsed.hostname.lower())
    if not offline and parsed.scheme == "http" and not trusted_intranet:
        raise ValueError(f"HTTPS required for remote DS credentials: {url}")
    return url.rstrip("/")
