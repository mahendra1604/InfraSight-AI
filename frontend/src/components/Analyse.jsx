import React, { useEffect, useRef, useState } from 'react';
import { motion } from 'motion/react';
import { ScanEffect, staggerChild, staggerParent } from '../motion';
import { AlertTriangle, CalendarDays, CheckCircle2, ChevronRight, Loader2, XCircle } from 'lucide-react';
import { fmtDate, request } from '../api';

const STEPS = {
  report: ['Reading the document', 'Extracting', 'Matching activities', 'Finished'],
  daily: ['Reading the report', 'Extracting', 'Checking against the plan', 'Finished'],
  dpr: ['Reading the DPR', 'Reading work items', 'Building the plan', 'Finished'],
};
const MATCH_LABEL = { id_match: 'ID match', suggested: 'Suggested match', needs_mapping: 'Needs mapping', manual: 'Manual' };
export const VERDICTS = {
  met: ['Target met', 'ok'], ahead: ['Ahead of target', 'ok'], partial: ['Partly done', 'warn'], no_progress: ['No progress', 'bad'],
  not_reported: ['Not reported', 'bad'], unplanned: ['Not in the plan', 'warn'], unchecked: ['Not checked', 'warn'],
};

export const num = (value, digits = 2) => (value == null ? '—' : Number(value).toLocaleString(undefined, { maximumFractionDigits: digits }));
export const qty = (value, unit) => (value == null ? '—' : unit === '%' ? `${num(value, 1)}%` : `${num(value)} ${unit || ''}`.trim());

export function elapsed(job, now) {
  const start = job.started_at || job.created_at;
  if (!start) return '';
  const end = job.finished_at ? new Date(job.finished_at) : now;
  const seconds = Math.max(0, Math.round((end - new Date(start)) / 1000));
  return seconds >= 60 ? `${Math.floor(seconds / 60)} min ${seconds % 60} s` : `${seconds} s`;
}

function stepIndex(job) {
  if (job.status === 'done') return 3;
  const stage = job.stage || '';
  if (/^(Matching|Checking|Building)/.test(stage)) return 2;
  if (/^(Extracting|Reading page|Reading work items)/.test(stage)) return 1;
  return job.status === 'running' ? 0 : -1;
}

export function MatchPill({ status, score }) {
  if (!status) return null;
  const warn = status === 'needs_mapping' || status === 'unmatched';
  return <span className={`pill ${warn ? 'warning' : ''}`} title={score != null ? `Similarity ${score}` : ''}>
    {MATCH_LABEL[status] || status}{score != null && status !== 'manual' ? ` · ${Math.round(score * 100)}%` : ''}
  </span>;
}

const STATES = { planned: ['Planned', ''], reported: ['Awaiting manager', 'warning'], confirmed: ['Confirmed', 'verdict-ok'],
  missed: ['Missed', 'risk-high'], rejected: ['Rejected', 'risk-high'] };
export function StatePill({ state }) {
  const [label, cls] = STATES[state] || [state, ''];
  return <span className={`pill ${cls}`}>{label}</span>;
}

export function VerdictPill({ verdict }) {
  if (!verdict) return null;
  const [label, tone] = VERDICTS[verdict] || [verdict, 'warn'];
  return <span className={`pill verdict-${tone}`}>{label}</span>;
}

/** Result of checking a day report against that day's planned targets. */
export function VerificationPanel({ verification }) {
  if (!verification) return null;
  const v = verification;
  return <div className="verification">
    <span className="eyebrow"><CalendarDays size={11}/> Checked against the plan{v.work_date ? ` · ${fmtDate(v.work_date)}` : ''}</span>
    <p>{v.message}</p>
    {v.tasks?.length > 0 && <div className="table-scroll"><table>
      <thead><tr><th>Planned task</th><th>Target</th><th>Reported for the day</th><th>Check</th></tr></thead>
      <tbody>{v.tasks.map((t) => <tr key={t.task_id}>
        <td><small className="activity-id">{t.activity_id}</small>{t.activity_name}</td>
        <td>{qty(t.target, t.unit)}</td>
        <td>{t.done == null ? '—' : qty(t.done, t.unit)}{t.done != null && t.target ? <small className="muted"> ({Math.round((t.done / t.target) * 100)}%)</small> : null}</td>
        <td><VerdictPill verdict={t.verdict}/></td>
      </tr>)}</tbody></table></div>}
    {v.unplanned?.length > 0 && <p className="muted">Not in the plan for this day: {v.unplanned.map((u) => `${u.activity_id} (${u.progress}%)`).join(', ')}. The manager decides whether to accept this work.</p>}
    {v.notes?.length > 0 && <div className="warning-list">{v.notes.map((n, i) => <span key={i}><AlertTriangle size={12}/> {n}</span>)}</div>}
  </div>;
}

/** What the model read from a Detailed Project Report, and the draft plan built from it. */
function DprResult({ result, onOpenPlan }) {
  const ex = result.extraction || {};
  const plan = result.plan;
  return <>
    {result.scope_points?.length > 0 ? <div className="model-answer"><span className="eyebrow">SCOPE (READ FROM THE DPR)</span>
      <ul className="scope-points">{result.scope_points.map((point, i) => <li key={i}>{point}</li>)}</ul></div>
      : ex.answer ? <div className="model-answer"><span className="eyebrow">MODEL SUMMARY</span><p>{ex.answer}</p></div> : null}
    <h3 className="sub">Work items read from the DPR ({ex.items?.length || 0})</h3>
    {ex.items?.length ? <div className="table-scroll"><table>
      <thead><tr><th>Work item</th><th>Category</th><th>Quantity</th><th>Duration / output</th><th>Starts after</th></tr></thead>
      <tbody>{ex.items.map((item, i) => <tr key={i} className={item.needs_review ? 'flag-row' : ''}>
        <td title={item.evidence}>{item.name}</td><td>{item.category.replace('_', ' ')}</td>
        <td>{item.quantity != null ? `${num(item.quantity)} ${item.unit || ''}` : '—'}</td>
        <td>{item.daily_rate ? `${num(item.daily_rate)} / day` : item.duration_value ? `${num(item.duration_value)} ${item.duration_unit || 'days'}` : <span className="muted">not stated</span>}</td>
        <td>{item.start_after?.join(', ') || '—'}</td>
      </tr>)}</tbody></table></div> : <p className="muted">No work items were found.</p>}
    {plan && <div className="plan-callout">
      <div><span className="eyebrow">DRAFT DAY-WISE PLAN #{plan.id}</span>
        <h3>{fmtDate(plan.start_date)} → {fmtDate(plan.finish_date)}</h3>
        <p className="muted">{plan.items} activities · {plan.summary?.working_days} working days · critical path {plan.summary?.critical_path?.join(' → ') || '—'}</p>
        {plan.checks?.slice(0, 3).map((c, i) => <p key={i} className={`check check-${c.level}`}><AlertTriangle size={12}/> {c.text}</p>)}
      </div>
      {onOpenPlan && <button className="primary" onClick={() => onOpenPlan(plan.id)}>Review the draft plan <ChevronRight size={16}/></button>}
    </div>}
    {(ex.warnings?.length > 0 || result.document?.warnings?.length > 0) && <div className="warning-list">
      {[...(result.document?.warnings || []), ...(ex.warnings || [])].map((w, i) => <span key={i}><AlertTriangle size={12}/> {w}</span>)}
    </div>}
  </>;
}

export function JobTracker({ jobId, onFinished, onReview, onOpenPlan, actions }) {
  const [job, setJob] = useState(null);
  const [error, setError] = useState('');
  const [now, setNow] = useState(new Date());
  const finished = useRef(false);

  useEffect(() => {
    finished.current = false;
    let timer;
    async function poll() {
      try {
        const data = await request(`/jobs/${jobId}`);
        setJob(data);
        setError('');
        if (data.status === 'done' || data.status === 'failed') {
          if (!finished.current) { finished.current = true; onFinished?.(data); }
          return;
        }
      } catch (e) {
        setError(e.message);
      }
      timer = setTimeout(poll, 2000);
    }
    poll();
    const tick = setInterval(() => setNow(new Date()), 1000);
    return () => { clearTimeout(timer); clearInterval(tick); };
  }, [jobId]);

  if (!job) return <section className="panel job"><Loader2 className="spin" size={18}/> Loading analysis {jobId}… {error}</section>;
  const step = stepIndex(job);
  const result = job.result || {};
  const extraction = result.extraction || {};
  const steps = STEPS[job.purpose === 'dpr' ? 'dpr' : ['daily', 'status'].includes(job.purpose) ? 'daily' : 'report'];
  return <section className={`panel job ${job.status}`} aria-live="polite">
    <div className="section-title">
      <div><span className="eyebrow">{job.purpose === 'dpr' ? 'DPR' : job.purpose === 'daily' ? 'DAY REPORT' : 'ANALYSIS'} #{job.id}{job.work_date ? ` · ${fmtDate(job.work_date)}` : ''}</span><h2>{job.filename}</h2></div>
      <span className={`pill ${job.status === 'failed' ? 'warning' : ''}`}>
        {job.status === 'running' || job.status === 'queued' ? <Loader2 className="spin" size={12}/> : null} {job.status}
      </span>
    </div>
    <ol className="steps">
      {steps.map((label, i) => <li key={label} className={i < step || job.status === 'done' ? 'done' : i === step ? 'current' : ''}>
        {i < step || job.status === 'done' ? <CheckCircle2 size={14}/> : i === step ? <Loader2 className="spin" size={14}/> : <span className="step-dot"/>}
        {label}
      </li>)}
    </ol>
    <div className="analysis-meta">
      {job.stage && job.status !== 'done' && <span>{job.stage}</span>}
      <span>{elapsed(job, now)}</span>
      {job.method && <span>{job.method === 'ocr' ? 'OCR + text model' : job.method}</span>}
      {job.model && <span>{job.model}</span>}
      {job.instruction && <span title={job.instruction}>Question asked</span>}
    </div>
    {job.status === 'queued' && <p className="muted">Waiting for the model. Jobs run one at a time on this computer.</p>}
    {job.status === 'running' && <div className="running-row"><ScanEffect label={job.stage}/>
      <p className="muted">CPU-only inference: text usually takes 20–90 s per section, images 1–4 min. You can leave this page; the analysis continues.</p></div>}
    {job.status === 'failed' && <div className="error" role="alert"><XCircle size={16}/> {job.error}</div>}
    {job.status === 'done' && job.purpose === 'dpr' && <DprResult result={result} onOpenPlan={onOpenPlan}/>}
    {job.status === 'done' && job.purpose !== 'dpr' && <>
      {extraction.answer && <div className="model-answer"><span className="eyebrow">MODEL RESPONSE</span><p>{extraction.answer}</p></div>}
      <VerificationPanel verification={result.verification}/>
      <h3 className="sub">Progress values for the manager ({result.created_reports?.length || 0})</h3>
      {result.created_reports?.length ? <motion.div className="analysis-entries" variants={staggerParent} initial="hidden" animate="show">
        {result.created_reports.map((r) => <motion.div className="analysis-entry" key={r.report_id} variants={staggerChild}>
          <strong>{r.activity_id} · {r.activity_name}</strong>
          <span>{r.progress}%{r.quantity ? ` (${r.quantity})` : ''} · {r.reporting_date}</span>
          <small>Report says “{r.activity_text}” <MatchPill status={r.match_status} score={r.score}/>{r.needs_review ? ' · check carefully' : ''}</small>
        </motion.div>)}
      </motion.div> : <p className="muted">No new progress values were found.</p>}
      {result.skipped?.length > 0 && <>
        <h3 className="sub">Not turned into progress values ({result.skipped.length})</h3>
        <div className="skipped">{result.skipped.map((s, i) => <div key={i}><strong>{s.activity_text || s.activity_id || 'Item'}</strong>{s.progress != null ? ` · ${s.progress}%` : ''} — {s.reason}</div>)}</div>
      </>}
      {[...(result.document?.warnings || []), ...(extraction.warnings || [])].length > 0 && <div className="warning-list">
        {[...(result.document?.warnings || []), ...(extraction.warnings || [])].map((w, i) => <span key={i}><AlertTriangle size={12}/> {w}</span>)}
      </div>}
      <div className="actions">
        {actions?.(job)}
        {onReview && result.created_reports?.length > 0 && <button className={actions ? '' : 'primary'} onClick={onReview}>Review {result.created_reports.length} value(s) <ChevronRight size={16}/></button>}
      </div>
    </>}
  </section>;
}
