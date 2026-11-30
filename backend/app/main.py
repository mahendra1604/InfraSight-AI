"""InfraSight AI API.

Pipeline: upload -> document reading/OCR -> local LLM extraction (Ollama) -> semantic activity
matching -> human review -> progress, dependency analysis, delay/risk prediction, dashboard, export.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from app import (analysis, db, documents, exporting, hindrances, notify, photos, pipeline, plan_pdf, planning, prediction,
                 progress, projects, quantities, schedules, site_model, weekly)
from app.auth import CurrentUser, DemoPasswordRefused, authenticate, create_token, current_user, require
from app.config import settings
from app.db import Activity, AnalysisJob, Audit, BaselineVersion, PlanTask, Prediction, ProjectMember, Report, User, utcnow
from app.matching import backend_name
from app.qwen_service import QwenBadOutput, QwenTimeout, QwenUnavailable, analyse_image
from app.qwen_service import status as qwen_status

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

VERSION = "0.8.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    mount_frontend()
    reminders = asyncio.create_task(notify.reminder_loop()) if settings.reminder_hour is not None else None
    yield
    if reminders:
        reminders.cancel()


app = FastAPI(title="InfraSight AI", version=VERSION, lifespan=lifespan,
              description="Infrastructure progress monitoring: local LLM extraction, semantic matching, "
                          "dependency analysis and delay-risk prediction. AI output always requires human review.")
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   allow_headers=["Content-Type", "Authorization", "X-Project-Id"])

viewer = Depends(require("viewer"))


@dataclass
class Ctx:
    """The signed-in user and the project the request works in."""
    user: CurrentUser
    project_id: int
    code: str
    name: str
    prefix: str


def scope(role: str):
    """Dependency factory: the user must have `role` and be on the team of the requested project
    (X-Project-Id header or ?project=; default: the user's first project). Admins see every project."""

    def resolver(request: Request, user: CurrentUser = Depends(require(role))) -> Ctx:
        raw = request.headers.get("X-Project-Id") or request.query_params.get("project")
        try:
            requested = int(raw) if raw not in (None, "") else None
        except ValueError:
            raise HTTPException(422, "X-Project-Id must be a project number") from None
        try:
            found = projects.resolve(user, requested)
        except projects.ProjectNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except projects.ProjectAccessError as exc:
            raise HTTPException(403, str(exc)) from exc
        return Ctx(user, found.id, found.code, found.name, found.id_prefix or "")

    return resolver


in_viewer, in_engineer, in_manager = scope("viewer"), scope("engineer"), scope("manager")


# ---------------------------------------------------------------------------
# Health, auth, AI status
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"status": "ok", "version": VERSION, "auth_enabled": settings.auth_enabled}


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


@app.get("/api/auth/config")
def auth_config():
    demo = settings.demo_mode
    return {"auth_enabled": settings.auth_enabled,
            "demo_accounts": [{"username": u, "role": r, "password": p} for u, _, r, p in db.DEMO_USERS] if demo else []}


_failed_logins: dict[str, list[float]] = {}


@app.post("/api/auth/login")
def login(body: LoginInput, request: Request):
    """Five wrong passwords for one account from one address lock it there for 5 minutes (on a public link)."""
    import time

    key = f"{request.client.host if request.client else '?'}|{body.username.strip().lower()}"
    now = time.monotonic()
    recent = [t for t in _failed_logins.get(key, []) if now - t < 300]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many wrong passwords. Wait 5 minutes and try again.")
    try:
        user = authenticate(body.username.strip(), body.password)
    except DemoPasswordRefused as exc:
        raise HTTPException(403, str(exc)) from exc
    if not user:
        _failed_logins[key] = recent + [now]
        raise HTTPException(401, "Wrong username or password")
    _failed_logins.pop(key, None)
    return {"token": create_token(user), "user": user.to_dict()}


@app.get("/api/auth/me")
def me(user: CurrentUser = Depends(current_user)):
    return user.to_dict()


WORKER: dict = {}   # the AI reader's last heartbeat (hosted setup); kept in memory, refreshed every few seconds
WORKER_ONLINE_S = 90


def _worker_online() -> bool:
    import time

    return bool(WORKER) and time.monotonic() - WORKER["seen"] < WORKER_ONLINE_S


@app.get("/api/ai/status", dependencies=[viewer])
async def ai_status():
    if settings.ai_worker == "remote":   # the models run on the AI reader (a laptop), not on this server
        with db.session() as s:
            queued = len(list(s.scalars(select(AnalysisJob.id).where(AnalysisJob.status == "queued"))))
        ai = WORKER.get("ai", {}) if _worker_online() else {}
        return {**{"text_model": settings.text_model, "vision_model": settings.vision_model, "text_installed": False,
                   "vision_installed": False, "warnings": []}, **ai,
                "available": _worker_online() and bool(ai.get("available")), "mode": "remote",
                "worker": {"online": _worker_online(), "name": WORKER.get("name"), "seen_at": WORKER.get("seen_at"),
                           "version": WORKER.get("version")},
                "queued": queued, "matcher": "on the AI reader", "ocr_enabled": True}
    result = await qwen_status()
    result["matcher"] = settings.matcher_backend if settings.matcher_backend != "auto" else "auto (sentence-transformers → ollama → lexical)"
    result["ocr_enabled"] = settings.ocr_enabled
    return result


@app.post("/api/ai/analyse-image")
async def analyse_uploaded_image(file: UploadFile = File(...), instruction: str = Form(default=""),
                                 user: CurrentUser = Depends(require("engineer"))):
    """Synchronous single-image question to the vision model. Creates no reports
    (use POST /api/reports/upload for the full pipeline)."""
    if settings.ai_worker == "remote":
        raise HTTPException(503, "Here the AI runs on the AI reader laptop, so quick questions are not available. "
                                 "Upload the photo as a report instead; it is read when the laptop is on.")
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(415, "Use an image file (PNG, JPEG, WebP, TIFF or BMP)")
    image = await file.read(10_000_001)
    if len(image) > 10_000_000:
        raise HTTPException(413, "Image must be at most 10 MB")
    try:
        result = await analyse_image(image, file.content_type, instruction)
    except QwenUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except QwenTimeout as exc:
        raise HTTPException(504, str(exc)) from exc
    except QwenBadOutput as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"model": (result.get("meta") or {}).get("model", settings.vision_model), "status": "pending_review",
            "instruction": instruction, "source_filename": file.filename, "result": result}


# ---------------------------------------------------------------------------
# Project, activities, reports, review, audit
# ---------------------------------------------------------------------------
@app.get("/api/project")
def project(ctx: Ctx = Depends(in_viewer)):
    """The project this request works in."""
    as_of, live = prediction.as_of_date(ctx.project_id), planning.live(ctx.project_id)
    with db.session() as s:
        details = projects.project_dict(s.get(db.Project, ctx.project_id))
    return {**details, "mode": "live" if live else "setup", "as_of": as_of.isoformat(),
            "can_manage": projects.can_manage(ctx.user, ctx.project_id),
            "description": (f"Day-wise plan approved · progress as of {as_of:%d %B %Y}" if live
                            else f"No approved day-wise plan yet · baseline as of {as_of:%d %B %Y}")}


def _activity_dict(a: Activity) -> dict:
    return {"id": a.id, "name": a.name, "planned": a.planned, "actual": a.actual, "variance": round(a.actual - a.planned, 2),
            "predecessor": a.predecessor, "predecessors": a.predecessors, "planned_start": a.planned_start,
            "planned_finish": a.planned_finish, "duration_days": a.duration_days, "wbs": a.wbs,
            "total_quantity": a.total_quantity, "unit": a.unit, "weight": a.weight,
            "actual_quantity": round(a.actual / 100 * a.total_quantity, 3) if a.total_quantity else None}


def _activities(project_id: int) -> list[Activity]:
    """The project's activities, with planned % taken from its approved baseline day plan (shown only, never saved)."""
    with db.session() as s:
        acts = list(s.scalars(select(Activity).where(Activity.project_id == project_id).order_by(Activity.id)))
    planned = planning.planned_percent(project_id, prediction.as_of_date(project_id))
    for a in acts:
        if a.id in planned:
            a.planned = planned[a.id]
    return acts


@app.get("/api/activities")
def activities(ctx: Ctx = Depends(in_viewer)):
    return [_activity_dict(a) for a in _activities(ctx.project_id)]


@app.get("/api/summary")
def summary(ctx: Ctx = Depends(in_viewer)):
    rows = activities(ctx)
    weighted = progress.snapshot(ctx.project_id)
    return {"activities": len(rows), "planned": weighted["planned"], "actual": weighted["actual"], "spi": weighted["spi"],
            "behind": sum(a["variance"] < 0 for a in rows),
            "method": f"Activity percentages weighted by {weighted['weights_method']}; planned from the approved day plan "
                      "or the schedule dates. Not earned value: there are no costs."}


class WeightInput(BaseModel):
    weight: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False, description="e.g. the BOQ amount; null = automatic")


@app.post("/api/activities/{activity_id}/weight")
def set_activity_weight(activity_id: str, body: WeightInput, ctx: Ctx = Depends(in_manager)):
    """An activity's share of the project for weighted progress (empty for every activity = planned working days)."""
    with db.session() as s:
        activity = _activity_in(s, activity_id, ctx)
        activity.weight = body.weight
        s.add(Audit(report_id=0, project_id=ctx.project_id, action="set_weight", actor=ctx.user.username, created_at=utcnow(),
                    details=f"{ctx.user.display_name}; weight of {activity_id} → {body.weight if body.weight is not None else 'automatic'}"))
        s.commit()
        return _activity_dict(activity)


@app.get("/api/progress/s-curve")
def s_curve(ctx: Ctx = Depends(in_viewer)):
    return progress.s_curve(ctx.project_id)


def _report_dict(r: Report) -> dict:
    return {"id": r.id, "activity_id": r.activity_id, "text": r.text, "progress": r.progress,
            "reporting_date": r.reporting_date, "status": r.status, "source": r.source, "issue": r.issue,
            "extracted_activity": r.extracted_activity, "match_score": r.match_score, "match_method": r.match_method,
            "match_status": r.match_status, "candidates": json.loads(r.candidates_json) if r.candidates_json else [],
            "model": r.model, "job_id": r.job_id, "evidence_page": r.evidence_page, "needs_review": r.needs_review,
            "warnings": json.loads(r.warnings_json) if r.warnings_json else [], "created_at": r.created_at,
            "quantity_done": r.quantity_done, "quantity_unit": r.quantity_unit,
            "plan": {"task_id": r.plan_task_id, "verdict": r.plan_verdict, "target": r.plan_target, "done": r.plan_done,
                     "unit": r.plan_unit, "label": planning.VERDICT_LABEL.get(r.plan_verdict)} if r.plan_verdict else None}


@app.get("/api/reports")
def reports(ctx: Ctx = Depends(in_viewer)):
    with db.session() as s:
        return [_report_dict(r) for r in s.scalars(select(Report).where(Report.project_id == ctx.project_id)
                                                     .order_by(Report.id.desc()))]


def _activity_in(s, activity_id: str, ctx: Ctx) -> Activity:
    activity = s.get(Activity, activity_id)
    if not activity or activity.project_id != ctx.project_id:
        raise HTTPException(404, "Activity not found in this project")
    return activity


class ReportInput(BaseModel):
    activity_id: str
    text: str = Field(min_length=1, max_length=5000)
    progress: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    quantity_done: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False,
                                           description="Cumulative quantity in the activity's unit (alternative to progress)")
    reporting_date: date

    @model_validator(mode="after")
    def _one_measure(self):
        if self.progress is None and self.quantity_done is None:
            raise ValueError("Give either progress (%) or quantity_done")
        return self


@app.post("/api/reports", status_code=201)
def create_report(body: ReportInput, ctx: Ctx = Depends(in_engineer)):
    user = ctx.user
    with db.session() as s:
        activity = _activity_in(s, body.activity_id, ctx)
        progress, quantity_done, notes = body.progress, None, []
        if body.quantity_done is not None:
            qp = quantities.progress_from_quantity(activity.total_quantity, activity.unit, activity.actual, done=body.quantity_done,
                                                   unit=activity.unit)
            if qp.progress is None:
                raise HTTPException(422, qp.reason)
            quantity_done, notes = qp.quantity_done, qp.notes
            if progress is None:
                progress = qp.progress
        report = Report(project_id=ctx.project_id, activity_id=body.activity_id, text=body.text, progress=progress, reporting_date=body.reporting_date.isoformat(),
                        source=f"Manual entry · {user.display_name}", match_status="manual", created_at=utcnow(),
                        quantity_done=quantity_done, quantity_unit=activity.unit if quantity_done is not None else None,
                        warnings_json=json.dumps(notes) if notes else None)
        s.add(report)
        s.commit()
        return {"id": report.id, "status": report.status, "progress": progress}


class QuantityInput(BaseModel):
    total_quantity: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False, description="null clears the quantity")
    unit: Optional[str] = Field(default=None, max_length=20)
    source: Optional[str] = Field(default=None, max_length=300, description="e.g. 'Site plan SP-01, analysis #12'")


@app.post("/api/activities/{activity_id}/quantity")
def set_activity_quantity(activity_id: str, body: QuantityInput, ctx: Ctx = Depends(in_manager)):
    """Set (or clear) an activity's planned total quantity, e.g. from a site-plan take-off."""
    user = ctx.user
    unit = quantities.normalize_unit(body.unit)
    if body.total_quantity is not None and not unit:
        raise HTTPException(422, "A unit is required with a quantity")
    with db.session() as s:
        activity = _activity_in(s, activity_id, ctx)
        before = f"{quantities.fmt(activity.total_quantity)} {activity.unit or ''}".strip()
        activity.total_quantity = body.total_quantity
        activity.unit = unit if body.total_quantity is not None else None
        after = f"{quantities.fmt(activity.total_quantity)} {activity.unit or ''}".strip()
        details = f"{user.display_name} ({user.role}); activity {activity_id}; total quantity {before} → {after}"
        if body.source:
            details += f"; source {body.source}"
        s.add(Audit(report_id=0, project_id=ctx.project_id, action="set_quantity", details=details, actor=user.username,
                    created_at=utcnow()))
        s.execute(Prediction.__table__.delete().where(Prediction.project_id == ctx.project_id))
        s.commit()
        return _activity_dict(activity)


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    activity_id: Optional[str] = Field(default=None, description="Reviewer correction of the matched activity")
    progress: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False, description="Reviewer correction")
    note: Optional[str] = Field(default=None, max_length=1000)


def _model_risk(project_id: int) -> dict[str, dict]:
    try:
        return {p["activity_id"]: p for p in compute_predictions(project_id)["predictions"]}
    except Exception:  # risk is optional context for a plan, never a reason to fail
        return {}


def _after_plan_review(ctx: Ctx) -> Optional[dict]:
    """Confirmed day reports may leave progress off the plan: then a draft re-plan is prepared for the manager."""
    try:
        return planning.after_review(ctx.project_id, ctx.user.username, _model_risk(ctx.project_id))
    except planning.PlanError as exc:
        return {"deviations": [], "plan": None, "message": f"Re-plan not possible: {exc}"}


@app.post("/api/reports/{report_id}/review")
def review(report_id: int, body: Decision, ctx: Ctx = Depends(in_manager)):
    with db.session() as s:
        report = s.get(Report, report_id)
        if not report or report.project_id != ctx.project_id:
            raise HTTPException(404, "Report not found in this project")
        if report.status != "pending":
            raise HTTPException(409, "Report already reviewed")
        corrections = _apply_decision(s, report, body, ctx)
        linked = report.plan_verdict is not None   # a day-report item (planned or unplanned work)
        status, job_id = report.status, report.job_id
        s.commit()
    _announce_reviews({job_id}, ctx)
    return {"status": status, "corrections": corrections, "replan": _after_plan_review(ctx) if linked else None}


def _announce_reviews(job_ids: set, ctx: Ctx) -> None:
    """When every value read from someone's report has been decided, tell them the outcome (once per report)."""
    with db.session() as s:
        for job_id in [j for j in job_ids if j]:
            job = s.get(AnalysisJob, job_id)
            if not job or job.project_id != ctx.project_id or not job.created_by or job.created_by == ctx.user.username:
                continue
            statuses = Counter(s.scalars(select(Report.status).where(Report.job_id == job_id)))
            if not statuses or statuses.get("pending"):
                continue
            day = f" for {date.fromisoformat(job.work_date):%d %b}" if job.work_date else ""
            notify.send(ctx.project_id, [job.created_by], "reviewed", f"{ctx.code}: your report{day} was reviewed",
                        f"{statuses.get('approved', 0)} value(s) confirmed, {statuses.get('rejected', 0)} rejected by "
                        f"{ctx.user.display_name}.", "My reports" if job.purpose == "daily" else "Report review",
                        dedupe_key=f"reviewed:{job_id}")


class BatchDecision(BaseModel):
    job_id: Optional[int] = None
    report_ids: Optional[list[int]] = Field(default=None, max_length=500)
    only_matching: bool = Field(default=True, description="Only reports whose plan check is 'met' or 'ahead' and need no review")


@app.post("/api/reports/approve-batch")
def approve_batch(body: BatchDecision, ctx: Ctx = Depends(in_manager)):
    """Approve many pending reports of the project at once (e.g. every day-report item that matches the plan)."""
    approved, skipped = [], []
    with db.session() as s:
        query = select(Report).where(Report.project_id == ctx.project_id, Report.status == "pending")
        if body.job_id:
            query = query.where(Report.job_id == body.job_id)
        if body.report_ids:
            query = query.where(Report.id.in_(body.report_ids))
        if body.only_matching:
            query = query.where(Report.plan_verdict.in_(["met", "ahead"]))
        for report in s.scalars(query.order_by(Report.reporting_date, Report.id)):
            if body.only_matching and report.needs_review:
                skipped.append({"report_id": report.id, "reason": "Flagged for a closer look; review it individually"})
                continue
            try:   # without corrections, every check runs before anything is changed
                _apply_decision(s, report, Decision(action="approve", note="approved in a batch"), ctx)
                approved.append(report.id)
            except HTTPException as exc:
                skipped.append({"report_id": report.id, "reason": exc.detail})
        s.commit()
    linked = bool(approved) and planning.live(ctx.project_id)
    with db.session() as s:
        _announce_reviews(set(s.scalars(select(Report.job_id).where(Report.id.in_(approved)))) if approved else set(), ctx)
    return {"approved": approved, "skipped": skipped, "replan": _after_plan_review(ctx) if linked else None,
            "message": f"Approved {len(approved)} report(s)" + (f"; {len(skipped)} need individual review." if skipped else ".")}


def _apply_decision(s, report: Report, body: Decision, ctx: Ctx) -> list[str]:
    """Apply an approve/reject decision inside an open session (the caller commits)."""
    user = ctx.user
    corrections = []
    if body.activity_id and body.activity_id != report.activity_id:
        _activity_in(s, body.activity_id, ctx)   # a report can only move to an activity of its own project
        corrections.append(f"activity {report.activity_id}→{body.activity_id}")
        report.activity_id = body.activity_id
    if body.progress is not None and body.progress != report.progress:
        corrections.append(f"progress {report.progress}%→{body.progress}%")
        report.progress = body.progress
    if body.action == "approve":
        latest = s.scalar(select(Report).where(Report.activity_id == report.activity_id, Report.status == "approved")
                          .order_by(Report.reporting_date.desc()).limit(1))
        if latest and report.reporting_date < latest.reporting_date:
            raise HTTPException(409, "A newer approved report exists; historical corrections are not supported yet")
        activity = s.get(Activity, report.activity_id)
        if report.progress < activity.actual:
            raise HTTPException(409, "Cumulative progress cannot decrease")
        activity.actual = report.progress
        s.execute(Prediction.__table__.delete().where(Prediction.project_id == ctx.project_id))  # stale once progress changes
    report.status = "approved" if body.action == "approve" else "rejected"
    details = [f"{user.display_name} ({user.role})", f"activity {report.activity_id}", f"cumulative progress {report.progress}%",
               f"source {report.source}"]
    if report.model:
        details.append(f"model {report.model}")
    if report.match_status and report.match_status != "manual":
        details.append(f"match {report.match_status} via {report.match_method}, score {report.match_score}")
    if corrections:
        details.append("corrected: " + ", ".join(corrections))
    if report.plan_verdict:
        details.append(f"plan check {report.plan_verdict}"
                       + (f" ({quantities.fmt(report.plan_done)} of {quantities.fmt(report.plan_target)} {report.plan_unit})"
                          if report.plan_target is not None and report.plan_done is not None else ""))
    if body.note:
        details.append(f"note: {body.note}")
    s.add(Audit(report_id=report.id, project_id=ctx.project_id, action=body.action, details="; ".join(details),
                actor=user.username, created_at=utcnow()))
    return corrections


@app.get("/api/audit")
def audit(ctx: Ctx = Depends(in_viewer)):
    """The project's audit trail. Admins also see account changes (which belong to no project)."""
    scope_filter = Audit.project_id == ctx.project_id
    if ctx.user.role == "admin":
        scope_filter = scope_filter | Audit.project_id.is_(None)
    with db.session() as s:
        return [{"id": a.id, "report_id": a.report_id, "action": a.action, "details": a.details, "actor": a.actor,
                 "created_at": a.created_at, "project_id": a.project_id}
                for a in s.scalars(select(Audit).where(scope_filter).order_by(Audit.id.desc()))]


# ---------------------------------------------------------------------------
# Report upload -> background AI analysis job
# ---------------------------------------------------------------------------
@app.post("/api/reports/upload", status_code=202)
async def upload_report(background: BackgroundTasks, file: UploadFile = File(...), instruction: str = Form(default=""),
                        mode: Literal["auto", "text", "vision"] = Form(default="auto"), force: bool = Form(default=False),
                        ctx: Ctx = Depends(in_engineer)):
    """Store the file and start extraction in the background. Poll GET /api/jobs/{id}."""
    data = await file.read(25_000_001)
    if len(data) > 25_000_000:
        raise HTTPException(413, "Files must be at most 25 MB")
    if not data:
        raise HTTPException(422, "The file is empty")
    kind = documents.detect_kind(file.filename, file.content_type, data)
    if kind == "schedule":
        raise HTTPException(422, "This looks like a schedule (CSV/Excel). Use Schedule import instead.")
    if kind == "unknown":
        raise HTTPException(415, "Upload a .txt, .docx, .pdf or an image (PNG, JPEG, WebP, TIFF, BMP)")
    instruction = instruction.strip()[:2000]
    if not force:
        sha256 = hashlib.sha256(data).hexdigest()
        existing = pipeline.find_existing_job(sha256, instruction, mode, project_id=ctx.project_id)
        if existing:
            return {**pipeline.job_to_dict(existing), "duplicate": True,
                    "message": f"This file was already analysed (job {existing.id}). Send force=true to analyse it again."}
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0]
    job = pipeline.create_job(data, file.filename or "upload", content_type, instruction, mode, ctx.user.username,
                              project_id=ctx.project_id)
    pipeline.start(job, background)
    return {**pipeline.job_to_dict(job), "duplicate": False}


@app.get("/api/jobs")
def jobs(ctx: Ctx = Depends(in_viewer), limit: int = Query(default=20, ge=1, le=100),
         purpose: Optional[Literal["report", "plan", "dpr", "status", "daily"]] = None):
    with db.session() as s:
        query = select(AnalysisJob).where(AnalysisJob.project_id == ctx.project_id).order_by(AnalysisJob.id.desc()).limit(limit)
        if purpose in ("plan", "dpr", "status", "daily"):
            query = query.where(AnalysisJob.purpose == purpose)
        elif purpose == "report":
            query = query.where((AnalysisJob.purpose == "report") | AnalysisJob.purpose.is_(None))
        return [{k: v for k, v in pipeline.job_to_dict(j).items() if k != "result"} for j in s.scalars(query)]


@app.get("/api/jobs/active", dependencies=[viewer])
def active_jobs():
    """AI jobs queued or running in any project (one model serves them all, one job at a time)."""
    with db.session() as s:
        statuses = list(s.scalars(select(AnalysisJob.status).where(AnalysisJob.status.in_(["queued", "running"]))))
    return {"active": len(statuses), "running": statuses.count("running"), "queued": statuses.count("queued"),
            "mode": settings.ai_worker}


# ---------------------------------------------------------------------------
# Site plans: quantity take-off + draft schedule
# ---------------------------------------------------------------------------
@app.post("/api/plans/upload", status_code=202)
async def upload_plan(background: BackgroundTasks, file: UploadFile = File(...), instruction: str = Form(default=""),
                      mode: Literal["vision", "text"] = Form(default="vision"), force: bool = Form(default=False),
                      ctx: Ctx = Depends(in_manager)):
    """Read the printed dimensions of a site plan / drawing (image or PDF) in the background (project setup: managers)."""
    data = await file.read(25_000_001)
    if len(data) > 25_000_000:
        raise HTTPException(413, "Files must be at most 25 MB")
    if documents.detect_kind(file.filename, file.content_type, data) not in {"image", "pdf"}:
        raise HTTPException(415, "Upload the site plan as an image (PNG, JPEG, TIFF, BMP, WebP) or PDF. "
                                 "Export AutoCAD .dwg/.dxf drawings to PDF or PNG first.")
    instruction = instruction.strip()[:2000]
    if not force:
        existing = pipeline.find_existing_job(hashlib.sha256(data).hexdigest(), instruction, mode, purpose="plan",
                                              project_id=ctx.project_id)
        if existing:
            return {**pipeline.job_to_dict(existing), "duplicate": True,
                    "message": f"This drawing was already read (analysis {existing.id}). Send force=true to read it again."}
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0]
    job = pipeline.create_job(data, file.filename or "plan", content_type, instruction, mode, ctx.user.username, purpose="plan",
                              project_id=ctx.project_id)
    pipeline.start(job, background)
    return {**pipeline.job_to_dict(job), "duplicate": False}


def _plan_result(job_id: int, ctx: Ctx) -> dict:
    with db.session() as s:
        found = s.get(AnalysisJob, job_id)
        if not found or found.purpose != "plan" or found.project_id != ctx.project_id:
            raise HTTPException(404, "Site-plan analysis not found")
        if found.status != "done":
            raise HTTPException(409, f"The analysis is {found.status}")
        return json.loads(found.result_json)


@app.get("/api/plans/{job_id}/draft-schedule.csv")
def plan_draft_schedule(job_id: int, ctx: Ctx = Depends(in_viewer)):
    rows = _plan_result(job_id, ctx)["draft_schedule"]
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="draft-schedule-plan-{job_id}.csv"'})


@app.get("/api/plans/{job_id}/takeoff.csv")
def plan_takeoff(job_id: int, ctx: Ctx = Depends(in_viewer)):
    totals = [{k: v for k, v in t.items() if k not in ("labels", "candidates", "suggestion")} |
              {"labels": " | ".join(t["labels"]), "suggested_activity": (t.get("suggestion") or {}).get("activity_id")}
              for t in _plan_result(job_id, ctx)["takeoff"]["totals"]]
    return Response(exporting.to_csv(totals), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="takeoff-plan-{job_id}.csv"'})


@app.get("/api/jobs/{job_id}")
def job(job_id: int, ctx: Ctx = Depends(in_viewer)):
    with db.session() as s:
        found = s.get(AnalysisJob, job_id)
        if not found or found.project_id != ctx.project_id:
            raise HTTPException(404, "Job not found in this project")
        return pipeline.job_to_dict(found)


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------
def _schedule_rows(filename: Optional[str], data: bytes, keep_missing: bool, ctx: Ctx) -> list[dict]:
    """Read and check a schedule file for the project; its IDs get the project's prefix (A101 -> NH13-A101)."""
    return schedules.validate_rows(schedules.read_rows(filename, data),
                                   schedules.existing_links(ctx.project_id) if keep_missing else None, ctx.prefix)


@app.post("/api/schedules/validate")
async def validate_schedule(file: UploadFile = File(...), keep_missing: bool = Form(default=False),
                            ctx: Ctx = Depends(in_viewer)):
    """Validate a CSV/XLSX schedule without changing project data. keep_missing=true validates a merge."""
    data = await file.read(5_000_001)
    if len(data) > 5_000_000:
        raise HTTPException(413, "Schedule files must be at most 5 MB")
    try:
        cleaned = _schedule_rows(file.filename, data, keep_missing, ctx)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"valid": True, "activities": len(cleaned),
            "with_dates": sum(1 for r in cleaned if r["planned_start"]),
            "with_quantities": sum(1 for r in cleaned if r["total_quantity"] is not None),
            "links": sum(len(r["predecessors"]) for r in cleaned),
            "message": "Schedule is valid. Use Import to " + ("add it to the project." if keep_missing else "make it the project baseline.")}


@app.post("/api/schedules/import")
async def import_schedule(file: UploadFile = File(...), keep_missing: bool = Form(default=False),
                          ctx: Ctx = Depends(in_manager)):
    """keep_missing=false replaces the project's baseline (unreferenced activities not in the file are removed);
    keep_missing=true merges the file into the project's current schedule. Other projects are never touched."""
    data = await file.read(5_000_001)
    if len(data) > 5_000_000:
        raise HTTPException(413, "Schedule files must be at most 5 MB")
    try:
        cleaned = _schedule_rows(file.filename, data, keep_missing, ctx)
        return schedules.import_schedule(cleaned, file.filename or "schedule", ctx.user.username, keep_missing=keep_missing,
                                         project_id=ctx.project_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/schedules/versions")
def schedule_versions(ctx: Ctx = Depends(in_viewer)):
    with db.session() as s:
        return [{"id": v.id, "filename": v.filename, "activities": v.activities, "added": v.added, "updated": v.updated,
                 "removed": v.removed, "imported_by": v.imported_by, "imported_at": v.imported_at}
                for v in s.scalars(select(BaselineVersion).where(BaselineVersion.project_id == ctx.project_id)
                                   .order_by(BaselineVersion.id.desc()))]


@app.post("/api/uploads/validate", dependencies=[viewer])
async def validate_any_upload(file: UploadFile = File(...)):
    """Classify a file and check that it is readable. Never changes project data and never calls the model."""
    data = await file.read(25_000_001)
    if len(data) > 25_000_000:
        raise HTTPException(413, "Files must be at most 25 MB")
    ext = Path(file.filename or "").suffix.lower()
    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    base = {"filename": file.filename, "size_bytes": len(data), "extension": ext, "content_type": mime}
    kind = documents.detect_kind(file.filename, mime, data)
    if kind == "schedule":
        try:
            cleaned = schedules.validate_rows(schedules.read_rows(file.filename, data))
            return {**base, "kind": "schedule", "valid": True, "rows": len(cleaned), "message": "Schedule is valid",
                    "next_step": "Import it as the project baseline"}
        except ValueError as exc:
            return {**base, "kind": "schedule", "valid": False, "message": str(exc), "next_step": "Fix the file and retry"}
    if kind == "unknown":
        return {**base, "kind": "unknown", "valid": False, "status": "unsupported", "message": "File type is not recognized",
                "next_step": "Use CSV/Excel for schedules, or TXT, DOCX, PDF, images for site reports"}
    try:
        info = documents.inspect_document(file.filename, mime, data)
    except documents.UnsupportedDocument as exc:
        return {**base, "kind": kind, "valid": False, "message": str(exc), "next_step": "Export or scan the document again"}
    scanned = info["pages"] - info["text_pages"]
    return {**base, **info, "valid": True,
            "message": f"{kind.upper()} is readable" + (f" ({info['text_pages']} of {info['pages']} pages have a text layer; "
                                                         f"{scanned} will be OCR'd)" if kind == "pdf" else ""),
            "next_step": "Upload it as a site report to extract progress"}


# ---------------------------------------------------------------------------
# Dependency analysis, prediction, export
# ---------------------------------------------------------------------------
@app.get("/api/analysis/dependencies")
def dependencies(ctx: Ctx = Depends(in_viewer)):
    return analysis.dependency_analysis(_activities(ctx.project_id))


@app.get("/api/analysis/impact/{activity_id}")
def impact(activity_id: str, delay_days: float = Query(default=5, ge=0, le=365), ctx: Ctx = Depends(in_viewer)):
    try:
        return analysis.downstream_impact(_activities(ctx.project_id), activity_id, delay_days)
    except KeyError:
        raise HTTPException(404, "Activity not found")
    except ValueError as exc:
        raise HTTPException(422, str(exc))


def _issues_by_activity(project_id: int) -> dict[str, list[str]]:
    issues: dict[str, list[str]] = {}
    with db.session() as s:
        for r in s.scalars(select(Report).where(Report.project_id == project_id, Report.status != "rejected")):
            text = r.issue or (r.text if any(w in r.text.lower() for w in ("delay", "issue", "interrupt", "waiting", "shortage")) else "")
            if text:
                issues.setdefault(r.activity_id, []).append(text)
    for activity_id, texts in hindrances.open_issues(project_id).items():
        issues.setdefault(activity_id, []).extend(texts)
    return issues


def compute_predictions(project_id: int) -> dict:
    acts = _activities(project_id)
    dep = analysis.dependency_analysis(acts)
    if not dep["valid"]:
        raise HTTPException(422, dep["message"])
    result = prediction.predict(dep["nodes"], {a.id: a for a in acts}, _issues_by_activity(project_id),
                                prediction.as_of_date(project_id))
    now = utcnow()
    with db.session() as s:
        s.execute(Prediction.__table__.delete().where(Prediction.project_id == project_id))
        for p in result["predictions"]:
            s.add(Prediction(project_id=project_id, activity_id=p["activity_id"], delay_probability=p["delay_probability"],
                             expected_delay_days=p["expected_delay_days"], downstream_count=p["downstream_count"],
                             risk_score=p["risk_score"], risk_level=p["risk_level"], factors_json=json.dumps(p["factors"]),
                             model_version=result["model"]["version"], computed_at=now))
        s.commit()
    result["computed_at"] = now
    return result


@app.get("/api/predictions")
def predictions(ctx: Ctx = Depends(in_viewer)):
    return compute_predictions(ctx.project_id)


@app.get("/api/site-model")
def get_site_model(plan_job: Optional[int] = Query(default=None, description="Site-plan analysis to use (default: latest)"),
                   ctx: Ctx = Depends(in_viewer)):
    """3D site model: plan elements with linked activities, approved progress and delay risk."""
    acts = _activities(ctx.project_id)
    try:
        risk = {p["activity_id"]: p for p in compute_predictions(ctx.project_id)["predictions"]}
    except HTTPException:
        risk = {}
    with db.session() as s:
        query = select(AnalysisJob).where(AnalysisJob.project_id == ctx.project_id, AnalysisJob.purpose == "plan",
                                          AnalysisJob.status == "done")
        query = query.where(AnalysisJob.id == plan_job) if plan_job else query.order_by(AnalysisJob.id.desc()).limit(1)
        job = s.scalar(query)
        plan = json.loads(job.result_json) if job and job.result_json else None
        label = f"{job.filename} (analysis #{job.id})" if job else None
    return site_model.build_site_model(acts, risk, plan, label)


@app.post("/api/predictions/train", dependencies=[Depends(require("admin"))])
def train_predictions():
    meta = prediction.train()
    return {"model": meta, "message": "Delay model retrained on the synthetic dataset."}


@app.get("/api/export/report.xlsx")
def export_report(ctx: Ctx = Depends(in_viewer)):
    content = exporting.project_workbook(project(ctx), summary(ctx), activities(ctx), dependencies(ctx),
                                         compute_predictions(ctx.project_id), reports(ctx), audit(ctx), ctx.user.display_name)
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition":
                             f'attachment; filename="infrasight-{ctx.code.lower()}-report-{date.today()}.xlsx"'})


@app.get("/api/export/{dataset}.csv")
def export_csv(dataset: Literal["activities", "reports", "predictions", "audit", "jobs"], ctx: Ctx = Depends(in_viewer)):
    rows = {"activities": lambda: activities(ctx), "reports": lambda: reports(ctx), "audit": lambda: audit(ctx),
            "jobs": lambda: jobs(ctx, 100), "predictions": lambda: compute_predictions(ctx.project_id)["predictions"]}[dataset]()
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{ctx.code.lower()}-{dataset}.csv"'})


@app.get("/api/system", dependencies=[viewer])
def system_info():
    return {"version": VERSION, "matcher_backend": backend_name(), "text_model": settings.text_model,
            "vision_model": settings.vision_model, "num_ctx": settings.num_ctx, "timeout_s": settings.llm_timeout,
            "auth_enabled": settings.auth_enabled}


# ---------------------------------------------------------------------------
# Day-wise planning workflow
#   manager uploads a DPR -> AI reads the work items -> draft day-wise plan + risk analysis
#   -> manager edits, assigns engineers and approves -> engineers see "My day" and submit day reports
#   -> AI reads each day report and checks it against that day's targets -> manager confirms
#   -> if confirmed progress is off the plan, a draft re-plan is prepared for approval
# ---------------------------------------------------------------------------
async def _read_submission(file: Optional[UploadFile], text: str, text_name: str) -> tuple[bytes, str, Optional[str]]:
    """A document upload, or text typed in the browser (stored as a .txt file so it follows the same pipeline)."""
    if file is not None and file.filename:
        data = await file.read(25_000_001)
        if len(data) > 25_000_000:
            raise HTTPException(413, "Files must be at most 25 MB")
        if not data:
            raise HTTPException(422, "The file is empty")
        kind = documents.detect_kind(file.filename, file.content_type, data)
        if kind == "schedule":
            raise HTTPException(422, "This looks like a schedule (CSV/Excel). Use Schedule import instead.")
        if kind == "unknown":
            raise HTTPException(415, "Upload a .txt, .docx, .pdf or an image (PNG, JPEG, WebP, TIFF, BMP)")
        return data, file.filename, file.content_type or mimetypes.guess_type(file.filename)[0]
    text = (text or "").strip()
    if not text:
        raise HTTPException(422, "Attach a file or type the report")
    if len(text) > 100_000:
        raise HTTPException(413, "Typed reports must be at most 100,000 characters")
    return text.encode("utf-8"), text_name, "text/plain"


@app.post("/api/dpr/upload", status_code=202)
async def upload_dpr(background: BackgroundTasks, kind: Literal["project", "progress"] = Form(...),
                     file: Optional[UploadFile] = File(default=None), text: str = Form(default=""),
                     start_date: Optional[date] = Form(default=None), days_per_week: int = Form(default=6, ge=5, le=7),
                     report_date: Optional[date] = Form(default=None), instruction: str = Form(default=""),
                     mode: Literal["auto", "text", "vision"] = Form(default="auto"), force: bool = Form(default=False),
                     new_project: str = Form(default="", max_length=200), new_project_code: str = Form(default="", max_length=8),
                     ctx: Ctx = Depends(in_manager)):
    """kind=project: a Detailed Project Report -> draft day-wise plan with risk analysis (GET /api/workplans).
    kind=progress: a site daily progress report -> pending progress reports, checked against that day's plan.
    new_project: read the DPR into a new project of that name (created now) instead of the current project."""
    user = ctx.user
    instruction = instruction.strip()[:2000]
    project_id, created_project = ctx.project_id, None
    if kind == "project" and new_project.strip():
        data, filename, content_type = await _read_submission(file, text, "detailed-project-report.txt")   # check first
        try:
            created_project = projects.create(user, new_project, new_project_code or None, days_per_week=days_per_week,
                                              start_date=start_date.isoformat() if start_date else None)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        project_id = created_project["id"]
    if kind == "project":
        data, filename, content_type = await _read_submission(file, text, "detailed-project-report.txt")
        options = {"start_date": start_date.isoformat() if start_date else None, "days_per_week": days_per_week}
        if force:
            options["force_read"] = True   # also skips the "does not look like a DPR" check
        if not force and not created_project:
            existing = pipeline.find_existing_job(hashlib.sha256(data).hexdigest(), instruction, mode, purpose="dpr",
                                                  project_id=project_id)
            if existing and existing.options_json == json.dumps(options):
                return {**pipeline.job_to_dict(existing), "duplicate": True,
                        "message": f"This DPR was already read with the same settings (analysis {existing.id}). "
                                   "Send force=true to read it again."}
        job = pipeline.create_job(data, filename, content_type, instruction, mode, user.username, purpose="dpr", options=options,
                                  project_id=project_id)
        pipeline.start(job, background)
    else:
        day = report_date or planning.today()
        data, filename, content_type = await _read_submission(file, text, f"site-progress-{day}.txt")
        job = pipeline.create_job(data, filename, content_type, instruction, mode, user.username, purpose="status",
                                  work_date=day.isoformat(), project_id=project_id)
        pipeline.start(job, background)
    return {**pipeline.job_to_dict(job), "duplicate": False, "project": created_project}


def _plan_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except planning.PlanError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/workplans")
def workplans(ctx: Ctx = Depends(in_viewer)):
    return planning.list_plans(ctx.project_id)


@app.get("/api/workplans/{plan_id}")
def workplan(plan_id: int, ctx: Ctx = Depends(in_viewer)):
    return _plan_call(planning.get_plan, plan_id, project_id=ctx.project_id)


class PlanEdit(BaseModel):
    items: list[dict] = Field(min_length=1, max_length=500)
    start_date: Optional[date] = None
    days_per_week: Optional[int] = Field(default=None, ge=5, le=7)


@app.put("/api/workplans/{plan_id}")
def edit_workplan(plan_id: int, body: PlanEdit, ctx: Ctx = Depends(in_manager)):
    """Edit a draft: names, quantities, durations, links, engineers, start date, working days. Tasks and risk are rebuilt."""
    return _plan_call(planning.update_draft, plan_id, body.items, body.start_date.isoformat() if body.start_date else None,
                      body.days_per_week, ctx.user.username, project_id=ctx.project_id)


class PlanApproval(BaseModel):
    replace_schedule: bool = Field(default=True, description="Baseline plans: replace the schedule (false = add to it)")
    default_assignee: Optional[str] = Field(default=None, description="Engineer for tasks nobody is assigned to")


@app.post("/api/workplans/{plan_id}/approve")
def approve_workplan(plan_id: int, body: PlanApproval, ctx: Ctx = Depends(in_manager)):
    return _plan_call(planning.approve, plan_id, ctx.user.username, body.replace_schedule, body.default_assignee,
                      project_id=ctx.project_id)


@app.post("/api/workplans/{plan_id}/discard")
def discard_workplan(plan_id: int, ctx: Ctx = Depends(in_manager)):
    _plan_call(planning.discard, plan_id, ctx.user.username, project_id=ctx.project_id)
    return {"status": "discarded"}


class PlanAssignment(BaseModel):
    assignee: Optional[str] = Field(default=None, max_length=80)
    activity_id: Optional[str] = Field(default=None, max_length=50, description="null = every activity")


@app.post("/api/workplans/{plan_id}/assign")
def assign_workplan(plan_id: int, body: PlanAssignment, ctx: Ctx = Depends(in_manager)):
    return _plan_call(planning.assign, plan_id, body.assignee, body.activity_id, ctx.user.username, project_id=ctx.project_id)


class ReplanInput(BaseModel):
    from_date: Optional[date] = None


@app.post("/api/workplans/replan")
def replan_workplan(body: ReplanInput, ctx: Ctx = Depends(in_manager)):
    """Draft a plan for the project's remaining work from approved progress (replaces an older draft re-plan)."""
    plan = _plan_call(planning.replan, ctx.project_id, ctx.user.username, body.from_date,
                      f"Re-plan requested by {ctx.user.display_name}", _model_risk(ctx.project_id))
    if not plan:
        raise HTTPException(409, "Every activity is complete; there is nothing left to plan.")
    return plan


@app.get("/api/workplans/{plan_id}/tasks.csv")
def workplan_csv(plan_id: int, ctx: Ctx = Depends(in_viewer)):
    plan = _plan_call(planning.get_plan, plan_id, project_id=ctx.project_id)
    rows = [{k: t[k] for k in ("work_date", "activity_id", "activity_name", "target", "unit", "cumulative_target",
                               "cumulative_percent", "day_number", "days_total", "assignee", "status", "carried_over")}
            for t in plan["tasks"]]
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="day-plan-{plan_id}.csv"'})


@app.get("/api/day")
def day_plan(day: Optional[date] = Query(default=None, alias="date"), assignee: Optional[str] = None,
             ctx: Ctx = Depends(in_viewer)):
    """One day's tasks in the project. Engineers always see their own; managers and viewers can filter by engineer."""
    who = ctx.user.username if ctx.user.role == "engineer" else assignee
    return planning.day_view(ctx.project_id, day or planning.today(), who)


PrintOutput = Literal["pdf", "html"]


def _pdf_response(build, filename: str, *args, output: str = "pdf") -> Response:
    """The printable page as a PDF, or (output=html, or a server without Edge/Chrome) as HTML that the user's own
    browser prints: a small free server has no room for a browser, and the page looks the same either way."""
    try:
        html = build(*args)
        if output == "html":
            return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
        content = plan_pdf.html_to_pdf(html)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except plan_pdf.PdfUnavailable as exc:
        raise HTTPException(503, f"{exc} Use the printable page instead (as=html).", headers={"X-Printable": "html"}) from exc
    return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


PdfLanguage = Literal["en", "hi", "te"]


@app.get("/api/day/sheet.pdf")
def day_sheet_pdf(day: Optional[date] = Query(default=None, alias="date"), assignee: Optional[str] = None,
                  lang: PdfLanguage = "en", output: PrintOutput = Query(default="pdf", alias="as"),
                  ctx: Ctx = Depends(in_viewer)):
    """Printable day sheet with hand-fill columns. Engineers get their own; managers can print every engineer's
    sheet for the day (one page each) by leaving `assignee` empty."""
    who = ctx.user.username if ctx.user.role == "engineer" else assignee
    day = day or planning.today()
    return _pdf_response(plan_pdf.day_sheets_html, f"{ctx.code.lower()}-day-sheet-{day}{'-' + who if who else ''}.pdf",
                         ctx.project_id, day, who, lang, output=output)


@app.get("/api/day/lookahead.pdf")
def lookahead_pdf(start: Optional[date] = Query(default=None, alias="from"), days: int = Query(default=7, ge=1, le=31),
                  assignee: Optional[str] = None, lang: PdfLanguage = "en", output: PrintOutput = Query(default="pdf", alias="as"),
                  ctx: Ctx = Depends(in_viewer)):
    who = ctx.user.username if ctx.user.role == "engineer" else assignee
    start = start or planning.today()
    return _pdf_response(plan_pdf.lookahead_html, f"{ctx.code.lower()}-look-ahead-{start}-{days}d{'-' + who if who else ''}.pdf",
                         ctx.project_id, start, days, who, lang, output=output)


@app.get("/api/workplans/{plan_id}/report.pdf")
def workplan_pdf(plan_id: int, lang: PdfLanguage = "en", output: PrintOutput = Query(default="pdf", alias="as"),
                 ctx: Ctx = Depends(in_viewer)):
    return _pdf_response(plan_pdf.plan_report_html, f"{ctx.code.lower()}-day-plan-{plan_id}.pdf", plan_id, lang, ctx.project_id,
                         output=output)


@app.post("/api/daily-reports", status_code=202)
async def submit_daily_report(background: BackgroundTasks, file: Optional[UploadFile] = File(default=None),
                              text: str = Form(default=""), work_date: Optional[date] = Form(default=None),
                              mode: Literal["auto", "text", "vision"] = Form(default="auto"),
                              ctx: Ctx = Depends(in_engineer)):
    """An engineer's report for one plan day of the project (typed or uploaded). The model reads it without seeing the
    targets, then the code checks each item against that day's plan."""
    user = ctx.user
    day = work_date or planning.today()
    if day > planning.today():
        raise HTTPException(422, "A day report cannot be for a future date")
    data, filename, content_type = await _read_submission(file, text, f"day-report-{day}-{user.username}.txt")
    job = pipeline.create_job(data, filename, content_type, "", mode, user.username, purpose="daily", work_date=day.isoformat(),
                              project_id=ctx.project_id)
    pipeline.start(job, background)
    return {**pipeline.job_to_dict(job), "duplicate": False}


@app.get("/api/daily-reports")
def daily_reports(limit: int = Query(default=30, ge=1, le=200), ctx: Ctx = Depends(in_engineer)):
    """The project's day reports with their plan check. Engineers see their own; managers see everyone's."""
    with db.session() as s:
        query = (select(AnalysisJob).where(AnalysisJob.project_id == ctx.project_id, AnalysisJob.purpose == "daily")
                 .order_by(AnalysisJob.id.desc()).limit(limit))
        if ctx.user.role == "engineer":
            query = query.where(AnalysisJob.created_by == ctx.user.username)
        out = []
        for job in s.scalars(query):
            data = pipeline.job_to_dict(job)
            result = data.pop("result") or {}
            ids = [c["report_id"] for c in result.get("created_reports", []) if c.get("report_id")]
            statuses = dict(Counter(s.scalars(select(Report.status).where(Report.id.in_(ids))))) if ids else {}
            out.append({**data, "verification": result.get("verification"), "report_status": statuses,
                        "created": len(ids), "skipped": len(result.get("skipped", []))})
        return out


# ---------------------------------------------------------------------------
# Users (admin). Managers can list users to assign engineers.
# ---------------------------------------------------------------------------
class UserInput(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9._-]{3,40}$", description="lower-case letters, digits, . _ -")
    display_name: str = Field(min_length=1, max_length=80)
    role: Literal["viewer", "engineer", "manager", "admin"]
    password: str = Field(min_length=6, max_length=200)
    project_ids: list[int] = Field(default_factory=list, max_length=100, description="Project teams the user joins")


class UserUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    role: Optional[Literal["viewer", "engineer", "manager", "admin"]] = None
    password: Optional[str] = Field(default=None, min_length=6, max_length=200)


def _user_dict(u: User, teams: Optional[dict[str, list[int]]] = None) -> dict:
    out = {"username": u.username, "display_name": u.display_name, "role": u.role}
    if teams is not None:
        out["projects"] = teams.get(u.username, [])
    return out


@app.get("/api/users", dependencies=[Depends(require("manager"))])
def users():
    with db.session() as s:
        teams: dict[str, list[int]] = {}
        for member in s.scalars(select(ProjectMember).order_by(ProjectMember.project_id)):
            teams.setdefault(member.username, []).append(member.project_id)
        return [_user_dict(u, teams) for u in s.scalars(select(User).order_by(User.role, User.username))]


@app.post("/api/users", status_code=201)
def create_user(body: UserInput, user: CurrentUser = Depends(require("admin"))):
    with db.session() as s:
        if s.scalar(select(User.id).where(User.username == body.username)):
            raise HTTPException(409, "That username is taken")
        created = User(username=body.username, display_name=body.display_name.strip(), role=body.role,
                       password_hash=db.hash_password(body.password))
        s.add(created)
        for project_id in dict.fromkeys(body.project_ids):
            if not s.get(db.Project, project_id):
                raise HTTPException(404, f"Project {project_id} not found")
            s.add(ProjectMember(project_id=project_id, username=body.username, added_by=user.username, added_at=utcnow()))
        s.add(Audit(report_id=0, action="user_create", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name} created {body.username} ({body.role})"))
        s.commit()
        return _user_dict(created)


@app.patch("/api/users/{username}")
def update_user(username: str, body: UserUpdate, user: CurrentUser = Depends(require("admin"))):
    with db.session() as s:
        target = s.scalar(select(User).where(User.username == username))
        if not target:
            raise HTTPException(404, "User not found")
        if username == user.username and body.role and body.role != "admin":
            raise HTTPException(422, "You cannot remove your own admin role")
        changes = []
        if body.display_name:
            target.display_name = body.display_name.strip()
            changes.append("name")
        if body.role and body.role != target.role:
            changes.append(f"role {target.role}→{body.role}")
            target.role = body.role
        if body.password:
            target.password_hash = db.hash_password(body.password)
            changes.append("password reset")
        s.add(Audit(report_id=0, action="user_update", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name} updated {username}: {', '.join(changes) or 'no change'}"))
        s.commit()
        return {**_user_dict(target), "note": "The new role applies immediately." if body.role else None}


@app.delete("/api/users/{username}")
def delete_user(username: str, user: CurrentUser = Depends(require("admin"))):
    if username == user.username:
        raise HTTPException(422, "You cannot delete your own account")
    with db.session() as s:
        target = s.scalar(select(User).where(User.username == username))
        if not target:
            raise HTTPException(404, "User not found")
        freed = (s.query(PlanTask).filter(PlanTask.assignee == username, PlanTask.work_date >= planning.today().isoformat())
                 .update({PlanTask.assignee: None}, synchronize_session=False))
        s.query(ProjectMember).filter(ProjectMember.username == username).delete()
        s.delete(target)
        s.add(Audit(report_id=0, action="user_delete", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name} deleted {username}; {freed} upcoming task(s) unassigned"))
        s.commit()
    return {"deleted": username, "unassigned_tasks": freed}


# ---------------------------------------------------------------------------
# Projects and project teams
#   admin: every project; manager: the projects on whose team they are (and can create new ones);
#   engineer / viewer: their projects only. Every project-scoped request names its project (X-Project-Id).
# ---------------------------------------------------------------------------
class ProjectInput(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    code: Optional[str] = Field(default=None, max_length=8, description="2-8 letters/digits, e.g. NH13 (generated if empty)")
    client: Optional[str] = Field(default=None, max_length=200)
    location: Optional[str] = Field(default=None, max_length=200)
    start_date: Optional[date] = None
    completion_date: Optional[date] = None
    days_per_week: int = Field(default=6, ge=5, le=7)


class ProjectUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=200)
    client: Optional[str] = Field(default=None, max_length=200)
    location: Optional[str] = Field(default=None, max_length=200)
    start_date: Optional[date] = None
    completion_date: Optional[date] = None
    days_per_week: Optional[int] = Field(default=None, ge=5, le=7)
    status: Optional[Literal["active", "on_hold", "completed"]] = None


class MemberInput(BaseModel):
    username: str = Field(min_length=1, max_length=80)


def _managed(user: CurrentUser, project_id: int) -> None:
    with db.session() as s:
        if not s.get(db.Project, project_id):
            raise HTTPException(404, "Project not found")
    if not projects.can_manage(user, project_id):
        raise HTTPException(403, "Only the admin or a manager on this project's team can change it.")


def _iso(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if value else None


@app.get("/api/projects")
def list_projects(user: CurrentUser = Depends(require("viewer"))):
    """The projects the user can open, with one line of status each (portfolio view)."""
    return projects.overview(user, planning.today())


@app.post("/api/projects", status_code=201)
def create_project(body: ProjectInput, user: CurrentUser = Depends(require("manager"))):
    try:
        return projects.create(user, body.name, body.code, client=body.client, location=body.location,
                               start_date=_iso(body.start_date), completion_date=_iso(body.completion_date),
                               days_per_week=body.days_per_week)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.patch("/api/projects/{project_id}")
def update_project(project_id: int, body: ProjectUpdate, user: CurrentUser = Depends(require("manager"))):
    _managed(user, project_id)
    fields = body.model_dump(exclude_none=True)
    for key in ("start_date", "completion_date"):
        if key in fields:
            fields[key] = fields[key].isoformat()
    return projects.update(user, project_id, **fields)


@app.get("/api/projects/{project_id}/members")
def project_members(project_id: int, user: CurrentUser = Depends(require("viewer"))):
    try:
        projects.resolve(user, project_id)
    except projects.ProjectNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except projects.ProjectAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    return projects.team(project_id)


@app.post("/api/projects/{project_id}/members", status_code=201)
def add_project_member(project_id: int, body: MemberInput, user: CurrentUser = Depends(require("manager"))):
    _managed(user, project_id)
    try:
        projects.add_member(user, project_id, body.username.strip())
    except projects.ProjectNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return projects.team(project_id)


@app.delete("/api/projects/{project_id}/members/{username}")
def remove_project_member(project_id: int, username: str, user: CurrentUser = Depends(require("manager"))):
    _managed(user, project_id)
    if username == user.username and user.role != "admin":
        raise HTTPException(422, "You cannot remove yourself from the team; ask the admin.")
    try:
        freed = projects.remove_member(user, project_id, username)
    except projects.ProjectNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"team": projects.team(project_id), "unassigned_tasks": freed}


# ---------------------------------------------------------------------------
# Notifications and the daily reporting board
# ---------------------------------------------------------------------------
class ReadInput(BaseModel):
    ids: Optional[list[int]] = Field(default=None, max_length=500, description="null = all")


@app.get("/api/notifications")
def notifications(unread_only: bool = False, limit: int = Query(default=30, ge=1, le=100),
                  user: CurrentUser = Depends(require("viewer"))):
    """The signed-in person's messages from every project they are on."""
    return notify.inbox(user.username, unread_only, limit)


@app.post("/api/notifications/read")
def read_notifications(body: ReadInput, user: CurrentUser = Depends(require("viewer"))):
    return {"marked": notify.mark_read(user.username, body.ids), **notify.inbox(user.username, limit=1)}


@app.get("/api/reporting-status")
def reporting_status(day: Optional[date] = Query(default=None, alias="date"), ctx: Ctx = Depends(in_viewer)):
    """Who sent a day report for `date` (default today), who has not, and how it compared with the plan."""
    return notify.reporting_status(ctx.project_id, day or planning.today())


class RemindInput(BaseModel):
    day: Optional[date] = Field(default=None, alias="date")
    usernames: Optional[list[str]] = Field(default=None, max_length=200, description="null = everyone still missing")


@app.post("/api/reporting-status/remind")
def remind(body: RemindInput, ctx: Ctx = Depends(in_manager)):
    day = body.day or planning.today()
    sent = notify.remind(ctx.project_id, day, body.usernames, by=ctx.user.display_name)
    return {"sent": sent, "message": f"Reminder sent to {len(sent)} engineer(s)." if sent else "Nobody is missing a day report."}


# ---------------------------------------------------------------------------
# Hindrance register and working calendar
# ---------------------------------------------------------------------------
HindranceCategory = Literal[tuple(hindrances.CATEGORIES)]
Responsible = Literal[tuple(hindrances.RESPONSIBLE)]


class HindranceInput(BaseModel):
    category: HindranceCategory
    description: str = Field(min_length=3, max_length=2000)
    responsible: Responsible
    start_date: date
    end_date: Optional[date] = None
    impact: Literal["stopped", "slowed"] = "stopped"
    activity_id: Optional[str] = Field(default=None, max_length=50, description="null = the whole site")
    report_id: Optional[int] = None


class HindranceUpdate(BaseModel):
    category: Optional[HindranceCategory] = None
    description: Optional[str] = Field(default=None, min_length=3, max_length=2000)
    responsible: Optional[Responsible] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    impact: Optional[Literal["stopped", "slowed"]] = None
    resolution: Optional[str] = Field(default=None, max_length=2000)
    status: Optional[Literal["open"]] = Field(default=None, description="'open' reopens a closed hindrance")


def _hindrance_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except hindrances.HindranceError as exc:
        raise HTTPException(422, str(exc)) from exc


def _iso_fields(model: BaseModel) -> dict:
    return {k: v.isoformat() if isinstance(v, date) else v for k, v in model.model_dump(exclude_none=True).items()}


@app.get("/api/hindrances")
def hindrance_register(status: Optional[Literal["open", "closed"]] = None, ctx: Ctx = Depends(in_viewer)):
    return hindrances.register(ctx.project_id, status)


@app.post("/api/hindrances", status_code=201)
def add_hindrance(body: HindranceInput, ctx: Ctx = Depends(in_engineer)):
    """Engineers report hindrances from site; managers keep the register."""
    return _hindrance_call(hindrances.create, ctx.project_id, ctx.user, **_iso_fields(body))


@app.patch("/api/hindrances/{hindrance_id}")
def edit_hindrance(hindrance_id: int, body: HindranceUpdate, ctx: Ctx = Depends(in_manager)):
    return _hindrance_call(hindrances.update, ctx.project_id, hindrance_id, ctx.user, **_iso_fields(body))


@app.get("/api/hindrances.csv")
def hindrance_csv(ctx: Ctx = Depends(in_viewer)):
    rows = [{k: h[k] for k in ("id", "start_date", "end_date", "days", "status", "activity_id", "activity_name", "category_label",
                               "description", "responsible_label", "impact", "critical", "reported_by", "closed_by", "resolution")}
            for h in hindrances.register(ctx.project_id)["items"]]
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{ctx.code.lower()}-hindrance-register.csv"'})


class ClosureInput(BaseModel):
    start_date: date
    end_date: Optional[date] = None
    name: str = Field(min_length=2, max_length=200)
    kind: Literal["holiday", "season", "closure"] = "holiday"


@app.get("/api/calendar")
def project_calendar(ctx: Ctx = Depends(in_viewer)):
    return hindrances.calendar(ctx.project_id)


@app.post("/api/calendar", status_code=201)
def add_closure(body: ClosureInput, ctx: Ctx = Depends(in_manager)):
    return _hindrance_call(hindrances.add_closure, ctx.project_id, ctx.user, body.start_date.isoformat(),
                           body.end_date.isoformat() if body.end_date else None, body.name, body.kind)


@app.post("/api/calendar/national-holidays", status_code=201)
def add_national_holidays(ctx: Ctx = Depends(in_manager)):
    """Republic Day, Independence Day and Gandhi Jayanti for every year the project's plans cover."""
    return hindrances.add_national_holidays(ctx.project_id, ctx.user, hindrances.plan_years(ctx.project_id))


@app.delete("/api/calendar/{closure_id}")
def remove_closure(closure_id: int, ctx: Ctx = Depends(in_manager)):
    return _hindrance_call(hindrances.remove_closure, ctx.project_id, closure_id, ctx.user)


# ---------------------------------------------------------------------------
# Site photos
# ---------------------------------------------------------------------------
@app.post("/api/photos", status_code=201)
async def add_photos(files: list[UploadFile] = File(...), activity_id: str = Form(default=""), work_date: Optional[date] = Form(default=None),
                     caption: str = Form(default="", max_length=300), ctx: Ctx = Depends(in_engineer)):
    if len(files) > 20:
        raise HTTPException(413, "At most 20 photos at a time")
    added = []
    for upload in files:
        data = await upload.read(photos.MAX_BYTES + 1)
        try:
            added.append(await asyncio.to_thread(photos.store, ctx.project_id, data, upload.filename or "photo", ctx.user,
                                                 work_date or planning.today(), activity_id or None, caption or None))
        except photos.PhotoError as exc:
            raise HTTPException(422, f"{upload.filename}: {exc}") from exc
    return {"photos": added, "message": f"{len(added)} photo(s) added."}


@app.get("/api/photos")
def list_photos(activity_id: Optional[str] = None, day: Optional[date] = Query(default=None, alias="date"),
                date_from: Optional[date] = Query(default=None, alias="from"), date_to: Optional[date] = Query(default=None, alias="to"),
                limit: int = Query(default=200, ge=1, le=500), ctx: Ctx = Depends(in_viewer)):
    iso = lambda d: d.isoformat() if d else None   # noqa: E731
    return photos.gallery(ctx.project_id, activity_id, iso(day), iso(date_from), iso(date_to), limit)


@app.get("/api/photos/{photo_id}/image")
def photo_image(photo_id: int, size: Literal["thumb", "full"] = "thumb", ctx: Ctx = Depends(in_viewer)):
    try:
        data, media = photos.file_of(ctx.project_id, photo_id, size)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return Response(data, media_type=media, headers={"Cache-Control": "private, max-age=86400"})


@app.delete("/api/photos/{photo_id}")
def remove_photo(photo_id: int, ctx: Ctx = Depends(in_engineer)):
    try:
        photos.remove(ctx.project_id, photo_id, ctx.user)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    return {"deleted": photo_id}


# ---------------------------------------------------------------------------
# Weekly client progress report
# ---------------------------------------------------------------------------
def _risk_rows(project_id: int) -> list[dict]:
    try:
        return compute_predictions(project_id)["predictions"]
    except Exception:   # the report is still useful without the delay model
        return []


@app.get("/api/reports/weekly.pdf")
def weekly_pdf(week_end: Optional[date] = None, output: PrintOutput = Query(default="pdf", alias="as"),
               ctx: Ctx = Depends(in_viewer)):
    """One week of the project for the client: progress and S-curve, work done, hindrances, photos, next week's plan."""
    end = week_end or planning.today()
    return _pdf_response(weekly.weekly_html, f"{ctx.code.lower()}-weekly-report-{end}.pdf", ctx.project_id, end,
                         _risk_rows(ctx.project_id), output=output)


# ---------------------------------------------------------------------------
# The AI reader (hosted setup: AI_WORKER=remote)
#   A laptop with Ollama runs `python -m app.worker`. It signs in with WORKER_KEY, takes the oldest queued job,
#   downloads its file, reads it (OCR + local LLM + activity matching) and sends the reading back; this server then
#   finishes the job exactly as on one computer (reports, plan, plan check, notifications).
# ---------------------------------------------------------------------------
def worker_auth(request: Request) -> str:
    import secrets as _secrets

    expected = settings.worker_key
    if not expected:
        raise HTTPException(503, "WORKER_KEY is not set on the server")
    given = request.headers.get("X-Worker-Key", "")
    if not _secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "Wrong worker key")
    return request.headers.get("X-Worker-Name", "AI reader")[:80]


class WorkerHeartbeat(BaseModel):
    ai: dict = Field(default_factory=dict)
    version: Optional[str] = Field(default=None, max_length=40)


@app.post("/api/worker/heartbeat")
def worker_heartbeat(body: WorkerHeartbeat, name: str = Depends(worker_auth)):
    import time

    WORKER.update(seen=time.monotonic(), seen_at=utcnow(), name=name, ai=body.ai, version=body.version)
    with db.session() as s:
        queued = len(list(s.scalars(select(AnalysisJob.id).where(AnalysisJob.status == "queued"))))
    return {"queued": queued, "server_version": VERSION}


def _requeue_stale() -> None:
    """Jobs the reader took but stopped reporting on (laptop closed mid-job) go back to the queue, three tries at most."""
    from datetime import datetime, timedelta, timezone

    limit = (datetime.now(timezone.utc) - timedelta(seconds=settings.worker_stale_s)).replace(microsecond=0).isoformat()
    with db.session() as s:
        for job in s.scalars(select(AnalysisJob).where(AnalysisJob.status == "running")):
            last = job.heartbeat_at or job.started_at or job.created_at
            if last and last < limit:
                if (job.attempts or 0) >= 3:
                    job.status, job.stage, job.finished_at = "failed", "Failed", utcnow()
                    job.error = "The AI reader stopped three times while reading this file. Upload it again or read it in parts."
                else:
                    job.status, job.stage = "queued", "Waiting for the AI reader (it stopped before finishing)"
        s.commit()


@app.post("/api/worker/claim")
def worker_claim(name: str = Depends(worker_auth)):
    """The oldest queued job, now marked running for this reader (204 when there is nothing to do)."""
    _requeue_stale()
    with db.session() as s:
        for job_id in list(s.scalars(select(AnalysisJob.id).where(AnalysisJob.status == "queued").order_by(AnalysisJob.id).limit(5))):
            now = utcnow()
            taken = (s.query(AnalysisJob).filter(AnalysisJob.id == job_id, AnalysisJob.status == "queued")
                     .update({AnalysisJob.status: "running", AnalysisJob.stage: f"Being read by {name}", AnalysisJob.started_at: now,
                              AnalysisJob.heartbeat_at: now, AnalysisJob.attempts: func.coalesce(AnalysisJob.attempts, 0) + 1},
                             synchronize_session=False))
            s.commit()
            if taken:   # another reader may have taken it in between
                job = s.get(AnalysisJob, job_id)
                s.refresh(job)
                return {"job": pipeline.job_info(job), "activities": pipeline.project_activities(job.project_id)}
    return Response(status_code=204)


def _worker_job(job_id: int) -> AnalysisJob:
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job


@app.get("/api/worker/jobs/{job_id}/file")
def worker_file(job_id: int, _: str = Depends(worker_auth)):
    from app import storage

    job = _worker_job(job_id)
    try:
        data = storage.read(job.stored_path)
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(410, "The uploaded file is no longer stored") from exc
    return Response(data, media_type=job.content_type or "application/octet-stream")


class WorkerStage(BaseModel):
    stage: str = Field(max_length=500)
    method: Optional[str] = Field(default=None, max_length=40)


@app.post("/api/worker/jobs/{job_id}/stage")
def worker_stage(job_id: int, body: WorkerStage, _: str = Depends(worker_auth)):
    """Progress and heartbeat. The answer tells the reader whether the job is still its own (it may have been requeued)."""
    job = _worker_job(job_id)
    if job.status == "running":
        fields = {"stage": body.stage, "heartbeat_at": utcnow()}
        if body.method:
            fields["method"] = body.method
        pipeline._update(job_id, **fields)
    return {"status": job.status}


class WorkerResult(BaseModel):
    reading: dict


@app.post("/api/worker/jobs/{job_id}/result")
def worker_result(job_id: int, body: WorkerResult, _: str = Depends(worker_auth)):
    job = _worker_job(job_id)
    if job.status != "running":
        raise HTTPException(409, f"This job is {job.status}; the reading was not used")
    pipeline.finish(job_id, job.purpose or "report", body.reading)
    return {k: v for k, v in pipeline.job_to_dict(_worker_job(job_id)).items() if k != "result"}


class WorkerFailure(BaseModel):
    error: str = Field(max_length=4000)


@app.post("/api/worker/jobs/{job_id}/fail")
def worker_fail(job_id: int, body: WorkerFailure, _: str = Depends(worker_auth)):
    job = _worker_job(job_id)
    if job.status == "running":
        pipeline.fail_job(job_id, body.error)
        pipeline.announce(job_id)
    return {"status": _worker_job(job_id).status}


# ---------------------------------------------------------------------------
# The built frontend (one address for the whole app on a server: STATIC_DIR=frontend/dist)
# ---------------------------------------------------------------------------
def mount_frontend() -> None:
    """Serve the built frontend from the same address as the API (after every /api route, so those win)."""
    from fastapi.staticfiles import StaticFiles

    folder = settings.static_dir
    if folder and (folder / "index.html").exists() and not any(getattr(r, "name", "") == "frontend" for r in app.routes):
        app.mount("/", StaticFiles(directory=folder, html=True), name="frontend")
