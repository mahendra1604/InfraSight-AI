const TOKEN_KEY = 'infrasight.token';

export function getToken() {
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
}

export function setToken(token) {
  try { token ? localStorage.setItem(TOKEN_KEY, token) : localStorage.removeItem(TOKEN_KEY); } catch { /* private mode */ }
}

let unauthorizedHandler = () => {};
export function onUnauthorized(handler) { unauthorizedHandler = handler; }

/* The project the user is working in. Every request names it (X-Project-Id), and the choice is remembered per user
   on this browser, so an engineer who works on one project opens straight into it next time. */
const PROJECT_KEY = 'infrasight.project';
let projectUser = null;
let projectId = null;
const readProjects = () => { try { return JSON.parse(localStorage.getItem(PROJECT_KEY)) || {}; } catch { return {}; } };
export function rememberedProject(username) { projectUser = username; projectId = readProjects()[username] ?? null; return projectId; }
export function getProjectId() { return projectId; }
export function setProjectId(id) {
  projectId = id ?? null;
  if (!projectUser) return;
  try { localStorage.setItem(PROJECT_KEY, JSON.stringify({ ...readProjects(), [projectUser]: projectId })); } catch { /* private mode */ }
}

function authHeaders(init) {
  const headers = new Headers(init || {});
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (projectId != null && !headers.has('X-Project-Id')) headers.set('X-Project-Id', String(projectId));
  return headers;
}

/** Fetch an API path. Never calls res.json() on a non-JSON body (e.g. a proxy error page). */
export async function request(path, options = {}) {
  const headers = authHeaders(options.headers);
  let res;
  try {
    res = await fetch('/api' + path, { ...options, headers });
  } catch {
    const error = new Error(navigator.onLine === false ? 'You are offline.'
      : 'Cannot reach the InfraSight API. Start the backend (start.cmd), then retry.');
    error.offline = true;   // no answer at all: a submission can wait in the outbox
    throw error;
  }
  const type = res.headers.get('content-type') || '';
  let data = null;
  if (type.includes('application/json')) {
    try { data = await res.json(); } catch { data = null; }
  } else {
    data = await res.text().catch(() => '');
  }
  if (res.status === 401 && !path.startsWith('/auth/login')) unauthorizedHandler();
  if (!res.ok) {
    const detail = data && typeof data === 'object' ? data.detail : null;
    let message = typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map((d) => `${(d.loc || []).slice(-1)[0] || 'field'}: ${d.msg}`).join('; ') : null;
    if (!message) {
      message = [502, 503, 504].includes(res.status)
        ? 'The API did not answer (backend stopped or proxy timeout). Check the backend terminal.'
        : `Request failed (HTTP ${res.status}).`;
    }
    const error = new Error(message);
    error.status = res.status;
    throw error;
  }
  return data;
}

export const post = (body) => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
export const put = (body) => ({ ...post(body), method: 'PUT' });
export const patch = (body) => ({ ...post(body), method: 'PATCH' });

export function postForm(path, fields, { projectId: forProject } = {}) {
  const body = new FormData();
  Object.entries(fields).forEach(([key, value]) => {
    if (value === undefined || value === null) return;
    (Array.isArray(value) ? value : [value]).forEach((v) => body.append(key, v));
  });
  return request(path, { method: 'POST', body, headers: forProject != null ? { 'X-Project-Id': String(forProject) } : undefined });
}

/** Print a printable page in this browser (choose "Save as PDF" in the print dialog). */
export async function printPage(path) {
  const res = await fetch('/api' + path, { headers: authHeaders() });
  if (!res.ok) throw new Error(`The printable page failed (HTTP ${res.status})`);
  const html = await res.text();
  const frame = document.createElement('iframe');
  frame.setAttribute('aria-hidden', 'true');
  frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0';
  document.body.appendChild(frame);
  await new Promise((resolve) => { frame.onload = resolve; frame.srcdoc = html; });
  frame.contentWindow.focus();
  frame.contentWindow.print();
  setTimeout(() => frame.remove(), 60000);
}

/** Fetch a protected image (needs the Authorization header) as an object URL. */
export async function imageUrl(path) {
  const res = await fetch('/api' + path, { headers: authHeaders() });
  if (!res.ok) throw new Error(`Image failed (HTTP ${res.status})`);
  return URL.createObjectURL(await res.blob());
}

/** Download a file that needs the Authorization header. */
export async function download(path, filename) {
  const res = await fetch('/api' + path, { headers: authHeaders() });
  if (res.status === 503 && res.headers.get('X-Printable') === 'html') {
    // the server has no browser to make PDFs (a small free host): the same page is printed by this browser
    return printPage(path + (path.includes('?') ? '&' : '?') + 'as=html');
  }
  if (!res.ok) {
    let detail = '';
    try { detail = (await res.json()).detail; } catch { /* not JSON */ }
    throw new Error(typeof detail === 'string' && detail ? detail : `Download failed (HTTP ${res.status})`);
  }
  const url = URL.createObjectURL(await res.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const ROLE_RANK = { viewer: 0, engineer: 1, manager: 2, admin: 3 };
export const can = (user, role) => (ROLE_RANK[user?.role] ?? -1) >= ROLE_RANK[role];

export const fmtDate = (iso) => {
  if (!iso) return '—';
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00` : iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' });
};

export const pct = (value, digits = 0) => (value == null ? '—' : `${Number(value).toFixed(digits)}%`);
