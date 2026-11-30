"""Day-wise work planning: DPR -> draft plan -> manager approval -> engineer day reports -> verification -> re-plan.

The local model only *reads* documents (work items, quantities, stated durations, output rates and sequence).
Everything below is deterministic and explainable, so a manager can check every number:
working-day calendar, durations, default sequence, CPM dates, daily targets, plan risk checks,
verification of a day's report against that day's targets, and re-planning from approved progress.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

import networkx as nx
from sqlalchemy import func, select

from app import db, quantities, schedules
from app.db import Activity, AnalysisJob, Audit, PlanTask, Project, ProjectMember, Report, User, WorkPlan, utcnow

DEFAULT_WORKDAYS = 10            # an item with neither a duration nor an output rate
MONTH_WEEKS = 52 / 12
MET_RATIO, AHEAD_RATIO = 0.95, 1.2
CATEGORY_RANK = {"site_preparation": 0, "earthworks": 1, "foundation": 2, "drainage": 2, "utility": 2,
                 "structure": 3, "road": 3, "finishing": 4, "landscape": 5}
VERDICT_LABEL = {"met": "Target met", "ahead": "Ahead of target", "partial": "Partly done", "no_progress": "No progress",
                 "not_reported": "Not reported", "unplanned": "Not in today's plan"}
LIVE_STATUSES = ("approved", "superseded")
_STOP = {"the", "of", "and", "for", "to", "in", "on", "at", "a", "an", "work", "works", "with"}


class PlanError(ValueError):
    """A plan cannot be built or changed (message is shown to the user)."""


def today() -> date:
    """Separate function so tests can fix the date."""
    return date.today()


# ---------------------------------------------------------------------------
# Working-day calendar
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Calendar:
    days_per_week: int = 6       # 5 = Mon-Fri, 6 = Mon-Sat (usual on Indian sites), 7 = every day
    closed: frozenset = frozenset()   # holidays, monsoon stops and site closures of the project

    def __post_init__(self):
        if self.days_per_week not in (5, 6, 7):
            raise PlanError("Working days per week must be 5, 6 or 7")

    def is_workday(self, d: date) -> bool:
        return d.weekday() < self.days_per_week and d not in self.closed

    def on_or_after(self, d: date) -> date:
        while not self.is_workday(d):
            d += timedelta(days=1)
        return d

    def after(self, d: date) -> date:
        return self.on_or_after(d + timedelta(days=1))

    def days(self, start: date, count: int) -> list[date]:
        out, d = [], self.on_or_after(start)
        while len(out) < count:
            out.append(d)
            d = self.after(d)
        return out

    def count(self, start: date, end: date) -> int:
        """Working days in [start, end]."""
        full_weeks, rest = divmod((end - start).days + 1, 7) if end >= start else (0, 0)
        weekly = full_weeks * self.days_per_week + sum((start + timedelta(days=full_weeks * 7 + i)).weekday() < self.days_per_week
                                                       for i in range(rest))
        return weekly - sum(1 for d in self.closed if start <= d <= end and d.weekday() < self.days_per_week)

    def to_workdays(self, value: float, unit: str | None) -> int:
        factor = {"weeks": self.days_per_week, "months": MONTH_WEEKS * self.days_per_week}.get(unit or "days", 1)
        return max(1, math.ceil(value * factor - 1e-9))


def closed_days(project_id: Optional[int]) -> frozenset:
    """Every non-working date of the project (holidays, seasons, closures)."""
    if project_id is None or db.engine is None:
        return frozenset()
    from app.db import ProjectHoliday

    days: set[date] = set()
    with db.session() as s:
        for h in s.scalars(select(ProjectHoliday).where(ProjectHoliday.project_id == project_id)):
            d, end = date.fromisoformat(h.start_date), date.fromisoformat(h.end_date)
            while d <= end:
                days.add(d)
                d += timedelta(days=1)
    return frozenset(days)


def project_calendar(project_id: Optional[int], days_per_week: int) -> Calendar:
    return Calendar(int(days_per_week), closed_days(project_id))


# ---------------------------------------------------------------------------
# Work items (the editable part of a plan)
# ---------------------------------------------------------------------------
def whole_units(quantity: Optional[float], unit: Optional[str], duration: Optional[float]) -> bool:
    """A few whole units over many days (1 culvert in 30 days) cannot be tracked per day as a quantity."""
    return unit == "nos" and bool(quantity) and bool(duration) and float(quantity) < float(duration)


def measure(item: dict[str, Any]) -> tuple[float, str, bool]:
    """(total, unit, by_quantity). Items without a quantity, or counted in a few whole units, are planned in percent."""
    if item.get("total_quantity") and item.get("unit") and \
            not whole_units(item["total_quantity"], item["unit"], item.get("duration_days")):
        return float(item["total_quantity"]), item["unit"], True
    return 100.0, "%", False


def _tokens(name: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in _STOP}


def _find_item(reference: str, items: list[dict[str, Any]], exclude: dict[str, Any]) -> Optional[dict[str, Any]]:
    wanted, best, best_score = _tokens(reference), None, 0.0
    for item in items:
        if item is exclude:
            continue
        have = _tokens(item["name"])
        if not wanted or not have:
            continue
        score = len(wanted & have) / len(wanted | have)
        if reference.lower() in item["name"].lower() or item["name"].lower() in reference.lower():
            score = max(score, 0.9)
        if score > best_score:
            best, best_score = item, score
    return best if best_score >= 0.5 else None


def _break_cycles(items: list[dict[str, Any]], notes: list[str]) -> None:
    by_id = {i["id"]: i for i in items}
    graph = nx.DiGraph()
    graph.add_nodes_from(by_id)
    graph.add_edges_from((p, i["id"]) for i in items for p in i["predecessors"] if p in by_id)
    while True:
        try:
            cycle = nx.find_cycle(graph)
        except nx.NetworkXNoCycle:
            return
        u, v = next(((u, v) for u, v, *_ in cycle if "sequence_assumed" in by_id[v]["flags"]), cycle[-1][:2])
        graph.remove_edge(u, v)
        by_id[v]["predecessors"].remove(u)
        notes.append(f"Removed the link {by_id[u]['name']} → {by_id[v]['name']} because it made the sequence circular.")


# Typical output of ONE crew per working day (indicative values for Indian road and building works). Used only when
# the DPR states neither a daily output nor a duration; such durations are flagged "estimated" for the manager to
# confirm the crews. First match wins: a keyword in the item name AND the same unit.
PRODUCTIVITY_NORMS: list[tuple[tuple[str, ...], str, float]] = [
    (("clearing", "grubbing", "jungle"), "m2", 2000),
    (("excavat", "earthwork", "earth work", "cutting"), "m3", 250),
    (("embankment", "filling", "backfill", "subgrade", "sub-grade"), "m3", 300),
    (("granular sub", "gsb", "sub-base", "sub base"), "m3", 200),
    (("granular sub", "gsb", "sub-base", "sub base"), "m2", 1000),
    (("wet mix", "wmm", "water bound", "wbm", "base course"), "m3", 180),
    (("wet mix", "wmm", "water bound", "wbm", "base course"), "m2", 900),
    (("prime coat", "tack coat"), "m2", 6000),
    (("bituminous", "asphalt", "dbm", "sdbc", "premix", "seal coat"), "m2", 1500),
    (("bituminous", "asphalt", "dbm", "sdbc", "premix"), "m3", 120),
    (("bituminous", "asphalt", "dbm", "bm", "bc"), "t", 250),
    (("pcc", "plain cement concrete", "lean concrete", "levelling course"), "m3", 30),
    (("gabion",), "m3", 25),
    (("gabion",), "m", 15),
    (("breast wall", "retaining wall", "toe wall", "wing wall", "parapet", "reinforced earth", "re wall", "wall"), "m3", 10),
    (("breast wall", "retaining wall", "toe wall", "wing wall", "parapet", "reinforced earth", "re wall", "wall"), "m", 12),
    (("approach slab", "slab"), "m3", 20),
    (("approach slab", "slab"), "m2", 40),
    (("rcc", "reinforced cement concrete", "concrete"), "m3", 25),
    (("reinforcement", "steel", "tmt", "rebar"), "t", 2),
    (("reinforcement", "steel", "tmt", "rebar"), "kg", 2000),
    (("brick", "masonry", "stone"), "m3", 8),
    (("plaster",), "m2", 60),
    (("paint",), "m2", 150),
    (("tile", "flooring"), "m2", 40),
    (("formwork", "shuttering"), "m2", 60),
    (("drain",), "m", 30),
    (("pipe", "culvert"), "m", 40),
    (("kerb",), "m", 80),
    (("crash barrier", "railing", "guard rail", "fencing", "fence"), "m", 50),
    (("road marking", "marking", "thermoplastic"), "m2", 400),
    (("road marking", "marking"), "m", 1500),
    (("tree", "plant", "sapling"), "nos", 60),
    (("sign", "board", "delineator", "km stone", "stone post"), "nos", 15),
]
_NORM_PATTERNS = [(tuple(re.compile(r"(?<![a-z])" + re.escape(k)) for k in keys), unit, output)
                  for keys, unit, output in PRODUCTIVITY_NORMS]


def productivity_norm(name: str, unit: Optional[str]) -> Optional[float]:
    """Typical one-crew output per working day for this kind of work in this unit, or None."""
    found = norm_for(name, unit)
    return found[0] if found and found[1] == unit else None


def norm_for(name: str, unit: Optional[str]) -> Optional[tuple[float, str]]:
    """(output per day, norm unit) for this kind of work; the unit may differ but must convert (18.5 km -> m)."""
    text = name.lower()
    convertible = None
    for patterns, norm_unit, output in _NORM_PATTERNS:
        if not unit or not any(p.search(text) for p in patterns):
            continue
        if unit == norm_unit:
            return output, norm_unit
        if convertible is None and quantities.convert(1, unit, norm_unit) is not None:
            convertible = (output, norm_unit)
    return convertible


# Work that belongs to preparing the DPR, not to building the project (seen in a real road DPR: traffic counts).
_NOT_SITE_WORK = re.compile(r"\b(surveys?|investigations?|stud(y|ies)|analysis|traffic (volume )?counts?|volume counts?|"
                            r"data collection|consultan\w*|feasibility|design of|preparation of)\b", re.I)
_TIME_UNITS = {"day": "days", "days": "days", "week": "weeks", "weeks": "weeks", "month": "months", "months": "months"}


_SEQUENCE_WORDS = re.compile(r"\b(after|following|on completion|upon completion|completion of|once|prior to|before|"
                             r"followed by|preceded by|subsequent)\b", re.I)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def ground_sequence(items: list[dict[str, Any]], source_text: str) -> list[str]:
    """A 4B model sometimes 'helpfully' adds a sequence the DPR never states. Keep `start_after` only when the
    item's own line (or the line under it, if that is not another item) contains a sequence word."""
    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    squashed = [_squash(line) for line in lines]
    keys = {id(item): _squash(item["name"])[:24] for item in items}

    def stated_near(index: int) -> bool:
        window = [lines[index]]
        if index + 1 < len(lines) and not any(k in squashed[index + 1] for k in keys.values()):
            window.append(lines[index + 1])
        return bool(_SEQUENCE_WORDS.search(" ".join(window)))

    notes = []
    for item in items:
        if not item.get("start_after"):
            continue
        full = _squash(item["name"])
        found = [i for i, line in enumerate(squashed) if full in line] or \
                [i for i, line in enumerate(squashed) if keys[id(item)] in line]
        if not found:
            continue   # the item cannot be located in the text: keep what was read
        if not any(stated_near(i) for i in found):   # an item may be mentioned twice (description + BOQ)
            notes.append(f"{item['name']}: the model gave a start sequence ({', '.join(item['start_after'])}) that is not "
                         "written in the DPR, so the usual construction order is used instead.")
            item["start_after"] = []
    return notes


def items_from_dpr(extraction: dict[str, Any], cal: Calendar) -> tuple[list[dict[str, Any]], list[str]]:
    """Turn the model's DPR reading into plan items. Durations come from (1) quantity ÷ stated daily output,
    (2) the stated duration, or (3) DEFAULT_WORKDAYS, flagged as assumed."""
    notes: list[str] = []
    items: list[dict[str, Any]] = []
    left_out = [raw["name"] for raw in extraction.get("items", []) if _NOT_SITE_WORK.search(raw["name"])]
    if left_out:
        notes.append(f"Left out {len(left_out)} item(s) that are surveys or studies for preparing the DPR, not site work: "
                     f"{', '.join(left_out[:8])}{' …' if len(left_out) > 8 else ''}. Add them in the editor if they are needed.")
    for raw in extraction.get("items", []):
        name = raw["name"]
        if name in left_out:
            continue
        raw = dict(raw)
        unit = quantities.normalize_unit(raw.get("unit")) if raw.get("unit") else None
        if unit in _TIME_UNITS and raw.get("quantity"):   # "7 days" is a duration, not a quantity of work
            raw.setdefault("duration_value", None)
            raw["duration_value"] = raw["duration_value"] or raw["quantity"]
            raw["duration_unit"] = raw.get("duration_unit") or _TIME_UNITS[unit]
            raw["quantity"], unit = None, None
        if unit in ("%", "percent", "per cent", "lump sum", "ls", "l.s", "job"):
            raw["quantity"], unit = None, None
        quantity = raw.get("quantity") if unit else None
        if raw.get("quantity") and not unit:
            notes.append(f"{name}: quantity {quantities.fmt(raw['quantity'])} has no recognised unit, so it is planned in % instead.")
        flags: list[str] = []
        stated = cal.to_workdays(raw["duration_value"], raw.get("duration_unit")) if raw.get("duration_value") else None
        duration = stated
        if raw.get("daily_rate") and quantity:
            from_rate = max(1, math.ceil(quantity / raw["daily_rate"] - 1e-9))
            if stated and abs(stated - from_rate) > max(1, 0.2 * stated):
                notes.append(f"{name}: the stated duration ({stated} working days) differs from quantity ÷ daily output "
                             f"({from_rate} days); the daily output was used.")
            duration = from_rate
        found = norm_for(name, unit) if not duration and quantity else None
        norm = norm_unit = None
        if found:
            norm, norm_unit = found
            duration = max(1, math.ceil(quantities.convert(quantity, unit, norm_unit) / norm - 1e-9))
            flags.append("duration_estimated")
        if not duration:
            duration = DEFAULT_WORKDAYS
            flags.append("duration_assumed")
        item = {"id": f"W{len(items) + 1:02d}", "name": name, "category": raw.get("category") or "other",
                "total_quantity": quantity, "unit": unit if quantity else None, "done": 0.0, "duration_days": duration,
                "predecessors": [], "start_after": raw.get("start_after", []), "assignee": None, "flags": flags,
                "evidence": raw.get("evidence", ""), "needs_review": bool(raw.get("needs_review"))}
        if norm:
            item["norm"], item["norm_unit"] = norm, norm_unit
        item["rate"] = round(measure(item)[0] / duration, 4)
        items.append(item)
    for item in items:
        for reference in item.pop("start_after"):
            found = _find_item(reference, items, item)
            if found and found["id"] not in item["predecessors"]:
                item["predecessors"].append(found["id"])
            elif not found:
                notes.append(f"{item['name']}: '{reference}' is not one of the work items; link it by hand if needed.")
    ranks = sorted({CATEGORY_RANK[i["category"]] for i in items if i["category"] in CATEGORY_RANK})
    for item in items:
        rank = CATEGORY_RANK.get(item["category"])
        lower = [r for r in ranks if rank is not None and r < rank]
        if item["predecessors"] or not lower:
            continue
        item["predecessors"] = [o["id"] for o in items if CATEGORY_RANK.get(o["category"]) == max(lower)]
        item["flags"].append("sequence_assumed")
    _break_cycles(items, notes)
    return items, notes


def clean_items(items: list[dict[str, Any]], previous: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Validate items edited by a manager. Edited durations / links lose their 'assumed' flag."""
    before = {i["id"]: i for i in previous or []}
    cleaned, ids = [], set()
    for raw in items:
        item_id = str(raw.get("id") or "").strip() or f"W{len(cleaned) + 1:02d}"
        while item_id in ids:
            item_id += "b"
        name = str(raw.get("name") or "").strip()
        if not name:
            raise PlanError("Every work item needs a name")
        unit = quantities.normalize_unit(raw.get("unit")) if raw.get("unit") else None
        quantity = raw.get("total_quantity")
        try:
            quantity = float(quantity) if quantity not in (None, "") else None
        except (TypeError, ValueError):
            raise PlanError(f"{name}: the quantity must be a number")
        if quantity is not None and not math.isfinite(quantity):
            raise PlanError(f"{name}: the quantity must be a number")
        if quantity is not None and (quantity <= 0 or not unit):
            raise PlanError(f"{name}: a quantity must be positive and have a unit (m, m2, m3, nos …)")
        try:
            duration = int(raw.get("duration_days"))
        except (TypeError, ValueError):
            raise PlanError(f"{name}: duration must be a whole number of working days")
        if not 1 <= duration <= 2000:
            raise PlanError(f"{name}: duration must be between 1 and 2000 working days")
        old = before.get(item_id, {})
        flags = [f for f in old.get("flags", raw.get("flags", [])) if
                 not (f in ("duration_assumed", "duration_estimated") and old and duration != old.get("duration_days")) and
                 not (f == "sequence_assumed" and old and sorted(raw.get("predecessors") or []) != sorted(old.get("predecessors") or []))]
        item = {**old, "id": item_id, "name": name[:200], "category": raw.get("category") or old.get("category") or "other",
                "total_quantity": quantity if unit else None, "unit": unit if quantity else None,
                "done": float(old.get("done") or 0.0), "duration_days": duration,
                "predecessors": [str(p) for p in raw.get("predecessors") or []],
                "assignee": raw.get("assignee") or None, "flags": flags}
        total, _, _ = measure(item)
        item["done"] = min(item["done"], total)
        item["rate"] = round(max(total - item["done"], 0) / duration, 4)
        cleaned.append(item)
        ids.add(item_id)
    for item in cleaned:
        unknown = [p for p in item["predecessors"] if p not in ids]
        if unknown:
            raise PlanError(f"{item['name']}: unknown predecessor {', '.join(unknown)}")
    return cleaned


# ---------------------------------------------------------------------------
# Scheduling, daily targets, risk
# ---------------------------------------------------------------------------
def schedule(items: list[dict[str, Any]], start: date, cal: Calendar) -> dict[str, Any]:
    """CPM in working days from `start`: dates, float and the critical path."""
    if not items:
        raise PlanError("The plan has no work items")
    by_id = {i["id"]: i for i in items}
    graph = nx.DiGraph()
    graph.add_nodes_from(by_id)
    graph.add_edges_from((p, i["id"]) for i in items for p in i["predecessors"] if p in by_id)
    if not nx.is_directed_acyclic_graph(graph):
        raise PlanError("The work items have a circular sequence")
    order = list(nx.topological_sort(graph))
    es, ef = {}, {}
    for node in order:
        es[node] = max((ef[p] for p in graph.predecessors(node)), default=0)
        ef[node] = es[node] + int(by_id[node]["duration_days"])
    finish = max(ef.values())
    ls, lf = {}, {}
    for node in reversed(order):
        lf[node] = min((ls[s] for s in graph.successors(node)), default=finish)
        ls[node] = lf[node] - int(by_id[node]["duration_days"])
    days = cal.days(start, finish)
    activities = {n: {"es": es[n], "ef": ef[n], "float_days": ls[n] - es[n], "critical": ls[n] == es[n],
                      "dates": days[es[n]:ef[n]], "start": days[es[n]].isoformat(), "finish": days[ef[n] - 1].isoformat()}
                  for n in order}
    return {"activities": activities, "start": days[0], "finish": days[-1], "working_days": finish,
            "critical_path": [n for n in order if activities[n]["critical"]]}


def build_tasks(items: list[dict[str, Any]], sched: dict[str, Any]) -> list[dict[str, Any]]:
    """Spread each item's remaining work evenly over its working days (the last day takes the rounding remainder)."""
    tasks = []
    for item in items:
        info = sched["activities"][item["id"]]
        total, unit, _ = measure(item)
        cumulative = float(item.get("done") or 0.0)
        count = len(info["dates"])
        per_day = max(total - cumulative, 0) / count
        for number, day in enumerate(info["dates"], start=1):
            target = round(per_day, 2) if number < count else round(max(total - cumulative, 0), 2)
            cumulative = total if number == count else round(cumulative + target, 3)
            tasks.append({"work_date": day.isoformat(), "activity_id": item["id"], "activity_name": item["name"], "unit": unit,
                          "target": target, "cumulative_target": round(cumulative, 3),
                          "cumulative_percent": round(cumulative / total * 100, 2), "day_number": number, "days_total": count,
                          "assignee": item.get("assignee"), "carried_over": bool(item.get("carried_over"))})
    tasks.sort(key=lambda t: (t["work_date"], t["activity_id"]))
    return tasks


def _level(score: float) -> str:
    return "high" if score >= 50 else "medium" if score >= 25 else "low"


def assess(items: list[dict[str, Any]], sched: dict[str, Any], tasks: list[dict[str, Any]], cal: Calendar, *,
           completion_date: Optional[str] = None, previous_finish: Optional[str] = None,
           issues: Optional[dict[str, list[str]]] = None, model_risk: Optional[dict[str, dict]] = None,
           pace: Optional[dict[str, float]] = None) -> dict[str, Any]:
    """Rule-based plan checks (each reason is shown) plus the delay model where progress history exists."""
    per_day = Counter(t["work_date"] for t in tasks)
    average = statistics.mean(per_day.values()) if per_day else 0.0
    peak_limit = max(3, math.ceil(average * 1.5))
    rows = []
    for item in items:
        info = sched["activities"][item["id"]]
        total, unit, by_quantity = measure(item)
        score, reasons = 0.0, []
        if info["critical"]:
            score += 25
            reasons.append("On the critical path: a lost day here moves the finish date")
        if "duration_assumed" in item.get("flags", []):
            score += 15
            reasons.append(f"No duration or daily output in the DPR; {item['duration_days']} working days assumed")
        if "duration_estimated" in item.get("flags", []):
            score += 10
            reasons.append(f"Duration estimated from a typical one-crew output of {quantities.fmt(item.get('norm'))} {item.get('norm_unit') or unit}/day; "
                           "confirm the crews planned for it")
        if "sequence_assumed" in item.get("flags", []):
            score += 5
            reasons.append("Start sequence assumed from the usual construction order")
        if not by_quantity:
            score += 5
            reasons.append(f"Counted in whole units ({quantities.fmt(item['total_quantity'])} {item['unit']}), so daily progress "
                           "is checked as a percentage" if item.get("total_quantity")
                           else "No quantity, so daily progress can only be checked as a percentage")
        if item.get("behind"):
            score += 20
            reasons.append(f"Behind plan by {quantities.fmt(item['behind'])} {unit}; the shortfall is carried into this plan")
        achieved = (pace or {}).get(item["id"])
        if achieved and item["rate"] > achieved * 1.15:
            remaining = max(total - float(item.get("done") or 0), 0)
            extra = math.ceil(remaining / achieved - 1e-9) - int(item["duration_days"])
            score += 25
            reasons.append(f"Plan needs {quantities.fmt(item['rate'])} {unit}/day but the site has averaged "
                           f"{quantities.fmt(achieved)} {unit}/day (about {extra} more working days at that pace)")
        found_issues = (issues or {}).get(item["id"], [])
        if found_issues:
            score += 15
            reasons.append(f"Reported issue: {found_issues[-1][:140]}")
        model = (model_risk or {}).get(item["id"])
        if model and model.get("risk_score", 0) >= 25:
            score += round(0.4 * model["risk_score"])
            reasons.append(f"Delay model: {round(model['delay_probability'] * 100)}% chance of delay")
        if int(item["duration_days"]) > 30:
            score += 5
            reasons.append(f"Long activity ({item['duration_days']} working days): consider splitting it for daily tracking")
        busiest = max((per_day[d.isoformat()] for d in info["dates"]), default=0)
        if busiest >= peak_limit:
            score += 5
            reasons.append(f"Runs on a peak-workload day ({busiest} activities in parallel)")
        score = min(100.0, score)
        rows.append({"activity_id": item["id"], "name": item["name"], "score": score, "level": _level(score),
                     "reasons": reasons, "critical": info["critical"], "float_days": info["float_days"],
                     "start": info["start"], "finish": info["finish"], "duration_days": item["duration_days"],
                     "rate": item["rate"], "unit": unit, "assignee": item.get("assignee")})
    rows.sort(key=lambda r: (-r["score"], r["start"]))
    start, finish = sched["start"], sched["finish"]
    checks = []
    summary: dict[str, Any] = {
        "start": start.isoformat(), "finish": finish.isoformat(), "working_days": sched["working_days"],
        "calendar_days": (finish - start).days + 1, "days_per_week": cal.days_per_week,
        "critical_path": sched["critical_path"], "activities": len(items), "tasks": len(tasks),
        "levels": dict(Counter(r["level"] for r in rows)), "average_per_day": round(average, 1),
        "peak_days": [{"date": d, "activities": n} for d, n in sorted(per_day.items(), key=lambda x: (-x[1], x[0]))
                      if n >= peak_limit][:5],
    }
    closed = sorted(d for d in cal.closed if start <= d <= finish and d.weekday() < cal.days_per_week)
    if closed:   # holidays and closures that fall on what would be working days
        summary["closed_days"] = len(closed)
        checks.append({"level": "low", "text": f"{len(closed)} working day(s) in the plan period are holidays or site "
                                               f"closures (first: {closed[0]:%d %b %Y}); no work is planned on them."})
    if completion_date:
        late = (finish - date.fromisoformat(completion_date)).days
        summary["completion_date"] = completion_date
        if late > 0:
            checks.append({"level": "high", "text": f"The plan finishes on {finish:%d %b %Y}, {late} day(s) after the "
                                                    f"completion date in the DPR ({completion_date})."})
    if previous_finish:
        change = (finish - date.fromisoformat(previous_finish)).days
        summary["previous_finish"], summary["finish_change_days"] = previous_finish, change
        if change:
            checks.append({"level": "high" if change > 5 else "medium" if change > 0 else "low",
                           "text": f"The finish date moves {abs(change)} day(s) {'later' if change > 0 else 'earlier'} than the "
                                   f"approved plan ({previous_finish})."})
    if pace:
        slow = [{**i, "duration_days": math.ceil(max(measure(i)[0] - float(i.get("done") or 0), 0) / pace[i["id"]] - 1e-9) or 1}
                if pace.get(i["id"]) and i["rate"] > pace[i["id"]] else i for i in items]
        at_pace = schedule(slow, start, cal)["finish"]
        if at_pace > finish:
            summary["finish_at_current_pace"] = at_pace.isoformat()
            checks.append({"level": "medium", "text": f"At the output the site has achieved so far, the work would finish on "
                                                      f"{at_pace:%d %b %Y} instead of {finish:%d %b %Y}."})
    assumed = sum("duration_assumed" in i.get("flags", []) for i in items)
    if assumed:
        checks.append({"level": "medium", "text": f"{assumed} item(s) have an assumed duration of {DEFAULT_WORKDAYS} working "
                                                  "days. Check them before approving."})
    estimated = sum("duration_estimated" in i.get("flags", []) for i in items)
    if estimated:
        checks.append({"level": "medium", "text": f"{estimated} item(s) have a duration estimated from typical one-crew "
                                                  "outputs (no output or duration in the DPR). Confirm crews and outputs "
                                                  "before approving."})
    if summary["peak_days"]:
        peak = summary["peak_days"][0]
        checks.append({"level": "medium", "text": f"Busiest day: {peak['activities']} activities in parallel on "
                                                  f"{date.fromisoformat(peak['date']):%d %b %Y}. Confirm crews and equipment."})
    unassigned = sum(1 for i in items if not i.get("assignee"))
    if unassigned:
        checks.append({"level": "low", "text": f"{unassigned} item(s) have no engineer assigned yet."})
    return {"summary": summary, "activities": rows, "checks": checks,
            "method": "Rule-based plan checks (critical path, assumed durations, missing quantities, carried-over "
                      "shortfalls, achieved site output, reported issues, workload peaks) plus the delay model where "
                      "progress history exists. Scores: high ≥ 50, medium ≥ 25."}


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------
def _task_rows(plan_id: int, tasks: list[dict[str, Any]]) -> list[PlanTask]:
    return [PlanTask(plan_id=plan_id, status="planned", **t) for t in tasks]


def _engineers(project_id: Optional[int] = None) -> list[str]:
    """Engineers (all of them, or the ones on a project's team)."""
    with db.session() as s:
        query = select(User.username).where(User.role == "engineer")
        if project_id is not None:
            query = query.join(ProjectMember, ProjectMember.username == User.username).where(ProjectMember.project_id == project_id)
        return list(s.scalars(query.order_by(User.username)))


def _join_team(s, project_id: int, username: Optional[str], by: Optional[str]) -> None:
    """Assigning someone to a project's work puts them on its team."""
    if username and s.get(ProjectMember, (project_id, username)) is None:
        s.add(ProjectMember(project_id=project_id, username=username, added_by=by, added_at=utcnow()))


def live(project_id: Optional[int]) -> bool:
    """True once a manager has approved a plan for the project: it then runs on real calendar dates."""
    if db.engine is None or project_id is None:
        return False
    try:
        with db.session() as s:
            return s.scalar(select(WorkPlan.id).where(WorkPlan.project_id == project_id,
                                                      WorkPlan.status.in_(LIVE_STATUSES)).limit(1)) is not None
    except Exception:  # pragma: no cover - table missing in a very old database before init()
        return False


def project_name(project_id: Optional[int]) -> Optional[str]:
    with db.session() as s:
        project = s.get(Project, project_id) if project_id is not None else None
        return project.name if project else None


def _plan_in(s, plan_id: int, project_id: Optional[int]) -> WorkPlan:
    """The plan, if it belongs to the project (a plan of another project is 'not found', never shown)."""
    plan = s.get(WorkPlan, plan_id)
    if not plan or (project_id is not None and plan.project_id != project_id):
        raise LookupError("Plan not found")
    return plan


def _active_plan(s, project_id: int) -> Optional[WorkPlan]:
    return s.scalar(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.status == "approved")
                    .order_by(WorkPlan.id.desc()).limit(1))


def _valid_tasks(s, project_id: int, **filters) -> list[PlanTask]:
    """Tasks engineers work to: approved (or superseded, for past days) plans, minus superseded future tasks."""
    query = (select(PlanTask).join(WorkPlan, WorkPlan.id == PlanTask.plan_id)
             .where(WorkPlan.project_id == project_id, WorkPlan.status.in_(LIVE_STATUSES), PlanTask.status == "planned"))
    if "work_date" in filters:
        query = query.where(PlanTask.work_date == filters["work_date"])
    if "after" in filters:
        query = query.where(PlanTask.work_date > filters["after"])
    if "activity_id" in filters:
        query = query.where(PlanTask.activity_id == filters["activity_id"])
    return list(s.scalars(query.order_by(PlanTask.work_date, PlanTask.activity_id)))


def task_dict(t: PlanTask) -> dict[str, Any]:
    return {"id": t.id, "plan_id": t.plan_id, "work_date": t.work_date, "activity_id": t.activity_id,
            "activity_name": t.activity_name, "unit": t.unit, "target": t.target, "cumulative_target": t.cumulative_target,
            "cumulative_percent": t.cumulative_percent, "day_number": t.day_number, "days_total": t.days_total,
            "assignee": t.assignee, "status": t.status, "carried_over": bool(t.carried_over)}


# Sentences in a model summary that describe the document rather than the work ("no quantities are given …")
_NOT_SCOPE = re.compile(r"does not (contain|provide|include|specify|list|describe)|do not (contain|specify|provide)|"
                        r"\bno (\w+ ){0,3}(work items?|quantities|durations|daily outputs?|sequences?|construction)|"
                        r"not (explicitly )?(stated|provided|listed|specified|quantified|described)|text provided|"
                        r"executive summary|consultan|survey|investigation|traffic (volume|composition|counts?|variations?)|"
                        r"\bare (also )?(presented|provided|given|shown)\b|"
                        r"\bcount(s|ing)? (activities|stations?)|\bpcu\b|tollable|test data|soil characteri|design of", re.I)
_SCOPE_LEAD = re.compile(r"^(the (document|dpr|report|text|section)|it|this (document|section|report))( also)? "
                         r"(provides|describes|outlines|includes|covers|mentions|consists of|lists|presents|details)"
                         r"( an?| the)?\s+", re.I)


def scope_points(meta: dict[str, Any]) -> list[str]:
    """The DPR scope as short points: the model's points, or its summary split into sentences, without
    sentences about what the document lacks, without repeats, at most 8."""
    raw = [str(p).strip() for p in meta.get("scope_points") or [] if str(p).strip()]
    if not raw:
        raw = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z(\"'])", meta.get("summary") or "") if s.strip()]
    points, seen = [], set()
    for point in raw:
        if _NOT_SCOPE.search(point):
            continue
        point = _SCOPE_LEAD.sub("", point).strip()
        point = point[:1].upper() + point[1:]
        key = re.sub(r"[^a-z0-9]+", " ", point.lower()).strip()[:60]
        if len(point) >= 12 and key not in seen:
            seen.add(key)
            points.append(point)
    return points[:8]


def plan_dict(plan: WorkPlan, tasks: Iterable[PlanTask] | None = None) -> dict[str, Any]:
    data = json.loads(plan.items_json)
    risk = json.loads(plan.risk_json) if plan.risk_json else None
    if risk and plan.kind == "baseline":   # a plan from a DPR is a new project: no "vs the approved plan" comparison
        risk["summary"].pop("finish_change_days", None)
        risk["summary"].pop("previous_finish", None)
        risk["checks"] = [c for c in risk.get("checks", []) if not c["text"].startswith("The finish date moves")]
    out = {"id": plan.id, "project_id": plan.project_id, "kind": plan.kind, "status": plan.status, "title": plan.title,
           "source": plan.source,
           "job_id": plan.job_id, "based_on": plan.based_on, "start_date": plan.start_date, "finish_date": plan.finish_date,
           "days_per_week": plan.days_per_week, "created_by": plan.created_by, "created_at": plan.created_at,
           "approved_by": plan.approved_by, "approved_at": plan.approved_at,
           "items": [{**i, "plan_unit": measure(i)[1]} for i in data["items"]],
           "meta": data.get("meta", {}), "scope_points": scope_points(data.get("meta", {})), "risk": risk,
           "notes": json.loads(plan.notes_json) if plan.notes_json else []}
    if tasks is not None:
        out["tasks"] = [task_dict(t) for t in tasks]
    return out


def _context(s, project_id: int, items: list[dict[str, Any]], cal: Calendar) -> dict[str, Any]:
    """Issues and achieved site output for items that already exist as activities."""
    ids = {i["id"] for i in items}
    issues: dict[str, list[str]] = defaultdict(list)
    for r in s.scalars(select(Report).where(Report.project_id == project_id, Report.status != "rejected",
                                            Report.activity_id.in_(ids)).order_by(Report.reporting_date)):
        if r.issue:
            issues[r.activity_id].append(r.issue)
    from app import hindrances

    for activity_id, texts in hindrances.open_issues(project_id).items():
        if activity_id in ids:
            issues[activity_id].extend(texts)
    pace: dict[str, float] = {}
    for item in items:
        tasks = list(s.scalars(select(PlanTask).join(WorkPlan, WorkPlan.id == PlanTask.plan_id).where(
            WorkPlan.project_id == project_id, WorkPlan.status.in_(LIVE_STATUSES), PlanTask.activity_id == item["id"])
            .order_by(PlanTask.work_date)))
        last = s.scalar(select(Report.reporting_date).where(Report.activity_id == item["id"], Report.status == "approved",
                                                           Report.plan_task_id.is_not(None))
                        .order_by(Report.reporting_date.desc()).limit(1))
        if not tasks or not last:
            continue
        total, unit, _ = measure(item)
        if tasks[0].unit != unit:
            continue
        first = date.fromisoformat(tasks[0].work_date)
        elapsed = cal.count(first, date.fromisoformat(last))
        done_at_start = tasks[0].cumulative_target - tasks[0].target
        if elapsed >= 2 and item.get("done") is not None:
            pace[item["id"]] = round(max(float(item["done"]) - done_at_start, 0) / elapsed, 4)
    return {"issues": dict(issues), "pace": {k: v for k, v in pace.items() if v > 0}}


def _evaluate(items, start: date, cal: Calendar, **risk_args) -> tuple[dict, list[dict], dict]:
    sched = schedule(items, start, cal)
    tasks = build_tasks(items, sched)
    risk = assess(items, sched, tasks, cal, **risk_args)
    return sched, tasks, risk


def save_draft(project_id: int, kind: str, title: str, items: list[dict[str, Any]], start: date, cal: Calendar, *,
               source: str, user: Optional[str], notes: list[str], meta: dict[str, Any], job_id: Optional[int] = None,
               model_risk: Optional[dict[str, dict]] = None) -> dict[str, Any]:
    engineers = _engineers(project_id)   # the project's own engineers
    for item in items:   # never hand work to someone who was deleted or is no longer an engineer on the team
        if item.get("assignee") not in engineers:
            item["assignee"] = engineers[0] if len(engineers) == 1 else None
    with db.session() as s:
        active = _active_plan(s, project_id)
        context = _context(s, project_id, items, cal) if kind == "replan" else {}
        sched, tasks, risk = _evaluate(items, start, cal, completion_date=meta.get("completion_date"),
                                       previous_finish=active.finish_date if active and kind == "replan" else None,
                                       issues=context.get("issues"), pace=context.get("pace"), model_risk=model_risk)
        plan = WorkPlan(project_id=project_id, kind=kind, status="draft", title=title[:200], source=source, job_id=job_id,
                        based_on=active.id if active else None, start_date=sched["start"].isoformat(),
                        finish_date=sched["finish"].isoformat(), days_per_week=cal.days_per_week,
                        items_json=json.dumps({"items": items, "meta": meta}), risk_json=json.dumps(risk),
                        notes_json=json.dumps(notes), created_by=user, created_at=utcnow())
        s.add(plan)
        s.flush()
        s.add_all(_task_rows(plan.id, tasks))
        s.commit()
        return plan_dict(plan)


def get_plan(plan_id: int, with_tasks: bool = True, project_id: Optional[int] = None) -> dict[str, Any]:
    with db.session() as s:
        plan = _plan_in(s, plan_id, project_id)
        tasks = s.scalars(select(PlanTask).where(PlanTask.plan_id == plan_id).order_by(PlanTask.work_date, PlanTask.activity_id)) \
            if with_tasks else None
        return plan_dict(plan, list(tasks) if tasks is not None else None)


def list_plans(project_id: int) -> list[dict[str, Any]]:
    with db.session() as s:
        plans = list(s.scalars(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.status != "discarded")
                               .order_by(WorkPlan.id.desc())))
        out = []
        for p in plans:
            d = plan_dict(p)
            risk = d.pop("risk") or {}
            d["summary"] = risk.get("summary", {})
            d["checks"] = risk.get("checks", [])
            d["item_count"] = len(d.pop("items"))
            out.append(d)
        return out


# ---------------------------------------------------------------------------
# Building plans
# ---------------------------------------------------------------------------
def prefix_ids(items: list[dict[str, Any]], prefix: str) -> None:
    """W01 -> NH13-W01: every project's activity IDs carry its code, so two projects never share an activity."""
    if not prefix:
        return
    add = lambda value: value if str(value).startswith(prefix) else f"{prefix}{value}"   # noqa: E731
    for item in items:
        item["id"] = add(item["id"])
        item["predecessors"] = [add(p) for p in item.get("predecessors", [])]


def avoid_id_clashes(items: list[dict[str, Any]], notes: list[str], prefix: str = "",
                     project_id: Optional[int] = None) -> None:
    """Every DPR numbers its items W01, W02 ... An ID that already belongs to a *different* activity (or to another
    project) gets the next free number, so a second DPR never inherits another activity's progress. Same name in the
    same project = same activity (a revised DPR)."""
    with db.session() as s:
        existing = {a.id: (a.name, a.project_id) for a in s.scalars(select(Activity))}
    taken = set(existing) | {i["id"] for i in items}
    mapping: dict[str, str] = {}
    for item in items:
        found = existing.get(item["id"])
        if found and (_squash(found[0]) != _squash(item["name"]) or found[1] != project_id):
            number = 1
            while f"{prefix}W{number:02d}" in taken:
                number += 1
            mapping[item["id"]] = f"{prefix}W{number:02d}"
            taken.add(mapping[item["id"]])
    if not mapping:
        return
    for item in items:
        item["predecessors"] = [mapping.get(p, p) for p in item["predecessors"]]
        item["id"] = mapping.get(item["id"], item["id"])
    notes.append("These IDs already belong to other activities, so the new items were renumbered: "
                 + ", ".join(f"{old} → {new}" for old, new in mapping.items()) + ".")


def create_from_dpr(job: AnalysisJob, extraction: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    with db.session() as s:
        project = s.get(Project, job.project_id)
        prefix, project_days = (project.id_prefix or "", project.days_per_week) if project else ("", None)
    cal = project_calendar(job.project_id, int(options.get("days_per_week") or project_days or 6))
    items, notes = items_from_dpr(extraction, cal)
    if not items:
        raise PlanError("No work items were found in the DPR, so no plan was made.")
    prefix_ids(items, prefix)
    avoid_id_clashes(items, notes, prefix, job.project_id)
    if options.get("start_date"):
        start, start_source = date.fromisoformat(options["start_date"]), "upload form"
    elif extraction.get("start_date") and date.fromisoformat(extraction["start_date"]) >= today():
        start, start_source = date.fromisoformat(extraction["start_date"]), "DPR"
    else:
        if extraction.get("start_date"):
            notes.append(f"The DPR start date {date.fromisoformat(extraction['start_date']):%d %b %Y} is in the past; "
                         "the plan starts on the next working day instead.")
        start, start_source = cal.after(today()), "next working day"
    meta = {"project_name": extraction.get("project_name"), "completion_date": extraction.get("completion_date"),
            "summary": extraction.get("answer"), "scope_points": extraction.get("scope_points") or [],
            "start_source": start_source}
    notes = notes + list(extraction.get("warnings", []))
    title = re.sub(r"\s*\(\d+\)$", "", Path(job.filename).stem).strip() or job.filename   # "x DPR (1).pdf" -> "x DPR"
    return save_draft(job.project_id, "baseline", f"Plan from {title}", items, start, cal, source=job.filename,
                      user=job.created_by, notes=notes, meta=meta, job_id=job.id)


def update_draft(plan_id: int, items: list[dict[str, Any]], start_date: Optional[str], days_per_week: Optional[int],
                 user: str, model_risk: Optional[dict[str, dict]] = None, project_id: Optional[int] = None) -> dict[str, Any]:
    with db.session() as s:
        plan = _plan_in(s, plan_id, project_id)
        if plan.status != "draft":
            raise PlanError("Only draft plans can be edited. Use re-plan to change an approved plan.")
        data = json.loads(plan.items_json)
        old = data["items"]
        if plan.kind == "replan":   # names and quantities come from the schedule in a re-plan
            by_id = {i["id"]: i for i in old}
            items = [{**by_id[i["id"]], "duration_days": i.get("duration_days"), "predecessors": i.get("predecessors", []),
                      "assignee": i.get("assignee")} for i in items if i.get("id") in by_id]
        cleaned = clean_items(items, old)   # keeps context fields such as done / behind / carried_over
        cal = project_calendar(plan.project_id, int(days_per_week or plan.days_per_week))
        start = date.fromisoformat(start_date) if start_date else date.fromisoformat(plan.start_date)
        active = _active_plan(s, plan.project_id)
        context = _context(s, plan.project_id, cleaned, cal) if plan.kind == "replan" else {}
        sched, tasks, risk = _evaluate(cleaned, start, cal, completion_date=data.get("meta", {}).get("completion_date"),
                                       previous_finish=active.finish_date if active and plan.kind == "replan" else None,
                                       issues=context.get("issues"), pace=context.get("pace"), model_risk=model_risk)
        plan.items_json = json.dumps({"items": cleaned, "meta": {**data.get("meta", {}), "edited_by": user}})
        plan.risk_json = json.dumps(risk)
        plan.start_date, plan.finish_date = sched["start"].isoformat(), sched["finish"].isoformat()
        plan.days_per_week = cal.days_per_week
        s.query(PlanTask).filter(PlanTask.plan_id == plan.id).delete()
        s.add_all(_task_rows(plan.id, tasks))
        s.add(Audit(report_id=0, project_id=plan.project_id, action="edit_plan", actor=user, created_at=utcnow(),
                    details=f"{user}; plan {plan.id} edited before approval"))
        s.commit()
    return get_plan(plan_id)


def replan_items(s, project_id: int, from_date: date, cal: Calendar) -> tuple[list[dict[str, Any]], list[str]]:
    """Remaining work of every unfinished activity of the project, at the planned daily output, starting `from_date`."""
    activities = list(s.scalars(select(Activity).where(Activity.project_id == project_id).order_by(Activity.id)))
    planned_tasks = list(s.scalars(select(PlanTask).join(WorkPlan, WorkPlan.id == PlanTask.plan_id)
                                   .where(WorkPlan.project_id == project_id, WorkPlan.status.in_(LIVE_STATUSES))
                                   .order_by(PlanTask.work_date)))
    by_activity: dict[str, list[PlanTask]] = defaultdict(list)
    for t in planned_tasks:
        by_activity[t.activity_id].append(t)
    in_plan = {a.id for a in activities if a.id in by_activity} or {a.id for a in activities}
    open_ids = {a.id for a in activities if a.id in in_plan and a.actual < 100}
    items, notes = [], []
    for a in activities:
        if a.id not in open_ids:
            continue
        total, unit = (a.total_quantity, a.unit) if a.total_quantity and a.unit else (100.0, "%")
        history = by_activity.get(a.id, [])
        if unit != "%" and (history[0].unit == "%" if history else whole_units(total, unit, a.duration_days)):
            total, unit = 100.0, "%"   # planned in percent before (e.g. whole units): keep it that way
        done = round(a.actual / 100 * total, 3)
        tasks = [t for t in history if t.unit == unit and t.target > 0]
        flags = []
        if tasks:
            rate = statistics.median(t.target for t in tasks)
        elif a.duration_days:
            rate = total / max(1, round(a.duration_days * cal.days_per_week / 7))
        else:
            rate = total / DEFAULT_WORKDAYS
            flags.append("duration_assumed")
        remaining = max(total - done, 0)
        duration = max(1, math.ceil(remaining / rate - 1e-6))
        valid = [t for t in by_activity.get(a.id, []) if t.status == "planned" and t.unit == unit and t.work_date < from_date.isoformat()]
        planned_by_now = valid[-1].cumulative_target if valid else None   # the latest day planned before the re-plan
        behind = round(planned_by_now - done, 3) if planned_by_now is not None and planned_by_now - done > 0.5 * rate else 0
        latest = next((t for t in reversed(by_activity.get(a.id, [])) if t.assignee), None)
        items.append({"id": a.id, "name": a.name, "category": a.wbs or "other",
                      "total_quantity": a.total_quantity if unit != "%" else None, "unit": unit if unit != "%" else None,
                      "done": done, "duration_days": duration, "rate": round(remaining / duration, 4),
                      "predecessors": [] if done > 0 else [p for p in a.predecessors if p in open_ids],
                      "assignee": latest.assignee if latest else None, "flags": flags,
                      "behind": behind or None, "carried_over": bool(behind)})
        if behind:
            notes.append(f"{a.id} {a.name}: {quantities.fmt(behind)} {unit} behind plan; carried into the new targets.")
    return items, notes


def replan(project_id: int, user: Optional[str], from_date: Optional[date] = None,
           reason: str = "Re-plan from approved progress", model_risk: Optional[dict[str, dict]] = None) -> Optional[dict[str, Any]]:
    """Build a draft plan for the project's remaining work. An older draft re-plan of the project is replaced."""
    with db.session() as s:
        active = _active_plan(s, project_id)
        project = s.get(Project, project_id)
        cal = project_calendar(project_id, active.days_per_week if active else (project.days_per_week if project else 6))
        start = cal.on_or_after(max(from_date or today(), today()))
        reported = s.scalar(select(Report.reporting_date).where(Report.project_id == project_id, Report.plan_task_id.is_not(None),
                                                                Report.status != "rejected")
                            .order_by(Report.reporting_date.desc()).limit(1))
        if reported and reported >= start.isoformat():   # never re-plan a day that already has a day report
            start = cal.after(date.fromisoformat(reported))
        items, notes = replan_items(s, project_id, start, cal)
        for old in s.scalars(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.status == "draft",
                                                    WorkPlan.kind == "replan")):
            old.status = "discarded"
            s.query(PlanTask).filter(PlanTask.plan_id == old.id).delete()
        s.commit()
        meta = json.loads(active.items_json).get("meta", {}) if active else {}
        completion = meta.get("completion_date") or (project.completion_date if project else None)
    if not items:
        return None
    return save_draft(project_id, "replan", f"Re-plan from {start:%d %b %Y}", items, start, cal, source=reason, user=user,
                      notes=notes, meta={"completion_date": completion,
                                         "project_name": meta.get("project_name"), "reason": reason},
                      model_risk=model_risk)


def approve(plan_id: int, user: str, replace_schedule: bool = True, default_assignee: Optional[str] = None,
            project_id: Optional[int] = None) -> dict[str, Any]:
    with db.session() as s:
        plan = _plan_in(s, plan_id, project_id)
        project_id = plan.project_id
        if plan.status != "draft":
            raise PlanError(f"This plan is already {plan.status}")
        items = json.loads(plan.items_json)["items"]
        # every check runs before anything is changed
        engineers = _engineers()
        if default_assignee and default_assignee not in engineers:
            raise PlanError(f"{default_assignee} is not an engineer")
        if plan.kind == "baseline":
            clash = next(((i["id"], a.name) for i in items if (a := s.get(Activity, i["id"]))
                          and (_squash(a.name) != _squash(i["name"]) or a.project_id != project_id)), None)
            if clash:
                raise PlanError(f"{clash[0]} already exists in the schedule as '{clash[1]}'. Discard this draft and upload the "
                                "DPR again so its items get new IDs.")
    imported = None
    if plan.kind == "baseline":
        rows = []
        plan_tasks = get_plan(plan_id)["tasks"]
        for item in items:
            dates = [t["work_date"] for t in plan_tasks if t["activity_id"] == item["id"]]
            rows.append({"activity_id": item["id"], "name": item["name"], "planned_progress": 0, "actual_progress": 0,
                         "predecessor": ";".join(item["predecessors"]), "planned_start": min(dates), "planned_finish": max(dates),
                         "duration_days": (date.fromisoformat(max(dates)) - date.fromisoformat(min(dates))).days + 1,
                         "wbs": item.get("category"), "total_quantity": item.get("total_quantity") or "",
                         "unit": item.get("unit") or ""})
        try:
            cleaned = schedules.validate_rows(rows, None if replace_schedule else schedules.existing_links(project_id))
        except ValueError as exc:
            raise PlanError(f"The plan cannot become the schedule: {exc}") from exc
        imported = schedules.import_schedule(cleaned, f"Plan #{plan_id} ({plan.source})", user,
                                             keep_missing=not replace_schedule, project_id=project_id)
    with db.session() as s:
        plan = s.get(WorkPlan, plan_id)
        in_project = WorkPlan.project_id == project_id   # approving one project's plan never touches another project
        for old in s.scalars(select(WorkPlan).where(in_project, WorkPlan.status == "approved", WorkPlan.id != plan_id)):
            old.status = "superseded"
        live_plans = select(WorkPlan.id).where(in_project, WorkPlan.status.in_(LIVE_STATUSES), WorkPlan.id != plan_id)   # never drafts
        superseded = (s.query(PlanTask).filter(PlanTask.plan_id.in_(live_plans), PlanTask.status == "planned",
                                               PlanTask.work_date >= plan.start_date)
                      .update({PlanTask.status: "superseded"}, synchronize_session=False))
        s.query(PlanTask).filter(PlanTask.plan_id == plan_id, PlanTask.assignee.is_not(None),   # deleted / demoted people
                                 PlanTask.assignee.not_in(engineers)).update({PlanTask.assignee: None}, synchronize_session=False)
        team = _engineers(project_id)
        fallback = default_assignee or (team[0] if len(team) == 1 else None)
        if fallback:
            s.query(PlanTask).filter(PlanTask.plan_id == plan_id, PlanTask.assignee.is_(None)).update(
                {PlanTask.assignee: fallback}, synchronize_session=False)
        for person in set(s.scalars(select(PlanTask.assignee).where(PlanTask.plan_id == plan_id, PlanTask.assignee.is_not(None)))):
            _join_team(s, project_id, person, user)   # whoever has work in the project is on its team
        project = s.get(Project, project_id)
        if project and plan.kind == "baseline":   # the first approved DPR plan fills in the project's dates
            meta = json.loads(plan.items_json).get("meta", {})
            project.start_date = project.start_date or plan.start_date
            project.completion_date = project.completion_date or meta.get("completion_date")
        plan.status, plan.approved_by, plan.approved_at = "approved", user, utcnow()
        s.add(Audit(report_id=0, project_id=project_id, action="approve_plan", actor=user, created_at=utcnow(),
                    details=f"{user}; {plan.kind} plan {plan.id} approved ({plan.start_date} → {plan.finish_date}); "
                            f"{superseded} future task(s) of older plans replaced"
                            + (f"; schedule: {imported['message']}" if imported else "")))
        s.commit()
    result = get_plan(plan_id)
    result["schedule_import"] = imported
    _announce_plan(result, user)
    return result


def _announce_plan(plan: dict[str, Any], by: str) -> None:
    """Tell each engineer what an approved plan gives them."""
    from app import notify

    code = project_code(plan["project_id"])
    upcoming = [t for t in plan["tasks"] if t["status"] == "planned" and t["work_date"] >= today().isoformat() and t["assignee"]]
    for person in sorted({t["assignee"] for t in upcoming}):
        mine = [t for t in upcoming if t["assignee"] == person]
        first = min(t["work_date"] for t in mine)
        notify.send(plan["project_id"], [person], "plan_approved",
                    f"{code}: {'re-plan' if plan['kind'] == 'replan' else 'day-wise plan'} approved — {len(mine)} task(s) for you",
                    f"{len({t['activity_id'] for t in mine})} activit{'y' if len({t['activity_id'] for t in mine}) == 1 else 'ies'}, "
                    f"first on {date.fromisoformat(first):%d %b %Y}. Approved by {by}.", f"My day?date={first}")


def project_code(project_id: Optional[int]) -> str:
    with db.session() as s:
        project = s.get(Project, project_id) if project_id is not None else None
        return project.code if project else "InfraSight"


def discard(plan_id: int, user: str, project_id: Optional[int] = None) -> None:
    with db.session() as s:
        plan = _plan_in(s, plan_id, project_id)
        if plan.status != "draft":
            raise PlanError("Only draft plans can be discarded")
        plan.status = "discarded"
        s.query(PlanTask).filter(PlanTask.plan_id == plan_id).delete()
        s.add(Audit(report_id=0, project_id=plan.project_id, action="discard_plan", actor=user, created_at=utcnow(),
                    details=f"{user}; draft plan {plan_id} discarded"))
        s.commit()


def assign(plan_id: int, assignee: Optional[str], activity_id: Optional[str], user: str,
           project_id: Optional[int] = None) -> dict[str, Any]:
    """Assign an activity's (or every activity's) remaining tasks to an engineer, who joins the project's team."""
    if assignee and assignee not in _engineers():
        raise PlanError(f"{assignee} is not an engineer")
    with db.session() as s:
        plan = _plan_in(s, plan_id, project_id)
        if plan.status in ("discarded",):
            raise LookupError("Plan not found")
        _join_team(s, plan.project_id, assignee, user)
        data = json.loads(plan.items_json)
        for item in data["items"]:
            if activity_id in (None, item["id"]):
                item["assignee"] = assignee
        if plan.status == "draft":
            data.setdefault("meta", {})["edited_by"] = user
        plan.items_json = json.dumps(data)
        query = s.query(PlanTask).filter(PlanTask.plan_id == plan_id, PlanTask.status == "planned")
        if plan.status != "draft":
            query = query.filter(PlanTask.work_date >= today().isoformat())
        if activity_id:
            query = query.filter(PlanTask.activity_id == activity_id)
        changed = query.update({PlanTask.assignee: assignee}, synchronize_session=False)
        if plan.risk_json:
            risk = json.loads(plan.risk_json)
            for row in risk.get("activities", []):
                if activity_id in (None, row["activity_id"]):
                    row["assignee"] = assignee
            risk["checks"] = [c for c in risk.get("checks", []) if "no engineer assigned" not in c["text"]]
            plan.risk_json = json.dumps(risk)
        s.add(Audit(report_id=0, project_id=plan.project_id, action="assign_plan", actor=user, created_at=utcnow(),
                    details=f"{user}; plan {plan_id}: {activity_id or 'all activities'} → {assignee or 'unassigned'} ({changed} task(s))"))
        s.commit()
        status, pid = plan.status, plan.project_id
        names = {i["id"]: i["name"] for i in data["items"]}
    if assignee and changed and status == "approved":   # drafts are not visible to engineers yet
        from app import notify

        notify.send(pid, [assignee], "assigned", f"{project_code(pid)}: you were given "
                    + (f"{activity_id} {names.get(activity_id, '')}".strip() if activity_id else "every activity of the plan"),
                    f"{changed} upcoming task(s), assigned by {user}.", "My day")
    return get_plan(plan_id)


# ---------------------------------------------------------------------------
# Planned progress from the baseline, deviations, the day view
# ---------------------------------------------------------------------------
def planned_percent(project_id: int, as_of: date) -> dict[str, float]:
    """Baseline planned % per activity at `as_of` (the project's latest approved baseline plan)."""
    with db.session() as s:
        baseline = s.scalar(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.kind == "baseline",
                                                   WorkPlan.status.in_(LIVE_STATUSES))
                            .order_by(WorkPlan.id.desc()).limit(1))
        if not baseline:
            return {}
        out: dict[str, float] = {}
        for t in s.scalars(select(PlanTask).where(PlanTask.plan_id == baseline.id).order_by(PlanTask.work_date)):
            out.setdefault(t.activity_id, 0.0)
            if t.work_date <= as_of.isoformat():
                out[t.activity_id] = t.cumulative_percent
        return out


def deviations(project_id: int, upto: date) -> list[dict[str, Any]]:
    """Activities whose approved progress differs from the valid plan by more than half a day's target."""
    out = []
    with db.session() as s:
        tasks = _valid_tasks(s, project_id)
        by_activity: dict[str, list[PlanTask]] = defaultdict(list)
        for t in tasks:
            by_activity[t.activity_id].append(t)
        for activity_id, rows in by_activity.items():
            activity = s.get(Activity, activity_id)
            if not activity:
                continue
            unit = rows[0].unit
            total = 100.0 if unit == "%" else activity.total_quantity
            if not total or (unit != "%" and activity.unit != unit):
                continue
            due = [t for t in rows if t.work_date <= upto.isoformat()]
            # nothing due yet -> the plan expects what was done before its first day (catches work done early)
            planned = due[-1].cumulative_target if due else round(rows[0].cumulative_target - rows[0].target, 3)
            actual = round(activity.actual / 100 * total, 3)
            day_target = statistics.median(t.target for t in rows if t.target > 0) if any(t.target > 0 for t in rows) else 0
            difference = round(actual - planned, 3)
            if abs(difference) > max(0.5 * day_target, 0.005 * total):
                out.append({"activity_id": activity_id, "name": activity.name, "planned": planned, "actual": actual,
                            "difference": difference, "unit": unit,
                            "days": round(difference / day_target, 1) if day_target else None})
    return out


def _latest_confirmed_day(project_id: int) -> Optional[date]:
    with db.session() as s:
        value = s.scalar(select(Report.reporting_date).where(Report.project_id == project_id, Report.status == "approved",
                                                             Report.plan_task_id.is_not(None))
                         .order_by(Report.reporting_date.desc()).limit(1))
    return date.fromisoformat(value) if value else None


def after_review(project_id: int, user: Optional[str], model_risk: Optional[dict[str, dict]] = None) -> Optional[dict[str, Any]]:
    """Called after a manager confirms day reports: if progress now differs from the plan, draft a re-plan."""
    if not live(project_id):
        return None
    upto = _latest_confirmed_day(project_id)
    if not upto:
        return None
    with db.session() as s:
        waiting = len(list(s.scalars(select(Report.id).where(Report.project_id == project_id, Report.status == "pending",
                                                               Report.plan_verdict.is_not(None),
                                                               Report.reporting_date <= upto.isoformat()))))
    if waiting:
        return {"deviations": [], "plan": None, "waiting": waiting,
                "message": f"{waiting} day-report item(s) up to {upto:%d %b %Y} still await review; the plan is "
                           "checked once they are confirmed."}
    found = deviations(project_id, upto)
    if not found:
        return {"deviations": [], "plan": None,
                "message": f"Confirmed progress matches the plan up to {upto:%d %b %Y}; no re-plan needed."}
    with db.session() as s:
        active = _active_plan(s, project_id)
        edited = next((p for p in s.scalars(select(WorkPlan).where(WorkPlan.project_id == project_id, WorkPlan.status == "draft",
                                                                   WorkPlan.kind == "replan"))
                       if json.loads(p.items_json).get("meta", {}).get("edited_by")), None)
    cal = project_calendar(project_id, active.days_per_week if active else 6)
    behind = sum(1 for d in found if d["difference"] < 0)
    reason = (f"{len(found)} activit{'y' if len(found) == 1 else 'ies'} differ from the plan after the "
              f"{upto:%d %b %Y} reports ({behind} behind, {len(found) - behind} ahead)")
    if edited:   # never throw away a manager's edits automatically
        return {"deviations": found, "plan": {"id": edited.id, "title": edited.title},
                "message": f"{reason}. Your edited draft re-plan #{edited.id} was kept; use Re-plan now on Day plans to "
                           "rebuild it from the latest progress."}
    plan = replan(project_id, user, cal.after(upto), reason, model_risk)
    if plan:
        from app import notify

        notify.send(project_id, notify.managers(project_id), "replan", f"{project_code(project_id)}: draft re-plan #{plan['id']} is ready",
                    f"{reason}. Check it and approve it on Day plans.", f"Day plans?plan={plan['id']}")
    return {"deviations": found, "plan": {"id": plan["id"], "title": plan["title"]} if plan else None, "message": reason}


def task_status(s, tasks: list[PlanTask]) -> dict[int, dict[str, Any]]:
    """Status of each task from its linked reports: confirmed / reported (awaiting the manager) / missed / planned."""
    ids = [t.id for t in tasks]
    linked: dict[int, Report] = {}
    if ids:
        for r in s.scalars(select(Report).where(Report.plan_task_id.in_(ids)).order_by(Report.id)):
            if r.status != "rejected" or r.plan_task_id not in linked:
                linked[r.plan_task_id] = r
    now = today().isoformat()
    out = {}
    for t in tasks:
        r = linked.get(t.id)
        if r and r.status == "approved":
            state = "confirmed"
        elif r and r.status == "pending":
            state = "reported"
        elif r and r.status == "rejected":
            state = "rejected"
        else:
            state = "missed" if t.work_date < now else "planned"
        out[t.id] = {"state": state, "verdict": r.plan_verdict if r else None, "done": r.plan_done if r else None,
                     "report_id": r.id if r else None, "report_status": r.status if r else None}
    return out


def day_view(project_id: int, work_date: date, assignee: Optional[str]) -> dict[str, Any]:
    with db.session() as s:
        tasks = _valid_tasks(s, project_id, work_date=work_date.isoformat())
        states = task_status(s, tasks)
        upcoming = Counter(t.work_date for t in _valid_tasks(s, project_id, after=work_date.isoformat())
                           if assignee is None or t.assignee == assignee)
        plan = _active_plan(s, project_id)
        elsewhere = []   # an engineer's tasks today in their other projects
        if assignee:
            rows = s.execute(select(Project.id, Project.code, Project.name, func.count(PlanTask.id))
                             .join(WorkPlan, WorkPlan.project_id == Project.id).join(PlanTask, PlanTask.plan_id == WorkPlan.id)
                             .where(Project.id != project_id, WorkPlan.status.in_(LIVE_STATUSES), PlanTask.status == "planned",
                                    PlanTask.work_date == work_date.isoformat(), PlanTask.assignee == assignee)
                             .group_by(Project.id, Project.code, Project.name)).all()
            elsewhere = [{"project_id": i, "code": c, "name": n, "tasks": k} for i, c, n, k in rows]
    rows = [{**task_dict(t), **states[t.id]} for t in tasks]
    mine = [r for r in rows if assignee is None or r["assignee"] == assignee]
    others = [r for r in rows if r not in mine]
    from app import hindrances

    return {"date": work_date.isoformat(), "today": today().isoformat(), "live": plan is not None,
            "plan": {"id": plan.id, "title": plan.title, "finish_date": plan.finish_date} if plan else None,
            "closed": hindrances.closure_on(project_id, work_date),
            "tasks": mine, "other_tasks": others, "other_projects": elsewhere,
            "upcoming": [{"date": d, "tasks": n} for d, n in sorted(upcoming.items())[:6]],
            "summary": dict(Counter(r["state"] for r in mine))}


# ---------------------------------------------------------------------------
# Verification of a day report against that day's plan
# ---------------------------------------------------------------------------
def classify(done: float, target: float) -> str:
    if done <= 0:
        return "no_progress"
    if target <= 0:
        return "ahead"
    ratio = done / target
    return "ahead" if ratio >= AHEAD_RATIO else "met" if ratio >= MET_RATIO else "partial"


def _cumulative(report: Report, activity: Activity, unit: str) -> Optional[float]:
    if unit == "%":
        return report.progress
    if report.quantity_done is not None and report.quantity_unit == unit:
        return report.quantity_done
    if activity.total_quantity and activity.unit == unit:
        return round(report.progress / 100 * activity.total_quantity, 3)
    return None


def _progress_before(s, task: PlanTask, activity: Activity, report: Report, work_date: str) -> float:
    """Cumulative progress at the start of the plan day. A report can arrive late, after later days were
    approved, so today's approved progress is only used when nothing dated after the plan day was approved."""
    earlier = [v for other in s.scalars(select(Report).where(
        Report.activity_id == task.activity_id, Report.status != "rejected", Report.reporting_date < work_date,
        Report.id != report.id)) if (v := _cumulative(other, activity, task.unit)) is not None]
    if earlier:
        return max(earlier)
    later_approved = s.scalar(select(Report.id).where(Report.activity_id == task.activity_id, Report.status == "approved",
                                                      Report.reporting_date >= work_date).limit(1))
    if later_approved is None:
        total = 100.0 if task.unit == "%" else activity.total_quantity
        return activity.actual / 100 * total if total else 0.0
    plan = s.get(WorkPlan, task.plan_id)
    first = _valid_tasks(s, plan.project_id, activity_id=task.activity_id)   # what was done when the plan started
    return first[0].cumulative_target - first[0].target if first and first[0].unit == task.unit else 0.0


def verify_job(job_id: int, created: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Compare the reports created by a day report with that day's planned tasks and store a verdict on each."""
    with db.session() as s:
        job = s.get(AnalysisJob, job_id)
        work_date = job.work_date or next((c["reporting_date"] for c in created if c.get("reporting_date")), None)
        if not work_date:
            return None
        tasks = _valid_tasks(s, job.project_id, work_date=work_date)
        if not tasks:
            return {"work_date": work_date, "tasks": [], "unplanned": [], "summary": {},
                    "message": f"There is no approved plan for {date.fromisoformat(work_date):%d %b %Y}, so the report "
                               "was not checked against targets."}
        options = json.loads(job.options_json) if job.options_json else {}
        if job.purpose == "daily":   # a day sheet names its engineer (a manager may upload it for them)
            people = [p for p in (options.get("sheet_engineer"), job.created_by) if p]
            mine = next(([t for t in tasks if t.assignee == p] for p in people if any(t.assignee == p for t in tasks)),
                        [t for t in tasks if not t.assignee])
        else:
            mine = tasks
        reports = [s.get(Report, c["report_id"]) for c in created if c.get("report_id")]
        today_quantity = {c["report_id"]: c.get("today_quantity") for c in created if c.get("report_id")}
        by_activity: dict[str, Report] = {}
        for r in reports:
            if r.activity_id not in by_activity or r.progress > by_activity[r.activity_id].progress:
                by_activity[r.activity_id] = r
        rows, notes = [], []
        for t in mine:
            r = by_activity.pop(t.activity_id, None)
            row = {"task_id": t.id, "activity_id": t.activity_id, "activity_name": t.activity_name, "unit": t.unit,
                   "target": t.target, "cumulative_target": t.cumulative_target, "assignee": t.assignee}
            if not r:
                rows.append({**row, "verdict": "not_reported", "done": None, "report_id": None})
                continue
            activity = s.get(Activity, t.activity_id)
            now = _cumulative(r, activity, t.unit)
            if now is None:
                rows.append({**row, "verdict": "unchecked", "done": None, "report_id": r.id})
                notes.append(f"{t.activity_id}: the report and the plan use different units, so it could not be checked.")
                continue
            if today_quantity.get(r.id) is not None and r.quantity_unit == t.unit:
                done = round(today_quantity[r.id], 3)   # the report states the day's own work ("45 m today")
            else:
                done = round(now - _progress_before(s, t, activity, r, work_date), 3)
            verdict = classify(done, t.target)
            r.plan_task_id, r.plan_verdict, r.plan_target, r.plan_done, r.plan_unit = t.id, verdict, t.target, done, t.unit
            if options.get("day_sheet") and abs(done - t.target) < 1e-6:
                # the target is printed on the sheet: make sure the model read the handwriting, not the print
                r.needs_review = True
                r.warnings_json = json.dumps((json.loads(r.warnings_json) if r.warnings_json else [])
                                             + ["The amount read equals the target printed on the sheet: check the handwriting."])
                notes.append(f"{t.activity_id}: the amount read equals the printed target; check the handwriting on the sheet.")
            if r.reporting_date != work_date:
                notes.append(f"{t.activity_id}: the report is dated {r.reporting_date}, not {work_date}.")
            rows.append({**row, "verdict": verdict, "done": done, "report_id": r.id, "cumulative_reported": now})
        unplanned = []
        for r in by_activity.values():
            r.plan_verdict = "unplanned"
            unplanned.append({"activity_id": r.activity_id, "report_id": r.id, "progress": r.progress,
                              "verdict": "unplanned"})
        s.commit()
    counts = Counter(r["verdict"] for r in rows)
    met = counts["met"] + counts["ahead"]
    short = [r for r in rows if r["verdict"] in ("partial", "no_progress")]
    parts = [f"{met} of {len(rows)} planned task(s) met their target." if rows
             else f"No tasks were planned for you on {date.fromisoformat(work_date):%d %b %Y}."]
    parts += [f"{r['activity_id']} {r['activity_name']}: {quantities.fmt(r['done'])} of {quantities.fmt(r['target'])} "
              f"{r['unit']} ({round(r['done'] / r['target'] * 100) if r['target'] else 0}%)." for r in short[:3]]
    if counts["not_reported"]:
        parts.append(f"{counts['not_reported']} planned task(s) are missing from the report.")
    if unplanned:
        parts.append(f"{len(unplanned)} item(s) were not in today's plan.")
    return {"work_date": work_date, "tasks": rows, "unplanned": unplanned, "notes": notes,
            "summary": {"planned": len(rows), "met": met, **{k: v for k, v in counts.items() if k not in ("met", "ahead")},
                        "ahead": counts["ahead"], "unplanned": len(unplanned)},
            "message": " ".join(parts)}
