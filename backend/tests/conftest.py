import os
import uuid

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def model_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("ml") / "models"


@pytest.fixture
def app_env(tmp_path, monkeypatch, model_dir):
    """Isolated settings: temp DB, uploads and model files; no OCR/embeddings downloads."""
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("MATCHER_BACKEND", "lexical")
    monkeypatch.setenv("OCR_ENABLED", "false")
    monkeypatch.setenv("JWT_SECRET", "test-secret-that-is-at-least-32-bytes-long")
    monkeypatch.setenv("MODEL_DIR", str(model_dir))
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("REMINDER_HOUR", "off")
    from app import db

    server = os.getenv("TEST_DATABASE_URL")   # e.g. postgresql+psycopg://user:pass@host/postgres: one database per test
    if not server:
        db.configure(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
        yield db
        db.engine.dispose()
        return
    from sqlalchemy import create_engine, text

    name = f"infrasight_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    db.configure(server.rsplit("/", 1)[0] + f"/{name}" + (("?" + server.split("?", 1)[1]) if "?" in server else ""))
    try:
        yield db
    finally:
        db.engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


@pytest.fixture
def anon_client(app_env):
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client(anon_client):
    """Signed in as admin (all permissions)."""
    anon_client.headers.update(_login(anon_client, "admin", "admin123"))
    return anon_client


@pytest.fixture
def login():
    return _login
