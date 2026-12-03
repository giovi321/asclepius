"""Pydantic schemas for every section of the Asclepius config file.

Pure data definitions — no I/O, no globals, no env reading. All of that
lives in :mod:`asclepius.config.resolver`.
"""

from pydantic import BaseModel

# Well-known placeholder that MUST NOT ship to production. We reject it at
# startup when running in production mode.
DEFAULT_SECRET_PLACEHOLDER = "change-me-in-production"

# Secret-key values that ship in the repo (settings example, .env.example)
# and so are public. Matched case-insensitively, exact or as a substring
# marker, by the production config check.
KNOWN_SECRET_PLACEHOLDERS = (
    DEFAULT_SECRET_PLACEHOLDER,
    "REPLACE_ME_WITH_A_RANDOM_48_CHAR_STRING",
)
SECRET_PLACEHOLDER_MARKERS = ("replace_me", "replace-me", "change-me", "changeme", "change_me")


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    # "development" or "production". Production enables strict checks
    # (secret-key validation, Secure cookies, CSRF header requirement).
    environment: str = "production"
    # Origins allowed by CORS. Only used in development; in production the
    # API and frontend are served from the same origin so CORS is disabled.
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://localhost:8070",
    ]
    # Max upload size in bytes (default 1 GB). DICOM studies routinely
    # exceed 100 MB; raising the default lets a single zip carrying a full
    # CT/MRI/US exam land in one request.
    max_upload_bytes: int = 1024 * 1024 * 1024
    # Allowed MIME type prefixes for uploads (detected by python-magic).
    allowed_upload_mime_prefixes: list[str] = [
        "application/pdf",
        "image/",
        "application/dicom",
        "application/octet-stream",  # some DICOM files
        "application/zip",
        "application/x-zip-compressed",
    ]
    # Max combined uncompressed size of a single zip upload, in bytes.
    # Defends against zip-bomb DoS by capping expansion before extraction
    # writes any member to disk.
    max_zip_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024
    # Number of reverse proxies in front of the app that append to
    # ``X-Forwarded-For``. The client IP used for rate limiting and the
    # audit log is the entry this many hops from the right; entries further
    # left are client-supplied and ignored. 0 = ignore the header and use
    # the TCP peer (then also unset uvicorn's FORWARDED_ALLOW_IPS=*).
    # Env: ASCLEPIUS_TRUSTED_PROXY_COUNT.
    trusted_proxy_count: int = 1


class DatabaseConfig(BaseModel):
    path: str = "/vault/asclepius.sqlite"


class VaultConfig(BaseModel):
    root_path: str = "/vault"
    inbox_path: str = "/vault/inbox"
    patients_path: str = "/vault/patients"
    unclassified_path: str = "/vault/unclassified"


class AuthConfig(BaseModel):
    # HMAC-like signing key for session cookies and OIDC state tokens.
    # In production this MUST be replaced with a strong random value (see
    # ``AppConfig.require_secure_defaults``).
    secret_key: str = DEFAULT_SECRET_PLACEHOLDER
    session_ttl_hours: int = 720
    # Mark cookies as Secure (HTTPS-only). Auto-enabled in production; can be
    # overridden for local HTTP testing via ``ASCLEPIUS_COOKIE_SECURE``.
    cookie_secure: bool = True
    cookie_samesite: str = "lax"  # "lax" | "strict" | "none"
    # Minimum password length accepted by the setup wizard / password change.
    min_password_length: int = 12
    # Login rate limit: max failed attempts per window per IP+username.
    login_max_attempts: int = 5
    login_window_seconds: int = 300


class OidcConfig(BaseModel):
    enabled: bool = False
    provider_url: str = ""  # e.g. https://auth.example.com/application/o/asclepius/
    client_id: str = ""
    client_secret: str = ""
    scopes: str = "openid profile email"
    # Auto-create user on first OIDC login
    auto_create_user: bool = True
    # Claim to use as username
    username_claim: str = "preferred_username"
    # Claim to use as display name
    display_name_claim: str = "name"

    # Role / group synchronisation. When ``sync_roles`` is true, the local
    # ``users.role`` is (re-)computed on every OIDC login from the groups or
    # roles the provider asserts in ``roles_claim``. This keeps the admin
    # cohort managed centrally in Authentik / Keycloak instead of getting
    # out of sync in the local DB.
    sync_roles: bool = False
    # Dotted path into the userinfo payload that holds the list of roles /
    # groups. Works for Authentik's default ``groups``, and for
    # Keycloak-style ``realm_access.roles`` (nested list).
    roles_claim: str = "groups"
    # Names of OIDC roles/groups that map to each local role. First match
    # wins in the order admin → editor → viewer. Case-sensitive.
    admin_roles: list[str] = []
    editor_roles: list[str] = []
    viewer_roles: list[str] = []
    # Local role granted when sync is on and no mapping matches.
    default_role: str = "viewer"
    # When true and ``enabled`` is true, the login page hides the
    # username/password form and shows only the SSO button. UI-only:
    # /api/auth/login stays functional as a break-glass path if the
    # IDP is unreachable.
    hide_password_login: bool = False


class CredentialEntry(BaseModel):
    """A shared connection/credential definition referenced by provider entries.

    One credential can be reused by multiple LLM/Vision/OCR entries (e.g. two
    models on the same Ollama server, or several models on the same OpenAI
    account). Edit the credential once and every referencing entry picks up
    the change.

    ``max_concurrent`` is the concurrency cap for this connection — all
    models sharing this credential share the same queue, matching how the
    physical resource actually behaves (one Ollama server has a fixed
    parallelism limit regardless of which model is loaded).
    """

    id: str = ""
    name: str = ""
    # ollama | vllm | claude | openai | google_vision | tesseract_remote
    type: str = "ollama"
    base_url: str = ""
    api_key: str = ""
    max_concurrent: int = 2
    # Retry policy for transient failures (timeouts, connection errors).
    # Moved from the global LlmConfig / VisionConfig so different endpoints
    # can have different policies (Claude's 429 behaviour is not the same as
    # Ollama timeouts).
    max_retries: int = 3
    retry_backoff_seconds: list[int] = [30, 60, 120]


class OcrProviderEntry(BaseModel):
    """A single OCR provider configuration."""

    id: str = ""
    type: str = "tesseract"  # tesseract, tesseract_remote, llm_vision, google_vision
    name: str = ""
    enabled: bool = True
    priority: int = 1
    # Shared connection (tesseract_remote, google_vision, llm_vision). Empty
    # for local Tesseract, which has no credentials.
    credential_id: str = ""
    # Tesseract settings
    language: str = "eng"
    # Remote Tesseract settings (legacy — prefer credential_id for new entries)
    remote_url: str = ""
    remote_api_key: str = ""
    # LLM Vision settings (llm_provider is the underlying type;
    # llm_model is the model name. credential_id supplies base_url + api_key.)
    llm_provider: str = "ollama"  # ollama, claude, openai
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    # Google Vision settings (legacy — prefer credential_id)
    google_vision_key: str = ""
    # Shared
    confidence_threshold: float = 0.7


class LlmProviderEntry(BaseModel):
    """A single LLM provider configuration."""

    id: str = ""
    type: str = "ollama"  # ollama, vllm, claude, openai
    name: str = ""
    enabled: bool = True
    priority: int = 1
    # Shared connection — when set, base_url/api_key are derived from it and
    # the concurrency cap comes from the credential's ``max_concurrent``.
    credential_id: str = ""
    base_url: str = "http://ollama:11434"
    model: str = "llama3.1"
    api_key: str = ""
    timeout: int = 120


class VisionLlmProviderEntry(BaseModel):
    """A single Vision-LLM provider configuration.

    Vision-LLM providers receive page images directly and return both the
    OCR'd text AND the structured classification/extraction in a single call,
    as an alternative to the OCR + text-LLM pipeline.
    """

    id: str = ""
    type: str = "claude"  # claude, openai, ollama
    name: str = ""
    enabled: bool = True
    priority: int = 1
    credential_id: str = ""
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout: int = 600


class GeneralLlmConfig(BaseModel):
    """Single model used for everything that isn't the document-analysis pipeline.

    Covers chat, auto-merge, auto-rename, link suggestion, event extraction,
    and document-edit AI. When ``credential_id`` is empty, those endpoints
    return 503. The concurrency cap comes from the credential.
    """

    credential_id: str = ""
    type: str = "ollama"  # same vocabulary as LlmProviderEntry.type
    model: str = ""
    timeout: int = 120


class OcrConfig(BaseModel):
    # Legacy flat fields (kept for backward compatibility during migration)
    engine: str = "tesseract"
    language: str = "eng"
    confidence_threshold: float = 0.7
    remote_url: str = ""
    remote_api_key: str = ""
    cloud_ocr_enabled: bool = False
    google_vision_key: str = ""
    llm_vision_provider: str = ""
    llm_vision_model: str = ""
    llm_vision_ollama_url: str = ""
    # Max concurrent vision-OCR page requests across the whole process. The
    # backing Ollama / OpenAI server typically runs one vision inference at
    # a time per model, so firing parallel reprocesses just builds a queue
    # that trips read timeouts — serialise locally instead.
    # ``1`` = fully serialised (default, safest for self-hosted Ollama).
    max_concurrent_vision_requests: int = 1
    # New: ordered provider list
    providers: list[OcrProviderEntry] = []
    # Default OCR provider id used by translation flows (admin-side
    # region-translate AND doctor-side share translates). Empty string
    # falls back to the first-enabled provider. Distinct from the
    # general default so users can dedicate a cheaper / faster engine
    # to translation work without touching the main extraction queue.
    translation_provider_id: str = ""


class LlmConfig(BaseModel):
    extraction_timeout: int = 120
    # Max concurrent LLM requests across all providers. Prevents flooding a
    # single Ollama/vLLM instance when the pipeline reprocesses multiple
    # documents in parallel. 1 = fully serialized.
    max_concurrent_requests: int = 2
    # Max output tokens for the extraction call. Lab panels with 20+ results
    # routinely exceed the old hard-coded 4k ceiling and the LLM truncates
    # mid-JSON. 16k covers typical panels with headroom; raise further in
    # settings.yaml if outlier documents hit the ceiling.
    extraction_max_output_tokens: int = 16384
    # Max output tokens for the classification call. Classification output
    # is small (doc_type, patient, dates, summary), so 4k is generous.
    classification_max_output_tokens: int = 4096
    # Retry behavior for transient failures (ReadTimeout, ConnectError) on
    # Ollama. The number of attempts is ``max_retries + 1`` — the first
    # attempt plus the retries. ``retry_backoff_seconds`` lists the sleep
    # between successive attempts; if shorter than ``max_retries``, the last
    # value is reused.
    max_retries: int = 3
    retry_backoff_seconds: list[int] = [30, 60, 120]
    # Ordered provider list — tried in priority order.
    providers: list[LlmProviderEntry] = []
    # Canonical output language — every free-form text field produced by the
    # LLM (summaries, canonical names, findings, notes, etc.) is forced into
    # this language via a prepended directive on every prompt. Defaults to
    # English to keep the historical behaviour.
    canonical_language: str = "English"
    # Default target language for on-demand translation flows (whole doc
    # + region). Doctors viewing a share link see this as the pre-selected
    # value in the language picker. Must be a member of
    # ``translation_allowed_languages``.
    translation_target_language: str = "English"
    # Allow-list of languages the doctor share view exposes in the picker
    # and that the backend will accept in translate requests. Restricted
    # at write time to a known subset.
    translation_allowed_languages: list[str] = [
        "English",
        "Italian",
        "German",
        "French",
        "Spanish",
        "Russian",
    ]
    # General-purpose LLM (non-pipeline). See GeneralLlmConfig.
    general: GeneralLlmConfig = GeneralLlmConfig()
    # Default LLM provider id used by translation flows. Same fallback
    # ladder as ``ocr.translation_provider_id``: empty -> first-enabled
    # ``providers`` entry. Lets the user pin translation to e.g. a
    # cheap remote model while extraction keeps using a local one.
    translation_provider_id: str = ""


class VisionConfig(BaseModel):
    """Vision-LLM flow configuration — alternative to OCR + text-LLM."""

    extraction_timeout: int = 600
    max_concurrent_requests: int = 2
    max_retries: int = 3
    retry_backoff_seconds: list[int] = [30, 60, 120]
    # Ordered provider list — tried in priority order.
    providers: list[VisionLlmProviderEntry] = []


class PipelineConfig(BaseModel):
    watch_enabled: bool = True
    poll_interval_seconds: int = 5
    retry_interval_seconds: int = 300
    max_retries: int = 3
    # Which extraction flow new uploads use by default: "ocr_llm" runs OCR
    # then a text LLM; "vision_llm" sends page images to a vision LLM for
    # single-step OCR+extraction. Per-document reprocess overrides this.
    default_flow: str = "ocr_llm"
    # Most PDF pages one document is OCR'd / sent to a vision model for.
    # Pages past this are skipped (logged), so a crafted many-thousand-page
    # PDF cannot keep the OCR worker busy indefinitely.
    max_ocr_pages: int = 500


class ShareConfig(BaseModel):
    """Settings for the doctor-share access flow.

    Shares grant a curated, read-only window onto selected documents to an
    outside doctor without giving them a real account. Sessions are absolute
    (no sliding refresh) so a stolen cookie cannot stay alive indefinitely.
    """

    # How long a verified doctor session lives before re-OTP is required.
    # Absolute, not sliding; activity does not extend it.
    session_ttl_minutes: int = 120
    # Idle threshold for the single-session lock. A session whose
    # ``last_seen_at`` is older than this is treated as dead: the
    # doctor's UI is bounced back to the landing page on the next
    # request, and the share's slot is freed for any queued waiter.
    # Activity is signalled by every authenticated API call plus an
    # explicit heartbeat ping while the page is visible.
    idle_timeout_minutes: int = 10
    # Lifetime of a queue token (set when a second device verifies an
    # OTP while a session is already active). Short enough that a
    # closed waiting tab cannot hold the slot, long enough that real
    # waits are tolerable.
    queue_ttl_minutes: int = 5
    # OTP code lifetime from the moment the doctor calls request-otp.
    otp_ttl_minutes: int = 10
    # Max OTP verify attempts per code before it locks (single-use anyway).
    otp_max_attempts: int = 5
    # Default share expiry when admin doesn't pass one explicitly.
    default_share_days: int = 7
    # Translate-endpoint rate limits (per-doctor-session).
    translate_per_session_seconds: int = 30  # debounce: 1 request per N seconds
    translate_per_share_per_hour: int = 20  # cost cap: max requests / share / rolling hour
    # Watermark intensity (0.0–1.0) for the diagonal stamp burned into PDFs.
    watermark_opacity: float = 0.20
    # Public origin used to build the share link the admin copies. When the
    # admin app and the share container live on different hostnames (the
    # split-mode deployment), the admin's host header is the LAN admin URL
    # and the doctor cannot reach it. Set this to the public share host
    # (e.g. ``https://med.example.com``) to pin every generated link to it.
    # Empty string keeps the legacy behaviour: derive origin from the
    # admin's request.
    public_base_url: str = ""
    # ── Email-OTP delivery (used when a share is created with
    # ``otp_delivery='email'``). The 30 s resend cooldown and the daily
    # cap layer on top of the per-IP / per-token hourly rate limit in
    # ``share/rate_limit.py``; without these, a leaked share URL could
    # be used to flood the doctor's inbox even though the OTP itself
    # cannot be brute-forced thanks to ``otp_max_attempts`` +
    # ``share_lockout_after_failed``.
    email_otp_subject: str = "Your access code for medical records"
    email_otp_body: str = (
        "Hello {recipient_label},\n\n"
        "Your one-time access code is: {code}\n\n"
        "This code expires in {expires_minutes} minutes. Enter it on the page\n"
        "your contact at {from_name} shared with you.\n\n"
        "If you did not expect this email, ignore it — the code is useless\n"
        "without the accompanying link.\n"
    )
    # Share-level OTP lockout. Applies to BOTH manual and email delivery.
    # Every ``share_lockout_after_failed`` consecutive verify failures lock
    # the share for ``share_lockout_minutes`` (verify and request-otp answer
    # 429 meanwhile). At ``share_revoke_after_failed`` consecutive failures
    # the share is revoked for good. Only a successful verify resets the
    # counter. A timed lock keeps a link-holder from bricking a share with
    # three wrong guesses; the hard ceiling still bounds brute force.
    share_lockout_after_failed: int = 3
    share_lockout_minutes: int = 15
    share_revoke_after_failed: int = 10
    # Hard cap on email-OTP requests per share per rolling 24 h. Cheap
    # SQL-counted: looks at ``document_share_audit`` for the
    # ``otp_email_sent`` rows tied to the share. Default 20 is well
    # above any sane real-world flow.
    email_otp_daily_cap: int = 20
    # Minimum seconds between two ``request-otp`` calls for the same
    # share when ``otp_delivery='email'``. Stacks on top of the existing
    # hourly per-token cap.
    email_otp_resend_cooldown_seconds: int = 30
    # ── Region-translation hardening (defence against prompt-injection
    # via OCR'd content in the selected region). None of these prevent
    # injection itself — the LLM has no tool-use anyway, so the worst a
    # successful injection can do is emit garbage. These knobs bound the
    # blast radius of "the LLM emits 100 KB of nonsense" or "the LLM
    # exfiltrates the system prompt 50 times":
    #
    # - ``max_translation_chars``: hard absolute cap on
    #   ``region_translations.translated_text`` length. Past this the
    #   stored text is truncated (and a ``[truncated]`` marker is
    #   appended) so a runaway LLM cannot bloat the DB.
    # - ``translation_max_expansion_ratio``: if the LLM output is more
    #   than this many times the OCR input length (with a small floor
    #   so short inputs are not flagged), the translation is rejected
    #   outright. Catches "OCR is 50 chars, output is 50 KB" cases.
    # - ``translation_audit_enabled``: when True, the worker emits a
    #   ``translate_region_done`` row to the share audit log with the
    #   SHA-256 of the OCR input + input/output lengths, so an admin
    #   can spot-check what doctors are translating without reading
    #   every translation by hand.
    max_translation_chars: int = 50_000
    translation_max_expansion_ratio: float = 10.0
    translation_audit_enabled: bool = True
    # Largest region a doctor may frame, as a fraction of the page area
    # (bbox w * h). Keeps the region-translate path from being used to pull
    # whole pages of text off a watermarked document. 1.0 disables the cap.
    region_max_area_fraction: float = 0.5


class SmtpConfig(BaseModel):
    """SMTP transport for outbound mail (currently used by the doctor-share
    email-OTP flow; other use cases can ride the same transport).

    Plaintext SMTP is rejected by the sender except when ``host`` is
    ``localhost``/``127.0.0.1`` (dev convenience). For production, set
    ``use_tls`` (implicit TLS, port 465) OR ``use_starttls`` (STARTTLS,
    port 587). Setting neither against a non-local host will fail at
    send time, not at config-load — this lets the UI surface a clear
    "Send test email" error rather than refusing to start the app.

    ``password`` can also be supplied via ``ASCLEPIUS_SMTP_PASSWORD`` so
    the secret never has to touch the YAML on disk in container deploys.
    """

    enabled: bool = False
    host: str = ""
    port: int = 587
    username: str = ""
    password: str = ""
    use_tls: bool = False  # implicit TLS (port 465)
    use_starttls: bool = True  # STARTTLS upgrade (port 587)
    from_address: str = ""
    from_name: str = "Asclepius"
    timeout_seconds: int = 15


class BackupConfig(BaseModel):
    """One scheduled backup job.

    The user picks what to include (database, vault, or both) via the two
    boolean flags. Retention is a single policy: keep the last N files OR
    everything newer than N days, not both.
    """

    directory: str = "/vault/backups"
    enabled: bool = False
    include_database: bool = True
    include_vault: bool = False
    schedule: str = "daily"  # "hourly" | "daily" | "weekly"
    retention_mode: str = "count"  # "count" | "days"
    retention_value: int = 7


class AppConfig(BaseModel):
    server: ServerConfig = ServerConfig()
    database: DatabaseConfig = DatabaseConfig()
    vault: VaultConfig = VaultConfig()
    auth: AuthConfig = AuthConfig()
    oidc: OidcConfig = OidcConfig()
    ocr: OcrConfig = OcrConfig()
    llm: LlmConfig = LlmConfig()
    vision: VisionConfig = VisionConfig()
    pipeline: PipelineConfig = PipelineConfig()
    backup: BackupConfig = BackupConfig()
    share: ShareConfig = ShareConfig()
    smtp: SmtpConfig = SmtpConfig()
    # Shared credentials referenced by LLM / Vision / OCR provider entries.
    credentials: list[CredentialEntry] = []
