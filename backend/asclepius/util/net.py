"""Checks for admin-configured outbound URLs (provider base URLs, OCR
servers, OIDC issuer).

Private and loopback addresses stay allowed on purpose: Ollama, vLLM and
remote Tesseract normally run on the LAN or on the Docker host. What is
refused is what an outbound request never has a reason to reach: cloud
metadata endpoints, link-local, multicast, unspecified and reserved
addresses, and any scheme other than http/https.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

_BLOCKED_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
# Metadata services that do not live in 169.254.0.0/16.
_BLOCKED_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud
        ipaddress.ip_address("fd00:ec2::254"),  # AWS IPv6 IMDS
    }
)


class UnsafeUrlError(ValueError):
    """The URL may not be used for an outbound request."""


def _blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip in _BLOCKED_ADDRESSES
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def validate_outbound_url(url: str | None, *, field: str = "URL") -> str:
    """Return ``url`` stripped, or raise :class:`UnsafeUrlError`.

    An empty value is accepted (the caller falls back to a default).
    Only literal hosts are checked here so that saving settings never
    depends on DNS; :func:`assert_url_resolves_safely` covers names.
    """
    value = (url or "").strip()
    if not value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        raise UnsafeUrlError(f"{field} is not a valid URL")
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeUrlError(f"{field} must start with http:// or https://")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeUrlError(f"{field} has no host")
    if parts.username or parts.password:
        raise UnsafeUrlError(f"{field} must not carry credentials")
    if host in _BLOCKED_HOSTNAMES:
        raise UnsafeUrlError(f"{field} points at a cloud metadata service")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return value
    if _blocked_ip(ip):
        raise UnsafeUrlError(f"{field} points at a link-local, metadata or reserved address")
    return value


async def assert_url_resolves_safely(url: str | None, *, field: str = "URL") -> None:
    """Validate ``url`` and every address its host resolves to.

    Used right before a connectivity test sends a request, so a hostname
    that resolves to a metadata address is refused as well. A name that
    does not resolve is left to the HTTP client to report.
    """
    value = validate_outbound_url(url, field=field)
    if not value:
        return
    parts = urlsplit(value)
    host = parts.hostname or ""
    try:
        ipaddress.ip_address(host)
        return  # literal, already checked
    except ValueError:
        pass
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except ValueError:
            continue
        if _blocked_ip(ip):
            raise UnsafeUrlError(f"{field} resolves to a link-local, metadata or reserved address")


def same_url(a: str | None, b: str | None) -> bool:
    """Compare two configured URLs, ignoring case of scheme/host and a trailing slash."""

    def norm(u: str | None) -> str:
        v = (u or "").strip().rstrip("/")
        if not v:
            return ""
        try:
            p = urlsplit(v)
        except ValueError:
            return v
        return p._replace(scheme=p.scheme.lower(), netloc=p.netloc.lower()).geturl()

    return norm(a) == norm(b)
