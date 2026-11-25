# Architecture

```
Browser (React + Vite, frontend/src): design.css tokens (dark/light), Motion animations,
   React Three Fiber: BackgroundWorld (one canvas behind all screens) + lazy-loaded in-page 3D views
   │  /api (Vite dev proxy → 127.0.0.1:8000), JWT bearer token
   ▼
FastAPI (backend/app/main.py)
   ├─ auth.py         login, JWT, roles (viewer < engineer < manager < admin); each role gets its own screens
   ├─ planning.py     day-wise planning: DPR items → working-day CPM → daily targets → plan risk analysis,
   │                  approval, engineer day view, verification of day reports, deviations → draft re-plan
   ├─ plan_pdf.py     day sheets, look-aheads and plan reports: Jinja2 HTML (templates/) printed by headless
   │                  Edge/Chrome (Indic scripts shaped correctly; scripts and network blocked by CSP / resolver rules)
   ├─ schedules.py    CSV/XLSX schedule validation + import (baseline versions)
   ├─ pipeline.py     background analysis jobs (one at a time)
   │    ├─ documents.py   txt/docx/pdf/image → text pages; scanned pages → OCR (RapidOCR, PaddleOCR models)
   │    ├─ qwen_service.py Ollama client: text model for text/OCR, vision model for photos; JSON schema output
   │    └─ matching.py    activity ID → Sentence-Transformers cosine → top-3 + validation decision
   ├─ analysis.py     NetworkX dependency graph, CPM (float, critical path), downstream impact
   ├─ prediction.py   XGBoost delay classifier + regressor, risk score, per-prediction factors
   ├─ site_model.py   3D "digital twin lite": plan elements + linked activities, progress and risk
   ├─ exporting.py    Excel project report, CSV feeds
   └─ db.py           SQLAlchemy models, forward-only column migration, Power BI views, seed data
   ▼
SQLite (default, backend/infrasight.db) or PostgreSQL (docker compose)

Ollama (local, 127.0.0.1:11434)
   qwen3:4b-instruct-2507-q4_K_M  — text / OCR extraction
   qwen3-vl:4b-instruct           — images, site photos, drawings

pipelines/spark_progress_job.py — Spark SQL batch KPIs from the same database
ml/                             — golden-set generator, extraction evaluation, delay-model training
```

## Report pipeline

1. **Upload** (`POST /api/reports/upload`) stores the file under `backend/uploads/<sha256>` and creates an `analysis_jobs` row. The same file with the same question is not processed twice.
2. **Read** — text layer first; a PDF page with < 40 characters is rendered and OCR'd; an image is OCR'd and goes to the vision model only when OCR finds < 60 characters (or when the user picks *Vision model*).
3. **Extract** — Ollama with `format: <JSON schema>`, `temperature 0`, `num_ctx 8192`, `num_predict 2048`, `keep_alive 30m`. Output is validated (percentages 0–100, ISO dates). Then it is grounded against the text: an ID, date or percentage that is not in the document is dropped, because the 4B model was seen numbering entries itself, copying the prompt's example date and turning "1,050 sqm today" into 100 %. A cut-off (looping) answer is retried once with a "be brief" instruction. Invalid JSON is retried once; truncation, timeouts, missing models and an offline Ollama are reported as different errors.
4. **Match** — written activity ID → exact match; otherwise Sentence-Transformers cosine similarity against activity names. ≥ 0.80 and unambiguous → *suggested*; ≥ 0.40 → *needs mapping*; lower → not turned into a report.
5. **Guard** — no progress value, duplicates (same activity, date, progress) and decreasing cumulative progress are skipped with a reason.
6. **Review** — a manager approves, corrects (activity / progress) or rejects. Approval updates actual progress and writes an audit entry with the reviewer, model, match method and score.

## Day-wise planning workflow

1. **DPR → draft plan** (`POST /api/dpr/upload kind=project`, manager). The DPR is read like any document (text layer, OCR or vision). The model returns work items with the quantity, unit, stated duration, stated daily output and stated sequence, copied, never calculated (`qwen_service.DPR_SCHEMA`). `planning.items_from_dpr` turns them into plan items:
   - **Duration**: quantity ÷ daily output, else the stated duration (weeks and months converted with the working week), else quantity ÷ a typical one-crew output for that kind of work (`planning.PRODUCTIVITY_NORMS`, flagged `duration_estimated`), else 10 working days flagged `duration_assumed`.
   - **Dense BOQs**: a DPR is read in short sections (`DPR_CHUNK_CHARS` 3,500, up to `DPR_MAX_CHUNKS` 12), with a larger answer budget (`DPR_NUM_PREDICT` 4,096) and time-out (`DPR_TIMEOUT` 1,200 s), and without a quote per item.
   - **Long PDFs**: all text pages are loaded (only scanned pages are capped at 20). A quick check (construction quantities and BOQ words per 1,000 characters) stops clear non-DPRs in seconds. The model then reads the sections with the most planning content first, and stops if the 2 richest hold no work items.
   - **Sequence**: the stated sequence, resolved by name; if none is stated, the usual construction order by category, flagged `sequence_assumed`. Cycles are broken with a note.
2. **Schedule and targets**: CPM in working days on a 5/6/7-day week, with even daily targets (the last day takes the rounding remainder).
3. **Risk analysis** (`planning.assess`): every score has stated reasons:
   - critical path;
   - assumed duration or sequence;
   - no quantity;
   - shortfall carried over;
   - required output above the output the site has achieved;
   - reported issues;
   - delay-model risk;
   - long activities;
   - workload peaks.

   The plan-level checks cover finish after the DPR completion date, finish change vs the approved plan, finish at the current pace, assumed durations, the busiest day and unassigned items.
4. **Approval** (manager): a baseline plan becomes the schedule (`schedules.import_schedule`, versioned). Future tasks of older plans are superseded. Tasks are assigned to engineers (automatically when there is only one). From the first approval, the project runs on real dates (`prediction.as_of_date`), and planned % comes from the approved baseline plan.
5. **My day** (`GET /api/day`): engineers see only their tasks.
6. **Day report** (`POST /api/daily-reports`): the normal extraction pipeline runs without the targets in the prompt. Then `planning.verify_job` compares each reported item with that day's task:
   - done today = reported cumulative − the larger of approved progress and earlier pending reports;
   - the verdict is *met* (≥ 95 %), *ahead* (≥ 120 %), *partial*, *no progress*, *not reported* or *unplanned*.
7. **Confirmation**: the manager approves reports (individually, or `POST /api/reports/approve-batch` for everything that matches the plan). When no day-report items remain pending, `planning.after_review` compares approved progress with the plan. If an activity differs by more than half a day's target, a **draft re-plan** is built:
   - remaining work at the planned daily output;
   - shortfalls carried over and flagged;
   - activities already in progress start at once.

   The manager then approves it like the first plan.

## Design decisions

- **CPU-first.** The development laptop has no usable GPU. OCR + a 4B text model is much faster than a vision model, so vision is the fallback, not the default.
- **Human in the loop.** AI output never changes progress directly, and no plan reaches engineers before a manager approves it.
- **The model reads; the code plans.** Durations, dates, targets, risk scores and plan checks are deterministic and explained, so a 4B model on a CPU is enough and every number can be audited.
- **Instruct models only.** Thinking variants spend the output budget on hidden reasoning and return empty JSON (measured: 216 s, empty content).
- **Synthetic ML data is labelled as such** everywhere it appears (API, UI, export).
- **Schema changes** use a small forward-only migration (`db._add_missing_columns`). Adopt Alembic before renaming or dropping columns.

## Known limits

Single project; finish-to-start links without lag; no public-holiday calendar; daily targets are spread evenly; planned progress comes from the approved day-wise plan (the demo baseline fixtures are used until one is approved); re-plans use approved progress only; delay model trained on synthetic data; Spark job is a bounded local batch, not a cluster deployment.
