"""In-app notifications, the daily reporting board and day-report reminders.

A notification is one message to one person, with a link to the screen where they act on it. Events in the workflow
(a draft plan is ready, a plan is approved, a day report arrives or is reviewed, a re-plan is drafted, a hindrance is
reported, someone joins a team) create them; sending never makes the action itself fail.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from datetime import date, datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select

from app import db
from app.db import AnalysisJob, Notification, Project, ProjectMember, Report, User, utcnow

log = logging.getLogger("infrasight.notify")


def managers(project_id: Optional[int], exclude: Optional[str] = None) -> list[str]:
    """The project's managers; the admins when the team has none."""
    with db.session() as s:
        found = list(s.scalars(select(User.username).join(ProjectMember, ProjectMember.username == User.username)
                               .where(ProjectMember.project_id == project_id, User.role == "manager")))
        if not found:
            found = list(s.scalars(select(User.username).where(User.role == "admin")))
    return [u for u in found if u != exclude]


def send(project_id: Optional[int], usernames: Iterable[Optional[str]], kind: str, title: str, body: Optional[str] = None,
         link: Optional[str] = None, dedupe_key: Optional[str] = None) -> int:
    """Create one notification per person. With a dedupe key, nobody gets the same message twice. Never raises."""
    try:
        sent = 0
        with db.session() as s:
            for username in dict.fromkeys(u for u in usernames if u):
                if dedupe_key and s.scalar(select(Notification.id).where(Notification.username == username,
                                                                         Notification.dedupe_key == dedupe_key).limit(1)):
                    continue
                s.add(Notification(project_id=project_id, username=username, kind=kind, title=title[:300], body=body,
                                   link=link, dedupe_key=dedupe_key, created_at=utcnow()))
                sent += 1
            s.commit()
        return sent
    except Exception:   # a message must never break the action that caused it
        log.exception("notification %s failed", kind)
        return 0


def notification_dict(n: Notification, codes: dict[int, str]) -> dict[str, Any]:
    return {"id": n.id, "project_id": n.project_id, "project_code": codes.get(n.project_id), "kind": n.kind,
            "title": n.title, "body": n.body, "link": n.link, "created_at": n.created_at, "read": n.read_at is not None}


def inbox(username: str, unread_only: bool = False, limit: int = 30) -> dict[str, Any]:
    with db.session() as s:
        query = select(Notification).where(Notification.username == username)
        if unread_only:
            query = query.where(Notification.read_at.is_(None))
        rows = list(s.scalars(query.order_by(Notification.id.desc()).limit(limit)))
        unread = len(list(s.scalars(select(Notification.id).where(Notification.username == username,
                                                                    Notification.read_at.is_(None)))))
        codes = dict(s.execute(select(Project.id, Project.code)).all())
    return {"unread": unread, "items": [notification_dict(n, codes) for n in rows]}


def mark_read(username: str, ids: Optional[list[int]] = None) -> int:
    with db.session() as s:
        query = s.query(Notification).filter(Notification.username == username, Notification.read_at.is_(None))
        if ids is not None:
            query = query.filter(Notification.id.in_(ids))
        changed = query.update({Notification.read_at: utcnow()}, synchronize_session=False)
        s.commit()
    return changed


# ---------------------------------------------------------------------------
# Daily reporting board and reminders
# ---------------------------------------------------------------------------
def reporting_status(project_id: int, day: date) -> dict[str, Any]:
    """Per engineer: tasks planned on `day`, whether a day report came in, and how it compared with the plan."""
    from app import planning

    key = day.isoformat()
    with db.session() as s:
        tasks = planning._valid_tasks(s, project_id, work_date=key)
        per_person = Counter(t.assignee for t in tasks)
        team = list(s.scalars(select(User).join(ProjectMember, ProjectMember.username == User.username)
                              .where(ProjectMember.project_id == project_id, User.role == "engineer")))
        names = {u.username: u.display_name for u in s.scalars(select(User))}
        jobs = list(s.scalars(select(AnalysisJob).where(AnalysisJob.project_id == project_id, AnalysisJob.purpose == "daily",
                                                        AnalysisJob.work_date == key, AnalysisJob.status != "failed")
                              .order_by(AnalysisJob.id)))
        reminded = set(s.scalars(select(Notification.username).where(Notification.project_id == project_id,
                                                                      Notification.kind == "reminder",
                                                                      Notification.dedupe_key.like(f"remind:{project_id}:{key}:%"))))
        job_reports: dict[int, Counter] = {}
        for job in jobs:
            result = json.loads(job.result_json) if job.result_json else {}
            ids = [c["report_id"] for c in result.get("created_reports", []) if c.get("report_id")]
            job_reports[job.id] = Counter(s.scalars(select(Report.status).where(Report.id.in_(ids)))) if ids else Counter()
    people = sorted({u.username for u in team} | {p for p in per_person if p}, key=lambda u: names.get(u, u))
    rows = []
    for username in people:
        mine = [j for j in jobs if j.created_by == username or
                (j.options_json and json.loads(j.options_json).get("sheet_engineer") == username)]
        latest = mine[-1] if mine else None
        result = json.loads(latest.result_json) if latest and latest.result_json else {}
        verification = result.get("verification") or {}
        state = "no_tasks" if not per_person.get(username) and not latest else \
            "reported" if latest and latest.status == "done" else "reading" if latest else "missing"
        rows.append({"username": username, "display_name": names.get(username, username), "tasks": per_person.get(username, 0),
                     "state": state, "job_id": latest.id if latest else None,
                     "submitted_at": latest.created_at if latest else None,
                     "summary": verification.get("summary"), "message": verification.get("message"),
                     "review": dict(job_reports.get(latest.id, {})) if latest else {},
                     "reminded": username in reminded})
    counts = Counter(r["state"] for r in rows)
    return {"date": key, "rows": rows, "unassigned_tasks": per_person.get(None, 0),
            "summary": {"expected": sum(1 for r in rows if r["tasks"]), "reported": counts["reported"] + counts["reading"],
                        "missing": counts["missing"]}}


def remind(project_id: int, day: date, usernames: Optional[list[str]] = None, by: Optional[str] = None) -> list[str]:
    """Remind engineers who have tasks on `day` but sent no day report (all of them, or the ones named)."""
    status = reporting_status(project_id, day)
    targets = [r["username"] for r in status["rows"] if r["state"] == "missing" and (usernames is None or r["username"] in usernames)]
    with db.session() as s:
        project = s.get(Project, project_id)
    label = "today" if day == _today() else f"{day:%d %b %Y}"
    sent = []
    for username in targets:
        tasks = next(r["tasks"] for r in status["rows"] if r["username"] == username)
        # one automatic reminder per day; a manager's reminder is sent even after it
        key = f"remind:{project_id}:{day.isoformat()}:{username}" + (f":{utcnow()}" if by else "")
        if send(project_id, [username], "reminder", f"{project.code}: please send your day report for {label}",
                f"You had {tasks} task(s) planned. Report what was done on My day (typed, or a photo of the filled day sheet)."
                + (f" Reminder from {by}." if by else ""), f"My day?date={day.isoformat()}", dedupe_key=key):
            sent.append(username)
    return sent


def _today() -> date:
    from app import planning

    return planning.today()


def send_due_reminders(now: Optional[datetime] = None) -> int:
    """After the reminder hour, remind every engineer with tasks today and no day report (once per day)."""
    from app import planning
    from app.config import settings

    hour = settings.reminder_hour
    now = now or datetime.now()
    if hour is None or now.hour < hour:
        return 0
    with db.session() as s:
        project_ids = [p.id for p in s.scalars(select(Project).where(Project.status == "active"))]
    return sum(len(remind(pid, _today())) for pid in project_ids if planning.live(pid))


async def reminder_loop(interval_s: float = 600) -> None:
    while True:
        try:
            await asyncio.to_thread(send_due_reminders)
        except Exception:  # pragma: no cover - keep the loop alive
            log.exception("reminder check failed")
        await asyncio.sleep(interval_s)
