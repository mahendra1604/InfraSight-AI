import React, { useEffect, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { Camera, ImageOff, MapPin, Trash2, X } from 'lucide-react';
import { can, fmtDate, imageUrl, request } from '../api';
import { sendOrQueue } from '../offline';
import { todayIso } from './ProjectDpr';

/** A protected image: fetched with the sign-in header, shown from memory. */
export function AuthImage({ photoId, size = 'thumb', alt = '', className }) {
  const [src, setSrc] = useState(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let url = null;
    let alive = true;
    imageUrl(`/photos/${photoId}/image?size=${size}`).then((u) => { url = u; if (alive) setSrc(u); else URL.revokeObjectURL(u); })
      .catch(() => alive && setFailed(true));
    return () => { alive = false; if (url) URL.revokeObjectURL(url); };
  }, [photoId, size]);
  if (failed) return <span className={`img-missing ${className || ''}`}><ImageOff size={18}/></span>;
  return src ? <img src={src} alt={alt} className={className}/> : <span className={`img-loading ${className || ''}`}/>;
}

const when = (p) => p.taken_at ? new Date(p.taken_at).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : null;

function Lightbox({ photo, onClose }) {
  useEffect(() => {
    const esc = (e) => e.key === 'Escape' && onClose();
    document.addEventListener('keydown', esc);
    return () => document.removeEventListener('keydown', esc);
  }, [onClose]);
  return <motion.div className="lightbox" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={onClose} role="dialog"
    aria-label="Photo">
    <figure onClick={(e) => e.stopPropagation()}>
      <AuthImage photoId={photo.id} size="full" alt={photo.caption || photo.filename}/>
      <figcaption><strong>{photo.activity_id ? `${photo.activity_id} · ${photo.activity_name || ''}` : 'Whole site'}</strong>
        <span>{fmtDate(photo.work_date)}{photo.caption ? ` · ${photo.caption}` : ''} · by {photo.uploaded_by}</span>
        {when(photo) && <span>Taken {when(photo)}{photo.taken_other_day ? ' — on another day than it is filed under' : ''}</span>}
        {photo.latitude != null && <a href={`https://www.openstreetmap.org/?mlat=${photo.latitude}&mlon=${photo.longitude}#map=18/${photo.latitude}/${photo.longitude}`}
          target="_blank" rel="noreferrer"><MapPin size={12}/> {photo.latitude.toFixed(5)}, {photo.longitude.toFixed(5)}</a>}</figcaption>
      <button className="close" onClick={onClose} aria-label="Close"><X size={18}/></button>
    </figure>
  </motion.div>;
}

function Thumb({ photo, onOpen, onDelete }) {
  return <div className="thumb">
    <button className="thumb-img" onClick={() => onOpen(photo)} title={photo.caption || photo.filename}>
      <AuthImage photoId={photo.id} alt={photo.caption || photo.filename}/></button>
    <small>{photo.activity_id || 'Site'}{photo.caption ? ` · ${photo.caption}` : ''}</small>
    {photo.taken_other_day && <small className="amber">taken {photo.taken_at.slice(0, 10)}</small>}
    {onDelete && <button className="thumb-del" onClick={() => onDelete(photo)} aria-label="Remove photo"><Trash2 size={12}/></button>}
  </div>;
}

/** Photos of one activity and/or day (Report review, My day). */
export function PhotoStrip({ activityId, date, refreshKey, empty }) {
  const [items, setItems] = useState(null);
  const [open, setOpen] = useState(null);
  useEffect(() => {
    const query = new URLSearchParams({ ...(activityId ? { activity_id: activityId } : {}), ...(date ? { date } : {}) });
    request(`/photos?${query}`).then(setItems).catch(() => setItems([]));
  }, [activityId, date, refreshKey]);
  if (!items) return null;
  if (!items.length) return empty ? <p className="muted">{empty}</p> : null;
  return <>
    <div className="photo-strip">{items.map((p) => <Thumb key={p.id} photo={p} onOpen={setOpen}/>)}</div>
    <AnimatePresence>{open && <Lightbox photo={open} onClose={() => setOpen(null)}/>}</AnimatePresence>
  </>;
}

/** Add site photos for a day; tasks of that day are offered as the activity. Works offline (sent later). */
export function PhotoUpload({ date, tasks = [], activities = [], onAdded }) {
  const [files, setFiles] = useState([]);
  const [activityId, setActivityId] = useState('');
  const [caption, setCaption] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const options = tasks.length ? tasks.map((t) => [t.activity_id, t.activity_name]) : activities.map((a) => [a.id, a.name]);
  async function submit() {
    setBusy(true); setMessage('');
    try {
      const r = await sendOrQueue('/photos', { files, activity_id: activityId || undefined, work_date: date, caption: caption || undefined },
        `${files.length} photo(s) for ${date}`);
      setMessage(r.queued ? 'No connection: the photos are kept on this device and sent automatically later.' : r.message);
      setFiles([]); setCaption('');
      onAdded?.();
    } catch (e) { setMessage(e.message); } finally { setBusy(false); }
  }
  return <div className="photo-upload">
    <label className="dropzone small">
      <Camera size={20}/>
      <span>{files.length ? `${files.length} photo(s) chosen` : 'Take or choose site photos'}</span>
      <input type="file" accept="image/*" capture="environment" multiple onChange={(e) => setFiles([...e.target.files].slice(0, 20))}/>
    </label>
    {files.length > 0 && <div className="form-row">
      <label className="field">Activity<select value={activityId} onChange={(e) => setActivityId(e.target.value)}>
        <option value="">Whole site</option>{options.map(([id, name]) => <option key={id} value={id}>{id} · {name}</option>)}</select></label>
      <label className="field">Caption (optional)<input value={caption} maxLength={300} placeholder="e.g. drain at km 0.4, before concreting"
        onChange={(e) => setCaption(e.target.value)}/></label>
    </div>}
    {files.length > 0 && <button className="primary" disabled={busy} onClick={submit}><Camera size={14}/> {busy ? 'Sending…' : `Add ${files.length} photo(s)`}</button>}
    {message && <p className="notice">{message}</p>}
  </div>;
}

export function PhotosPage({ user, data }) {
  const [activityId, setActivityId] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [items, setItems] = useState([]);
  const [open, setOpen] = useState(null);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const query = new URLSearchParams({ ...(activityId ? { activity_id: activityId } : {}), ...(from ? { from } : {}), ...(to ? { to } : {}) });
    request(`/photos?${query}`).then(setItems).catch((e) => setError(e.message));
  }, [activityId, from, to, refresh]);
  const remove = (p) => window.confirm('Remove this photo?') &&
    request(`/photos/${p.id}`, { method: 'DELETE' }).then(() => setRefresh((n) => n + 1)).catch((e) => setError(e.message));
  const byDay = items.reduce((acc, p) => { (acc[p.work_date] ||= []).push(p); return acc; }, {});
  return <>
    {can(user, 'engineer') && <section className="panel"><span className="eyebrow"><Camera size={11}/> ADD PHOTOS</span><h2>Site photos as evidence</h2>
      <p className="muted">Photos are filed under a day and an activity. The phone's own time and GPS position are kept when it recorded them,
        and a photo taken on another day is marked.</p>
      <PhotoUpload date={todayIso()} activities={data.activities} onAdded={() => setRefresh((n) => n + 1)}/></section>}
    <section className="panel">
      <div className="section-title"><h2>Gallery</h2><span className="muted">{items.length} photo(s)</span></div>
      <div className="form-row filters">
        <label className="field">Activity<select value={activityId} onChange={(e) => setActivityId(e.target.value)}>
          <option value="">All</option>{data.activities.map((a) => <option key={a.id} value={a.id}>{a.id} · {a.name}</option>)}</select></label>
        <label className="field">From<input type="date" value={from} onChange={(e) => setFrom(e.target.value)}/></label>
        <label className="field">To<input type="date" value={to} onChange={(e) => setTo(e.target.value)}/></label>
      </div>
      {error && <p className="error">{error}</p>}
      {Object.entries(byDay).map(([day, photos]) => <div key={day} className="photo-day">
        <h3>{fmtDate(day)}</h3>
        <div className="photo-grid">{photos.map((p) => <Thumb key={p.id} photo={p} onOpen={setOpen}
          onDelete={can(user, 'manager') || p.uploaded_by === user.username ? remove : null}/>)}</div>
      </div>)}
      {!items.length && <p className="muted">No photos yet{activityId || from || to ? ' for this filter' : ''}.</p>}
    </section>
    <AnimatePresence>{open && <Lightbox photo={open} onClose={() => setOpen(null)}/>}</AnimatePresence>
  </>;
}
