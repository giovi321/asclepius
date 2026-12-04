---
title: "Authentication"
---

Asclepius uses session-based authentication with signed cookies. All API endpoints (except login, setup, and health check) require a valid session.

:::danger[Local auth is intentionally minimal, use OIDC]
The built-in `/api/auth/login` endpoint is a username/password check with a per-IP, per-username limit on failed attempts, but **no account lockout and no MFA**. The only password rule is a minimum length (12) in the setup wizard. It is meant for single-user LAN installs and first-launch setup only.

**Do not expose Asclepius directly to the public internet.** For any multi-user or remote-access deployment, configure an OIDC provider (see the [OIDC authentication](#oidc-authentication) section below), [Authentik](https://goauthentik.io/), Keycloak, and Auth0 are all supported, and consider disabling the local password flow entirely.
:::

## First-time setup

On a fresh installation (no users in the database), the `/api/setup/status` endpoint returns `{"needs_setup": true}`. The frontend detects this and redirects to the setup wizard, which calls `/api/setup/complete` to create the first admin user and patient. The request must carry the setup token printed to the `asclepius-core` log at startup (or `ASCLEPIUS_SETUP_TOKEN`). A wrong token returns `403`. This endpoint only works when no users exist, it returns `400` once setup is complete; the check and the admin insert run in one write transaction, so concurrent requests cannot both create an admin.

## Session authentication

### Login

```
POST /api/auth/login
Content-Type: application/json

{
  "username": "admin",
  "password": "admin"
}
```

**Response:**

```json
{
  "id": 1,
  "username": "admin",
  "display_name": "Admin"
}
```

Failed logins are counted per client IP and username. After `auth.login_max_attempts` failures (default 5) within `auth.login_window_seconds` (default 300) the endpoint answers `429` until the window passes; a successful login clears the counter. The client IP is taken from `X-Forwarded-For` as described under [Security model → Trusted proxy count](../../admin-guide/security-model/#trusted-proxy-count).

On success, a signed session cookie (`asclepius_session`) is set with:

- `httponly: true`, not accessible from JavaScript
- `samesite: lax`, CSRF protection
- `path: /`

The cookie carries a signed opaque **session id** (via itsdangerous `URLSafeTimedSerializer`). The session id maps to a row in the `sessions` table that stores the owning user, IP, User-Agent, `last_active_at`, and `expires_at`. Admins can list and revoke active sessions from **Settings → Sessions** or via the endpoints below. The session is valid for `auth.session_ttl_hours` (default: 720 hours / 30 days) unless revoked earlier.

### Logout

```
POST /api/auth/logout
```

Revokes the current session server-side (sets `revoked_at = now` on its `sessions` row) and clears the cookie. A stolen cookie is invalidated immediately.

### Get current user

```
GET /api/auth/me
```

**Response:**

```json
{
  "id": 1,
  "username": "admin",
  "display_name": "Admin",
  "patients": [
    {
      "id": 1,
      "slug": "alex-smith",
      "display_name": "Alex Smith",
      "role": "owner"
    }
  ]
}
```

Returns the current user with their accessible patients and roles.

## OIDC authentication

When OIDC is enabled, an additional authentication flow is available:

### Check OIDC status

```
GET /api/auth/oidc/enabled
```

**Response:**

```json
{
  "enabled": true,
  "provider_url": "https://auth.example.com/application/o/asclepius/"
}
```

### Initiate OIDC login

```
GET /api/auth/oidc/login
```

Redirects the browser to the OIDC provider's authorization endpoint with `state`, a `nonce` and a PKCE `S256` challenge. The state, nonce and PKCE verifier are kept in a signed cookie.

### OIDC callback

```
GET /api/auth/oidc/callback?code=...&state=...
```

Handles the OIDC provider's callback:

1. Compares the returned `state` with the value in the signed cookie
2. Exchanges the authorization code for tokens, sending the PKCE verifier
3. Checks the ID token's issuer, audience, expiry and nonce; a token response without an ID token is refused
4. Retrieves user info from the provider
5. Finds the local user by the ID token's issuer and subject (`iss`, `sub`), binding an unbound account with a matching username once, or creates the user when `auto_create_user` is on. A username already bound to a different identity is refused with `403`, unless role sync maps the new identity to admin (see [User management → How OIDC works](../../admin-guide/user-management/#how-oidc-works))
6. Sets a session cookie
7. Redirects to the application root (`/`)

## Authorization

After authentication, access to patient data is decided in one place (`backend/asclepius/authz.py`):

- Users with the global `admin` role may read and change everything, without explicit grants
- Every other user needs a row in `user_patient_access` per patient. The grant role is `owner`, `editor` or `viewer`. Any grant allows reads; changes need `owner` or `editor`
- The user who uploaded a document may always read and change that document
- Documents and imaging studies with no patient yet (unclassified) are visible only to admins and their uploader
- Users without access receive a `403 Forbidden` response

## Session management (admin)

Admins can enumerate and revoke every active session.

### List sessions

```
GET /api/settings/sessions?include_revoked=false
```

**Response:**

```json
{
  "items": [
    {
      "session_id": "abc...",
      "user_id": 1,
      "username": "admin",
      "display_name": "Admin",
      "role": "admin",
      "created_at": "2026-04-21T09:12:03",
      "last_active_at": "2026-04-21T14:47:18",
      "expires_at": "2026-05-21T09:12:03",
      "ip_address": "192.168.1.42",
      "user_agent": "Mozilla/5.0 ...",
      "revoked_at": null,
      "is_current": true
    }
  ]
}
```

By default only non-revoked, non-expired sessions are returned. Pass `include_revoked=true` to include historical rows for audit.

### Revoke a session

```
DELETE /api/settings/sessions/{session_id}
```

Marks the session revoked. The owning user is signed out on their next request. Revoking your own session returns `200` and the frontend redirects to login. An audit-log entry is written under the action `session.revoke`.

## Error responses

| Status | Meaning |
|--------|---------|
| `401 Unauthorized` | No valid session cookie, session expired, or session revoked |
| `403 Forbidden` | Authenticated but no access to the requested patient |
| `409 Conflict` | Username already exists (when creating users) |
