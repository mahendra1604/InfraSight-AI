"""Hosted setup: the website and database on a server, the AI on a laptop (the AI reader, app.worker)."""
import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import db, worker
from tests.helpers import make_image
from tests.test_planning import clock, day_report, dpr  # noqa: F401  (clock is a fixture)

KEY = "worker-key-for-tests-0123456789"
AI_OK = {"available": True, "text_model": "qwen3:4b", "vision_model": "qwen3-vl:4b", "text_installed": True,
         "vision_installed": True, "warnings": []}


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setenv("AI_WORKER", "remote")
    monkeypatch.setenv("WORKER_KEY", KEY)
    monkeypatch.setenv("FILE_STORE", "db")
    from app import main

    main.WORKER.clear()
    yield
    main.WORKER.clear()


def run_reader(once: bool = True):
    """One pass of the real AI reader, talking to the app in-process (the models are mocked)."""
    from app.main import app

    server = worker.Server("http://server", KEY, "test-laptop")
    server.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://server/api",
                                      headers={"X-Worker-Key": KEY, "X-Worker-Name": "test-laptop"})
    with patch("app.qwen_service.status", new=AsyncMock(return_value=AI_OK)):
        asyncio.run(worker.run("http://server", KEY, "test-laptop", once=once, server=server))


def test_jobs_wait_for_the_ai_reader_and_are_finished_by_the_server(client, login, clock, hosted):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    status = client.get("/api/ai/status", headers=manager).json()
    assert status["mode"] == "remote" and not status["available"] and not status["worker"]["online"]

    job = client.post("/api/dpr/upload", data={"kind": "project", "text": "DETAILED PROJECT REPORT ..."}, headers=manager).json()
    assert job["status"] == "queued" and job["stage"] == "Waiting for the AI reader"
    assert client.get("/api/jobs/active", headers=manager).json() == {"active": 1, "running": 0, "queued": 1, "mode": "remote"}
    with db.session() as s:   # the file is kept in the database (a free host's disk is wiped on restart)
        assert s.get(db.AnalysisJob, job["id"]).stored_path.startswith("db:")

    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=dpr())) as llm:
        run_reader()
    assert llm.await_count == 1
    done = client.get(f"/api/jobs/{job['id']}", headers=manager).json()
    assert done["status"] == "done" and done["result"]["plan"]["items"] == 5, done["error"]
    assert any(n["kind"] == "plan_draft" for n in client.get("/api/notifications", headers=manager).json()["items"])
    status = client.get("/api/ai/status", headers=manager).json()
    assert status["available"] and status["worker"]["name"] == "test-laptop" and status["queued"] == 0

    plan_id = done["result"]["plan"]["id"]
    client.post(f"/api/workplans/{plan_id}/approve", json={}, headers=manager)
    clock["today"] = date(2026, 11, 24)
    reading = day_report(("Site clearing", None, 1000, "sqm"))
    daily = client.post("/api/daily-reports", data={"text": "Site clearing: 1000 sqm today"}, headers=engineer).json()
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=reading)):
        run_reader()
    result = client.get(f"/api/jobs/{daily['id']}", headers=engineer).json()["result"]
    assert result["created_reports"][0]["activity_id"] == "W01"           # matched on the reader, checked on the server
    assert result["verification"]["summary"]["met"] == 1


def test_the_reader_needs_the_key_and_unfinished_jobs_go_back_to_the_queue(client, login, hosted, monkeypatch):
    manager = login(client, "manager", "manager123")
    assert client.post("/api/worker/claim").status_code == 401
    assert client.post("/api/worker/claim", headers={"X-Worker-Key": "wrong"}).status_code == 401
    reader = {"X-Worker-Key": KEY}
    assert client.post("/api/worker/claim", headers=reader).status_code == 204          # nothing to do
    job = client.post("/api/dpr/upload", data={"kind": "project", "text": "DPR text"}, headers=manager).json()
    claim = client.post("/api/worker/claim", headers=reader).json()
    assert claim["job"]["id"] == job["id"] and claim["job"]["purpose"] == "dpr" and claim["activities"]
    assert client.get(f"/api/worker/jobs/{job['id']}/file", headers=reader).content == b"DPR text"
    assert client.post(f"/api/worker/jobs/{job['id']}/stage", json={"stage": "Reading section 1"}, headers=reader).json()["status"] == "running"
    assert client.get(f"/api/jobs/{job['id']}", headers=manager).json()["stage"] == "Reading section 1"

    monkeypatch.setenv("WORKER_STALE_S", "-5")   # the laptop went to sleep in the middle of the job
    again = client.post("/api/worker/claim", headers=reader).json()
    assert again["job"]["id"] == job["id"]
    with db.session() as s:
        assert s.get(db.AnalysisJob, job["id"]).attempts == 2
    client.post("/api/worker/claim", headers=reader)                      # third try
    assert client.post("/api/worker/claim", headers=reader).status_code == 204
    failed = client.get(f"/api/jobs/{job['id']}", headers=manager).json()
    assert failed["status"] == "failed" and "stopped three times" in failed["error"]
    assert client.post(f"/api/worker/jobs/{job['id']}/result", json={"reading": {}}, headers=reader).status_code == 409


def test_a_reader_failure_is_shown_to_the_uploader(client, login, hosted):
    manager = login(client, "manager", "manager123")
    job = client.post("/api/dpr/upload", data={"kind": "project", "text": "DPR"}, headers=manager).json()
    client.post("/api/worker/claim", headers={"X-Worker-Key": KEY})
    client.post(f"/api/worker/jobs/{job['id']}/fail", json={"error": "Ollama is not running"}, headers={"X-Worker-Key": KEY})
    assert client.get(f"/api/jobs/{job['id']}", headers=manager).json()["error"] == "Ollama is not running"
    assert client.get("/api/notifications", headers=manager).json()["items"][0]["kind"] == "job_failed"


def test_photos_are_kept_in_the_database_store(client, login, clock, hosted):
    engineer = login(client, "engineer", "engineer123")
    big = make_image("site", size=(3000, 2000), fmt="JPEG")
    added = client.post("/api/photos", files=[("files", ("big.jpg", big, "image/jpeg"))], headers=engineer).json()["photos"][0]
    full = client.get(f"/api/photos/{added['id']}/image?size=full", headers=engineer)
    from PIL import Image
    import io

    assert max(Image.open(io.BytesIO(full.content)).size) == 2048          # shrunk to fit a free database
    with db.session() as s:
        photo = s.get(db.Photo, added["id"])
        assert photo.stored_path.startswith("db:") and photo.thumb_path.startswith("db:")


def test_public_server_refuses_demo_passwords(anon_client, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("ADMIN_PASSWORD", "a-long-admin-password")
    db.secure_admin()
    assert anon_client.get("/api/auth/config").json()["demo_accounts"] == []
    refused = anon_client.post("/api/auth/login", json={"username": "manager", "password": "manager123"})
    assert refused.status_code == 403 and "demo password" in refused.json()["detail"]
    assert anon_client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 403
    assert anon_client.post("/api/auth/login", json={"username": "admin", "password": "a-long-admin-password"}).status_code == 200
    for _ in range(5):
        anon_client.post("/api/auth/login", json={"username": "admin", "password": "guess"})
    assert anon_client.post("/api/auth/login", json={"username": "admin", "password": "a-long-admin-password"}).status_code == 429
    from app import main

    main._failed_logins.clear()


def test_printable_pages_and_the_served_frontend(client, login, clock, tmp_path, monkeypatch):
    manager = login(client, "manager", "manager123")
    page = client.get("/api/day/sheet.pdf?as=html", headers=manager)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "<html" in page.text and "Content-Security-Policy" in page.text
    monkeypatch.setenv("PDF_BROWSER", "C:/no/such/browser.exe")
    missing = client.get("/api/reports/weekly.pdf", headers=manager)
    assert missing.status_code == 503 and missing.headers.get("x-printable") == "html"

    from app import main

    (tmp_path / "index.html").write_text("<!doctype html><title>InfraSight</title>", encoding="utf-8")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path))
    main.mount_frontend()
    try:
        assert "InfraSight" in client.get("/").text and client.get("/api/health").json()["status"] == "ok"
    finally:
        main.app.router.routes[:] = [r for r in main.app.router.routes if getattr(r, "name", "") != "frontend"]


SERVER_ONLY = r'''
import sys, os, json, importlib.abc
BLOCKED = {"torch", "sentence_transformers", "transformers", "rapidocr", "onnxruntime", "pypdfium2", "cv2"}
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"{name} is not installed on the server")
sys.meta_path.insert(0, Block())
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import db
db.configure(os.environ["DATABASE_URL"])
from app.main import app
from tests.test_planning import dpr
with TestClient(app) as c:
    h = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"username": "manager", "password": "manager123"}).json()["token"]}
    job = c.post("/api/dpr/upload", data={"kind": "project", "text": "DPR"}, headers=h).json()
    k = {"X-Worker-Key": os.environ["WORKER_KEY"]}
    claim = c.post("/api/worker/claim", headers=k).json()
    reading = {"document": {"kind": "text", "pages": 1, "methods": ["text"], "warnings": []}, "extraction": dpr(), "method": "text"}
    c.post(f"/api/worker/jobs/{job['id']}/result", json={"reading": reading}, headers=k)
    assert c.get(f"/api/jobs/{job['id']}", headers=h).json()["status"] == "done"
    for path in ("/api/predictions", "/api/progress/s-curve", "/api/site-model", "/api/day/sheet.pdf?as=html",
                 "/api/reports/weekly.pdf?as=html", "/api/hindrances", "/api/reporting-status"):
        r = c.get(path, headers=h)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    daily = c.post("/api/reports/upload", files={"file": ("r.txt", b"A102 Block A foundation concrete 70%", "text/plain")}, headers=h).json()
    c.post("/api/worker/claim", headers=k)
    entry = {"activity_id": None, "activity_text": "Block A foundation concrete", "progress": 70.0, "reporting_date": "2026-10-29",
             "evidence": "70%", "needs_review": False, "warnings": []}
    reading = {"document": {"kind": "text", "pages": 1, "methods": ["text"], "warnings": []}, "method": "text", "sheet": None,
               "extraction": {"entries": [entry], "warnings": [], "meta": {"model": "m"}}}   # no match from the reader: lexical fallback
    c.post(f"/api/worker/jobs/{daily['id']}/result", json={"reading": reading}, headers=k)
    result = c.get(f"/api/jobs/{daily['id']}", headers=h).json()["result"]
    assert result["created_reports"][0]["activity_id"] == "A102", result
print("SERVER-OK", sorted(m for m in sys.modules if m.split(".")[0] in BLOCKED))
'''


def test_the_light_server_never_needs_the_ai_libraries(tmp_path, model_dir):
    """The hosted image has no torch, OCR or PDF renderer: every server-side flow must work without them."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {**os.environ, "DATABASE_URL": f"sqlite:///{(tmp_path / 'server.db').as_posix()}", "AI_WORKER": "remote",
           "WORKER_KEY": KEY, "FILE_STORE": "db", "MATCHER_BACKEND": "lexical", "OCR_ENABLED": "false", "REMINDER_HOUR": "off",
           "JWT_SECRET": "test-secret-that-is-at-least-32-bytes-long", "MODEL_DIR": str(model_dir), "UPLOAD_DIR": str(tmp_path / "up")}
    env.pop("TEST_DATABASE_URL", None)
    done = subprocess.run([sys.executable, "-c", SERVER_ONLY], cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=600)
    assert "SERVER-OK []" in done.stdout, done.stdout[-2000:] + done.stderr[-3000:]
