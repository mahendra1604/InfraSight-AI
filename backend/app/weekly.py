"""Weekly progress report for the client (PDF): one week of one project.

Progress and the S-curve, activity progress with this week's change, work confirmed this week, day reports received,
hindrances, site photos, the delay-risk ranking and the plan for the next week. Built from confirmed data only;
pending (unreviewed) values are left out and counted.
"""
from __future__ import annotations

import base64
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from markupsafe import Markup
from sqlalchemy import select

from app import db, hindrances, photos, planning, progress
from app.db import Activity, AnalysisJob, Project, Report, User


def _svg_curve(curve: dict[str, Any], week_start: date, week_end: date, width: int = 680, height: int = 210) -> Markup:
    """The S-curve as inline SVG (no scripts, no network): planned dashed, actual solid, the report week shaded."""
    points = curve.get("points") or []
    if len(points) < 2:
        return Markup("")
    left, right, top, bottom = 38, 12, 10, 24
    first, last = date.fromisoformat(points[0]["date"]), date.fromisoformat(points[-1]["date"])
    span = max((last - first).days, 1)
    x = lambda d: left + (date.fromisoformat(d) - first).days / span * (width - left - right) if isinstance(d, str) \
        else left + (d - first).days / span * (width - left - right)   # noqa: E731
    y = lambda v: top + (100 - v) / 100 * (height - top - bottom)   # noqa: E731
    grid = "".join(f'<line x1="{left}" x2="{width - right}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#e3e7ef"/>'
                   f'<text x="{left - 6}" y="{y(v) + 3:.1f}" font-size="8" text-anchor="end" fill="#667">{v}%</text>'
                   for v in (0, 25, 50, 75, 100))
    shade_from, shade_to = max(week_start, first), min(week_end, last)
    shade = (f'<rect x="{x(shade_from):.1f}" y="{top}" width="{max(x(shade_to) - x(shade_from), 2):.1f}" '
             f'height="{height - top - bottom}" fill="#1d3f8f" opacity="0.07"/>') if shade_from <= shade_to else ""
    planned = " ".join(f"{x(p['date']):.1f},{y(p['planned']):.1f}" for p in points)
    actual = " ".join(f"{x(p['date']):.1f},{y(p['actual']):.1f}" for p in points if p.get("actual") is not None)
    ticks = "".join(f'<text x="{x(p["date"]):.1f}" y="{height - 8}" font-size="8" text-anchor="middle" fill="#667">'
                    f'{date.fromisoformat(p["date"]):%d %b}</text>'
                    for p in points[:: max(1, len(points) // 6)])
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
           f'{grid}{shade}<polyline points="{planned}" fill="none" stroke="#c2417a" stroke-width="1.8" stroke-dasharray="5 4"/>'
           + (f'<polyline points="{actual}" fill="none" stroke="#3569e8" stroke-width="2.4"/>' if actual else "")
           + f'{ticks}</svg>')
    return Markup(svg)


def _thumb(key: str) -> Optional[str]:
    from app import storage

    try:
        return "data:image/jpeg;base64," + base64.b64encode(storage.read(key)).decode()
    except OSError:
        return None


def weekly_data(project_id: int, week_end: date, risks: list[dict[str, Any]]) -> dict[str, Any]:
    week_start = week_end - timedelta(days=6)
    ws, we = week_start.isoformat(), week_end.isoformat()
    model = progress.model(project_id)
    curve = progress.s_curve(project_id, today=week_end)
    with db.session() as s:
        project = s.get(Project, project_id)
        names = {u.username: u.display_name for u in s.scalars(select(User))}
        acts = {a.id: a for a in s.scalars(select(Activity).where(Activity.project_id == project_id))}
        confirmed = list(s.scalars(select(Report).where(Report.project_id == project_id, Report.status == "approved",
                                                        Report.reporting_date >= ws, Report.reporting_date <= we)
                                   .order_by(Report.reporting_date, Report.id)))
        pending = len(list(s.scalars(select(Report.id).where(Report.project_id == project_id, Report.status == "pending",
                                                              Report.reporting_date >= ws, Report.reporting_date <= we))))
        day_jobs = list(s.scalars(select(AnalysisJob).where(AnalysisJob.project_id == project_id, AnalysisJob.purpose == "daily",
                                                            AnalysisJob.status == "done", AnalysisJob.work_date >= ws,
                                                            AnalysisJob.work_date <= we)))
        upcoming = planning._valid_tasks(s, project_id, after=we)
    rows = []
    for a in sorted(acts.values(), key=lambda a: a.id):
        before = progress.actual_on(model, a, week_start - timedelta(days=1))
        now = float(a.actual) if week_end >= planning.today() else progress.actual_on(model, a, week_end)
        planned = progress.planned_on(model, a, week_end)
        rows.append({"id": a.id, "name": a.name, "planned": round(planned, 1), "actual": round(now, 1),
                     "week": round(now - before, 1), "variance": round(now - planned, 1),
                     "status": "Complete" if now >= 100 else "Behind" if now < planned - 0.5 else "Ahead" if now > planned + 0.5 else "On plan"})
    work = defaultdict(list)
    for r in confirmed:
        work[r.activity_id].append(r)
    done = [{"id": aid, "name": acts[aid].name if aid in acts else aid, "from": rows_[0].reporting_date, "to": rows_[-1].reporting_date,
             "progress": rows_[-1].progress,
             "quantity": f"{rows_[-1].quantity_done:g} {rows_[-1].quantity_unit}" if rows_[-1].quantity_done is not None else None,
             "issues": [r.issue for r in rows_ if r.issue]} for aid, rows_ in work.items()]
    reported_days = defaultdict(set)
    for job in day_jobs:
        reported_days[job.created_by].add(job.work_date)
    register = hindrances.register(project_id, until=week_end)
    in_week = [h for h in register["items"] if h["start_date"] <= we and (h["end_date"] is None or h["end_date"] >= ws)]
    next_end = week_end + timedelta(days=7)
    plan_next: dict[str, dict[str, Any]] = {}
    for t in upcoming:
        if t.work_date > next_end.isoformat():
            continue
        row = plan_next.setdefault(t.activity_id, {"id": t.activity_id, "name": t.activity_name, "unit": t.unit, "target": 0.0,
                                                   "days": 0, "people": set(), "end": t.cumulative_percent})
        row["target"] += t.target
        row["days"] += 1
        row["end"] = t.cumulative_percent
        if t.assignee:
            row["people"].add(names.get(t.assignee, t.assignee))
    pics = []
    for p in photos.gallery(project_id, date_from=ws, date_to=we, limit=6):
        with db.session() as s:
            from app.db import Photo

            record = s.get(Photo, p["id"])
        src = _thumb(record.thumb_path) if record else None
        if src:
            pics.append({**p, "src": src})
    snap_before = progress.weighted(model, progress.actual_on, week_start - timedelta(days=1))
    return {
        "project": project, "week_start": ws, "week_end": we, "curve": curve,
        "curve_svg": _svg_curve(curve, week_start, week_end),
        "planned_now": curve.get("planned_today"), "actual_now": curve.get("actual_today"),
        "actual_change": round((curve.get("actual_today") or 0) - snap_before, 1) if curve.get("points") else None,
        "spi": curve.get("spi"), "forecast": curve.get("forecast_finish"),
        "activities": rows, "done": done, "pending": pending,
        "reporting": sorted(((names.get(u, u), len(d)) for u, d in reported_days.items() if u), key=lambda r: r[0]),
        "hindrances": in_week, "hindrance_totals": register["totals"], "excusable_days": register["excusable_critical_days"],
        "next_week": [{**r, "people": ", ".join(sorted(r["people"]))} for r in plan_next.values()],
        "next_start": (week_end + timedelta(days=1)).isoformat(), "next_end": next_end.isoformat(), "photos": pics,
        "risks": [r for r in risks if r.get("risk_level") != "low" and not r.get("complete")][:5],
    }


def weekly_html(project_id: int, week_end: date, risks: list[dict[str, Any]]) -> str:
    from app import plan_pdf

    data = weekly_data(project_id, week_end, risks)
    return plan_pdf._render("weekly_report.html", "en", project_name=data["project"].name, **data)
