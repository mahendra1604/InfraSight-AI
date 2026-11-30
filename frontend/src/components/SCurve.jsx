import React, { useEffect, useMemo, useRef, useState } from 'react';
import { FileDown, LineChart, Table2 } from 'lucide-react';
import { can, download, fmtDate, request } from '../api';
import { todayIso } from './ProjectDpr';

const W = 720;
const H = 260;
const PAD = { left: 42, right: 86, top: 14, bottom: 30 };
const day = (iso) => new Date(`${iso}T00:00:00`).getTime();
const short = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });

/** Planned vs actual cumulative progress over time (weighted), with today, SPI and a straight-line forecast. */
export function SCurvePanel({ user, refreshKey, projectCode }) {
  const [curve, setCurve] = useState(null);
  const [error, setError] = useState('');
  const [hover, setHover] = useState(null);
  const [table, setTable] = useState(false);
  const [weekEnd, setWeekEnd] = useState(todayIso());
  const [busy, setBusy] = useState(false);
  const svg = useRef(null);
  useEffect(() => { request('/progress/s-curve').then(setCurve).catch((e) => setError(e.message)); }, [refreshKey]);

  const geometry = useMemo(() => {
    const points = curve?.points || [];
    if (points.length < 2) return null;
    const t0 = day(points[0].date);
    const span = Math.max(day(points[points.length - 1].date) - t0, 1);
    const x = (iso) => PAD.left + ((day(iso) - t0) / span) * (W - PAD.left - PAD.right);
    const y = (v) => PAD.top + ((100 - v) / 100) * (H - PAD.top - PAD.bottom);
    const path = (key) => points.filter((p) => p[key] != null).map((p, i) => `${i ? 'L' : 'M'}${x(p.date).toFixed(1)},${y(p[key]).toFixed(1)}`).join('');
    const actual = points.filter((p) => p.actual != null);
    const step = Math.max(1, Math.round(points.length / 6));
    return { points, x, y, planned: path('planned'), actual: path('actual'), lastActual: actual[actual.length - 1],
      lastPlanned: points[points.length - 1], ticks: points.filter((_, i) => i % step === 0) };
  }, [curve]);

  function move(e) {
    if (!geometry) return;
    const box = svg.current.getBoundingClientRect();
    const px = ((e.clientX - box.left) / box.width) * W;
    let best = geometry.points[0];
    geometry.points.forEach((p) => { if (Math.abs(geometry.x(p.date) - px) < Math.abs(geometry.x(best.date) - px)) best = p; });
    setHover(best);
  }

  async function weekly() {
    setBusy(true); setError('');
    try { await download(`/reports/weekly.pdf?week_end=${weekEnd}`, `${(projectCode || 'project').toLowerCase()}-weekly-report-${weekEnd}.pdf`); }
    catch (e) { setError(e.message); } finally { setBusy(false); }
  }

  const stat = (label, value, caption) => <div><small>{label}</small><strong>{value}</strong>{caption && <span className="muted">{caption}</span>}</div>;
  return <section className="panel s-curve">
    <div className="section-title">
      <div><span className="eyebrow"><LineChart size={11}/> PROGRESS S-CURVE</span><h2>Planned vs actual, weighted</h2></div>
      <div className="row-actions">
        <button onClick={() => setTable(!table)} aria-pressed={table}><Table2 size={14}/> {table ? 'Chart' : 'Table'}</button>
        {can(user, 'viewer') && user.role !== 'engineer' && <span className="weekly-pdf">
          <input type="date" value={weekEnd} max={todayIso()} onChange={(e) => e.target.value && setWeekEnd(e.target.value)} aria-label="Week ending"/>
          <button className="primary" disabled={busy} onClick={weekly} title="Client report for the 7 days ending on this date">
            <FileDown size={14}/> {busy ? 'Printing…' : 'Weekly report (PDF)'}</button></span>}
      </div>
    </div>
    {error && <p className="error" role="alert">{error}</p>}
    {curve && <div className="curve-stats">
      {stat('Actual today', `${curve.actual_today ?? 0}%`, curve.actual_week_ago != null ? `${(curve.actual_today - curve.actual_week_ago >= 0 ? '+' : '')}${(curve.actual_today - curve.actual_week_ago).toFixed(1)} pp in 7 days` : null)}
      {stat('Planned today', `${curve.planned_today ?? 0}%`, curve.variance != null ? `${curve.variance >= 0 ? '+' : ''}${curve.variance} pp vs plan` : null)}
      {stat('SPI', curve.spi ?? '—', 'actual ÷ planned')}
      {stat('Forecast finish', curve.forecast_finish ? fmtDate(curve.forecast_finish) : '—', curve.finish ? `plan ${fmtDate(curve.finish)}` : null)}
    </div>}
    {!curve ? <p className="muted">Loading…</p> : !geometry ? <p className="muted">{curve.message || 'Not enough dated activities for a curve yet.'}</p>
      : table ? <div className="table-scroll"><table><thead><tr><th>Date</th><th>Planned</th><th>Actual</th></tr></thead>
        <tbody>{geometry.points.map((p) => <tr key={p.date}><td>{fmtDate(p.date)}</td><td>{p.planned}%</td><td>{p.actual != null ? `${p.actual}%` : '—'}</td></tr>)}</tbody></table></div>
      : <>
        <div className="legend-row" aria-hidden="true"><span><i className="swatch actual"/>Actual (confirmed)</span><span><i className="swatch planned"/>Planned</span></div>
        <div className="curve-wrap" onMouseLeave={() => setHover(null)}>
          <svg ref={svg} viewBox={`0 0 ${W} ${H}`} role="img" onMouseMove={move}
            aria-label={`S-curve: actual ${curve.actual_today}% against planned ${curve.planned_today}% on ${fmtDate(curve.today)}`}>
            {[0, 25, 50, 75, 100].map((v) => <g key={v}><line className="grid" x1={PAD.left} x2={W - PAD.right} y1={geometry.y(v)} y2={geometry.y(v)}/>
              <text className="axis" x={PAD.left - 8} y={geometry.y(v) + 4} textAnchor="end">{v}%</text></g>)}
            {geometry.ticks.map((p) => <text key={p.date} className="axis" x={geometry.x(p.date)} y={H - 10} textAnchor="middle">{short(p.date)}</text>)}
            {curve.today >= geometry.points[0].date && curve.today <= geometry.lastPlanned.date && <g>
              <line className="today" x1={geometry.x(curve.today)} x2={geometry.x(curve.today)} y1={PAD.top} y2={H - PAD.bottom}/>
              <text className="axis" x={geometry.x(curve.today) + 4} y={PAD.top + 10}>Today</text></g>}
            <path className="line planned" d={geometry.planned}/>
            <path className="line actual" d={geometry.actual}/>
            {geometry.lastActual && <><circle className="dot actual" cx={geometry.x(geometry.lastActual.date)} cy={geometry.y(geometry.lastActual.actual)} r="4.5"/>
              <text className="end-label" x={geometry.x(geometry.lastActual.date) + 8} y={geometry.y(geometry.lastActual.actual) + 4}>Actual {geometry.lastActual.actual}%</text></>}
            <text className="end-label" x={geometry.x(geometry.lastPlanned.date) + 6} y={geometry.y(geometry.lastPlanned.planned) + 4}>Planned</text>
            {hover && <g className="crosshair"><line x1={geometry.x(hover.date)} x2={geometry.x(hover.date)} y1={PAD.top} y2={H - PAD.bottom}/>
              <circle className="dot planned" cx={geometry.x(hover.date)} cy={geometry.y(hover.planned)} r="4"/>
              {hover.actual != null && <circle className="dot actual" cx={geometry.x(hover.date)} cy={geometry.y(hover.actual)} r="4"/>}</g>}
          </svg>
          {hover && <div className="curve-tip" style={{ left: `${(geometry.x(hover.date) / W) * 100}%` }}>
            <strong>{fmtDate(hover.date)}</strong>
            <span><i className="swatch actual"/>Actual {hover.actual != null ? `${hover.actual}%` : '—'}</span>
            <span><i className="swatch planned"/>Planned {hover.planned}%</span>
            {hover.actual != null && <span className="muted">{hover.actual - hover.planned >= 0 ? '+' : ''}{(hover.actual - hover.planned).toFixed(1)} pp</span>}
          </div>}
        </div>
      </>}
    {curve?.method && <p className="footnote">{curve.method}</p>}
  </section>;
}
