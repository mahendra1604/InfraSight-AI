"""Weighted progress and the S-curve (planned vs actual cumulative progress over time).

Weights: the activity's own weight when a manager has set one (for example its BOQ amount); otherwise its planned
working days, so a 60-day earthwork counts more than a 3-day signboard. Planned progress comes from the project's
approved baseline day plan (or, before one exists, a straight line between each activity's planned start and finish).
Actual progress comes from confirmed reports only: each activity holds its last confirmed value from the day it was
confirmed; an activity without confirmed reports counts at its confirmed progress throughout.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import select

from app import db
from app.db import Activity, PlanTask, Report, WorkPlan


def _today() -> date:
    from app import planning

    return planning.today()


def _baseline(s, project_id: int) -> Optional[WorkPlan]:
    from app.planning import LIVE_STATUSES

    return s.scalar(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.kind == "baseline",
                                           WorkPlan.status.in_(LIVE_STATUSES)).order_by(WorkPlan.id.desc()).limit(1))


def _linear(a: Activity, d: date) -> Optional[float]:
    if not a.planned_start or not a.planned_finish:
        return None
    start, finish = date.fromisoformat(a.planned_start), date.fromisoformat(a.planned_finish)
    if d < start:
        return 0.0
    if d >= finish:
        return 100.0
    return round(100 * ((d - start).days + 1) / ((finish - start).days + 1), 2)


def model(project_id: int) -> dict[str, Any]:
    """Everything needed to evaluate planned and actual progress on any date."""
    with db.session() as s:
        acts = list(s.scalars(select(Activity).where(Activity.project_id == project_id).order_by(Activity.id)))
        base = _baseline(s, project_id)
        tasks: dict[str, list[PlanTask]] = defaultdict(list)
        if base:
            for t in s.scalars(select(PlanTask).where(PlanTask.plan_id == base.id).order_by(PlanTask.work_date)):
                tasks[t.activity_id].append(t)
        history: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for r in s.scalars(select(Report).where(Report.project_id == project_id, Report.status == "approved")
                           .order_by(Report.reporting_date, Report.id)):
            history[r.activity_id].append((r.reporting_date, r.progress))
    custom = any(a.weight for a in acts)
    weights = {}
    for a in acts:
        if custom:
            weights[a.id] = float(a.weight or 0)
        elif tasks.get(a.id):
            weights[a.id] = float(tasks[a.id][-1].days_total or len(tasks[a.id]))
        else:
            weights[a.id] = float(a.duration_days or 1)
    starts = [date.fromisoformat(ts[0].work_date) for ts in tasks.values()] + \
             [date.fromisoformat(a.planned_start) for a in acts if a.planned_start and a.id not in tasks]
    finishes = [date.fromisoformat(ts[-1].work_date) for ts in tasks.values()] + \
               [date.fromisoformat(a.planned_finish) for a in acts if a.planned_finish and a.id not in tasks]
    return {"acts": acts, "tasks": tasks, "history": history, "weights": weights, "baseline": base,
            "weights_method": "manager-set weights" if custom else "planned working days",
            "start": min(starts) if starts else None, "finish": max(finishes) if finishes else None}


def planned_on(m: dict[str, Any], a: Activity, d: date) -> float:
    rows = m["tasks"].get(a.id)
    if rows:
        if d < date.fromisoformat(rows[0].work_date):   # before its first day: what was done when the plan started
            total = rows[0].cumulative_target / max(rows[0].cumulative_percent, 1e-9) * 100 if rows[0].cumulative_percent else 0
            return round((rows[0].cumulative_target - rows[0].target) / total * 100, 2) if total else 0.0
        value = 0.0
        for t in rows:
            if t.work_date <= d.isoformat():
                value = t.cumulative_percent
            else:
                break
        return value
    linear = _linear(a, d)
    return linear if linear is not None else float(a.planned)


def actual_on(m: dict[str, Any], a: Activity, d: date) -> float:
    history = m["history"].get(a.id)
    if not history:
        return float(a.actual)
    value = None
    for day, progress in history:
        if day <= d.isoformat():
            value = progress
    if value is None:   # before its first confirmed report: the progress the plan started from
        rows = m["tasks"].get(a.id)
        return planned_on(m, a, date.fromisoformat(rows[0].work_date) - timedelta(days=1)) if rows else 0.0
    return value


def weighted(m: dict[str, Any], fn, d: date) -> float:
    total = sum(m["weights"].values())
    if not total:
        return 0.0
    return round(sum(m["weights"][a.id] * fn(m, a, d) for a in m["acts"]) / total, 1)


def snapshot(project_id: int, d: Optional[date] = None) -> dict[str, Any]:
    m = model(project_id)
    d = d or _today()
    planned, actual = weighted(m, planned_on, d), weighted(m, lambda mm, a, _d: float(a.actual), d)
    return {"planned": planned, "actual": actual, "spi": round(actual / planned, 2) if planned > 0 else None,
            "weights_method": m["weights_method"]}


def s_curve(project_id: int, today: Optional[date] = None) -> dict[str, Any]:
    m = model(project_id)
    today = today or _today()
    if not m["acts"] or not m["start"]:
        return {"points": [], "message": "No activities with planned dates yet. Approve a day-wise plan or import a schedule."}
    start, finish = m["start"], max(m["finish"], today) if m["finish"] else today
    span = (finish - start).days
    step = 1 if span <= 62 else 7 if span <= 450 else 14
    days = [start + timedelta(days=i) for i in range(0, span + 1, step)]
    for extra in (today, finish, start - timedelta(days=1)):
        if start - timedelta(days=1) <= extra <= finish and extra not in days:
            days.append(extra)
    days.sort()
    points = []
    for d in days:
        point = {"date": d.isoformat(), "planned": weighted(m, planned_on, d)}
        if d <= today:
            point["actual"] = float(weighted(m, lambda mm, a, _d: float(a.actual), d)) if d == today else weighted(m, actual_on, d)
        points.append(point)
    planned_now = weighted(m, planned_on, today)
    actual_now = weighted(m, lambda mm, a, _d: float(a.actual), today)
    spi = round(actual_now / planned_now, 2) if planned_now > 0 else None
    planned_days = (m["finish"] - m["start"]).days + 1 if m["finish"] else None
    forecast = None
    if spi and spi > 0 and planned_days and actual_now < 100 and today >= m["start"]:
        forecast = (m["start"] + timedelta(days=round(planned_days / spi) - 1)).isoformat()
    week_ago = today - timedelta(days=7)
    return {"points": points, "today": today.isoformat(), "start": m["start"].isoformat(),
            "finish": m["finish"].isoformat() if m["finish"] else None, "planned_today": planned_now, "actual_today": actual_now,
            "variance": round(actual_now - planned_now, 1), "spi": spi, "forecast_finish": forecast,
            "actual_week_ago": weighted(m, actual_on, week_ago), "weights_method": m["weights_method"],
            "source": "approved day-wise plan" if m["baseline"] else "schedule planned dates",
            "method": "Weighted by " + m["weights_method"] + ". Planned line from the " +
                      ("approved baseline day plan" if m["baseline"] else "schedule's planned start and finish dates") +
                      "; actual line from confirmed reports (an activity without one counts at its confirmed progress). "
                      "SPI = actual ÷ planned today. Forecast finish = planned duration ÷ SPI, a straight-line estimate."}
