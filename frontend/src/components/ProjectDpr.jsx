import React, { useEffect, useState } from 'react';
import { AlertTriangle, CalendarRange, CheckCheck, ClipboardList, FileSearch, FolderPlus, RefreshCw, Upload } from 'lucide-react';
import { fmtDate, post, postForm, request } from '../api';
import { JobTracker } from './Analyse';

const DOC_TYPES = '.txt,.md,.docx,.pdf,.png,.jpg,.jpeg,.webp,.tif,.tiff,.bmp';
export const todayIso = () => new Date().toLocaleDateString('en-CA');
const MODES = [['auto', 'Automatic'], ['text', 'Text / OCR only'], ['vision', 'Vision model']];
const KINDS = {
  project: {
    label: 'Detailed Project Report', icon: CalendarRange, eyebrow: 'DPR → DAY-WISE PLAN',
    title: 'Build the day-wise plan from a Detailed Project Report',
    text: 'The local model reads each work item, its quantity and unit, any stated duration or daily output, and the stated sequence. '
      + 'InfraSight then works out durations, dates and daily targets on a working-day calendar and runs a risk analysis. '
      + 'You review and approve the draft before engineers see it. Long PDFs are checked first; then up to 12 short sections '
      + 'with the most quantities are read (richest first), about 30–90 s each on this computer. Uploading only the scope-of-work / BOQ pages is fastest.',
    placeholder: 'Or paste the scope of work / BOQ, e.g.\nProject: Ring Road Package 2. Start: 01/12/2026. Completion: 31/03/2027.\n1. Site clearing – 2000 sqm @ 1000 sqm/day\n2. Earthwork excavation – 600 cum @ 100 cum/day\n3. Drain D1 laying – 300 m @ 25 m/day, after excavation',
  },
  progress: {
    label: 'Site daily progress report', icon: ClipboardList, eyebrow: 'SITE DPR → CHECK & RE-PLAN',
    title: 'Check a site daily progress report and re-plan',
    text: 'The model reads cumulative progress, quantities and issues for every activity. Each value is matched to the schedule and '
      + 'checked against that day\'s plan. Approve the values, and InfraSight prepares a re-plan for the remaining work.',
    placeholder: 'Or paste the site report, e.g.\nDate: 24/11/2026\nSite clearing: 2000 sqm completed (100%).\nEarthwork excavation: 160 cum done so far. Issue: excavator breakdown 2 h.',
  },
};

export function ProjectDprPage({ ai, project, onChanged, openPlan, openReview, onProjectCreated, initialJob }) {
  const [kind, setKind] = useState('project');
  const [file, setFile] = useState(null);
  const [text, setText] = useState('');
  const [startDate, setStartDate] = useState('');
  const [days, setDays] = useState('6');
  const [reportDate, setReportDate] = useState(todayIso());
  const [mode, setMode] = useState('auto');
  const [question, setQuestion] = useState('');
  const [activeJob, setActiveJob] = useState(initialJob || null);
  const [target, setTarget] = useState('current');   // 'current' or 'new' (a DPR for a project not in the portal yet)
  const [newName, setNewName] = useState('');
  const [newCode, setNewCode] = useState('');
  const [jobs, setJobs] = useState([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [notDpr, setNotDpr] = useState(false);
  const info = KINDS[kind];
  const onFinished = (job) => {
    setNotDpr(job.purpose === 'dpr' && job.status === 'failed' && (job.error || '').includes('does not look like a DPR'));
    onChanged(); loadJobs();
  };

  const loadJobs = () => Promise.all([request('/jobs?purpose=dpr&limit=10'), request('/jobs?purpose=status&limit=10')])
    .then(([a, b]) => setJobs([...a, ...b].sort((x, y) => y.id - x.id).slice(0, 12))).catch(() => {});
  useEffect(() => { loadJobs(); }, []);

  const newProject = kind === 'project' && target === 'new';
  async function submit(force = false) {
    setBusy(true); setError(''); setMessage(''); setNotDpr(false);
    try {
      const job = await postForm('/dpr/upload', {
        kind, file: file || undefined, text: file ? undefined : text, mode, instruction: question || undefined,
        start_date: kind === 'project' && startDate ? startDate : undefined, days_per_week: kind === 'project' ? days : undefined,
        report_date: kind === 'progress' ? reportDate : undefined, force: force ? 'true' : undefined,
        new_project: newProject ? newName.trim() : undefined, new_project_code: newProject && newCode.trim() ? newCode.trim() : undefined,
      });
      if (job.project) {   // the DPR went into a new project: open it and keep following the job there
        setTarget('current'); setNewName(''); setNewCode('');
        onProjectCreated?.(job.project, job.id);
        return;
      }
      setActiveJob(job.id);
      if (job.duplicate) setMessage(job.message);
      loadJobs();
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  async function approveAndReplan(job) {
    setBusy(true); setError(''); setMessage('');
    try {
      const batch = await request('/reports/approve-batch', post({ job_id: job.id, only_matching: false }));
      let replan = batch.replan;
      if (!replan) {   // no approved plan yet: the first plan is built from this progress
        try { replan = { plan: await request('/workplans/replan', post({})) }; } catch (e) { if (e.status !== 409) throw e; }
      }
      setMessage(`${batch.message} ${replan?.message || ''}`.trim());
      onChanged();
      if (replan?.plan?.id) openPlan(replan.plan.id);
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  const ready = (file || text.trim()) && (!newProject || newName.trim().length >= 2);
  return <>
    {!ai?.available && (ai?.mode === 'remote'
      ? <div className="notice" role="status"><AlertTriangle size={16}/> The AI reader (laptop) is offline. You can still upload: the file is kept
        and read as soon as the laptop is on{ai.queued ? ` (${ai.queued} upload(s) waiting)` : ''}.</div>
      : <div className="error" role="alert"><AlertTriangle size={16}/> Ollama is not running. Start the Ollama app; uploads will fail until it is available.</div>)}
    <section className="panel">
      <div className="segmented kind-switch">{Object.entries(KINDS).map(([key, k]) => <button key={key} className={kind === key ? 'active' : ''}
        onClick={() => { setKind(key); setMessage(''); }}><k.icon size={13}/> {k.label}</button>)}</div>
      <span className="eyebrow">{info.eyebrow}</span>
      <h2>{info.title}</h2>
      <p className="muted">{info.text}</p>
      <div className="dpr-target">
        <span className="eyebrow">{kind === 'project' ? 'PLAN GOES INTO' : 'REPORT IS CHECKED IN'}</span>
        {kind === 'project' && onProjectCreated ? <div className="segmented">
          <button className={target === 'current' ? 'active' : ''} onClick={() => setTarget('current')}>{project ? `${project.code} · ${project.name}` : 'This project'}</button>
          <button className={target === 'new' ? 'active' : ''} onClick={() => setTarget('new')}><FolderPlus size={13}/> A new project</button>
        </div> : <strong>{project ? `${project.code} · ${project.name}` : 'This project'}</strong>}
        {newProject && <div className="form-row">
          <label className="field">New project name<input value={newName} maxLength={200} required placeholder="e.g. Demwe – Brahmakund section of NH-13"
            onChange={(e) => setNewName(e.target.value)}/></label>
          <label className="field">Code (optional)<input value={newCode} maxLength={8} placeholder="auto, e.g. NH13" onChange={(e) => setNewCode(e.target.value.toUpperCase())}/>
            <small className="muted">Activity IDs become CODE-W01, CODE-W02 …</small></label>
        </div>}
      </div>
      <div className="upload-form">
        <label className="dropzone">
          <FileSearch size={22}/>
          <span>{file ? <><strong>{file.name}</strong> · {(file.size / 1024).toFixed(0)} KB <button type="button" className="linklike" onClick={(e) => { e.preventDefault(); setFile(null); }}>remove</button></>
            : 'Choose a .docx, .pdf, .txt or a scan / photo of the document'}</span>
          <input type="file" accept={DOC_TYPES} onChange={(e) => { setFile(e.target.files[0] || null); setMessage(''); }}/>
        </label>
        {!file && <label className="field">…or paste the text<textarea rows="5" value={text} maxLength={100000} placeholder={info.placeholder}
          onChange={(e) => setText(e.target.value)}/></label>}
        <div className="form-row">
          {kind === 'project' ? <>
            <label className="field">Start date (optional)<input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)}/>
              <small className="muted">Empty: the DPR's start date, or the next working day.</small></label>
            <label className="field">Working days per week<select value={days} onChange={(e) => setDays(e.target.value)}>
              <option value="6">6 (Mon–Sat)</option><option value="5">5 (Mon–Fri)</option><option value="7">7 (every day)</option></select></label>
          </> : <label className="field">Report date<input type="date" value={reportDate} max={todayIso()} onChange={(e) => setReportDate(e.target.value)}/>
            <small className="muted">Used when the report itself has no date.</small></label>}
          <label className="field">Reading mode<select value={mode} onChange={(e) => setMode(e.target.value)}>
            {MODES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        </div>
        <details className="advanced"><summary>Question for the model (optional)</summary>
          <textarea rows="2" value={question} maxLength={2000} onChange={(e) => setQuestion(e.target.value)}
            placeholder="Example: Only plan the civil works; ignore electrical items."/></details>
        <div className="actions">
          <button className="primary" disabled={!ready || busy} onClick={() => submit(false)}><Upload size={16}/> {busy ? 'Uploading…' : newProject ? 'Create project and read DPR' : kind === 'project' ? 'Read DPR and build plan' : 'Read and check report'}</button>
          {message.includes('already') && <button onClick={() => submit(true)} disabled={busy}><RefreshCw size={14}/> Read it again anyway</button>}
        </div>
        {message && <p className="notice">{message}</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </div>
    </section>
    {notDpr && <div className="replan-note has-plan">
      <p>The quick check stopped this file before spending minutes on it. If it really holds the work items, read it anyway
        (up to 12 short sections with the most quantities, about 30–90 s each).</p>
      <button className="primary" disabled={busy || !ready} onClick={() => submit(true)}><RefreshCw size={14}/> Read it anyway</button>
    </div>}
    {activeJob && <JobTracker key={activeJob} jobId={activeJob} onFinished={onFinished} onReview={openReview}
      onOpenPlan={openPlan} actions={(job) => job.purpose === 'status' && job.result?.created_reports?.length > 0 &&
        <button className="primary" disabled={busy} onClick={() => approveAndReplan(job)}><CheckCheck size={16}/> Approve all values and re-plan</button>}/>}
    <section className="panel">
      <div className="section-title"><h2>Recent DPRs and site reports</h2><button onClick={loadJobs}><RefreshCw size={14}/> Refresh</button></div>
      {jobs.length ? <div className="table-scroll"><table><thead><tr><th>#</th><th>Type</th><th>File</th><th>Status</th><th>Day</th><th>Time</th><th>By</th><th/></tr></thead>
        <tbody>{jobs.map((j) => <tr key={j.id}>
          <td>{j.id}</td><td>{j.purpose === 'dpr' ? 'Project DPR' : 'Site progress'}</td><td>{j.filename}</td>
          <td><span className={`pill ${j.status === 'failed' ? 'warning' : ''}`}>{j.status}</span></td>
          <td>{j.work_date ? fmtDate(j.work_date) : '—'}</td>
          <td>{j.duration_s != null ? `${j.duration_s} s` : j.stage || '—'}</td><td>{j.created_by || '—'}</td>
          <td><button onClick={() => setActiveJob(j.id)}>Open</button></td>
        </tr>)}</tbody></table></div> : <p className="muted">Nothing uploaded yet. Try data/samples/sample_dpr.txt.</p>}
    </section>
  </>;
}
