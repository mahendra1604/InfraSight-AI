import React, { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { Activity, AlertOctagon, ArrowUpRight, Bot, Box, Building2, CalendarCheck, Camera, CalendarDays, CalendarRange, ChevronRight, ClipboardList, FileText,
  FileUp, FolderKanban, GitBranch, LayoutDashboard, LogOut, Moon, Move3d, Presentation, Ruler, Send, ShieldCheck, Sparkles, Sun, TrendingUp,
  UserCog, Users as UsersIcon, X } from 'lucide-react';
import { can, fmtDate, getProjectId, getToken, onUnauthorized, post, rememberedProject, request, setProjectId, setToken } from './api';
import { DayPlansPage } from './components/DayPlans';
import { DependenciesPage } from './components/Dependencies';
import { HindrancesPage } from './components/Hindrances';
import { NotificationBell, OutboxBanner, ReportingBoard } from './components/Notifications';
import { PhotosPage } from './components/Photos';
import { SCurvePanel } from './components/SCurve';
import { Login } from './components/Login';
import { MyDayPage, MyReportsPage } from './components/MyDay';
import { ProjectDprPage } from './components/ProjectDpr';
import { ProjectPicker, ProjectsPage, ProjectSwitcher, TeamPage } from './components/Projects';
import { ReviewPage } from './components/Review';
import { RiskPage } from './components/Risk';
import { SchedulePage } from './components/Schedule';
import { SitePlansPage } from './components/SitePlans';
import { UsersPage } from './components/Users';
import { AnimatedNumber, FadeIn, GrowBar, PageTransition, staggerChild, staggerParent, useMotionSetting } from './motion';
import { TiltCard, useUi } from './ui';

const SiteModelPanel = lazy(() => import('./components/three/SiteModelPanel'));
const BackgroundWorld = lazy(() => import('./components/three/BackgroundWorld'));
const Skyline3D = lazy(() => import('./components/three/Skyline3D'));

const PAGES = {
  Projects: FolderKanban, Overview: LayoutDashboard, 'My day': CalendarCheck, 'My reports': ClipboardList, 'Project DPR': FileUp, 'Day plans': CalendarDays,
  'Report review': FileText, Hindrances: AlertOctagon, Photos: Camera, 'Site plans': Ruler, Activities: Activity, Dependencies: GitBranch, 'Delay risk': TrendingUp,
  Schedule: CalendarRange, 'Audit trail': ShieldCheck, Team: UserCog, Users: UsersIcon,
};
const ANALYSIS = ['Activities', 'Dependencies', 'Delay risk', 'Schedule', 'Audit trail'];
const MANAGER_NAV = ['Projects', 'Overview', 'Project DPR', 'Day plans', 'Report review', 'Hindrances', 'Photos', 'Site plans', ...ANALYSIS, 'Team'];
/** Each role gets its own screens: engineers work from their day plan, managers run the project, viewers read.
    Every screen except Projects and Users shows the project chosen in the sidebar, and nothing else. */
const NAV_BY_ROLE = {
  engineer: ['My day', 'My reports', 'Hindrances', 'Photos', 'Overview', 'Team'],
  viewer: ['Projects', 'Overview', 'Day plans', 'Hindrances', 'Photos', ...ANALYSIS, 'Team'],
  manager: MANAGER_NAV,
  admin: [...MANAGER_NAV, 'Users'],
};
const HOME = { engineer: 'My day' };
const TAGLINES = {
  Projects: 'Every project you can open, and what needs your attention in each.',
  Team: 'Who works on this project, its details and its working calendar.',
  Hindrances: 'What stopped or slowed the work, who it is attributable to, and the days lost.',
  Photos: 'Site photos as evidence, by activity and day.',
  Overview: 'A clear view of progress. A better view of what comes next.',
  'My day': 'Your tasks and targets for the day, and your day report.',
  'My reports': 'Your day reports and how each one compared with the plan.',
  'Project DPR': 'Turn a Detailed Project Report into a day-wise plan, or check a site progress report.',
  'Day plans': 'Day-wise targets, risk analysis, approvals and what is happening on site.',
  'Site plans': 'Read printed dimensions from a drawing, set activity quantities and start a draft schedule.',
  'Report review': 'Confirm what the AI read before it changes the project.',
  Activities: 'Planned versus actual progress for every schedule activity.',
  Dependencies: 'Critical path, float and the downstream impact of delays.',
  'Delay risk': 'Machine-learning delay probability and risk ranking.',
  Schedule: 'Import and version the project baseline.',
  'Audit trail': 'Every decision, who made it, and the evidence behind it.',
  Users: 'Who can sign in, what each role can do, and which projects they are on.',
};
const AUDIT_LABEL = { set_quantity: 'Activity quantity set', approve_plan: 'Day plan approved', edit_plan: 'Draft plan edited',
  discard_plan: 'Draft plan discarded', assign_plan: 'Engineer assignment', user_create: 'User created', user_update: 'User updated',
  user_delete: 'User deleted', project_create: 'Project created', project_update: 'Project details changed',
  team_add: 'Added to the team', team_remove: 'Removed from the team', hindrance_add: 'Hindrance reported',
  hindrance_update: 'Hindrance updated', calendar_add: 'Calendar: day off added', calendar_remove: 'Calendar: day off removed',
  photo_add: 'Site photo added', photo_remove: 'Site photo removed', set_weight: 'Activity weight set' };

/** One line about the AI: on this computer (Ollama) or on the AI reader laptop (hosted setup). */
function aiSentence(ai) {
  if (ai?.mode === 'remote') {
    return ai.available ? `AI reader online (${ai.worker?.name || 'laptop'}): uploads are read as they arrive`
      : `AI reader offline${ai.queued ? `: ${ai.queued} upload(s) wait` : ''}. Uploads are kept and read when the laptop is on.`;
  }
  return ai?.available ? `Local AI ready: ${ai.text_installed ? 'text ✓' : 'text ✗'} · ${ai.vision_installed ? 'vision ✓' : 'vision ✗'}` : 'Local AI offline: start Ollama';
}

function Overview({ data, ai, pending, setTab, aiBusy, user, openPlan }) {
  const progressKey = data.activities.map((a) => `${a.id}${a.actual}${a.weight ?? ''}`).join();
  const [risks, setRisks] = useState([]);
  const [today, setToday] = useState(null);
  useEffect(() => { request('/predictions').then((d) => setRisks(d.predictions.filter((p) => p.risk_level !== 'low').slice(0, 3))).catch(() => {}); }, [data]);
  useEffect(() => { request('/day').then(setToday).catch(() => {}); }, [data]);
  const drafts = data.plans.filter((p) => p.status === 'draft');
  const active = data.plans.find((p) => p.status === 'approved');
  const engineer = user.role === 'engineer';
  const stats = [
    ['Actual progress', data.summary.actual, 1, '%', 'Confirmed, weighted by planned work'],
    ['Planned progress', data.summary.planned, 1, '%', active ? 'From the approved day plan, weighted' : 'From the schedule dates, weighted'],
    ['Behind schedule', data.summary.behind, 0, '', 'Activities below planned progress'],
    engineer ? ['My tasks today', today?.tasks.length || 0, 0, '', 'From the approved day plan'] : ['Awaiting review', pending.length, 0, '', 'Values requiring a decision'],
  ];
  const next = engineer
    ? { title: <>Today's plan is<br/>ready for you.</>, text: today?.tasks.length ? `${today.tasks.length} task(s) are planned for you today. Report what was done when the day ends.` : 'Nothing is planned for you today. Check My day for your next tasks.', button: 'Open my day', go: () => setTab('My day') }
    : drafts.length && can(user, 'manager')
      ? { title: <>A plan is waiting<br/>for your approval.</>, text: `${drafts[0].title}: check the risk analysis and daily targets, assign engineers, then approve it.`, button: 'Review the draft plan', go: () => openPlan(drafts[0].id) }
      : { title: <>Keep your progress<br/>grounded in evidence.</>, text: pending.length ? `${pending.length} value(s) are ready for review. Confirm the activity and progress before updating your project.` : 'All reports have been reviewed.',
        button: pending.length ? 'Review reports' : can(user, 'manager') ? 'Upload a DPR' : 'Open day plans', go: () => setTab(pending.length && can(user, 'manager') ? 'Report review' : can(user, 'manager') ? 'Project DPR' : 'Day plans') };
  return <>
    <motion.section className="stats" variants={staggerParent} initial="hidden" animate="show">
      {stats.map(([label, value, decimals, suffix, caption], i) => <TiltCard key={label} variants={staggerChild}>
        <div>{label}<ArrowUpRight size={17}/></div>
        <strong className={i === 2 ? 'amber' : ''}><AnimatedNumber value={value} decimals={decimals} suffix={suffix}/></strong><small>{caption}</small>
      </TiltCard>)}
    </motion.section>
    <SCurvePanel user={user} refreshKey={progressKey} projectCode={data.project.code}/>
    {!engineer && <ReportingBoard user={user} openReview={can(user, 'manager') ? () => setTab('Report review') : null}/>}
    <FadeIn as="section" className="panel model-panel" delay={0.15}>
      <div className="section-title"><div><span className="eyebrow">DIGITAL TWIN · LIVE PROGRESS</span><h2>3D site model</h2></div>
        {can(user, 'manager') && <button onClick={() => setTab('Site plans')}><Box size={14}/> Update from a site plan</button>}</div>
      <Suspense fallback={<div className="scene-loading"><Box className="spin-slow" size={22}/> Loading 3D…</div>}>
        <SiteModelPanel paused={aiBusy} refreshKey={data.activities.map((a) => `${a.id}${a.actual}`).join()}/>
      </Suspense>
    </FadeIn>
    <div className="overview-grid">
      <FadeIn as="section" className="panel" delay={0.25}>
        <div className="section-title"><h2>Progress by activity</h2><span className="legend"><i/>Actual <i className="planned"/>Planned</span></div>
        {data.activities.map((a, i) => <div className="chart-row" key={a.id}><div>{a.name}<span>{a.actual}% <small>/ {a.planned}%</small></span></div>
          <div className="track"><GrowBar className="baseline" value={a.planned} delay={0.3 + i * 0.04}/><GrowBar className="actual" value={a.actual} delay={0.45 + i * 0.04}/></div></div>)}
        <p className="footnote">{data.summary.method}</p>
      </FadeIn>
      <FadeIn as="section" className="panel attention" delay={0.35}>
        <span className="eyebrow">NEXT ACTION</span>
        <h2>{next.title}</h2>
        <p>{next.text}</p>
        <motion.button className="primary" whileHover={{ scale: 1.03 }} whileTap={{ scale: 0.97 }} onClick={next.go}>{next.button} <ChevronRight size={16}/></motion.button>
        {active && <div className="attention-note"><CalendarDays size={21}/><p>Approved plan: {active.title}<small>Finishes {fmtDate(active.finish_date)}{active.summary?.finish_change_days ? ` (${active.summary.finish_change_days > 0 ? '+' : ''}${active.summary.finish_change_days} days vs the previous plan)` : ''}</small></p></div>}
        {risks.length > 0 && <div className="attention-note"><TrendingUp size={21}/><p>Highest delay risk: {risks.map((r) => `${r.activity_id} (${Math.round(r.delay_probability * 100)}%)`).join(', ')}<small><button className="linklike" onClick={() => setTab(engineer ? 'My day' : 'Delay risk')}>{engineer ? 'Open my day →' : 'Open delay risk →'}</button></small></p></div>}
        <div className="attention-note"><Bot size={21}/><p>{aiSentence(ai)}<small>Every decision is recorded in the audit trail.</small></p></div>
      </FadeIn>
    </div>
  </>;
}

function WeightCell({ activity, user, onChanged }) {
  const [error, setError] = useState('');
  if (!can(user, 'manager')) return <td>{activity.weight ?? <span className="muted">auto</span>}</td>;
  return <td><input className="weight-input" type="number" min="0" step="any" defaultValue={activity.weight ?? ''} placeholder="auto"
    title={error || 'Share of the project, e.g. the BOQ amount. Empty for every activity = weighted by planned working days.'}
    aria-label={`Weight of ${activity.id}`}
    onBlur={(e) => {
      const value = e.target.value === '' ? null : Number(e.target.value);
      if (value === (activity.weight ?? null)) return;
      request(`/activities/${activity.id}/weight`, post({ weight: value })).then(() => { setError(''); onChanged?.(); }).catch((err) => setError(err.message));
    }}/>{error && <small className="error">{error}</small>}</td>;
}

function ActivitiesTable({ data, user, onChanged }) {
  return <FadeIn as="section" className="panel" delay={0.1}><div className="section-title"><h2>Activity register</h2><span className="muted">{data.activities.length} activities</span></div>
    <div className="table-scroll"><table><thead><tr><th>Activity</th><th>Predecessors</th><th>Planned window</th><th>Quantity done</th><th>Planned</th><th>Actual</th><th>Variance</th><th>Weight</th><th>Status</th></tr></thead>
      <motion.tbody variants={staggerParent} initial="hidden" animate="show">{data.activities.map((a) => <motion.tr key={a.id} variants={staggerChild}><td><small className="activity-id">{a.id}</small>{a.name}</td>
        <td>{a.predecessors.join(', ') || '—'}</td><td>{a.planned_start ? `${fmtDate(a.planned_start)} → ${fmtDate(a.planned_finish)}` : '—'}</td>
        <td>{a.total_quantity ? `${Number(a.actual_quantity).toLocaleString()} / ${Number(a.total_quantity).toLocaleString()} ${a.unit}` : '—'}</td>
        <td>{a.planned}%</td><td>{a.actual}%</td><td>{a.variance > 0 ? '+' : ''}{a.variance} pp</td>
        <WeightCell activity={a} user={user} onChanged={onChanged}/>
        <td><span className={`pill ${a.variance < 0 ? 'warning' : ''}`}>{a.variance < 0 ? 'Behind' : a.actual === 100 ? 'Complete' : a.variance > 0 ? 'Ahead' : 'On plan'}</span></td></motion.tr>)}</motion.tbody></table></div>
  </FadeIn>;
}

function ActivitiesPage({ data, aiBusy, user, onChanged }) {
  const [risks, setRisks] = useState({});
  useEffect(() => { request('/predictions').then((d) => setRisks(Object.fromEntries(d.predictions.map((p) => [p.activity_id, p.risk_level])))).catch(() => {}); }, [data]);
  return <>
    <FadeIn as="section" className="panel">
      <div className="panel-3d-head"><div><span className="eyebrow">PROGRESS SKYLINE · 3D</span><h2>Every activity as a tower</h2></div>
        <span className="legend"><i style={{ background: '#4f8cff' }}/>Complete <i style={{ background: '#34d399' }}/>On / ahead <i style={{ background: '#ffb547' }}/>Behind <i style={{ background: '#ff5d5d' }}/>High risk</span></div>
      <Suspense fallback={<div className="scene-loading">Loading 3D…</div>}><Skyline3D activities={data.activities} risks={risks} paused={aiBusy}/></Suspense>
      <p className="footnote">Solid tower = actual progress, glass outline = planned progress. Hover a tower for details; drag to orbit.</p>
    </FadeIn>
    <ActivitiesTable data={data} user={user} onChanged={onChanged}/>
    <p className="footnote">Weights decide how much each activity counts in the project's progress and S-curve. Leave every weight
      empty to weight by planned working days; enter BOQ amounts to weight by value.</p>
  </>;
}

function Audit({ data }) {
  return <FadeIn as="section" className="panel"><h2>Review history</h2>
    {data.audit.length ? <motion.div className="timeline" variants={staggerParent} initial="hidden" animate="show">{data.audit.map((a) => <motion.div className="audit-row" key={a.id} variants={staggerChild}><ShieldCheck size={18}/><div>
      <strong>{AUDIT_LABEL[a.action] || `Report ${a.report_id} · ${a.action}`}{a.actor ? ` · ${a.actor}` : ''}{a.created_at ? ` · ${fmtDate(a.created_at)}` : ''}</strong><p>{a.details}</p></div></motion.div>)}</motion.div>
      : <p className="muted">Review a report or approve a plan to create the first audit entry.</p>}
  </FadeIn>;
}

const slug = (name) => name.toLowerCase().replace(/\s+/g, '-');
function parseHash() {
  const [path, query] = window.location.hash.replace(/^#\/?/, '').split('?');
  return { name: Object.keys(PAGES).find((name) => slug(name) === path) || null, params: new URLSearchParams(query || '') };
}

export function App() {
  const { reduced, toggle: toggleMotion } = useMotionSetting();
  const { theme, toggleTheme, presentation, setPresentation, focus } = useUi();
  const [freeCamera, setFreeCamera] = useState(false);
  const [worldModel, setWorldModel] = useState(null);
  const [config, setConfig] = useState(null);
  const [user, setUser] = useState(null);
  const [tab, setTabState] = useState(() => parseHash().name);
  const [planFocus, setPlanFocus] = useState(() => Number(parseHash().params.get('plan')) || null);
  const setTab = useCallback((name, query = '') => { setTabState(name); window.location.hash = `/${slug(name)}${query ? `?${query}` : ''}`; }, []);
  const openPlan = useCallback((id) => { setPlanFocus(id); setTab('Day plans', `plan=${id}`); }, [setTab]);
  useEffect(() => {
    const onHash = () => { const { name, params } = parseHash(); setTabState(name); if (params.get('plan')) setPlanFocus(Number(params.get('plan'))); };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  const [data, setData] = useState(null);
  const [projects, setProjects] = useState(null);       // the projects this user can open (null = loading)
  const [projectId, setProjectState] = useState(null);  // the project every screen shows
  const [dprJob, setDprJob] = useState(null);           // a DPR job to keep following after its new project opens
  const openProject = useRef(null);
  const [ai, setAi] = useState(null);
  const [aiBusy, setAiBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);

  const signOut = useCallback(() => {
    setToken(null); setUser(null); setData(null); setProjects(null); setProjectState(null); setProjectId(null);
    openProject.current = null;
  }, []);
  useEffect(() => onUnauthorized(signOut), [signOut]);

  useEffect(() => {
    request('/auth/config').then(async (cfg) => {
      setConfig(cfg);
      if (!cfg.auth_enabled) { setUser({ username: 'local', display_name: 'Local demo user', role: 'admin' }); return; }
      if (getToken()) setUser(await request('/auth/me').catch(() => null));
    }).catch((e) => setError(e.message));
  }, []);

  const loadProjects = useCallback(() => request('/projects').then((list) => { setProjects(list); return list; }), []);
  const switchProject = useCallback((id, { tab: nextTab, job } = {}) => {
    setProjectId(id); setProjectState(id); setData(null); setError(''); setNotice('');
    setDprJob(job || null);
    if (openProject.current != null && openProject.current !== id) setPlanFocus(null);   // plan numbers belong to one project
    openProject.current = id;
    if (nextTab) setTab(nextTab);
  }, [setTab]);

  // After sign-in: open the remembered project, the only project, or (managers) the first one; engineers with
  // several projects and no remembered choice pick one first.
  useEffect(() => {
    if (!user) return;
    const remembered = rememberedProject(user.username);
    loadProjects().then((list) => {
      const ids = list.map((p) => p.id);
      if (ids.includes(remembered)) switchProject(remembered);
      else if (list.length === 1 || (list.length > 1 && user.role !== 'engineer')) switchProject((list.find((p) => p.status === 'active') || list[0]).id);
      else { setProjectId(null); setProjectState(null); }
    }).catch((e) => setError(e.message));
  }, [user, loadProjects, switchProject]);

  const refresh = useCallback(async () => {
    const asked = getProjectId();
    const [project, summary, activities, reports, audit, plans] = await Promise.all(
      ['/project', '/summary', '/activities', '/reports', '/audit', '/workplans'].map((p) => request(p)));
    if (getProjectId() !== asked) return;   // the user switched project while this was loading
    setData({ project, summary, activities, reports, audit, plans });
    loadProjects().catch(() => {});   // keeps the switcher's "to review" counts current
  }, [loadProjects]);
  const refreshAi = useCallback(() => request('/ai/status').then(setAi).catch(() => setAi({ available: false })), []);
  // one local model serves every project, so "AI is working" counts jobs in all projects
  const checkJobs = useCallback(() => request('/jobs/active').then((r) => setAiBusy((r.running ?? r.active) > 0)).catch(() => {}), []);

  useEffect(() => {
    if (!user || projectId == null) return undefined;
    refresh().catch((e) => setError(e.message));
    refreshAi();
    checkJobs();
    const aiTimer = setInterval(refreshAi, 30000);
    const jobTimer = setInterval(checkJobs, 8000);
    return () => { clearInterval(aiTimer); clearInterval(jobTimer); };
  }, [user, projectId, refresh, refreshAi, checkJobs]);

  const worldKey = data?.activities.map((a) => `${a.id}${a.actual}`).join() || '';
  useEffect(() => { if (user && data) request('/site-model').then(setWorldModel).catch(() => {}); }, [user, worldKey, projectId]);

  const openNotification = (n) => {
    const [name, query = ''] = (n.link || 'Overview').split('?');
    const params = new URLSearchParams(query);
    if (n.project_id && n.project_id !== projectId && projects?.some((p) => p.id === n.project_id)) switchProject(n.project_id);
    if (params.get('plan')) openPlan(Number(params.get('plan')));
    else setTab(Object.keys(PAGES).includes(name) ? name : 'Overview', query);
  };

  async function run(fn, success) {
    setBusy(true); setError(''); setNotice('');
    try { await fn(); await refresh(); if (success) setNotice(success); } catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  if (!config && !error) return <div className="login-page"><div className="panel">Connecting to InfraSight…</div></div>;
  if (!user) return config ? <Login config={config} onLogin={setUser}/> : <div className="login-page"><div className="error">{error}</div></div>;
  if (!projects) return <div className="login-page"><div className="panel">{error || 'Loading your projects…'}</div></div>;
  if (projectId == null) {
    return <ProjectPicker projects={projects} user={user} signOut={signOut} onPick={(id) => switchProject(id)}
      onCreated={(p) => loadProjects().then(() => switchProject(p.id, { tab: 'Project DPR' }))}/>;
  }

  const nav = NAV_BY_ROLE[user.role] || NAV_BY_ROLE.viewer;
  const hashDate = parseHash().params.get('date') || '';
  const current = nav.includes(tab) ? tab : HOME[user.role] || 'Overview';
  const pending = data?.reports.filter((r) => r.status === 'pending') || [];
  const drafts = data?.plans.filter((p) => p.status === 'draft').length || 0;
  const live = data?.project.mode === 'live';
  const demoProject = data?.project.code === 'DEMO';
  const projectName = data?.project.name || projects.find((p) => p.id === projectId)?.name || 'Project';
  const projectCode = data?.project.code || projects.find((p) => p.id === projectId)?.code || '';
  const remote = ai?.mode === 'remote';
  const aiLabel = !ai ? 'checking AI…' : ai.available ? `${remote ? `AI reader ${ai.worker?.name || ''} online` : 'AI ready'} · ${ai.text_model}${ai.vision_installed ? ` + ${ai.vision_model}` : ''}`
    : remote ? `AI reader offline${ai.queued ? ` · ${ai.queued} upload(s) waiting` : ''}` : 'AI offline (start Ollama)';
  const badge = (name) => (name === 'Report review' && pending.length ? pending.length : name === 'Day plans' && drafts && can(user, 'manager') ? drafts : 0);
  return <>
    <Suspense fallback={null}>
      <BackgroundWorld model={worldModel} tab={current} theme={theme} reduced={reduced} paused={aiBusy} focusIds={focus || []}
        presentation={presentation} freeCamera={freeCamera}/>
    </Suspense>
    <div className="world-veil"/>
    <AnimatePresence>{presentation && <motion.div className="presentation-bar" initial={{ y: 40, opacity: 0 }} animate={{ y: 0, opacity: 1 }} exit={{ y: 40, opacity: 0 }}>
      <Presentation size={15}/> Presentation mode
      <div className="segmented"><button className={!freeCamera ? 'active' : ''} onClick={() => setFreeCamera(false)}>Auto tour</button>
        <button className={freeCamera ? 'active' : ''} onClick={() => setFreeCamera(true)}><Move3d size={12}/> Free camera</button></div>
      <button onClick={() => setPresentation(false)}><X size={14}/> Exit (Esc)</button>
    </motion.div>}</AnimatePresence>
    <motion.div className="shell" animate={{ opacity: presentation ? 0 : 1, scale: presentation ? 0.98 : 1 }} style={{ pointerEvents: presentation ? 'none' : 'auto' }} transition={{ duration: 0.4 }}>
    <motion.aside initial={{ x: -30, opacity: 0 }} animate={{ x: 0, opacity: 1 }} transition={{ duration: 0.5 }}>
      <a className="brand" href="/" aria-label="InfraSight home"><motion.span className="brand-icon" whileHover={{ rotate: -8, scale: 1.08 }}><Building2 size={23}/></motion.span>InfraSight<span className="ai">AI</span></a>
      <div className="workspace-label">PROJECT</div>
      <ProjectSwitcher projects={projects} current={projectId} user={user} onSwitch={(id) => switchProject(id)}
        onAll={nav.includes('Projects') ? () => setTab('Projects') : null}
        onNew={can(user, 'manager') ? () => setTab('Projects', 'new=1') : null}/>
      <div className="role-label">{{ engineer: 'SITE ENGINEER', manager: 'PROJECT MANAGER', admin: 'ADMIN', viewer: 'VIEWER' }[user.role] || user.role}</div>
      <nav>{nav.map((name) => { const Icon = PAGES[name]; return <button key={name} className={current === name ? 'active' : ''} onClick={() => setTab(name)}>
        {current === name && <motion.span className="nav-indicator" layoutId="nav-indicator" transition={{ type: 'spring', stiffness: 420, damping: 34 }}/>}
        <Icon size={18}/>{name}{badge(name) > 0 && <motion.b key={badge(name)} initial={{ scale: 0.4 }} animate={{ scale: 1 }}>{badge(name)}</motion.b>}
      </button>; })}</nav>
      <div className="sidebar-bottom"><span className={`dot ${aiBusy ? 'busy' : ''}`}/> {aiBusy ? 'AI is working…' : ai?.mode === 'remote' ? (ai.available ? 'AI reader online' : 'AI reader offline') : ai?.available ? 'Local AI online' : 'Local AI offline'} <small>v0.8 · {projects.length} project{projects.length === 1 ? '' : 's'}</small></div>
    </motion.aside>
    <main>
      <header><div>{current === 'Projects' || current === 'Users' ? <>Portal <ChevronRight size={14}/> {current}</>
        : <>{projectCode && <span className="crumb-code">{projectCode}</span>} {projectName} <ChevronRight size={14}/> {current}</>}</div>
        <div className="user-chip">
          <NotificationBell onOpen={openNotification}/>
          <button className="motion-toggle hide-small" onClick={() => setPresentation(true)} title="Hide the panels and tour the 3D world (Esc to exit)"><Presentation size={14}/> Present</button>
          <button className="motion-toggle" onClick={toggleTheme} title="Switch between dark and light theme">{theme === 'dark' ? <Moon size={14}/> : <Sun size={14}/>} {theme === 'dark' ? 'Dark' : 'Light'}</button>
          <button className={`motion-toggle hide-small ${reduced ? "" : "on"}`} onClick={toggleMotion} title="Turn animations and 3D motion on or off" aria-pressed={!reduced}>
            <Sparkles size={14}/> Motion {reduced ? 'off' : 'on'}</button>
          <span className="avatar">{user.display_name.split(' ').map((w) => w[0]).join('').slice(0, 2).toUpperCase()}</span>
          <span>{user.display_name}<small>{user.role}</small></span>
          {config?.auth_enabled && <button onClick={signOut} title="Sign out" aria-label="Sign out"><LogOut size={15}/></button>}
        </div>
      </header>
      <div className="content">
        <AnimatePresence mode="wait">
          <motion.div key={current} className="page-heading" initial={{ opacity: 0, x: -12 }} animate={{ opacity: 1, x: 0 }} exit={{ opacity: 0 }} transition={{ duration: 0.3 }}>
            <div><div className="eyebrow">{current === 'Projects' || current === 'Users' ? 'PORTAL' : `${projectCode} · PROJECT INTELLIGENCE`}</div>
              <h1>{current === 'Overview' ? 'Project overview' : current === 'Team' ? 'Team and calendar' : current}</h1><p>{TAGLINES[current]}</p></div>
            {user.role === 'engineer' && current !== 'My day' && <motion.button className="upload" whileHover={{ scale: 1.03 }} whileTap={{ scale: 0.97 }} onClick={() => setTab('My day')}><Send size={16}/> Submit day report</motion.button>}
            {can(user, 'manager') && current !== 'Project DPR' && <motion.button className="upload" whileHover={{ scale: 1.03 }} whileTap={{ scale: 0.97 }} onClick={() => setTab('Project DPR')}><FileUp size={16}/> Upload DPR</motion.button>}
          </motion.div>
        </AnimatePresence>
        <div className="demo"><span className="dot"/>{live
          ? <><strong>{projectCode} · live</strong><span>Day-wise plan approved · progress as of {fmtDate(data?.project.as_of)} · {aiLabel}</span></>
          : demoProject ? <><strong>Demo project</strong><span>Synthetic data · as of {fmtDate(data?.project.as_of)} · {aiLabel} · delay model trained on synthetic history</span></>
            : <><strong>{projectCode} · setting up</strong><span>No approved day-wise plan yet{can(user, 'manager') ? ' · upload the DPR to build one' : ''} · {aiLabel}</span></>}</div>
        <OutboxBanner onSent={(n) => { setNotice(`${n} item(s) waiting on this device were sent.`); refresh().catch(() => {}); }}/>
        <AnimatePresence>{error && <motion.div role="alert" className="error" initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}>{error} {!data && <button onClick={() => run(async () => {})}>Retry connection</button>}</motion.div>}</AnimatePresence>
        <AnimatePresence>{notice && <motion.div role="status" className="notice" initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}>{notice}</motion.div>}</AnimatePresence>
        {!data ? <div className="panel">{error ? 'Start the backend, then retry.' : 'Loading your project…'}</div> :
          <AnimatePresence mode="wait"><PageTransition id={current} key={`${current}-${projectId}-${current === 'My day' ? hashDate : ''}`}>
            {current === 'Projects' && <ProjectsPage user={user} projects={projects} current={projectId} reload={loadProjects}
              onSwitch={(id) => switchProject(id, { tab: 'Overview' })}
              onCreated={(p) => loadProjects().then(() => switchProject(p.id, { tab: 'Project DPR' }))}/>}
            {current === 'Team' && <TeamPage user={user} project={data.project} onChanged={() => { refresh(); }}/>}
            {current === 'Overview' && <><Overview data={data} ai={ai} pending={pending} setTab={setTab} aiBusy={aiBusy} user={user} openPlan={openPlan}/>
              <ActivitiesTable data={data} user={user} onChanged={refresh}/></>}
            {current === 'My day' && <MyDayPage user={user} onChanged={() => { refresh(); checkJobs(); }} switchProject={(id) => switchProject(id)}
              initialDate={hashDate || null} activities={data.activities}/>}
            {current === 'Hindrances' && <HindrancesPage user={user} data={data} onChanged={refresh}/>}
            {current === 'Photos' && <PhotosPage user={user} data={data}/>}
            {current === 'My reports' && <MyReportsPage/>}
            {current === 'Project DPR' && <ProjectDprPage ai={ai} project={data.project} initialJob={dprJob} onChanged={() => { refresh(); refreshAi(); checkJobs(); }}
              openPlan={openPlan} openReview={() => setTab('Report review')}
              onProjectCreated={(p, jobId) => loadProjects().then(() => switchProject(p.id, { tab: 'Project DPR', job: jobId }))}/>}
            {current === 'Day plans' && <DayPlansPage user={user} initialPlan={planFocus} onChanged={refresh}/>}
            {current === 'Report review' && <ReviewPage data={data} user={user} busy={busy} run={run} openPlan={openPlan}/>}
            {current === 'Site plans' && <SitePlansPage user={user} data={data} onChanged={() => { refresh(); checkJobs(); }}/>}
            {current === 'Activities' && <ActivitiesPage data={data} aiBusy={aiBusy} user={user} onChanged={refresh}/>}
            {current === 'Dependencies' && <DependenciesPage paused={aiBusy} key={data.activities.map((a) => `${a.id}${a.actual}`).join()}/>}
            {current === 'Delay risk' && <RiskPage user={user} paused={aiBusy} key={data.activities.map((a) => a.actual).join()}/>}
            {current === 'Schedule' && <SchedulePage user={user} onChanged={refresh} paused={aiBusy}/>}
            {current === 'Audit trail' && <Audit data={data}/>}
            {current === 'Users' && <UsersPage user={user} projects={projects}/>}
          </PageTransition></AnimatePresence>}
        <footer>InfraSight AI <span>DPR → day-wise plan · local LLM reading · plan verification · CPM · delay prediction · 3D digital twin</span></footer>
      </div>
    </main>
  </motion.div>
  </>;
}
