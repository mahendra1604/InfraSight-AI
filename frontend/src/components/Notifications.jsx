import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { Bell, BellRing, CheckCheck, ClipboardCheck, CloudOff, Send, UploadCloud } from 'lucide-react';
import { can, fmtDate, post, request } from '../api';
import { discardOutboxItem, flushOutbox, onOutboxChange } from '../offline';
import { todayIso } from './ProjectDpr';

const ago = (iso) => {
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${Math.round(minutes / 60)} h ago`;
  return fmtDate(iso);
};

/** Header bell: messages from every project the person is on; a click opens the screen where they act on it. */
export function NotificationBell({ onOpen }) {
  const [data, setData] = useState({ unread: 0, items: [] });
  const [open, setOpen] = useState(false);
  const box = useRef(null);
  const load = useCallback(() => request('/notifications?limit=25').then(setData).catch(() => {}), []);
  useEffect(() => { load(); const timer = setInterval(load, 30000); return () => clearInterval(timer); }, [load]);
  useEffect(() => {
    if (!open) return undefined;
    load();
    const close = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false); };
    const esc = (e) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', esc);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', esc); };
  }, [open, load]);
  const markAll = () => request('/notifications/read', post({})).then(load).catch(() => {});
  const choose = (n) => {
    setOpen(false);
    if (!n.read) request('/notifications/read', post({ ids: [n.id] })).then(load).catch(() => {});
    onOpen(n);
  };
  const Icon = data.unread ? BellRing : Bell;
  return <div className="bell" ref={box}>
    <button className="motion-toggle" onClick={() => setOpen(!open)} aria-expanded={open} title="Notifications"
      aria-label={`Notifications${data.unread ? `, ${data.unread} unread` : ''}`}>
      <Icon size={15}/>{data.unread > 0 && <b>{data.unread > 99 ? '99+' : data.unread}</b>}
    </button>
    <AnimatePresence>{open && <motion.div className="bell-menu" initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -6 }}
      transition={{ duration: 0.15 }} role="dialog" aria-label="Notifications">
      <div className="bell-head"><strong>Notifications</strong>
        {data.unread > 0 && <button className="linklike" onClick={markAll}><CheckCheck size={13}/> Mark all read</button>}</div>
      {data.items.length ? data.items.map((n) => <button key={n.id} className={`bell-item ${n.read ? '' : 'unread'}`} onClick={() => choose(n)}>
        {n.project_code && <span className="code">{n.project_code}</span>}
        <span className="text"><span className="title">{n.title.replace(`${n.project_code}: `, '')}</span>
          {n.body && <small>{n.body}</small>}<small className="when">{ago(n.created_at)}</small></span>
      </button>) : <p className="muted">Nothing yet. Plans waiting for approval, day reports, reviews and reminders appear here.</p>}
    </motion.div>}</AnimatePresence>
  </div>;
}

const STATE = {
  reported: ['Reported', 'verdict-ok'], reading: ['Being read', ''], missing: ['Not yet', 'verdict-warn'], no_tasks: ['No tasks', ''],
};

/** Who sent a day report today, and how it compared with the plan. */
export function ReportingBoard({ user, openReview }) {
  const [date, setDate] = useState(todayIso());
  const [board, setBoard] = useState(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => request(`/reporting-status?date=${date}`).then(setBoard).catch((e) => setMessage(e.message)), [date]);
  useEffect(() => { load(); }, [load]);
  async function remind(usernames) {
    setBusy(true); setMessage('');
    try { const r = await request('/reporting-status/remind', post({ date, usernames })); setMessage(r.message); load(); }
    catch (e) { setMessage(e.message); } finally { setBusy(false); }
  }
  const manager = can(user, 'manager');
  return <section className="panel reporting-board">
    <div className="section-title"><div><span className="eyebrow"><ClipboardCheck size={11}/> DAY REPORTS</span>
      <h2>{board ? `${board.summary.reported} of ${board.summary.expected} engineer(s) reported` : 'Day reports'}</h2></div>
      <input type="date" value={date} max={todayIso()} onChange={(e) => e.target.value && setDate(e.target.value)} aria-label="Day"/></div>
    {board?.rows.length ? <div className="table-scroll"><table><thead><tr><th>Engineer</th><th>Tasks</th><th>Day report</th><th>Plan check</th><th/></tr></thead>
      <tbody>{board.rows.map((r) => <tr key={r.username}>
        <td>{r.display_name}</td><td>{r.tasks || '—'}</td>
        <td><span className={`pill ${STATE[r.state][1]}`}>{STATE[r.state][0]}</span>
          {r.submitted_at && <small className="muted"> {new Date(r.submitted_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</small>}
          {r.reminded && r.state === 'missing' && <small className="muted"> · reminded</small>}</td>
        <td>{r.summary ? `${r.summary.met ?? 0} of ${r.summary.planned ?? 0} met` : '—'}
          {r.review?.pending ? <small className="muted"> · {r.review.pending} to review</small> : null}</td>
        <td className="row-actions">{manager && r.state === 'missing' && <button disabled={busy} onClick={() => remind([r.username])}><Send size={13}/> Remind</button>}
          {r.review?.pending > 0 && openReview && <button onClick={openReview}>Review</button>}</td>
      </tr>)}</tbody></table></div>
      : <p className="muted">{board ? 'No engineers on this project have tasks that day.' : 'Loading…'}</p>}
    {manager && board?.summary.missing > 1 && <button disabled={busy} onClick={() => remind(null)}><Send size={14}/> Remind all {board.summary.missing} who have not reported</button>}
    {board?.unassigned_tasks > 0 && <p className="footnote">{board.unassigned_tasks} task(s) that day have no engineer.</p>}
    {message && <p className="notice">{message}</p>}
    <p className="footnote">Engineers who have not reported by the evening get an automatic reminder (REMINDER_HOUR, 18:00 by default).</p>
  </section>;
}

/** Items waiting in this browser's outbox (no connection when they were sent). */
export function OutboxBanner({ onSent }) {
  const [items, setItems] = useState([]);
  const [busy, setBusy] = useState(false);
  useEffect(() => onOutboxChange(setItems), []);
  useEffect(() => {
    const send = () => flushOutbox().then((r) => r.sent && onSent?.(r.sent));
    window.addEventListener('online', send);
    send();
    const timer = setInterval(send, 60000);
    return () => { window.removeEventListener('online', send); clearInterval(timer); };
  }, [onSent]);
  if (!items.length) return null;
  const failed = items.filter((i) => i.error);
  return <div className="outbox" role="status">
    <CloudOff size={16}/>
    <span>{items.length - failed.length > 0 && `${items.length - failed.length} item(s) wait to be sent — they go out automatically when the connection is back. `}
      {failed.map((i) => <span key={i.id} className="outbox-failed">“{i.label}” was refused: {i.error}
        <button className="linklike" onClick={() => discardOutboxItem(i.id)}>discard</button></span>)}</span>
    <button disabled={busy} onClick={async () => { setBusy(true); const r = await flushOutbox(); setBusy(false); if (r.sent) onSent?.(r.sent); }}>
      <UploadCloud size={14}/> Send now</button>
  </div>;
}
