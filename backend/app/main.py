"""InfraSight AI API.

Pipeline: upload -> document reading/OCR -> local LLM extraction (Ollama) -> semantic activity
matching -> human review -> progress, dependency analysis, delay/risk prediction, dashboard, export.
"""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from app import analysis, db, documents, exporting, pipeline, plan_pdf, planning, prediction, quantities, schedules, site_model
from app.auth import CurrentUser, authenticate, create_token, current_user, require
from app.config import settings
from app.db import Activity, AnalysisJob, Audit, BaselineVersion, PlanTask, Prediction, Report, User, utcnow
from app.matching import backend_name
from app.qwen_service import QwenBadOutput, QwenTimeout, QwenUnavailable, analyse_image
from app.qwen_service import status as qwen_status

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

VERSION = "0.5.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    yield


app = FastAPI(title="InfraSight AI", version=VERSION, lifespan=lifespan,
              description="Infrastructure progress monitoring: local LLM extraction, semantic matching, "
                          "dependency analysis and delay-risk prediction. AI output always requires human review.")
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   allow_headers=["Content-Type", "Authorization"])

viewer = Depends(require("viewer"))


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
    demo = os.getenv("DEMO_MODE", "true").lower() in {"1", "true", "yes"}
    return {"auth_enabled": settings.auth_enabled,
            "demo_accounts": [{"username": u, "role": r, "password": p} for u, _, r, p in db.DEMO_USERS] if demo else []}


@app.post("/api/auth/login")
def login(body: LoginInput):
    user = authenticate(body.username.strip(), body.password)
    if not user:
        raise HTTPException(401, "Wrong username or password")
    return {"token": create_token(user), "user": user.to_dict()}


@app.get("/api/auth/me")
def me(user: CurrentUser = Depends(current_user)):
    return user.to_dict()


@app.get("/api/ai/status", dependencies=[viewer])
async def ai_status():
    result = await qwen_status()
    result["matcher"] = settings.matcher_backend if settings.matcher_backend != "auto" else "auto (sentence-transformers → ollama → lexical)"
    result["ocr_enabled"] = settings.ocr_enabled
    return result


@app.post("/api/ai/analyse-image")
async def analyse_uploaded_image(file: UploadFile = File(...), instruction: str = Form(default=""),
                                 user: CurrentUser = Depends(require("engineer"))):
    """Synchronous single-image question to the vision model. Creates no reports
    (use POST /api/reports/upload for the full pipeline)."""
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
@app.get("/api/project", dependencies=[viewer])
def project():
    as_of, live = prediction.as_of_date(), planning.live()
    name = planning.project_name() or "Riverside Infrastructure"
    return {"id": "demo", "name": name, "mode": "live" if live else "demo", "as_of": as_of.isoformat(),
            "description": (f"Day-wise plan approved · progress as of {as_of:%d %B %Y}" if live
                            else f"Synthetic construction project · baseline as of {as_of:%d %B %Y}")}


def _activity_dict(a: Activity) -> dict:
    return {"id": a.id, "name": a.name, "planned": a.planned, "actual": a.actual, "variance": round(a.actual - a.planned, 2),
            "predecessor": a.predecessor, "predecessors": a.predecessors, "planned_start": a.planned_start,
            "planned_finish": a.planned_finish, "duration_days": a.duration_days, "wbs": a.wbs,
            "total_quantity": a.total_quantity, "unit": a.unit,
            "actual_quantity": round(a.actual / 100 * a.total_quantity, 3) if a.total_quantity else None}


def _activities() -> list[Activity]:
    """Activities with planned % taken from the approved baseline day plan (shown only, never saved)."""
    with db.session() as s:
        acts = list(s.scalars(select(Activity).order_by(Activity.id)))
    planned = planning.planned_percent(prediction.as_of_date())
    for a in acts:
        if a.id in planned:
            a.planned = planned[a.id]
    return acts


@app.get("/api/activities", dependencies=[viewer])
def activities():
    return [_activity_dict(a) for a in _activities()]


@app.get("/api/summary", dependencies=[viewer])
def summary():
    rows = activities()
    return {"activities": len(rows), "planned": round(sum(a["planned"] for a in rows) / len(rows), 1) if rows else 0,
            "actual": round(sum(a["actual"] for a in rows) / len(rows), 1) if rows else 0,
            "behind": sum(a["variance"] < 0 for a in rows),
            "method": "Unweighted mean of activity percentages; demo baseline, not earned value."}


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


@app.get("/api/reports", dependencies=[viewer])
def reports():
    with db.session() as s:
        return [_report_dict(r) for r in s.scalars(select(Report).order_by(Report.id.desc()))]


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
def create_report(body: ReportInput, user: CurrentUser = Depends(require("engineer"))):
    with db.session() as s:
        activity = s.get(Activity, body.activity_id)
        if not activity:
            raise HTTPException(404, "Activity not found")
        progress, quantity_done, notes = body.progress, None, []
        if body.quantity_done is not None:
            qp = quantities.progress_from_quantity(activity.total_quantity, activity.unit, activity.actual, done=body.quantity_done,
                                                   unit=activity.unit)
            if qp.progress is None:
                raise HTTPException(422, qp.reason)
            quantity_done, notes = qp.quantity_done, qp.notes
            if progress is None:
                progress = qp.progress
        report = Report(activity_id=body.activity_id, text=body.text, progress=progress, reporting_date=body.reporting_date.isoformat(),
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
def set_activity_quantity(activity_id: str, body: QuantityInput, user: CurrentUser = Depends(require("manager"))):
    """Set (or clear) an activity's planned total quantity, e.g. from a site-plan take-off."""
    unit = quantities.normalize_unit(body.unit)
    if body.total_quantity is not None and not unit:
        raise HTTPException(422, "A unit is required with a quantity")
    with db.session() as s:
        activity = s.get(Activity, activity_id)
        if not activity:
            raise HTTPException(404, "Activity not found")
        before = f"{quantities.fmt(activity.total_quantity)} {activity.unit or ''}".strip()
        activity.total_quantity = body.total_quantity
        activity.unit = unit if body.total_quantity is not None else None
        after = f"{quantities.fmt(activity.total_quantity)} {activity.unit or ''}".strip()
        details = f"{user.display_name} ({user.role}); activity {activity_id}; total quantity {before} → {after}"
        if body.source:
            details += f"; source {body.source}"
        s.add(Audit(report_id=0, action="set_quantity", details=details, actor=user.username, created_at=utcnow()))
        s.execute(Prediction.__table__.delete())
        s.commit()
        return _activity_dict(activity)


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    activity_id: Optional[str] = Field(default=None, description="Reviewer correction of the matched activity")
    progress: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False, description="Reviewer correction")
    note: Optional[str] = Field(default=None, max_length=1000)


def _model_risk() -> dict[str, dict]:
    try:
        return {p["activity_id"]: p for p in compute_predictions()["predictions"]}
    except Exception:  # risk is optional context for a plan, never a reason to fail
        return {}


def _after_plan_review(user: CurrentUser) -> Optional[dict]:
    """Confirmed day reports may leave progress off the plan: then a draft re-plan is prepared for the manager."""
    try:
        return planning.after_review(user.username, _model_risk())
    except planning.PlanError as exc:
        return {"deviations": [], "plan": None, "message": f"Re-plan not possible: {exc}"}


@app.post("/api/reports/{report_id}/review")
def review(report_id: int, body: Decision, user: CurrentUser = Depends(require("manager"))):
    with db.session() as s:
        report = s.get(Report, report_id)
        if not report:
            raise HTTPException(404, "Report not found")
        if report.status != "pending":
            raise HTTPException(409, "Report already reviewed")
        corrections = _apply_decision(s, report, body, user)
        linked = report.plan_verdict is not None   # a day-report item (planned or unplanned work)
        status = report.status
        s.commit()
    return {"status": status, "corrections": corrections, "replan": _after_plan_review(user) if linked else None}


class BatchDecision(BaseModel):
    job_id: Optional[int] = None
    report_ids: Optional[list[int]] = Field(default=None, max_length=500)
    only_matching: bool = Field(default=True, description="Only reports whose plan check is 'met' or 'ahead' and need no review")


@app.post("/api/reports/approve-batch")
def approve_batch(body: BatchDecision, user: CurrentUser = Depends(require("manager"))):
    """Approve many pending reports at once (e.g. every day-report item that matches the plan)."""
    approved, skipped = [], []
    with db.session() as s:
        query = select(Report).where(Report.status == "pending")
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
                _apply_decision(s, report, Decision(action="approve", note="approved in a batch"), user)
                approved.append(report.id)
            except HTTPException as exc:
                skipped.append({"report_id": report.id, "reason": exc.detail})
        s.commit()
    linked = bool(approved) and planning.live()
    return {"approved": approved, "skipped": skipped, "replan": _after_plan_review(user) if linked else None,
            "message": f"Approved {len(approved)} report(s)" + (f"; {len(skipped)} need individual review." if skipped else ".")}


def _apply_decision(s, report: Report, body: Decision, user: CurrentUser) -> list[str]:
    """Apply an approve/reject decision inside an open session (the caller commits)."""
    corrections = []
    if body.activity_id and body.activity_id != report.activity_id:
        if not s.get(Activity, body.activity_id):
            raise HTTPException(404, "Activity not found")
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
        s.execute(Prediction.__table__.delete())  # predictions are stale once progress changes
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
    s.add(Audit(report_id=report.id, action=body.action, details="; ".join(details), actor=user.username, created_at=utcnow()))
    return corrections


@app.get("/api/audit", dependencies=[viewer])
def audit():
    with db.session() as s:
        return [{"id": a.id, "report_id": a.report_id, "action": a.action, "details": a.details, "actor": a.actor,
                 "created_at": a.created_at} for a in s.scalars(select(Audit).order_by(Audit.id.desc()))]


# ---------------------------------------------------------------------------
# Report upload -> background AI analysis job
# ---------------------------------------------------------------------------
@app.post("/api/reports/upload", status_code=202)
async def upload_report(background: BackgroundTasks, file: UploadFile = File(...), instruction: str = Form(default=""),
                        mode: Literal["auto", "text", "vision"] = Form(default="auto"), force: bool = Form(default=False),
                        user: CurrentUser = Depends(require("engineer"))):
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
        existing = pipeline.find_existing_job(sha256, instruction, mode)
        if existing:
            return {**pipeline.job_to_dict(existing), "duplicate": True,
                    "message": f"This file was already analysed (job {existing.id}). Send force=true to analyse it again."}
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0]
    job = pipeline.create_job(data, file.filename or "upload", content_type, instruction, mode, user.username)
    background.add_task(pipeline.run_job, job.id)
    return {**pipeline.job_to_dict(job), "duplicate": False}


@app.get("/api/jobs", dependencies=[viewer])
def jobs(limit: int = Query(default=20, ge=1, le=100),
         purpose: Optional[Literal["report", "plan", "dpr", "status", "daily"]] = None):
    with db.session() as s:
        query = select(AnalysisJob).order_by(AnalysisJob.id.desc()).limit(limit)
        if purpose in ("plan", "dpr", "status", "daily"):
            query = query.where(AnalysisJob.purpose == purpose)
        elif purpose == "report":
            query = query.where((AnalysisJob.purpose == "report") | AnalysisJob.purpose.is_(None))
        return [{k: v for k, v in pipeline.job_to_dict(j).items() if k != "result"} for j in s.scalars(query)]


# ---------------------------------------------------------------------------
# Site plans: quantity take-off + draft schedule
# ---------------------------------------------------------------------------
@app.post("/api/plans/upload", status_code=202)
async def upload_plan(background: BackgroundTasks, file: UploadFile = File(...), instruction: str = Form(default=""),
                      mode: Literal["vision", "text"] = Form(default="vision"), force: bool = Form(default=False),
                      user: CurrentUser = Depends(require("manager"))):
    """Read the printed dimensions of a site plan / drawing (image or PDF) in the background (project setup: managers)."""
    data = await file.read(25_000_001)
    if len(data) > 25_000_000:
        raise HTTPException(413, "Files must be at most 25 MB")
    if documents.detect_kind(file.filename, file.content_type, data) not in {"image", "pdf"}:
        raise HTTPException(415, "Upload the site plan as an image (PNG, JPEG, TIFF, BMP, WebP) or PDF. "
                                 "Export AutoCAD .dwg/.dxf drawings to PDF or PNG first.")
    instruction = instruction.strip()[:2000]
    if not force:
        existing = pipeline.find_existing_job(hashlib.sha256(data).hexdigest(), instruction, mode, purpose="plan")
        if existing:
            return {**pipeline.job_to_dict(existing), "duplicate": True,
                    "message": f"This drawing was already read (analysis {existing.id}). Send force=true to read it again."}
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0]
    job = pipeline.create_job(data, file.filename or "plan", content_type, instruction, mode, user.username, purpose="plan")
    background.add_task(pipeline.run_plan_job, job.id)
    return {**pipeline.job_to_dict(job), "duplicate": False}


def _plan_result(job_id: int) -> dict:
    with db.session() as s:
        found = s.get(AnalysisJob, job_id)
        if not found or found.purpose != "plan":
            raise HTTPException(404, "Site-plan analysis not found")
        if found.status != "done":
            raise HTTPException(409, f"The analysis is {found.status}")
        return json.loads(found.result_json)


@app.get("/api/plans/{job_id}/draft-schedule.csv", dependencies=[viewer])
def plan_draft_schedule(job_id: int):
    rows = _plan_result(job_id)["draft_schedule"]
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="draft-schedule-plan-{job_id}.csv"'})


@app.get("/api/plans/{job_id}/takeoff.csv", dependencies=[viewer])
def plan_takeoff(job_id: int):
    totals = [{k: v for k, v in t.items() if k not in ("labels", "candidates", "suggestion")} |
              {"labels": " | ".join(t["labels"]), "suggested_activity": (t.get("suggestion") or {}).get("activity_id")}
              for t in _plan_result(job_id)["takeoff"]["totals"]]
    return Response(exporting.to_csv(totals), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="takeoff-plan-{job_id}.csv"'})


@app.get("/api/jobs/{job_id}", dependencies=[viewer])
def job(job_id: int):
    with db.session() as s:
        found = s.get(AnalysisJob, job_id)
        if not found:
            raise HTTPException(404, "Job not found")
        return pipeline.job_to_dict(found)


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------
@app.post("/api/schedules/validate", dependencies=[viewer])
async def validate_schedule(file: UploadFile = File(...), keep_missing: bool = Form(default=False)):
    """Validate a CSV/XLSX schedule without changing project data. keep_missing=true validates a merge."""
    data = await file.read(5_000_001)
    if len(data) > 5_000_000:
        raise HTTPException(413, "Schedule files must be at most 5 MB")
    try:
        cleaned = schedules.validate_rows(schedules.read_rows(file.filename, data),
                                          schedules.existing_links() if keep_missing else None)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"valid": True, "activities": len(cleaned),
            "with_dates": sum(1 for r in cleaned if r["planned_start"]),
            "with_quantities": sum(1 for r in cleaned if r["total_quantity"] is not None),
            "links": sum(len(r["predecessors"]) for r in cleaned),
            "message": "Schedule is valid. Use Import to " + ("add it to the project." if keep_missing else "make it the project baseline.")}


@app.post("/api/schedules/import")
async def import_schedule(file: UploadFile = File(...), keep_missing: bool = Form(default=False),
                          user: CurrentUser = Depends(require("manager"))):
    """keep_missing=false replaces the baseline (unreferenced activities not in the file are removed);
    keep_missing=true merges the file into the current schedule."""
    data = await file.read(5_000_001)
    if len(data) > 5_000_000:
        raise HTTPException(413, "Schedule files must be at most 5 MB")
    try:
        cleaned = schedules.validate_rows(schedules.read_rows(file.filename, data),
                                          schedules.existing_links() if keep_missing else None)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return schedules.import_schedule(cleaned, file.filename or "schedule", user.username, keep_missing=keep_missing)


@app.get("/api/schedules/versions", dependencies=[viewer])
def schedule_versions():
    with db.session() as s:
        return [{"id": v.id, "filename": v.filename, "activities": v.activities, "added": v.added, "updated": v.updated,
                 "removed": v.removed, "imported_by": v.imported_by, "imported_at": v.imported_at}
                for v in s.scalars(select(BaselineVersion).order_by(BaselineVersion.id.desc()))]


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
@app.get("/api/analysis/dependencies", dependencies=[viewer])
def dependencies():
    return analysis.dependency_analysis(_activities())


@app.get("/api/analysis/impact/{activity_id}", dependencies=[viewer])
def impact(activity_id: str, delay_days: float = Query(default=5, ge=0, le=365)):
    try:
        return analysis.downstream_impact(_activities(), activity_id, delay_days)
    except KeyError:
        raise HTTPException(404, "Activity not found")
    except ValueError as exc:
        raise HTTPException(422, str(exc))


def _issues_by_activity() -> dict[str, list[str]]:
    issues: dict[str, list[str]] = {}
    with db.session() as s:
        for r in s.scalars(select(Report).where(Report.status != "rejected")):
            text = r.issue or (r.text if any(w in r.text.lower() for w in ("delay", "issue", "interrupt", "waiting", "shortage")) else "")
            if text:
                issues.setdefault(r.activity_id, []).append(text)
    return issues


def compute_predictions() -> dict:
    acts = _activities()
    dep = analysis.dependency_analysis(acts)
    if not dep["valid"]:
        raise HTTPException(422, dep["message"])
    result = prediction.predict(dep["nodes"], {a.id: a for a in acts}, _issues_by_activity())
    now = utcnow()
    with db.session() as s:
        s.execute(Prediction.__table__.delete())
        for p in result["predictions"]:
            s.add(Prediction(activity_id=p["activity_id"], delay_probability=p["delay_probability"],
                             expected_delay_days=p["expected_delay_days"], downstream_count=p["downstream_count"],
                             risk_score=p["risk_score"], risk_level=p["risk_level"], factors_json=json.dumps(p["factors"]),
                             model_version=result["model"]["version"], computed_at=now))
        s.commit()
    result["computed_at"] = now
    return result


@app.get("/api/predictions", dependencies=[viewer])
def predictions():
    return compute_predictions()


@app.get("/api/site-model", dependencies=[viewer])
def get_site_model(plan_job: Optional[int] = Query(default=None, description="Site-plan analysis to use (default: latest)")):
    """3D site model: plan elements with linked activities, approved progress and delay risk."""
    acts = _activities()
    try:
        risk = {p["activity_id"]: p for p in compute_predictions()["predictions"]}
    except HTTPException:
        risk = {}
    with db.session() as s:
        query = select(AnalysisJob).where(AnalysisJob.purpose == "plan", AnalysisJob.status == "done")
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
def export_report(user: CurrentUser = Depends(require("viewer"))):
    content = exporting.project_workbook(project(), summary(), activities(), dependencies(), compute_predictions(),
                                         reports(), audit(), user.display_name)
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="infrasight-report-{date.today()}.xlsx"'})


@app.get("/api/export/{dataset}.csv", dependencies=[viewer])
def export_csv(dataset: Literal["activities", "reports", "predictions", "audit", "jobs"]):
    rows = {"activities": activities, "reports": reports, "audit": audit, "jobs": lambda: jobs(100),
            "predictions": lambda: compute_predictions()["predictions"]}[dataset]()
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{dataset}.csv"'})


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
                     user: CurrentUser = Depends(require("manager"))):
    """kind=project: a Detailed Project Report -> draft day-wise plan with risk analysis (GET /api/workplans).
    kind=progress: a site daily progress report -> pending progress reports, checked against that day's plan."""
    instruction = instruction.strip()[:2000]
    if kind == "project":
        data, filename, content_type = await _read_submission(file, text, "detailed-project-report.txt")
        options = {"start_date": start_date.isoformat() if start_date else None, "days_per_week": days_per_week}
        if force:
            options["force_read"] = True   # also skips the "does not look like a DPR" check
        if not force:
            existing = pipeline.find_existing_job(hashlib.sha256(data).hexdigest(), instruction, mode, purpose="dpr")
            if existing and existing.options_json == json.dumps(options):
                return {**pipeline.job_to_dict(existing), "duplicate": True,
                        "message": f"This DPR was already read with the same settings (analysis {existing.id}). "
                                   "Send force=true to read it again."}
        job = pipeline.create_job(data, filename, content_type, instruction, mode, user.username, purpose="dpr", options=options)
        background.add_task(pipeline.run_dpr_job, job.id)
    else:
        day = report_date or planning.today()
        data, filename, content_type = await _read_submission(file, text, f"site-progress-{day}.txt")
        job = pipeline.create_job(data, filename, content_type, instruction, mode, user.username, purpose="status",
                                  work_date=day.isoformat())
        background.add_task(pipeline.run_job, job.id)
    return {**pipeline.job_to_dict(job), "duplicate": False}


def _plan_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except planning.PlanError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/workplans", dependencies=[viewer])
def workplans():
    return planning.list_plans()


@app.get("/api/workplans/{plan_id}", dependencies=[viewer])
def workplan(plan_id: int):
    return _plan_call(planning.get_plan, plan_id)


class PlanEdit(BaseModel):
    items: list[dict] = Field(min_length=1, max_length=500)
    start_date: Optional[date] = None
    days_per_week: Optional[int] = Field(default=None, ge=5, le=7)


@app.put("/api/workplans/{plan_id}")
def edit_workplan(plan_id: int, body: PlanEdit, user: CurrentUser = Depends(require("manager"))):
    """Edit a draft: names, quantities, durations, links, engineers, start date, working days. Tasks and risk are rebuilt."""
    return _plan_call(planning.update_draft, plan_id, body.items, body.start_date.isoformat() if body.start_date else None,
                      body.days_per_week, user.username)


class PlanApproval(BaseModel):
    replace_schedule: bool = Field(default=True, description="Baseline plans: replace the schedule (false = add to it)")
    default_assignee: Optional[str] = Field(default=None, description="Engineer for tasks nobody is assigned to")


@app.post("/api/workplans/{plan_id}/approve")
def approve_workplan(plan_id: int, body: PlanApproval, user: CurrentUser = Depends(require("manager"))):
    return _plan_call(planning.approve, plan_id, user.username, body.replace_schedule, body.default_assignee)


@app.post("/api/workplans/{plan_id}/discard")
def discard_workplan(plan_id: int, user: CurrentUser = Depends(require("manager"))):
    _plan_call(planning.discard, plan_id, user.username)
    return {"status": "discarded"}


class PlanAssignment(BaseModel):
    assignee: Optional[str] = Field(default=None, max_length=80)
    activity_id: Optional[str] = Field(default=None, max_length=50, description="null = every activity")


@app.post("/api/workplans/{plan_id}/assign")
def assign_workplan(plan_id: int, body: PlanAssignment, user: CurrentUser = Depends(require("manager"))):
    return _plan_call(planning.assign, plan_id, body.assignee, body.activity_id, user.username)


class ReplanInput(BaseModel):
    from_date: Optional[date] = None


@app.post("/api/workplans/replan")
def replan_workplan(body: ReplanInput, user: CurrentUser = Depends(require("manager"))):
    """Draft a plan for the remaining work from approved progress (replaces an older draft re-plan)."""
    plan = _plan_call(planning.replan, user.username, body.from_date, f"Re-plan requested by {user.display_name}", _model_risk())
    if not plan:
        raise HTTPException(409, "Every activity is complete; there is nothing left to plan.")
    return plan


@app.get("/api/workplans/{plan_id}/tasks.csv", dependencies=[viewer])
def workplan_csv(plan_id: int):
    plan = _plan_call(planning.get_plan, plan_id)
    rows = [{k: t[k] for k in ("work_date", "activity_id", "activity_name", "target", "unit", "cumulative_target",
                               "cumulative_percent", "day_number", "days_total", "assignee", "status", "carried_over")}
            for t in plan["tasks"]]
    return Response(exporting.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="day-plan-{plan_id}.csv"'})


@app.get("/api/day")
def day_plan(day: Optional[date] = Query(default=None, alias="date"), assignee: Optional[str] = None,
             user: CurrentUser = Depends(require("viewer"))):
    """One day's tasks. Engineers always see their own; managers and viewers can filter by engineer."""
    who = user.username if user.role == "engineer" else assignee
    return planning.day_view(day or planning.today(), who)


def _pdf_response(build, filename: str, *args) -> Response:
    try:
        html = build(*args)
        content = plan_pdf.html_to_pdf(html)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except plan_pdf.PdfUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


PdfLanguage = Literal["en", "hi", "te"]


@app.get("/api/day/sheet.pdf")
def day_sheet_pdf(day: Optional[date] = Query(default=None, alias="date"), assignee: Optional[str] = None,
                  lang: PdfLanguage = "en", user: CurrentUser = Depends(require("viewer"))):
    """Printable day sheet with hand-fill columns. Engineers get their own; managers can print every engineer's
    sheet for the day (one page each) by leaving `assignee` empty."""
    who = user.username if user.role == "engineer" else assignee
    day = day or planning.today()
    return _pdf_response(plan_pdf.day_sheets_html, f"day-sheet-{day}{'-' + who if who else ''}.pdf", day, who, lang)


@app.get("/api/day/lookahead.pdf")
def lookahead_pdf(start: Optional[date] = Query(default=None, alias="from"), days: int = Query(default=7, ge=1, le=31),
                  assignee: Optional[str] = None, lang: PdfLanguage = "en", user: CurrentUser = Depends(require("viewer"))):
    who = user.username if user.role == "engineer" else assignee
    start = start or planning.today()
    return _pdf_response(plan_pdf.lookahead_html, f"look-ahead-{start}-{days}d{'-' + who if who else ''}.pdf",
                         start, days, who, lang)


@app.get("/api/workplans/{plan_id}/report.pdf", dependencies=[viewer])
def workplan_pdf(plan_id: int, lang: PdfLanguage = "en"):
    return _pdf_response(plan_pdf.plan_report_html, f"day-plan-{plan_id}.pdf", plan_id, lang)


@app.post("/api/daily-reports", status_code=202)
async def submit_daily_report(background: BackgroundTasks, file: Optional[UploadFile] = File(default=None),
                              text: str = Form(default=""), work_date: Optional[date] = Form(default=None),
                              mode: Literal["auto", "text", "vision"] = Form(default="auto"),
                              user: CurrentUser = Depends(require("engineer"))):
    """An engineer's report for one plan day (typed or uploaded). The model reads it without seeing the targets,
    then the code checks each item against that day's plan."""
    day = work_date or planning.today()
    if day > planning.today():
        raise HTTPException(422, "A day report cannot be for a future date")
    data, filename, content_type = await _read_submission(file, text, f"day-report-{day}-{user.username}.txt")
    job = pipeline.create_job(data, filename, content_type, "", mode, user.username, purpose="daily", work_date=day.isoformat())
    background.add_task(pipeline.run_job, job.id)
    return {**pipeline.job_to_dict(job), "duplicate": False}


@app.get("/api/daily-reports")
def daily_reports(limit: int = Query(default=30, ge=1, le=200), user: CurrentUser = Depends(require("engineer"))):
    """Day reports with their plan check. Engineers see their own; managers see everyone's."""
    with db.session() as s:
        query = select(AnalysisJob).where(AnalysisJob.purpose == "daily").order_by(AnalysisJob.id.desc()).limit(limit)
        if user.role == "engineer":
            query = query.where(AnalysisJob.created_by == user.username)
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


class UserUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    role: Optional[Literal["viewer", "engineer", "manager", "admin"]] = None
    password: Optional[str] = Field(default=None, min_length=6, max_length=200)


def _user_dict(u: User) -> dict:
    return {"username": u.username, "display_name": u.display_name, "role": u.role}


@app.get("/api/users", dependencies=[Depends(require("manager"))])
def users():
    with db.session() as s:
        return [_user_dict(u) for u in s.scalars(select(User).order_by(User.role, User.username))]


@app.post("/api/users", status_code=201)
def create_user(body: UserInput, user: CurrentUser = Depends(require("admin"))):
    with db.session() as s:
        if s.scalar(select(User.id).where(User.username == body.username)):
            raise HTTPException(409, "That username is taken")
        created = User(username=body.username, display_name=body.display_name.strip(), role=body.role,
                       password_hash=db.hash_password(body.password))
        s.add(created)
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
        s.delete(target)
        s.add(Audit(report_id=0, action="user_delete", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name} deleted {username}; {freed} upcoming task(s) unassigned"))
        s.commit()
    return {"deleted": username, "unassigned_tasks": freed}
