"""Hindrance register and the project working calendar (holidays, seasons, closures).

A hindrance is anything that stopped or slowed work: land not handed over, utility shifting, drawings pending, rain,
material or labour shortage, breakdowns, payment delays, clearances, local agitation. The register records who it is
attributable to and for how many working days, which is what an extension-of-time claim is built on. Open hindrances
also feed the plan risk analysis, the re-plan and the delay model as known issues of their activity.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import select

from app import db
from app.db import Activity, Audit, Hindrance, Project, ProjectHoliday, WorkPlan, utcnow

CATEGORIES = {
    "land": "Land / right of way not available", "utility": "Utility shifting", "drawings": "Drawings or design approval pending",
    "weather": "Rain / weather", "material": "Material shortage", "labour": "Labour shortage",
    "equipment": "Equipment breakdown", "payment": "Payment delay", "clearance": "Statutory / forest clearance",
    "law_order": "Local agitation / law and order", "other": "Other",
}
RESPONSIBLE = {"client": "Client / employer", "contractor": "Contractor", "third_party": "Third party (utility, other agency)",
               "force_majeure": "Force majeure"}
EXCUSABLE = {"client", "third_party", "force_majeure"}
IMPACT = {"stopped": "Work stopped", "slowed": "Work slowed"}


class HindranceError(ValueError):
    """Shown to the user (422)."""


def _today() -> date:
    from app import planning

    return planning.today()


def _calendar(project_id: int):
    from app import planning

    with db.session() as s:
        project = s.get(Project, project_id)
    return planning.project_calendar(project_id, project.days_per_week if project else 6)


def _critical(s, project_id: int) -> set[str]:
    from app import planning

    plan = planning._active_plan(s, project_id)
    if not plan or not plan.risk_json:
        return set()
    return {r["activity_id"] for r in json.loads(plan.risk_json).get("activities", []) if r.get("critical")}


def _working_dates(h: Hindrance, cal, until: date) -> set[date]:
    start = date.fromisoformat(h.start_date)
    end = min(date.fromisoformat(h.end_date) if h.end_date else until, until)
    out, d = set(), start
    while d <= end:
        if cal.is_workday(d):
            out.add(d)
        d += timedelta(days=1)
    return out


def hindrance_dict(h: Hindrance, cal, names: dict[str, str], critical: set[str], until: date) -> dict[str, Any]:
    return {"id": h.id, "project_id": h.project_id, "activity_id": h.activity_id, "activity_name": names.get(h.activity_id),
            "category": h.category, "category_label": CATEGORIES.get(h.category, h.category), "description": h.description,
            "responsible": h.responsible, "responsible_label": RESPONSIBLE.get(h.responsible, h.responsible),
            "impact": h.impact, "start_date": h.start_date, "end_date": h.end_date, "status": h.status,
            "days": len(_working_dates(h, cal, until)), "critical": h.activity_id in critical, "excusable": h.responsible in EXCUSABLE,
            "reported_by": h.reported_by, "created_at": h.created_at, "closed_by": h.closed_by, "closed_at": h.closed_at,
            "resolution": h.resolution, "report_id": h.report_id}


def register(project_id: int, status: Optional[str] = None, until: Optional[date] = None) -> dict[str, Any]:
    """The register with totals: working days lost per responsible party (overlapping hindrances counted once)."""
    until = until or _today()
    cal = _calendar(project_id)
    with db.session() as s:
        query = select(Hindrance).where(Hindrance.project_id == project_id)
        if status in ("open", "closed"):
            query = query.where(Hindrance.status == status)
        rows = list(s.scalars(query.order_by(Hindrance.status.desc(), Hindrance.start_date.desc(), Hindrance.id.desc())))
        everything = list(s.scalars(select(Hindrance).where(Hindrance.project_id == project_id)))
        names = dict(s.execute(select(Activity.id, Activity.name).where(Activity.project_id == project_id)).all())
        critical = _critical(s, project_id)
    totals = {}
    for key, label in RESPONSIBLE.items():
        mine = [h for h in everything if h.responsible == key]
        stopped = set().union(*[_working_dates(h, cal, until) for h in mine if h.impact == "stopped"]) if mine else set()
        slowed = set().union(*[_working_dates(h, cal, until) for h in mine if h.impact == "slowed"]) if mine else set()
        totals[key] = {"label": label, "count": len(mine), "open": sum(h.status == "open" for h in mine),
                       "stopped_days": len(stopped), "slowed_days": len(slowed - stopped)}
    excusable = set().union(*[_working_dates(h, cal, until) for h in everything
                              if h.responsible in EXCUSABLE and h.impact == "stopped" and (h.activity_id is None or h.activity_id in critical)]) \
        if everything else set()
    return {"items": [hindrance_dict(h, cal, names, critical, until) for h in rows], "totals": totals,
            "open": sum(h.status == "open" for h in everything),
            "excusable_critical_days": len(excusable),
            "method": "Working days on the project calendar from the start date to the end date (or today while open). "
                      "Overlapping hindrances of the same party are counted once. The extension-of-time indicator counts "
                      "days when work was stopped for reasons not attributable to the contractor, on the whole site or on "
                      "a critical-path activity. It supports a claim and does not replace the contract's procedure.",
            "categories": CATEGORIES, "responsible": RESPONSIBLE, "impact": IMPACT}


def _check(fields: dict[str, Any], project_id: int, s) -> None:
    if fields.get("category") and fields["category"] not in CATEGORIES:
        raise HindranceError("Unknown category")
    if fields.get("responsible") and fields["responsible"] not in RESPONSIBLE:
        raise HindranceError("Unknown responsible party")
    if fields.get("impact") and fields["impact"] not in IMPACT:
        raise HindranceError("Impact must be 'stopped' or 'slowed'")
    if fields.get("activity_id"):
        activity = s.get(Activity, fields["activity_id"])
        if not activity or activity.project_id != project_id:
            raise HindranceError("That activity is not in this project")
    start, end = fields.get("start_date"), fields.get("end_date")
    if start and start > _today().isoformat():
        raise HindranceError("A hindrance cannot start in the future")
    if start and end and end < start:
        raise HindranceError("The end date is before the start date")


def create(project_id: int, user, **fields: Any) -> dict[str, Any]:
    from app import notify

    with db.session() as s:
        _check(fields, project_id, s)
        h = Hindrance(project_id=project_id, reported_by=user.username, created_at=utcnow(),
                      status="closed" if fields.get("end_date") else "open", **fields)
        if h.status == "closed":
            h.closed_by, h.closed_at = user.username, utcnow()
        s.add(h)
        s.flush()
        s.add(Audit(report_id=0, project_id=project_id, action="hindrance_add", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; hindrance {h.id} ({CATEGORIES[h.category]}, {RESPONSIBLE[h.responsible]}) "
                            f"from {h.start_date}" + (f" on {h.activity_id}" if h.activity_id else " (whole site)")))
        s.commit()
        project = s.get(Project, project_id)
        hid, code = h.id, project.code
    notify.send(project_id, notify.managers(project_id, exclude=user.username), "hindrance",
                f"{code}: hindrance reported by {user.display_name}", f"{CATEGORIES[fields['category']]}: {fields['description'][:160]}",
                "Hindrances")
    return get(project_id, hid)


def get(project_id: int, hindrance_id: int) -> dict[str, Any]:
    with db.session() as s:
        h = s.get(Hindrance, hindrance_id)
        if not h or h.project_id != project_id:
            raise LookupError("Hindrance not found in this project")
        names = dict(s.execute(select(Activity.id, Activity.name).where(Activity.project_id == project_id)).all())
        critical = _critical(s, project_id)
    return hindrance_dict(h, _calendar(project_id), names, critical, _today())


def update(project_id: int, hindrance_id: int, user, **fields: Any) -> dict[str, Any]:
    """Edit, close (end_date) or reopen (status=open) a hindrance."""
    with db.session() as s:
        h = s.get(Hindrance, hindrance_id)
        if not h or h.project_id != project_id:
            raise LookupError("Hindrance not found in this project")
        reopen = fields.pop("status", None) == "open"
        _check({"start_date": fields.get("start_date", h.start_date), "end_date": fields.get("end_date", h.end_date),
                **{k: v for k, v in fields.items() if k not in ("start_date", "end_date")}}, project_id, s)
        for key, value in fields.items():
            setattr(h, key, value)
        if reopen:
            h.status, h.end_date, h.closed_by, h.closed_at = "open", None, None, None
        elif h.end_date and h.status == "open":
            h.status, h.closed_by, h.closed_at = "closed", user.username, utcnow()
        s.add(Audit(report_id=0, project_id=project_id, action="hindrance_update", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; hindrance {h.id} " + ("reopened" if reopen else
                                                                          f"closed on {h.end_date}" if h.status == "closed" else "edited")))
        s.commit()
    return get(project_id, hindrance_id)


def open_issues(project_id: int) -> dict[str, list[str]]:
    """Open hindrances as known issues per activity (a site-wide one counts for every activity)."""
    with db.session() as s:
        rows = list(s.scalars(select(Hindrance).where(Hindrance.project_id == project_id, Hindrance.status == "open")))
        ids = list(s.scalars(select(Activity.id).where(Activity.project_id == project_id)))
    out: dict[str, list[str]] = {}
    for h in rows:
        text = f"Hindrance: {CATEGORIES.get(h.category, h.category)} since {h.start_date} — {h.description}"
        for activity_id in ([h.activity_id] if h.activity_id else ids):
            out.setdefault(activity_id, []).append(text)
    return out


# ---------------------------------------------------------------------------
# Working calendar
# ---------------------------------------------------------------------------
KINDS = {"holiday": "Holiday", "season": "Non-working season (e.g. monsoon)", "closure": "Site closure"}
NATIONAL = [("01-26", "Republic Day"), ("08-15", "Independence Day"), ("10-02", "Gandhi Jayanti")]   # fixed-date national holidays


def holiday_dict(h: ProjectHoliday) -> dict[str, Any]:
    return {"id": h.id, "start_date": h.start_date, "end_date": h.end_date, "name": h.name, "kind": h.kind,
            "kind_label": KINDS.get(h.kind, h.kind), "created_by": h.created_by,
            "days": (date.fromisoformat(h.end_date) - date.fromisoformat(h.start_date)).days + 1}


def calendar(project_id: int) -> dict[str, Any]:
    from app import planning

    with db.session() as s:
        rows = list(s.scalars(select(ProjectHoliday).where(ProjectHoliday.project_id == project_id).order_by(ProjectHoliday.start_date)))
        project = s.get(Project, project_id)
        live_tasks = planning._valid_tasks(s, project_id, after=(_today() - timedelta(days=1)).isoformat())
    closed = planning.closed_days(project_id)
    clashes = sorted({t.work_date for t in live_tasks if date.fromisoformat(t.work_date) in closed})
    return {"days_per_week": project.days_per_week if project else 6, "items": [holiday_dict(h) for h in rows],
            "kinds": KINDS, "planned_on_closed_days": clashes,
            "note": "Plans made or recalculated from now on skip these days. Approved plans keep their dates: "
                    "use Re-plan to move the work off a newly added holiday."}


def add_closure(project_id: int, user, start_date: str, end_date: Optional[str], name: str, kind: str = "holiday") -> dict[str, Any]:
    end_date = end_date or start_date
    if kind not in KINDS:
        raise HindranceError("Kind must be holiday, season or closure")
    if end_date < start_date:
        raise HindranceError("The end date is before the start date")
    if (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days > 366:
        raise HindranceError("A closure can be at most a year long")
    with db.session() as s:
        s.add(ProjectHoliday(project_id=project_id, start_date=start_date, end_date=end_date, name=name.strip()[:200], kind=kind,
                             created_by=user.username, created_at=utcnow()))
        s.add(Audit(report_id=0, project_id=project_id, action="calendar_add", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; {KINDS[kind].lower()} '{name}' {start_date}" + (f" → {end_date}" if end_date != start_date else "")))
        s.commit()
    return calendar(project_id)


def add_national_holidays(project_id: int, user, years: list[int]) -> dict[str, Any]:
    with db.session() as s:
        have = {(h.start_date, h.name) for h in s.scalars(select(ProjectHoliday).where(ProjectHoliday.project_id == project_id))}
    for year in years:
        for month_day, name in NATIONAL:
            day = f"{year}-{month_day}"
            if (day, name) not in have:
                add_closure(project_id, user, day, day, name, "holiday")
    return calendar(project_id)


def remove_closure(project_id: int, closure_id: int, user) -> dict[str, Any]:
    with db.session() as s:
        h = s.get(ProjectHoliday, closure_id)
        if not h or h.project_id != project_id:
            raise LookupError("Not found in this project's calendar")
        s.delete(h)
        s.add(Audit(report_id=0, project_id=project_id, action="calendar_remove", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; removed '{h.name}' ({h.start_date})"))
        s.commit()
    return calendar(project_id)


def closure_on(project_id: int, day: date) -> Optional[str]:
    with db.session() as s:
        h = s.scalar(select(ProjectHoliday).where(ProjectHoliday.project_id == project_id, ProjectHoliday.start_date <= day.isoformat(),
                                                  ProjectHoliday.end_date >= day.isoformat()).limit(1))
    return h.name if h else None


def plan_years(project_id: int) -> list[int]:
    """Calendar years the project's plans cover (for the national holiday preset)."""
    with db.session() as s:
        dates = [d for row in s.execute(select(WorkPlan.start_date, WorkPlan.finish_date).where(
            WorkPlan.project_id == project_id, WorkPlan.status != "discarded")).all() for d in row if d]
    years = {int(d[:4]) for d in dates} | {_today().year}
    return sorted(range(min(years), max(years) + 1))
