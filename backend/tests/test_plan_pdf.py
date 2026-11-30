"""Printable day sheets, look-aheads and plan reports, and reading a filled day sheet back from a photo."""
import io
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app import plan_pdf
from tests.helpers import make_image
from tests.test_planning import clock, day_report, dpr, draft_plan  # noqa: F401  (clock is a fixture)

needs_browser = pytest.mark.skipif(plan_pdf.find_browser() is None, reason="PDF printing needs Edge or Chrome")


def approved_plan(client, manager, reading=None):
    plan = draft_plan(client, manager, reading)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    return plan


def test_day_sheet_has_targets_hand_fill_columns_code_and_translations(client, login, clock):
    manager = login(client, "manager", "manager123")
    reading = dpr()
    reading["items"][4]["name"] = "Kerb <script>alert(1)</script> stones"
    plan = approved_plan(client, manager, reading)
    html = plan_pdf.day_sheets_html(plan["project_id"], date(2026, 11, 24), "engineer", "te")
    assert f"IS-{plan['id']}-20261124-engineer" in html
    assert "Done today" in html and "ఈరోజు చేసిన పని" in html and "Remarks" in html
    assert "1,000 m²" in html and "10%" in html                       # site clearing and kerbs targets
    assert "&lt;script&gt;" in html and "<script>" not in html           # DPR text cannot inject markup
    assert "W02" in html and "25 Nov 2026" in html                       # next days
    assert "आज किया गया कार्य" in plan_pdf.day_sheets_html(plan["project_id"], date(2026, 11, 24), "engineer", "hi")
    with pytest.raises(ValueError):
        plan_pdf.day_sheets_html(plan["project_id"], date(2026, 11, 24), "engineer", "fr")


def test_manager_prints_one_sheet_per_engineer(client, login, clock):
    manager = login(client, "manager", "manager123")
    client.post("/api/users", json={"username": "ravi", "display_name": "Ravi", "role": "engineer", "password": "secret12"})
    plan = draft_plan(client, manager)
    client.post(f"/api/workplans/{plan['id']}/assign", json={"assignee": "ravi", "activity_id": "W05"}, headers=manager)
    client.post(f"/api/workplans/{plan['id']}/assign", json={"assignee": "engineer", "activity_id": "W01"}, headers=manager)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    html = plan_pdf.day_sheets_html(plan["project_id"], date(2026, 11, 24), None, "en")
    assert html.count('class="page"') == 2 and "IS-" in html and "-ravi" in html and "-engineer" in html
    empty = plan_pdf.day_sheets_html(plan["project_id"], date(2026, 11, 29), "engineer", "en")          # a Sunday
    assert "No tasks are planned for this day." in empty


def test_lookahead_and_plan_report_content(client, login, clock):
    manager = login(client, "manager", "manager123")
    plan = approved_plan(client, manager)
    ahead = plan_pdf.lookahead_html(plan["project_id"], date(2026, 11, 24), 7, "engineer", "en")
    assert "Tuesday, 24 Nov 2026" in ahead and "Monday, 30 Nov 2026" in ahead and "critical path" in ahead
    report = plan_pdf.plan_report_html(plan["id"], "en")
    assert "Day-wise plan report" in report and "Ring Road Package 2" in report and "Risk by activity" in report
    assert "Daily targets" in report and "W04" in report


@needs_browser
def test_pdf_downloads(client, login, clock):
    from pypdf import PdfReader

    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    plan = approved_plan(client, manager)
    response = client.get("/api/day/sheet.pdf?date=2026-11-24&assignee=someone-else&lang=te", headers=engineer)
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages)
    assert f"IS-{plan['id']}-20261124-engineer" in text                  # engineers always get their own sheet
    assert client.get("/api/day/lookahead.pdf?from=2026-11-24&days=7", headers=engineer).status_code == 200
    report = client.get(f"/api/workplans/{plan['id']}/report.pdf", headers=manager)
    assert report.status_code == 200 and report.content.startswith(b"%PDF")
    assert client.get("/api/workplans/999/report.pdf", headers=manager).status_code == 404
    assert client.get("/api/day/sheet.pdf?lang=fr", headers=engineer).status_code == 422


def test_without_a_browser_pdf_export_explains_itself(client, login, clock, monkeypatch):
    monkeypatch.setenv("PDF_BROWSER", "C:/no/such/browser.exe")
    engineer = login(client, "engineer", "engineer123")
    response = client.get("/api/day/sheet.pdf", headers=engineer)
    assert response.status_code == 503 and "Edge or Google Chrome" in response.json()["detail"]


def test_a_photo_of_a_filled_day_sheet_is_read_and_checked_against_its_own_day(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    plan = approved_plan(client, manager)
    clock["today"] = date(2026, 11, 25)                                  # Tuesday's sheet is photographed on Wednesday
    printed = f"INFRASIGHT AI Day sheet IS-{plan['id']}-20261124-engineer\nDAY SHEET Tuesday, 24 Nov 2026\nDone today Remarks"
    reading = day_report(("Site clearing", None, 1000, "sqm"), ("Kerb stones", None, 5, "%"))
    with patch("app.documents.ocr_image", return_value=(printed, 0.93)), \
            patch("app.qwen_service.extract_from_image", new=AsyncMock(return_value=reading)) as vision:
        job_id = client.post("/api/daily-reports", headers=engineer,
                             files={"file": ("sheet.jpg", make_image("DAY SHEET"), "image/png")}).json()["id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "done", job["error"]
    assert "filled InfraSight day sheet" in vision.await_args.args[1]   # the model is told to read only handwriting
    assert job["work_date"] == "2026-11-24"                              # taken from the sheet code
    verdicts = {t["activity_id"]: (t["verdict"], t["done"]) for t in job["result"]["verification"]["tasks"]}
    assert verdicts == {"W01": ("met", 1000.0), "W05": ("partial", 5.0)}  # 5 % of a 10 %-a-day target
    clearing = next(r for r in client.get("/api/reports").json() if r["activity_id"] == "W01" and r["job_id"] == job_id)
    assert clearing["needs_review"] and any("printed on the sheet" in w for w in clearing["warnings"])
