"""Shared test fixtures.

The fixtures here intentionally:
- Force ``ASCLEPIUS_ENV=development`` so the strict secret / cookie
  validation does not fire during tests.
- Use a random-but-valid-length secret key so ``get_config`` accepts it.
- Disable ``cookie_secure`` so httpx's AsyncClient (which speaks plain
  HTTP to the ASGI app) receives the cookie back.
- Send ``X-Requested-With: XMLHttpRequest`` by default so requests pass
  the CSRF middleware.
"""

import asyncio
import os

import pytest
import pytest_asyncio
import aiosqlite
from httpx import ASGITransport, AsyncClient

# Must be set before any ``asclepius`` import — ``get_config`` runs at
# module load via the middleware stack.
os.environ["ASCLEPIUS_CONFIG_PATH"] = "nonexistent.yaml"
os.environ["ASCLEPIUS_ENV"] = "development"
os.environ["ASCLEPIUS_COOKIE_SECURE"] = "0"
os.environ["ASCLEPIUS_SECRET_KEY"] = "test-secret-key-that-is-at-least-32-chars-long"
os.environ["ASCLEPIUS_SHARE_SECRET_KEY"] = "test-share-secret-key-independent-of-the-core-key"


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture
async def tmp_vault(tmp_path):
    """Create a temporary vault directory structure."""
    vault = tmp_path / "vault"
    (vault / "inbox").mkdir(parents=True)
    (vault / "patients").mkdir(parents=True)
    (vault / "unclassified").mkdir(parents=True)
    return vault


@pytest_asyncio.fixture
async def db_path(tmp_path):
    """Create a temporary database path."""
    return str(tmp_path / "test.sqlite")


@pytest_asyncio.fixture
async def db(db_path):
    """Initialize a test database and return a connection."""
    from asclepius.db.init import initialize_database

    await initialize_database(db_path)

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        yield conn


# Shared headers for every authenticated request — mirrors the frontend
# axios defaults so CSRF middleware accepts the request.
_AUTH_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture(autouse=True)
def _share_export_dirs(tmp_path, monkeypatch):
    """Keep the share export and state directories inside each test's tmp
    dir. Their default is a sibling of the DB's parent directory, which
    under pytest is shared by every test of the run."""
    monkeypatch.setenv("ASCLEPIUS_SHARE_EXPORT_DIR", str(tmp_path / "share-export"))
    monkeypatch.setenv("ASCLEPIUS_SHARE_STATE_DIR", str(tmp_path / "share-state"))


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    """Clear the in-process login and chat rate limiters between tests."""
    from asclepius.auth import rate_limit
    from asclepius.chat import rate_limit as chat_rate_limit

    rate_limit._attempts.clear()
    chat_rate_limit.reset()
    yield
    rate_limit._attempts.clear()
    chat_rate_limit.reset()


@pytest_asyncio.fixture
async def app(db_path, tmp_vault):
    """Create a test FastAPI application."""
    os.environ["ASCLEPIUS_VAULT_PATH"] = str(tmp_vault)
    # Point the settings file at an isolated temp path. Endpoints that PATCH
    # settings (and the settings round-trip tests) persist YAML to
    # ASCLEPIUS_CONFIG_PATH; without this they would write a stray
    # ``nonexistent.yaml`` into the backend working tree.
    os.environ["ASCLEPIUS_CONFIG_PATH"] = os.path.join(os.path.dirname(db_path), "settings.yaml")

    # Override config
    from asclepius.config import get_config

    get_config.cache_clear()
    config = get_config()
    config.database.path = db_path
    config.vault.root_path = str(tmp_vault)
    config.vault.inbox_path = str(tmp_vault / "inbox")
    config.vault.patients_path = str(tmp_vault / "patients")
    config.vault.unclassified_path = str(tmp_vault / "unclassified")
    config.pipeline.watch_enabled = False

    # Override DB path in connection module
    from asclepius.db.connection import set_db_path

    set_db_path(db_path)

    # Initialize DB
    from asclepius.db.init import initialize_database

    await initialize_database(db_path)

    # Seed a deterministic admin user. We create it directly rather than
    # going through the setup wizard so individual tests can still exercise
    # the wizard when needed.
    from asclepius.auth.session import hash_password

    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute(
            "INSERT INTO users (username, password_hash, display_name, role) "
            "VALUES (?, ?, ?, 'admin')",
            ("admin", hash_password("admin-password"), "Administrator"),
        )
        await conn.commit()

    from asclepius.main import create_app

    application = create_app()
    return application


@pytest_asyncio.fixture
async def client(app):
    """Authenticated test client with the CSRF header pre-set."""
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=_AUTH_HEADERS,
    ) as ac:
        resp = await ac.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin-password"},
        )
        assert resp.status_code == 200, resp.text
        yield ac


@pytest_asyncio.fixture
async def unauthed_client(app):
    """Unauthenticated test client (no session cookie)."""
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=_AUTH_HEADERS,
    ) as ac:
        yield ac


@pytest_asyncio.fixture
async def make_user_client(app, db_path):
    """Factory fixture: create a user with a given global role (and optional
    per-patient grants) and return an authenticated client logged in as them.

    Usage::

        viewer, uid = await make_user_client(
            "viewer1", role="viewer", patient_grants={patient_id: "viewer"}
        )

    Non-admin users only reach a patient's data through an explicit
    ``user_patient_access`` grant, so most authorization tests need a second
    (non-admin) client alongside the default admin ``client`` fixture.
    """
    from asclepius.auth.session import hash_password

    created: list[AsyncClient] = []

    async def _make(username, role="viewer", password="pw-at-least-8", patient_grants=None):
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute("PRAGMA foreign_keys=ON")
            cur = await conn.execute(
                "INSERT INTO users (username, password_hash, display_name, role) "
                "VALUES (?, ?, ?, ?)",
                (username, hash_password(password), username, role),
            )
            uid = cur.lastrowid
            for pid, prole in (patient_grants or {}).items():
                await conn.execute(
                    "INSERT INTO user_patient_access (user_id, patient_id, role) VALUES (?, ?, ?)",
                    (uid, pid, prole),
                )
            await conn.commit()

        transport = ASGITransport(app=app)
        ac = AsyncClient(transport=transport, base_url="http://test", headers=_AUTH_HEADERS)
        resp = await ac.post("/api/auth/login", json={"username": username, "password": password})
        assert resp.status_code == 200, resp.text
        created.append(ac)
        return ac, uid

    yield _make

    for ac in created:
        await ac.aclose()


@pytest.fixture
def share_app(tmp_path, monkeypatch):
    """Build a fresh FastAPI app pointed at a throwaway sqlite + vault.

    Used by every share-flow test. Sync (vs the ``app`` fixture above
    which is async) because the share tests use the FastAPI TestClient,
    which manages its own loop via ASGI.
    """
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "inbox").mkdir()
    db_path = tmp_path / "asclepius.sqlite"

    monkeypatch.setenv("ASCLEPIUS_SECRET_KEY", "x" * 64)
    monkeypatch.setenv("ASCLEPIUS_ENV", "development")
    monkeypatch.setenv("ASCLEPIUS_DB_PATH", str(db_path))
    monkeypatch.setenv("ASCLEPIUS_VAULT_PATH", str(vault))
    monkeypatch.setenv("ASCLEPIUS_COOKIE_SECURE", "false")
    monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(tmp_path / "no_such_config.yaml"))

    from asclepius.config import get_config

    get_config.cache_clear()

    from asclepius.db.connection import set_db_path

    set_db_path(str(db_path))

    # The OTP rate limiter holds module-level per-IP / per-token deques.
    # Across a pytest process every TestClient request looks like it
    # comes from the same loopback IP, so without an explicit reset the
    # 11th OTP request anywhere in the suite trips the per-IP cap.
    from asclepius.share.rate_limit import _reset_otp_buckets

    _reset_otp_buckets()

    from asclepius.main import create_app

    return create_app(), vault, db_path
