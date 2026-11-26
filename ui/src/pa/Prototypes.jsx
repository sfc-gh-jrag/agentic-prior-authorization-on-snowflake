// Five alternative renderings of the orchestration playback, driven by the same placed events and node states
// (ncls/ecls: act | vis | path | off). Pure React 18 + modern CSS (backdrop-filter, conic gradients, @property,
// color-mix, container queries); no extra dependencies.
import React, { useMemo } from "react";
import { clock, plain } from "./lib.jsx";
import { EDGES, NODES, ep } from "./Playback.jsx";
import Constellation, { CONSTELLATIONS } from "./Constellations.jsx";
import "./constellations.css";
import "./protos.css";

export const STYLES = [["classic", "Classic"], ...CONSTELLATIONS, ["aurora", "Aurora glass"], ["bento", "Bento"], ["metro", "Metro map"],
  ["tracks", "Timeline tracks"]];
const W = 1125, H = 480;
const pct = (n) => ({ left: `${(n.x / W) * 100}%`, top: `${(n.y / H) * 100}%`, width: `${(n.w / W) * 100}%`, height: `${(n.h / H) * 100}%` });
const LANES = [["auto", "Automated", "var(--teal)"], ["sup", "Supervised", "var(--acc)"], ["int", "Interactive", "var(--pur)"]];

// 1 + 4: one canvas, two skins. SVG carries the edges; nodes are HTML so CSS glass / glow / 3D work.
function Canvas({ skin, ncls, ecls, T, onPick, e }) {
  return (
    <div className={`pc pc-${skin}`}>
      <div className="pc-bg" aria-hidden="true"><i /><i /><i /></div>
      <div className="pc-stage">
        <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" aria-hidden="true">
          <defs>
            <linearGradient id={`pg-${skin}`} x1="0" x2="1"><stop offset="0" stopColor="#29b5e8" /><stop offset=".5" stopColor="#7d5cff" /><stop offset="1" stopColor="#ff5ca8" /></linearGradient>
            <filter id={`pf-${skin}`}><feGaussianBlur stdDeviation="3.5" result="b" /><feMerge><feMergeNode in="b" /><feMergeNode in="SourceGraphic" /></feMerge></filter>
          </defs>
          {Object.entries(EDGES).map(([id, x]) => {
            const c = ecls(id);
            return <g key={id} className={`pe ${c || "off"} ${x[7] ? "esc" : ""}`}>
              <path d={ep(x)} className="pe-base" />
              {(c === "vis" || c === "act") && <path d={ep(x)} className="pe-flow" stroke={`url(#pg-${skin})`} filter={`url(#pf-${skin})`} />}
            </g>;
          })}
        </svg>
        {Object.entries(NODES).map(([id, n]) => (
          <button key={id} type="button" style={pct(n)} onClick={() => onPick(id)}
            className={`pn ${n.mode ? "mode" : n.chip ? "chip" : "box"} ${n.stop ? "stop" : ""} ${ncls(id)}`}
            title={n.t}>
            <span className="pn-t">{T(n)}</span>
            {n.mode && <span className="pn-tag">{T(n, "tag")}</span>}
            {!n.mode && !n.chip && <span className="pn-s">{T(n, "s")}</span>}
            {id === e.nd && <span className="pn-ring" aria-hidden="true" />}
          </button>))}
      </div>
    </div>
  );
}

// 2. Bento: the journey as big modular cards; lanes as three tiles with live sub-step meters.
function Bento({ ncls, T, onPick, e, placed, cur, biz }) {
  const big = [["req", "chk", "rtr"], ["rel", "pas", "pay"]];
  const Tile = ({ id, cls = "" }) => { const n = NODES[id]; return (
    <button type="button" className={`bt ${cls} ${ncls(id)}`} onClick={() => onPick(id)}>
      <small>{n.mode ? T(n, "tag") : T(n, "s")}</small><b>{T(n)}</b>
      {n.mode && <div className="bt-steps">{Object.entries(NODES).filter(([, c]) => c.p === id).map(([cid, c]) => (
        <span key={cid} className={ncls(cid)}><i />{T(c)}</span>))}</div>}
    </button>); };
  const done = placed.slice(0, cur + 1);
  return (
    <div className="pb-bento">
      <div className="bt hero act-hero">
        <small>Now</small><b>{plain(e.summary, biz)}</b>
        <div className="bt-meter"><i style={{ width: `${((cur + 1) / placed.length) * 100}%` }} /></div>
        <span className="mute xs">{cur + 1} of {placed.length} steps · {clock(e.ts)}</span>
      </div>
      {big[0].map((id) => <Tile key={id} id={id} />)}
      {big[1].map((id) => <Tile key={id} id={id} />)}
      {LANES.map(([id]) => <Tile key={id} id={id} cls="lane" />)}
      <div className="bt stat"><small>Agent steps</small><b>{done.filter((x) => /agent|coco/i.test(x.actor || "") || x.agent_fqn).length}</b></div>
      <div className="bt stat"><small>Human touches</small><b>{done.filter((x) => x.kind === "review").length}</b></div>
    </div>
  );
}

// 3. Metro map: each lane is a transit line; stations light up as the case "train" passes.
const LINES = [
  { id: "auto", y: 70, c: "#14b8a6", st: ["a_cov", "a_ev", "a_sql", "a_cr"] },
  { id: "sup", y: 200, c: "#3b82f6", st: ["s_cov", "s_ev", "s_cr", "s_rev", "s_cos"] },
  { id: "int", y: 330, c: "#a855f7", st: ["i_ses", "i_tool", "i_sign"] },
];
function Metro({ ncls, T, onPick, e }) {
  const sx = (i, n) => 330 + (i * 420) / Math.max(1, n - 1);
  const pos = useMemo(() => {
    const p = { req: [50, 200], chk: [150, 200], rtr: [235, 135], fix: [150, 420], rel: [870, 200], pas: [970, 200], pay: [1070, 200] };
    LINES.forEach((l) => { p[l.id] = [290, l.y]; l.st.forEach((s, i) => { p[s] = [sx(i, l.st.length), l.y]; }); });
    return p;
  }, []);
  const at = pos[e.nd] || pos[NODES[e.nd]?.p] || pos.chk;
  const trunk = [["req", "chk"], ["rel", "pas"], ["pas", "pay"], ["chk", "fix"], ["chk", "rtr"]];
  return (
    <div className="pb-metro"><svg viewBox="0 0 1125 460" role="img" aria-label="Metro map">
      {LINES.map((l) => {
        const xs = l.st.map((_, i) => sx(i, l.st.length)), on = ncls(l.id);
        const d = `M150,200 C220,200 230,${l.y} 290,${l.y} L${xs[xs.length - 1]},${l.y} C820,${l.y} 810,200 870,200`;
        return <g key={l.id} className={`ml ${on}`}><path d={d} stroke={l.c} /><text x="300" y={l.y - 16} fill={l.c}>{T(NODES[l.id])}</text></g>;
      })}
      {trunk.map(([a, b]) => <line key={a + b} className={`mt ${ncls(b)}`} x1={pos[a][0]} y1={pos[a][1]} x2={pos[b][0]} y2={pos[b][1]} />)}
      {Object.entries(pos).filter(([id]) => !LINES.some((l) => l.id === id)).map(([id, [x, y]]) => {
        const n = NODES[id], line = LINES.find((l) => l.st.includes(id));
        return <g key={id} className={`ms ${ncls(id)} ${line ? "" : "hub"}`} onClick={() => onPick(id)}>
          <circle cx={x} cy={y} r={line ? 9 : 13} style={{ stroke: line?.c }} />
          <text x={x} y={y + (line ? 28 : ["chk", "rtr", "pas"].includes(id) ? -24 : 34)} textAnchor="middle">{T(n)}</text></g>;
      })}
      <g className="train" style={{ transform: `translate(${at[0]}px, ${at[1]}px)` }}><circle r="18" /><circle r="7" /></g>
    </svg></div>
  );
}

// 5. Timeline tracks: one track per stage, events placed by real timestamp, a cursor at the current event.
const TRACKS = [["request", "EHR request"], ["decide", "Decide"], ["route", "Route"], ["auto", "Automated"], ["sup", "Supervised"],
  ["int", "Interactive"], ["release", "Release gate"], ["submit", "PAS submit"], ["payer", "Payer"]];
function Tracks({ placed, cur, onStep, biz }) {
  const t0 = new Date(placed[0].ts).getTime(), t1 = Math.max(t0 + 1000, new Date(placed[placed.length - 1].ts).getTime());
  const x = (ts) => ((new Date(ts).getTime() - t0) / (t1 - t0)) * 100;
  const used = TRACKS.filter(([k]) => placed.some((p) => p.stage === k));
  return (
    <div className="pb-tracks">
      <div className="tk-cursor" style={{ left: `calc(130px + (100% - 150px) * ${x(placed[cur].ts) / 100})` }} />
      {used.map(([k, n]) => (
        <div key={k} className={`tk ${placed[cur].stage === k ? "on" : ""}`}><span className="tk-n">{n}</span>
          <div className="tk-r">{placed.map((p, i) => p.stage !== k ? null : (
            <button key={p.event_id} type="button" title={plain(p.summary, biz)} onClick={() => onStep(i)}
              className={`tk-e ${p.kind} ${i === cur ? "act" : i < cur ? "vis" : "fut"}`} style={{ left: `${x(p.ts)}%` }} />))}</div></div>))}
      <div className="tk-axis"><span>{clock(placed[0].ts)}</span><span>{clock(placed[placed.length - 1].ts)}</span></div>
    </div>
  );
}

export default function Proto({ kind, placed, cur, e, ncls, ecls, T, biz, lane, onPick, onStep }) {
  if (kind === "cosmos") kind = "c-map";   // retired skin, saved in localStorage
  if (kind.startsWith("c-")) return <Constellation kind={kind} placed={placed} cur={cur} ncls={ncls} ecls={ecls} T={T} biz={biz}
    lane={lane} onPick={onPick} onStep={onStep} />;
  if (kind === "aurora" || kind === "cosmos") return <Canvas skin={kind} ncls={ncls} ecls={ecls} T={T} onPick={onPick} e={e} />;
  if (kind === "bento") return <Bento ncls={ncls} T={T} onPick={onPick} e={e} placed={placed} cur={cur} biz={biz} />;
  if (kind === "metro") return <Metro ncls={ncls} T={T} onPick={onPick} e={e} />;
  return <Tracks placed={placed} cur={cur} onStep={onStep} biz={biz} />;
}
