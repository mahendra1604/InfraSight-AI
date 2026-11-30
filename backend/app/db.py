"""Database engine, ORM models, lightweight migrations and demo seed data."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Optional

from sqlalchemy import Engine, ForeignKey, LargeBinary, String, Text, create_engine, event, inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.config import ROOT, settings


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Base(DeclarativeBase):
    pass


class Project(Base):
    """One construction project. Every activity, report, AI job, plan and audit entry belongs to one."""
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(12), unique=True)        # short code, e.g. NH13
    name: Mapped[str]
    id_prefix: Mapped[str] = mapped_column(String(16), default="")   # "NH13-" -> activity IDs NH13-W01 ...
    client: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    location: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    start_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    completion_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    days_per_week: Mapped[int] = mapped_column(default=6)
    status: Mapped[str] = mapped_column(String(20), default="active")   # active | archived
    created_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)


class ProjectMember(Base):
    """Who works on a project (admins see every project without being members)."""
    __tablename__ = "project_members"
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    added_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    added_at: Mapped[str] = mapped_column(String(32), default=utcnow)


class Activity(Base):
    __tablename__ = "activities"
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    name: Mapped[str]
    planned: Mapped[float]
    actual: Mapped[float]
    # One or more predecessor IDs separated by ";" (the original starter allowed one).
    predecessor: Mapped[str] = mapped_column(default="")
    planned_start: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    planned_finish: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    duration_days: Mapped[Optional[float]] = mapped_column(nullable=True)
    wbs: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Planned total quantity (e.g. 450 m of drainage) for quantity-based progress.
    total_quantity: Mapped[Optional[float]] = mapped_column(nullable=True)
    unit: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Share of the project (e.g. BOQ amount) for weighted progress; empty = weighted by planned working days.
    weight: Mapped[Optional[float]] = mapped_column(nullable=True)

    @property
    def predecessors(self) -> list[str]:
        return [p.strip() for p in (self.predecessor or "").replace(",", ";").split(";") if p.strip()]


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    activity_id: Mapped[str] = mapped_column(ForeignKey("activities.id"))
    text: Mapped[str]
    progress: Mapped[float]
    reporting_date: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")
    source: Mapped[str] = mapped_column(default="Demo fixture")
    # --- AI provenance (all nullable so old databases migrate in place) ---
    issue: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    extracted_activity: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    match_score: Mapped[Optional[float]] = mapped_column(nullable=True)
    match_method: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    match_status: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    candidates_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    job_id: Mapped[Optional[int]] = mapped_column(nullable=True)
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    evidence_page: Mapped[Optional[int]] = mapped_column(nullable=True)
    needs_review: Mapped[Optional[bool]] = mapped_column(nullable=True)
    warnings_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Cumulative quantity behind the progress value (in the activity's unit), when reported by quantity.
    quantity_done: Mapped[Optional[float]] = mapped_column(nullable=True)
    quantity_unit: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Day-plan verification (engineer daily reports are checked against that day's planned task)
    plan_task_id: Mapped[Optional[int]] = mapped_column(nullable=True)
    plan_verdict: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # met|ahead|partial|no_progress|unplanned
    plan_target: Mapped[Optional[float]] = mapped_column(nullable=True)
    plan_done: Mapped[Optional[float]] = mapped_column(nullable=True)
    plan_unit: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)


class Audit(Base):
    __tablename__ = "audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    report_id: Mapped[int]
    action: Mapped[str]
    details: Mapped[str]
    actor: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class AnalysisJob(Base):
    __tablename__ = "analysis_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    filename: Mapped[str]
    content_type: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    stored_path: Mapped[str]
    instruction: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mode: Mapped[str] = mapped_column(String(20), default="auto")
    # report | plan (site drawing) | dpr (detailed project report) | status (site progress report) | daily (engineer day report)
    purpose: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="report")
    work_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # plan day a daily report belongs to
    options_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)     # e.g. DPR start date / working days
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|running|done|failed
    stage: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    method: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)  # text|ocr|vision
    model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)
    started_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    finished_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    duration_s: Mapped[Optional[float]] = mapped_column(nullable=True)
    # Hosted setup: the AI reader (another computer) reports on the job it took; silent too long -> queued again
    heartbeat_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    attempts: Mapped[Optional[int]] = mapped_column(nullable=True)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True)
    display_name: Mapped[str]
    role: Mapped[str] = mapped_column(String(20))  # admin|manager|engineer|viewer
    password_hash: Mapped[str]


class BaselineVersion(Base):
    __tablename__ = "baseline_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    filename: Mapped[str]
    activities: Mapped[int]
    added: Mapped[int] = mapped_column(default=0)
    updated: Mapped[int] = mapped_column(default=0)
    removed: Mapped[int] = mapped_column(default=0)
    imported_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    imported_at: Mapped[str] = mapped_column(String(32), default=utcnow)


class WorkPlan(Base):
    """A day-wise work plan: built from a Detailed Project Report (baseline) or from current progress (replan).
    draft -> approved (by a manager) -> superseded (by a later approved plan)."""
    __tablename__ = "work_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    kind: Mapped[str] = mapped_column(String(20))                       # baseline | replan
    status: Mapped[str] = mapped_column(String(20), default="draft")    # draft | approved | superseded | discarded
    title: Mapped[str]
    source: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    job_id: Mapped[Optional[int]] = mapped_column(nullable=True)
    based_on: Mapped[Optional[int]] = mapped_column(nullable=True)
    start_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    finish_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    days_per_week: Mapped[int] = mapped_column(default=6)
    items_json: Mapped[str] = mapped_column(Text)
    risk_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)
    approved_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    approved_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class PlanTask(Base):
    """One activity's target for one working day."""
    __tablename__ = "plan_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("work_plans.id"), index=True)
    work_date: Mapped[str] = mapped_column(String(10), index=True)
    activity_id: Mapped[str] = mapped_column(String(50))
    activity_name: Mapped[str]
    unit: Mapped[str] = mapped_column(String(20))                       # the activity's unit, or "%" without a quantity
    target: Mapped[float]                                               # to do on this day
    cumulative_target: Mapped[float]                                    # done by the end of this day
    cumulative_percent: Mapped[float]
    day_number: Mapped[int]
    days_total: Mapped[int]
    assignee: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="planned")  # planned | superseded
    carried_over: Mapped[Optional[bool]] = mapped_column(nullable=True)


class Prediction(Base):
    __tablename__ = "predictions"
    activity_id: Mapped[str] = mapped_column(ForeignKey("activities.id"), primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)   # projects.id
    delay_probability: Mapped[float]
    expected_delay_days: Mapped[float]
    downstream_count: Mapped[int]
    risk_score: Mapped[float]
    risk_level: Mapped[str] = mapped_column(String(10))
    factors_json: Mapped[str] = mapped_column(Text)
    model_version: Mapped[str] = mapped_column(String(80))
    computed_at: Mapped[str] = mapped_column(String(32))


class Notification(Base):
    """An in-app message to one person ("a plan is waiting for your approval", "submit your day report")."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)
    username: Mapped[str] = mapped_column(String(80), index=True)        # recipient
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    link: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)   # screen and query, e.g. "Day plans?plan=4"
    dedupe_key: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)
    read_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class Hindrance(Base):
    """Hindrance register: something that stopped or slowed work on site, who it is attributable to and for how long
    (the record an extension-of-time claim is built on)."""
    __tablename__ = "hindrances"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(index=True)
    activity_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)   # null = whole site
    category: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text)
    responsible: Mapped[str] = mapped_column(String(40))     # client | contractor | third_party | force_majeure
    start_date: Mapped[str] = mapped_column(String(10))
    end_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)      # null = still open
    impact: Mapped[str] = mapped_column(String(20), default="stopped")             # stopped | slowed
    status: Mapped[str] = mapped_column(String(20), default="open")                # open | closed
    reported_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)
    closed_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    closed_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    resolution: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    report_id: Mapped[Optional[int]] = mapped_column(nullable=True)               # the day-report item it came from


class ProjectHoliday(Base):
    """A day or period without site work in one project (public holiday, monsoon stop, site closure)."""
    __tablename__ = "project_holidays"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(index=True)
    start_date: Mapped[str] = mapped_column(String(10))
    end_date: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20), default="holiday")   # holiday | season | closure
    created_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)


class Photo(Base):
    """A site photo as evidence for an activity on a day."""
    __tablename__ = "photos"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(index=True)
    activity_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True)
    work_date: Mapped[str] = mapped_column(String(10), index=True)
    caption: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    filename: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64))
    stored_path: Mapped[str] = mapped_column(Text)
    thumb_path: Mapped[str] = mapped_column(Text)
    width: Mapped[Optional[int]] = mapped_column(nullable=True)
    height: Mapped[Optional[int]] = mapped_column(nullable=True)
    taken_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)     # from the camera (EXIF)
    latitude: Mapped[Optional[float]] = mapped_column(nullable=True)
    longitude: Mapped[Optional[float]] = mapped_column(nullable=True)
    uploaded_by: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)


class StoredFile(Base):
    """An uploaded file or photo kept in the database (FILE_STORE=db), for hosts whose disk is wiped on restart."""
    __tablename__ = "stored_files"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    content_type: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    size: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[str] = mapped_column(String(32), default=utcnow)


@event.listens_for(Base, "before_insert", propagate=True)
@event.listens_for(Base, "before_update", propagate=True)
def _fit_text_to_columns(mapper, connection, target) -> None:
    """PostgreSQL refuses text longer than its column (SQLite silently keeps it): trim it instead of failing
    (a long unit or stage written by the model must not stop a report from being saved). Keys are never trimmed."""
    for column in mapper.columns:
        length = getattr(column.type, "length", None)
        value = getattr(target, column.key, None)
        if length and not column.primary_key and isinstance(value, str) and len(value) > length:
            setattr(target, column.key, value[:length])


# ---------------------------------------------------------------------------
# Engine management (reconfigurable so tests can point at a temporary DB)
# ---------------------------------------------------------------------------
engine: Engine = None  # type: ignore[assignment]


def configure(url: str | None = None) -> Engine:
    global engine
    if engine is not None:
        engine.dispose()
    url = url or settings.database_url
    for plain in ("postgres://", "postgresql://"):   # the form hosting dashboards copy; SQLAlchemy needs the driver named
        if url.startswith(plain):
            url = "postgresql+psycopg://" + url[len(plain):]
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})
    else:   # a hosted PostgreSQL (e.g. Neon) suspends when idle: test connections before use
        # prepare_threshold=None: works through connection poolers such as Neon's pooled address
        engine = create_engine(url, pool_pre_ping=True, pool_recycle=280, pool_size=5, max_overflow=5,
                               connect_args={"prepare_threshold": None} if "+psycopg" in url else {})
    return engine


@contextmanager
def session() -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as s:
        yield s


def _add_missing_columns() -> None:
    """Tiny forward-only migration: add nullable columns that exist in the
    models but not in an older database. (Use Alembic for anything more.)"""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in have:
                    continue
                ddl_type = column.type.compile(dialect=engine.dialect)
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {ddl_type}'))


VIEWS = {
    # Power BI / reporting views. Kept dialect-neutral.
    "v_activity_progress": """
        SELECT a.id AS activity_id, a.name, a.planned AS planned_progress, a.actual AS actual_progress,
               a.actual - a.planned AS variance_pp, a.predecessor, a.planned_start, a.planned_finish, a.duration_days,
               a.total_quantity, a.unit, a.actual * a.total_quantity / 100.0 AS actual_quantity
        FROM activities a""",
    "v_report_pipeline": """
        SELECT r.id AS report_id, r.activity_id, r.progress, r.quantity_done, r.quantity_unit, r.reporting_date, r.status,
               r.source, r.match_score, r.match_method, r.match_status, r.model, r.job_id, r.created_at
        FROM reports r""",
    "v_risk": """
        SELECT p.activity_id, a.name, a.planned AS planned_progress, a.actual AS actual_progress,
               p.delay_probability, p.expected_delay_days, p.downstream_count, p.risk_score, p.risk_level,
               p.model_version, p.computed_at
        FROM predictions p JOIN activities a ON a.id = p.activity_id""",
    "v_day_plan": """
        SELECT t.work_date, t.activity_id, t.activity_name, t.target, t.unit, t.cumulative_target, t.cumulative_percent,
               t.day_number, t.days_total, t.assignee, t.status AS task_status, t.carried_over,
               p.id AS plan_id, p.kind AS plan_kind, p.status AS plan_status
        FROM plan_tasks t JOIN work_plans p ON p.id = t.plan_id""",
}


def _create_views() -> None:
    with engine.begin() as conn:
        for name, sql in VIEWS.items():
            if engine.dialect.name == "postgresql":
                conn.execute(text(f"CREATE OR REPLACE VIEW {name} AS {sql}"))
            else:
                conn.execute(text(f"DROP VIEW IF EXISTS {name}"))
                conn.execute(text(f"CREATE VIEW {name} AS {sql}"))


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
        return digest.hex() == digest_hex
    except (ValueError, TypeError):
        return False


DEMO_USERS = [
    ("admin", "Admin", "admin", "admin123"),
    ("manager", "Project Manager", "manager", "manager123"),
    ("engineer", "Site Engineer", "engineer", "engineer123"),
    ("viewer", "Viewer", "viewer", "viewer123"),
]

SAMPLE_SCHEDULE = ROOT / "data" / "samples" / "schedule.csv"


def _float_or_none(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


_CODE_STOP = {"the", "of", "and", "for", "on", "to", "in", "at", "a", "an", "project", "plan", "from", "dpr", "pdf", "km"}


def make_project_code(name: str, taken: set[str]) -> str:
    """Short unique code from a project name: 'Demwe - Brahmakund Section on NH 13' -> NH13."""
    road = re.search(r"\b(NH|SH|MDR|ODR)\s*-?\s*(\d+[A-Z]?)\b", name or "", re.I)
    if road:
        base = (road.group(1) + road.group(2)).upper()
    else:
        words = [w for w in re.findall(r"[A-Za-z]+", name or "") if w.lower() not in _CODE_STOP]
        number = re.search(r"\d+", name or "")
        base = "".join(w[0] for w in words[:3]).upper() + (number.group(0)[:3] if number else "")
    base = (base or "PRJ")[:8]
    code, n = base, 2
    while code in taken:
        code, n = f"{base[:6]}{n}", n + 1
    return code


def _demo_project(s: Session) -> Project:
    demo = s.scalar(select(Project).order_by(Project.id).limit(1))
    if demo is None:
        demo = Project(code="DEMO", name="Riverside Infrastructure (demo)", id_prefix="", client="Synthetic demo data",
                       days_per_week=6, created_by="system", created_at=utcnow())
        s.add(demo)
        s.flush()
        for username in s.scalars(select(User.username).where(User.role != "admin")):
            s.add(ProjectMember(project_id=demo.id, username=username, added_by="system", added_at=utcnow()))
    return demo


def _prefix_plan_ids(s: Session, plan: "WorkPlan", data: dict, prefix: str, mapping: Optional[dict[str, str]] = None) -> None:
    """Give a plan's items its project's ID prefix (W01 -> NH13-W01) so IDs never clash between projects."""
    if mapping is None:
        mapping = {i["id"]: prefix + i["id"] for i in data["items"] if not i["id"].startswith(prefix)}
    for item in data["items"]:
        item["id"] = mapping.get(item["id"], item["id"])
        item["predecessors"] = [mapping.get(p, p) for p in item.get("predecessors", [])]
    plan.items_json = json.dumps(data)
    if plan.risk_json:
        risk = json.loads(plan.risk_json)
        for row in risk.get("activities", []):
            row["activity_id"] = mapping.get(row["activity_id"], row["activity_id"])
        risk.get("summary", {})["critical_path"] = [mapping.get(a, a) for a in risk.get("summary", {}).get("critical_path", [])]
        plan.risk_json = json.dumps(risk)
    for task in s.scalars(select(PlanTask).where(PlanTask.plan_id == plan.id)):
        task.activity_id = mapping.get(task.activity_id, task.activity_id)


def _assign_projects(s: Session, demo: Project) -> None:
    """One-time move of data created before projects existed (only rows without a project are touched).
    Each plan made from a DPR becomes its own project; everything else follows its plan, report or activity."""
    taken = set(s.scalars(select(Project.code)))
    people = list(s.scalars(select(User.username).where(User.role != "admin")))
    plan_project: dict[int, int] = {}
    for plan in s.scalars(select(WorkPlan).order_by(WorkPlan.id)):
        if plan.project_id is None:
            if plan.kind == "baseline":
                data = json.loads(plan.items_json)
                meta = data.get("meta", {})
                name = meta.get("project_name") or re.sub(r"\.(pdf|docx?|txt)$", "", re.sub(r"^Plan from ", "", plan.title),
                                                          flags=re.I).replace("_", " ").strip()
                code = make_project_code(name, taken)
                taken.add(code)
                project = Project(code=code, name=name[:200], id_prefix=f"{code}-", completion_date=meta.get("completion_date"),
                                  days_per_week=plan.days_per_week, created_by=plan.created_by, created_at=plan.created_at)
                s.add(project)
                s.flush()
                s.add_all(ProjectMember(project_id=project.id, username=u, added_by="system", added_at=utcnow()) for u in people)
                plan.project_id = project.id
                if plan.status == "draft":
                    _prefix_plan_ids(s, plan, data, project.id_prefix)
            else:
                plan.project_id = plan_project.get(plan.based_on) or demo.id
        plan_project[plan.id] = plan.project_id
    owner: dict[str, int] = {}
    for plan in s.scalars(select(WorkPlan).where(WorkPlan.kind == "baseline", WorkPlan.status.in_(("approved", "superseded")))
                          .order_by(WorkPlan.id)):
        for item in json.loads(plan.items_json)["items"]:
            owner[item["id"]] = plan.project_id
    for activity in s.scalars(select(Activity).where(Activity.project_id.is_(None))):
        activity.project_id = owner.get(activity.id, demo.id)
    s.flush()
    activity_project = dict(s.execute(select(Activity.id, Activity.project_id)).all())
    for report in s.scalars(select(Report).where(Report.project_id.is_(None))):
        report.project_id = activity_project.get(report.activity_id, demo.id)
    s.flush()
    report_project = dict(s.execute(select(Report.id, Report.project_id)).all())
    job_plan = {p.job_id: p.project_id for p in s.scalars(select(WorkPlan).where(WorkPlan.job_id.is_not(None)))}
    for job in s.scalars(select(AnalysisJob).where(AnalysisJob.project_id.is_(None))):
        created = json.loads(job.result_json).get("created_reports", []) if job.result_json else []
        job.project_id = job_plan.get(job.id) or next((report_project[c["report_id"]] for c in created
                                                      if c.get("report_id") in report_project), demo.id)
    for version in s.scalars(select(BaselineVersion).where(BaselineVersion.project_id.is_(None))):
        found = re.search(r"Plan #(\d+)", version.filename or "")
        version.project_id = plan_project.get(int(found.group(1))) if found else None
        version.project_id = version.project_id or demo.id
    for entry in s.scalars(select(Audit).where(Audit.project_id.is_(None))):
        found = re.search(r"\bplan (\d+)", entry.details or "")
        entry.project_id = (report_project.get(entry.report_id) if entry.report_id else None) or \
            (plan_project.get(int(found.group(1))) if found else None) or demo.id
    s.execute(Prediction.__table__.delete().where(Prediction.project_id.is_(None)))   # recomputed on demand


def _prefix_project_activities(s: Session) -> None:
    """Activities approved before projects existed keep IDs like W01; inside a project with a code they become
    NH13-W01, everywhere the ID is used (reports, plan tasks, plans, links). Runs until nothing is left to rename."""
    for project in s.scalars(select(Project).where(Project.id_prefix != "")):
        prefix = project.id_prefix
        taken = set(s.scalars(select(Activity.id)))
        mapping = {a: prefix + a for a in s.scalars(select(Activity.id).where(Activity.project_id == project.id))
                   if not a.startswith(prefix) and prefix + a not in taken}
        if not mapping:
            continue
        for old_id, new_id in mapping.items():
            for table, column in (("activities", "id"), ("reports", "activity_id"), ("plan_tasks", "activity_id")):
                if table == "plan_tasks":   # only this project's plans
                    s.execute(text("UPDATE plan_tasks SET activity_id = :new WHERE activity_id = :old AND plan_id IN "
                                   "(SELECT id FROM work_plans WHERE project_id = :project)"),
                              {"new": new_id, "old": old_id, "project": project.id})
                else:
                    s.execute(text(f"UPDATE {table} SET {column} = :new WHERE {column} = :old"), {"new": new_id, "old": old_id})
        s.execute(Prediction.__table__.delete().where(Prediction.project_id == project.id))
        s.expire_all()
        for activity in s.scalars(select(Activity).where(Activity.project_id == project.id)):
            activity.predecessor = ";".join(mapping.get(p, p) for p in activity.predecessors)
        for plan in s.scalars(select(WorkPlan).where(WorkPlan.project_id == project.id)):
            data = json.loads(plan.items_json)
            _prefix_plan_ids(s, plan, data, prefix, {k: v for k, v in mapping.items()})
        s.flush()


def seed() -> None:
    with session() as s:
        if not s.scalar(select(User.id).limit(1)):
            for username, name, role, password in DEMO_USERS:
                s.add(User(username=username, display_name=name, role=role, password_hash=hash_password(password)))
            s.flush()
        demo = _demo_project(s)
        sample = {r["activity_id"]: r for r in csv.DictReader(SAMPLE_SCHEDULE.read_text(encoding="utf-8-sig").splitlines())}
        if not s.scalar(select(Activity.id).limit(1)):
            for row in sample.values():
                s.add(Activity(
                    project_id=demo.id, id=row["activity_id"], name=row["name"], planned=float(row["planned_progress"]),
                    actual=float(row["actual_progress"]), predecessor=row.get("predecessor", "") or "",
                    planned_start=row.get("planned_start") or None, planned_finish=row.get("planned_finish") or None,
                    duration_days=_float_or_none(row.get("duration_days")), wbs=row.get("wbs") or None,
                    total_quantity=_float_or_none(row.get("total_quantity")), unit=row.get("unit") or None,
                ))
            s.flush()
            s.add(Report(project_id=demo.id, activity_id="A102",
                         text="Block A foundation concrete is now 60% complete. Rain interrupted the pour.",
                         progress=60, reporting_date="2026-10-01", source="Demo fixture", match_status="manual",
                         created_at=utcnow()))
        else:
            # Backfill fields that databases created by older versions do not have yet (never overwrite values).
            for activity in s.scalars(select(Activity)):
                row = sample.get(activity.id)
                if not row or row["name"] != activity.name:
                    continue
                activity.planned_start = activity.planned_start or row.get("planned_start") or None
                activity.planned_finish = activity.planned_finish or row.get("planned_finish") or None
                if activity.duration_days is None:
                    activity.duration_days = _float_or_none(row.get("duration_days"))
                if activity.total_quantity is None and row.get("total_quantity"):
                    activity.total_quantity = _float_or_none(row.get("total_quantity"))
                    activity.unit = activity.unit or row.get("unit") or None
        s.flush()
        _assign_projects(s, demo)
        s.flush()
        _prefix_project_activities(s)
        s.commit()


def recover_interrupted_jobs() -> None:
    """One computer: a restart loses the jobs that were running. With a remote AI reader they are still being
    worked on (or wait for it), so nothing is touched."""
    if settings.ai_worker == "remote":
        return
    with session() as s:
        for job in s.scalars(select(AnalysisJob).where(AnalysisJob.status.in_(["queued", "running"]))):
            job.status = "failed"
            job.error = "Interrupted by a server restart. Upload the file again to re-run the analysis."
            job.finished_at = utcnow()
        s.commit()


def secure_admin() -> None:
    """Public server (DEMO_MODE=false): the admin's well-known demo password is replaced by ADMIN_PASSWORD at start."""
    if settings.demo_mode or not settings.admin_password:
        return
    with session() as s:
        admin = s.scalar(select(User).where(User.username == "admin"))
        if admin and verify_password("admin123", admin.password_hash):
            admin.password_hash = hash_password(settings.admin_password)
            s.commit()


def is_demo_password(username: str, password: str) -> bool:
    return any(u == username and p == password for u, _, _, p in DEMO_USERS)


def init() -> None:
    if engine is None:
        configure()
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _create_views()
    seed()
    secure_admin()
    recover_interrupted_jobs()


configure()
