import React, { useEffect, useState } from 'react';
import { KeyRound, Trash2, UserPlus } from 'lucide-react';
import { patch, post, request } from '../api';

const ROLES = [
  ['engineer', 'Site engineer', 'Sees their day plan and submits day reports'],
  ['manager', 'Project manager', 'Uploads DPRs, approves plans and confirms progress'],
  ['viewer', 'Viewer', 'Read-only dashboards and plans'],
  ['admin', 'Admin', 'Everything, plus user management'],
];

export function UsersPage({ user, projects = [] }) {
  const codes = Object.fromEntries(projects.map((p) => [p.id, p.code]));
  const [users, setUsers] = useState([]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [resetFor, setResetFor] = useState(null);
  const [password, setPassword] = useState('');
  const load = () => request('/users').then(setUsers).catch((e) => setError(e.message));
  useEffect(() => { load(); }, []);

  async function act(fn, message) {
    setBusy(true); setError(''); setNotice('');
    try { const r = await fn(); setNotice(typeof message === 'function' ? message(r) : message); await load(); return r; }
    catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  return <div className="review-grid">
    <section className="panel">
      <div className="section-title"><h2>Everyone who can sign in</h2><span className="muted">{users.length} account(s)</span></div>
      {error && <div className="error" role="alert">{error}</div>}
      {notice && <div className="notice" role="status">{notice}</div>}
      <div className="table-scroll"><table><thead><tr><th>Name</th><th>Username</th><th>Role</th><th>Projects</th><th/></tr></thead>
        <tbody>{users.map((u) => <tr key={u.username}>
          <td>{u.display_name}{u.username === user.username ? <small className="muted"> (you)</small> : null}</td>
          <td>{u.username}</td>
          <td><select value={u.role} disabled={busy || u.username === user.username}
            onChange={(e) => act(() => request(`/users/${u.username}`, patch({ role: e.target.value })), (r) => `${u.display_name} is now ${r.role}. ${r.note || ''}`)}>
            {ROLES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></td>
          <td>{u.role === 'admin' ? <span className="muted">All</span> : u.projects?.length
            ? <span className="code-list">{u.projects.map((id) => <span key={id} className="code">{codes[id] || `#${id}`}</span>)}</span>
            : <span className="pill warning">None</span>}</td>
          <td className="row-actions">
            {resetFor === u.username ? <form onSubmit={(e) => { e.preventDefault(); act(() => request(`/users/${u.username}`, patch({ password })), `Password reset for ${u.display_name}.`).then((r) => { if (r) { setResetFor(null); setPassword(''); } }); }}>
              <input type="password" minLength={6} required value={password} placeholder="New password" onChange={(e) => setPassword(e.target.value)}/>
              <button className="primary" disabled={busy}>Save</button><button type="button" onClick={() => setResetFor(null)}>Cancel</button></form>
              : <button onClick={() => { setResetFor(u.username); setPassword(''); }} disabled={busy}><KeyRound size={14}/> Reset password</button>}
            {u.username !== user.username && <button disabled={busy} onClick={() => window.confirm(`Delete ${u.display_name}? Their upcoming tasks become unassigned.`)
              && act(() => request(`/users/${u.username}`, { method: 'DELETE' }), (r) => `${u.display_name} deleted; ${r.unassigned_tasks} upcoming task(s) unassigned.`)}><Trash2 size={14}/></button>}
          </td>
        </tr>)}</tbody></table></div>
      <p className="footnote">Role changes and deletions apply immediately, even for someone who is signed in. Manage who works on a project from its Team page. Every change is recorded in the audit trail.</p>
    </section>
    <section className="panel">
      <span className="eyebrow"><UserPlus size={11}/> NEW ACCOUNT</span><h2>Add a person</h2>
      <form onSubmit={(e) => {
        e.preventDefault();
        const form = e.currentTarget;
        const data = new FormData(form);
        const f = { ...Object.fromEntries(data), project_ids: data.getAll('project_ids').map(Number) };
        act(() => request('/users', post(f)), `${f.display_name} can now sign in as ${f.username}.`).then((r) => r && form.reset());
      }}>
        <label>Full name<input name="display_name" required maxLength={80} placeholder="e.g. Priya Sharma"/></label>
        <label>Username<input name="username" required pattern="[a-z0-9._\-]{3,40}" title="3–40 lower-case letters, digits, dot, dash or underscore" placeholder="e.g. priya.s"/></label>
        <label>Role<select name="role" defaultValue="engineer">{ROLES.map(([value, label, hint]) => <option key={value} value={value}>{label}: {hint}</option>)}</select></label>
        <label>Temporary password<input name="password" type="password" required minLength={6}/></label>
        {projects.length > 0 && <fieldset className="project-checks"><legend>Projects</legend>
          {projects.map((p) => <label key={p.id} className="check"><input type="checkbox" name="project_ids" value={p.id}/> {p.code} · {p.name}</label>)}
          <small className="muted">Not needed for admins (they see every project). Engineers also join a project when given work in its plan.</small>
        </fieldset>}
        <button className="primary" disabled={busy}><UserPlus size={15}/> Create account</button>
      </form>
    </section>
  </div>;
}
