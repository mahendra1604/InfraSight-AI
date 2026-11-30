/* Outbox for site work with poor signal: a day report or photos that cannot be sent are kept in this browser
   (IndexedDB, files included) and sent automatically when the connection is back. Each item remembers its project. */
import { getProjectId, postForm } from './api';

const DB_NAME = 'infrasight-outbox';
const STORE = 'items';
const listeners = new Set();

function openDb() {
  return new Promise((resolve, reject) => {
    if (!('indexedDB' in window)) { reject(new Error('This browser cannot keep items offline')); return; }
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE, { keyPath: 'id', autoIncrement: true });
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function tx(mode, fn) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const t = db.transaction(STORE, mode);
    const result = fn(t.objectStore(STORE));
    t.oncomplete = () => resolve(result?.result ?? result);
    t.onerror = () => reject(t.error);
  });
}

const notify = () => outboxItems().then((items) => listeners.forEach((fn) => fn(items))).catch(() => {});
export function onOutboxChange(fn) { listeners.add(fn); notify(); return () => listeners.delete(fn); }
export const outboxItems = () => tx('readonly', (s) => s.getAll()).catch(() => []);

/** Send now, or keep it for later when there is no connection. Returns the API answer, or { queued: true }. */
export async function sendOrQueue(path, fields, label) {
  try {
    return await postForm(path, fields);
  } catch (e) {
    if (!e.offline) throw e;
    await tx('readwrite', (s) => s.add({ path, fields, label, projectId: getProjectId(), createdAt: new Date().toISOString() }));
    notify();
    return { queued: true };
  }
}

let flushing = false;
/** Send everything waiting. Items the server refuses stay with the reason, so nothing is lost silently. */
export async function flushOutbox() {
  if (flushing) return { sent: 0 };
  flushing = true;
  let sent = 0;
  try {
    for (const item of await outboxItems()) {
      try {
        await postForm(item.path, item.fields, { projectId: item.projectId });
        await tx('readwrite', (s) => s.delete(item.id));
        sent += 1;
      } catch (e) {
        if (e.offline) break;   // still no connection: try again later
        await tx('readwrite', (s) => s.put({ ...item, error: e.message }));
      }
    }
  } finally {
    flushing = false;
    notify();
  }
  return { sent };
}

export const discardOutboxItem = (id) => tx('readwrite', (s) => s.delete(id)).then(notify);

/* "My day" keeps the last copy of each day it showed, to read offline. */
const dayKey = (date) => `infrasight.day.${getProjectId()}.${date}`;
export function saveDay(date, day) { try { localStorage.setItem(dayKey(date), JSON.stringify({ day, at: new Date().toISOString() })); } catch { /* full */ } }
export function savedDay(date) { try { return JSON.parse(localStorage.getItem(dayKey(date))); } catch { return null; } }
