import React, { useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { AlertTriangle, Building2, CalendarDays, Check, ChevronDown, ClipboardCheck, FolderKanban, FolderPlus, MapPin,
  Plus, Save, Trash2, UserPlus, Users as UsersIcon } from 'lucide-react';
import { can, fmtDate, patch, post, request } from '../api';
import { staggerChild, staggerParent } from '../motion';

const STATUS = { active: 'Active', on_hold: 'On hold', completed: 'Completed' };
const ROLE_NAME = { engineer: 'Site engineer', manager: 'Project manager', viewer: 'Viewer', admin: 'Admin' };
const initials = (name) => (name || '?').split(/\s+/).filter(Boolean).map((w) => w[0]).join('').slice(0, 2).toUpperCase();

/** One line per project for the switcher and the picker: what needs attention there. */
export function projectHint(p, user) {
  if (user.role === 'engineer') return p.my_tasks_today ? `${p.my_tasks_today} task(s) for you today` : p.plan ? 'No tasks for you today' : 'No approved plan yet';
  const parts = [];
  if (p.pending_reviews) parts.push(`${p.pending_reviews} to review`);
  if (p.drafts) parts.push(`${p.drafts} draft plan${p.drafts > 1 ? 's' : ''}`);
  if (!parts.length) parts.push(p.plan ? `Plan finishes ${fmtDate(p.plan.finish_date)}` : 'No approved plan yet');
  return parts.join(' · ');
}

/** Sidebar: the project you are working in, and a menu to change it. */
export function ProjectSwitcher({ projects, current, user, onSwitch, onAll, onNew }) {
  const [open, setOpen] = useState(false);
  const box = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const close = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false); };
    const esc = (e) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', esc);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', esc); };
  }, [open]);
  const project = projects.find((p) => p.id === current);
  return <div className="project-switcher" ref={box}>
    <button className="workspace" onClick={() => setOpen(!open)} aria-expanded={open} aria-haspopup="listbox"
      title={projects.length > 1 ? 'Change project' : project?.name}>
      <span className="initials">{project ? project.code.slice(0, 4) : '—'}</span>
      <div>{project?.name || 'No project'}<small>{project ? projectHint(project, user) : 'Choose a project'}</small></div>
      <ChevronDown size={15} className={open ? 'flip' : ''}/>
    </button>
    <AnimatePresence>{open && <motion.div className="switcher-menu" role="listbox" initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -6 }} transition={{ duration: 0.15 }}>
      {projects.map((p) => <button key={p.id} role="option" aria-selected={p.id === current} className={p.id === current ? 'active' : ''}
        onClick={() => { setOpen(false); if (p.id !== current) onSwitch(p.id); }}>
        <span className="code">{p.code}</span>
        <span className="name">{p.name}<small>{projectHint(p, user)}</small></span>
        {p.id === current ? <Check size={14}/> : (p.pending_reviews > 0 && can(user, 'manager')) ? <b>{p.pending_reviews}</b> : null}
      </button>)}
      <div className="switcher-actions">
        {onAll && <button onClick={() => { setOpen(false); onAll(); }}><FolderKanban size={14}/> All projects</button>}
        {onNew && <button onClick={() => { setOpen(false); onNew(); }}><Plus size={14}/> New project</button>}
      </div>
    </motion.div>}</AnimatePresence>
  </div>;
}

/** Full-page choice when the user has several projects and none is chosen yet (and the first-run state). */
export function ProjectPicker({ projects, user, onPick, onCreated, signOut }) {
  const [creating, setCreating] = useState(false);
  const manager = can(user, 'manager');
  return <div className="login-page picker-page">
    <motion.section className="panel picker" initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }}>
      <span className="eyebrow"><Building2 size={11}/> INFRASIGHT AI</span>
      <h1>{projects.length ? 'Which project are you working on?' : 'You are not on a project yet'}</h1>
      <p className="muted">{projects.length
        ? 'Everything you see — plans, day sheets, reports and risk — belongs to the project you choose. You can change it any time from the sidebar.'
        : manager ? 'Create the first project, then upload its DPR to build the day-wise plan.'
          : 'Ask your admin or project manager to add you to a project team. Your tasks appear here as soon as you are on one.'}</p>
      {projects.length > 0 && <motion.div className="picker-list" variants={staggerParent} initial="hidden" animate="show">
        {projects.map((p) => <motion.button key={p.id} variants={staggerChild} onClick={() => onPick(p.id)}>
          <span className="code">{p.code}</span>
          <span className="name">{p.name}<small>{[p.location, projectHint(p, user)].filter(Boolean).join(' · ')}</small></span>
          <span className="pct">{p.actual}%</span>
        </motion.button>)}
      </motion.div>}
      {manager && (creating ? <NewProjectForm onCreated={onCreated} onCancel={() => setCreating(false)}/>
        : <button className="primary" onClick={() => setCreating(true)}><FolderPlus size={15}/> New project</button>)}
      <button className="linklike" onClick={signOut}>Sign out</button>
    </motion.section>
  </div>;
}

export function NewProjectForm({ onCreated, onCancel }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(e) {
    e.preventDefault();
    const f = Object.fromEntries([...new FormData(e.currentTarget)].filter(([, v]) => v !== ''));
    setBusy(true); setError('');
    try { onCreated(await request('/projects', post({ ...f, days_per_week: Number(f.days_per_week || 6) }))); }
    catch (err) { setError(err.message); } finally { setBusy(false); }
  }
  return <form className="new-project" onSubmit={submit}>
    <label className="wide">Project name<input name="name" required minLength={2} maxLength={200} placeholder="e.g. Demwe – Brahmakund section of NH-13"/></label>
    <label>Code<input name="code" maxLength={8} pattern="[A-Za-z0-9]{2,8}" title="2–8 letters or digits" placeholder="auto, e.g. NH13"/>
      <small className="muted">Goes in front of every activity ID (NH13-W01).</small></label>
    <label>Working days per week<select name="days_per_week" defaultValue="6"><option value="6">6 (Mon–Sat)</option>
      <option value="5">5 (Mon–Fri)</option><option value="7">7 (every day)</option></select></label>
    <label>Client<input name="client" maxLength={200} placeholder="e.g. NHIDCL"/></label>
    <label>Location<input name="location" maxLength={200} placeholder="e.g. Lohit, Arunachal Pradesh"/></label>
    <label>Start date<input name="start_date" type="date"/></label>
    <label>Completion date<input name="completion_date" type="date"/></label>
    {error && <p className="error wide" role="alert">{error}</p>}
    <div className="actions wide">
      <button className="primary" disabled={busy}><FolderPlus size={15}/> {busy ? 'Creating…' : 'Create project'}</button>
      {onCancel && <button type="button" onClick={onCancel}>Cancel</button>}
    </div>
  </form>;
}

/** Admin / manager portfolio: every project they can open, with what needs attention. */
export function ProjectsPage({ user, projects, current, onSwitch, onCreated, reload }) {
  const [creating, setCreating] = useState(() => can(user, 'manager') && window.location.hash.includes('new=1'));
  useEffect(() => { reload(); }, [reload]);
  const totals = projects.reduce((t, p) => ({ reviews: t.reviews + p.pending_reviews, drafts: t.drafts + p.drafts, risk: t.risk + p.high_risk }),
    { reviews: 0, drafts: 0, risk: 0 });
  return <>
    <motion.section className="stats" variants={staggerParent} initial="hidden" animate="show">
      {[['Projects', projects.length, `${projects.filter((p) => p.status === 'active').length} active`],
        ['Awaiting review', totals.reviews, 'Day-report values across projects'],
        ['Draft plans', totals.drafts, 'Waiting for approval'],
        ['High-risk activities', totals.risk, 'In the approved plans']].map(([label, value, caption]) => <motion.article key={label} variants={staggerChild}>
        <div>{label}</div><strong>{value}</strong><small>{caption}</small></motion.article>)}
    </motion.section>
    <section className="panel">
      <div className="section-title"><h2>Your projects</h2>
        {can(user, 'manager') && !creating && <button className="primary" onClick={() => setCreating(true)}><FolderPlus size={15}/> New project</button>}</div>
      {creating && <NewProjectForm onCreated={(p) => { setCreating(false); onCreated(p); }} onCancel={() => setCreating(false)}/>}
      <motion.div className="project-cards" variants={staggerParent} initial="hidden" animate="show">
        {projects.map((p) => <motion.article key={p.id} className={`project-card ${p.id === current ? 'current' : ''}`} variants={staggerChild}>
          <div className="card-top"><span className="code">{p.code}</span><span className={`pill ${p.status !== 'active' ? 'warning' : ''}`}>{STATUS[p.status] || p.status}</span></div>
          <h3>{p.name}</h3>
          <small className="muted">{[p.client, p.location].filter(Boolean).join(' · ') || 'No client or location yet'}</small>
          <div className="track"><div className="actual" style={{ width: `${Math.min(100, p.actual)}%` }}/></div>
          <small>{p.actual}% complete · {p.activities} activities</small>
          <ul className="card-facts">
            <li><CalendarDays size={13}/>{p.plan ? <>Plan #{p.plan.id} · finishes {fmtDate(p.plan.finish_date)}</> : 'No approved plan yet'}</li>
            {p.drafts > 0 && <li><ClipboardCheck size={13}/>{p.drafts} draft plan(s) to approve</li>}
            {p.pending_reviews > 0 && <li><ClipboardCheck size={13}/>{p.pending_reviews} value(s) to review</li>}
            {p.high_risk > 0 && <li className="amber"><AlertTriangle size={13}/>{p.high_risk} high-risk activit{p.high_risk === 1 ? 'y' : 'ies'}</li>}
            <li><UsersIcon size={13}/>{p.team.length} on the team</li>
            {p.completion_date && <li><MapPin size={13}/>Completion {fmtDate(p.completion_date)}</li>}
          </ul>
          <button className={p.id === current ? '' : 'primary'} onClick={() => onSwitch(p.id)}>{p.id === current ? 'Open (current)' : `Open ${p.code}`}</button>
        </motion.article>)}
      </motion.div>
      {!projects.length && <p className="muted">No projects yet.</p>}
    </section>
  </>;
}

/** The current project's details and team (admins and the project's managers can change them). */
export function TeamPage({ user, project, onChanged }) {
  const [team, setTeam] = useState([]);
  const [people, setPeople] = useState([]);
  const [pick, setPick] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const editable = project.can_manage;
  const load = () => Promise.all([request(`/projects/${project.id}/members`), can(user, 'manager') ? request('/users') : []])
    .then(([members, users]) => { setTeam(members); setPeople(users); }).catch((e) => setError(e.message));
  useEffect(() => { load(); }, [project.id]);

  async function act(fn, message) {
    setBusy(true); setError(''); setNotice('');
    try { const r = await fn(); setNotice(typeof message === 'function' ? message(r) : message); await load(); onChanged(); return r; }
    catch (e) { setError(e.message); } finally { setBusy(false); }
  }
  const inTeam = new Set(team.map((m) => m.username));
  const candidates = people.filter((u) => !inTeam.has(u.username) && u.role !== 'admin');

  return <div className="review-grid">
    <section className="panel">
      <div className="section-title"><h2>{project.code} team</h2><span className="muted">{team.length} member(s)</span></div>
      {error && <div className="error" role="alert">{error}</div>}
      {notice && <div className="notice" role="status">{notice}</div>}
      <div className="table-scroll"><table><thead><tr><th>Name</th><th>Role</th><th/></tr></thead>
        <tbody>{team.map((m) => <tr key={m.username}>
          <td><span className="avatar small">{initials(m.display_name)}</span>{m.display_name} <small className="muted">{m.username}</small></td>
          <td>{ROLE_NAME[m.role] || m.role}</td>
          <td className="row-actions">{editable && (m.username !== user.username || user.role === 'admin') &&
            <button disabled={busy} title="Remove from this project" onClick={() => window.confirm(`Remove ${m.display_name} from ${project.code}? Their upcoming tasks here become unassigned.`)
              && act(() => request(`/projects/${project.id}/members/${m.username}`, { method: 'DELETE' }),
                (r) => `${m.display_name} removed; ${r.unassigned_tasks} upcoming task(s) unassigned.`)}><Trash2 size={14}/></button>}</td>
        </tr>)}</tbody></table></div>
      {editable && <form className="add-member" onSubmit={(e) => { e.preventDefault(); if (pick) act(() => request(`/projects/${project.id}/members`, post({ username: pick })), `${pick} joined ${project.code}.`).then(() => setPick('')); }}>
        <select value={pick} onChange={(e) => setPick(e.target.value)} aria-label="Person to add">
          <option value="">Add a person to this project…</option>
          {candidates.map((u) => <option key={u.username} value={u.username}>{u.display_name} · {ROLE_NAME[u.role] || u.role}</option>)}
        </select>
        <button className="primary" disabled={!pick || busy}><UserPlus size={14}/> Add</button>
      </form>}
      <p className="footnote">Only the people on a project's team can open it. Engineers given work in a plan join the team automatically. The admin sees every project.</p>
    </section>
    <section className="panel">
      <span className="eyebrow">PROJECT DETAILS</span><h2>{project.name}</h2>
      <form className="new-project" key={project.id} onSubmit={(e) => {
        e.preventDefault();
        const f = Object.fromEntries(new FormData(e.currentTarget));
        const body = Object.fromEntries(Object.entries(f).filter(([, v]) => v !== '').map(([k, v]) => [k, k === 'days_per_week' ? Number(v) : v]));
        act(() => request(`/projects/${project.id}`, patch(body)), 'Project details saved.');
      }}>
        <label className="wide">Name<input name="name" defaultValue={project.name} disabled={!editable} minLength={2} maxLength={200}/></label>
        <label>Code<input value={project.code} disabled/><small className="muted">Fixed: it is part of every activity ID.</small></label>
        <label>Status<select name="status" defaultValue={project.status} disabled={!editable}>
          {Object.entries(STATUS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <label>Client<input name="client" defaultValue={project.client || ''} disabled={!editable} maxLength={200}/></label>
        <label>Location<input name="location" defaultValue={project.location || ''} disabled={!editable} maxLength={200}/></label>
        <label>Start date<input name="start_date" type="date" defaultValue={project.start_date || ''} disabled={!editable}/></label>
        <label>Completion date<input name="completion_date" type="date" defaultValue={project.completion_date || ''} disabled={!editable}/></label>
        <label>Working days per week<select name="days_per_week" defaultValue={String(project.days_per_week || 6)} disabled={!editable}>
          <option value="6">6 (Mon–Sat)</option><option value="5">5 (Mon–Fri)</option><option value="7">7 (every day)</option></select></label>
        {editable && <div className="actions wide"><button className="primary" disabled={busy}><Save size={14}/> Save details</button></div>}
      </form>
      {!editable && <p className="footnote">Only the admin or a manager on this team can change the details.</p>}
    </section>
    <CalendarPanel editable={editable}/>
  </div>;
}

/** Holidays, non-working seasons and site closures: plans skip them. */
function CalendarPanel({ editable }) {
  const [calendar, setCalendar] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const load = () => request('/calendar').then(setCalendar).catch((e) => setError(e.message));
  useEffect(() => { load(); }, []);
  async function act(fn) {
    setBusy(true); setError('');
    try { setCalendar(await fn()); } catch (e) { setError(e.message); } finally { setBusy(false); }
  }
  return <section className="panel calendar-panel">
    <div className="section-title"><div><span className="eyebrow"><CalendarDays size={11}/> WORKING CALENDAR</span>
      <h2>Holidays and closures</h2></div>
      {editable && <button disabled={busy} onClick={() => act(() => request('/calendar/national-holidays', post({})))}
        title="Republic Day, Independence Day and Gandhi Jayanti for the years of the plans">Add national holidays</button>}</div>
    <p className="muted">{calendar ? `Site works ${calendar.days_per_week} days a week. ` : ''}{calendar?.note}</p>
    {calendar?.planned_on_closed_days?.length > 0 && <p className="error">Approved tasks fall on {calendar.planned_on_closed_days.length} closed day(s)
      ({calendar.planned_on_closed_days.slice(0, 3).map(fmtDate).join(', ')}). Use Re-plan on Day plans to move them.</p>}
    {error && <p className="error" role="alert">{error}</p>}
    {calendar?.items.length ? <div className="table-scroll"><table><thead><tr><th>Dates</th><th>Name</th><th>Kind</th><th/></tr></thead>
      <tbody>{calendar.items.map((h) => <tr key={h.id}>
        <td>{fmtDate(h.start_date)}{h.end_date !== h.start_date ? ` – ${fmtDate(h.end_date)} (${h.days} days)` : ''}</td><td>{h.name}</td>
        <td>{h.kind_label}</td>
        <td className="row-actions">{editable && <button disabled={busy} aria-label={`Remove ${h.name}`}
          onClick={() => act(() => request(`/calendar/${h.id}`, { method: 'DELETE' }))}><Trash2 size={13}/></button>}</td>
      </tr>)}</tbody></table></div> : <p className="muted">No holidays or closures yet.</p>}
    {editable && <form className="new-project" onSubmit={(e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const f = Object.fromEntries([...new FormData(form)].filter(([, v]) => v !== ''));
      act(() => request('/calendar', post(f))).then(() => form.reset());
    }}>
      <label className="wide">Name<input name="name" required minLength={2} maxLength={200} placeholder="e.g. Diwali, monsoon stop, site closed for VIP visit"/></label>
      <label>From<input type="date" name="start_date" required/></label>
      <label>To (optional)<input type="date" name="end_date"/></label>
      <label>Kind<select name="kind" defaultValue="holiday"><option value="holiday">Holiday</option>
        <option value="season">Non-working season (e.g. monsoon)</option><option value="closure">Site closure</option></select></label>
      <div className="actions"><button className="primary" disabled={busy}><Plus size={14}/> Add</button></div>
    </form>}
  </section>;
}
