"""Printable PDFs of the day-wise plan: the engineer's day sheet, the look-ahead and the full plan report.

Each document is an HTML page (Jinja2, autoescaped) printed to PDF by Microsoft Edge or Google Chrome in headless
mode, with scripts and network access switched off. The browser shapes Telugu and Hindi correctly with Windows'
Nirmala UI font, and nothing extra has to be installed. Labels are English, with Hindi or Telugu underneath.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from sqlalchemy import select

from app import db, planning, quantities
from app.db import PlanTask, User, WorkPlan

TEMPLATES = Path(__file__).parent / "templates"
LANGUAGES = ("en", "hi", "te")
BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome", "/usr/bin/microsoft-edge",
]


class PdfUnavailable(RuntimeError):
    """No browser to print with, or printing failed (shown to the user)."""


# English label, then Hindi and Telugu. Translations should be checked by a native speaker before wide use.
LABELS: dict[str, tuple[str, str, str]] = {
    "day_sheet": ("Day sheet", "दैनिक कार्य पत्रक", "రోజువారీ పని పత్రం"),
    "lookahead": ("Look-ahead plan", "आगामी दिनों की कार्य योजना", "రాబోయే రోజుల పని ప్రణాళిక"),
    "plan_report": ("Day-wise plan report", "दिनवार कार्य योजना रिपोर्ट", "రోజువారీ పని ప్రణాళిక నివేదిక"),
    "project": ("Project", "परियोजना", "ప్రాజెక్టు"),
    "date": ("Date", "दिनांक", "తేదీ"),
    "dates": ("Dates", "अवधि", "తేదీలు"),
    "engineer": ("Engineer", "अभियंता", "ఇంజనీర్"),
    "plan": ("Plan", "योजना", "ప్రణాళిక"),
    "approved_by": ("Approved by", "अनुमोदनकर्ता", "ఆమోదించినవారు"),
    "sheet_code": ("Sheet code", "पत्रक कोड", "పత్రం కోడ్"),
    "id": ("ID", "क्रमांक", "సంఖ్య"),
    "work_item": ("Work item", "कार्य मद", "పని అంశం"),
    "today_target": ("Today's target", "आज का लक्ष्य", "నేటి లక్ష్యం"),
    "by_end_of_day": ("By end of day", "दिन के अंत तक कुल", "రోజు ముగిసేసరికి మొత్తం"),
    "day": ("Day", "दिन", "రోజు"),
    "done_today": ("Done today", "आज किया गया कार्य", "ఈరోజు చేసిన పని"),
    "remarks": ("Remarks", "टिप्पणी", "వ్యాఖ్యలు"),
    "watch_outs": ("Watch-outs", "ध्यान दें", "జాగ్రత్తలు"),
    "next_days": ("Next days", "अगले दिन", "తదుపరి రోజులు"),
    "issues": ("Issues / delays", "समस्याएँ / विलंब", "సమస్యలు / ఆలస్యాలు"),
    "resources": ("Labour, equipment, material", "श्रमिक, मशीनें, सामग्री", "కార్మికులు, యంత్రాలు, సామగ్రి"),
    "engineer_signature": ("Engineer's signature", "अभियंता के हस्ताक्षर", "ఇంజనీర్ సంతకం"),
    "manager_signature": ("Manager's signature", "प्रबंधक के हस्ताक्षर", "మేనేజర్ సంతకం"),
    "carried_over": ("includes work carried over", "पिछला बकाया कार्य शामिल", "మిగిలిన బకాయి పని కలిపి"),
    "critical": ("on the critical path: a lost day delays the finish", "क्रिटिकल पाथ पर", "క్రిటికల్ పాత్‌లో ఉంది"),
    "no_tasks": ("No tasks are planned for this day.", "इस दिन कोई कार्य नियोजित नहीं है।", "ఈ రోజు ప్రణాళికలో పనులు లేవు."),
    "submit_hint": ("Submit the day report in InfraSight → My day: type it, or upload a clear photo of this filled sheet.",
                    "दिन की रिपोर्ट InfraSight → My day में जमा करें: टाइप करें, या इस भरे हुए पत्रक की स्पष्ट फ़ोटो अपलोड करें।",
                    "రోజు నివేదికను InfraSight → My dayలో సమర్పించండి: టైప్ చేయండి, లేదా నింపిన ఈ పత్రం స్పష్టమైన ఫోటోను అప్‌లోడ్ చేయండి."),
    "write_clearly": ("Write numbers clearly in the unit of the target.", "संख्याएँ लक्ष्य की इकाई में साफ़ लिखें।",
                      "సంఖ్యలను లక్ష్యం యొక్క యూనిట్‌లో స్పష్టంగా రాయండి."),
    "generated": ("Generated", "बनाया गया", "తయారు చేసిన సమయం"),
    "start": ("Start", "आरंभ", "ప్రారంభం"),
    "finish": ("Finish", "समाप्ति", "ముగింపు"),
    "working_days": ("Working days", "कार्य दिवस", "పని దినాలు"),
    "risk": ("Risk", "जोखिम", "రిస్క్"),
    "checks": ("Checks", "जाँच बिंदु", "తనిఖీలు"),
    "risk_by_activity": ("Risk by activity", "गतिविधिवार जोखिम", "పనివారీ రిస్క్"),
    "why": ("Why", "कारण", "కారణం"),
    "timeline": ("Timeline", "समय-रेखा", "కాలక్రమం"),
    "work_items": ("Work items", "कार्य मदें", "పని అంశాలు"),
    "daily_targets": ("Daily targets", "दैनिक लक्ष्य", "రోజువారీ లక్ష్యాలు"),
    "total": ("Total", "कुल मात्रा", "మొత్తం పరిమాణం"),
    "duration": ("Working days", "कार्य दिवस", "పని దినాలు"),
    "starts_after": ("Starts after", "इसके बाद शुरू", "దీని తర్వాత ప్రారంభం"),
    "target": ("Target", "लक्ष्य", "లక్ష్యం"),
    "notes": ("Notes", "टिप्पणियाँ", "గమనికలు"),
    "unassigned": ("Unassigned", "अनिर्दिष्ट", "కేటాయించలేదు"),
    "status": ("Status", "स्थिति", "స్థితి"),
}
STATUS_WORDS = {"draft": "Draft (not approved)", "approved": "Approved", "superseded": "Superseded by a later plan"}


def label(key: str, lang: str) -> Markup:
    english, hindi, telugu = LABELS[key]
    local = {"hi": hindi, "te": telugu}.get(lang)
    if not local:
        return Markup(escape(english))
    return Markup(f'{escape(english)}<span class="tr">{escape(local)}</span>')


def pretty_unit(unit: Optional[str]) -> str:
    return {"m2": "m²", "m3": "m³"}.get(unit or "", unit or "")


def amount(value: Optional[float], unit: Optional[str]) -> str:
    if value is None:
        return "—"
    if unit == "%":
        return f"{quantities.fmt(round(float(value), 1))}%"
    return f"{quantities.fmt(round(float(value), 2))} {pretty_unit(unit)}".strip()


def long_date(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%A, %d %b %Y")


def short_date(iso: Optional[str]) -> str:
    return date.fromisoformat(iso).strftime("%d %b %Y") if iso else "—"


def date_range(start: Optional[str], finish: Optional[str]) -> str:
    """Compact: '14 Dec – 25 Dec 2026', or '28 Dec 2026 – 08 Jan 2027' across years."""
    if not start or not finish:
        return "—"
    a, b = date.fromisoformat(start), date.fromisoformat(finish)
    return f"{a:%d %b} – {b:%d %b %Y}" if a.year == b.year else f"{a:%d %b %Y} – {b:%d %b %Y}"


def sheet_code(plan_id: Optional[int], day: date, username: Optional[str]) -> str:
    """Printed on every day sheet. A photo of a filled sheet is recognised by it (documents.DAY_SHEET_CODE)."""
    return f"IS-{plan_id or 0}-{day:%Y%m%d}-{username or 'unassigned'}"


_env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
_env.filters.update(amount=lambda v, u: amount(v, u), unit=pretty_unit, long_date=long_date, short_date=short_date)
_env.globals.update(date_range=date_range)


def _render(template: str, lang: str, **context: Any) -> str:
    if lang not in LANGUAGES:
        raise ValueError(f"Language must be one of {', '.join(LANGUAGES)}")
    return _env.get_template(template).render(L=lambda key: label(key, lang), lang=lang,
                                              generated=datetime.now().strftime("%d %b %Y %H:%M"), **context)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def _display_names() -> dict[str, str]:
    with db.session() as s:
        return {u.username: u.display_name for u in s.scalars(select(User))}


def _plan_context(plan_ids: set[int]) -> tuple[dict[int, WorkPlan], dict[tuple[int, str], dict[str, Any]]]:
    """Plans by id, and each (plan, activity) risk row (critical flag, level, reasons)."""
    plans, risk = {}, {}
    with db.session() as s:
        for plan in s.scalars(select(WorkPlan).where(WorkPlan.id.in_(plan_ids))):
            plans[plan.id] = plan
            for row in (json.loads(plan.risk_json).get("activities", []) if plan.risk_json else []):
                risk[(plan.id, row["activity_id"])] = row
    return plans, risk


def _project_name(project_id: Optional[int]) -> str:
    return planning.project_name(project_id) or "InfraSight project"


def _watch_outs(tasks: list[dict[str, Any]], risk: dict) -> list[str]:
    out = []
    for t in tasks:
        row = risk.get((t["plan_id"], t["activity_id"]), {})
        if row.get("critical"):
            out.append(f"{t['activity_id']}: {LABELS['critical'][0]}")
        if t.get("carried_over"):
            out.append(f"{t['activity_id']}: {LABELS['carried_over'][0]}")
        other = [r for r in row.get("reasons", []) if not r.startswith("On the critical path")]
        if row.get("level") == "high" and other:   # the critical path is already listed above
            out.append(f"{t['activity_id']}: {other[0]}")
    return out[:6]


def day_sheets_data(project_id: int, day: date, assignee: Optional[str]) -> list[dict[str, Any]]:
    """One sheet per engineer with tasks on `day` (or only `assignee`'s sheet, even when empty)."""
    view = planning.day_view(project_id, day, assignee)
    tasks = view["tasks"] + ([] if assignee else view["other_tasks"])
    names = _display_names()
    plans, risk = _plan_context({t["plan_id"] for t in tasks} | ({view["plan"]["id"]} if view["plan"] else set()))
    with db.session() as s:
        upcoming = planning._valid_tasks(s, project_id, after=day.isoformat())
    groups: dict[Optional[str], list[dict]] = defaultdict(list)
    for t in tasks:
        groups[t["assignee"]].append(t)
    if assignee and assignee not in groups:
        groups[assignee] = []
    if not groups:
        groups[None] = []
    sheets = []
    for who in sorted(groups, key=lambda w: (w is None, names.get(w or "", w or ""))):
        rows = groups[who]
        plan = plans.get(rows[0]["plan_id"]) if rows else plans.get(view["plan"]["id"]) if view["plan"] else None
        ahead: dict[str, list[str]] = defaultdict(list)
        for t in upcoming:
            if t.assignee == who and (len(ahead) < 3 or t.work_date in ahead):
                ahead[t.work_date].append(f"{t.activity_id} {amount(t.target, t.unit)}")
        sheets.append({
            "code": sheet_code(plan.id if plan else None, day, who), "date": day.isoformat(),
            "engineer": names.get(who, who) if who else LABELS["unassigned"][0], "username": who,
            "plan_title": plan.title if plan else "—", "plan_id": plan.id if plan else None,
            "approved": f"{names.get(plan.approved_by, plan.approved_by)} · {short_date(plan.approved_at[:10])}"
            if plan and plan.approved_by else "—",
            "tasks": rows, "watch_outs": _watch_outs(rows, risk),
            "next_days": [(d, ", ".join(items)) for d, items in sorted(ahead.items())],
        })
    return sheets


def lookahead_data(project_id: int, start: date, days: int, assignee: Optional[str]) -> dict[str, Any]:
    end = start + timedelta(days=days - 1)
    names = _display_names()
    with db.session() as s:
        tasks = [planning.task_dict(t) for t in planning._valid_tasks(s, project_id, after=(start - timedelta(days=1)).isoformat())
                 if t.work_date <= end.isoformat() and (assignee is None or t.assignee == assignee)]
    plans, risk = _plan_context({t["plan_id"] for t in tasks})
    by_engineer: dict[Optional[str], dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for t in tasks:
        row = risk.get((t["plan_id"], t["activity_id"]), {})
        notes = [w for w, flag in (("critical path", row.get("critical")), ("carried over", t["carried_over"])) if flag]
        by_engineer[t["assignee"]][t["work_date"]].append({**t, "notes": ", ".join(notes)})
    if assignee and assignee not in by_engineer:
        by_engineer[assignee] = {}
    sections = [{"engineer": names.get(w, w) if w else LABELS["unassigned"][0],
                 "days": sorted(by_engineer[w].items())}
                for w in sorted(by_engineer, key=lambda w: (w is None, names.get(w or "", w or "")))]
    plan = max(plans.values(), key=lambda p: p.id) if plans else None
    return {"start": start.isoformat(), "end": end.isoformat(), "sections": sections,
            "plan_title": plan.title if plan else "—", "plan_id": plan.id if plan else None}


def plan_report_data(plan_id: int, project_id: Optional[int] = None) -> dict[str, Any]:
    plan = planning.get_plan(plan_id, project_id=project_id)
    risk = plan["risk"] or {"summary": {}, "checks": [], "activities": [], "method": ""}
    summary = risk["summary"]
    start, finish = date.fromisoformat(summary["start"]), date.fromisoformat(summary["finish"])
    span = max((finish - start).days + 1, 1)
    bars = []
    for row in sorted(risk["activities"], key=lambda r: (r["start"], r["activity_id"])):
        left = (date.fromisoformat(row["start"]) - start).days / span * 100
        width = max(((date.fromisoformat(row["finish"]) - date.fromisoformat(row["start"])).days + 1) / span * 100, 0.8)
        bars.append({**row, "left": round(left, 2), "width": round(width, 2)})
    by_date: dict[str, list] = defaultdict(list)
    for t in plan["tasks"]:
        if t["status"] != "superseded":
            by_date[t["work_date"]].append(t)
    names = _display_names()
    return {"plan": plan, "summary": summary, "checks": risk["checks"], "risk_rows": risk["activities"], "bars": bars,
            "method": risk.get("method", ""), "days": sorted(by_date.items()), "names": names,
            "status_word": STATUS_WORDS.get(plan["status"], plan["status"])}


# ---------------------------------------------------------------------------
# Rendering and printing
# ---------------------------------------------------------------------------
def day_sheets_html(project_id: int, day: date, assignee: Optional[str], lang: str = "en") -> str:
    return _render("day_sheet.html", lang, project=_project_name(project_id), sheets=day_sheets_data(project_id, day, assignee))


def lookahead_html(project_id: int, start: date, days: int, assignee: Optional[str], lang: str = "en") -> str:
    return _render("lookahead.html", lang, project=_project_name(project_id),
                   **lookahead_data(project_id, start, days, assignee))


def plan_report_html(plan_id: int, lang: str = "en", project_id: Optional[int] = None) -> str:
    data = plan_report_data(plan_id, project_id)
    return _render("plan_report.html", lang, project=_project_name(data["plan"]["project_id"]), **data)


def find_browser() -> Optional[str]:
    configured = os.getenv("PDF_BROWSER")
    if configured:
        return configured if Path(configured).exists() else None
    return next((b for b in BROWSERS if Path(b).exists()), None)


def html_to_pdf(html: str, timeout: float = 90) -> bytes:
    browser = find_browser()
    if not browser:
        raise PdfUnavailable("PDF export needs Microsoft Edge or Google Chrome on the server (or set PDF_BROWSER to "
                             "a Chromium-based browser).")
    with tempfile.TemporaryDirectory(prefix="infrasight-pdf-", ignore_cleanup_errors=True) as folder:
        page, out = Path(folder) / "page.html", Path(folder) / "page.pdf"
        page.write_text(html, encoding="utf-8")
        command = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                   "--disable-extensions", "--disable-sync", "--no-pdf-header-footer",
                   # (scriptEnabled=false stops headless printing; the pages' CSP blocks scripts and loads instead)
                   "--host-resolver-rules=MAP * ~NOTFOUND",
                   f"--user-data-dir={Path(folder) / 'profile'}", f"--print-to-pdf={out}", page.as_uri()]
        try:
            subprocess.run(command, capture_output=True, timeout=timeout, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise PdfUnavailable("The browser took too long to print the PDF. Try again.") from exc
        data = out.read_bytes() if out.exists() else b""
    if not data.startswith(b"%PDF"):
        raise PdfUnavailable("The browser could not print the PDF. Close other Edge windows that are stuck and try again.")
    return data
