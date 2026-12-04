---
title: "Security model"
---

This page is for the person who runs Asclepius. It describes what the application defends against, where the boundaries sit, and which settings are yours to get right. Details live on the linked pages; this page does not repeat them.

Asclepius is personal-use software. The admin app (`asclepius-core`) is meant for a trusted LAN, a VPN or an authenticating reverse proxy. The only surface designed for the public internet is the doctor-share container (`asclepius-share`).

## Trust boundary between core and share

The bundled `docker-compose.yml` runs one image in two modes:

- `asclepius-core` (`ASCLEPIUS_MODE=core`) mounts every router, runs the inbox watcher, the pipeline and the backup scheduler, and serves the admin frontend. Keep it off the internet
- `asclepius-share` (`ASCLEPIUS_MODE=share`) mounts only `/api/share/*`, `/health` and the `/share/...` pages of a separate share-only frontend build. Every admin or patient route returns 404, `/openapi.json`, `/docs` and `/redoc` are never served, and there is no endpoint that creates or revokes a share. Its translate worker drains only the doctor's region translations and does not sweep the inbox

What a doctor can reach inside a share is narrow by design: the documents listed on the share, rendered with a watermark; lab, medication and vaccination rows through a column allow-list; region translations made through that same share, returned as translation only. The doctor cannot send free text to a language model: the only model input is the OCR'd content of the rectangle they frame, capped at `share.region_max_area_fraction` of the page. See [Doctor shares → Security model](../doctor-shares/#security-model) and [Region translation hardening](../doctor-shares/#region-translation-hardening).

The share container does not mount the core database, the vault, `settings.yaml` or `SECRET_KEY`. Core writes it a read-only export of the active shares (allow-listed fields and copies of the shared files) and a `share-settings.yaml` with only the share, SMTP and translation settings and the providers region translation can use. The share container writes doctor audit rows and region translations to its own state directory, which core reads back. It runs on a separate Docker network with no route to core, and holds only `SHARE_SECRET_KEY`. See [Doctor shares → Publishing the share surface](../doctor-shares/#publishing-the-share-surface-to-the-internet).

## Authentication

### Local accounts

- Passwords are hashed with bcrypt. Sessions are server-side rows referenced by a signed cookie (`HttpOnly`, `Secure` in production, `SameSite=Lax`) and can be revoked at any time; see [Session management](../session-management/)
- Failed password logins are limited per client IP and username (`auth.login_max_attempts`, default 5, per `auth.login_window_seconds`, default 300), then answer 429. There is no account lockout and no MFA; use OIDC for anything beyond a single LAN user
- Changing a user's password or role revokes all of that user's sessions
- A state-changing request that carries a session cookie must also carry the `X-Requested-With` header, which a cross-site form cannot set. The doctor's share logout is the one exception, so the browser can free the share's session slot when the tab closes

### First-run setup

On an empty database the wizard asks for a setup token that `asclepius-core` prints to its log, or the value of `ASCLEPIUS_SETUP_TOKEN`. Only someone with access to the host can claim the first admin. The check and the admin insert run in one write transaction, so two concurrent requests cannot both create an admin. Once a user exists the wizard is closed. See [Installation → First launch](../../getting-started/installation/#first-launch-setup-wizard).

### OIDC

The login request carries `state`, a nonce and a PKCE `S256` challenge, kept in a signed cookie. The callback compares the returned `state`, sends the PKCE verifier, and checks the ID token's issuer, audience, expiry and nonce.

A local account is bound to the identity's issuer and subject (`iss`, `sub`), not to the username claim. An unbound account with a matching username is adopted once; after that a different identity claiming the same username is refused. The recovery path for a recreated IdP admin is role sync: an identity in a group listed in `oidc.admin_roles` (with `sync_roles: true`) re-links the account, and the re-link is logged. Keep at least one admin in such a group, or keep a local admin password as break-glass. See [User management → Role sync and admin recovery](../user-management/#role-sync-and-admin-recovery).

### Doctor shares

A share needs two things: the link, which carries a 32-byte random token, and a 6-digit one-time code delivered separately (read out by you, or emailed to the address recorded on the share). Codes expire after `share.otp_ttl_minutes`. Every `share.share_lockout_after_failed` consecutive wrong codes (default 3) lock the share for `share.share_lockout_minutes` (default 15), and `share.share_revoke_after_failed` wrong codes (default 10) revoke it. A verified session is absolute (default 2 hours), one device at a time, and uses its own cookie scoped to `/api/share`.

In the database, the share token is stored as a SHA-256 plus an encrypted copy for the admin's copy-link action, manual codes are encrypted, code hashes are keyed, and doctor sessions are stored as the SHA-256 of the cookie. The share-link copy is encrypted with a key derived from `SECRET_KEY`, which only core holds; code hashes and manual codes use keys derived from `SHARE_SECRET_KEY`. Emailed codes are never stored in plaintext. See [Doctor shares → Share-level lockout](../doctor-shares/#share-level-lockout).

## Authorisation

### Patient access

Access is decided in one module (`backend/asclepius/authz.py`) instead of per route:

- The global `admin` role sees and changes everything and is the only role that reaches settings, users, sessions, backups and the audit log
- Other users need a grant per patient: `owner`, `editor` or `viewer`. Any grant allows reads; changes (upload, edit, delete, events, links, imaging metadata and reports) need `owner` or `editor`. Moving a document off a patient, editing or deleting the patient, and creating doctor shares need `owner`
- The uploader of a document may always read and change it
- Documents and imaging studies with no patient yet are visible only to admins and their uploader
- The duplicate-upload reply, the pipeline status and the normalization lists show other patients' file names or entries only to users who may see those patients

See [User management](../user-management/#patient-access-control) for the role table.

### Chat

Chat lets the model write SQL, so the SQL runs in a sandbox, not against the main connection. It opens a separate read-only connection, copies only the active patient's rows into temporary tables with the same names, and installs an SQLite authorizer that permits `SELECT` on those tables and on shared reference tables only. Users, sessions and the schema tables are denied, whatever the query's `WHERE` clause or table quoting. A statement stops after 5 seconds and returns at most 100 rows. A question without a patient is refused for non-admins. Each user may send 10 chat requests per minute and 300 per day.

Model output can still be steered by text inside a document. The chat page renders links only when they point at a document in Asclepius and never renders images. See [Chat](../../user-guide/chat/#how-it-works).

### Extraction prompts

The patient list, few-shot examples and patient matching used during extraction are limited to the patients the uploader may write, so document content cannot pull another patient's names or OCR text into a prompt, or file itself into a chart the uploader cannot see. Admin uploads and files placed straight into the inbox by the operator are not restricted. See [Processing pipeline](../../architecture/pipeline/).

## Uploads and file paths

- Uploads check the patient grant (and that an event belongs to that patient) before anything is written to disk. MIME types are sniffed, zip archives are checked for size and member names before extraction, and the upload size is capped (`server.max_upload_bytes`, `server.max_zip_uncompressed_bytes`)
- The vault browser resolves a path before checking the caller's scope; any `..` segment, NUL byte or path that resolves outside the vault is rejected
- Document delete, move, relink and replace-file act only on paths inside the vault. Non-admins can relink a document only to files under its own patient or uploader folders, and filenames set through the API may not contain separators or `..`
- DICOM tags that feed the study folder (`Modality`, `StudyDate`, `SeriesNumber`) are validated, and the destination must resolve inside the vault. See [Imaging](../../user-guide/imaging/#dicom-ingestion-pipeline)
- OCR renders at most `pipeline.max_ocr_pages` pages per document (default 500) and keeps each rendered page under 40 megapixels; DICOM frames above 64 megapixels are served raw instead of decoded. This heavy work runs off the request loop

## Outbound connections from settings

Provider, credential, OCR and OIDC URLs must be `http` or `https` and may not point at link-local, cloud-metadata, multicast or reserved addresses; LAN and loopback stay allowed for Ollama and similar servers. A stored API key, SMTP password or OIDC client secret is only used with the address it was saved for: changing the address requires typing the secret again. Connection tests report a status or exception class, never the remote response body. Settings responses never echo secrets.

## Network exposure and container hardening

- Both services publish on `127.0.0.1` by default. Set `ASCLEPIUS_HOST_IP` to a private LAN address when your reverse proxy runs on another host. Never publish `asclepius-core` on a public interface
- Put `asclepius-share` behind a TLS reverse proxy and keep `ASCLEPIUS_COOKIE_SECURE=1`
- Both services run with `no-new-privileges` and `cap_drop: ALL`. `asclepius-core` keeps `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID` and `SETGID` for its entrypoint, which fixes bind-mount ownership and then drops to the unprivileged user (`PUID:PGID`)
- `asclepius-share` runs directly as `PUID:PGID` with a read-only root filesystem and a tmpfs `/tmp`. Prepare its host directories as described in [Doctor shares → Deployment checklist](../doctor-shares/#deployment-checklist)

See [Installation](../../getting-started/installation/) for the compose variables.

## Trusted proxy count

The client IP used for the login rate limit, the share rate limits and the audit log comes from `X-Forwarded-For`, counted from the right: `ASCLEPIUS_TRUSTED_PROXY_COUNT` (default 1) is the number of reverse proxies in front of the app that append to that header. Entries further left are supplied by the client and ignored, so a forged header cannot buy a fresh rate-limit bucket or a fake audit IP.

- One reverse proxy (the usual setup): leave it at `1`
- Two proxies in a chain, for example a CDN in front of your own proxy: set `2`
- No proxy, clients connect to the container directly: set `0`, and also unset `FORWARDED_ALLOW_IPS=*`

`FORWARDED_ALLOW_IPS` is uvicorn's trust list for `X-Forwarded-Proto`; narrow it to your proxy's address when you know it. See [Configuration → Environment variable overrides](../../getting-started/configuration/#environment-variable-overrides).

## Secrets and production checks

- `SECRET_KEY` in `.env` (passed to the app as `ASCLEPIUS_SECRET_KEY`) signs sessions and OIDC state and encrypts the stored copy of each share link. `SHARE_SECRET_KEY` keys the share codes; core refuses to start in production without it or with one equal to `SECRET_KEY`, and the share container refuses to start if it is handed `SECRET_KEY`. With `ASCLEPIUS_ENV=production` (the default) the app refuses to start when the key is shorter than 32 characters, is an example value shipped in the repo, or contains a placeholder marker such as `REPLACE_ME` or `change-me`. It also refuses to start with Secure cookies off
- Production does not serve `/openapi.json`, `/docs` or `/redoc`
- Back up `SECRET_KEY` and `SHARE_SECRET_KEY` with the database; see [Backup and restore](../backup-restore/#what-to-back-up)

## Dependencies

The image installs the backend from `backend/requirements.txt`, which pins every runtime package to an exact version, so a rebuild does not pick up a new release silently. Dependabot proposes pin updates weekly; to take them, update the repository and rebuild with `docker compose up -d --build`. CI runs `pip-audit` against the pinned set and `npm audit` on the frontend; both are informational and do not block a build. See [Development setup → Dependencies](../../development/setup/#dependencies).

## How this was verified

A whitebox security audit of the code base in December 2026 reviewed the share surface, access control, the chat SQL path, file handling, authentication and the container setup. The findings were fixed in pull requests #133 to #139 (share hardening, core access-control patterns, unclassified imaging studies, remaining hardening and low findings, pinned dependencies, and the share worker's inbox sweep). Each fix has regression tests in `backend/tests`, among them `test_share_hardening.py`, `test_authz_patterns.py`, `test_hardening_lows.py`, `test_imaging_patient_nullable.py` and `test_worker_inbox_sweep.py`.
