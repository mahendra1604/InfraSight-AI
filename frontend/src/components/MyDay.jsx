import React, { useEffect, useState } from 'react';
import { motion } from 'motion/react';
import { AlertOctagon, ArrowRightLeft, CalendarCheck, CalendarOff, Camera, ChevronLeft, ChevronRight, CloudOff, FileDown, FileSearch,
  ListChecks, Send } from 'lucide-react';
import { download, fmtDate, request } from '../api';
import { saveDay, savedDay, sendOrQueue } from '../offline';
import { HindranceForm } from './Hindrances';
import { PhotoStrip, PhotoUpload } from './Photos';
import { staggerChild, staggerParent } from '../motion';
import { JobTracker, num, qty, StatePill, VerdictPill } from './Analyse';
import { addDays, PdfLangSelect, usePdfLang } from './DayPlans';
import { todayIso } from './ProjectDpr';

const weekday = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' });

function TaskCard({ task }) {
  return <motion.div className={`task-card state-${task.state}`} variants={staggerChild}>
    <div className="task-top"><small className="activity-id">{task.activity_id}</small><StatePill state={task.state}/></div>
    <strong>{task.activity_name}</strong>
    <div className="task-target">{task.unit === '%' ? <>Complete <b>{num(task.target, 1)}%</b> of the activity</> : <>Target <b>{qty(task.target, task.unit)}</b></>}</div>
    <small className="muted">Day {task.day_number} of {task.days_total} · by the end of the day {qty(task.cumulative_target, task.unit)}
      {task.unit !== '%' ? ` (${num(task.cumulative_percent, 1)}%)` : ''}{task.carried_over ? ' · includes work carried over' : ''}</small>
    {task.verdict && <p className="task-check"><VerdictPill verdict={task.verdict}/>{task.done != null ? ` you reported ${qty(task.done, task.unit)}` : ''}</p>}
  </motion.div>;
}

export function MyDayPage({ user, onChanged, switchProject, initialDate, activities = [] }) {
  const [date, setDate] = useState(initialDate || todayIso());
  const [day, setDay] = useState(null);
  const [offlineCopy, setOfflineCopy] = useState(null);
  const [queued, setQueued] = useState('');
  const [photoKey, setPhotoKey] = useState(0);
  const [hindrance, setHindrance] = useState(false);
  const [error, setError] = useState('');
  const [text, setText] = useState('');
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [activeJob, setActiveJob] = useState(null);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    request(`/day?date=${date}`).then((d) => { setDay(d); setError(''); setOfflineCopy(null); saveDay(date, d); }).catch((e) => {
      const copy = e.offline ? savedDay(date) : null;   // no signal on site: show the copy saved last time
      if (copy) { setDay(copy.day); setOfflineCopy(copy.at); setError(''); } else setError(e.message);
    });
  }, [date, refresh]);
  const future = date > todayIso();
  const [lang, setLang] = usePdfLang();
  const pdf = (path, name) => download(path, name).catch((e) => setError(e.message));

  function template() {
    setText(`${(day?.tasks || []).map((t) => `${t.activity_name}: ${t.unit === '%' ? '__% complete in total' : `__ ${t.unit} done today`}`).join('\n')}\nIssues / delays: `);
  }

  async function submit() {
    setBusy(true); setError('');
    try {
      const job = await sendOrQueue('/daily-reports', { text: file ? undefined : text, file: file || undefined, work_date: date },
        `Day report for ${date}`);
      if (job.queued) setQueued(`No connection: your day report for ${fmtDate(date)} is kept on this device and sent automatically when the signal is back.`);
      else setActiveJob(job.id);
      setText(''); setFile(null);
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  const tasks = day?.tasks || [];
  return <>
    <section className="panel day-header">
      <div><span className="eyebrow">{date === todayIso() ? 'TODAY' : future ? 'COMING UP' : 'PAST DAY'}</span><h2>{weekday(date)}</h2>
        <p className="muted">{day?.plan ? `${day.plan.title} · project finish ${fmtDate(day.plan.finish_date)}` : 'No plan has been approved yet. Your manager prepares it from the DPR.'}</p></div>
      <div className="date-nav">
        <button aria-label="Previous day" onClick={() => setDate(addDays(date, -1))}><ChevronLeft size={14}/></button>
        <input type="date" value={date} onChange={(e) => e.target.value && setDate(e.target.value)}/>
        <button aria-label="Next day" onClick={() => setDate(addDays(date, 1))}><ChevronRight size={14}/></button>
        {date !== todayIso() && <button onClick={() => setDate(todayIso())}>Today</button>}
      </div>
      <div className="pdf-row">
        <PdfLangSelect lang={lang} setLang={setLang}/>
        <button onClick={() => pdf(`/day/sheet.pdf?date=${date}&lang=${lang}`, `day-sheet-${date}.pdf`)}
          title="Your tasks and targets with columns to fill in on site; a photo of the filled sheet can be uploaded as the day report">
          <FileDown size={14}/> Day sheet (PDF)</button>
        <button onClick={() => pdf(`/day/lookahead.pdf?from=${date}&days=7&lang=${lang}`, `look-ahead-${date}.pdf`)}>
          <FileDown size={14}/> Next 7 days (PDF)</button>
      </div>
    </section>
    {error && <div className="error" role="alert">{error}</div>}
    {offlineCopy && <div className="outbox" role="status"><CloudOff size={16}/><span>Offline: showing the copy saved {new Date(offlineCopy).toLocaleString()}.
      A day report you send now waits on this device until the connection is back.</span></div>}
    {queued && <p className="notice">{queued}</p>}
    {day?.closed && <div className="replan-note"><p><CalendarOff size={15}/> {fmtDate(date)} is a non-working day on this project: <strong>{day.closed}</strong>.</p></div>}
    {day?.other_projects?.length > 0 && <div className="other-projects" role="status">
      <ArrowRightLeft size={16}/>
      <span>You also have work on {date === todayIso() ? 'this day' : fmtDate(date)} in {day.other_projects.map((p) => `${p.code} (${p.tasks} task${p.tasks === 1 ? '' : 's'})`).join(', ')}.</span>
      {switchProject && day.other_projects.map((p) => <button key={p.project_id} onClick={() => switchProject(p.project_id)}>Switch to {p.code}</button>)}
    </div>}
    <div className="myday-grid">
      <section className="panel">
        <span className="eyebrow"><ListChecks size={11}/> YOUR TASKS</span>
        <h2>{tasks.length ? `${tasks.length} task(s) planned for you` : 'Nothing planned for you on this day'}</h2>
        {tasks.length > 0 ? <motion.div className="task-cards" variants={staggerParent} initial="hidden" animate="show" key={date}>
          {tasks.map((t) => <TaskCard key={t.id} task={t}/>)}</motion.div>
          : <p className="muted">{day?.upcoming?.length ? 'Your next planned days are listed below.' : 'Tasks appear here once your manager approves a day-wise plan.'}</p>}
        {day?.upcoming?.length > 0 && <div className="upcoming"><span className="eyebrow">NEXT DAYS</span>
          {day.upcoming.map((u) => <button key={u.date} onClick={() => setDate(u.date)}>{fmtDate(u.date)} · {u.tasks} task(s)</button>)}</div>}
        {day?.other_tasks?.length > 0 && <details className="advanced"><summary>Other work on site this day ({day.other_tasks.length})</summary>
          <ul className="others">{day.other_tasks.map((t) => <li key={t.id}><small className="activity-id">{t.activity_id}</small>{t.activity_name} · {qty(t.target, t.unit)} · {t.assignee || 'unassigned'}</li>)}</ul></details>}
      </section>
      <section className="panel">
        <span className="eyebrow"><CalendarCheck size={11}/> DAY REPORT</span>
        <h2>Report what was done</h2>
        <p className="muted">Write it the way you would in a site diary, or attach a photo or scan of the report. The AI reads it without seeing your targets; InfraSight then checks each item against the plan and your manager confirms it.</p>
        {future ? <p className="notice">You can report a day once it has started.</p> : <div className="upload-form">
          <label className="field">What was done on {fmtDate(date)}
            <textarea rows="7" value={text} disabled={Boolean(file)} maxLength={100000} onChange={(e) => setText(e.target.value)}
              placeholder={'Drain D1 laying: 24 m done today.\nKerb stones: 15% complete in total.\nIssues: pump breakdown for 2 hours.'}/></label>
          {tasks.length > 0 && !file && <button type="button" className="linklike" onClick={template}>Start from my task list</button>}
          <label className="dropzone compact">
            <FileSearch size={18}/>
            <span>{file ? <><strong>{file.name}</strong> · {(file.size / 1024).toFixed(0)} KB <button type="button" className="linklike" onClick={(e) => { e.preventDefault(); setFile(null); }}>remove</button></>
              : 'Or attach a photo of your filled day sheet, a scan, PDF or Word file'}</span>
            <input type="file" accept=".txt,.docx,.pdf,.png,.jpg,.jpeg,.webp,.tif,.tiff,.bmp" onChange={(e) => setFile(e.target.files[0] || null)}/>
          </label>
          <div className="actions"><button className="primary" disabled={busy || (!file && !text.trim())} onClick={submit}><Send size={15}/> {busy ? 'Sending…' : 'Submit day report'}</button></div>
        </div>}
      </section>
    </div>
    <div className="myday-grid">
      <section className="panel">
        <span className="eyebrow"><Camera size={11}/> SITE PHOTOS</span>
        <h2>Photos for {fmtDate(date)}</h2>
        {future ? <p className="muted">Photos can be added once the day has started.</p>
          : <PhotoUpload date={date} tasks={tasks} activities={activities} onAdded={() => setPhotoKey((k) => k + 1)}/>}
        <PhotoStrip date={date} refreshKey={photoKey} empty="No photos for this day yet."/>
      </section>
      <section className="panel">
        <span className="eyebrow"><AlertOctagon size={11}/> HINDRANCE</span>
        <h2>Something stopping the work?</h2>
        <p className="muted">Land not handed over, a utility in the way, drawings pending, no material… Put it in the hindrance register the day it
          starts: it protects the project's time and your manager is told at once.</p>
        {hindrance ? <HindranceForm activities={activities.length ? activities : tasks.map((t) => ({ id: t.activity_id, name: t.activity_name }))}
          prefill={{ start_date: future ? todayIso() : date }} onSaved={() => { setHindrance(false); setQueued('Hindrance added to the register; your manager was told.'); }}/>
          : <button onClick={() => setHindrance(true)}><AlertOctagon size={14}/> Report a hindrance</button>}
      </section>
    </div>
    {activeJob && <JobTracker key={activeJob} jobId={activeJob} onFinished={() => { setRefresh((r) => r + 1); onChanged?.(); }}/>}
  </>;
}

export function MyReportsPage() {
  const [rows, setRows] = useState(null);
  const [open, setOpen] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => { request('/daily-reports').then(setRows).catch((e) => setError(e.message)); }, []);
  if (error) return <div className="error" role="alert">{error}</div>;
  if (!rows) return <section className="panel">Loading your reports…</section>;
  return <>
    <section className="panel">
      <span className="eyebrow">HISTORY</span><h2>Your day reports</h2>
      {rows.length ? <div className="table-scroll"><table><thead><tr><th>Day</th><th>Submitted</th><th>Report</th><th>Reading</th><th>Plan check</th><th>Manager</th><th/></tr></thead>
        <tbody>{rows.map((r) => {
          const s = r.verification?.summary;
          return <tr key={r.id}>
            <td>{fmtDate(r.work_date)}</td><td>{fmtDate(r.created_at)}</td><td>{r.filename}</td>
            <td><span className={`pill ${r.status === 'failed' ? 'warning' : ''}`}>{r.status}</span></td>
            <td>{s?.planned ? <span className={`pill ${s.met === s.planned ? 'verdict-ok' : 'warning'}`}>{s.met} of {s.planned} met</span> : <span className="muted">—</span>}</td>
            <td>{Object.entries(r.report_status || {}).map(([k, v]) => `${v} ${k}`).join(' · ') || '—'}</td>
            <td><button onClick={() => setOpen(open === r.id ? null : r.id)}>{open === r.id ? 'Close' : 'Open'}</button></td>
          </tr>;
        })}</tbody></table></div> : <p className="muted">You have not submitted a day report yet. Use My day to send one.</p>}
    </section>
    {open && <JobTracker key={open} jobId={open}/>}
  </>;
}
