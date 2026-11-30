import React, { useEffect, useState } from 'react';
import { motion } from 'motion/react';
import { AlertOctagon, CheckCircle2, Download, Plus, RotateCcw } from 'lucide-react';
import { can, download, fmtDate, patch, post, request } from '../api';
import { staggerChild, staggerParent } from '../motion';
import { todayIso } from './ProjectDpr';

export const HINDRANCE_CATEGORIES = {
  land: 'Land / right of way not available', utility: 'Utility shifting', drawings: 'Drawings or design approval pending',
  weather: 'Rain / weather', material: 'Material shortage', labour: 'Labour shortage', equipment: 'Equipment breakdown',
  payment: 'Payment delay', clearance: 'Statutory / forest clearance', law_order: 'Local agitation / law and order', other: 'Other',
};
export const RESPONSIBLE = { client: 'Client / employer', contractor: 'Contractor', third_party: 'Third party (utility, other agency)',
  force_majeure: 'Force majeure' };

export function HindranceForm({ activities, prefill = {}, onSaved, compact = false }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(e) {
    e.preventDefault();
    const form = e.currentTarget;
    const f = Object.fromEntries([...new FormData(form)].filter(([, v]) => v !== ''));
    setBusy(true); setError('');
    try {
      const saved = await request('/hindrances', post({ ...f, ...(prefill.report_id ? { report_id: prefill.report_id } : {}) }));
      form.reset(); onSaved?.(saved);
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }
  return <form className={`hindrance-form ${compact ? 'compact' : ''}`} onSubmit={submit}>
    <label>What stopped or slowed the work<select name="category" defaultValue={prefill.category || 'land'}>
      {Object.entries(HINDRANCE_CATEGORIES).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
    <label>Attributable to<select name="responsible" defaultValue={prefill.responsible || 'client'}>
      {Object.entries(RESPONSIBLE).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
    {!compact && <label>Activity<select name="activity_id" defaultValue={prefill.activity_id || ''}>
      <option value="">Whole site</option>{activities.map((a) => <option key={a.id} value={a.id}>{a.id} · {a.name}</option>)}</select></label>}
    {compact && prefill.activity_id && <input type="hidden" name="activity_id" value={prefill.activity_id}/>}
    <label>Impact<select name="impact" defaultValue="stopped"><option value="stopped">Work stopped</option><option value="slowed">Work slowed</option></select></label>
    <label>From<input type="date" name="start_date" required max={todayIso()} defaultValue={prefill.start_date || todayIso()}/></label>
    {!compact && <label>To (empty while it lasts)<input type="date" name="end_date" max={todayIso()}/></label>}
    <label className="wide">Details<textarea name="description" required minLength={3} maxLength={2000} rows={compact ? 2 : 3}
      defaultValue={prefill.description || ''} placeholder="e.g. 120 m of land at km 0.4–0.52 not handed over; letter to the client on 25 Nov"/></label>
    {error && <p className="error wide" role="alert">{error}</p>}
    <div className="actions wide"><button className="primary" disabled={busy}><Plus size={14}/> {busy ? 'Saving…' : 'Add to the register'}</button></div>
  </form>;
}

function CloseControl({ hindrance, onDone }) {
  const [open, setOpen] = useState(false);
  const [end, setEnd] = useState(todayIso());
  const [resolution, setResolution] = useState('');
  const [error, setError] = useState('');
  if (!open) return <button onClick={() => setOpen(true)}><CheckCircle2 size={13}/> Close</button>;
  return <form className="close-form" onSubmit={(e) => {
    e.preventDefault();
    request(`/hindrances/${hindrance.id}`, patch({ end_date: end, resolution: resolution || undefined })).then(onDone).catch((err) => setError(err.message));
  }}>
    <input type="date" value={end} min={hindrance.start_date} max={todayIso()} onChange={(e) => setEnd(e.target.value)} aria-label="Ended on"/>
    <input value={resolution} maxLength={2000} placeholder="How it was resolved" onChange={(e) => setResolution(e.target.value)}/>
    <button className="primary">Save</button><button type="button" onClick={() => setOpen(false)}>Cancel</button>
    {error && <span className="error">{error}</span>}
  </form>;
}

export function HindrancesPage({ user, data, onChanged }) {
  const [filter, setFilter] = useState('open');
  const [register, setRegister] = useState(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const load = () => request(`/hindrances${filter === 'all' ? '' : `?status=${filter}`}`).then(setRegister).catch((e) => setError(e.message));
  useEffect(() => { load(); }, [filter]);
  const done = (message) => { setNotice(message); load(); onChanged?.(); };
  const totals = register?.totals || {};
  const excusable = ['client', 'third_party', 'force_majeure'].reduce((n, k) => n + (totals[k]?.stopped_days || 0), 0);
  return <>
    <motion.section className="stats" variants={staggerParent} initial="hidden" animate="show">
      {[['Open hindrances', register?.open ?? '—', 'Still affecting the work'],
        ['Days stopped — not contractor', excusable, 'Client + third parties + force majeure, per party'],
        ['Days stopped — contractor', totals.contractor?.stopped_days ?? 0, `${totals.contractor?.slowed_days ?? 0} more day(s) slowed`],
        ['Extension-of-time indicator', register?.excusable_critical_days ?? 0, 'Days stopped on the critical path or whole site']]
        .map(([label, value, caption]) => <motion.article key={label} variants={staggerChild}><div>{label}</div><strong>{value}</strong><small>{caption}</small></motion.article>)}
    </motion.section>
    <section className="panel">
      <div className="section-title"><h2>Hindrance register</h2>
        <div className="row-actions">
          <div className="segmented">{['open', 'closed', 'all'].map((f) => <button key={f} className={filter === f ? 'active' : ''} onClick={() => setFilter(f)}>{f}</button>)}</div>
          <button onClick={() => download('/hindrances.csv', 'hindrance-register.csv').catch((e) => setError(e.message))}><Download size={14}/> CSV</button>
          {can(user, 'engineer') && !adding && <button className="primary" onClick={() => setAdding(true)}><AlertOctagon size={14}/> Report a hindrance</button>}
        </div></div>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {adding && <HindranceForm activities={data.activities} onSaved={(h) => { setAdding(false); done(`Hindrance ${h.id} added; the managers were told.`); }}/>}
      {register?.items.length ? <div className="table-scroll"><table className="hindrance-table"><thead><tr>
        <th>From – to</th><th>Days</th><th>Activity</th><th>Hindrance</th><th>Attributable to</th><th>Status</th><th/></tr></thead>
        <tbody>{register.items.map((h) => <tr key={h.id} className={h.status}>
          <td>{fmtDate(h.start_date)} – {h.end_date ? fmtDate(h.end_date) : <strong>open</strong>}</td>
          <td>{h.days}{h.impact === 'slowed' && <small className="muted"> slowed</small>}</td>
          <td>{h.activity_id ? <><small className="activity-id">{h.activity_id}</small>{h.activity_name}{h.critical && <span className="pill risk-high">critical</span>}</> : 'Whole site'}</td>
          <td><strong>{h.category_label}</strong><br/>{h.description}{h.resolution && <><br/><small className="muted">Resolved: {h.resolution}</small></>}
            <br/><small className="muted">Reported by {h.reported_by}{h.closed_by ? ` · closed by ${h.closed_by}` : ''}</small></td>
          <td><span className={`pill ${h.excusable ? '' : 'warning'}`}>{h.responsible_label}</span></td>
          <td><span className="pill">{h.status}</span></td>
          <td className="row-actions">{can(user, 'manager') && (h.status === 'open'
            ? <CloseControl hindrance={h} onDone={() => done(`Hindrance ${h.id} closed.`)}/>
            : <button onClick={() => request(`/hindrances/${h.id}`, patch({ status: 'open' })).then(() => done(`Hindrance ${h.id} reopened.`))
              .catch((e) => setError(e.message))}><RotateCcw size={13}/> Reopen</button>)}</td>
        </tr>)}</tbody></table></div>
        : <p className="muted">{register ? `No ${filter === 'all' ? '' : filter} hindrances.` : 'Loading…'}</p>}
      {register && <p className="footnote">{register.method} Open hindrances are known issues of their activity in the plan risk
        analysis, the re-plan and the delay model.</p>}
    </section>
  </>;
}
