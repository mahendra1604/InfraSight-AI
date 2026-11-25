"""Background analysis jobs: upload -> read/OCR -> LLM extraction -> matching -> pending reports."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from app import db, planning, quantities, qwen_service, site_model
from app.config import settings
from app.db import Activity, AnalysisJob, Report, utcnow
from app.documents import (Document, UnsupportedDocument, chunk_text_pages, find_day_sheet, load_document, load_plan_pages,
                           looks_like_day_sheet)
from app.matching import ActivityMatcher

log = logging.getLogger("infrasight.pipeline")

# Ollama runs one request at a time on this hardware (OLLAMA_NUM_PARALLEL=1),
# so jobs are processed strictly one after another (one lock per event loop).
_job_locks: dict[int, asyncio.Lock] = {}


def _job_lock() -> asyncio.Lock:
    return _job_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())


def store_upload(data: bytes, filename: str) -> tuple[str, Path]:
    sha256 = hashlib.sha256(data).hexdigest()
    folder = settings.upload_dir / sha256[:2]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha256}{Path(filename or '').suffix.lower()[:10]}"
    if not path.exists():
        path.write_bytes(data)
    return sha256, path


def job_to_dict(job: AnalysisJob) -> dict[str, Any]:
    return {
        "id": job.id, "filename": job.filename, "status": job.status, "stage": job.stage, "method": job.method,
        "model": job.model, "mode": job.mode, "instruction": job.instruction, "error": job.error,
        "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
        "duration_s": job.duration_s, "created_by": job.created_by, "sha256": job.sha256,
        "purpose": job.purpose or "report", "work_date": job.work_date,
        "result": json.loads(job.result_json) if job.result_json else None,
    }


def find_existing_job(sha256: str, instruction: str, mode: str, purpose: str = "report") -> AnalysisJob | None:
    with db.session() as s:
        purpose_filter = AnalysisJob.purpose == purpose if purpose != "report" else \
            (AnalysisJob.purpose == "report") | AnalysisJob.purpose.is_(None)
        return s.scalar(
            select(AnalysisJob)
            .where(AnalysisJob.sha256 == sha256, AnalysisJob.status.in_(["queued", "running", "done"]),
                   AnalysisJob.instruction == instruction, AnalysisJob.mode == mode, purpose_filter)
            .order_by(AnalysisJob.id.desc()).limit(1))


def create_job(data: bytes, filename: str, content_type: str | None, instruction: str, mode: str, user: str | None,
               purpose: str = "report", work_date: str | None = None, options: dict[str, Any] | None = None) -> AnalysisJob:
    sha256, path = store_upload(data, filename)
    with db.session() as s:
        job = AnalysisJob(filename=filename or "upload", content_type=content_type, sha256=sha256, stored_path=str(path),
                          instruction=instruction, mode=mode, status="queued", stage="Waiting for the model",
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


def persist_reports(job: AnalysisJob, extraction: dict[str, Any], method: str) -> tuple[list[dict], list[dict]]:
    """Match entries to activities and create pending reports. Returns (created, skipped)."""
    created: list[dict] = []
    skipped: list[dict] = []
    model = extraction.get("meta", {}).get("model")
    with db.session() as s:
        activities = list(s.scalars(select(Activity).order_by(Activity.id)))
        by_id = {a.id: a for a in activities}
        matcher = ActivityMatcher([(a.id, a.name) for a in activities])
        for entry in extraction.get("entries", []):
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
                activity_id=match.activity_id, text=text[:5000], progress=float(progress), reporting_date=reporting_date,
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


async def run_job(job_id: int) -> None:
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the document", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            data = Path(job.stored_path).read_bytes()
            doc, extraction, warnings = await extract_document(
                job.filename, job.content_type, data, job.mode, job.instruction or "",
                on_stage=lambda stage, method: _update(job_id, stage=stage, method=method))
            method = "+".join(doc.methods)
            sheet = find_day_sheet(doc) if job.purpose == "daily" else None
            if sheet:   # a photo of a filled day sheet: its printed code says which day and engineer it is for
                options = {**(json.loads(job.options_json) if job.options_json else {}), "day_sheet": True,
                           "sheet_engineer": sheet["engineer"], "sheet_plan": sheet["plan_id"]}
                fields: dict[str, Any] = {"options_json": json.dumps(options)}
                if sheet["date"] and sheet["date"] != job.work_date and sheet["date"] <= planning.today().isoformat():
                    warnings.append(f"This is the day sheet for {sheet['date']}, so it was checked against that day "
                                    f"(not {job.work_date}).")
                    fields["work_date"] = sheet["date"]
                _update(job_id, **fields)
                for key, value in fields.items():
                    setattr(job, key, value)
            _update(job_id, stage="Matching activities to the schedule")
            created, skipped = await asyncio.to_thread(persist_reports, job, extraction, method)
            result = {
                "document": {"kind": doc.kind, "pages": len(doc.pages), "methods": doc.methods,
                             "ocr_confidence": [p.ocr_confidence for p in doc.pages if p.ocr_confidence is not None],
                             "warnings": warnings},
                "extraction": extraction, "created_reports": created, "skipped": skipped,
            }
            if job.purpose in ("daily", "status"):
                _update(job_id, stage="Checking the report against the day's plan")
                try:
                    result["verification"] = await asyncio.to_thread(planning.verify_job, job_id, created)
                except Exception:  # verification must never lose the extracted reports
                    log.exception("verification of job %s failed", job_id)
                    result["verification"] = {"message": "The report was read, but the plan check failed. Review it manually."}
            _update(job_id, status="done", stage="Finished", method=method, model=extraction["meta"]["model"],
                    result_json=json.dumps(result, default=str), finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
        except (qwen_service.QwenUnavailable, qwen_service.QwenTimeout, qwen_service.QwenBadOutput, UnsupportedDocument) as exc:
            log.warning("job %s failed: %s", job_id, exc)
            _update(job_id, status="failed", stage="Failed", error=str(exc), finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("job %s crashed", job_id)
            _update(job_id, status="failed", stage="Failed", error=f"Unexpected error: {exc}", finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))


# ---------------------------------------------------------------------------
# Site plans: quantity take-off and draft schedule
# ---------------------------------------------------------------------------
CATEGORY_HINTS = {"drainage": "drainage lines", "road": "road", "parking": "parking", "boundary": "site preparation",
                  "earthworks": "earthworks excavation", "landscape": "landscaping", "utility": "utility services"}


def suggest_activities(totals: list[dict[str, Any]]) -> None:
    """Attach the closest existing schedule activity to every take-off total (for 'Apply quantity')."""
    with db.session() as s:
        activities = list(s.scalars(select(Activity).order_by(Activity.id)))
    matcher = ActivityMatcher([(a.id, a.name) for a in activities])
    by_id = {a.id: a for a in activities}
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
                       on_stage: Callable[[str, str], None] | None = None) -> dict[str, Any]:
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
    await asyncio.to_thread(suggest_activities, takeoff["totals"])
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


async def run_plan_job(job_id: int) -> None:
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the drawing", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            result = await analyse_plan(job.filename, job.content_type, Path(job.stored_path).read_bytes(), job.mode,
                                        job.instruction or "", on_stage=lambda stage, method: _update(job_id, stage=stage, method=method))
            _update(job_id, status="done", stage="Finished", model=result["model"], result_json=json.dumps(result, default=str),
                    finished_at=utcnow(), duration_s=round(time.perf_counter() - started, 1))
        except (qwen_service.QwenUnavailable, qwen_service.QwenTimeout, qwen_service.QwenBadOutput, UnsupportedDocument) as exc:
            log.warning("plan job %s failed: %s", job_id, exc)
            _update(job_id, status="failed", stage="Failed", error=str(exc), finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("plan job %s crashed", job_id)
            _update(job_id, status="failed", stage="Failed", error=f"Unexpected error: {exc}", finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))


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


async def run_dpr_job(job_id: int) -> None:
    async with _job_lock():
        started = time.perf_counter()
        _update(job_id, status="running", stage="Reading the DPR", started_at=utcnow())
        with db.session() as s:
            job = s.get(AnalysisJob, job_id)
        try:
            options = json.loads(job.options_json) if job.options_json else {}
            doc, extraction, warnings = await extract_dpr_document(
                job.filename, job.content_type, Path(job.stored_path).read_bytes(), job.mode, job.instruction or "",
                on_stage=lambda stage, method: _update(job_id, stage=stage, method=method), force=bool(options.get("force_read")))
            if not extraction["items"]:
                read = " ".join(w for w in warnings if "were read (pages" in w or "were not read" in w)
                summary = (extraction.get("answer") or "").strip()
                raise planning.PlanError(
                    "No work items with quantities, durations or daily outputs were found, so no plan was made. "
                    + (f"{read} " if read else "") + (f"The model's summary of the document: \"{summary[:400]}\" " if summary else "")
                    + "Upload the DPR's scope of work, bill of quantities or work programme (or paste those pages).")
            _update(job_id, stage="Building the day-wise plan and risk analysis")
            plan = await asyncio.to_thread(planning.create_from_dpr, job, extraction, options)
            result = {
                "document": {"kind": doc.kind, "pages": len(doc.pages), "methods": doc.methods, "warnings": warnings},
                "extraction": extraction,
                "plan": {"id": plan["id"], "title": plan["title"], "start_date": plan["start_date"],
                         "finish_date": plan["finish_date"], "items": len(plan["items"]),
                         "checks": plan["risk"]["checks"], "summary": plan["risk"]["summary"]},
            }
            _update(job_id, status="done", stage="Finished", method="+".join(doc.methods), model=extraction["meta"]["model"],
                    result_json=json.dumps(result, default=str), finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
        except (qwen_service.QwenUnavailable, qwen_service.QwenTimeout, qwen_service.QwenBadOutput, UnsupportedDocument,
                planning.PlanError) as exc:
            log.warning("DPR job %s failed: %s", job_id, exc)
            _update(job_id, status="failed", stage="Failed", error=str(exc), finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
        except Exception as exc:  # pragma: no cover - safety net
            log.exception("DPR job %s crashed", job_id)
            _update(job_id, status="failed", stage="Failed", error=f"Unexpected error: {exc}", finished_at=utcnow(),
                    duration_s=round(time.perf_counter() - started, 1))
