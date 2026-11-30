"""Background analysis jobs: upload -> read/OCR -> LLM extraction -> matching -> pending reports."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from types import SimpleNamespace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from app import db, planning, quantities, qwen_service, site_model, storage
from app.config import settings
from app.db import Activity, AnalysisJob, Project, ProjectMember, Report, User, WorkPlan, utcnow
from app.documents import (Document, UnsupportedDocument, chunk_text_pages, find_day_sheet, load_document, load_plan_pages,
                           looks_like_day_sheet)
from app.matching import ActivityMatcher, MatchResult

log = logging.getLogger("infrasight.pipeline")

# Ollama runs one request at a time on this hardware (OLLAMA_NUM_PARALLEL=1),
# so jobs are processed strictly one after another (one lock per event loop).
_job_locks: dict[int, asyncio.Lock] = {}


def _job_lock() -> asyncio.Lock:
    return _job_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())


def store_upload(data: bytes, filename: str, content_type: str | None = None) -> tuple[str, str]:
    """(sha256, storage key)"""
    sha256 = hashlib.sha256(data).hexdigest()
    return sha256, storage.save(data, f"{sha256}{Path(filename or '').suffix.lower()[:10]}", content_type, folder=sha256[:2])


def job_to_dict(job: AnalysisJob) -> dict[str, Any]:
    return {
        "id": job.id, "project_id": job.project_id, "filename": job.filename, "status": job.status, "stage": job.stage, "method": job.method,
        "model": job.model, "mode": job.mode, "instruction": job.instruction, "error": job.error,
        "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
        "duration_s": job.duration_s, "created_by": job.created_by, "sha256": job.sha256,
        "purpose": job.purpose or "report", "work_date": job.work_date,
        "result": json.loads(job.result_json) if job.result_json else None,
    }


def find_existing_job(sha256: str, instruction: str, mode: str, purpose: str = "report",
                      project_id: int | None = None) -> AnalysisJob | None:
    with db.session() as s:
        purpose_filter = AnalysisJob.purpose == purpose if purpose != "report" else \
            (AnalysisJob.purpose == "report") | AnalysisJob.purpose.is_(None)
        return s.scalar(
            select(AnalysisJob)
            .where(AnalysisJob.project_id == project_id, AnalysisJob.sha256 == sha256,
                   AnalysisJob.status.in_(["queued", "running", "done"]),
                   AnalysisJob.instruction == instruction, AnalysisJob.mode == mode, purpose_filter)
            .order_by(AnalysisJob.id.desc()).limit(1))


def create_job(data: bytes, filename: str, content_type: str | None, instruction: str, mode: str, user: str | None,
               purpose: str = "report", work_date: str | None = None, options: dict[str, Any] | None = None,
               project_id: int | None = None) -> AnalysisJob:
    sha256, key = store_upload(data, filename, content_type)
    waiting = "Waiting for the AI reader" if settings.ai_worker == "remote" else "Waiting for the model"
    with db.session() as s:
        job = AnalysisJob(project_id=project_id, filename=filename or "upload", content_type=content_type, sha256=sha256, stored_path=key,
                          instruction=instruction, mode=mode, status="queued", stage=waiting,
                          created_by=user, created_at=utcnow(), purpose=purpose, work_date=work_date,
                          options_json=json.dumps(options) if options else None)
        s.add(job)
        s.commit()
        return job


def _update(job_id: int, **fields: Any) -> None:
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
        for key, value in fields.items():
            setattr(job, key, value)
        s.commit()


_OCR_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def _canonical(text: str) -> str:
    return re.sub(r"[\s\-_./]", "", text.upper()).translate(_OCR_LOOKALIKES)


def ground_activity_ids(entries: list[dict[str, Any]], source_text: str) -> None:
    """Small models sometimes number entries themselves (A101, A102, ...). Keep an ID only
    if it is really printed in the source text (tolerating OCR's O/0 and l/1 confusions)."""
    canonical_source = _canonical(source_text)
    for entry in entries:
        code = entry.get("activity_id")
        if code and _canonical(code) not in canonical_source:
            entry["activity_id"] = None
            entry.setdefault("warnings", []).append(f"The model returned ID {code}, which is not in the document; ignored.")


def ground_dates(result: dict[str, Any], source_text: str) -> None:
    """Small models copy the example date from the prompt when a report has none. Keep a date only if
    it is printed in the source text; otherwise the plan day (day reports) or the upload date is used."""
    printed = qwen_service.dates_in_text(source_text)
    invented = {d for d in [result.get("report_date")] + [e.get("reporting_date") for e in result.get("entries", [])]
                if d and d not in printed}
    if not invented:
        return
    if result.get("report_date") in invented:
        result["report_date"] = None
    for entry in result.get("entries", []):
        if entry.get("reporting_date") in invented:
            entry.setdefault("warnings", []).append(f"The model returned the date {entry['reporting_date']}, "
                                                    "which is not in the document; ignored.")
            entry["reporting_date"] = None
    result.setdefault("warnings", []).append(f"Date(s) not printed in the document were ignored: {', '.join(sorted(invented))}.")


_DONE_WORDS = re.compile(r"\b(completed?|completion achieved|finished)\b", re.I)
_ZERO_WORDS = re.compile(r"not (yet )?(started|commenced|begun)|yet to (start|commence)|no progress|\bnil\b", re.I)


def ground_progress(entries: list[dict[str, Any]], source_text: str) -> None:
    """Keep a percentage only if it is written in the document (60%, 60 percent) or, for 100 / 0, if the
    activity's own lines say completed / not started. Observed: "1,050 sqm cleared today" read as 100 %.
    Without a percentage, progress is calculated from the reported quantity (or the item is skipped)."""
    text = source_text.lower()
    lines = [re.sub(r"\s+", " ", line.lower()) for line in source_text.splitlines()]
    for entry in entries:
        value = entry.get("progress")
        if value is None:
            continue
        number = f"{float(value):g}"
        if re.search(rf"(?<![\d.]){re.escape(number)}(\.0+)?\s*(%|percent|per\s*cent)", text):
            continue
        key = re.sub(r"\s+", " ", (entry.get("activity_text") or "").lower())[:20]
        near = " ".join(" ".join(lines[i:i + 2]) for i, line in enumerate(lines) if key and key in line) or text
        if (float(value) == 100 and _DONE_WORDS.search(near)) or (float(value) == 0 and _ZERO_WORDS.search(near)):
            continue
        entry.setdefault("warnings", []).append(f"The model gave {number}%, but no such percentage is written in the "
                                                "document; ignored.")
        entry["progress"] = None
        entry["needs_review"] = True


def _locate_page(entry: dict[str, Any], doc: Document) -> int | None:
    if entry.get("page"):
        return entry["page"]
    needle = (entry.get("evidence") or entry.get("activity_text") or "").strip().lower()[:60]
    if not needle:
        return None
    for page in doc.pages:
        if needle in page.text.lower():
            return page.number
    return None


def _prematched(found: Any, by_id: dict[str, Any]) -> MatchResult | None:
    """A match made by the AI reader, if it is well formed and points at an activity of this project."""
    if not isinstance(found, dict) or "status" not in found:
        return None
    if found.get("activity_id") is not None and found["activity_id"] not in by_id:
        return None
    try:
        return MatchResult(activity_id=found.get("activity_id"), activity_name=found.get("activity_name"),
                           score=float(found.get("score") or 0), method=str(found.get("method") or "reader"),
                           status=str(found["status"]), candidates=list(found.get("candidates") or []),
                           notes=list(found.get("notes") or []))
    except (TypeError, ValueError):
        return None


def persist_reports(job: AnalysisJob, extraction: dict[str, Any], method: str) -> tuple[list[dict], list[dict]]:
    """Match entries to activities and create pending reports. Returns (created, skipped)."""
    created: list[dict] = []
    skipped: list[dict] = []
    model = extraction.get("meta", {}).get("model")
    with db.session() as s:
        activities = list(s.scalars(select(Activity).where(Activity.project_id == job.project_id).order_by(Activity.id)))
        by_id = {a.id: a for a in activities}   # reports only ever match the job's own project
        matcher = None
        for entry in extraction.get("entries", []):
            match = _prematched(entry.get("match"), by_id)   # the AI reader (laptop) matched with its own model
            if match is None:
                matcher = matcher or ActivityMatcher([(a.id, a.name) for a in activities])
                match = matcher.match(entry)
            entry["match"] = match.to_dict()
            summary = {"activity_text": entry.get("activity_text"), "activity_id": match.activity_id,
                       "progress": entry.get("progress"), "match_status": match.status, "score": match.score}
            progress = entry.get("progress")
            has_quantity = entry.get("quantity_done") is not None or entry.get("quantity_today") is not None
            if progress is None and not has_quantity:
                skipped.append({**summary, "reason": "No progress value in the report"})
                continue
            if match.status == "unmatched" or not match.activity_id:
                skipped.append({**summary, "reason": "No schedule activity is similar enough"})
                continue
            warnings = list(entry.get("warnings", [])) + match.notes
            needs_review = bool(entry.get("needs_review"))
            quantity_done = quantity_unit = None
            if (has_quantity and progress is None and entry.get("quantity_today") is not None
                    and str(entry.get("quantity_unit") or "").strip().lower() in ("%", "percent", "per cent")):
                activity = by_id[match.activity_id]   # e.g. "10%" written under "Done today" for a task planned in %
                progress = min(100.0, round(activity.actual + float(entry["quantity_today"]), 2))
                warnings.append(f"Today's {quantities.fmt(entry['quantity_today'])}% was added to the approved {activity.actual}%.")
                summary["progress"] = progress
                has_quantity = False
            if has_quantity:
                activity = by_id[match.activity_id]
                others_pending = s.scalar(select(Report.id).where(Report.activity_id == activity.id,
                                                                  Report.status == "pending").limit(1)) is not None
                qp = quantities.progress_from_quantity(
                    activity.total_quantity, activity.unit, activity.actual, done=entry.get("quantity_done"),
                    today=entry.get("quantity_today"), unit=entry.get("quantity_unit"), report_total=entry.get("quantity_total"),
                    others_pending=others_pending)
                if qp.progress is None:
                    if progress is None:
                        skipped.append({**summary, "reason": qp.reason})
                        continue
                    warnings.append(f"Quantity not used: {qp.reason}")
                elif progress is None:
                    progress = qp.progress
                    quantity_done, quantity_unit = qp.quantity_done, qp.unit
                    summary["today_quantity"] = qp.today   # the day's own work, used by the plan check
                    warnings.extend(qp.notes)
                    needs_review = needs_review or qp.needs_review
                    summary["progress"] = progress
                    summary["quantity"] = f"{quantities.fmt(qp.quantity_done)} {qp.unit}"
                else:
                    quantity_done, quantity_unit = qp.quantity_done, qp.unit
                    summary["today_quantity"] = qp.today
                    if abs(qp.progress - float(progress)) > 5:
                        warnings.append(f"The report states {progress}% but its quantity gives {qp.progress}%. Check which is right.")
                        needs_review = True
            reporting_date = entry.get("reporting_date")
            if not reporting_date and job.work_date:
                reporting_date = job.work_date
                warnings.append("No date in the report; the plan day chosen at upload was used.")
            elif not reporting_date:
                reporting_date = date.today().isoformat()
                needs_review = True
                warnings.append("No date in the report; the upload date was used.")
            duplicate = s.scalar(select(Report).where(
                Report.activity_id == match.activity_id, Report.reporting_date == reporting_date,
                Report.progress == float(progress), Report.status != "rejected").limit(1))
            if duplicate:
                skipped.append({**summary, "reason": f"Duplicate of report {duplicate.id}"})
                continue
            activity = by_id[match.activity_id]
            if match.status in {"id_match", "suggested"} and float(progress) < activity.actual:
                skipped.append({**summary, "reason": f"{progress}% is lower than the approved {activity.actual}% "
                                                     "(cumulative progress cannot decrease)"})
                continue
            text = entry.get("evidence") or f"{entry.get('activity_text')}: {progress}%"
            if entry.get("issue") and entry["issue"].lower() not in text.lower():
                text = f"{text} — Issue: {entry['issue']}"
            report = Report(
                project_id=job.project_id, activity_id=match.activity_id, text=text[:5000], progress=float(progress), reporting_date=reporting_date,
                status="pending", source=f"AI ({method}) · {job.filename}", issue=entry.get("issue"),
                extracted_activity=entry.get("activity_text"), match_score=match.score, match_method=match.method,
                match_status=match.status, candidates_json=json.dumps(match.candidates), model=model, job_id=job.id,
                file_sha256=job.sha256, evidence_page=entry.get("page"), needs_review=needs_review,
                warnings_json=json.dumps(warnings), created_at=utcnow(), quantity_done=quantity_done, quantity_unit=quantity_unit)
            s.add(report)
            s.flush()
            created.append({**summary, "report_id": report.id, "activity_name": activity.name,
                            "reporting_date": reporting_date, "needs_review": needs_review})
        s.commit()
    return created, skipped


async def extract_document(filename: str, content_type: str | None, data: bytes, mode: str = "auto",
                           instruction: str = "", on_stage: Callable[[str, str], None] | None = None
                           ) -> tuple[Document, dict[str, Any], list[str]]:
    """Read a document and run LLM extraction on every text chunk / vision page.
    Shared by background jobs and ml/eval_extraction.py so both measure the same path."""
    doc = await asyncio.to_thread(load_document, filename, content_type, data, mode)
    chunks = chunk_text_pages(doc.pages)
    vision_pages = [p for p in doc.pages if p.method == "vision"]
    warnings = list(doc.warnings)
    if len(chunks) + len(vision_pages) > settings.max_chunks:
        warnings.append(f"Only the first {settings.max_chunks} sections were analysed.")
        chunks = chunks[:settings.max_chunks]
        vision_pages = vision_pages[:max(0, settings.max_chunks - len(chunks))]
    if not chunks and not vision_pages:
        raise UnsupportedDocument("No readable text was found in this file.")
    method = "+".join(doc.methods)
    stage = on_stage or (lambda _stage, _method: None)
    models, results = [], []
    total = len(chunks) + len(vision_pages)
    for index, (chunk, pages) in enumerate(chunks, start=1):
        stage(f"Extracting with {settings.text_model} ({index}/{total})", method)
        result = await qwen_service.extract_from_text(chunk, instruction)
        ground_activity_ids(result["entries"], chunk)
        ground_dates(result, chunk)
        ground_progress(result["entries"], chunk)
        if len(pages) == 1:
            for entry in result["entries"]:
                entry["page"] = pages[0]
        results.append(result)
        models.append(settings.text_model)
    for offset, page in enumerate(vision_pages, start=len(chunks) + 1):
        sheet = looks_like_day_sheet(page.text)
        stage(f"Reading page {page.number}{' (filled day sheet)' if sheet else ''} with {settings.vision_model} "
              f"({offset}/{total})", method)
        result = await qwen_service.extract_from_image(page.image, qwen_service.DAY_SHEET_INSTRUCTION if sheet else instruction)
        for entry in result["entries"]:
            entry["page"] = page.number
        results.append(result)
        models.append(settings.vision_model)
    extraction = qwen_service.merge_results(results)
    extraction["meta"]["model"] = " + ".join(dict.fromkeys(models))
    for entry in extraction["entries"]:
        entry["page"] = _locate_page(entry, doc)
    return doc, extraction, warnings


def announce(job_id: int) -> None:
    """Tell the people concerned that a job finished: managers about drafts and day reports, the uploader about failures."""
    from app import notify

    try:
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
            uploader = s.scalar(select(User).where(User.username == job.created_by)) if job.created_by else None
        pid, code = job.project_id, planning.project_code(job.project_id)
        result = json.loads(job.result_json) if job.result_json else {}
        name = uploader.display_name if uploader else (job.created_by or "Someone")
        if job.status == "failed":
            what = {"dpr": "DPR", "plan": "site plan", "daily": "day report", "status": "site progress report"}.get(job.purpose, "report")
            notify.send(pid, [job.created_by], "job_failed", f"{code}: the {what} {job.filename} could not be read",
                        (job.error or "")[:400], "My day" if job.purpose == "daily" else "Project DPR")
        elif job.purpose == "dpr":
            plan = result.get("plan") or {}
            notify.send(pid, notify.managers(pid) + [job.created_by], "plan_draft", f"{code}: draft plan #{plan.get('id')} is ready",
                        f"{plan.get('items')} work items from {job.filename}, {plan.get('start_date')} → {plan.get('finish_date')}. "
                        "Check the risk analysis, assign engineers and approve it.", f"Day plans?plan={plan.get('id')}")
        elif job.purpose in ("daily", "status"):
            verification = result.get("verification") or {}
            created = len(result.get("created_reports", []))
            day = job.work_date or ""
            notify.send(pid, notify.managers(pid, exclude=job.created_by), "day_report",
                        f"{code}: {name}'s {'day report' if job.purpose == 'daily' else 'site progress report'}"
                        + (f" for {date.fromisoformat(day):%d %b}" if day else ""),
                        (verification.get("message") or "") + f" {created} value(s) wait for review.", "Report review")
        elif job.purpose == "plan":
            notify.send(pid, [job.created_by], "plan_read", f"{code}: the site plan {job.filename} was read",
                        "Check the quantity take-off on Site plans.", "Site plans")
    except Exception:   # a message must never change the job's outcome
        log.exception("announcing job %s failed", job_id)


def _sheet_project(plan_id: int, job: AnalysisJob) -> dict[str, Any] | None:
    """The project of a scanned day sheet's plan, when it is not the job's project and the uploader is on its team."""
    with db.session() as s:
        plan = s.get(WorkPlan, plan_id)
        if not plan or plan.project_id is None or plan.project_id == job.project_id:
            return None
        uploader = s.scalar(select(User).where(User.username == job.created_by))
        if not uploader or (uploader.role != "admin" and not s.get(ProjectMember, (plan.project_id, job.created_by))):
            return None
        project = s.get(Project, plan.project_id)
        return {"id": project.id, "code": project.code, "name": project.name} if project else None


def job_info(job: AnalysisJob) -> dict[str, Any]:
    """What a reader needs to read a job's file."""
    return {"id": job.id, "purpose": job.purpose or "report", "filename": job.filename, "content_type": job.content_type,
            "mode": job.mode, "instruction": job.instruction or "", "work_date": job.work_date, "project_id": job.project_id,
            "options": json.loads(job.options_json) if job.options_json else {}, "sha256": job.sha256}


def _elapsed(job: AnalysisJob, started: float | None) -> float | None:
    if started is not None:
        return round(time.perf_counter() - started, 1)
    try:
        return round((datetime.now(timezone.utc) - datetime.fromisoformat(job.started_at)).total_seconds(), 1)
    except (TypeError, ValueError):
        return None


def fail_job(job_id: int, error: str, started: float | None = None) -> None:
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
        elapsed = _elapsed(job, started)
    _update(job_id, status="failed", stage="Failed", error=error[:4000], finished_at=utcnow(), duration_s=elapsed)


async def read_report(info: dict[str, Any], data: bytes, on_stage: Callable[[str, str], None] | None = None,
                      activities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The AI part of a report job: document -> extraction (and, on the AI reader, the activity matches)."""
    doc, extraction, warnings = await extract_document(info["filename"], info["content_type"], data, info["mode"],
                                                       info["instruction"], on_stage=on_stage)
    if activities is not None:   # the reader has the embedding model; the server may not
        matcher = ActivityMatcher([(a["id"], a["name"]) for a in activities])
        for entry in extraction.get("entries", []):
            entry["match"] = matcher.match(entry).to_dict()
    return {"document": {"kind": doc.kind, "pages": len(doc.pages), "methods": doc.methods,
                         "ocr_confidence": [p.ocr_confidence for p in doc.pages if p.ocr_confidence is not None],
                         "warnings": warnings},
            "extraction": extraction, "method": "+".join(doc.methods),
            "sheet": find_day_sheet(doc) if info["purpose"] == "daily" else None}


def finish_report(job_id: int, reading: dict[str, Any], started: float | None = None) -> None:
    """Everything after the AI: day sheet filing, matching, pending reports, the plan check."""
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
    extraction, method = reading["extraction"], reading["method"]
    document = dict(reading["document"])
    warnings = list(document.get("warnings") or [])
    sheet = reading.get("sheet") if job.purpose == "daily" else None
    if sheet:   # a photo of a filled day sheet: its printed code says which day and engineer it is for
        options = {**(json.loads(job.options_json) if job.options_json else {}), "day_sheet": True,
                   "sheet_engineer": sheet["engineer"], "sheet_plan": sheet["plan_id"]}
        fields: dict[str, Any] = {"options_json": json.dumps(options)}
        home = _sheet_project(sheet["plan_id"], job)
        if home:   # the engineer had another project open: file the sheet where its plan lives
            fields["project_id"] = home["id"]
            warnings.append(f"This day sheet belongs to project {home['code']} ({home['name']}), so it was "
                            "filed and checked there.")
        if sheet["date"] and sheet["date"] != job.work_date and sheet["date"] <= planning.today().isoformat():
            warnings.append(f"This is the day sheet for {sheet['date']}, so it was checked against that day "
                            f"(not {job.work_date}).")
            fields["work_date"] = sheet["date"]
        _update(job_id, **fields)
        for key, value in fields.items():
            setattr(job, key, value)
    _update(job_id, stage="Matching activities to the schedule")
    created, skipped = persist_reports(job, extraction, method)
    document["warnings"] = warnings
    result = {"document": document, "extraction": extraction, "created_reports": created, "skipped": skipped}
    if job.purpose in ("daily", "status"):
        _update(job_id, stage="Checking the report against the day's plan")
        try:
            result["verification"] = planning.verify_job(job_id, created)
        except Exception:  # verification must never lose the extracted reports
            log.exception("verification of job %s failed", job_id)
            result["verification"] = {"message": "The report was read, but the plan check failed. Review it manually."}
    _update(job_id, status="done", stage="Finished", method=method, model=(extraction.get("meta") or {}).get("model"),
            result_json=json.dumps(result, default=str), finished_at=utcnow(), duration_s=_elapsed(job, started))


READ_ERRORS = (qwen_service.QwenUnavailable, qwen_service.QwenTimeout, qwen_service.QwenBadOutput, UnsupportedDocument)


async def run_job(job_id: int) -> None:
    """One computer: read and finish a report job here."""
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the document", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            reading = await read_report(job_info(job), storage.read(job.stored_path),
                                        on_stage=lambda stage, method: _update(job_id, stage=stage, method=method))
            await asyncio.to_thread(finish_report, job_id, reading, started)
        except READ_ERRORS as exc:
            log.warning("job %s failed: %s", job_id, exc)
            fail_job(job_id, str(exc), started)
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("job %s crashed", job_id)
            fail_job(job_id, f"Unexpected error: {exc}", started)
        announce(job_id)


# ---------------------------------------------------------------------------
# Site plans: quantity take-off and draft schedule
# ---------------------------------------------------------------------------
CATEGORY_HINTS = {"drainage": "drainage lines", "road": "road", "parking": "parking", "boundary": "site preparation",
                  "earthworks": "earthworks excavation", "landscape": "landscaping", "utility": "utility services"}


def project_activities(project_id: int | None) -> list[dict[str, Any]]:
    with db.session() as s:
        return [{"id": a.id, "name": a.name, "total_quantity": a.total_quantity, "unit": a.unit}
                for a in s.scalars(select(Activity).where(Activity.project_id == project_id).order_by(Activity.id))]


def suggest_activities(totals: list[dict[str, Any]], project_id: int | None = None,
                       activities: list[dict[str, Any]] | None = None) -> None:
    """Attach the closest activity of the project's schedule to every take-off total (for 'Apply quantity')."""
    if activities is None:
        activities = project_activities(project_id)
    matcher = ActivityMatcher([(a["id"], a["name"]) for a in activities])
    by_id = {a["id"]: SimpleNamespace(**a) for a in activities}
    for total in totals:
        hint = CATEGORY_HINTS.get(total["category"], "")
        query = total["name"] if not hint or hint.split()[0] in total["name"].lower() else f"{total['name']} {hint}"
        match = matcher.match({"activity_text": query})
        candidate = by_id.get(match.activity_id) if match.activity_id else None
        compatible = bool(candidate and (not candidate.unit or quantities.convert(1, total["unit"], candidate.unit) is not None))
        total["suggestion"] = {
            "activity_id": match.activity_id if match.status != "unmatched" else None,
            "name": match.activity_name, "score": match.score, "status": match.status,
            "current_quantity": candidate.total_quantity if candidate else None,
            "current_unit": candidate.unit if candidate else None, "unit_compatible": compatible,
        } if match.activity_id else None
        total["candidates"] = match.candidates


async def analyse_plan(filename: str, content_type: str | None, data: bytes, mode: str = "vision", instruction: str = "",
                       on_stage: Callable[[str, str], None] | None = None, project_id: int | None = None,
                       activities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    stage = on_stage or (lambda _stage, _method: None)
    method = "ocr+text" if mode == "text" else "vision+ocr"
    stage("Reading the drawing (OCR at full resolution)", method)
    pages, warnings = await asyncio.to_thread(load_plan_pages, filename, content_type, data)
    readings = []
    for page in pages:
        if mode == "text":
            if not page.text.strip():
                raise UnsupportedDocument("OCR found no text on the drawing. Use the vision mode instead.")
            stage(f"Reading labels with {settings.text_model} (sheet {page.number}/{len(pages)})", method)
            reading = await qwen_service.extract_plan_from_text(page.text, instruction)
        else:
            stage(f"Reading the drawing with {settings.vision_model} (sheet {page.number}/{len(pages)})", method)
            reading = await qwen_service.extract_plan(page.image, page.text, instruction)
        reading["elements"], double_count_notes = quantities.resolve_double_counting(reading["elements"], page.text)
        reading.setdefault("warnings", []).extend(double_count_notes)
        site_model.locate_elements(reading["elements"], page.text)   # sheet positions + floors for the 3D model
        for element in reading["elements"]:
            element["sheet"] = page.number
        readings.append(reading)
    stage("Calculating the quantity take-off", method)
    elements = [e for r in readings for e in r["elements"]]
    takeoff = quantities.build_takeoff(elements)
    await asyncio.to_thread(suggest_activities, takeoff["totals"], project_id, activities)
    first = readings[0] if readings else {}
    return {
        "plan": {"drawing_title": first.get("drawing_title"), "scale": first.get("scale"),
                 "drawing_date": first.get("drawing_date"), "answer": " ".join(r["answer"] for r in readings if r.get("answer")),
                 "notes": [n for r in readings for n in r.get("notes", [])], "elements": elements,
                 "sheets": [{"number": p.number, "size": [p.width, p.height], "ocr_characters": len(p.text)} for p in pages]},
        "takeoff": takeoff,
        "draft_schedule": quantities.draft_schedule(takeoff),
        "document": {"kind": "plan", "pages": len(pages), "methods": [method],
                     "warnings": warnings + [w for r in readings for w in r.get("warnings", [])]},
        "model": " + ".join(dict.fromkeys(r["meta"]["model"] for r in readings if r.get("meta"))),
    }


async def read_plan(info: dict[str, Any], data: bytes, on_stage: Callable[[str, str], None] | None = None,
                    activities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return await analyse_plan(info["filename"], info["content_type"], data, info["mode"], info["instruction"], on_stage=on_stage,
                              project_id=info["project_id"], activities=activities)


def finish_plan(job_id: int, result: dict[str, Any], started: float | None = None) -> None:
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
    _update(job_id, status="done", stage="Finished", model=result.get("model"), result_json=json.dumps(result, default=str),
            finished_at=utcnow(), duration_s=_elapsed(job, started))


async def run_plan_job(job_id: int) -> None:
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the drawing", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            result = await read_plan(job_info(job), storage.read(job.stored_path),
                                     on_stage=lambda stage, method: _update(job_id, stage=stage, method=method))
            finish_plan(job_id, result, started)
        except READ_ERRORS as exc:
            log.warning("plan job %s failed: %s", job_id, exc)
            fail_job(job_id, str(exc), started)
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("plan job %s crashed", job_id)
            fail_job(job_id, f"Unexpected error: {exc}", started)
        announce(job_id)


# ---------------------------------------------------------------------------
# Detailed Project Report -> draft day-wise plan
# ---------------------------------------------------------------------------
# Planning content = construction quantities (not "30 days" or "24 months", which fill tender and audit texts)
# plus BOQ-style words, per 1,000 characters. Measured (overall / best section):
#   real BOQs and estimates (NHIDCL BOQ, NHIDCL cost estimate, Odisha estimate) 3.3-4.8 / 5.2-25.4;
#   a 65-page audit report on a DPR 0.2 / 1.4; a 125-page consultancy RFP 0.3 / 4.7.
# The quick check only stops the clear cases; the model then reads the best sections first (EARLY_EXIT_AFTER).
_WORK_QUANTITY = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:cum|cu\.?\s?m|m3|m³|sqm|sq\.?\s?m|m2|m²|rmt|rm|km|kms|nos|no\.|mt|"
                            r"tonnes?|metres?|meters?|m)(?![a-z])", re.I)
_PLAN_WORDS = re.compile(r"bill of quantit|\bboq\b|scope of work|abstract of (?:cost|estimate)|work programme|programme of "
                         r"works?|daily output|output (?:of|per)|item no|construction schedule|bar chart", re.I)
MIN_PLAN_DENSITY = 1.5          # per 1,000 characters, whole document
MIN_SECTION_DENSITY = 4.0       # a DPR whose BOQ is a short annex still has one dense section
EARLY_EXIT_AFTER = 2            # no work items in the 2 richest sections -> stop (1-2 min instead of 8 sections)
NOT_A_DPR = "does not look like a DPR scope of work"   # the UI offers "Read it anyway" for this error


def planning_score(text: str) -> int:
    return len(_WORK_QUANTITY.findall(text)) + 3 * len(_PLAN_WORDS.findall(text))


def _page_ranges(numbers: list[int]) -> str:
    numbers, out = sorted(set(numbers)), []
    for n in numbers:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}–{b}" for a, b in out)


async def extract_dpr_document(filename: str, content_type: str | None, data: bytes, mode: str = "auto",
                               instruction: str = "", on_stage: Callable[[str, str], None] | None = None,
                               force: bool = False) -> tuple[Document, dict[str, Any], list[str]]:
    """Read a DPR (text layer, OCR or vision) and collect its work items.

    Long documents are checked first (seconds, no model): one with almost no quantities or durations of work
    is stopped with an explanation instead of spending many minutes on it (force=True reads it anyway).
    Only the sections with the most planning content are sent to the model, wherever they are in the file."""
    stage = on_stage or (lambda _stage, _method: None)
    doc = await asyncio.to_thread(load_document, filename, content_type, data, mode)
    chunks = chunk_text_pages(doc.pages, settings.dpr_chunk_chars)
    vision_pages = [p for p in doc.pages if p.method == "vision"]
    warnings = list(doc.warnings)
    stage("Reading the DPR: looking for work items", "+".join(doc.methods))
    scores = [planning_score(chunk) for chunk, _ in chunks]
    characters = sum(len(chunk) for chunk, _ in chunks)
    best_section = max((score / max(len(chunk), 1) * 1000 for score, (chunk, _) in zip(scores, chunks)), default=0)
    if (not force and len(chunks) > 2 and sum(scores) / max(characters, 1) * 1000 < MIN_PLAN_DENSITY
            and best_section < MIN_SECTION_DENSITY):
        raise UnsupportedDocument(
            f"This file {NOT_A_DPR} or bill of quantities: it has {len(doc.pages)} pages and {characters:,} characters of "
            f"text, but only {sum(scores)} quantities or durations of work (a scope of work has dozens per page). It reads "
            "like a narrative or audit report about the project. Upload the DPR's scope of work, BOQ or work programme "
            "pages (or paste them), or choose 'Read it anyway'.")
    if mode == "auto" and chunks and vision_pages and len(vision_pages) <= len(doc.pages) / 2:
        warnings.append(f"{len(vision_pages)} page(s) without text (page {_page_ranges([p.number for p in vision_pages])}, "
                        "e.g. a cover or a drawing) were skipped to save time; choose the Vision model mode to read them.")
        vision_pages = []
    if len(chunks) > settings.dpr_max_chunks:
        best = sorted(range(len(chunks)), key=lambda i: (-scores[i], i))[:settings.dpr_max_chunks]
        keep = sorted(i for i in best if scores[i] > 0) or sorted(best)
        warnings.append(f"The document has {len(chunks)} text sections; the {len(keep)} with the most quantities and "
                        f"durations were read (pages {_page_ranges([n for i in keep for n in chunks[i][1]])}).")
        chunks = [chunks[i] for i in keep]
    vision_pages = vision_pages[:max(0, settings.dpr_max_chunks - len(chunks))]
    if not chunks and not vision_pages:
        raise UnsupportedDocument("No readable text was found in this file.")
    method = "+".join(doc.methods)
    total, models = len(chunks) + len(vision_pages), []
    # Richest sections first: if they hold no work items, the rest will not either (stop early, minutes saved).
    # Results are put back in document order, so item numbering and the default sequence follow the document.
    section_scores = [planning_score(chunk) for chunk, _ in chunks]
    by_section: dict[int, dict[str, Any]] = {}
    for count, index in enumerate(sorted(range(len(chunks)), key=lambda i: (-section_scores[i], i)), start=1):
        stage(f"Reading work items with {settings.text_model} ({count}/{total})", method)
        result = await qwen_service.extract_dpr_from_text(chunks[index][0], instruction)
        result["warnings"] = list(result.get("warnings", [])) + planning.ground_sequence(result["items"], chunks[index][0])
        by_section[index] = result
        models.append(settings.text_model)
        if count == EARLY_EXIT_AFTER and len(chunks) > count and not any(r["items"] for r in by_section.values()):
            warnings.append(f"The {count} sections with the most quantities had no work items, so the other "
                            f"{len(chunks) - count + len(vision_pages)} section(s) were not read.")
            vision_pages = []
            break
    results = [by_section[i] for i in sorted(by_section)]
    for offset, page in enumerate(vision_pages, start=len(chunks) + 1):
        stage(f"Reading page {page.number} with {settings.vision_model} ({offset}/{total})", method)
        results.append(await qwen_service.extract_dpr_from_image(page.image, instruction))
        models.append(settings.vision_model)
    extraction = qwen_service.merge_dpr(results)
    extraction["meta"]["model"] = " + ".join(dict.fromkeys(models))
    return doc, extraction, warnings


async def read_dpr(info: dict[str, Any], data: bytes, on_stage: Callable[[str, str], None] | None = None) -> dict[str, Any]:
    doc, extraction, warnings = await extract_dpr_document(info["filename"], info["content_type"], data, info["mode"],
                                                           info["instruction"], on_stage=on_stage,
                                                           force=bool(info["options"].get("force_read")))
    return {"document": {"kind": doc.kind, "pages": len(doc.pages), "methods": doc.methods, "warnings": warnings},
            "extraction": extraction, "method": "+".join(doc.methods)}


def finish_dpr(job_id: int, reading: dict[str, Any], started: float | None = None) -> None:
    """The DPR's work items -> a draft day-wise plan with its risk analysis (raises PlanError when there are none)."""
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
    options = json.loads(job.options_json) if job.options_json else {}
    extraction, document = reading["extraction"], reading["document"]
    warnings = list(document.get("warnings") or [])
    if not extraction.get("items"):
        read = " ".join(w for w in warnings if "were read (pages" in w or "were not read" in w)
        summary = (extraction.get("answer") or "").strip()
        raise planning.PlanError(
            "No work items with quantities, durations or daily outputs were found, so no plan was made. "
            + (f"{read} " if read else "") + (f"The model's summary of the document: \"{summary[:400]}\" " if summary else "")
            + "Upload the DPR's scope of work, bill of quantities or work programme (or paste those pages).")
    _update(job_id, stage="Building the day-wise plan and risk analysis")
    plan = planning.create_from_dpr(job, extraction, options)
    result = {
        "document": document, "extraction": extraction,
        "scope_points": planning.scope_points({"scope_points": extraction.get("scope_points"), "summary": extraction.get("answer")}),
        "plan": {"id": plan["id"], "title": plan["title"], "start_date": plan["start_date"], "finish_date": plan["finish_date"],
                 "items": len(plan["items"]), "checks": plan["risk"]["checks"], "summary": plan["risk"]["summary"]},
    }
    _update(job_id, status="done", stage="Finished", method=reading.get("method"), model=(extraction.get("meta") or {}).get("model"),
            result_json=json.dumps(result, default=str), finished_at=utcnow(), duration_s=_elapsed(job, started))


async def run_dpr_job(job_id: int) -> None:
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the DPR", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            reading = await read_dpr(job_info(job), storage.read(job.stored_path),
                                     on_stage=lambda stage, method: _update(job_id, stage=stage, method=method))
            await asyncio.to_thread(finish_dpr, job_id, reading, started)
        except READ_ERRORS + (planning.PlanError,) as exc:
            log.warning("DPR job %s failed: %s", job_id, exc)
            fail_job(job_id, str(exc), started)
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("DPR job %s crashed", job_id)
            fail_job(job_id, f"Unexpected error: {exc}", started)
        announce(job_id)


def start(job: AnalysisJob, background) -> None:
    """Run the job here (one computer) or leave it queued for the AI reader (hosted setup)."""
    if settings.ai_worker == "remote":
        return
    runner = {"dpr": run_dpr_job, "plan": run_plan_job}.get(job.purpose or "report", run_job)
    background.add_task(runner, job.id)


FINISH = {"dpr": finish_dpr, "plan": finish_plan}


def finish(job_id: int, purpose: str, reading: dict[str, Any]) -> None:
    """Finish a job whose reading came from the AI reader; a PlanError fails the job with its message."""
    try:
        FINISH.get(purpose, finish_report)(job_id, reading)
    except planning.PlanError as exc:
        fail_job(job_id, str(exc))
    except Exception as exc:
        log.exception("finishing job %s failed", job_id)
        fail_job(job_id, f"Unexpected error while finishing: {exc}")
    announce(job_id)
