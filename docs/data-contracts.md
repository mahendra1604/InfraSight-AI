# Data contracts

The live contract is at `http://127.0.0.1:8000/docs` (OpenAPI). All routes are under `/api`. Every route except `/health`, `/auth/config` and `/auth/login` needs `Authorization: Bearer <token>` unless `AUTH_ENABLED=false`.

## Auth
- `POST /auth/login` `{username, password}` → `{token, user}` · `GET /auth/me` · `GET /auth/config`
- Roles: viewer (read) < engineer (own day plan, day reports, manual report) < manager (DPR upload, plans, review, schedule import, site plans) < admin (users, retrain)
- The token proves who the user is; the role is read from the database on every request, so role changes and deletions apply immediately (a deleted account gets 401)
- `GET /users` (manager) · `POST /users` `{username, display_name, role, password}` · `PATCH /users/{username}` `{display_name?, role?, password?}` · `DELETE /users/{username}` (admin; you cannot demote or delete yourself; deleting unassigns the person's upcoming tasks)

## Day-wise planning
- `POST /dpr/upload` multipart (manager): `kind=project|progress`, `file` **or** `text`, `mode`, `instruction?`, `force?`
  - `project` (Detailed Project Report): `start_date?`, `days_per_week=5|6|7` → **202** job `purpose: "dpr"`; result `{document, extraction {project_name, start_date, completion_date, answer, items[], warnings[]}, plan {id, start_date, finish_date, items, checks[], summary}}`
  - DPR item (model output): `{name, category (site_preparation|earthworks|foundation|structure|drainage|utility|road|finishing|landscape|other), quantity, unit, duration_value, duration_unit (days|weeks|months), daily_rate, start_after[], evidence, needs_review}`
  - `progress` (site daily progress report): `report_date?` → **202** job `purpose: "status"`, processed like a report upload and checked against all tasks of that day (`result.verification`)
- `GET /workplans` → plans (newest first, discarded hidden) with `summary`, `checks[]`, `item_count`
- `GET /workplans/{id}` → `{id, kind (baseline|replan), status (draft|approved|superseded), title, source, start_date, finish_date, days_per_week, items[], meta, risk, notes[], tasks[]}`
  - item: `{id, name, category, total_quantity, unit, done, duration_days (working days), rate (per working day), predecessors[], assignee, flags[] (duration_assumed|sequence_assumed), behind?, carried_over?}`; without a quantity an item is planned in `%`
  - task: `{id, work_date, activity_id, activity_name, unit, target, cumulative_target, cumulative_percent, day_number, days_total, assignee, status (planned|superseded), carried_over}`
  - risk: `{summary {start, finish, working_days, calendar_days, critical_path[], levels, peak_days[], finish_change_days?, finish_at_current_pace?, completion_date?}, checks[] {level, text}, activities[] {activity_id, score, level, reasons[], critical, float_days, start, finish, rate, unit}, method}`
- `PUT /workplans/{id}` `{items[], start_date?, days_per_week?}` (manager, drafts only) → recalculated plan
- `POST /workplans/{id}/approve` `{replace_schedule=true, default_assignee?}` · `POST /workplans/{id}/discard` · `POST /workplans/{id}/assign` `{assignee, activity_id?}` · `POST /workplans/replan` `{from_date?}` (409 when everything is complete) · `GET /workplans/{id}/tasks.csv`
- `GET /day?date=&assignee=` → `{date, today, live, plan, tasks[] (+ state planned|reported|confirmed|missed|rejected, verdict, done, report_id), other_tasks[], upcoming[], summary}`; engineers always get their own tasks
- PDFs (`lang=en|hi|te`: English labels, optionally with Hindi or Telugu underneath; 503 when no Edge/Chrome is available to print):
  - `GET /day/sheet.pdf?date=&assignee=&lang=`: day sheet with hand-fill *Done today* / *Remarks* columns and the sheet code `IS-<plan>-<yyyymmdd>-<username>`. Engineers always get their own; managers and viewers get one page per engineer when `assignee` is empty.
  - `GET /day/lookahead.pdf?from=&days=7&assignee=&lang=` (1–31 days)
  - `GET /workplans/{id}/report.pdf?lang=`: summary, checks, timeline, risk by activity, work items, daily targets
- A photo or scan of a filled day sheet can be submitted as the day report. OCR finds the sheet code, which sets `work_date` (if not in the future) and the engineer. The page goes to the vision model, which is told to read only the handwriting. Amounts equal to the printed target are flagged `needs_review`.
- `POST /daily-reports` multipart (engineer): `file` **or** `text`, `work_date?` (not in the future), `mode` → **202** job `purpose: "daily"`; `GET /daily-reports` (own reports for engineers, all for managers) with `verification` and `report_status`
- Verification (`result.verification`): `{work_date, tasks[] {task_id, activity_id, target, done, unit, verdict (met|ahead|partial|no_progress|not_reported|unchecked)}, unplanned[], notes[], summary, message}`
- `POST /reports/approve-batch` `{job_id?, report_ids?, only_matching=true}` (manager) → `{approved[], skipped[], replan, message}`; `replan` = `{deviations[], plan {id, title} | null, message, waiting?}`

## Project data
- `GET /project`, `GET /summary`, `GET /activities` (adds `predecessors[]`, `planned_start`, `planned_finish`, `duration_days`, `wbs`)
- `GET /reports` — each report includes AI provenance: `issue`, `extracted_activity`, `match_score`, `match_method`, `match_status` (`id_match|suggested|needs_mapping|manual`), `candidates[]`, `model`, `job_id`, `evidence_page`, `needs_review`, `warnings[]`
- `POST /reports` `{activity_id, text, progress, reporting_date}` → pending manual report
- `POST /reports/{id}/review` `{action: approve|reject, activity_id?, progress?, note?}` → `{status, corrections[], replan}` (`replan` is set for day-report items, see Day-wise planning)
- Reports from day reports also carry `plan {task_id, verdict, target, done, unit, label}`
- `GET /audit` — `{report_id, action, details, actor, created_at}`

## AI pipeline
- `POST /reports/upload` multipart `file`, `instruction?`, `mode=auto|text|vision`, `force?` → **202** job (or the existing job with `duplicate: true`)
- `GET /jobs`, `GET /jobs/{id}` → `status queued|running|done|failed`, `stage`, `method text|ocr|vision`, `model`, `error`, `result {document, extraction, created_reports[], skipped[]}`
- `POST /ai/analyse-image` — synchronous single-image question (no reports created). 503 Ollama down/model missing · 504 timeout · 502 bad output
- `GET /ai/status` — Ollama availability, installed/loaded models, warnings

### Extraction entry (model output after validation)
```json
{"activity_id": "A102 | null", "activity_text": "Block A foundation concrete", "progress": 60.0,
 "planned_progress": 80.0, "reporting_date": "2026-10-29", "issue": "Rain ...", "evidence": "Cumulative progress: 60%",
 "needs_review": false, "warnings": [], "page": 1,
 "match": {"activity_id": "A102", "score": 1.0, "method": "activity_id", "status": "id_match", "candidates": [...]}}
```
Missing values are `null`, never invented. Percentages outside 0–100 and unreadable dates become `null` with a warning. After extraction, the code also drops three kinds of value that are not in the source text, each with a warning:
- activity IDs that are not printed;
- dates that are not printed;
- percentages that are not written (100 / 0 are kept when the activity's lines say completed / not started).

## Site plans and quantities
- `POST /plans/upload` (manager) multipart `file` (image or PDF), `instruction?`, `mode=vision|text`, `force?` → **202** job with `purpose: "plan"`. Poll `GET /jobs/{id}`; list with `GET /jobs?purpose=plan`.
- Result: `plan {drawing_title, scale, drawing_date, answer, notes[], elements[]}`, `takeoff {totals[], category_totals[], other_dimensions[]}`, `draft_schedule[]`.
  - element (what the model read): `{name, category, dimension_type (length|width|area|volume|count|height|level|length_x_width|other), value, value2, unit, label_text, needs_review}`
  - total (calculated in code): `{name, category, measure, total, unit, parts, labels[], needs_review, suggestion {activity_id, score, status, current_quantity, unit_compatible}, candidates[]}`
- `GET /plans/{job_id}/draft-schedule.csv` (importable; dates/durations blank) · `GET /plans/{job_id}/takeoff.csv`
- `POST /activities/{id}/quantity` `{total_quantity, unit, source?}` (manager) → audited as `set_quantity`
- Reports by quantity: extraction entries carry `quantity_done` (cumulative), `quantity_today` (this period), `quantity_total`, `quantity_unit`. Progress = cumulative ÷ activity total (unit-converted); "today" quantities are added to the approved quantity, and flagged for review only when another report for the activity is still pending. `POST /reports` accepts `quantity_done` instead of `progress`.
- Activities expose `total_quantity`, `unit`, `actual_quantity`; reports expose `quantity_done`, `quantity_unit`.

## Schedules
- `POST /schedules/validate` / `POST /schedules/import` — CSV (UTF-8) or XLSX. Required: activity_id, name, planned_progress, actual_progress. Optional: predecessor (`;`-separated), planned_start, planned_finish, duration_days, wbs, total_quantity + unit. MS Project / P6 / BOQ headers are mapped. Form field `keep_missing=true` merges (predecessors may refer to existing activities) instead of replacing the baseline.
- `GET /schedules/versions`

## Analysis, prediction, export
- `GET /analysis/dependencies` — nodes with ES/EF/LS/LF, total float, critical flag, downstream list, `depth` (longest predecessor chain = graph column), `ancestors`; `critical_path`, `bottlenecks`
- `GET /site-model?plan_job=` — 3D model: `plot {length, width}`, `elements[] {id, name, kind (plot|building|road|drain|parking|…), length, width, floors, height, position [x,z] m, path [[x,z]…], quantity, activities[], progress, planned, status (complete|on_plan|behind|unlinked), risk_level}`, `source {type: site_plan|schematic}`, `unlinked_activities[]`. Built from the latest site-plan analysis (label positions and "G+n" floors from OCR) or schematically from activity names; activities are linked by name and top-level WBS group.
- `GET /analysis/impact/{activity_id}?delay_days=N` — affected successors and project delay
- `GET /predictions` — per activity `delay_probability`, `expected_delay_days`, `risk_score`, `risk_level`, `factors[]`, plus model version and hold-out metrics · `POST /predictions/train` (admin)
- `GET /export/report.xlsx` · `GET /export/{activities|reports|predictions|audit|jobs}.csv`
- Database views for Power BI: `v_activity_progress`, `v_report_pipeline`, `v_risk`, `v_day_plan` (every task with its plan's kind and status)

Errors: 401 sign in · 403 role · 404 not found · 409 review conflict · 413 too large · 415 unsupported type · 422 validation.
