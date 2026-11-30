"""Projects and project teams: who can see which project.

Admins see every project. Everyone else sees only the projects they are a member of, and every project-scoped
request names its project (X-Project-Id header, or ?project=). Managers manage the projects they belong to.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Optional

from sqlalchemy import func, select

from app import db
from app.db import Activity, Project, ProjectMember, Report, User, WorkPlan, make_project_code, utcnow


class ProjectAccessError(PermissionError):
    """Shown to the user (403)."""


class ProjectNotFound(LookupError):
    """404."""


def _is_admin(user) -> bool:
    return user.role == "admin"


def accessible_ids(user) -> list[int]:
    with db.session() as s:
        if _is_admin(user):
            return list(s.scalars(select(Project.id).order_by(Project.id)))
        return list(s.scalars(select(ProjectMember.project_id).where(ProjectMember.username == user.username)
                              .order_by(ProjectMember.project_id)))


def resolve(user, requested: Optional[int]) -> Project:
    """The project a request works in: the one asked for (if the user may see it), else their first project."""
    with db.session() as s:
        if requested is not None:
            project = s.get(Project, requested)
            if project is None:
                raise ProjectNotFound("Project not found")
            if not _is_admin(user) and not s.get(ProjectMember, (requested, user.username)):
                raise ProjectAccessError(f"You are not on the team of project {project.code}.")
            return project
        query = select(Project).order_by(Project.status != "active", Project.id)
        if not _is_admin(user):
            query = query.join(ProjectMember, ProjectMember.project_id == Project.id).where(ProjectMember.username == user.username)
        project = s.scalars(query.limit(1)).first()
        if project is None:
            raise ProjectAccessError("You are not on any project yet. Ask the admin to add you to a project team.")
        return project


def can_manage(user, project_id: int) -> bool:
    """Admins, or managers on the project's team."""
    if _is_admin(user):
        return True
    if user.role != "manager":
        return False
    with db.session() as s:
        return s.get(ProjectMember, (project_id, user.username)) is not None


def project_dict(project: Project) -> dict[str, Any]:
    return {"id": project.id, "code": project.code, "name": project.name, "id_prefix": project.id_prefix,
            "client": project.client, "location": project.location, "start_date": project.start_date,
            "completion_date": project.completion_date, "days_per_week": project.days_per_week, "status": project.status,
            "created_by": project.created_by, "created_at": project.created_at}


def team(project_id: int) -> list[dict[str, Any]]:
    with db.session() as s:
        rows = s.execute(select(User.username, User.display_name, User.role)
                         .join(ProjectMember, ProjectMember.username == User.username)
                         .where(ProjectMember.project_id == project_id).order_by(User.role, User.username)).all()
    return [{"username": u, "display_name": n, "role": r} for u, n, r in rows]


def overview(user, today: date) -> list[dict[str, Any]]:
    """Every project the user can see, with what a manager needs on one line."""
    ids = accessible_ids(user)
    out = []
    from app import progress

    with db.session() as s:
        for project in s.scalars(select(Project).where(Project.id.in_(ids)).order_by(Project.status != "active", Project.id)):
            acts = list(s.scalars(select(Activity).where(Activity.project_id == project.id)))
            plans = list(s.scalars(select(WorkPlan).where(WorkPlan.project_id == project.id, WorkPlan.status != "discarded")))
            active = max((p for p in plans if p.status == "approved"), key=lambda p: p.id, default=None)
            risk = json.loads(active.risk_json) if active and active.risk_json else {}
            pending = s.scalar(select(func.count(Report.id)).where(Report.project_id == project.id, Report.status == "pending"))
            members = list(s.scalars(select(ProjectMember.username).where(ProjectMember.project_id == project.id)))
            my_today = 0
            if user.role == "engineer" and active:
                from app import planning
                my_today = sum(1 for t in planning._valid_tasks(s, project.id, work_date=today.isoformat())
                               if t.assignee == user.username)
            out.append({**project_dict(project),
                        "activities": len(acts),
                        "actual": progress.snapshot(project.id)["actual"] if acts else 0.0,   # weighted, as on Overview
                        "plan": {"id": active.id, "title": active.title, "finish_date": active.finish_date} if active else None,
                        "drafts": sum(1 for p in plans if p.status == "draft"),
                        "high_risk": (risk.get("summary", {}).get("levels") or {}).get("high", 0),
                        "pending_reviews": pending or 0, "team": members, "my_tasks_today": my_today})
    return out


def create(user, name: str, code: Optional[str], **fields: Any) -> dict[str, Any]:
    with db.session() as s:
        taken = set(s.scalars(select(Project.code)))
        code = (code or "").strip().upper()
        if code:
            if not re.fullmatch(r"[A-Z0-9]{2,8}", code):
                raise ValueError("The code must be 2-8 letters or digits, for example NH13")
            if code in taken:
                raise ValueError(f"The code {code} is already used by another project")
        else:
            code = make_project_code(name, taken)
        project = Project(code=code, name=name.strip()[:200], id_prefix=f"{code}-", created_by=user.username,
                          created_at=utcnow(), **{k: v for k, v in fields.items() if v not in (None, "")})
        s.add(project)
        s.flush()
        if not _is_admin(user):
            s.add(ProjectMember(project_id=project.id, username=user.username, added_by=user.username, added_at=utcnow()))
        s.add(db.Audit(report_id=0, project_id=project.id, action="project_create", actor=user.username, created_at=utcnow(),
                       details=f"{user.display_name} created project {code} ({project.name})"))
        s.commit()
        return project_dict(project)


def update(user, project_id: int, **fields: Any) -> dict[str, Any]:
    with db.session() as s:
        project = s.get(Project, project_id)
        if project is None:
            raise ProjectNotFound("Project not found")
        changed = []
        for key, value in fields.items():
            if value is not None and getattr(project, key) != value:
                setattr(project, key, value)
                changed.append(key.replace("_", " "))
        s.add(db.Audit(report_id=0, project_id=project_id, action="project_update", actor=user.username, created_at=utcnow(),
                       details=f"{user.display_name} updated project {project.code}: {', '.join(changed) or 'no change'}"))
        s.commit()
        return project_dict(project)


def add_member(user, project_id: int, username: str) -> None:
    with db.session() as s:
        if not s.scalar(select(User.id).where(User.username == username)):
            raise ProjectNotFound(f"There is no user {username}")
        if s.get(ProjectMember, (project_id, username)) is None:
            s.add(ProjectMember(project_id=project_id, username=username, added_by=user.username, added_at=utcnow()))
            s.add(db.Audit(report_id=0, project_id=project_id, action="team_add", actor=user.username, created_at=utcnow(),
                           details=f"{user.display_name} added {username} to the project team"))
            s.commit()
            project = s.get(Project, project_id)
            from app import notify

            notify.send(project_id, [username], "team", f"You were added to {project.code} · {project.name}",
                        f"Added by {user.display_name}. Pick it in the project switcher to see its plans and your tasks.", "Overview")


def remove_member(user, project_id: int, username: str) -> int:
    """Removes the person and unassigns their upcoming tasks in this project."""
    from app import planning
    from app.db import PlanTask

    with db.session() as s:
        member = s.get(ProjectMember, (project_id, username))
        if member is None:
            raise ProjectNotFound(f"{username} is not on this project's team")
        s.delete(member)
        plan_ids = select(WorkPlan.id).where(WorkPlan.project_id == project_id)
        freed = (s.query(PlanTask).filter(PlanTask.plan_id.in_(plan_ids), PlanTask.assignee == username,
                                          PlanTask.work_date >= planning.today().isoformat())
                 .update({PlanTask.assignee: None}, synchronize_session=False))
        s.add(db.Audit(report_id=0, project_id=project_id, action="team_remove", actor=user.username, created_at=utcnow(),
                       details=f"{user.display_name} removed {username} from the project team; {freed} upcoming task(s) unassigned"))
        s.commit()
        return freed

