---
title: "Installation"
---

:::danger[Do not expose Asclepius directly to the internet]
Asclepius is **not hardened for direct public-internet exposure**. The built-in password login has a per-IP, per-username rate limit on failed attempts, but no MFA and no account lockout. It exists to make solo / LAN installs frictionless.

For any deployment that is reachable from outside a trusted network, or that has more than a single user, you **must** front Asclepius with one of:

- An **OIDC provider** such as [Authentik](https://goauthentik.io/), Keycloak, Auth0, or Google (recommended, see [User Management](../../admin-guide/user-management/)), and/or
- A **VPN** (WireGuard, Tailscale, …) or an **authenticating reverse proxy**.

The local username/password login should be treated as a single-user convenience, not a production auth system. The bundled compose file publishes port `8070` on `127.0.0.1` by default (`ASCLEPIUS_HOST_IP`); set it to a private LAN address if your reverse proxy runs on another host, never `0.0.0.0` on a public host.

The one exception is the **doctor-share surface**. The bundled `asclepius-share` service (same image, `ASCLEPIUS_MODE=share`) only mounts `/api/share/*` and the `/share/...` SPA pages, returns 404 for every admin or patient route, and is the supported way to publish that surface over the public internet. See [Doctor shares → Publishing the share surface](../../admin-guide/doctor-shares/#publishing-the-share-surface-to-the-internet).
:::

## Prerequisites

- **Docker and Docker Compose** (v2+)
- **An LLM provider** -- either an [Ollama](https://ollama.ai/) instance running on your network, or a [Claude API](https://console.anthropic.com/) key

:::note[No bundled LLM]
Asclepius does **not** bundle an LLM server. You must provide your own Ollama instance or a Claude API key. This keeps the container lightweight and gives you full control over your LLM setup.

:::

## Docker Compose (Recommended)

```bash
git clone https://github.com/giovi321/asclepius.git
cd asclepius

# Start the application
docker compose up -d
```

The container boots with sensible defaults; no `settings.yaml` is required up front. Open <http://localhost:8070>, complete the first-launch wizard, then configure your LLM provider, OCR settings, and other options from the **Settings** page in the webui. Saved settings are persisted to `./data/settings.yaml` (the host-side bind mount of `/data/config/`). See [Configuration](../../getting-started/configuration/) for the full reference of every option you can tune.

This starts two services from the same image:

- **asclepius-core** -- the full application (admin, pipeline, settings, doctor-share admin) on port `8070` (mapped from container port `8000`). Keep this one on the LAN.
- **asclepius-share** -- the same image started with `ASCLEPIUS_MODE=share`. Mounts only the doctor-share routes (`/api/share/*` plus the `/share/...` SPA pages); every admin or patient route returns 404. Bind it to a public TLS proxy if you want outside doctors to reach a shared record. Default host port `8071`. See [Doctor shares → Publishing the share surface](../../admin-guide/doctor-shares/#publishing-the-share-surface-to-the-internet).

If you do not plan to expose share access to the internet, you can simply leave the share service running on `127.0.0.1:8071` (no harm done), or remove it from `docker-compose.yml`. The core service is fully functional on its own.

Each container includes:

- Python 3.14 + FastAPI backend, installed from the pinned dependency set in `backend/requirements.txt`
- Pre-built React frontend (served as static files)
- Tesseract OCR with English, Italian, German, French, and Spanish language packs

Both services run with `no-new-privileges` and `cap_drop: ALL`. `asclepius-core` adds back only `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID` and `SETGID`, which its entrypoint needs to fix the ownership of the bind mounts before it drops to the unprivileged user. See [Security model](../../admin-guide/security-model/) for the full list of defences and operator settings.

### Environment Variables

You can set environment variables in a `.env` file alongside `docker-compose.yml` (copy `.env.example`), or directly in the compose file.

The backend reads only `ASCLEPIUS_`-prefixed names. The compose file maps a few unprefixed `.env` names onto them: `SECRET_KEY` becomes `ASCLEPIUS_SECRET_KEY`, `ANTHROPIC_API_KEY` and `GOOGLE_VISION_KEY` become `ASCLEPIUS_ANTHROPIC_API_KEY` and `ASCLEPIUS_GOOGLE_VISION_KEY`. `ASCLEPIUS_VAULT_PATH` and `ASCLEPIUS_DATA_PATH` in `.env` are host paths; inside the containers the compose file sets the vault to `/data/vault`, the database to `/data/config/asclepius.sqlite` and `settings.yaml` to `/data/config/settings.yaml`. The `TZ` variable is a plain Linux timezone name consumed by the container.

| Variable | Description | Default |
|----------|-------------|---------|
| `ASCLEPIUS_SECRET_KEY` | Core key: signs sessions; never given to the share container. Set it as `SECRET_KEY` in `.env`: compose refuses to start without it. In production the app refuses to start when the key is shorter than 32 characters or is one of the example values (anything containing `REPLACE_ME`, `change-me` and similar) | none |
| `ASCLEPIUS_SHARE_SECRET_KEY` | Doctor-share key, independent of `ASCLEPIUS_SECRET_KEY`; set on both services (compose maps `SHARE_SECRET_KEY`). Required in production | |
| `ASCLEPIUS_SHARE_EXPORT_DIR` / `ASCLEPIUS_SHARE_STATE_DIR` | In-container share export and state directories | siblings of the database directory |
| `ASCLEPIUS_SHARE_EXPORT_PATH` / `ASCLEPIUS_SHARE_STATE_PATH` | Host directories compose mounts there (create and `chown 1000:1000` them) | `./share-export`, `./share-state` |
| `ASCLEPIUS_ANTHROPIC_API_KEY` | Populates the Claude credential/provider `api_key` if one exists | |
| `ASCLEPIUS_OLLAMA_URL` | Populates the Ollama credential/provider `base_url` if one exists | |
| `ASCLEPIUS_GOOGLE_VISION_KEY` | Populates `ocr.google_vision_key` and flips `cloud_ocr_enabled` on | |
| `ASCLEPIUS_COOKIE_SECURE` | `Secure` attribute on cookies. Production refuses to start with it off | `1` |
| `ASCLEPIUS_CORS_ORIGINS` | Comma-separated list of allowed CORS origins | |
| `ASCLEPIUS_VAULT_PATH` | In `.env`: host path of the vault. Inside the container: overrides `vault.root_path` and all sub-paths | `./vault` (host), `/data/vault` (container) |
| `ASCLEPIUS_DATA_PATH` | Host path of the directory that holds the database and `settings.yaml` | `./data` |
| `ASCLEPIUS_DB_PATH` | Overrides `database.path` (set by the compose file) | `/data/config/asclepius.sqlite` |
| `ASCLEPIUS_CONFIG_PATH` | Path to `settings.yaml` (set by the compose file) | `/data/config/settings.yaml` |
| `ASCLEPIUS_ENV` | `development` or `production`. Production enforces the secret-key and cookie checks and does not serve `/openapi.json`, `/docs` or `/redoc` | `production` |
| `ASCLEPIUS_MODE` | `core` (full app) or `share` (public doctor-share surface only) | `core` |
| `ASCLEPIUS_PORT` | Host port for `asclepius-core` (LAN-only) | `8070` |
| `ASCLEPIUS_SHARE_PORT` | Host port for `asclepius-share` (publishable behind TLS) | `8071` |
| `ASCLEPIUS_SHARE_PUBLIC_URL` | Public origin pinned into every share link the admin copies (e.g. `https://med.example.com`). Required for split-host deployments; leave empty when admin and doctor reach Asclepius on the same hostname. | `""` |
| `FORWARDED_ALLOW_IPS` | uvicorn trust list for `X-Forwarded-*` headers. `*` accepts any source; override to your reverse-proxy's IP for stricter defaults. | `*` |
| `ASCLEPIUS_TRUSTED_PROXY_COUNT` | Reverse proxies in front of the app that append to `X-Forwarded-For`; the client IP is that many entries from the right | `1` |
| `ASCLEPIUS_HOST_IP` | Host interface the compose ports are published on | `127.0.0.1` |
| `ASCLEPIUS_SETUP_TOKEN` | Fixed token for the first-launch wizard (otherwise a random one is logged) | |
| `SHARE_ANTHROPIC_API_KEY`, `SHARE_GOOGLE_VISION_KEY` | Env keys for `asclepius-share` only. Unset: the share container gets the same keys as core. Set, even to an empty value: it gets that value instead | unset |
| `PUID`, `PGID` | UID and GID that `asclepius-core` drops to after its entrypoint and that `asclepius-share` runs as. Match the owner of the host data and vault directories | `1000` |
| `TZ` | Container timezone (IANA timezone name) | `Europe/Zurich` |

Example `.env` file:

```env
SECRET_KEY=<output of: python -c "import secrets; print(secrets.token_urlsafe(48))">
SHARE_SECRET_KEY=<a second, separately generated value>
ANTHROPIC_API_KEY=sk-ant-api03-...
TZ=Europe/Zurich
```

If you run the image without the bundled compose file, pass the `ASCLEPIUS_`-prefixed names directly: the backend does not read `SECRET_KEY` or `ANTHROPIC_API_KEY`.

### Connecting to Ollama

If you run Ollama on the same machine as Asclepius, add an Ollama entry to `llm.providers`:

```yaml
credentials:
  - id: "cred-ollama-main"
    name: "Ollama (host)"
    type: "ollama"
    base_url: "http://host.docker.internal:11434"   # Docker Desktop
    # base_url: "http://192.168.1.100:11434"         # Or use the host IP
    max_concurrent: 1

llm:
  providers:
    - id: "ollama-1"
      type: "ollama"
      name: "Qwen on Ollama"
      enabled: true
      priority: 1
      credential_id: "cred-ollama-main"
      model: "qwen3:14b"
      timeout: 120
```

If Ollama runs on a different machine, use that machine's IP or hostname. Vision-LLM providers reference the **same** credential, see [LLM & OCR Configuration](../../admin-guide/llm-configuration/#vision-llm-providers) for the Vision-LLM flow.

### Volume Mounts

The default `docker-compose.yml` mounts two host directories into `asclepius-core`:

| Host Path | Container Path | Purpose |
|-----------|---------------|---------|
| `./vault` (`ASCLEPIUS_VAULT_PATH`) | `/data/vault` | Documents, organized files, imaging studies, scheduled backups |
| `./data` (`ASCLEPIUS_DATA_PATH`) | `/data/config` | SQLite database and `settings.yaml` |

`asclepius-share` mounts only `./share-export` (read-only) and `./share-state`, never the vault, the database or `settings.yaml`; see [Doctor shares → Deployment checklist](../../admin-guide/doctor-shares/#deployment-checklist) for the host preparation it needs.

:::tip[Back up the vault]
The `vault/` directory holds your documents and `data/` holds the SQLite database and `settings.yaml`. Include both in your backup strategy, and keep a copy of `SECRET_KEY` and `SHARE_SECRET_KEY`: the stored copies of share links and manual share codes are encrypted with keys derived from them. `./share-export` needs no backup: core rebuilds it. `./share-state` holds only the doctor rows core has not copied yet; core copies them every few seconds. You can also download a database backup from the Settings page in the web UI.

:::

### First Launch, Setup Wizard

1. Open [http://localhost:8070](http://localhost:8070)
2. On first launch (no users in the database), a **setup wizard** appears
3. Enter the setup token: `docker compose logs asclepius-core | grep "Setup token"` (or the value of `ASCLEPIUS_SETUP_TOKEN` if you set one). Only someone with access to the host can claim the first admin account
4. Create your admin account (username, password, display name). The password needs at least 12 characters (`auth.min_password_length`)
5. Create your first patient profile, pre-filled with your display name, with optional date of birth and sex
6. After completing the wizard, you are automatically logged in and redirected to the dashboard

:::note[The wizard only appears once]
The setup wizard is shown only when no users exist in the database. After setup, you'll see the normal login page.

:::

## Manual Installation (Development)

For development, you can run the backend and frontend separately. See [Development Setup](../../development/setup/) for details.
