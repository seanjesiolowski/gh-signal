import os
from datetime import datetime, timezone

# Set TEST_DATABASE_URL to run the suite against PostgreSQL (CI does). Otherwise
# it uses in-memory SQLite and skips tests marked `postgres`.
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL or "sqlite:///:memory:"

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import db as app_db
from app.models import Base


def pytest_configure():
    # The suite deletes every row, so refuse a database not named as a test one.
    if TEST_DATABASE_URL and "test" not in (make_url(TEST_DATABASE_URL).database or ""):
        pytest.exit("TEST_DATABASE_URL must name a database containing 'test'", returncode=2)


def pytest_collection_modifyitems(items):
    if TEST_DATABASE_URL:
        return
    skip = pytest.mark.skip(reason="requires PostgreSQL: set TEST_DATABASE_URL")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def alembic_config():
    return Config("alembic.ini")


@pytest.fixture(scope="session")
def postgres_engine(alembic_config):
    # Build the schema with the real migrations, not create_all, so they're tested.
    command.upgrade(alembic_config, "head")
    yield app_db.engine
    app_db.engine.dispose()


@pytest.fixture
def engine(request):
    if TEST_DATABASE_URL:
        eng = request.getfixturevalue("postgres_engine")
        _delete_all_rows(eng)
        yield eng
        _delete_all_rows(eng)
        return

    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    yield eng
    Base.metadata.drop_all(bind=eng)
    eng.dispose()


def _delete_all_rows(eng):
    with eng.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


@pytest.fixture
def db_sessionmaker(engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def db_session(db_sessionmaker):
    session = db_sessionmaker()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(engine, db_sessionmaker):
    app_db.engine = engine
    app_db.SessionLocal = db_sessionmaker

    from app.main import app, get_db

    def override_get_db():
        session = db_sessionmaker()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def make_event():
    def _make(
        id="1",
        type="PushEvent",
        actor="alice",
        repo="org/repo",
        created_at=datetime.now(timezone.utc),
    ):
        return {
            "id": id,
            "type": type,
            "actor": {"login": actor},
            "repo": {"name": repo},
            "created_at": created_at,
        }

    return _make
