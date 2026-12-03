"""Audit logging service — records user actions for compliance and debugging."""

import json
import logging

import aiosqlite
from fastapi import Request

logger = logging.getLogger(__name__)


async def audit_log(
    db: aiosqlite.Connection,
    user_id: int | None,
    action: str,
    resource_type: str | None = None,
    resource_id: int | None = None,
    details: dict | None = None,
    ip_address: str | None = None,
) -> None:
    """Record an audit log entry."""
    try:
        details_json = json.dumps(details) if details else None
        await db.execute(
            """INSERT INTO audit_log (user_id, action, resource_type, resource_id, details, ip_address)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, action, resource_type, resource_id, details_json, ip_address),
        )
        await db.commit()
    except Exception:
        logger.warning("Failed to write audit log entry: %s", action, exc_info=True)


def client_ip_from(forwarded_for: str | None, peer: str | None, trusted_proxies: int) -> str:
    """Pick the client IP out of ``X-Forwarded-For``.

    Each trusted proxy appends the address it received the request from,
    so the entry ``trusted_proxies`` hops from the right is the last one a
    proxy of ours wrote. Everything to its left came from the client and
    can be forged, so it is never used. With no header, or with
    ``trusted_proxies == 0``, the TCP peer is the client.
    """
    if trusted_proxies > 0 and forwarded_for:
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        if hops:
            return hops[-min(trusted_proxies, len(hops))]
    return peer or "unknown"


def get_client_ip(request: Request) -> str:
    """Client IP for rate limiting and the audit log.

    Trusts exactly ``server.trusted_proxy_count`` proxy hops in
    ``X-Forwarded-For`` (default 1: one reverse proxy in front).
    """
    from asclepius.config import get_config

    peer = request.client.host if request.client else None
    return client_ip_from(
        request.headers.get("x-forwarded-for"),
        peer,
        get_config().server.trusted_proxy_count,
    )
