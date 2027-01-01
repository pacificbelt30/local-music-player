import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.database as app_database
from app.database import Base, get_db
from app.main import app
from app.tasks.celery_app import celery_app

# Unit tests must not wait for a real broker or Redis result backend.
celery_app.conf.update(broker_url="memory://", result_backend="cache+memory://")

TEST_DB_URL = "sqlite:///:memory:"


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    # Existing adapter unit tests mock YoutubeDL in-process. Process integration
    # tests explicitly remove this flag to exercise the production boundary.
    monkeypatch.setenv("YTDLP_CHILD", "1")
    monkeypatch.setattr("app.config.settings.data_path", tmp_path)

# StaticPool forces all sessions to share one connection so in-memory tables
# are visible across sessions and threads.
test_engine = create_engine(
    TEST_DB_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=test_engine)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture(autouse=True)
def patch_session_local():
    # Endpoints that bypass get_db (health, rescan) import SessionLocal directly;
    # patching the module attribute intercepts those runtime imports.
    # Sync tasks keep an imported alias, which must also be isolated when a
    # test imports the task module during collection instead of during setup.
    with patch.object(app_database, "SessionLocal", TestSessionLocal), \
         patch("app.tasks.sync_playlist.SessionLocal", TestSessionLocal):
        yield


@pytest.fixture
def db():
    session = TestSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def isolated_task_leases():
    from unittest.mock import MagicMock
    with patch("app.tasks.sync_playlist._redis.lock", side_effect=lambda *a, **k: MagicMock()), \
         patch("app.tasks.sync_playlist._redis.setex"), \
         patch("app.tasks.sync_playlist._redis.exists", return_value=False), \
         patch("app.tasks.download._redis.lock", side_effect=lambda *a, **k: MagicMock()):
        yield


@pytest.fixture(autouse=True)
def isolated_youtube_rate():
    # Replace Redis I/O only. Admission, refusal detection and retry logic run.
    from unittest.mock import MagicMock
    client = MagicMock()
    client.eval.return_value = 0
    client.pttl.return_value = -2
    client.pipeline.return_value.__enter__.return_value.get.return_value.pttl.return_value.execute.return_value = (None, -2)
    with patch("app.services.youtube_rate._client", client):
        yield client


@pytest.fixture
def staged_download():
    """Return a worker adapter that creates its declared output inside staging."""
    def make(metadata):
        def download(*, base_path, audio_format, **kwargs):
            path = base_path / f"fixture.{audio_format}"
            path.write_bytes(b"example")
            return {**metadata, "file_path": str(path), "file_format": audio_format}
        return download
    return make
