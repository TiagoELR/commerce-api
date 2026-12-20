"""Test fixtures. Requires a PostgreSQL database (see README)."""

from __future__ import annotations

import os

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://commerce:commerce@localhost:5432/commerce_test",
)
if "test" not in TEST_DATABASE_URL.rsplit("/", 1)[-1]:
    raise RuntimeError("Refusing to run tests against a non-test database")

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["ENVIRONMENT"] = "test"
os.environ["SECRET_KEY"] = "test-secret-key-with-at-least-32-characters"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["ALLOWED_HOSTS"] = '["*"]'
os.environ["CORS_ORIGINS"] = '["http://localhost:3000"]'

import fakeredis.aioredis  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

import app.core.redis as redis_module  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionFactory  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
async def engine():
    test_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield test_engine
    await test_engine.dispose()


@pytest.fixture(autouse=True)
async def clean_db(engine):
    yield
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
async def db_session():
    async with SessionFactory() as session:
        yield session


@pytest.fixture
async def db(db_session):
    """Alias used by tests that only assert persisted state."""
    return db_session


@pytest.fixture
async def client(monkeypatch):
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_module, "_client", fake_redis)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client
    await fake_redis.aclose()


PUBLIC_WEBHOOK_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def public_webhook_dns(monkeypatch):
    """Keep webhook URL validation hermetic: never depend on external DNS."""

    async def resolve(_host: str, _port: int) -> list[str]:
        return [PUBLIC_WEBHOOK_IP]

    monkeypatch.setattr("app.services.webhooks._resolve_host", resolve)


@pytest.fixture
def outbox(monkeypatch) -> dict[str, str]:
    box: dict[str, str] = {}

    async def capture_verification(_to: str, token: str) -> None:
        box["verify"] = token

    async def capture_reset(_to: str, token: str) -> None:
        box["reset"] = token

    monkeypatch.setattr("app.services.auth.send_verification_email", capture_verification)
    monkeypatch.setattr("app.services.auth.send_password_reset_email", capture_reset)
    return box
