"""Day-wise planning: DPR -> plan -> approval -> engineer day report -> verification -> re-plan."""
import copy
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app import planning
from app.planning import Calendar

DPR = {
    "project_name": "Ring Road Package 2", "start_date": None, "start_date_text": None,
    "completion_date": "2026-12-31", "completion_date_text": "31/12/2026",
    "answer": "Clearing, excavation, a drain, road base and kerbs.",
    "items": [
        {"name": "Site clearing", "category": "site_preparation", "quantity": 2000, "unit": "sqm", "duration_value": None,
         "duration_unit": None, "daily_rate": 1000, "start_after": [], "evidence": "2000 sqm @ 1000 sqm/day", "needs_review": False},
        {"name": "Earthwork excavation", "category": "earthworks", "quantity": 600, "unit": "cum", "duration_value": None,
         "duration_unit": None, "daily_rate": 100, "start_after": [], "evidence": "600 cum", "needs_review": False},
        {"name": "Drain D1 laying", "category": "drainage", "quantity": 300, "unit": "m", "duration_value": None,
         "duration_unit": None, "daily_rate": 25, "start_after": ["Earthwork excavation"], "evidence": "", "needs_review": False},
        {"name": "Road base course", "category": "road", "quantity": 1500, "unit": "m2", "duration_value": 2,
         "duration_unit": "weeks", "daily_rate": None, "start_after": [], "evidence": "", "needs_review": False},
        {"name": "Kerb stones", "category": "other", "quantity": None, "unit": None, "duration_value": None,
         "duration_unit": None, "daily_rate": None, "start_after": [], "evidence": "", "needs_review": False},
    ],
    "warnings": [], "meta": {"model": "qwen3:4b-instruct-2507-q4_K_M", "duration_s": 1.0, "attempts": 1},
}


def dpr():
    return copy.deepcopy(DPR)


def day_report(*entries):
    return {"document_type": "daily_progress_report", "report_date": None, "answer": "Day report.", "warnings": [],
            "meta": {"model": "qwen3:4b-instruct-2507-q4_K_M", "duration_s": 1.0, "attempts": 1},
            "entries": [{"activity_id": None, "activity_text": name, "progress": progress, "planned_progress": None,
                         "reporting_date": None, "issue": None, "quantity_done": None, "quantity_today": today,
                         "quantity_total": None, "quantity_unit": unit, "evidence": name, "needs_review": False, "warnings": []}
                        for name, progress, today, unit in entries]}


# ---------------------------------------------------------------------------
# Pure planning logic
# ---------------------------------------------------------------------------
def test_calendar_skips_non_working_days():
    six, five = Calendar(6), Calendar(5)
    saturday, monday = date(2026, 11, 28), date(2026, 11, 23)
    assert six.is_workday(saturday) and not five.is_workday(saturday)
    assert six.days(saturday, 2) == [saturday, date(2026, 11, 30)]          # Sunday skipped
    assert six.count(monday, date(2026, 12, 6)) == 12 and five.count(monday, date(2026, 12, 6)) == 10
    assert six.to_workdays(2, "weeks") == 12 and six.to_workdays(1, "months") == 26 and six.to_workdays(3, None) == 3
    with pytest.raises(planning.PlanError):
        Calendar(4)


def test_dpr_items_get_durations_sequence_and_flags():
    items, notes = planning.items_from_dpr(dpr(), Calendar(6))
    by_name = {i["name"]: i for i in items}
    assert [i["id"] for i in items] == ["W01", "W02", "W03", "W04", "W05"]
    assert by_name["Site clearing"]["duration_days"] == 2 and by_name["Site clearing"]["unit"] == "m2"
    assert by_name["Earthwork excavation"]["predecessors"] == ["W01"]                  # assumed construction order
    assert "sequence_assumed" in by_name["Earthwork excavation"]["flags"]
    assert by_name["Drain D1 laying"]["predecessors"] == ["W02"]                       # stated in the DPR
    assert "sequence_assumed" not in by_name["Drain D1 laying"]["flags"]
    assert by_name["Road base course"]["duration_days"] == 12 and by_name["Road base course"]["predecessors"] == ["W03"]
    kerbs = by_name["Kerb stones"]
    assert kerbs["duration_days"] == planning.DEFAULT_WORKDAYS and kerbs["flags"] == ["duration_assumed"]
    assert kerbs["predecessors"] == [] and planning.measure(kerbs) == (100.0, "%", False)
    assert notes == []


def test_sequence_not_written_in_the_dpr_is_dropped():
    """Recorded from the real qwen3:4b run on data/samples/sample_dpr.txt: the model added a sequence to item 9."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "data" / "samples" / "sample_dpr.txt").read_text(encoding="utf-8")
    read = [("Side drain D1, RCC 0.6 m x 0.6 m", ["Earthwork excavation in all soils"]),
            ("Box culvert at Km 0+640 (RCC, 2 cells)", ["Earthwork excavation in all soils"]),
            ("Granular sub-base (GSB), 200 mm", ["Side drain D1, RCC 0.6 m x 0.6 m"]),
            ("Wet mix macadam (WMM), 250 mm", ["Granular sub-base (GSB), 200 mm"]),
            ("Dense bituminous macadam and bituminous concrete", ["Wet mix macadam (WMM), 250 mm"]),
            ("Kerb stones and footpath", []),
            ("Road markings and signage", ["Dense bituminous macadam and bituminous concrete"])]   # invented
    items = [{"name": name, "start_after": list(after)} for name, after in read]
    notes = planning.ground_sequence(items, text)
    assert [bool(i["start_after"]) for i in items] == [True, True, True, True, True, False, False]
    assert len(notes) == 1 and notes[0].startswith("Road markings and signage")


def test_circular_sequence_is_broken_with_a_note():
    data = dpr()
    data["items"][1]["start_after"] = ["Drain D1 laying"]          # excavation after drain, drain after excavation
    items, notes = planning.items_from_dpr(data, Calendar(6))
    planning.schedule(items, date(2026, 11, 24), Calendar(6))       # no cycle left
    assert any("circular" in n for n in notes)


def test_schedule_tasks_and_risk():
    cal = Calendar(6)
    items, _ = planning.items_from_dpr(dpr(), cal)
    sched = planning.schedule(items, date(2026, 11, 24), cal)
    assert sched["critical_path"] == ["W01", "W02", "W03", "W04"] and sched["working_days"] == 32
    assert sched["activities"]["W02"]["start"] == "2026-11-26" and sched["activities"]["W02"]["finish"] == "2026-12-02"
    assert sched["finish"] == date(2026, 12, 30) and sched["activities"]["W05"]["float_days"] == 22
    tasks = planning.build_tasks(items, sched)
    drain = [t for t in tasks if t["activity_id"] == "W03"]
    assert len(drain) == 12 and sum(t["target"] for t in drain) == pytest.approx(300)
    assert drain[-1]["cumulative_target"] == 300 and drain[-1]["cumulative_percent"] == 100
    assert all(date.fromisoformat(t["work_date"]).weekday() != 6 for t in tasks)    # never on a Sunday
    risk = planning.assess(items, sched, tasks, cal, completion_date="2026-12-31")
    assert not any("after the completion date" in c["text"] for c in risk["checks"])
    assert any("assumed duration" in c["text"] for c in risk["checks"])
    kerbs = next(r for r in risk["activities"] if r["activity_id"] == "W05")
    assert any("No duration" in reason for reason in kerbs["reasons"])
    late = planning.assess(items, sched, tasks, cal, completion_date="2026-12-20")
    assert any("10 day(s) after the completion date" in c["text"] for c in late["checks"])


def test_boq_items_without_output_get_estimated_durations():
    data = dpr()
    data["items"][4].update({"name": "Kerb stones and footpath", "quantity": 1200, "unit": "m"})        # no output stated
    data["items"].append({"name": "Earthwork in excavation for roadway", "category": "earthworks", "quantity": 1000,
                          "unit": "cum", "duration_value": None, "duration_unit": None, "daily_rate": None,
                          "start_after": [], "evidence": "", "needs_review": False})
    data["items"].append({"name": "Providing TMT reinforcement", "category": "structure", "quantity": 12, "unit": "MT",
                          "duration_value": None, "duration_unit": None, "daily_rate": None, "start_after": [],
                          "evidence": "", "needs_review": False})
    cal = Calendar(6)
    items, _ = planning.items_from_dpr(data, cal)
    kerbs, earthwork, steel = items[4], items[5], items[6]
    assert (kerbs["duration_days"], kerbs["flags"], kerbs["norm"]) == (15, ["duration_estimated"], 80)   # 1200 m / 80 m a day
    assert (earthwork["duration_days"], earthwork["unit"]) == (4, "m3")                              # 1000 cum / 250
    assert (steel["unit"], steel["duration_days"]) == ("t", 6)                                       # MT = tonnes, 2 t a day
    assert planning.productivity_norm("Submersible pump", "nos") is None                             # no false "bm" match
    sched = planning.schedule(items, date(2026, 11, 24), cal)
    risk = planning.assess(items, sched, planning.build_tasks(items, sched), cal)
    assert any("typical one-crew output of 80 m/day" in r for row in risk["activities"] if row["activity_id"] == "W05"
               for r in row["reasons"])
    assert any("estimated from typical one-crew outputs" in c["text"] for c in risk["checks"])
    edited = planning.clean_items([{**kerbs, "duration_days": 12}], [kerbs])
    assert edited[0]["flags"] == []                                    # the manager confirmed it


def test_whole_units_are_planned_in_percent():
    data = dpr()
    data["items"][4].update({"quantity": 1, "unit": "nos", "duration_value": 5, "duration_unit": "weeks"})   # 1 culvert, 30 days
    items, _ = planning.items_from_dpr(data, Calendar(6))
    culvert = items[4]
    assert planning.measure(culvert) == (100.0, "%", False) and culvert["rate"] == pytest.approx(3.3333, abs=1e-3)
    assert planning.measure({"total_quantity": 40, "unit": "nos", "duration_days": 10})[1] == "nos"   # 4 a day is trackable


def test_invented_dates_are_dropped():
    """Recorded from the real model: a report without any date came back dated 09/11/2026, the prompt's example."""
    from app import pipeline

    entry = {"activity_text": "Site clearing", "reporting_date": "2026-11-09", "warnings": []}
    result = {"report_date": "2026-11-09", "entries": [entry], "warnings": []}
    pipeline.ground_dates(result, "Site clearing and grubbing: 1,050 sqm cleared today.")
    assert result["report_date"] is None and entry["reporting_date"] is None and "not in the document" in entry["warnings"][0]
    kept = {"report_date": "2026-11-09", "entries": [{"reporting_date": "2026-11-09"}], "warnings": []}
    pipeline.ground_dates(kept, "Date: 9th November 2026\nSite clearing: 1,050 sqm")
    assert kept["report_date"] == "2026-11-09" and kept["warnings"] == []


def test_verdicts():
    assert planning.classify(25, 25) == "met" and planning.classify(31, 25) == "ahead"
    assert planning.classify(18, 25) == "partial" and planning.classify(0, 25) == "no_progress"


# ---------------------------------------------------------------------------
# The whole workflow through the API
# ---------------------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    now = {"today": date(2026, 11, 23)}                     # a Monday
    monkeypatch.setattr(planning, "today", lambda: now["today"])
    return now


def upload_dpr(client, headers=None, **form):
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=dpr())) as llm:
        response = client.post("/api/dpr/upload", data={"kind": "project", "text": "DETAILED PROJECT REPORT ...", **form},
                               headers=headers or {})
    return response, llm


def test_full_day_plan_workflow(client, login, clock):
    manager = login(client, "manager", "manager123")
    engineer = login(client, "engineer", "engineer123")
    viewer = login(client, "viewer", "viewer123")

    # 1. Only managers upload a DPR; the AI reads it and a draft plan with risk analysis is created
    assert client.post("/api/dpr/upload", data={"kind": "project", "text": "x"}, headers=engineer).status_code == 403
    response, llm = upload_dpr(client, manager)
    assert response.status_code == 202 and llm.await_count == 1
    job = client.get(f"/api/jobs/{response.json()['id']}").json()
    assert job["status"] == "done", job["error"]
    plan_id = job["result"]["plan"]["id"]
    plan = client.get(f"/api/workplans/{plan_id}").json()
    assert plan["status"] == "draft" and plan["kind"] == "baseline" and plan["start_date"] == "2026-11-24"
    assert plan["finish_date"] == "2026-12-30" and plan["meta"]["project_name"] == "Ring Road Package 2"
    assert {i["assignee"] for i in plan["items"]} == {"engineer"}          # the only engineer is assigned
    assert plan["risk"]["summary"]["critical_path"] == ["W01", "W02", "W03", "W04"]

    # 2. The manager edits the draft (kerbs: 8 days instead of the assumed 10) and approves it
    items = plan["items"]
    items[4]["duration_days"] = 8
    edited = client.put(f"/api/workplans/{plan_id}", json={"items": items}, headers=manager).json()
    kerbs = next(i for i in edited["items"] if i["id"] == "W05")
    assert kerbs["flags"] == [] and len([t for t in edited["tasks"] if t["activity_id"] == "W05"]) == 8
    assert client.post(f"/api/workplans/{plan_id}/approve", json={}, headers=engineer).status_code == 403
    approved = client.post(f"/api/workplans/{plan_id}/approve", json={}, headers=manager).json()
    assert approved["status"] == "approved" and approved["schedule_import"]["added"] == 5
    project = client.get("/api/project").json()
    assert project["mode"] == "live" and project["code"] == "DEMO" and project["as_of"] == "2026-11-23"

    # 3. The engineer sees the day's tasks; future reports are refused
    clock["today"] = date(2026, 11, 24)
    day = client.get("/api/day", headers=engineer).json()
    assert {t["activity_id"]: t["target"] for t in day["tasks"]} == {"W01": 1000, "W05": 12.5}
    assert client.get("/api/day?date=2026-11-24", headers=viewer).status_code == 200
    assert client.post("/api/daily-reports", data={"text": "x", "work_date": "2026-11-25"}, headers=engineer).status_code == 422

    # 4. The engineer reports the day; the AI reading is checked against the day's targets
    reading = day_report(("Site clearing", None, 1000, "sqm"), ("Kerb stones", 5, None, None),
                         ("Earthwork excavation", None, 60, "cum"))
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=reading)):
        submitted = client.post("/api/daily-reports", headers=engineer, data={
            "text": "Site clearing: 1000 sqm cleared today.\nKerb stones: 5% complete.\nEarthwork excavation: 60 cum today."})
    assert submitted.status_code == 202
    verification = client.get(f"/api/jobs/{submitted.json()['id']}").json()["result"]["verification"]
    verdicts = {r["activity_id"]: r["verdict"] for r in verification["tasks"]}
    assert verdicts == {"W01": "met", "W05": "partial"}
    assert [u["activity_id"] for u in verification["unplanned"]] == ["W02"]
    assert verification["message"].startswith("1 of 2 planned task(s) met their target.")
    mine = client.get("/api/daily-reports", headers=engineer).json()
    assert mine[0]["verification"]["summary"]["met"] == 1 and mine[0]["report_status"] == {"pending": 3}
    states = {t["activity_id"]: t["state"] for t in client.get("/api/day", headers=engineer).json()["tasks"]}
    assert states == {"W01": "reported", "W05": "reported"}

    # 5. The manager approves everything that matches in one click; the re-plan waits for the rest
    batch = client.post("/api/reports/approve-batch", json={"only_matching": True}, headers=manager).json()
    assert len(batch["approved"]) == 1 and "still await review" in batch["replan"]["message"]
    pending = {r["activity_id"]: r for r in client.get("/api/reports").json() if r["status"] == "pending" and r["job_id"]}
    assert pending["W05"]["plan"]["verdict"] == "partial" and pending["W05"]["plan"]["target"] == 12.5
    client.post(f"/api/reports/{pending['W05']['id']}/review", json={"action": "approve"}, headers=manager)
    last = client.post(f"/api/reports/{pending['W02']['id']}/review", json={"action": "approve"}, headers=manager).json()

    # 6. Kerbs are behind and excavation is ahead, so a draft re-plan is ready for the manager
    replan = last["replan"]
    assert {d["activity_id"] for d in replan["deviations"]} == {"W02", "W05"} and replan["plan"]
    draft = client.get(f"/api/workplans/{replan['plan']['id']}").json()
    assert draft["kind"] == "replan" and draft["status"] == "draft" and draft["start_date"] == "2026-11-25"
    kerb_item = next(i for i in draft["items"] if i["id"] == "W05")
    assert kerb_item["carried_over"] and kerb_item["behind"] == 7.5
    assert any("Behind plan" in reason for row in draft["risk"]["activities"] if row["activity_id"] == "W05"
               for reason in row["reasons"])
    assert draft["risk"]["summary"]["finish_change_days"] == -1           # excavation ahead pulls the finish in
    client.post(f"/api/workplans/{draft['id']}/approve", json={}, headers=manager)

    # 7. Tomorrow's targets come from the re-plan; the baseline still drives "planned %"
    clock["today"] = date(2026, 11, 25)
    targets = {t["activity_id"]: t["target"] for t in client.get("/api/day", headers=engineer).json()["tasks"]}
    assert targets == {"W01": 1000, "W02": 90.0, "W05": 11.88}       # kerbs: 95 % left over 8 days
    activities = {a["id"]: a for a in client.get("/api/activities").json()}
    assert activities["W01"]["actual"] == 50 and activities["W01"]["planned"] == 100
    statuses = {p["id"]: p["status"] for p in client.get("/api/workplans").json()}
    assert statuses == {plan_id: "superseded", draft["id"]: "approved"}


def test_daily_report_without_a_plan_is_still_read(client, login, clock):
    engineer = login(client, "engineer", "engineer123")
    reading = day_report(("Block A foundation concrete", 70, None, None))
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=reading)):
        job_id = client.post("/api/daily-reports", data={"text": "Foundation 70%"}, headers=engineer).json()["id"]
    result = client.get(f"/api/jobs/{job_id}").json()["result"]
    assert result["created_reports"][0]["activity_id"] == "A102"
    assert result["created_reports"][0]["reporting_date"] == "2026-11-23"   # the plan day, not "today unknown"
    assert "no approved plan" in result["verification"]["message"]


def test_replan_from_current_progress_without_a_dpr(client, login, clock):
    manager = login(client, "manager", "manager123")
    plan = client.post("/api/workplans/replan", json={}, headers=manager).json()
    assert plan["kind"] == "replan" and plan["start_date"] == "2026-11-23"
    assert {i["id"] for i in plan["items"]} <= {a["id"] for a in client.get("/api/activities").json()}
    again = client.post("/api/workplans/replan", json={}, headers=manager).json()
    assert [p["id"] for p in client.get("/api/workplans").json()] == [again["id"]]   # the older draft is replaced
    client.post(f"/api/workplans/{again['id']}/discard", headers=manager)
    assert client.get("/api/workplans").json() == []


def test_users_are_managed_by_admins(client, login, clock):
    manager = login(client, "manager", "manager123")
    new = {"username": "engineer2", "display_name": "Second Engineer", "role": "engineer", "password": "secret12",
           "project_ids": [client.get("/api/project").json()["id"]]}                # joins the demo project's team
    assert client.post("/api/users", json=new, headers=manager).status_code == 403
    assert client.post("/api/users", json=new).status_code == 201                   # admin
    assert client.post("/api/users", json=new).status_code == 409
    assert "engineer2" in {u["username"] for u in client.get("/api/users", headers=manager).json()}
    login(client, "engineer2", "secret12")

    response, _ = upload_dpr(client, manager)
    plan_id = client.get(f"/api/jobs/{response.json()['id']}").json()["result"]["plan"]["id"]
    assert {i["assignee"] for i in client.get(f"/api/workplans/{plan_id}").json()["items"]} == {None}   # two engineers now
    client.post(f"/api/workplans/{plan_id}/assign", json={"assignee": "engineer2"}, headers=manager)
    client.post(f"/api/workplans/{plan_id}/assign", json={"assignee": "engineer", "activity_id": "W05"}, headers=manager)
    assert client.post(f"/api/workplans/{plan_id}/assign", json={"assignee": "viewer"}, headers=manager).status_code == 422
    tasks = client.get(f"/api/workplans/{plan_id}").json()["tasks"]
    assert {t["assignee"] for t in tasks if t["activity_id"] == "W05"} == {"engineer"}
    assert {t["assignee"] for t in tasks if t["activity_id"] != "W05"} == {"engineer2"}

    assert client.patch("/api/users/admin", json={"role": "viewer"}).status_code == 422
    assert client.delete("/api/users/admin").status_code == 422
    assert client.patch("/api/users/engineer2", json={"role": "viewer"}).json()["role"] == "viewer"
    assert client.delete("/api/users/engineer2").json()["deleted"] == "engineer2"
    actions = {a["action"] for a in client.get("/api/audit").json()}
    assert {"user_create", "user_update", "user_delete", "assign_plan"} <= actions


# ---------------------------------------------------------------------------
# Long documents: quick check, section choice (a 65-page audit report took 10 min and found nothing)
# ---------------------------------------------------------------------------
NARRATIVE = ("Audit observed that the department awarded the works before the approval of the detailed project report and "
             "that no justification was recorded for the increase in the cost of the project, which was not considered normal.\n")


def test_a_long_narrative_report_is_stopped_in_seconds_unless_forced(client, login):
    manager = login(client, "manager", "manager123")
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=dpr())) as llm:
        job_id = client.post("/api/dpr/upload", headers=manager, data={"kind": "project", "text": NARRATIVE * 200}).json()["id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed" and "does not look like a DPR" in job["error"] and llm.await_count == 0
    empty = {**dpr(), "items": [], "answer": "An audit of the planning of an irrigation project."}
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=empty)) as llm:
        job_id = client.post("/api/dpr/upload", headers=manager,
                             data={"kind": "project", "text": NARRATIVE * 200, "force": "true"}).json()["id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert llm.await_count == 2 and job["status"] == "failed"                   # stopped after the 2 richest sections
    assert "No work items" in job["error"] and "An audit of the planning" in job["error"] and "scope of work" in job["error"]
    assert "were not read" in job["error"]


def test_tender_text_full_of_days_and_months_is_not_counted_as_work():
    from app import pipeline

    rfp = "The consultant shall submit the inception report within 30 days and the final report within 24 months. " * 40
    assert pipeline.planning_score(rfp) == 0
    assert pipeline.planning_score("Earthwork in excavation 4,800 cum; drain 1,200 m; 12 nos culverts") == 3


def test_the_boq_of_a_long_dpr_is_read_wherever_it_is(client, login):
    from pathlib import Path

    manager = login(client, "manager", "manager123")
    boq = (Path(__file__).resolve().parents[2] / "data" / "samples" / "sample_dpr.txt").read_text(encoding="utf-8")
    long_dpr = NARRATIVE * 380 + boq                                # ~15 sections (typed limit 100,000 chars); BOQ last
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=dpr())) as llm:
        job_id = client.post("/api/dpr/upload", headers=manager, data={"kind": "project", "text": long_dpr}).json()["id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "done", job["error"]
    sent = [call.args[0] for call in llm.await_args_list]
    assert len(sent) <= 12 and any("BILL OF QUANTITIES" in chunk for chunk in sent)
    assert any("with the most quantities" in w for w in job["result"]["document"]["warnings"])


# ---------------------------------------------------------------------------
# Code-review fixes (23 Nov 2026): one test per finding
# ---------------------------------------------------------------------------
def draft_plan(client, manager, reading=None, **form):
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=reading or dpr())):
        response = client.post("/api/dpr/upload", data={"kind": "project", "text": "DETAILED PROJECT REPORT ...", **form},
                               headers=manager)
    job = client.get(f"/api/jobs/{response.json()['id']}").json()
    assert job["status"] == "done", job["error"]
    return client.get(f"/api/workplans/{job['result']['plan']['id']}").json()


def submit_day(client, engineer, text, *entries, work_date=None):
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=day_report(*entries))):
        job_id = client.post("/api/daily-reports", headers=engineer,
                             data={"text": text, **({"work_date": work_date} if work_date else {})}).json()["id"]
    return client.get(f"/api/jobs/{job_id}").json()["result"]


def test_invalid_engineer_blocks_approval_before_anything_changes(client, login, clock):
    manager = login(client, "manager", "manager123")
    plan = draft_plan(client, manager)
    before = {a["id"] for a in client.get("/api/activities").json()}
    response = client.post(f"/api/workplans/{plan['id']}/approve", json={"default_assignee": "viewer"}, headers=manager)
    assert response.status_code == 422 and "not an engineer" in response.json()["detail"]
    assert {a["id"] for a in client.get("/api/activities").json()} == before          # schedule untouched
    assert client.get(f"/api/workplans/{plan['id']}").json()["status"] == "draft"
    items = plan["items"]
    items[0]["total_quantity"] = "abc"
    assert client.put(f"/api/workplans/{plan['id']}", json={"items": items}, headers=manager).status_code == 422


def test_approving_one_plan_never_hides_another_drafts_tasks(client, login, clock):
    manager = login(client, "manager", "manager123")
    baseline = draft_plan(client, manager)
    replan = client.post("/api/workplans/replan", json={}, headers=manager).json()
    client.post(f"/api/workplans/{replan['id']}/approve", json={}, headers=manager)
    assert {t["status"] for t in client.get(f"/api/workplans/{baseline['id']}").json()["tasks"]} == {"planned"}


def test_deleted_or_demoted_users_lose_access_immediately(client, login, clock):
    client.post("/api/users", json={"username": "mgr2", "display_name": "Second Manager", "role": "manager", "password": "secret12"})
    token = login(client, "mgr2", "secret12")
    assert client.get("/api/users", headers=token).status_code == 200
    client.patch("/api/users/mgr2", json={"role": "viewer"})
    assert client.get("/api/users", headers=token).status_code == 403                 # same token, new role
    client.delete("/api/users/mgr2")
    assert client.get("/api/project", headers=token).status_code == 401


def test_printed_date_formats_are_all_recognised():
    from app import qwen_service

    text = "Date: 16-Nov-2026. Next visit 2026/11/17, review 18 Nov, 2026 and November 19, 2026."
    assert qwen_service.dates_in_text(text) == {"2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"}


def test_an_edited_draft_replan_is_never_replaced_automatically(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    plan = draft_plan(client, manager)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    clock["today"] = date(2026, 11, 24)
    submit_day(client, engineer, "Kerb stones: 5% complete.", ("Kerb stones", 5, None, None))
    draft = client.post("/api/workplans/replan", json={}, headers=manager).json()
    items = draft["items"]
    items[0]["duration_days"] += 1
    client.put(f"/api/workplans/{draft['id']}", json={"items": items}, headers=manager)
    pending = next(r for r in client.get("/api/reports").json() if r["status"] == "pending" and r["job_id"])
    replan = client.post(f"/api/reports/{pending['id']}/review", json={"action": "approve"}, headers=manager).json()["replan"]
    assert "was kept" in replan["message"] and replan["plan"]["id"] == draft["id"]
    assert client.get(f"/api/workplans/{draft['id']}").json()["status"] == "draft"


def test_second_dpr_gets_new_ids_instead_of_taking_over_activities(client, login, clock):
    manager = login(client, "manager", "manager123")
    first = draft_plan(client, manager)
    client.post(f"/api/workplans/{first['id']}/approve", json={}, headers=manager)
    other = dpr()
    other["items"][0]["name"] = "Bridge piling"                    # W01 is "Site clearing" in the schedule
    second = draft_plan(client, manager, other, force="true")
    names = {i["id"]: i["name"] for i in second["items"]}
    assert names["W06"] == "Bridge piling" and names["W02"] == "Earthwork excavation"   # same name keeps its ID
    assert any("renumbered: W01 → W06" in n for n in second["notes"])
    assert client.post(f"/api/workplans/{second['id']}/approve", json={}, headers=manager).json()["status"] == "approved"


def test_replans_never_reuse_deleted_engineers(client, login, clock):
    manager = login(client, "manager", "manager123")
    client.post("/api/users", json={"username": "ravi", "display_name": "Ravi", "role": "engineer", "password": "secret12"})
    plan = draft_plan(client, manager)
    client.post(f"/api/workplans/{plan['id']}/assign", json={"assignee": "ravi"}, headers=manager)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    clock["today"] = date(2026, 11, 26)                            # ravi's past tasks keep his name
    client.delete("/api/users/ravi")
    replan = client.post("/api/workplans/replan", json={}, headers=manager).json()
    assert {i["assignee"] for i in replan["items"]} == {"engineer"}


def test_late_day_report_is_checked_against_its_own_day(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    plan = draft_plan(client, manager)
    client.post(f"/api/workplans/{plan['id']}/approve", json={}, headers=manager)
    clock["today"] = date(2026, 11, 25)
    tuesday = submit_day(client, engineer, "Site clearing: 1000 sqm cleared today.", ("Site clearing", None, 1000, "sqm"))
    client.post(f"/api/reports/{tuesday['created_reports'][0]['report_id']}/review", json={"action": "approve"}, headers=manager)
    # Monday's report arrives on Wednesday, after Tuesday was approved: once as a running total, once as the day's work
    total = day_report(("Site clearing", None, None, "sqm"))
    total["entries"][0]["quantity_done"] = 1000.0
    with patch("app.qwen_service.extract_from_text", new=AsyncMock(return_value=total)):
        job_id = client.post("/api/daily-reports", headers=engineer,
                             data={"text": "Site clearing: 1000 sqm so far.", "work_date": "2026-11-24"}).json()["id"]
    monday = client.get(f"/api/jobs/{job_id}").json()["result"]["verification"]
    assert [(t["verdict"], t["done"]) for t in monday["tasks"] if t["activity_id"] == "W01"] == [("met", 1000.0)]
    monday = submit_day(client, engineer, "Site clearing: 1000 sqm cleared today.", ("Site clearing", None, 1000, "sqm"),
                        work_date="2026-11-24")["verification"]
    assert [(t["verdict"], t["done"]) for t in monday["tasks"] if t["activity_id"] == "W01"] == [("met", 1000.0)]


# ---------------------------------------------------------------------------
# Report review (25 Nov 2026): scope as points; a real road DPR's surveys, km quantities and walls
# ---------------------------------------------------------------------------
REAL_SUMMARY = ("The document provides an executive summary of the Demwe-Brahmakund section of NH 13. It outlines the "
                "road's length (27.075 km) and the need for widening. The document does not contain any work items, "
                "quantities, durations, daily outputs, or sequences. The document outlines a range of consultancy "
                "services for preparing a DPR. The document outlines several work items, including longitudinal drains "
                "and W-Beam crash barriers. However, no quantities are explicitly stated. It outlines the road's length "
                "(27.075 km) and the need for widening.")


def test_scope_becomes_short_points_without_notes_about_the_document():
    points = planning.scope_points({"summary": REAL_SUMMARY})
    assert points == ["Road's length (27.075 km) and the need for widening.",
                      "Several work items, including longitudinal drains and W-Beam crash barriers."]
    model = planning.scope_points({"scope_points": ["Widen 27 km of NH 13 to two lanes", "Widen 27 km of NH-13 to two lanes",
                                                    "18.5 km of longitudinal drains"], "summary": REAL_SUMMARY})
    assert model == ["Widen 27 km of NH 13 to two lanes", "18.5 km of longitudinal drains"]


def test_real_road_dpr_items_surveys_days_and_kilometres():
    def item(name, quantity, unit, category="other"):
        return {"name": name, "category": category, "quantity": quantity, "unit": unit, "duration_value": None,
                "duration_unit": None, "daily_rate": None, "start_after": [], "evidence": "", "needs_review": False}
    reading = {"items": [item("Classified Traffic Volume Count", 1, "locations"), item("Traffic Volume Count (7 days)", 7, "days"),
                         item("Longitudinal Drains", 18.464, "Km", "drainage"), item("W-Beam Crash Barrier", 14.28, "Km", "road"),
                         item("1.5 M Breast Wall", 10790, "m", "structure"), item("Gabion Wall", 1600, "m", "structure"),
                         item("Way side amenity", None, None), item("Site establishment", 3, "days")]}
    items, notes = planning.items_from_dpr(reading, Calendar(5))
    names = {i["name"]: i for i in items}
    assert "Classified Traffic Volume Count" not in names and "Traffic Volume Count (7 days)" not in names
    assert any(n.startswith("Left out 2 item(s) that are surveys or studies") for n in notes)
    drains = names["Longitudinal Drains"]
    assert drains["flags"] == ["duration_estimated"] and (drains["norm"], drains["norm_unit"]) == (30, "m")
    assert drains["duration_days"] == 616 and drains["unit"] == "km"                     # 18,464 m / 30 m a day
    assert names["W-Beam Crash Barrier"]["duration_days"] == 286                        # 14,280 m / 50 m a day
    assert names["1.5 M Breast Wall"]["norm"] == 12 and names["Gabion Wall"]["norm"] == 15
    site = names["Site establishment"]                                                   # "3 days" is a duration
    assert site["total_quantity"] is None and site["duration_days"] == 3 and site["flags"] == []


def test_a_new_dpr_is_not_compared_with_the_previous_project(client, login, clock):
    manager = login(client, "manager", "manager123")
    first = draft_plan(client, manager)
    client.post(f"/api/workplans/{first['id']}/approve", json={}, headers=manager)
    other = dpr()
    other["items"][0]["name"] = "Bridge piling"
    second = draft_plan(client, manager, other, force="true")
    assert "finish_change_days" not in second["risk"]["summary"]
    assert not any(c["text"].startswith("The finish date moves") for c in second["risk"]["checks"])
    assert second["title"] == "Plan from detailed-project-report"
    from app import plan_pdf

    assert '<ul class="scope">' in plan_pdf.plan_report_html(first["id"], "en")
