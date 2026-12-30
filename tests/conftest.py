from __future__ import annotations

import shutil

import fakeredis
import pytest


@pytest.fixture(scope="session")
def _empty_db(tmp_path_factory):
    """A database with the schema and no rows, copied for each test: creating every table
    from scratch is most of what a small test would otherwise spend its time on."""
    from sqlalchemy import create_engine

    import orchestrator.models  # noqa: F401  (register mappers)
    from orchestrator.db import Base

    path = tmp_path_factory.mktemp("schema") / "empty.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


_shared_app = None


@pytest.fixture
def settings(tmp_path, monkeypatch, _empty_db):
    db_path = (tmp_path / "test.db").as_posix()
    shutil.copy(_empty_db, db_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("INGEST_TOKEN", "test-token")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/15")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("PROVIDER", "local")

    from orchestrator.db import init_engine
    from orchestrator.settings import get_settings, reset_settings_cache

    reset_settings_cache()
    s = get_settings()
    engine = init_engine(s)
    yield s
    engine.dispose()
    reset_settings_cache()


@pytest.fixture
def app(settings):
    """One app per process: routes and templates are the same for every test, and compiling
    them dominates the run time. Everything that differs lives in the settings and database."""
    global _shared_app
    if _shared_app is None:
        from orchestrator import create_app

        _shared_app = create_app(settings)
    _shared_app.config.update(TESTING=True, SETTINGS=settings)
    return _shared_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def fake_redis(monkeypatch):
    fr = fakeredis.FakeRedis(decode_responses=True)
    # real Redis answers NOGROUP before a worker has ever connected; fakeredis returns junk
    fr.xgroup_create("scrape.jobs", "workers", id="0", mkstream=True)
    monkeypatch.setattr("orchestrator.queue.build_redis", lambda *a, **k: fr)
    return fr


@pytest.fixture
def db_session(settings):
    from orchestrator.db import session_scope

    with session_scope() as s:
        yield s
