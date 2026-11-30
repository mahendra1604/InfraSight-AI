import React, { useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { AlertTriangle, Bot, Check, CheckCheck, ChevronRight, X } from 'lucide-react';
import { can, post, request } from '../api';
import { useUi } from '../ui';
import { MatchPill, qty, VerdictPill } from './Analyse';
import { HindranceForm } from './Hindrances';
import { PhotoStrip } from './Photos';

function PlanCheck({ plan }) {
  if (!plan) return null;
  if (plan.verdict === 'unplanned') return <p className="plan-check"><VerdictPill verdict="unplanned"/> This work was not in the day's plan for this engineer.</p>;
  return <p className="plan-check"><VerdictPill verdict={plan.verdict}/> Planned {qty(plan.target, plan.unit)} for the day · reported {qty(plan.done, plan.unit)}
    {plan.target ? ` (${Math.round((plan.done / plan.target) * 100)}%)` : ''}</p>;
}

function ReportCard({ report, activities, user, busy, run, onReplan }) {
  const { setFocus } = useUi();
  const [activityId, setActivityId] = useState(report.activity_id);
  const [progress, setProgress] = useState(report.progress);
  const [note, setNote] = useState('');
  const [logging, setLogging] = useState(false);
  const [logged, setLogged] = useState(false);
  const activity = activities.find((a) => a.id === report.activity_id);
  const pending = report.status === 'pending';
  const ai = Boolean(report.job_id);
  const candidates = report.candidates || [];
  const options = [...candidates.map((c) => c.activity_id), ...activities.map((a) => a.id)].filter((id, i, all) => all.indexOf(id) === i);

  function decide(action) {
    const body = { action };
    if (activityId !== report.activity_id) body.activity_id = activityId;
    if (Number(progress) !== report.progress) body.progress = Number(progress);
    if (note.trim()) body.note = note.trim();
    run(async () => { const r = await request(`/reports/${report.id}/review`, post(body)); onReplan(r.replan); },
      action === 'approve' ? 'Progress approved and recorded in the audit trail.' : 'Report rejected.');
  }

  return <motion.article layout className={`report ${report.needs_review ? 'flagged' : ''}`} initial={{ opacity: 0, y: 14 }}
    animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, x: 180, y: -120, scale: 0.4, rotate: 8, transition: { duration: 0.55, ease: [0.4, 0, 0.2, 1] } }}
    transition={{ duration: 0.35 }} onMouseEnter={() => setFocus([report.activity_id])} onMouseLeave={() => setFocus(null)}
    whileHover={{ y: -2 }} title="Hovering highlights this activity's building in the 3D world">
    <div className="section-title">
      <span className="activity-id">REPORT {report.id} · {report.reporting_date}{report.evidence_page ? ` · page ${report.evidence_page}` : ''}</span>
      <span className="report-pills">{ai && <span className="pill"><Bot size={11}/> AI</span>}<MatchPill status={report.match_status} score={report.match_score}/><span className="pill">{report.status}</span></span>
    </div>
    <blockquote>{report.text}</blockquote>
    {ai && report.extracted_activity && <p className="muted">Report says “{report.extracted_activity}” → matched to <strong>{report.activity_id} · {activity?.name}</strong>{report.match_method ? ` (${report.match_method})` : ''}</p>}
    {!ai && <p><strong>{report.activity_id}</strong> · {activity?.name}</p>}
    <PlanCheck plan={report.plan}/>
    {report.issue && <p className="issue"><AlertTriangle size={13}/> {report.issue}
      {can(user, 'engineer') && !logged && !logging && <button className="linklike" onClick={() => setLogging(true)}>Log as hindrance</button>}
      {logged && <span className="muted"> · in the hindrance register</span>}</p>}
    {logging && <HindranceForm compact activities={activities} onSaved={() => { setLogging(false); setLogged(true); }}
      prefill={{ description: report.issue, activity_id: report.activity_id, start_date: report.reporting_date, report_id: report.id }}/>}
    <PhotoStrip activityId={report.activity_id} date={report.reporting_date}/>
    <p className="muted">Cumulative progress: <strong>{report.progress}%</strong>
      {report.quantity_done != null && <> = <strong>{Number(report.quantity_done).toLocaleString()} {report.quantity_unit}</strong>{activity?.total_quantity ? ` of ${Number(activity.total_quantity).toLocaleString()} ${activity.unit}` : ''}</>}
      {' '}(currently {activity?.actual ?? '—'}% approved) · {report.source}{report.model ? ` · ${report.model}` : ''}</p>
    {report.warnings?.length > 0 && <div className="warning-list">{report.warnings.map((w, i) => <span key={i}>{w}</span>)}</div>}
    {pending && can(user, 'manager') && <div className="review-controls">
      <label>Activity
        <select value={activityId} onChange={(e) => setActivityId(e.target.value)}>
          {options.map((id) => {
            const c = candidates.find((x) => x.activity_id === id);
            const a = activities.find((x) => x.id === id);
            return <option key={id} value={id}>{id} · {a?.name || c?.name}{c ? ` (${Math.round(c.score * 100)}%)` : ''}</option>;
          })}
        </select>
      </label>
      <label>Progress %<input type="number" min="0" max="100" step="0.1" value={progress} onChange={(e) => setProgress(e.target.value)}/></label>
      <label className="grow">Note (optional)<input value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} placeholder="e.g. verified on site"/></label>
      <div className="actions">
        <button disabled={busy} className="primary" onClick={() => decide('approve')}><Check size={16}/>{activityId !== report.activity_id || Number(progress) !== report.progress ? 'Correct & approve' : 'Approve progress'}</button>
        <button disabled={busy} onClick={() => decide('reject')}><X size={16}/>Reject</button>
      </div>
    </div>}
    {pending && !can(user, 'manager') && <p className="footnote">A project manager must approve this report.</p>}
  </motion.article>;
}

function ManualReportForm({ data, busy, run }) {
  const [activityId, setActivityId] = useState(data.activities[0]?.id || '');
  const [measure, setMeasure] = useState('percent');
  const activity = data.activities.find((a) => a.id === activityId);
  const byQuantity = measure === 'quantity' && activity?.total_quantity;
  return <form onSubmit={(e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const f = new FormData(form);
    const value = Number(f.get('value'));
    run(async () => {
      await request('/reports', post({ activity_id: activityId, text: f.get('text'), reporting_date: f.get('reporting_date'),
        ...(byQuantity ? { quantity_done: value } : { progress: value }) }));
      form.reset();
    }, 'Report added to the review queue.');
  }}>
    <label>Activity<select value={activityId} onChange={(e) => setActivityId(e.target.value)}>
      {data.activities.map((a) => <option key={a.id} value={a.id}>{a.id} · {a.name}{a.total_quantity ? ` (${Number(a.total_quantity).toLocaleString()} ${a.unit})` : ''}</option>)}</select></label>
    <label>Reporting date<input name="reporting_date" type="date" required defaultValue={data.project.as_of}/></label>
    <div className="segmented measure">
      <button type="button" className={measure === 'percent' ? 'active' : ''} onClick={() => setMeasure('percent')}>By %</button>
      <button type="button" className={measure === 'quantity' ? 'active' : ''} onClick={() => setMeasure('quantity')} disabled={!activity?.total_quantity}
        title={activity?.total_quantity ? '' : 'Set a total quantity for this activity first (Site plans or Schedule import)'}>By quantity</button>
    </div>
    {byQuantity
      ? <label>Cumulative quantity done ({activity.unit} of {Number(activity.total_quantity).toLocaleString()})<input key="qty" name="value" type="number" min="0" step="any" required/></label>
      : <label>Cumulative progress (%)<input key="pct" name="value" type="number" min="0" max="100" step="0.1" required/></label>}
    <label>Site update<textarea name="text" required maxLength="5000" rows="4"/></label>
    <button className="primary" disabled={busy}>Submit for review</button>
  </form>;
}

export function ReviewPage({ data, user, busy, run, openPlan }) {
  const [filter, setFilter] = useState('pending');
  const [replan, setReplan] = useState(null);
  const shown = data.reports.filter((r) => filter === 'all' || r.status === filter);
  const matching = data.reports.filter((r) => r.status === 'pending' && ['met', 'ahead'].includes(r.plan?.verdict) && !r.needs_review);
  const onReplan = (value) => setReplan(value || null);
  return <div className="review-grid">
    <section className="panel">
      <div className="section-title">
        <h2>Site reports</h2>
        <div className="segmented">{['pending', 'approved', 'rejected', 'all'].map((f) => <button key={f} className={filter === f ? 'active' : ''} onClick={() => setFilter(f)}>{f} ({f === 'all' ? data.reports.length : data.reports.filter((r) => r.status === f).length})</button>)}</div>
      </div>
      <p className="muted">AI suggestions show the model, how the activity was matched and, for day reports, how the work compares with the day's plan. Correct the activity or progress before approving when needed; every decision is audited.</p>
      {can(user, 'manager') && matching.length > 0 && <div className="batch-bar">
        <span><CheckCheck size={16}/> {matching.length} item(s) match the day's plan and need no closer look.</span>
        <button className="primary" disabled={busy} onClick={() => run(async () => {
          const r = await request('/reports/approve-batch', post({ only_matching: true }));
          onReplan(r.replan);
        }, `Approved ${matching.length} item(s) that match the plan.`)}>Approve all that match the plan</button>
      </div>}
      {replan?.message && <div className={`replan-note ${replan.plan ? 'has-plan' : ''}`}>
        <p>{replan.message}</p>
        {replan.plan && openPlan && <button className="primary" onClick={() => openPlan(replan.plan.id)}>Review the draft re-plan <ChevronRight size={15}/></button>}
      </div>}
      <AnimatePresence mode="popLayout" initial={false}>
        {shown.map((r) => <ReportCard key={r.id} report={r} activities={data.activities} user={user} busy={busy} run={run} onReplan={onReplan}/>)}
      </AnimatePresence>
      {!shown.length && <p className="muted">No {filter} reports.</p>}
    </section>
    <section className="panel">
      <h2>Add a manual report</h2>
      {!can(user, 'engineer') ? <p className="muted">Your role cannot add reports.</p> : <ManualReportForm data={data} busy={busy} run={run}/>}
    </section>
  </div>;
}
