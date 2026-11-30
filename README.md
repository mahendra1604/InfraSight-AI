# InfraSight AI

Infrastructure project progress monitoring: daily site reports (text, Word, PDF, scans, photos) are read by a **local LLM**, matched to schedule activities with **Sentence Transformers**, verified by a project manager, and turned into progress, **critical-path / downstream-impact analysis** and **XGBoost delay-risk predictions**. Everything runs on a laptop; no data leaves the machine.

See `InfraSight AI.docx` for the project report, `PROJECT_ANALYSIS_AND_LLM_PLAN.md` for the LLM diagnosis and plan, and `docs/` for architecture, API contracts and the six-member team plan.

## Setup (Windows, PowerShell, from the project folder)

Requirements: Python 3.13, Node.js 24, [Ollama](https://ollama.com/download/windows). Optional: Java 8+ for the Spark job.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt

# Local models (instruct = no hidden "thinking"; ~5.8 GB total)
ollama pull qwen3:4b-instruct-2507-q4_K_M
ollama pull qwen3-vl:4b-instruct
```

Recommended Ollama settings for a CPU-only laptop. Set them once, then quit and restart Ollama from the tray:

```powershell
setx OLLAMA_CONTEXT_LENGTH 8192; setx OLLAMA_KEEP_ALIVE 30m; setx OLLAMA_MAX_LOADED_MODELS 1; setx OLLAMA_FLASH_ATTENTION 1
```

Install the web app once with `cd frontend; npm.cmd ci`.

**Start everything: double-click `start.cmd`**, or run `.\start.cmd` in the project folder. It:
- checks the Python environment, the frontend packages, Ollama and both models;
- starts Ollama if it is not running;
- warns when the laptop is on battery (the AI is about 3× slower then);
- uses the next free port when 8000 or 5173 is taken, which avoids `WinError 10013`;
- starts the backend and the web app in two windows, then opens the browser.

`.\start.cmd -Check` only runs the checks. To start by hand instead, use two terminals:

```powershell
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```
```powershell
cd frontend
npm.cmd run dev
```

Open http://localhost:5173 and sign in with a demo account shown on the login page: `admin/admin123`, `manager/manager123`, `engineer/engineer123` or `viewer/viewer123`. API docs: http://127.0.0.1:8000/docs. (Avoid `--reload` while AI jobs run: it keeps the old code alive until they finish.) Copy `.env.example` to `.env` to change settings (loaded automatically). `AUTH_ENABLED=false` skips login.

The first start migrates an existing `backend/infrasight.db` in place (new columns and tables, existing data kept). It also downloads the 90 MB matching model on the first analysis and trains the delay model on the first risk request (a few seconds).

## Online for the whole team (free)

The website and database can run in the cloud while the AI keeps running on the laptop. Uploads made while the laptop is off wait and are read when it is on again. See **[docs/deploy.md](docs/deploy.md)**: Render (website, free), Neon (PostgreSQL, free), and `worker.cmd` on the laptop (the AI reader). On one computer, `start.cmd` works as before.

## How the team works: roles and the day-wise plan

```
Manager uploads the DPR ──► AI reads the work items ──► code builds a day-wise plan + risk analysis
        ▲                                                         │
        │                                     manager edits, assigns engineers, approves
        │                                                         ▼
 manager approves  ◄── draft re-plan if progress is off plan ◄── engineers see "My day" and submit day reports
 the re-plan                                                      │
                                       AI reads each day report; code checks it against that day's targets;
                                       manager confirms (one click for everything that matches the plan)
```

| Role | Screens | What they do |
|---|---|---|
| **Site engineer** | My day, My reports, Overview, Team | Picks the project they work on (if they are on more than one); sees only their own tasks and targets for the day; prints a **day sheet** (PDF with columns to fill in by hand) and a 7-day look-ahead; submits the day report as typed text, a photo of the filled sheet, a scan, PDF or Word file; sees how it compared with the plan. *My day* says when there is also work for them today in another project. |
| **Project manager** | Projects, Overview, Project DPR, Day plans, Report review, Site plans, Activities, Dependencies, Delay risk, Schedule, Audit trail, Team | Creates projects; uploads each project's Detailed Project Report (or a site daily progress report); reviews the draft plan and its risk analysis; edits durations, links and engineers; approves plans; confirms what the AI read; builds the project team. Sees only the projects on whose team they are. |
| **Admin** | Everything the manager has, plus Users | Sees every project. Adds engineers and other accounts, puts them on project teams, changes roles, resets passwords. |
| **Viewer** | Projects, Overview, Day plans, Activities, Dependencies, Delay risk, Schedule, Audit trail, Team | Read-only, for the projects they are on. |

### Projects

The portal holds several projects at once, and every screen shows one of them: the project chosen in the sidebar's project switcher.

- **One project at a time.** Plans, day sheets, reports, review, risk, schedule, exports and the audit trail all belong to the open project. A report can only match activities of its own project, and approving one project's plan never touches another project.
- **Teams decide who sees what.** The admin sees every project. Everyone else sees only the projects whose team they are on (*Team* page, or *Users* → *Projects* when the account is created). An engineer given work in a plan joins that project's team automatically.
- **Activity IDs carry the project code.** A DPR read into project `NH13` gives `NH13-W01`, `NH13-W02` …, and a schedule file imported into it gets the same prefix, so two projects never share an activity.
- **New projects** come from *Projects* → *New project*, or straight from *Project DPR* → *A new project* when the DPR is for a project that is not in the portal yet.
### Site office features (v0.7)

- **Notifications.** The bell in the header lists what each person has to act on, from every project they are on:
  - a draft plan is ready;
  - a plan was approved (with the engineer's own tasks);
  - you were assigned work;
  - a day report arrived, or yours was reviewed;
  - a draft re-plan is ready;
  - a hindrance was reported;
  - you were added to a team.

  Clicking a message opens that project and screen.
- **Day-report board and reminders.** The Overview shows who has sent today's day report and who has not, with the plan check of each. Managers can remind one engineer or everyone missing. After 18:00 (`REMINDER_HOUR`) everyone still missing gets one automatic reminder.
- **Hindrance register.** Engineers report what stopped or slowed the work: land, utilities, drawings, rain, material, labour, equipment, payment, clearances, agitation. Each entry records who it is attributable to (client, contractor, third party, force majeure), from when to when, and whether work stopped or slowed.
  - The register counts working days lost per party and an extension-of-time indicator: days stopped, not because of the contractor, on the whole site or the critical path.
  - Open hindrances feed the plan risk analysis, the re-plan and the delay model.
  - Report review offers *Log as hindrance* for any issue a day report mentions.
  - CSV export.
- **Working calendar per project.** Holidays, non-working seasons (monsoon) and site closures are skipped by every plan and re-plan (*Team* page). *Add national holidays* adds Republic Day, Independence Day and Gandhi Jayanti; movable festivals are entered by the manager. A holiday added after approval is flagged until a re-plan moves the work.
- **Weighted progress and the S-curve.** Project progress is weighted by planned working days, or by weights a manager enters per activity (for example BOQ amounts) on *Activities*. The Overview shows planned vs actual cumulative progress over time, SPI and a straight-line forecast finish, with a table view.
- **Weekly client report (PDF).** Progress and the S-curve, activity progress with this week's change, work confirmed this week, day reports received, hindrances, delay risk, next week's plan and site photos. Overview → *Weekly report (PDF)*.
- **Site photos.** Photos are filed under a day and an activity from My day (the phone camera opens directly), or from the Photos page.
  - The phone's own time and GPS position are kept, and a photo taken on another day is marked.
  - Report review shows the photos of the activity and day being reviewed.
- **Works on site with poor signal.** The app can be installed on a phone (manifest and service worker; needs https, or localhost). My day keeps the last copy of each day it showed. A day report or photos sent without a connection wait on the device and go out automatically when it is back. To try it from a phone on the same Wi-Fi, run the frontend with `npm.cmd run dev -- --host`. Over plain http on a LAN address, the outbox and saved days work, but installing needs https.

- **Existing data was moved into projects** on the first start of v0.6: each plan read from a DPR became its own project; everything else went to the *Riverside Infrastructure (demo)* project. The API takes the project from the `X-Project-Id` header (or `?project=`).

What the AI does and what the code does are kept apart so every number can be checked:

- **The model only reads.** From a DPR it copies work items, quantities, units, any stated duration or daily output, and the stated sequence. From a day report it copies what was done. It never sees the day's targets, so it cannot "report the plan back".
- **The code plans and checks.** Durations come from quantity ÷ the stated daily output, or the stated duration. A BOQ quantity without either uses a typical one-crew output for that kind of work (for example earthwork 250 m³/day, kerbs 80 m/day, reinforcement 2 t/day), flagged *estimated* for the manager to confirm. Anything else gets 10 working days, flagged *assumed*. The code also handles the usual construction order when the DPR states none, CPM dates on a 5/6/7-day working week, even daily targets, the plan risk analysis, the plan check of each day report (*met, ahead, partly done, no progress, not reported, not in the plan*) and the re-plan that carries shortfalls forward.
- **The manager decides.** A plan reaches engineers only after approval; reported progress changes the project only after confirmation; every decision is in the audit trail.

## Try the complete flow

1. Sign in as **manager** → **Project DPR** → *Detailed Project Report* → choose *A new project* and name it (for example *Ring Road Package 2*), then upload `data/samples/sample_dpr.txt` (or paste text). The project is created and opened; the model reads 9 work items; InfraSight builds a draft plan with dates, daily targets and a risk analysis.
2. **Day plans** → check the risk analysis (critical path, assumed durations, busiest days, finish vs the DPR completion date), edit a duration or an engineer, *Save and recalculate*, then **Approve plan**. The activities become the project schedule.
3. Sign in as **engineer** → **My day** shows today's tasks and targets. Write the day report (or *Start from my task list*, or attach `data/samples/sample_day_report.txt`) → *Submit day report*. The AI reads it and InfraSight shows the plan check per task.
4. Back as **manager** → **Report review** → *Approve all that match the plan*, then decide the rest one by one. When confirmed progress is off the plan, a **draft re-plan** appears (shortfalls carried over, finish date change, the site's achieved output vs the plan) → approve it on **Day plans**. No DPR yet? *Re-plan now* plans the remaining work of the current schedule.
5. **Project DPR** → *Site daily progress report* checks a whole-site report against the day's plan; *Approve all values and re-plan* does both steps at once.
6. Sign in as **admin** → **Users** → add a second engineer and tick the project, then assign activities to them on **Day plans**. Switch projects in the sidebar: each one shows only its own plans and reports, and the **Projects** page lists them all with what needs attention in each.
7. **Printed plans (PDF)**. The labels are in English, with Hindi or Telugu underneath if you pick one of those languages.
   - **My day** → *Day sheet (PDF)*: the day's tasks and targets, empty *Done today* and *Remarks* columns to fill in by hand, watch-outs, the next days and signature lines.
   - **My day** → *Next 7 days (PDF)*: the look-ahead.
   - **Day plans** → *Day sheets (PDF)* prints one page per engineer for the morning briefing, and *Report (PDF)* gives the whole plan (summary, risk analysis, timeline, work items, every daily target).
8. **Filled sheet as the day report**: photograph the filled day sheet and attach it on **My day**. The printed sheet code (for example `IS-3-20261125-engineer`) tells InfraSight the day and the engineer. The vision model then reads only the handwritten *Done today* and *Remarks*, never the printed targets. An amount equal to its printed target is flagged so the manager checks the handwriting.

The earlier single-report flow still works:

1. **Report review** → approve A102 at 60 % (or correct the activity/progress first). The audit trail records the reviewer, model, match method and score.
4. **Dependencies** → critical path and float; simulate a 7-day slip of A103 and see the project finish move.
5. **Delay risk** → probability of delay, expected slip and main factors per activity; download the Excel project report.
6. **Schedule** → validate and import `data/samples/schedule_extended.csv` (17 activities, multiple predecessors, quantities).
7. **Site plans** → upload `data/samples/site_plan.png` → the model reads the printed dimensions; code builds the quantity take-off (drains 450 m, road 300 m, Block A 600 m² …). Apply a quantity to an activity, download the draft schedule, and import it with *Keep existing activities* ticked.
8. **Report by quantity** → in *Report review → Add a manual report* choose *By quantity* (e.g. 252 m³ of 420 m³ → 60 %), or upload a diary saying "laid 45 m of drain today": the system converts it to cumulative progress.
9. **3D views** → the Overview shows the site in 3D: buildings rise floor by floor to their approved progress, roads and drains fill along their length, high-risk elements pulse red; click an element for its activities. On **Dependencies**, the 3D graph glows along the critical path; *Simulate* spreads a delay through it in red. Share a what-if with a link such as `#/dependencies?simulate=A102&days=10`. The header's **Motion on/off** switch turns all animation off (it also follows the Windows "reduce animations" setting), and 3D pauses automatically while an AI job is running.

## What is implemented (report modules)

| Module (report) | Implementation | Status |
|---|---|---|
| User management | JWT login, 4 roles with their own screens, admin user management (add, role, password reset, delete), project teams (who can open which project), reviewer identity in the audit trail | ✅ |
| Site office (v0.7) | Notifications and day-report reminders, reporting board, hindrance register with extension-of-time indicator, per-project holiday calendar, weighted progress and S-curve, weekly client PDF, site photos with EXIF time/GPS, installable offline-friendly engineer view | ✅ |
| Projects | Several projects in one portal; project switcher; portfolio page; teams; every API call scoped to one project (`X-Project-Id`); activity IDs prefixed with the project code; automatic move of older data into projects | ✅ |
| Day-wise planning | DPR → work items (LLM) → durations, sequence, CPM dates and daily targets (code) → plan risk analysis → manager approval → engineer day reports checked against the day's targets → automatic draft re-plan | ✅ |
| Schedule management | CSV/XLSX import per project, P6/MS Project header mapping, multiple predecessors, baseline versions | ✅ |
| Report management | Upload txt/docx/pdf/png/jpg/webp/tiff/bmp, stored by SHA-256, background jobs, duplicate detection | ✅ |
| OCR processing | RapidOCR (PaddleOCR models, ONNX Runtime) for scans and scanned PDF pages | ✅ |
| NLP processing | Ollama `qwen3:4b-instruct` (text/OCR) and `qwen3-vl:4b-instruct` (photos), JSON-schema output, validation, retry | ✅ |
| Activity matching | ID match → Sentence Transformers (all-MiniLM-L6-v2) top-3, validation decision | ✅ |
| Progress monitoring | Planned vs actual, variance, human-approved cumulative progress; progress by % **or by quantity** (m, m², m³, nos … with unit conversion) | ✅ |
| Site plans (drawings) | Vision + OCR reads printed dimensions; code computes the quantity take-off; apply quantities to activities; draft schedule CSV | ✅ |
| Dependency analysis | NetworkX DAG, CPM (ES/EF/LS/LF, float), critical path, bottlenecks, downstream impact simulation | ✅ (FS links) |
| Delay prediction / Risk | XGBoost classifier + regressor, per-prediction factors, risk score | ✅ (synthetic training data) |
| Dashboard | React app (17 screens, shown per role), one design system (dark/light), shared 3D background world, fully animated (Motion) · **3D site model** ("digital twin lite") and **3D dependency graph** (React Three Fiber) · Power BI via `v_activity_progress`, `v_report_pipeline`, `v_risk` views and CSV exports | ✅ / Power BI file to build |
| Audit trail | Reviewer, time, model, match method/score, corrections, notes | ✅ |
| Big data | Spark SQL batch KPI job with throughput test (`pipelines/`) | ✅ (local mode) |
| Report generation | Excel project report (summary, activities, risk, reports, audit). PDF day sheets, look-aheads and day-wise plan reports in English, English + Hindi or English + Telugu, printed by headless Edge/Chrome. | ✅ |

## Look and feel

- **One design system** (`frontend/src/design.css`): dark *Blueprint Command Center* by default, plus a light theme. Switch with the **Dark/Light** button in the header (or open the app with `?theme=light`).
- **One 3D world behind every screen**: the camera moves per screen (aerial on Overview, top-down blueprint on Site plans, along a time tunnel on Schedule, above a network on Dependencies, red-tinted on Delay risk, its own angle on My day, Project DPR and Day plans). Hovering a report in *Report review* lights up its building.
- **In-page 3D**: digital twin (Overview, Site plans "Plan → 3D"), progress skyline (Activities), 3D dependency graph and what-if (Dependencies), risk landscape (Delay risk), 3D Gantt (Schedule).
- **Present** button: hides the panels for an automatic camera tour of the project, or free camera; Esc to exit. Good for the examiners' demo.
- **Motion on/off** turns every animation off (also follows the Windows "reduce animations" setting). The background renders at 30 fps and lower resolution, and all 3D pauses while an AI job is running.

## Measured results

All measured on a CPU-only laptop (Ryzen 5 5600H, 16 GB RAM):

- **LLM before vs. after:** 216.8 s with empty output → 35–55 s per typical report with all fields correct (`PROJECT_ANALYSIS_AND_LLM_PLAN.md`).
- **Golden set (15 docs, 37 values):** v1 precision/recall 0.881, progress accuracy 0.919. v2 after fixes: 1.0 on all metrics, p50 ≈ 35–49 s (`ml/EVAL_RESULTS.md`). v2 is optimistic because the fixes were tuned on the same set; use a fresh held-out set for the final report.
- **Delay model (synthetic hold-out):** ROC-AUC 0.946, F1 0.88, MAE 3.2 days.
- **Spark SQL:** 2 million report rows aggregated in 15.9 s (≈ 126 k rows/s, local mode).
- **DPR → day-wise plan** (`data/samples/sample_dpr.txt`, 9 BOQ items): read in 199 s on mains power; 9/9 items, quantities, units and durations correct; 5/5 stated sequence links. One invented link was removed by the sequence check. On battery, Windows throttles the CPU and the same request took more than 600 s, so read DPRs while plugged in.
- **Day report check** (`data/samples/sample_day_report.txt`): "1,050 sqm cleared today" → *partly done*, 1,050 of 1,200 m² (88 %). What the model invented in these runs is now dropped in code: a date not printed in the report (it copied the prompt's example date), and a percentage not written in it (it turned "1,050 sqm cleared today" into 100 %). The progress then comes from the quantity (10.9 %). A looping answer is retried once.
- **Site plan take-off** (`data/samples/site_plan.png`, vision model, 3–5 min on CPU): printed labels read correctly in every run; 6/6 totals in 2 of 4 runs. The weak point is assigning an unnamed dimension ("180 m") to the right element, so quantities are always confirmed (and editable) by a manager before they are applied.

## Tests

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest            # 166 unit + API tests (LLM mocked), ~1-3 min (longer on battery)
$env:TEST_DATABASE_URL = "postgresql://USER:PASSWORD@HOST/postgres"   # optional: run them on PostgreSQL (one database per test)
..\.venv\Scripts\python.exe -m pytest -m live    # 3 tests with the real Ollama models, ~8 min
cd ..\frontend
npm.cmd run build
```

Evaluation and training: see `ml/README.md`. Spark: see `pipelines/README.md`.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "Ollama is not running" | Start the Ollama app; check `http://127.0.0.1:11434/api/version`. |
| "Model … is not installed" | Run the `ollama pull` command shown in the message. |
| "did not finish within 600 s" | The model is running but too slow: close other apps (needs ~5 GB free RAM), use *Automatic* mode, raise `OLLAMA_TIMEOUT`. |
| Empty answer / "only hidden reasoning" | A thinking model is configured. Use the `-instruct` tags above (`qwen3-vl:8b` is a thinking model). |
| "output was cut off" | Very long page: split the document or raise `OLLAMA_NUM_PREDICT`. |
| pytest `PermissionError` on Temp | Already handled by `backend/pytest.ini` (`--basetemp=.pytest-tmp`). |
| 3D view is slow or blank | Turn **Motion off** in the header (static 3D), update the graphics driver, or use the 2D graph button. 3D needs WebGL (any modern browser). |
| Backend on another port | `$env:API_URL = 'http://127.0.0.1:8010'; npm.cmd run dev -- --port 5180` |
| `WinError 10013` when starting uvicorn | Another program already uses the port (find it with `Get-NetTCPConnection -LocalPort 8000`). Start the backend with `--port 8001` and the frontend with `$env:API_URL = 'http://127.0.0.1:8001'; npm.cmd run dev`. |
| `ollama` is not recognised in a terminal | The terminal was opened before Ollama was installed. Reopen VS Code, or run `$env:Path += ";$env:LOCALAPPDATA\Programs\Ollama"`. |
| An engineer sees no tasks | No plan is approved yet, or their activities are assigned to someone else (manager: **Day plans** → Engineer column). |
| HTTPS errors: `SEC_E_UNTRUSTED_ROOT` (git push), `SELF_SIGNED_CERT_IN_CHAIN`, failed `ollama pull` or downloads | The Wi-Fi network's firewall intercepts secure connections (it presents its own "Appliance_Certificate"). Use a phone hotspot or home network for GitHub, model downloads and installs, or ask the network admin to exclude github.com, api.anthropic.com, claude.ai, ollama.com and huggingface.co from SSL inspection. Never turn certificate checks off. The app itself runs offline. |
| DPR upload: "does not look like a DPR scope of work", or "No work items … were not read" | The file is not a scope of work or BOQ, for example an audit report or a consultancy RFP. Clear cases are stopped in seconds. Otherwise the 2 sections with the most quantities are read first, and if they hold no work items the rest is skipped. The message includes the model's own summary of the document. Upload the DPR's scope of work, BOQ or work programme pages, or paste them. If the work items are really in it, click **Read it anyway**. Long PDFs: text pages are all read, then the 8 sections with the most quantities go to the model (30–60 s each); cover and other image-only pages are skipped in *Automatic* mode. |
| Code changes or a restart seem to have no effect while an AI job runs | `--reload` waits for running background jobs before restarting, so the old code keeps serving. Stop the backend (Ctrl+C) and start it again; interrupted jobs are marked failed and can be uploaded again. |

## Docker (optional)

`docker compose up --build` starts PostgreSQL and the API. Ollama keeps running on the host and is reached at `host.docker.internal:11434`. Run the frontend normally. Do not run both API alternatives on port 8000.

## Limits

One project at a time; finish-to-start links without lag; the working-day calendar has no public holidays yet; daily targets are spread evenly over an activity's days; until a day-wise plan is approved, planned percentages are the demo baseline fixtures (afterwards they come from the approved plan); the delay model is trained on a documented synthetic dataset until real project history is available. Re-plans use approved progress only, so confirm pending day reports before re-planning. AI output is decision support and always requires review.
