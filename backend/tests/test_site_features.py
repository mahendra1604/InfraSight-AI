"""Notifications and reminders, hindrance register, working calendar, S-curve, site photos and the weekly report."""
import io
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from app import notify, plan_pdf, weekly
from tests.helpers import make_image
from tests.test_planning import clock, day_report, dpr, draft_plan  # noqa: F401  (clock is a fixture)


def approved(client, manager, reading=None, **form):
    plan = draft_plan(client, manager, reading, **form)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    return client.get(f"/api/workplans/{plan['id']}", headers=manager).json()


def inbox(client, headers):
    return client.get("/api/notifications", headers=headers).json()


def send_day_report(client, engineer, *entries, work_date=None):
    text = chr(10).join(f"{name}: {progress}% complete" if progress is not None else f"{name}: {today} {unit} today"
                     for name, progress, today, unit in entries)   # the values must be in the text (grounding check)
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=day_report(*entries))):
        return client.post("/api/daily-reports", headers=engineer,
                           data={"text": text, **({"work_date": work_date} if work_date else {})}).json()["id"]


# ---------------------------------------------------------------------------
# Notifications, reporting board, reminders
# ---------------------------------------------------------------------------
def test_the_workflow_tells_each_person_what_to_do(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    plan = draft_plan(client, manager)
    ready = inbox(client, manager)
    assert ready["unread"] == 1 and ready["items"][0]["kind"] == "plan_draft"
    assert ready["items"][0]["link"] == f"Day plans?plan={plan['id']}" and ready["items"][0]["project_code"] == "DEMO"

    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    told = inbox(client, engineer)["items"][0]
    assert told["kind"] == "plan_approved" and "task(s) for you" in told["title"] and told["link"] == "My day?date=2026-11-24"

    clock["today"] = date(2026, 11, 24)
    board = client.get("/api/reporting-status", headers=manager).json()
    assert board["summary"] == {"expected": 1, "reported": 0, "missing": 1}
    assert board["rows"][0]["username"] == "engineer" and board["rows"][0]["state"] == "missing"
    assert client.post("/api/reporting-status/remind", json={}, headers=engineer).status_code == 403
    assert client.post("/api/reporting-status/remind", json={}, headers=manager).json()["sent"] == ["engineer"]
    assert inbox(client, engineer)["items"][0]["kind"] == "reminder"
    assert client.get("/api/reporting-status", headers=manager).json()["rows"][0]["reminded"]

    job_id = send_day_report(client, engineer, ("Site clearing", None, 1000, "sqm"), ("Kerb stones", 10, None, None))
    board = client.get("/api/reporting-status", headers=manager).json()
    assert board["rows"][0]["state"] == "reported" and board["rows"][0]["summary"]["met"] == 2
    arrived = inbox(client, manager)["items"][0]
    assert arrived["kind"] == "day_report" and "Engineer" in arrived["title"] and arrived["link"] == "Report review"

    client.post("/api/reports/approve-batch", json={"job_id": job_id, "only_matching": False}, headers=manager)
    reviewed = inbox(client, engineer)["items"][0]
    assert reviewed["kind"] == "reviewed" and "2 value(s) confirmed" in reviewed["body"]

    marked = client.post("/api/notifications/read", json={}, headers=engineer).json()
    assert marked["marked"] >= 3 and marked["unread"] == 0


def test_automatic_reminders_go_out_once_after_the_reminder_hour(client, login, clock, monkeypatch):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    approved(client, manager)
    clock["today"] = date(2026, 11, 24)
    monkeypatch.setenv("REMINDER_HOUR", "18")
    assert notify.send_due_reminders(datetime(2026, 11, 24, 17, 0)) == 0
    assert notify.send_due_reminders(datetime(2026, 11, 24, 18, 5)) == 1
    assert notify.send_due_reminders(datetime(2026, 11, 24, 19, 0)) == 0          # once a day
    assert [n["kind"] for n in inbox(client, engineer)["items"]].count("reminder") == 1
    send_day_report(client, engineer, ("Site clearing", None, 1000, "sqm"), work_date="2026-11-24")
    clock["today"] = date(2026, 11, 25)
    assert notify.send_due_reminders(datetime(2026, 11, 25, 18, 5)) == 1          # a new day


# ---------------------------------------------------------------------------
# Hindrance register
# ---------------------------------------------------------------------------
def test_hindrance_register_counts_working_days_per_party(client, login, clock):
    manager, engineer, viewer = (login(client, u, f"{u}123") for u in ("manager", "engineer", "viewer"))
    approved(client, manager)
    clock["today"] = date(2026, 12, 3)
    base = {"category": "land", "description": "Land at km 0.4 not handed over", "responsible": "client"}
    first = client.post("/api/hindrances", json={**base, "start_date": "2026-11-25", "activity_id": "W02"}, headers=engineer)
    assert first.status_code == 201 and first.json()["status"] == "open" and first.json()["critical"]
    assert first.json()["days"] == 8                                   # 25 Nov – 3 Dec, Mon–Sat
    assert inbox(client, manager)["items"][0]["kind"] == "hindrance"
    client.post("/api/hindrances", json={**base, "category": "weather", "description": "Heavy rain",
                                         "responsible": "force_majeure", "start_date": "2026-11-26",
                                         "end_date": "2026-11-27"}, headers=engineer)
    client.post("/api/hindrances", json={**base, "category": "equipment", "description": "Excavator breakdown",
                                         "responsible": "contractor", "start_date": "2026-11-30", "impact": "slowed"},
                headers=engineer)
    assert client.post("/api/hindrances", json={**base, "start_date": "2026-12-09"}, headers=engineer).status_code == 422
    assert client.post("/api/hindrances", json={**base, "start_date": "2026-11-25", "activity_id": "A999"},
                       headers=engineer).status_code == 422
    assert client.post("/api/hindrances", json={**base, "start_date": "2026-11-25"}, headers=viewer).status_code == 403

    register = client.get("/api/hindrances", headers=viewer).json()
    assert register["open"] == 2 and register["totals"]["client"]["stopped_days"] == 8
    assert register["totals"]["force_majeure"]["stopped_days"] == 2 and register["totals"]["contractor"]["slowed_days"] == 4
    assert register["excusable_critical_days"] == 8                    # rain was site-wide but inside the land hindrance days

    hid = first.json()["id"]
    assert client.patch(f"/api/hindrances/{hid}", json={"end_date": "2026-12-01"}, headers=engineer).status_code == 403
    closed = client.patch(f"/api/hindrances/{hid}", json={"end_date": "2026-12-01", "resolution": "Land handed over"},
                          headers=manager).json()
    assert closed["status"] == "closed" and closed["days"] == 6 and closed["closed_by"] == "manager"
    assert client.patch(f"/api/hindrances/{hid}", json={"status": "open"}, headers=manager).json()["status"] == "open"
    csv_text = client.get("/api/hindrances.csv", headers=viewer).text
    assert "Land / right of way not available" in csv_text and "Excavator breakdown" in csv_text

    # an open hindrance is a known issue of its activity for the delay model and the re-plan
    risk = {p["activity_id"]: p for p in client.get("/api/predictions", headers=manager).json()["predictions"]}
    assert risk["W02"]["features"]["previous_delays"] >= 1
    replan = client.post("/api/workplans/replan", json={}, headers=manager).json()
    reasons = next(r["reasons"] for r in replan["risk"]["activities"] if r["activity_id"] == "W02")
    assert any("Hindrance" in r or "issue" in r.lower() for r in reasons)


# ---------------------------------------------------------------------------
# Working calendar
# ---------------------------------------------------------------------------
def test_plans_skip_holidays_and_closures(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    assert client.post("/api/calendar", json={"start_date": "2026-11-25", "name": "Local festival"}, headers=engineer).status_code == 403
    client.post("/api/calendar", json={"start_date": "2026-11-25", "name": "Local festival"}, headers=manager)
    client.post("/api/calendar", json={"start_date": "2026-11-30", "end_date": "2026-12-01", "name": "Site closed for audit",
                                       "kind": "closure"}, headers=manager)
    assert client.post("/api/calendar", json={"start_date": "2026-12-02", "end_date": "2026-12-01", "name": "x y"},
                       headers=manager).status_code == 422
    plan = approved(client, manager)
    days = {t["work_date"] for t in plan["tasks"]}
    assert not days & {"2026-11-25", "2026-11-30", "2026-12-01"}
    assert plan["risk"]["summary"]["closed_days"] == 3
    assert any("holidays or site closures" in c["text"] for c in plan["risk"]["checks"])
    clock["today"] = date(2026, 11, 25)
    day = client.get("/api/day", headers=engineer).json()
    assert day["closed"] == "Local festival" and day["tasks"] == []

    calendar = client.post("/api/calendar/national-holidays", headers=manager).json()
    names = {(h["start_date"], h["name"]) for h in calendar["items"]}
    assert ("2026-08-15", "Independence Day") in names and ("2026-10-02", "Gandhi Jayanti") in names
    assert len(client.post("/api/calendar/national-holidays", headers=manager).json()["items"]) == len(calendar["items"])

    # a holiday added after approval shows the clash; the re-plan moves the work
    client.post("/api/calendar", json={"start_date": "2026-11-26", "name": "Bandh"}, headers=manager)
    assert client.get("/api/calendar", headers=manager).json()["planned_on_closed_days"] == ["2026-11-26"]
    replan = client.post("/api/workplans/replan", json={}, headers=manager).json()
    replan_tasks = client.get(f"/api/workplans/{replan['id']}", headers=manager).json()["tasks"]
    assert replan_tasks and "2026-11-26" not in {t["work_date"] for t in replan_tasks}
    closure = next(h for h in client.get("/api/calendar", headers=manager).json()["items"] if h["name"] == "Bandh")
    assert all(h["name"] != "Bandh" for h in client.delete(f"/api/calendar/{closure['id']}", headers=manager).json()["items"])


# ---------------------------------------------------------------------------
# Weighted progress and the S-curve
# ---------------------------------------------------------------------------
def test_s_curve_follows_the_plan_and_confirmed_reports(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    demo_curve = client.get("/api/progress/s-curve", headers=manager).json()
    assert demo_curve["source"] == "schedule planned dates" and demo_curve["points"]
    plan = approved(client, manager)
    curve = client.get("/api/progress/s-curve", headers=manager).json()
    assert curve["source"] == "approved day-wise plan" and curve["weights_method"] == "planned working days"
    planned = [p["planned"] for p in curve["points"]]
    assert planned == sorted(planned) and planned[-1] == 100

    clock["today"] = date(2026, 11, 24)
    job_id = send_day_report(client, engineer, ("Site clearing", None, 1000, "sqm"))
    client.post("/api/reports/approve-batch", json={"job_id": job_id, "only_matching": False}, headers=manager)
    curve = client.get("/api/progress/s-curve", headers=manager).json()
    today = next(p for p in curve["points"] if p["date"] == "2026-11-24")
    assert today["actual"] == curve["actual_today"] > 0 and curve["spi"] is not None and curve["forecast_finish"]
    assert all("actual" not in p for p in curve["points"] if p["date"] > "2026-11-24")
    summary = client.get("/api/summary", headers=manager).json()
    assert summary["actual"] == curve["actual_today"] and "weighted" in summary["method"]

    # a manager can weight by BOQ amount instead
    for activity_id, amount in (("W01", 1), ("W02", 0), ("W03", 0), ("W04", 0), ("W05", 0)):
        client.post(f"/api/activities/{activity_id}/weight", json={"weight": amount}, headers=manager)
    weighted = client.get("/api/summary", headers=manager).json()
    assert weighted["actual"] == 50.0 and "manager-set weights" in weighted["method"]
    assert plan["id"]


# ---------------------------------------------------------------------------
# Site photos
# ---------------------------------------------------------------------------
def _photo_with_exif(taken: str) -> bytes:
    from PIL import Image

    image = Image.open(io.BytesIO(make_image("site photo", fmt="JPEG")))
    exif = Image.Exif()
    exif[306] = taken
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


def test_site_photos_are_evidence_for_an_activity_and_day(client, login, clock):
    manager, engineer, viewer = (login(client, u, f"{u}123") for u in ("manager", "engineer", "viewer"))
    approved(client, manager)
    clock["today"] = date(2026, 11, 24)
    files = [("files", ("kerbs.jpg", _photo_with_exif("2026:11:24 10:42:00"), "image/jpeg")),
             ("files", ("old.jpg", _photo_with_exif("2026:10:02 09:00:00"), "image/jpeg"))]
    added = client.post("/api/photos", files=files, data={"activity_id": "W05", "caption": "Kerb line at km 0.2"},
                        headers=engineer)
    assert added.status_code == 201, added.text
    first, second = added.json()["photos"]
    assert first["taken_at"] == "2026-11-24T10:42:00" and not first["taken_other_day"] and second["taken_other_day"]
    assert client.post("/api/photos", files=[("files", ("x.jpg", b"not an image", "image/jpeg"))],
                       headers=engineer).status_code == 422
    assert client.post("/api/photos", files=files[:1], data={"activity_id": "A999"}, headers=engineer).status_code == 422
    assert client.post("/api/photos", files=files[:1], data={"work_date": "2026-11-30"}, headers=engineer).status_code == 422
    assert client.post("/api/photos", files=files[:1], headers=viewer).status_code == 403

    gallery = client.get("/api/photos?activity_id=W05&date=2026-11-24", headers=viewer).json()
    assert len(gallery) == 2 and gallery[0]["activity_name"] == "Kerb stones"
    thumb = client.get(f"/api/photos/{first['id']}/image", headers=viewer)
    full = client.get(f"/api/photos/{first['id']}/image?size=full", headers=viewer)
    assert thumb.headers["content-type"] == "image/jpeg" and len(thumb.content) < len(full.content)

    other = client.post("/api/projects", json={"name": "Other works", "code": "OTH"}, headers=manager).json()["id"]
    assert client.get(f"/api/photos/{first['id']}/image", headers={**manager, "X-Project-Id": str(other)}).status_code == 404
    assert client.delete(f"/api/photos/{first['id']}", headers=viewer).status_code == 403
    assert client.delete(f"/api/photos/{first['id']}", headers=engineer).json()["deleted"] == first["id"]


# ---------------------------------------------------------------------------
# Weekly client report
# ---------------------------------------------------------------------------
def test_weekly_report_has_progress_work_hindrances_photos_and_next_week(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    approved(client, manager)
    clock["today"] = date(2026, 11, 24)
    job_id = send_day_report(client, engineer, ("Site clearing", None, 1000, "sqm"))
    client.post("/api/reports/approve-batch", json={"job_id": job_id, "only_matching": False}, headers=manager)
    client.post("/api/hindrances", json={"category": "utility", "description": "Water main to be shifted", "responsible": "third_party",
                                         "start_date": "2026-11-24", "activity_id": "W03"}, headers=engineer)
    client.post("/api/photos", files=[("files", ("a.jpg", make_image("drain", fmt="JPEG"), "image/jpeg"))],
                data={"activity_id": "W01"}, headers=engineer)
    clock["today"] = date(2026, 11, 28)
    project_id = client.get("/api/project", headers=manager).json()["id"]
    html = weekly.weekly_html(project_id, date(2026, 11, 28), [])
    assert "Week 22 Nov 2026 – 28 Nov 2026" in html and "<svg" in html and "S-curve" in html
    assert "Site clearing" in html and "Water main to be shifted" in html and "Third party" in html
    assert "data:image/jpeg;base64," in html and "Plan for the next 7 days" in html and "Kerb stones" in html


@pytest.mark.skipif(plan_pdf.find_browser() is None, reason="PDF printing needs Edge or Chrome")
def test_weekly_report_pdf(client, login, clock):
    from pypdf import PdfReader

    manager = login(client, "manager", "manager123")
    approved(client, manager)
    response = client.get("/api/reports/weekly.pdf?week_end=2026-11-28", headers=manager)
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages)
    assert "weekly progress report" in text.lower() and "DEMO" in text
