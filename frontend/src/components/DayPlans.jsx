import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Check, ChevronLeft, ChevronRight, Download, FileDown, RefreshCw, Save, Trash2, Undo2 } from 'lucide-react';
import { can, download, fmtDate, post, put, request } from '../api';
import { num, qty, StatePill, VerdictPill } from './Analyse';
import { todayIso } from './ProjectDpr';

const LEVEL_CLASS = { high: 'risk-high', medium: 'warning', low: '' };
const STATUS_CLASS = { draft: 'warning', approved: 'verdict-ok', superseded: '' };
export const addDays = (iso, n) => { const d = new Date(`${iso}T00:00:00`); d.setDate(d.getDate() + n); return d.toLocaleDateString('en-CA'); };
const weekday = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { weekday: 'short', day: '2-digit', month: 'short' });

/** Language of the printed PDF labels (English, or English with Hindi / Telugu underneath), remembered per browser. */
const LANG_KEY = 'infrasight.pdfLang';
export function usePdfLang() {
  const [lang, setLangState] = useState(() => { try { return localStorage.getItem(LANG_KEY) || 'en'; } catch { return 'en'; } });
  const setLang = (value) => { setLangState(value); try { localStorage.setItem(LANG_KEY, value); } catch { /* private mode */ } };
  return [lang, setLang];
}
export function PdfLangSelect({ lang, setLang }) {
  return <select className="pdf-lang" value={lang} onChange={(e) => setLang(e.target.value)} title="Language of the printed PDF labels">
    <option value="en">PDF: English</option><option value="hi">PDF: English + हिंदी</option><option value="te">PDF: English + తెలుగు</option>
  </select>;
}

/** Every planned task for one day across the site, with how it is going. */
function SiteToday({ engineers, refreshKey, lang, setLang, onError }) {
  const [date, setDate] = useState(todayIso());
  const [who, setWho] = useState('');
  const [day, setDay] = useState(null);
  const pdf = (path, name) => download(path, name).catch((e) => onError(e.message));
  const whoQuery = who ? `&assignee=${encodeURIComponent(who)}` : '';
  useEffect(() => {
    request(`/day?date=${date}${who ? `&assignee=${encodeURIComponent(who)}` : ''}`).then(setDay).catch(() => setDay(null));
  }, [date, who, refreshKey]);
  if (!day?.live) return null;
  const rows = [...day.tasks, ...day.other_tasks];
  const counts = rows.reduce((acc, t) => ({ ...acc, [t.state]: (acc[t.state] || 0) + 1 }), {});
  return <section className="panel">
    <div className="section-title">
      <div><span className="eyebrow">ON SITE</span><h2>{date === todayIso() ? 'Today' : weekday(date)} · {rows.length} planned task(s)</h2></div>
      <div className="date-nav">
        <button aria-label="Previous day" onClick={() => setDate(addDays(date, -1))}><ChevronLeft size={14}/></button>
        <input type="date" value={date} onChange={(e) => e.target.value && setDate(e.target.value)}/>
        <button aria-label="Next day" onClick={() => setDate(addDays(date, 1))}><ChevronRight size={14}/></button>
        <button onClick={() => setDate(todayIso())}>Today</button>
        {engineers.length > 0 && <select value={who} onChange={(e) => setWho(e.target.value)}>
          <option value="">All engineers</option>{engineers.map((u) => <option key={u.username} value={u.username}>{u.display_name}</option>)}</select>}
      </div>
    </div>
    <div className="pdf-row">
      <PdfLangSelect lang={lang} setLang={setLang}/>
      <button onClick={() => pdf(`/day/sheet.pdf?date=${date}${whoQuery}&lang=${lang}`, `day-sheets-${date}.pdf`)}
        title="One printable sheet per engineer, with columns to fill in by hand"><FileDown size={14}/> Day sheets (PDF)</button>
      <button onClick={() => pdf(`/day/lookahead.pdf?from=${date}&days=7${whoQuery}&lang=${lang}`, `look-ahead-${date}.pdf`)}>
        <FileDown size={14}/> 7-day look-ahead (PDF)</button>
    </div>
    {rows.length ? <>
      <div className="report-pills state-counts">{Object.entries(counts).map(([state, n]) => <span key={state}><StatePill state={state}/> {n}</span>)}</div>
      <div className="table-scroll"><table><thead><tr><th>Engineer</th><th>Activity</th><th>Target</th><th>Day</th><th>Status</th><th>Plan check</th></tr></thead>
        <tbody>{rows.map((t) => <tr key={t.id}>
          <td>{t.assignee || <span className="muted">unassigned</span>}</td>
          <td><small className="activity-id">{t.activity_id}</small>{t.activity_name}{t.carried_over ? <span className="pill risk-high">carried over</span> : null}</td>
          <td>{qty(t.target, t.unit)}</td><td>{t.day_number}/{t.days_total}</td>
          <td><StatePill state={t.state}/></td>
          <td>{t.verdict ? <><VerdictPill verdict={t.verdict}/>{t.done != null ? <small className="muted"> {qty(t.done, t.unit)}</small> : null}</> : '—'}</td>
        </tr>)}</tbody></table></div>
    </> : <p className="muted">No work is planned for this day.</p>}
  </section>;
}

function PlanList({ plans, selected, onSelect, manager, onReplan, busy }) {
  return <section className="panel plan-list">
    <div className="section-title"><h2>Plans</h2>
      {manager && <button onClick={onReplan} disabled={busy} title="Plan the remaining work from approved progress"><RefreshCw size={14}/> Re-plan now</button>}</div>
    <div className="plan-cards">{plans.map((p) => <button key={p.id} className={`plan-card ${selected === p.id ? 'active' : ''}`} onClick={() => onSelect(p.id)}>
      <span className="plan-card-top"><span className={`pill ${STATUS_CLASS[p.status] || ''}`}>{p.status}</span><small>{p.kind === 'baseline' ? 'From DPR' : 'Re-plan'} · #{p.id}</small></span>
      <strong>{p.title}</strong>
      <small>{fmtDate(p.start_date)} → {fmtDate(p.finish_date)}{p.summary?.finish_change_days ? ` (${p.summary.finish_change_days > 0 ? '+' : ''}${p.summary.finish_change_days} d)` : ''}</small>
      <small>{p.item_count} activities · {p.summary?.levels?.high || 0} high risk · {p.checks?.length || 0} check(s)</small>
    </button>)}</div>
    {!plans.length && <p className="muted">No plans yet. {manager
      ? 'Upload a Detailed Project Report on the Project DPR screen, or use Re-plan now to plan the remaining work of the current schedule.'
      : 'A manager has not created a plan yet.'}</p>}
  </section>;
}

function RiskSection({ risk }) {
  const s = risk.summary;
  const stats = [
    ['Start', fmtDate(s.start), `${s.days_per_week}-day working week`],
    ['Finish', fmtDate(s.finish), s.finish_change_days ? `${s.finish_change_days > 0 ? '+' : ''}${s.finish_change_days} days vs the approved plan`
      : s.completion_date ? `DPR completion ${fmtDate(s.completion_date)}` : `${s.calendar_days} calendar days`],
    ['Working days', s.working_days, `${s.activities} activities · ${s.tasks} day tasks`],
    ['Risk', `${s.levels?.high || 0} high`, `${s.levels?.medium || 0} medium · ${s.levels?.low || 0} low`],
  ];
  return <>
    <div className="stats plan-stats">{stats.map(([label, value, caption], i) => <article key={label}><div>{label}</div>
      <strong className={(i === 3 && s.levels?.high) || (i === 1 && s.finish_change_days > 0) ? 'amber' : ''}>{value}</strong><small>{caption}</small></article>)}</div>
    {risk.checks.length > 0 && <div className="checks">{risk.checks.map((c, i) => <p key={i} className={`check check-${c.level}`}><AlertTriangle size={13}/> {c.text}</p>)}</div>}
    <h3 className="sub">Risk by activity</h3>
    <div className="table-scroll"><table className="risk-table"><thead><tr><th>Activity</th><th>Window</th><th>Daily target</th><th>Risk</th><th>Why</th></tr></thead>
      <tbody>{risk.activities.map((r) => <tr key={r.activity_id} className={r.critical ? 'critical-row' : ''}>
        <td><small className="activity-id">{r.activity_id}</small>{r.name}{r.critical && <span className="crit" title="Critical path"> ★</span>}</td>
        <td>{fmtDate(r.start)} → {fmtDate(r.finish)}<small className="block muted">{r.duration_days} working days · float {r.float_days}</small></td>
        <td>{qty(r.rate, r.unit)}</td>
        <td><div className="prob"><div className={r.level === 'high' ? 'hot' : ''} style={{ width: `${r.score}%` }}/></div>
          <span className={`pill ${LEVEL_CLASS[r.level]}`}>{r.level} · {num(r.score, 0)}</span></td>
        <td className="factors">{r.reasons.length ? r.reasons.map((x, i) => <span key={i}>{x}</span>) : <span>No specific risk found</span>}</td>
      </tr>)}</tbody></table></div>
    <p className="footnote">{risk.method} ★ = critical path.</p>
  </>;
}

function Timeline({ risk }) {
  const day = 86400000;
  const start = new Date(`${risk.summary.start}T00:00:00`);
  const span = Math.max(1, (new Date(`${risk.summary.finish}T00:00:00`) - start) / day + 1);
  const pos = (iso) => ((new Date(`${iso}T00:00:00`) - start) / day / span) * 100;
  const rows = [...risk.activities].sort((a, b) => a.start.localeCompare(b.start) || a.activity_id.localeCompare(b.activity_id));
  const now = pos(todayIso());
  return <div className="timeline-bars">
    {rows.map((r) => <div className="tl-row" key={r.activity_id}>
      <span className="tl-label" title={r.name}><small className="activity-id">{r.activity_id}</small>{r.name}</span>
      <div className="tl-track">
        <i className={`tl-bar ${r.critical ? 'critical' : ''} ${r.level === 'high' ? 'high' : ''}`} title={`${fmtDate(r.start)} → ${fmtDate(r.finish)}`}
          style={{ left: `${pos(r.start)}%`, width: `${Math.max(pos(r.finish) - pos(r.start) + 100 / span, 0.8)}%` }}/>
        {now >= 0 && now <= 100 && <em style={{ left: `${now}%` }} title="Today"/>}
      </div>
    </div>)}
    <div className="tl-axis"><span>{fmtDate(risk.summary.start)}</span><span className="legend"><i className="lg-critical"/>Critical <i/>Other <i className="lg-high"/>High risk</span><span>{fmtDate(risk.summary.finish)}</span></div>
  </div>;
}

const withAfter = (items) => items.map((it) => ({ ...it, after: (it.predecessors || []).join(', ') }));
const fromAfter = (items) => items.map(({ after, ...it }) => ({ ...it, predecessors: after.split(/[,;\s]+/).filter(Boolean) }));

function ItemsEditor({ plan, engineers, manager, onSave, onAssign, busy }) {
  const editable = manager && plan.status === 'draft';
  const replan = plan.kind === 'replan';
  const [items, setItems] = useState(withAfter(plan.items));
  const [start, setStart] = useState(plan.start_date);
  const [days, setDays] = useState(String(plan.days_per_week));
  const reset = useCallback(() => { setItems(withAfter(plan.items)); setStart(plan.start_date); setDays(String(plan.days_per_week)); }, [plan]);
  useEffect(reset, [reset]);
  const dirty = JSON.stringify(fromAfter(items)) !== JSON.stringify(plan.items) || start !== plan.start_date || days !== String(plan.days_per_week);
  const set = (i, key, value) => setItems(items.map((it, j) => (j === i ? { ...it, [key]: value } : it)));
  const engineerSelect = (it, i) => <select value={it.assignee || ''} disabled={busy}
    onChange={(e) => (editable ? set(i, 'assignee', e.target.value || null) : onAssign(it.id, e.target.value || null))}>
    <option value="">Unassigned</option>{engineers.map((u) => <option key={u.username} value={u.username}>{u.display_name}</option>)}</select>;
  return <>
    {editable && <div className="form-row">
      <label className="field">Start date<input type="date" value={start} onChange={(e) => setStart(e.target.value)}/></label>
      <label className="field">Working days per week<select value={days} onChange={(e) => setDays(e.target.value)}>
        <option value="6">6 (Mon–Sat)</option><option value="5">5 (Mon–Fri)</option><option value="7">7 (every day)</option></select></label>
    </div>}
    <div className="table-scroll"><table className="items-table"><thead><tr><th>ID</th><th>Work item</th><th>Total</th><th>Done</th><th>Working days</th><th>Daily target</th><th>Starts after</th><th>Engineer</th></tr></thead>
      <tbody>{items.map((it, i) => <tr key={it.id} className={it.flags?.length || it.carried_over ? 'flag-row' : ''}>
        <td><small className="activity-id">{it.id}</small></td>
        <td className="wrap">{editable && !replan ? <input value={it.name} onChange={(e) => set(i, 'name', e.target.value)}/> : it.name}
          <span className="item-flags">{it.flags?.map((f) => <span key={f} className="pill warning">{f.replace('_', ' ')}</span>)}
            {it.carried_over && <span className="pill risk-high">{qty(it.behind, it.plan_unit || '%')} carried over</span>}</span></td>
        <td>{editable && !replan ? <span className="qty-edit">
          <input type="number" min="0" step="any" value={it.total_quantity ?? ''} placeholder="—" onChange={(e) => set(i, 'total_quantity', e.target.value === '' ? null : Number(e.target.value))}/>
          <input value={it.unit ?? ''} placeholder="unit" onChange={(e) => set(i, 'unit', e.target.value || null)}/></span>
          : it.total_quantity ? qty(it.total_quantity, it.unit) : '100%'}</td>
        <td>{it.done ? qty(it.done, it.plan_unit || '%') : '—'}</td>
        <td>{editable ? <input className="narrow" type="number" min="1" max="2000" value={it.duration_days} onChange={(e) => set(i, 'duration_days', e.target.value === '' ? '' : Number(e.target.value))}/> : it.duration_days}</td>
        <td>{qty(it.rate, it.plan_unit || '%')}</td>
        <td>{editable ? <input className="narrow" value={it.after} placeholder="e.g. W01" onChange={(e) => set(i, 'after', e.target.value)}/> : (it.predecessors || []).join(', ') || '—'}</td>
        <td>{manager && plan.status !== 'superseded' && engineers.length ? engineerSelect(it, i) : (it.assignee || '—')}</td>
      </tr>)}</tbody></table></div>
    {editable && <div className="actions">
      <button className="primary" disabled={!dirty || busy} onClick={() => onSave(fromAfter(items), start, Number(days))}><Save size={15}/> Save and recalculate</button>
      {dirty && <button onClick={reset}><Undo2 size={14}/> Undo changes</button>}
      <span className="muted inline-note">Dates, daily targets and the risk analysis are recalculated when you save.</span>
    </div>}
    {!editable && manager && plan.status === 'approved' && <p className="footnote">Changing an engineer here moves their tasks from today onwards.</p>}
  </>;
}

function DayByDay({ plan }) {
  const [all, setAll] = useState(false);
  const byDate = useMemo(() => plan.tasks.reduce((acc, t) => ({ ...acc, [t.work_date]: [...(acc[t.work_date] || []), t] }), {}), [plan.tasks]);
  const dates = Object.keys(byDate).sort();
  const upcoming = plan.status === 'draft' ? dates : dates.filter((d) => d >= todayIso());
  const shown = all ? dates : (upcoming.length ? upcoming : dates).slice(0, 12);
  return <>
    <div className="day-grid">{shown.map((d) => <div className={`day-card ${d === todayIso() ? 'today' : ''}`} key={d}>
      <div className="day-head"><strong>{weekday(d)}</strong><small>{byDate[d].length} task(s)</small></div>
      {byDate[d].map((t) => <div className={`day-task ${t.status === 'superseded' ? 'superseded' : ''}`} key={t.id} title={t.status === 'superseded' ? 'Replaced by a later plan' : ''}>
        <span><small className="activity-id">{t.activity_id}</small>{t.activity_name}</span><b>{qty(t.target, t.unit)}</b>
        <small>day {t.day_number}/{t.days_total} · {t.assignee || 'unassigned'}{t.carried_over ? ' · carried over' : ''}</small>
      </div>)}
    </div>)}</div>
    {!all && dates.length > shown.length && <div className="actions"><button onClick={() => setAll(true)}>Show all {dates.length} days</button></div>}
  </>;
}

function ApproveBar({ plan, engineers, onApprove, onDiscard, busy }) {
  const [replace, setReplace] = useState(true);
  const [fallback, setFallback] = useState('');
  const unassigned = plan.items.filter((i) => !i.assignee).length;
  return <div className="approve-bar">
    <div><strong>Draft: engineers see it only after you approve it.</strong>
      <p className="muted">{plan.kind === 'baseline'
        ? 'Approving makes these activities the project schedule and sends each day\'s tasks to the assigned engineers.'
        : `Approving replaces the current plan's tasks from ${fmtDate(plan.start_date)} onwards.`}</p></div>
    {plan.kind === 'baseline' && <label className="check"><input type="checkbox" checked={replace} onChange={(e) => setReplace(e.target.checked)}/>
      Replace the current schedule (activities that already have reports are kept)</label>}
    {unassigned > 0 && engineers.length > 0 && <label className="field">Engineer for the {unassigned} unassigned item(s)
      <select value={fallback} onChange={(e) => setFallback(e.target.value)}><option value="">Leave unassigned</option>
        {engineers.map((u) => <option key={u.username} value={u.username}>{u.display_name}</option>)}</select></label>}
    <div className="actions">
      <button className="primary" disabled={busy} onClick={() => onApprove({ replace_schedule: replace, default_assignee: fallback || null })}><Check size={16}/> Approve plan</button>
      <button disabled={busy} onClick={onDiscard}><Trash2 size={15}/> Discard draft</button>
    </div>
  </div>;
}

export function DayPlansPage({ user, initialPlan, onChanged }) {
  const manager = can(user, 'manager');
  const [plans, setPlans] = useState(null);
  const [selected, setSelected] = useState(initialPlan || null);
  const [plan, setPlan] = useState(null);
  const [engineers, setEngineers] = useState([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [refreshKey, setRefreshKey] = useState(0);
  const [lang, setLang] = usePdfLang();

  const loadPlans = useCallback(() => request('/workplans').then((list) => {
    setPlans(list);
    setSelected((current) => (current && list.some((p) => p.id === current) ? current
      : (list.find((p) => p.status === 'draft') || list.find((p) => p.status === 'approved') || list[0])?.id || null));
  }).catch((e) => setError(e.message)), []);
  useEffect(() => {
    loadPlans();
    if (manager) request('/users').then((us) => setEngineers(us.filter((u) => u.role === 'engineer'))).catch(() => {});
  }, [loadPlans, manager]);
  useEffect(() => { if (initialPlan) setSelected(initialPlan); }, [initialPlan]);
  useEffect(() => {
    if (!selected) { setPlan(null); return; }
    request(`/workplans/${selected}`).then(setPlan).catch((e) => setError(e.message));
  }, [selected, refreshKey]);

  async function act(fn, success) {
    setBusy(true); setError(''); setNotice('');
    try {
      const result = await fn();
      if (success) setNotice(typeof success === 'function' ? success(result) : success);
      await loadPlans();
      setRefreshKey((k) => k + 1);
      onChanged?.();
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  }
  const id = plan?.id;
  const handlers = {
    onSave: (items, start, days) => act(() => request(`/workplans/${id}`, put({ items, start_date: start, days_per_week: days })),
      'Plan recalculated: dates, daily targets and risks are up to date.'),
    onAssign: (activityId, assignee) => act(() => request(`/workplans/${id}/assign`, post({ assignee, activity_id: activityId })),
      `${activityId} is now ${assignee ? `assigned to ${assignee}` : 'unassigned'}.`),
    onApprove: (options) => act(() => request(`/workplans/${id}/approve`, post(options)),
      (r) => `Plan approved.${r.schedule_import ? ` ${r.schedule_import.message}` : ''} Engineers now see their daily tasks.`),
    onDiscard: () => window.confirm('Discard this draft plan?') && act(() => request(`/workplans/${id}/discard`, post({})), 'Draft discarded.'),
  };
  const replan = () => {
    const draft = plans?.find((p) => p.status === 'draft' && p.kind === 'replan');
    if (draft && !window.confirm(`This replaces draft re-plan #${draft.id} (and any edits to it) with a new one built from the latest approved progress. Continue?`)) return;
    makeReplan();
  };
  const makeReplan = () => act(async () => {
    const created = await request('/workplans/replan', post({}));
    setSelected(created.id);
    return created;
  }, (p) => `Draft re-plan #${p.id} prepared from approved progress. Check the risk analysis, then approve it.`);

  return <>
    {error && <div className="error" role="alert">{error}</div>}
    {notice && <div className="notice" role="status">{notice}</div>}
    <SiteToday engineers={engineers} refreshKey={refreshKey} lang={lang} setLang={setLang} onError={setError}/>
    {plans === null ? <section className="panel">Loading plans…</section> : <div className="plans-grid">
      <PlanList plans={plans} selected={selected} onSelect={setSelected} manager={manager} onReplan={replan} busy={busy}/>
      <div className="plan-detail">{plan ? <>
        <section className="panel">
          <div className="section-title">
            <div><span className="eyebrow">{plan.kind === 'baseline' ? 'PLAN FROM DPR' : 'RE-PLAN'} · #{plan.id}</span><h2>{plan.title}</h2>
              <p className="muted">{plan.source} · created by {plan.created_by || '—'} on {fmtDate(plan.created_at)}{plan.approved_by ? ` · approved by ${plan.approved_by} on ${fmtDate(plan.approved_at)}` : ''}</p></div>
            <span className="report-pills"><span className={`pill ${STATUS_CLASS[plan.status] || ''}`}>{plan.status}</span>
              <button onClick={() => download(`/workplans/${plan.id}/report.pdf?lang=${lang}`, `day-plan-${plan.id}.pdf`).catch((e) => setError(e.message))}
                title="Summary, risk analysis, timeline, work items and every daily target"><FileDown size={14}/> Report (PDF)</button>
              <button onClick={() => download(`/workplans/${plan.id}/tasks.csv`, `day-plan-${plan.id}.csv`).catch((e) => setError(e.message))}><Download size={14}/> CSV</button></span>
          </div>
          {plan.scope_points?.length > 0 && <div className="model-answer"><span className="eyebrow">SCOPE (READ FROM THE DPR)</span>
            <ul className="scope-points">{plan.scope_points.map((point, i) => <li key={i}>{point}</li>)}</ul></div>}
          {plan.meta?.reason && <p className="notice">{plan.meta.reason}</p>}
          {manager && plan.status === 'draft' && <ApproveBar plan={plan} engineers={engineers} busy={busy} {...handlers}/>}
          {plan.notes?.length > 0 && <details className="advanced"><summary>{plan.notes.length} note(s) from reading and planning</summary>
            <div className="warning-list">{plan.notes.map((n, i) => <span key={i}><AlertTriangle size={12}/> {n}</span>)}</div></details>}
        </section>
        <section className="panel"><span className="eyebrow">RISK ANALYSIS</span><h2>What could delay this plan</h2><RiskSection risk={plan.risk}/></section>
        <section className="panel"><span className="eyebrow">TIMELINE</span><h2>When each activity runs</h2><Timeline risk={plan.risk}/></section>
        <section className="panel"><span className="eyebrow">WORK ITEMS</span>
          <h2>{manager && plan.status === 'draft' ? 'Check and edit before approving' : 'Activities in this plan'}</h2>
          <ItemsEditor plan={plan} engineers={engineers} manager={manager} busy={busy} {...handlers}/></section>
        <section className="panel"><span className="eyebrow">DAY BY DAY</span><h2>Daily targets</h2><DayByDay plan={plan}/></section>
      </> : <section className="panel"><p className="muted">Select a plan to see its risk analysis and daily targets.</p></section>}</div>
    </div>}
  </>;
}
