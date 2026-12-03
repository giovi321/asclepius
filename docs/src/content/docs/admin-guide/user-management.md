---
title: "User management"
---

## First-time setup

On the very first launch (when no users exist in the database) Asclepius shows a **setup wizard** that creates:

1. Your **admin account** (username, password, display name)
2. Your **first patient profile** (pre-filled from your display name, fully editable)

The wizard asks for the setup token that `asclepius-core` prints to its log while the database has no users (or the value of `ASCLEPIUS_SETUP_TOKEN`), so only someone with access to the host can claim the first admin account. See [Installation → First launch](../../getting-started/installation/#first-launch-setup-wizard). The wizard automatically logs you in after completion. It only appears once.

## Local authentication

Asclepius uses session-based authentication:

- Passwords are hashed with bcrypt
- Failed logins are rate-limited per client IP and username (`auth.login_max_attempts`, default 5 per `auth.login_window_seconds`, default 300); there is no account lockout
- Sessions are server-side: the cookie carries a signed session id that maps to a row in the `sessions` table. See [Session Management](../session-management/) for listing and revoking active logins.
- Session lifetime is configurable via `auth.session_ttl_hours` (default: 720 hours / 30 days)

## Managing users

### Creating users

1. Go to **Settings** > **Users**
2. Click **Add User**
3. Enter username, password, and optional display name
4. Click **Create**

### Editing users

- Change a user's display name, password or role from the Users list
- Changing a password or role revokes every session of that user, so a stolen cookie stops working. When you edit yourself, your current session is kept
- Users cannot delete themselves

### User roles

Each account has a global role: `admin`, `editor` or `viewer`. Only `admin` changes what the account can do: admins see and change every patient without a grant, and only admins reach settings, users, sessions, backups and the audit log. For `editor` and `viewer` accounts the per-patient grants below decide everything.

### Deleting users

Deleting a user removes:

- The user account
- All patient access grants for that user
- Chat history is preserved (orphaned)

## Patient access control

Each user must be explicitly granted access to each patient:

### Roles

| Role | Permissions |
|------|------------|
| `owner` | Full access: everything `editor` can do, plus edit or delete the patient, move documents off this patient and create doctor shares |
| `editor` | View and edit: upload, edit, delete documents, manage events, links and imaging metadata. Cannot move a document off this patient |
| `viewer` | Read-only access to the patient's documents and data |

The user who uploaded a document can always read and change it. Documents and imaging studies that have no patient yet are visible only to admins and their uploader.

### Granting access

1. Go to **Settings → Users**
2. Click the user's row to open the **Access** modal
3. Pick a role (`owner`, `editor` or `viewer`) from the role dropdown
4. Tick the patients you want the user to access, the list is **multi-select**, so you can add or revoke multiple patients at once
5. Click **Save**

:::note[Setup wizard grants owner access]
The setup wizard automatically grants the first user `owner` access to the first patient.

:::

### Revoking access

Open the same Access modal, untick the patients you want to revoke, and save. Admins can also end a user's active sessions from **Settings → Sessions**, which lists every active session (user, IP, user-agent, last-seen, expiry) with a per-row **Revoke** button.

## OIDC / SSO

Asclepius supports single sign-on via OpenID Connect (OIDC), compatible with:

- **Authentik**
- **Keycloak**
- **Any OIDC-compliant provider**

### Configuration

```yaml
oidc:
  enabled: true
  provider_url: "https://auth.example.com/application/o/asclepius/"
  client_id: "your-client-id"
  client_secret: "your-client-secret"
  scopes: "openid profile email"
  auto_create_user: true
  username_claim: "preferred_username"
  display_name_claim: "name"
```

All OIDC settings can also be changed from **Settings** > **OIDC/SSO** in the web UI.

### How OIDC works

1. User clicks "Sign in with SSO" on the login page
2. Browser redirects to the OIDC provider's authorization endpoint
3. User authenticates with the provider
4. Provider redirects back with an authorization code
5. Asclepius checks the returned `state`, exchanges the code (with its PKCE verifier) for tokens, checks the ID token's issuer, audience, expiry and nonce, and retrieves user info
6. The user is looked up by the ID token's issuer and subject (`iss`, `sub`). An existing local account that has never signed in through SSO is matched once by `username_claim` and bound to that identity; from then on a different SSO identity with the same username is refused (403), and renaming the user at the IdP keeps the same local account. Exception: with `sync_roles` on, an identity whose roles claim includes one of `admin_roles` re-links the account to its new subject. That is the recovery path when the IdP user is deleted and recreated, so keep the admin in an admin group (e.g. `asclepius-admins`). A session is created
7. If the user does not exist and `auto_create_user` is enabled, a new user is created with a random password (OIDC users do not use password login)

### OIDC claims

| Setting | Default | Description |
|---------|---------|-------------|
| `username_claim` | `preferred_username` | OIDC claim to use as the username |
| `display_name_claim` | `name` | OIDC claim to use as the display name |

### Role sync and admin recovery

With `sync_roles: true` the local global role is recomputed on every SSO login from the groups in `roles_claim` (default `groups`; a dotted path such as `realm_access.roles` works for Keycloak). The first match wins in the order `admin_roles`, `editor_roles`, `viewer_roles`; no match gives `default_role` (default `viewer`).

```yaml
oidc:
  sync_roles: true
  roles_claim: "groups"
  admin_roles: ["asclepius-admins"]
  editor_roles: []
  viewer_roles: []
  default_role: "viewer"
```

Keep at least one admin in a group listed in `admin_roles`. If that IdP user is ever deleted and recreated, it gets a new subject and the bound account would refuse it; an identity in an admin group re-links the account instead, and the re-link is logged. Without role sync, recovery needs a local admin to sign in with a password.

### Setting up Authentik

1. Create a new OAuth2/OpenID Provider in Authentik
2. Set the redirect URI to `https://your-asclepius-url/api/auth/oidc/callback`
3. Note the client ID and client secret
4. Set `provider_url` to your Authentik application URL (e.g., `https://auth.example.com/application/o/asclepius/`)

### Setting up Keycloak

1. Create a new client in your Keycloak realm
2. Set the valid redirect URI to `https://your-asclepius-url/api/auth/oidc/callback`
3. Note the client ID and client secret
4. Set `provider_url` to your Keycloak realm URL (e.g., `https://keycloak.example.com/realms/master`)

### Notes

- OIDC users still need patient access grants (these are not managed by the OIDC provider)
- The display name is updated from OIDC claims on each login
- OIDC `state`, nonce and the PKCE verifier are kept in a signed cookie and checked on the callback
- The `openid` scope is required: the callback refuses a token response without an ID token
- Local login remains available even when OIDC is enabled
