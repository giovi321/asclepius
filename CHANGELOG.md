# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.2.0] - 2027-01-02

No upgrade steps and no database migration.

### Added

- Italian for the dashboard, the pipeline progress card and the pipeline
  status strip (#171).

### Security

- Updated the development dependency `minimatch` to 11.0.31, which fixes a
  denial-of-service problem. The app itself does not use it (#210).

## [2.1.4] - 2026-12-30

Bug fix. No upgrade steps and no database migration.

### Fixed

- A lab report of a few pages could be sent to the model in one request, and a
  local model then ran into its time limit and stored no results. Documents are
  now split into smaller parts.

## [2.1.3] - 2026-12-30

Bug fixes. No upgrade steps and no database migration.

### Fixed

- Text read directly from a PDF kept long runs of spaces between columns. They
  used up the text the model sees, so a lab report could be stored as another
  document type without its results.
- Requests to Ollama now ask for a context of 8192 tokens. Ollama's own default
  is often 4096, and it cut off longer documents without an error. This needs
  slightly more graphics memory.

## [2.1.2] - 2026-12-29

Bug fixes. No upgrade steps and no database migration.

### Fixed

- PDFs that contain their own text were read as images when a vision model was
  the selected OCR provider, which could store wrong or invented lab values.
  Their own text is now used with every OCR provider. Scanned pages are still
  read by the selected provider. Documents processed earlier are not changed:
  reprocess them to correct them.
- Filtering the document or imaging list by patient, and the chat for a
  patient, failed with "No access" for admins without an explicit grant on
  that patient.

## [2.1.1] - 2026-12-29

Bug fixes and dependency updates. No upgrade steps and no database migration.

### Changed

- Updated the frontend, backend and documentation packages. The i18next
  update includes security fixes.

### Fixed

- A job that started while settings were being saved could read an incomplete
  settings file. The file is now replaced in one step.
- A diagnosis or specialty used only by a medical event was visible in the
  normalization list to users without access to that patient.
- Suggestions for related documents failed with "No access" for admins without
  an explicit grant on the patient.

## [2.1.0] - 2026-12-29

Adds undo for merges. No upgrade steps: the new `norm_merges` table is
created at startup and existing data is not changed.

### Added

- Undo for merges of normalization entries (lab tests, specialties,
  diagnoses, medications, doctors and facilities). **Merge history** lists
  past merges, and undo restores the merged entries, their aliases and their
  linked records. Records changed after the merge are left alone and listed.
  Merges applied before this version cannot be undone (#186).

### Fixed

- Merging or deleting a diagnosis or specialty that a medical event uses
  failed with an error. A merge now moves the event to the merged entry, and
  deleting an entry clears it from the event.

## [2.0.2] - 2026-12-29

Bug fix. No upgrade steps and no database migration.

### Fixed

- "Auto-merge with AI" could propose merging a percentage into the absolute
  count or concentration of the same test, for example "Lymphocytes (%)" and
  "Lymphocytes (absolute)". The test names and their units are now compared
  first, and the AI model receives each lab test's units (#180).

## [2.0.1] - 2026-12-29

Bug fixes. No upgrade steps and no database migration.

### Fixed

- The pipeline worker used the settings it had at startup, so a provider
  enabled or changed in the web UI could be ignored until a restart. Each
  job now starts with the saved settings (#172).
- "Auto-merge with AI" could propose merging a urine test into the blood test
  of the same name, for example "pH (urine)" and "pH, Blood". Lab tests that
  name different specimens are no longer proposed together (#177).

## [2.0.0] - 2026-12-23

Security release. It fixes the findings of the December 2026 security audit,
moves the doctor-share container onto its own data and key, and starts the
localization of the web interface. The major version is for the upgrade: an
existing install does not start on the new compose file until the steps below
are done.

### Upgrading from 1.x

1. Back up the data directory (database and `settings.yaml`). Migrations run
   at startup and are forward-only; going back to 1.x means restoring this
   copy.
2. Generate a new `SHARE_SECRET_KEY` and add it to `.env`. It must differ
   from `SECRET_KEY`. Production also refuses secret keys copied from
   `.env.example`.
3. Create `./share-export` and `./share-state` next to `./data` and
   `chown 1000:1000` both (your `PUID:PGID` if you changed them).
4. Set `ASCLEPIUS_HOST_IP` in `.env` if anything outside the Docker host
   connects to the published ports, including a reverse proxy on another
   machine. The ports are now published on `127.0.0.1` by default; before,
   they were open on every interface.
5. Set `ASCLEPIUS_TRUSTED_PROXY_COUNT` if the number of reverse proxies in
   front of the app is not 1.
6. Take the new `docker-compose.yml` and run `docker compose up -d --build`.

Live doctor-share sessions and pending access codes are revoked once; doctors
request a new code. Share links keep working. Details are in "Upgrading to
the isolated share container" in the doctor shares guide.

### Added

- Animated indicators for AI work (chat replies, suggestions, auto-merge,
  share translation and running pipeline stages).
- The Email tab in Settings edits the doctor-share lock threshold and
  duration, the revoke ceiling and the largest translatable region.

- Infrastructure for localizing the web interface (i18next / react-i18next):
  typed keys with English as the source of truth, per-key fallback to English,
  and a per-browser language picker in Settings → Language, open to every
  user (the doctor-share translation settings in that tab stay admin-only).
  Navigation and page titles are translated to Italian; other screens follow
  in separate changes.
- Display option "Show lab test names as printed on the report" in
  Settings → Language (off by default, stored per browser). When on, lab
  result lists and tables show the printed name (canonical name on hover or in
  a second line); trend charts keep the canonical series name and list the
  printed names in the tooltip. Independently of the option, the chart series
  picker also matches printed names.

### Security

- The public share container no longer holds core's data or secrets. It
  mounts only the share export (read-only: active shares, allowlisted
  fields, copies of shared files, `share-settings.yaml`) and its own state
  directory, runs on a separate Docker network with no route to core, and
  gets a new, independent `SHARE_SECRET_KEY` instead of `SECRET_KEY`.
  `share-settings.yaml` carries only the share, SMTP and translation
  settings and the providers a doctor's translate request can resolve to;
  no OIDC, backup or core key. Core refuses to start in production without
  `SHARE_SECRET_KEY` (or with one equal to `SECRET_KEY`); the share
  container refuses to start if it is handed `SECRET_KEY`, and has no core
  database at all. Its HTTP errors reach the admin audit log as
  `http.error` with resource type `share-http`, share tokens redacted; the
  ingestion cursors live in the core database.
- The share container's translate worker no longer runs the idle inbox
  sweep. Before, it walked the inbox every ~30 s, queried the database for
  DICOM duplicates and tried to delete files (which the read-only vault
  mount blocked). Only the core container touches the inbox now, as the
  doctor-shares docs already stated.
- Python runtime dependencies are pinned in `backend/requirements.txt`,
  generated from the built image. The Dockerfile and CI install with
  `-c requirements.txt`, so a rebuild no longer pulls whatever is newest;
  Dependabot bumps the pins. pip-audit now audits the pinned set.
- Hardening and low-severity fixes:
  - OIDC login checks the returned `state` against the signed state cookie,
    uses PKCE (S256) and a nonce checked against the ID token (issuer,
    audience, expiry). Users are bound to the IdP's `(iss, sub)`; an existing
    unbound account is adopted once by username, after which another SSO
    identity claiming that username is refused. With `oidc.sync_roles` on, an
    identity in an admin role can re-link its account after the IdP user was
    recreated. Migration adds `users.oidc_issuer` / `users.oidc_sub`.
  - Client IP for login rate limiting and audit rows is the
    `X-Forwarded-For` entry `ASCLEPIUS_TRUSTED_PROXY_COUNT` (default 1) hops
    from the right, so forged left-hand entries no longer reset the limiter.
  - Production refuses secret keys copied from `.env.example` or the
    settings example.
  - Provider, credential, OCR and OIDC URLs must be http(s) and may not
    target link-local, cloud-metadata or reserved addresses. A stored API key,
    SMTP password or OIDC client secret is only reused against the address it
    was saved with; changing the address requires re-entering the secret.
    Connectivity test errors no longer include the remote response body;
    SMTP timeout is capped at 60 s.
  - `PATCH /settings` returns only the changed key names.
  - Non-admins get only picker fields of provider lists and `smtp.enabled`
    from `GET /settings`; credentials, general LLM and translation defaults
    are admin-only; `/users/{id}/access` is self or admin; pipeline status
    hides other patients' file names; normalization hides entries used only
    by patients the caller cannot access.
  - On-demand backups are written to a private temp file deleted after
    sending; backup downloads are audited.
  - OCR renders pages under a 40 MP cap, processes at most
    `pipeline.max_ocr_pages` (500) pages, and runs Tesseract, rendering and
    DICOM frame PNG conversion off the event loop; oversized DICOM frames are
    served raw and upscaled frames are capped at 64 MP.
  - `asclepius-core` runs with `no-new-privileges` and `cap_drop: ALL`
    (keeping only CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID for the root
    entrypoint prelude). Both services publish on `127.0.0.1` unless
    `ASCLEPIUS_HOST_IP` is set.
  - The setup wizard requires a setup token from the core log (or
    `ASCLEPIUS_SETUP_TOKEN`) and creates the first admin atomically.
  - `delete_event?delete_documents=true` deletes through the regular
    document delete (vault-contained paths, per-document write check).
  - Vault move matches folder prefixes exactly instead of with `LIKE`.
  - Chat answers only link to in-app documents and never render images;
    the pdf.js annotation layer is off in both PDF viewers.

- Core access control:
  - Vault `/tree`, `DELETE /file` and `/move` authorize the resolved path and
    reject `..` segments, so a non-admin can no longer list, delete or move
    another patient's files through `inbox/user-<id>/../..`.
  - Document delete never builds a path from `original_filename` (now
    validated on PATCH); move, relink and replace stay within what the caller
    owns; moving an unclassified document needs write access on it.
  - DICOM tags used in study paths are validated and the destination is
    checked to be inside the vault.
  - Unclassified imaging studies are visible only to admins and the uploader;
    study edits, links and reports need write access.
  - Chat runs model-written SQL on a read-only connection where a patient chat
    only sees that patient's rows and `users`/`sessions` are unreachable,
    with a 5 s statement timeout and a per-user rate limit (10/min, 300/day).
  - Uploads check access before writing; duplicate replies only identify the
    existing document to callers who can open it.
  - LLM extraction and patient auto-assign only see patients the uploader can
    write; LIKE wildcards in name matching are escaped.
  - A password or role change ends that user's sessions.
  - Viewers can no longer upload, edit events or change document links.

- Doctor share surface hardening:
  - The share container serves a share-only frontend build (no admin pages,
    routes or API calls) and never serves `/openapi.json`, `/docs` or
    `/redoc`. Core serves them only outside production.
  - Removed `POST /api/share/documents/{id}/translate`, a deprecated
    endpoint on the public surface that wrote core data.
  - Lab, medication and vaccination rows reach the doctor through a column
    allow-list instead of `SELECT *` (no internal ids, no vaccination lot
    number, no future columns).
  - Region translations are scoped to the share that asked for them, no
    longer return the region's OCR text, and are capped at
    `share.region_max_area_fraction` of the page (default 0.5, 422 above).
    "Translate current page" is hidden while the cap is below 1.0.
  - The URL token kept for copy-link and the manual OTP kept for read-back
    are encrypted at rest, OTP hashes are keyed, and share session rows store
    a hash of the cookie. Upgrading revokes live doctor sessions and pending
    codes once; doctors request a new code.
  - The `asclepius-share` compose service runs as `PUID:PGID` with
    `cap_drop: ALL`, `no-new-privileges` and a read-only root filesystem.

### Changed

- Core now writes a share export (`share-export/`, active shares only,
  allowlisted fields and copies of the shared files) and creates a share
  state store (`share-state/`), refreshed every 5 seconds. By default both
  sit next to the directory holding the database (`/data/share-export`,
  `/data/share-state` in the container); `ASCLEPIUS_SHARE_EXPORT_DIR` and
  `ASCLEPIUS_SHARE_STATE_DIR` override them.
- The doctor-share routes (`/api/share/...`) and share translate jobs read
  shared content only from the export and keep their live state (OTPs,
  sessions, queue, failure counters, audit rows, region translations and
  thumbnails) in the state store, in both run modes. The admin share views
  read and write that state store directly. Creating, extending, revoking
  or purging a share, and deleting or moving a shared document, rebuild the
  export before the request returns; if the rebuild after a revoke fails,
  the export is removed so every share link fails closed. Core copies audit
  rows, finished region translations and failure-ceiling revocations from
  the state store into its own database every 5 seconds, validating each
  row. Existing pending OTPs, sessions, queue entries and counters of
  active shares are copied once at the first start. The container that
  serves `/api/share` needs the export directory readable and the state
  directory writable.

- Deleting a patient no longer fails with a 500 when extracted records
  exist: their lab results, encounters, medications, vaccinations, imaging
  studies and chat history are deleted, documents and invoice items are
  unassigned, all in one transaction.

- The share-level OTP lockout is a timed lock: every
  `share.share_lockout_after_failed` (3) consecutive failures lock
  `request-otp` / `verify-otp` for `share.share_lockout_minutes` (15, 429 +
  `Retry-After`); the share is revoked at `share.share_revoke_after_failed`
  (10). Previously the third failure revoked the share.

- `POST /api/share/heartbeat` now answers 200 with `{"active": bool}`
  instead of an empty 204, so the doctor share page learns that its session
  ended without first collecting 401s.

- The published port's host interface is now configurable with
  `ASCLEPIUS_HOST_IP`, defaulting to `127.0.0.1`. Deployments that bind the
  containers to one interface no longer need a local edit to
  `docker-compose.yml`, which silently conflicts with any upstream change to
  that file and can be lost on a `git pull`. Set it in `.env` instead, e.g.
  `ASCLEPIUS_HOST_IP=10.0.0.5`. Before, the ports were published on every
  interface, IPv4 and IPv6.

- Dependency updates, including major versions of the Anthropic SDK (2.x),
  PyMuPDF (2.x), Pillow (13), RapidFuzz (4) and watchdog (7). The docs site
  overrides `css-select` and `domutils`, because `svgo` still pins versions
  with open advisories. Known open advisory: Pillow GHSA-rr9w-vmjp-9cg9 has no
  patched release yet; Asclepius does not use the affected `ImageMath` module.

### Fixed

- Lab test names are matched exactly after light normalization, no longer by
  similarity. The old matching could file different analytes together
  (ALT/AST, HDL/LDL) and put wrong values on trend charts. Urine tests (`U-`
  prefix) stay separate from blood tests. New spellings now create their own
  test; join them with Auto-merge on the normalization page. Results that
  1.x already filed under the wrong test are not corrected by the upgrade, so
  check the trend charts of similarly named tests.

- Earlier results attached to a lab report for comparison are no longer
  extracted as results of the current report.

- Section summaries and `*_en` fields follow the configured canonical output
  language instead of always being in English.

- Password managers no longer overwrite saved OIDC and provider credentials
  on the settings pages.

- Requests to api.openai.com send `max_completion_tokens`, which newer OpenAI
  models require. OpenAI-compatible servers still get `max_tokens`.

- Two containers starting at the same time on one database no longer fail
  when both add the same new column.

- Glucose tolerance curve points ("curva oraria dopo 30'", "T+60") resolve
  to one lab test again. Exact name matching gave each time point its own
  test, which broke the OGTT chart.

- Importing a DICOM study that matches no patient failed on fresh installs:
  `schema.sql` declared `imaging_studies.patient_id` NOT NULL while the
  ingest stores unclassified studies with a NULL patient. The column is now
  nullable, and a one-shot startup migration (`imaging_patient_nullable_v1`)
  rebuilds the table on databases created with the NOT NULL, keeping rows,
  imaging series, indexes and ids. Databases where the column is already
  nullable are left untouched.

- The frontend no longer repeats 401, 403 or 404 responses, which the public
  reverse proxy's fail2ban jail counts toward a 6-hour IP ban (10 in 2
  minutes, shared by everyone behind the same NAT). A doctor share page that
  outlived its session polled `GET /api/share/documents/{id}` every 4 seconds
  into 401s and got the IP banned. Every poll now pauses while the tab is
  hidden, backs off on errors and stops on 401/403/404; a 401 or 403 from a
  share endpoint ends the share session for the page, which shows a "session
  ended" screen and sends nothing further. The admin login page no longer
  polls pipeline status or loads the patient list while logged out, and both
  API clients refuse to send once five 401/403/404 responses have been seen in
  two minutes.

## [1.6.1] - 2026-09-09

A maintenance release. No feature work and no API or database change: it
restores CI, clears the open security advisories, and fixes a retry bug that
had made the Claude provider give up on the first transient network error.

Continuous integration had been failing on every pull request since
2026-07-24, in both cases because an external toolchain was resolved fresh on
each run with nothing pinning it. Thirteen dependency updates that had been
blocked behind that failure are included.

### Fixed

- CI is green again on pull requests. Two unpinned external toolchains had
  drifted and failed every open PR since 2026-07-24, none of it caused by the
  PRs themselves:
  - The `Backend` job pinned no ruff rule set, so it inherited ruff's
    defaults. Ruff 0.16.0 widened those defaults and the lint step began
    reporting 575 pre-existing findings across the backend. The enforced
    rules are now listed explicitly in `backend/pyproject.toml` as `E4`,
    `E7`, `E9`, `F`, which is what was actually being enforced before, so
    ruff upgrades no longer change what the gate checks.
  - The `Build & scan` job failed its Trivy HIGH/CRITICAL gate on two
    findings in build tooling the runtime image does not need: the base
    image's `setuptools` (CVE-2025-47273) and the `msgpack` copy vendored
    inside `pip` (GHSA-6v7p-g79w-8964). The image now upgrades `setuptools`
    and removes `pip` after installing the app. Upgrading `pip` would not
    have helped: every release to date vendors the same `msgpack` version.

- `ClaudeProvider` now retries transient network errors. The shared retry loop
  matched against `httpx` exception types only, but the Anthropic SDK catches
  those internally and re-raises its own `APIConnectionError` /
  `APITimeoutError`, so no Claude failure could ever match and every transient
  blip failed the call on the first attempt. Ollama and OpenAI, which drive
  `httpx` directly, were unaffected. `_transient_errors` is now a class
  attribute that `ClaudeProvider` extends with the SDK's own types.

- Frontend `js-yaml` forced to 4.3.2 via an npm `overrides` entry scoped to
  `@redocly/openapi-core`, closing three HIGH advisories (quadratic CPU
  consumption on crafted YAML). It could not be fixed by a version bump:
  `openapi-typescript` caps `@redocly/openapi-core` at `^1.34.6`, and every
  1.x pins `js-yaml` to exactly `4.2.0`. Redocly only moved to `js-yaml@^5`
  in 2.x, which `openapi-typescript` does not yet accept. Remove the override
  once it does. Build-time only: the package is a dev dependency used by
  `npm run gen:api` and never reaches the shipped bundle.

### Changed

- Thirteen dependency updates that had been blocked behind the CI failure,
  including the Anthropic SDK across a major version (0.116.0 -> 1.4.0), the
  24-package frontend group (React 19.2.8, Radix, axios, Vite, Vitest,
  ESLint), the 11-package backend group (FastAPI, uvicorn, pydantic, PyMuPDF,
  numpy), the docs site (Astro 7.3.2, sharp, svgo, postcss) and
  `actions/setup-node` / `actions/setup-python` v6 -> v7.
- The Anthropic SDK 1.x moves its HTTP layer from `httpx` to `httpx2`. No
  call-site change was needed: the app never hands `httpx` objects to the
  Anthropic client, and its own `httpx` usage (Ollama, OpenAI-compatible
  endpoints, OIDC, vision) is unaffected.

### Internal

- The runtime image no longer ships `pip`. Use `python -m ensurepip` inside a
  throwaway container if you need it for debugging; the image build now
  asserts that `ensurepip` and its bundled wheel survive, so that route is
  verified rather than assumed.

## [1.6.0] - 2026-07-13

Recorded after the fact: this section was missing from the file. Reconstructed
from the published release notes for the `v1.6.0` tag.

### Added

- Replace a document's stored file without re-running extraction, from the
  document detail menu (More actions -> Replace file...). The replacement may
  be a different file type than the original. Already-extracted data is kept:
  OCR text, extracted fields, lab results, links, sections and doctor-share
  memberships. File hash, page count and filename are recomputed to match the
  new file and the superseded file is removed. Old-file deletion is scoped to
  the document's own patient folder, so a file belonging to another record is
  never touched. Uploading bytes that already exist as another document is
  rejected with a 409.

### Changed

- Dependency updates across the frontend, the Python group and the docs site,
  plus `actions/checkout` v7. Regenerated the OpenAPI schema and the typed
  frontend bindings.

## [1.5.0] - 2026-07-10

The frontend rebuilt around phones. Until now the UI was desktop-first: a
fixed sidebar that left a 390px screen about a third of its width, tables up
to ten columns wide with no way to scroll them, viewers that only understood
a mouse, and hover-only controls that touch could never reach. This release
makes the app feel native on a phone without changing the desktop experience
or the information architecture — every page keeps the same URLs and the
same capabilities on both form factors. Frontend-only: no API or database
changes, no migration needed.

### Added
- A mobile app shell: overlay navigation drawer (closes on navigation, traps
  focus), top bar with a live pipeline chip and a patient switcher in thumb
  reach, safe-area and dynamic-viewport handling for notched phones.
- Touch gestures in the viewers. PDFs: pinch to zoom around your fingers,
  swipe to turn pages at fit zoom, double-tap to zoom, drag a region with a
  finger — including corner handles to refine the rectangle — for region
  translation on both the admin and doctor-share viewers. DICOM: one-finger
  stack scroll through frames, two-finger pan, pinch zoom, double-tap reset,
  and an opt-in windowing-drag mode (horizontal = width, vertical = center)
  with a live readout.
- Phone card layouts for every wide table (documents, imaging, shares,
  users, sessions, audit, normalization, lab results), with the desktop
  tables unchanged. Filters and sort live in bottom sheets with removable
  chips; documents gain an explicit selection mode with a sticky bulk-action
  bar and an upload button in thumb reach.
- "Take photo" upload on touch devices — photographing a paper report goes
  straight into the pipeline.
- Settings on phones is a drill-in list (like iOS Settings) instead of eight
  squeezed tabs; the same URLs keep working on both form factors.
- A design-token system derived from the logo: the brick red as the accent,
  neutrals tinted toward the logo's slate, semantic status colors, and a
  dark mode that follows the OS until you choose. The browser chrome color
  follows the theme.

### Changed
- Every dialog and popover now rides one overlay primitive that renders as a
  bottom sheet on phones and a centered dialog on desktop; toasts anchor to
  the bottom on phones. Confirmation dialogs use full-width stacked buttons
  on small screens.
- Route-level code splitting: the entry bundle dropped from 1.85 MB to
  0.45 MB (gzip 526 kB to 148 kB); pdf.js and the charting library now load
  only on pages that use them.
- Touch targets meet the 44px minimum on touch devices, controls that used
  to appear only on hover are always visible on touch, and form fields keep
  a 16px floor on phones so iOS stops auto-zooming into them.
- The doctor-share surface got the same treatment with its hardening intact:
  the language allowlist, the no-download viewer, one-time-code entry (with
  SMS autofill), and the session lifecycle are unchanged.

### Fixed
- Zooming a PDF or DICOM frame no longer flashes the background: the old
  render stays on screen until the new one is ready (snapshot overlay for
  PDFs, preload-and-swap for DICOM frames — which also smooths scrubbing).
- The pipeline queue's cancel button, the header metrics details, and the
  patient selector were unreachable on touch screens; all are tap-accessible
  now.
- Layout heights no longer fight mobile browser bars (100vh replaced with
  dynamic-viewport units throughout).

## [1.4.0] - 2026-06-13

A large internal refactor. Most of it is behaviour-preserving cleanup, but it
also closes several security holes and changes a few behaviours on purpose
(noted under Changed). The backend test suite and the frontend type-check/build
stayed green throughout.

### Security
- Medical events had no authorization at all. Every `/api/events` endpoint
  depended only on a valid session, so any logged-in account — including a
  viewer with no grant — could read, edit, and cascade-delete another patient's
  events and the documents linked to them. Every endpoint now checks patient
  access, the listing is scoped to the caller's patients, and deleting requires
  editor or owner.
- Backup and prompt endpoints were gated by login, not by role. A viewer-level
  account could download a full SQLite snapshot — every patient record, OTP, and
  password hash — through `GET /api/settings/backup` and the scheduled-backup
  endpoints, or rewrite the extraction prompts through `PUT`/`DELETE
  /api/settings/prompts`. These now require admin, enforced where the routers are
  mounted so a new handler cannot ship under-gated by accident. `GET
  /api/settings/logs` is admin-only for the same reason.
- More cross-tenant holes found during review: linking a document to an event
  never checked the document's patient (an IDOR that leaked the document's
  metadata back through the event view and could re-parent or cascade-delete
  another patient's file); `POST /documents/{id}/edit-with-ai`,
  `/generate-filename`, and the `/documents/{id}/link[s]` endpoints had no access
  check; the normalization "documents using this entry" listing returned every
  patient's filenames unscoped; and the normalization edit/merge/delete endpoints
  were open to any logged-in user (now editor or admin).
- Editing a patient's encounters or medications only required *some* grant on the
  patient, so a viewer could change them. Child-record writes now require editor
  or owner, matching the rule the rest of the document already used.
- Three error handlers (the two backup endpoints and the event-link handler)
  returned the raw exception text to the caller and logged nothing. They now log
  the traceback and return a generic message.

### Changed
- Background SQLite connections — the file watcher, pipeline workers, the prompt
  manager, and a few routes — were opened without the per-connection PRAGMAs, so
  `foreign_keys=ON` was never set and `ON DELETE CASCADE` silently did not fire.
  Deleting a document left its lab results, encounters, and other child rows
  orphaned. Every connection now goes through one helper that sets the PRAGMAs,
  with a test that fails if a raw connection reappears.
- The Claude provider now retries transient errors and honours JSON mode and
  per-request timeouts, like the Ollama and OpenAI providers. It previously made
  a single attempt and ignored those settings.
- A multi-page document now produces the same lab results, medications, and
  diagnoses regardless of which path processed it. The three merge strategies had
  drifted: the section path kept duplicate rows from overlapping page ranges, and
  the vision path dropped everything after the first page that had data. All three
  now concatenate and de-duplicate on the same keys.
- A custom classification or SQL-generation prompt set in Settings now applies on
  every path, including long (chunked) documents and the chat query. Those two
  ignored the override and used the built-in default.
- Admins can open imaging studies without an explicit grant on the patient,
  matching how every other module already treated admins.

### Internal
- Split the largest files into focused modules: `imaging/routes.py` (1121 lines),
  `share/service.py` (933), and the pipeline `extractor.py` (1161) on the backend,
  plus five oversized React pages/components on the frontend. Folded the
  duplicated authorization checks into one `authz` module, the per-provider LLM
  bodies into the base class, and the divergent vision image-IO and
  provider-resolution code into one place each.
- Added a backend characterization-test suite, and on the frontend an ESLint
  config and a Vitest harness (there were no frontend tests before). Both run in
  CI, and API responses on the main pages are now typed against the generated
  OpenAPI schema, so a backend field rename shows up as a frontend compile error.
- Extracted shared frontend building blocks the split pages reuse: a click-outside
  hook (previously inlined in a dozen components), date-formatting helpers, one
  pipeline-stage metadata table, and Modal/Button/ProviderSelect primitives that
  replace the per-component hand-rolled overlays.
- Removed dead code and four unused npm dependencies, deleted an orphaned
  `backend/Dockerfile`, and created the `idx_documents_event_date` index a schema
  comment had promised but never made.

### Fixed
- A region-translation timestamp rendered in the wrong timezone: a naive UTC value
  was parsed as local time. Backend timestamps now parse as UTC everywhere.
- The pipeline stage names disagreed across the three places they were shown
  (one view labelled a stage "Vision", another "Vision extraction"). They now come
  from one shared table.
- The diverged OCR-vs-vision image renderer could feed an Ollama vision model
  dimensions it rejected with a hard crash; both paths now use the same
  patch-aligned sizing.
- Error toasts showed "[object Object]" when the backend returned a validation
  error (FastAPI returns a 422 with an array of messages); they now show the
  actual text. The duplicated error-extraction snippet was folded into one helper.

## [1.3.0] - 2026-06-12

### Security
- Doctor-share surface: the doctor can no longer influence which OCR/LLM provider runs a translation. The `translate-region` (and deprecated `translate`) endpoints previously accepted `ocr_provider_id`/`llm_provider_id` in the request body; a hand-crafted request could route a patient's OCR'd region to any admin-enabled provider (e.g. a cloud LLM when the admin pinned a local one). Those fields are removed from the doctor request models — provider resolution is admin-only (per-share default → system default → first-enabled).
- Doctor document-detail endpoint now returns an explicit allow-list of fields instead of `doc.*` minus a denylist. The old shape leaked `insurance_company`, `insurance_policy`, billing, internal `tags`, the full un-watermarked `ocr_text`/`ocr_text_en` (a watermark bypass), `patient_slug`, and infra/model identifiers — and any future column would have leaked by default.

### Added
- Doctor shares: **add documents to an existing share** (`POST /api/shares/{id}/documents`). Build a share across several filter/search views — select a subset, click "Add these" on a share in the Share dialog, change the filter, and add the next subset to the same share. Same guard rails as creation (admin/owner only, every document must belong to the share's patient); revoked shares refuse additions and already-shared documents are skipped.
- Doctor shares: **permanently delete a share** (`DELETE /api/shares/{id}/purge`) via a new "Delete" action on the Shares dashboard. Removes the row plus its OTPs, sessions, queue entries, and audit history. Distinct from Revoke, which keeps the row flagged for the dashboard.

### Fixed
- Shares dashboard now LEFT JOINs users/patients when listing, so legacy/orphaned shares (whose creating user was deleted while FK enforcement was off — common for rows created before the revoke feature) appear in the list and can be purged instead of being silently invisible.

## [1.1.2] - 2026-05-09

### Added
- Settings page now hides admin-only tabs (Document Analysis, Pipeline, Language, Access & Identity, Backup, Logs) from non-admin users. Editors and viewers see only the "Table columns" tab. Direct navigation to an admin URL falls back to the default visible tab.
- `AuthContext` now exposes the current user's `role` so the UI can branch on it.

### Fixed
- The Users management tab now shows an "Admin access required" message instead of silently rendering empty when the listing endpoint returns 403. Admin gating in the Settings page is the primary defence; this is a fallback for direct URL access.

### Changed
- OIDC settings: the "Auto-create Users" description now spells out that auto-created users start with the 'editor' role and points to role sync / the Users tab for promotion to admin. This was not obvious before and led people to wonder why they couldn't manage settings after their first SSO login.

## [1.1.1] - 2026-05-09

### Fixed
- Settings: `ToggleField` no longer squashes the toggle when the description text wraps to multiple lines. Adds row gap and prevents the toggle button from being shrunk under flex layout. Affects every toggle on every settings tab.
- Settings: a failed save now shows the backend error detail in the toast description instead of silently displaying only "Failed to save settings", matching the error-surfacing pattern used elsewhere in the app.

## [1.1.0] - 2026-05-09

### Added
- OIDC: new `oidc.hide_password_login` setting. When enabled together with OIDC, the login page hides the username/password form so SSO is the only visible path. The `/api/auth/login` endpoint stays functional as a break-glass route if the IDP is unreachable.

### Fixed
- OIDC SSO login no longer crashes with `AttributeError: 'AsyncOAuth2Client' object has no attribute 'fetch_server_metadata'`. The discovery document is now fetched directly from `/.well-known/openid-configuration` via `httpx`.

## [1.0.0] - 2026-05-05

Initial public release.
