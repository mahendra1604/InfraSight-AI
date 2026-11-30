"""Several projects in one portal: each team sees only its own project, and nothing leaks between projects."""
import json
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import db
from tests.test_planning import clock, day_report, dpr  # noqa: F401  (clock is a fixture)

SCHEDULE = Path(__file__).resolve().parents[2] / "data" / "samples" / "schedule.csv"


def in_project(headers: dict, project_id: int) -> dict:
    return {**headers, "X-Project-Id": str(project_id)}


def read_dpr(client, headers, **form):
    with patch("app.qwen_service.extract_dpr_from_text", new=AsyncMock(return_value=dpr())):
        response = client.post("/api/dpr/upload", data={"kind": "project", "text": "DETAILED PROJECT REPORT ...", **form},
                               headers=headers)
    assert response.status_code == 202, response.text
    body = response.json()
    project_id = (body.get("project") or {}).get("id") or body["project_id"]
    job = client.get(f"/api/jobs/{body['id']}", headers=in_project(headers, project_id)).json()
    assert job["status"] == "done", job["error"]
    return body, job["result"]["plan"]["id"], project_id


def test_projects_keep_their_data_apart(client, login, clock):
    manager, engineer, viewer = (login(client, u, f"{u}123") for u in ("manager", "engineer", "viewer"))
    demo = client.get("/api/project", headers=manager).json()
    assert demo["code"] == "DEMO" and demo["can_manage"]

    # 1. A DPR read into a new project: the project is created and its activity IDs carry its code
    body, nh_plan, nh = read_dpr(client, manager, new_project="Demwe - Brahmakund Section on NH 13")
    assert body["project"]["code"] == "NH13"
    plan = client.get(f"/api/workplans/{nh_plan}", headers=in_project(manager, nh)).json()
    assert [i["id"] for i in plan["items"]][:2] == ["NH13-W01", "NH13-W02"]
    assert {i["assignee"] for i in plan["items"]} == {None}                        # nobody on the new team yet
    assert client.get(f"/api/workplans/{nh_plan}", headers=manager).status_code == 404   # not from the demo project
    assert client.get(f"/api/jobs/{body['id']}", headers=manager).status_code == 404
    assert client.get("/api/workplans", headers=manager).json() == []               # demo has no plans

    # 2. Approving gives the work to an engineer, who joins the team; the demo plan is untouched by it
    approved = client.post(f"/api/workplans/{nh_plan}/approve", json={"default_assignee": "engineer"},
                           headers=in_project(manager, nh)).json()
    assert approved["status"] == "approved" and approved["schedule_import"]["added"] == 5
    _, demo_plan, _ = read_dpr(client, manager)
    client.post(f"/api/workplans/{demo_plan}/approve", json={}, headers=manager)
    assert client.get(f"/api/workplans/{nh_plan}", headers=in_project(manager, nh)).json()["status"] == "approved"
    assert client.get("/api/project", headers=in_project(manager, nh)).json()["completion_date"] == "2026-12-31"

    # 3. Each project's schedule holds only its own activities
    demo_ids = {a["id"] for a in client.get("/api/activities", headers=manager).json()}
    nh_ids = {a["id"] for a in client.get("/api/activities", headers=in_project(manager, nh)).json()}
    assert "W01" in demo_ids and "A102" in demo_ids and not any(i.startswith("NH13-") for i in demo_ids)
    assert nh_ids == {f"NH13-W0{n}" for n in range(1, 6)}

    # 4. The engineer picks a project; "My day" mentions the work waiting in the other one
    codes = {p["code"] for p in client.get("/api/projects", headers=engineer).json()}
    assert codes == {"DEMO", "NH13"}
    clock["today"] = date(2026, 11, 24)
    day = client.get("/api/day", headers=engineer).json()
    assert {t["activity_id"] for t in day["tasks"]} == {"W01", "W05"}
    assert [(p["code"], p["tasks"]) for p in day["other_projects"]] == [("NH13", 2)]

    # 5. A day report only ever matches activities of its own project
    with patch("app.qwen_service.extract_from_text",
               new=AsyncMock(return_value=day_report(("Site clearing", None, 1000, "sqm")))):
        job_id = client.post("/api/daily-reports", data={"text": "Site clearing 1000 sqm today"},
                             headers=in_project(engineer, nh)).json()["id"]
    result = client.get(f"/api/jobs/{job_id}", headers=in_project(engineer, nh)).json()["result"]
    assert result["created_reports"][0]["activity_id"] == "NH13-W01"
    assert result["verification"]["summary"]["met"] == 1
    assert [r["activity_id"] for r in client.get("/api/reports", headers=in_project(manager, nh)).json()] == ["NH13-W01"]
    assert all(not r["activity_id"].startswith("NH13-") for r in client.get("/api/reports", headers=manager).json())

    # 6. Someone outside the team cannot open the project at all
    assert client.get("/api/workplans", headers=in_project(viewer, nh)).status_code == 403
    assert {p["code"] for p in client.get("/api/projects", headers=viewer).json()} == {"DEMO"}
    assert client.get("/api/project", headers=in_project(viewer, 999)).status_code == 404
    assert client.get("/api/day/sheet.pdf", headers=in_project(viewer, nh)).status_code == 403


def test_teams_are_managed_by_the_admin_and_project_managers(client, login, clock):
    manager, engineer = login(client, "manager", "manager123"), login(client, "engineer", "engineer123")
    assert client.post("/api/projects", json={"name": "Ring Road Package 2"}, headers=engineer).status_code == 403
    created = client.post("/api/projects", json={"name": "Ring Road Package 2", "code": "rrp2"}).json()   # admin
    assert created["code"] == "RRP2" and created["id_prefix"] == "RRP2-"
    assert client.post("/api/projects", json={"name": "Another", "code": "RRP2"}).status_code == 422
    pid = created["id"]

    # the manager is not on the team yet
    assert client.get("/api/project", headers=in_project(manager, pid)).status_code == 403
    assert client.patch(f"/api/projects/{pid}", json={"location": "Hyderabad"}, headers=manager).status_code == 403
    team = client.post(f"/api/projects/{pid}/members", json={"username": "manager"}).json()
    assert [m["username"] for m in team] == ["manager"]
    assert client.patch(f"/api/projects/{pid}", json={"location": "Hyderabad"}, headers=manager).json()["location"] == "Hyderabad"

    # a project manager builds the team; removing someone frees their upcoming tasks
    client.post(f"/api/projects/{pid}/members", json={"username": "engineer"}, headers=manager)
    assert client.get("/api/project", headers=in_project(engineer, pid)).status_code == 200
    assert client.post(f"/api/projects/{pid}/members", json={"username": "nobody"}, headers=manager).status_code == 404
    _, plan_id, _ = read_dpr(client, in_project(manager, pid))
    client.post(f"/api/workplans/{plan_id}/approve", json={}, headers=in_project(manager, pid))   # the only engineer
    removed = client.delete(f"/api/projects/{pid}/members/engineer", headers=manager).json()
    assert removed["unassigned_tasks"] > 0 and [m["username"] for m in removed["team"]] == ["manager"]
    assert client.get("/api/project", headers=in_project(engineer, pid)).status_code == 403
    assert client.delete(f"/api/projects/{pid}/members/manager", headers=manager).status_code == 422

    # a user created with a project joins its team; deleting the user removes them from every team
    client.post("/api/users", json={"username": "ravi", "display_name": "Ravi", "role": "engineer", "password": "secret12",
                                    "project_ids": [pid]})
    assert "ravi" in {m["username"] for m in client.get(f"/api/projects/{pid}/members").json()}
    client.delete("/api/users/ravi")
    assert "ravi" not in {m["username"] for m in client.get(f"/api/projects/{pid}/members").json()}
    audit = {a["action"] for a in client.get("/api/audit", headers=in_project(manager, pid)).json()}
    assert {"project_create", "team_add", "team_remove", "approve_plan"} <= audit


def test_a_schedule_import_replaces_only_its_own_project(client, login):
    manager = login(client, "manager", "manager123")
    pid = client.post("/api/projects", json={"name": "Riverside Block B", "code": "RBB"}, headers=manager).json()["id"]
    demo_before = {a["id"] for a in client.get("/api/activities", headers=manager).json()}
    with SCHEDULE.open("rb") as handle:
        response = client.post("/api/schedules/import", files={"file": ("schedule.csv", handle, "text/csv")},
                               headers=in_project(manager, pid))
    assert response.status_code == 200, response.text
    ids = [a["id"] for a in client.get("/api/activities", headers=in_project(manager, pid)).json()]
    assert ids and all(i.startswith("RBB-") for i in ids)
    links = {a["id"]: a["predecessors"] for a in client.get("/api/activities", headers=in_project(manager, pid)).json()}
    assert links["RBB-A101"] == ["RBB-A100"]
    assert {a["id"] for a in client.get("/api/activities", headers=manager).json()} == demo_before
    assert len(client.get("/api/schedules/versions", headers=in_project(manager, pid)).json()) == 1


def test_data_from_before_projects_is_moved_into_projects(app_env):
    db.init()
    with db.session() as s:
        items = [{"id": "W01", "name": "Site clearing", "predecessors": []},
                 {"id": "W02", "name": "Earthwork excavation", "predecessors": ["W01"]}]
        s.add(db.WorkPlan(kind="baseline", status="draft", title="Plan from NH 44 bypass DPR", source="nh44.pdf",
                          start_date="2026-12-01", finish_date="2026-12-20", days_per_week=6,
                          items_json=json.dumps({"items": items, "meta": {"project_name": "NH 44 Bypass"}}),
                          created_by="manager", created_at=db.utcnow()))
        s.add(db.Activity(id="X1", name="Old activity", planned=0, actual=0))
        # an approved plan from before projects: its activity, report and tasks all use the old ID
        approved = db.WorkPlan(kind="baseline", status="approved", title="Plan from SH 7 DPR", source="sh7.pdf",
                               start_date="2026-12-01", finish_date="2026-12-02", days_per_week=6, created_by="manager",
                               items_json=json.dumps({"items": [{"id": "S01", "name": "Kerb stones", "predecessors": []},
                                                                {"id": "S02", "name": "Footpath", "predecessors": ["S01"]}],
                                                      "meta": {"project_name": "SH 7 Widening"}}), created_at=db.utcnow())
        s.add(approved)
        s.flush()
        s.add_all([db.Activity(id="S01", name="Kerb stones", planned=0, actual=40),
                   db.Activity(id="S02", name="Footpath", planned=0, actual=0, predecessor="S01"),
                   db.Report(activity_id="S01", text="Kerbs 40%", progress=40, reporting_date="2026-12-01", status="approved",
                             source="test", created_at=db.utcnow()),
                   db.PlanTask(plan_id=approved.id, work_date="2026-12-01", activity_id="S01", activity_name="Kerb stones",
                               unit="%", target=50, cumulative_target=50, cumulative_percent=50, day_number=1, days_total=2,
                               status="planned")])
        s.commit()
    db.seed()   # runs at every start; only rows without a project are touched
    db.seed()
    with db.session() as s:
        project = s.scalar(db.select(db.Project).where(db.Project.code == "NH44"))
        plan = s.scalar(db.select(db.WorkPlan).where(db.WorkPlan.source == "nh44.pdf"))
        assert project and project.name == "NH 44 Bypass" and plan.project_id == project.id
        assert [i["id"] for i in json.loads(plan.items_json)["items"]] == ["NH44-W01", "NH44-W02"]
        assert json.loads(plan.items_json)["items"][1]["predecessors"] == ["NH44-W01"]
        assert s.get(db.Activity, "X1").project_id == s.scalar(db.select(db.Project.id).where(db.Project.code == "DEMO"))
        members = set(s.scalars(db.select(db.ProjectMember.username).where(db.ProjectMember.project_id == project.id)))
        assert {"manager", "engineer"} <= members and "admin" not in members
        assert len(list(s.scalars(db.select(db.Project.id).where(db.Project.name == "NH 44 Bypass")))) == 1
        sh7 = s.scalar(db.select(db.Project).where(db.Project.code == "SH7"))
        assert {a.id for a in s.scalars(db.select(db.Activity).where(db.Activity.project_id == sh7.id))} == {"SH7-S01", "SH7-S02"}
        assert s.get(db.Activity, "SH7-S02").predecessors == ["SH7-S01"] and s.get(db.Activity, "S01") is None
        assert s.scalar(db.select(db.Report).where(db.Report.text == "Kerbs 40%")).activity_id == "SH7-S01"
        assert {t.activity_id for t in s.scalars(db.select(db.PlanTask))} == {"SH7-S01"}
        plan = s.scalar(db.select(db.WorkPlan).where(db.WorkPlan.source == "sh7.pdf"))
        assert [i["id"] for i in json.loads(plan.items_json)["items"]] == ["SH7-S01", "SH7-S02"]
