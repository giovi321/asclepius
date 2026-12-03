"""OIDC authentication flow for SSO (Authentik, Keycloak, etc.)."""

import base64
import hmac
import json
import logging
import secrets
import time
from typing import Any

import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastapi import APIRouter, Depends, HTTPException, Request, Response

import aiosqlite
from asclepius.auth.cookies import clear_auth_cookie, set_auth_cookie
from asclepius.auth.session import COOKIE_NAME, create_session, hash_password
from asclepius.config import get_config
from asclepius.config.models import OidcConfig
from asclepius.db.connection import get_db

logger = logging.getLogger(__name__)

router = APIRouter()

# Well-known OIDC discovery suffix
DISCOVERY_PATH = "/.well-known/openid-configuration"

STATE_COOKIE = "asclepius_oidc_state"
STATE_MAX_AGE = 600
# Clock skew tolerated on the ID token's exp / iat.
ID_TOKEN_LEEWAY_SECONDS = 120


def _state_serializer(secret_key: str):
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(secret_key, salt="asclepius-oidc-state")


def _b64url_json(segment: str) -> dict:
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))


def _validate_id_token_claims(
    id_token: str | None,
    *,
    issuer: str,
    client_id: str,
    nonce: str,
    now: float | None = None,
) -> dict:
    """Check the ID token's iss / aud / exp / nonce and return its claims.

    The token comes straight from the token endpoint over TLS in the
    authorization-code flow, so per OIDC Core 3.1.3.7 the TLS server
    validation stands in for the signature check. What still has to be
    checked here is that the token was minted for this client, by the
    configured issuer, for this login attempt (``nonce``), and is not
    expired. Raises ``HTTPException(400)`` on any mismatch.
    """
    if not id_token or not isinstance(id_token, str):
        raise HTTPException(status_code=400, detail="OIDC provider returned no ID token")
    parts = id_token.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="Malformed OIDC ID token")
    try:
        claims = _b64url_json(parts[1])
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=400, detail="Malformed OIDC ID token")
    if not isinstance(claims, dict):
        raise HTTPException(status_code=400, detail="Malformed OIDC ID token")

    if not issuer or str(claims.get("iss", "")).rstrip("/") != issuer.rstrip("/"):
        raise HTTPException(status_code=400, detail="OIDC ID token issuer mismatch")
    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    if client_id not in audiences:
        raise HTTPException(status_code=400, detail="OIDC ID token audience mismatch")
    if len(audiences) > 1 and claims.get("azp") not in (None, client_id):
        raise HTTPException(status_code=400, detail="OIDC ID token audience mismatch")
    now = time.time() if now is None else now
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp + ID_TOKEN_LEEWAY_SECONDS < now:
        raise HTTPException(status_code=400, detail="OIDC ID token expired")
    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, nonce):
        raise HTTPException(status_code=400, detail="OIDC nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise HTTPException(status_code=400, detail="OIDC ID token has no subject")
    return claims


def _read_claim_path(payload: dict, dotted_path: str) -> Any:
    """Descend ``dotted_path`` through a userinfo payload.

    Works for simple claims (``"groups"``) and nested ones
    (``"realm_access.roles"`` on Keycloak). Returns ``None`` if any segment
    is missing or a non-mapping appears partway down.
    """
    cur: Any = payload
    for seg in dotted_path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(seg)
        if cur is None:
            return None
    return cur


def _normalise_roles(raw: Any) -> list[str]:
    """Coerce a roles claim to a list of stripped string values.

    Providers may emit a JSON array (``["admin", "editor"]``), a single
    space-separated string, or a single role. Anything unrecognised yields
    an empty list.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        return [r.strip() for r in raw.split() if r.strip()]
    if isinstance(raw, list):
        out: list[str] = []
        for r in raw:
            if r is None or not isinstance(r, (str, int)):
                continue
            s = str(r).strip()
            if s:
                out.append(s)
        return out
    return []


def _map_oidc_role(claims: dict, cfg: OidcConfig) -> str | None:
    """Resolve an OIDC userinfo payload to a local users.role value.

    Returns ``None`` when ``sync_roles`` is off, so callers can tell "do
    nothing" apart from "map to default_role / viewer". Precedence is
    admin → editor → viewer; first mapping hit wins. When sync is on but no
    configured group matches, falls back to ``default_role``.
    """
    if not cfg.sync_roles:
        return None
    roles = set(_normalise_roles(_read_claim_path(claims, cfg.roles_claim)))
    for candidate, local in (
        (cfg.admin_roles, "admin"),
        (cfg.editor_roles, "editor"),
        (cfg.viewer_roles, "viewer"),
    ):
        if any(name in roles for name in candidate):
            return local
    return cfg.default_role or "viewer"


def _get_oidc_client() -> AsyncOAuth2Client:
    config = get_config()
    return AsyncOAuth2Client(
        client_id=config.oidc.client_id,
        client_secret=config.oidc.client_secret,
        scope=config.oidc.scopes,
        code_challenge_method="S256",
    )


async def _fetch_oidc_metadata(provider_url: str) -> dict:
    """Fetch the provider's OIDC discovery document.

    authlib's AsyncOAuth2Client has no built-in discovery helper, so we
    fetch /.well-known/openid-configuration directly. Re-fetched per
    request: discovery responses are tiny and the IDP caches them.
    """
    discovery_url = provider_url.rstrip("/") + DISCOVERY_PATH
    async with httpx.AsyncClient(timeout=10.0) as http:
        resp = await http.get(discovery_url)
        resp.raise_for_status()
        return resp.json()


@router.get("/oidc/enabled")
async def oidc_enabled():
    """Check if OIDC is configured and enabled."""
    config = get_config()
    return {
        "enabled": config.oidc.enabled,
        "provider_url": config.oidc.provider_url if config.oidc.enabled else None,
        # AND on the server so the flag can never hide the form when OIDC
        # is off (otherwise a stale flag would lock everyone out).
        "hide_password_login": config.oidc.enabled and config.oidc.hide_password_login,
    }


@router.get("/oidc/login")
async def oidc_login(request: Request):
    """Redirect to OIDC provider for authentication."""
    config = get_config()
    if not config.oidc.enabled:
        raise HTTPException(status_code=400, detail="OIDC not configured")

    client = _get_oidc_client()

    # Discover OIDC endpoints
    provider_url = config.oidc.provider_url.rstrip("/")
    metadata = await _fetch_oidc_metadata(provider_url)

    # Build callback URL
    callback_url = str(request.url_for("oidc_callback"))

    authorization_url = metadata["authorization_endpoint"]
    # state: login-CSRF binding; nonce: ties the ID token to this attempt;
    # code_verifier: PKCE (S256), so an intercepted code is useless alone.
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    url, state = client.create_authorization_url(
        authorization_url,
        redirect_uri=callback_url,
        state=state,
        nonce=nonce,
        code_verifier=code_verifier,
    )

    # The three values live in a signed cookie bound to this browser; the
    # callback compares them with what the provider sends back.
    state_token = _state_serializer(config.auth.secret_key).dumps(
        {"state": state, "nonce": nonce, "code_verifier": code_verifier}
    )

    response = Response(status_code=307, headers={"Location": url})
    # Reuse the central cookie helper so Secure/SameSite match the session
    # cookie exactly (browsers otherwise silently treat mismatched cookies
    # as separate).
    set_auth_cookie(
        response,
        STATE_COOKIE,
        state_token,
        config=config,
        max_age=STATE_MAX_AGE,
    )
    return response


@router.get("/oidc/callback")
async def oidc_callback(
    request: Request,
    response: Response,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Handle OIDC callback after provider authentication."""
    config = get_config()
    if not config.oidc.enabled:
        raise HTTPException(status_code=400, detail="OIDC not configured")

    # Verify state: the cookie must be ours (signature) AND carry the same
    # ``state`` the provider echoes in the callback URL. Without the value
    # comparison an attacker's own callback URL would log the victim into
    # the attacker's account (login CSRF).
    state_cookie = request.cookies.get(STATE_COOKIE)
    if not state_cookie:
        raise HTTPException(status_code=400, detail="Missing OIDC state")

    from itsdangerous import BadSignature

    try:
        stored = _state_serializer(config.auth.secret_key).loads(
            state_cookie, max_age=STATE_MAX_AGE
        )
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid OIDC state")
    if not isinstance(stored, dict):
        raise HTTPException(status_code=400, detail="Invalid OIDC state")
    expected_state = stored.get("state")
    nonce = stored.get("nonce")
    code_verifier = stored.get("code_verifier")
    returned_state = request.query_params.get("state", "")
    if (
        not isinstance(expected_state, str)
        or not isinstance(nonce, str)
        or not isinstance(code_verifier, str)
        or not hmac.compare_digest(returned_state.encode(), expected_state.encode())
    ):
        raise HTTPException(status_code=400, detail="Invalid OIDC state")

    client = _get_oidc_client()

    # Discover endpoints
    provider_url = config.oidc.provider_url.rstrip("/")
    metadata = await _fetch_oidc_metadata(provider_url)

    callback_url = str(request.url_for("oidc_callback"))
    token = await client.fetch_token(
        metadata["token_endpoint"],
        authorization_response=str(request.url),
        redirect_uri=callback_url,
        state=expected_state,
        code_verifier=code_verifier,
    )

    issuer = str(metadata.get("issuer") or "")
    claims = _validate_id_token_claims(
        (token or {}).get("id_token"),
        issuer=issuer,
        client_id=config.oidc.client_id,
        nonce=nonce,
    )
    oidc_issuer = str(claims["iss"])
    oidc_sub = claims["sub"]

    # Get user info
    userinfo_resp = await client.get(metadata["userinfo_endpoint"])
    userinfo = userinfo_resp.json()
    if userinfo.get("sub") not in (None, oidc_sub):
        raise HTTPException(status_code=400, detail="OIDC userinfo subject mismatch")

    username = userinfo.get(config.oidc.username_claim, "")
    display_name = userinfo.get(config.oidc.display_name_claim, username)
    mapped_role = _map_oidc_role(userinfo, config.oidc)

    if not username:
        raise HTTPException(status_code=400, detail="No username in OIDC claims")

    # Find the user. The stable identity is (issuer, sub); the username
    # claim is mutable at the IdP and only used to adopt an existing local
    # account that has never been bound (first SSO login after upgrade).
    cursor = await db.execute(
        "SELECT id, username, display_name, role FROM users WHERE oidc_issuer = ? AND oidc_sub = ?",
        (oidc_issuer, oidc_sub),
    )
    user = await cursor.fetchone()
    if not user:
        cursor = await db.execute(
            "SELECT id, username, display_name, role, oidc_sub FROM users WHERE username = ?",
            (username,),
        )
        by_name = await cursor.fetchone()
        if by_name is not None:
            if by_name[4] and mapped_role != "admin":
                # Bound to a different IdP identity: a new IdP user who
                # claims the same username must not take the account over.
                logger.warning(
                    "OIDC login refused: username %s is bound to another identity",
                    username,
                )
                raise HTTPException(
                    status_code=403,
                    detail="This account is linked to a different SSO identity",
                )
            if by_name[4]:
                # Recovery path: the IdP asserts a configured admin group
                # (``oidc.admin_roles`` with ``sync_roles``), e.g. after the
                # IdP user was recreated with a new subject. Such an identity
                # is an admin here anyway, so re-linking grants nothing new.
                logger.warning(
                    "OIDC identity of %s (id=%d) re-linked to a new subject via admin group",
                    username,
                    by_name[0],
                )
            await db.execute(
                "UPDATE users SET oidc_issuer = ?, oidc_sub = ? WHERE id = ?",
                (oidc_issuer, oidc_sub, by_name[0]),
            )
            logger.info("OIDC identity bound to existing user %s (id=%d)", username, by_name[0])
            user = by_name

    if not user:
        if not config.oidc.auto_create_user:
            raise HTTPException(
                status_code=403,
                detail=f"User '{username}' not found and auto-creation is disabled",
            )

        # Create user with a random password (OIDC users don't use password login)
        random_password = secrets.token_urlsafe(32)
        # When role sync is off, fall through to the schema default (editor).
        # When it's on, use the mapped role even on create so a newly
        # auto-provisioned user lands in the right tier on first login.
        if mapped_role is not None:
            cursor = await db.execute(
                "INSERT INTO users (username, password_hash, display_name, role, "
                "oidc_issuer, oidc_sub) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    username,
                    hash_password(random_password),
                    display_name,
                    mapped_role,
                    oidc_issuer,
                    oidc_sub,
                ),
            )
        else:
            cursor = await db.execute(
                "INSERT INTO users (username, password_hash, display_name, "
                "oidc_issuer, oidc_sub) VALUES (?, ?, ?, ?, ?)",
                (username, hash_password(random_password), display_name, oidc_issuer, oidc_sub),
            )
        user_id = cursor.lastrowid
        await db.commit()
        logger.info(
            "Created OIDC user: %s (id=%d, role=%s)",
            username,
            user_id,
            mapped_role or "default",
        )
    else:
        user_id = user[0]
        current_role = user[3]
        # Update display name if changed
        if display_name and display_name != user[2]:
            await db.execute(
                "UPDATE users SET display_name = ? WHERE id = ?",
                (display_name, user_id),
            )
        # Re-sync the local role on every login when enabled so central IAM
        # changes (add/remove from the admins group) propagate without an
        # admin having to edit the DB by hand. Only write when it actually
        # changed to keep the log quiet.
        if mapped_role is not None and mapped_role != current_role:
            await db.execute(
                "UPDATE users SET role = ? WHERE id = ?",
                (mapped_role, user_id),
            )
            logger.info(
                "OIDC role sync: user=%s id=%d %s → %s",
                username,
                user_id,
                current_role,
                mapped_role,
            )
        await db.commit()

    # Create session
    session_token = await create_session(db, user_id, request)

    # Redirect to app with session cookie
    response = Response(status_code=307, headers={"Location": "/"})
    set_auth_cookie(
        response,
        COOKIE_NAME,
        session_token,
        config=config,
        max_age=config.auth.session_ttl_hours * 3600,
    )
    clear_auth_cookie(response, STATE_COOKIE, config=config)
    return response
