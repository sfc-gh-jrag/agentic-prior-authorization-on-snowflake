// Constellation variants of the orchestration playback. Only the path the case took is drawn: visited steps glow,
// the route still ahead is a faint dotted trace, and branches it never took are not rendered.
import React, { useMemo } from "react";
import { clock, ms, plain } from "./lib.jsx";
import { EDGES, NODES, ep } from "./Playback.jsx";

export const CONSTELLATIONS = [["c-steps", "★ Main steps"], ["c-people", "★ People & AI"], ["c-spiral", "★ Event spiral"],
  ["c-map", "★ Full path"], ["c-flight", "★ Flight log"]];

const RANK = { off: 0, path: 1, vis: 2, act: 3 };
// human-readable elapsed time: 4.6 s · 3 min · 12 h 54 min
const dur = (t) => t < 60000 ? `${(t / 1000).toFixed(t < 10000 ? 1 : 0)} s` : t < 3600000 ? `${Math.round(t / 60000)} min`
  : `${Math.floor(t / 3600000)} h ${Math.round((t % 3600000) / 60000)} min`;
const best = (a) => a.reduce((m, s) => (RANK[s] > RANK[m] ? s : m), "off");
const LANE_META = { auto: ["Automated", "AI prepared it", "#2dd4bf"], sup: ["Supervised", "AI prepared, staff reviewed", "#60a5fa"],
  int: ["Interactive", "Staff worked with AI", "#c084fc"] };
const SYS = /^(system|controller|release-gate|outbox-relay|triage|payer|ehr|demo-intake)$/i;
const isHuman = (e) => (e.kind === "review" || /cosign|signoff|takeover/.test(e.node || "")) && !SYS.test(e.actor || "system") && !e.agent_fqn;

// Main steps a user cares about. Gates (pre_route, snowflake-decision, PA_GATE, outbox) fold into plain milestones.
function groupOf(nd) {
  const p = NODES[nd]?.p || nd;
  if (["auto", "sup", "int"].includes(p)) return p;
  return { req: "req", chk: "decide", rtr: "decide", fix: "decide", rel: "rel", pas: "pas", pay: "pay" }[nd] || "decide";
}
const GROUP_META = { req: ["Request received", "from the EHR"], decide: ["Triage", "route chosen"], rel: ["Final check", "ready to send"],
  pas: ["Sent to payer", "Da Vinci PAS"], pay: ["Payer decision", "UM review"] };

function useGroups(placed, cur, lane, ncls) {
  return useMemo(() => {
    const order = [], g = {};
    const lastLaneIdx = placed.reduce((m, e, i) => (LANE_META[groupOf(e.nd)] ? i : m), -1);
    let laneNow = null;
    placed.forEach((e, i) => {
      let k = groupOf(e.nd);
      if (LANE_META[k]) laneNow = k;
      // a release check that bounced back into another lane belongs to the lane attempt that ran it
      else if (laneNow && i < lastLaneIdx && ["rel", "pas"].includes(k)) k = laneNow;
      if (!g[k]) { g[k] = { id: k, first: i, last: i, n: 0, human: 0, events: [] }; order.push(k); }
      Object.assign(g[k], { last: i }); g[k].n += 1; g[k].events.push(i); if (isHuman(e)) g[k].human += 1;
    });
    // route still ahead: the lane's release -> submit -> payer, unless stopped before submit
    const stopped = ["fix", "no_pa"].includes(lane);
    const ahead = stopped ? [] : ["rel", "pas", "pay"].filter((k) => !g[k]);
    const list = order.concat(ahead).map((k) => {
      const x = g[k] || { id: k, n: 0, human: 0, events: [], first: -1 };
      const ids = Object.keys(NODES).filter((id) => groupOf(id) === k);
      const reached = x.first >= 0 && x.first <= cur;
      const state = !reached ? "path" : x.events.includes(cur) ? "act" : "vis";
      const [t, s] = LANE_META[k] ? [LANE_META[k][0], LANE_META[k][1]] : GROUP_META[k];
      const done = x.events.filter((i) => i <= cur);
      const dur = done.length > 1 ? new Date(placed[done[done.length - 1]].ts) - new Date(placed[done[0]].ts) : 0;
      // time this step took: from the end of the previous step (the event before it) to its last event
      const took = done.length ? new Date(placed[done[done.length - 1]].ts) - new Date(placed[Math.max(0, done[0] - 1)].ts) : 0;
      return { ...x, ids, state, t, s, color: LANE_META[k]?.[2], dur, took, ai: done.length - done.filter((i) => isHuman(placed[i])).length,
        hum: done.filter((i) => isHuman(placed[i])).length, stop: k === "decide" && stopped };
    });
    return list;
  }, [placed, cur, lane, ncls]);
}

function Sky({ children, cls = "", h = 460 }) {
  return (
    <div className={`cz ${cls}`}>
      <div className="cz-stars" aria-hidden="true" /><div className="cz-stars cz-far" aria-hidden="true" />
      <svg viewBox={`0 0 1125 ${h}`} role="img" aria-label="Case constellation">
        <defs>
          <radialGradient id="cz-core"><stop offset="0" stopColor="#fff" /><stop offset=".35" stopColor="#dbeafe" /><stop offset="1" stopColor="#93c5fd" stopOpacity="0" /></radialGradient>
          <radialGradient id="cz-gold"><stop offset="0" stopColor="#fff" /><stop offset=".35" stopColor="#fde68a" /><stop offset="1" stopColor="#f59e0b" stopOpacity="0" /></radialGradient>
          {Object.entries(HALO).filter(([c]) => c.startsWith("#")).map(([c, id]) => (
            <radialGradient key={id} id={id}><stop offset="0" stopColor={c} stopOpacity=".9" /><stop offset=".4" stopColor={c} stopOpacity=".3" /><stop offset="1" stopColor={c} stopOpacity="0" /></radialGradient>))}
          <linearGradient id="cz-trail" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="1125" y2="0"><stop offset="0" stopColor="#38bdf8" /><stop offset=".55" stopColor="#a78bfa" /><stop offset="1" stopColor="#f472b6" /></linearGradient>
          <filter id="cz-glow" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="6" /></filter>
        </defs>
        {children}
      </svg>
    </div>
  );
}

const HALO = { default: "cz-h0", "#818cf8": "cz-h0", "#2dd4bf": "cz-h1", "#60a5fa": "cz-h2", "#c084fc": "cz-h3" };

function Star({ x, y, r = 9, state, gold, color, label, sub, onClick, labelPos = "below", big }) {
  if (state === "off") return null;
  const ly = labelPos === "above" ? y - r - 14 : y + r + 18;
  return (
    <g className={`cz-star ${state} ${gold ? "gold" : ""} ${big ? "big" : ""}`} onClick={onClick}>
      {state !== "path" && <circle cx={x} cy={y} r={r * 3.2} fill={`url(#${gold ? "cz-gold" : HALO[color] || HALO.default})`} className="cz-halo" />}
      <circle cx={x} cy={y} r={r * 1.8} fill={`url(#${gold ? "cz-gold" : "cz-core"})`} className="cz-core" />
      <circle cx={x} cy={y} r={r * .45} className="cz-dot" />
      {state === "act" && <circle cx={x} cy={y} r={r * 2.2} className="cz-ping" />}
      {label && <text x={x} y={ly} textAnchor="middle" className="cz-l">{label}</text>}
      {sub && <text x={x} y={ly + 14} textAnchor="middle" className="cz-s">{sub}</text>}
    </g>
  );
}

function Trail({ d, state, esc }) {
  if (state === "off") return null;
  return (
    <g className={`cz-trail ${state} ${esc ? "esc" : ""}`}>
      {state !== "path" && <path d={d} className="cz-t-glow" stroke={esc ? "#f59e0b" : "url(#cz-trail)"} />}
      <path d={d} className="cz-t" stroke={state === "path" ? undefined : esc ? "#fbbf24" : "url(#cz-trail)"} />
    </g>
  );
}

const link = (a, b) => (a.state === "path" || b.state === "path" ? "path" : b.state === "act" ? "act" : "vis");
const curve = (a, b, bend = 0) => { const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2 + bend; return `M${a.x},${a.y} Q${mx},${my} ${b.x},${b.y}`; };
const subOf = (g) => g.state === "path" ? "" : [g.ai ? `${g.ai} AI step${g.ai > 1 ? "s" : ""}` : "", g.hum ? `${g.hum} human` : "",
  g.dur ? dur(g.dur) : ""].filter(Boolean).join(" · ");

// 1. Main steps: six milestones max, gates folded away. What a coordinator or exec needs.
function Steps({ groups, onStep }) {
  const n = groups.length, pts = groups.map((g, i) => ({ ...g, x: 90 + (i * 945) / Math.max(1, n - 1), y: 230 + (i % 2 ? -60 : 40) }));
  return (
    <Sky>
      {pts.slice(1).map((b, i) => <Trail key={b.id} d={curve(pts[i], b, -30)} state={link(pts[i], b)}
        esc={LANE_META[pts[i].id] && LANE_META[b.id]} />)}
      {pts.map((g) => <Star key={g.id} x={g.x} y={g.y} r={g.color ? 13 : 10} big state={g.state} color={g.color} gold={g.hum > 0 && !g.color}
        label={g.t} sub={subOf(g) || g.s} labelPos={g.y < 230 ? "above" : "below"} onClick={() => g.first >= 0 && onStep(g.last)} />)}
    </Sky>
  );
}

// 2. People & AI: milestones on an arc; every human touch is a gold star, AI work is a cluster of small stars.
function People({ groups, placed, cur, onStep }) {
  const n = groups.length;
  const pts = groups.map((g, i) => { const a = Math.PI * (1 - (i + .5) / n); return { ...g, x: 562 + Math.cos(a) * 470, y: 420 - Math.sin(a) * 310 }; });
  return (
    <Sky>
      {pts.slice(1).map((b, i) => <Trail key={b.id} d={curve(pts[i], b, 0)} state={link(pts[i], b)} />)}
      {pts.map((g) => {
        const done = g.events.filter((i) => i <= cur);
        const humans = done.filter((i) => isHuman(placed[i])), ai = done.length - humans.length;
        return (
          <g key={g.id}>
            {Array.from({ length: Math.min(ai, 8) }, (_, k) => { const a = (k / 8) * Math.PI * 2;
              return <circle key={k} className="cz-mote" cx={g.x + Math.cos(a) * 30} cy={g.y + Math.sin(a) * 30} r="2.2" style={{ animationDelay: `${k * .2}s` }} />; })}
            {humans.map((i, k) => <Star key={i} x={g.x + 46 + k * 26} y={g.y - 22} r={6} gold state={i === cur ? "act" : "vis"} onClick={() => onStep(i)} />)}
            <Star x={g.x} y={g.y} r={11} big state={g.state} color={g.color} label={g.t}
              sub={g.state === "path" ? "ahead" : `${ai} by AI${humans.length ? ` · ${humans.length} by people` : ""}`}
              onClick={() => g.first >= 0 && onStep(g.last)} />
          </g>);
      })}
      <g className="cz-key" transform="translate(30,30)"><circle r="5" className="k-gold" /><text x="12" y="4">person acted</text>
        <circle cx="120" r="2.5" className="k-ai" /><text x="130" y="4">AI step</text></g>
    </Sky>
  );
}

// 3. Event spiral: every event is a star in time order, spiralling out from the request; colour = lane.
function Spiral({ placed, cur, onStep, biz }) {
  const n = placed.length;
  const pts = placed.map((e, i) => { const t = i / Math.max(1, n - 1), a = t * Math.PI * 3.2 - Math.PI / 2, r = 55 + Math.pow(t, .8) * 165;
    return { e, i, x: 562 + Math.cos(a) * r * 2.1, y: 230 + Math.sin(a) * r }; });
  const d = pts.slice(0, cur + 1).map((p, i) => `${i ? "L" : "M"}${p.x},${p.y}`).join(" ");
  const ahead = pts.slice(cur).map((p, i) => `${i ? "L" : "M"}${p.x},${p.y}`).join(" ");
  const firstOf = new Set(); const seen = new Set();
  placed.forEach((e, i) => { const g = groupOf(e.nd); if (!seen.has(g)) { seen.add(g); firstOf.add(i); } });
  return (
    <Sky>
      {cur < n - 1 && <Trail d={ahead} state="path" />}
      <Trail d={d} state="vis" />
      {pts.map((p) => { const g = groupOf(p.e.nd), st = p.i === cur ? "act" : p.i < cur ? "vis" : "path";
        return <Star key={p.i} x={p.x} y={p.y} r={firstOf.has(p.i) ? 8 : 4.5} state={st} gold={isHuman(p.e)} color={LANE_META[g]?.[2]}
          label={firstOf.has(p.i) || p.i === cur ? (LANE_META[g]?.[0] || GROUP_META[g]?.[0]) : null}
          sub={p.i === cur ? plain(p.e.summary, biz).slice(0, 48) : null} onClick={() => onStep(p.i)} />; })}
    </Sky>
  );
}

// 4. Full path: the real orchestration topology, but only the nodes and edges the case touched.
function FullPath({ ncls, ecls, T, onPick, lane }) {
  const c = (n) => ({ x: n.x + n.w / 2, y: n.y + n.h / 2 });
  return (
    <Sky>
      {["auto", "sup", "int"].filter((k) => ["vis", "act"].includes(ncls(k))).map((k) => { const n = NODES[k];
        return <ellipse key={k} className="cz-nebula" cx={n.x + n.w / 2} cy={n.y + n.h / 2} rx={n.w * .62} ry={n.h * .75} fill={LANE_META[k][2]} />; })}
      {Object.entries(EDGES).filter(([id]) => !id.startsWith("s-")).map(([id, x]) => {
        const s = ecls(id), [a, b] = id.split("-");
        const chips = (m) => Object.entries(NODES).filter(([, n]) => n.p === m).map(([, n]) => c(n));
        const pt = (k, out) => NODES[k].mode ? chips(k)[out ? chips(k).length - 1 : 0] : c(NODES[k]);
        return <Trail key={id} d={curve(pt(a, true), pt(b, false), x[7] ? 0 : -20)} state={s || "off"} esc={!!x[7]} />; })}
      {["auto", "sup", "int"].flatMap((m) => {
        const ids = Object.keys(NODES).filter((k) => NODES[k].p === m && ["vis", "act"].includes(ncls(k)));
        return ids.slice(1).map((k, i) => <Trail key={k} d={curve(c(NODES[ids[i]]), c(NODES[k]), 10)} state={ncls(k) === "act" ? "act" : "vis"} />);
      })}
      {Object.entries(NODES).filter(([, n]) => !n.mode).map(([id, n]) => { const s = ncls(id), p = c(n);
        return <Star key={id} x={p.x} y={p.y} r={n.chip ? 5 : 9} state={s} color={LANE_META[n.p]?.[2]} gold={["s_rev", "s_cos", "i_sign"].includes(id)}
          label={T(n)} labelPos={n.chip ? "below" : "above"} onClick={() => onPick(id)} />; })}
      {["auto", "sup", "int"].filter((k) => ncls(k) !== "off" && ncls(k) !== "path").map((k) => { const n = NODES[k];
        return <text key={k} className="cz-lane" x={n.x + 8} y={n.y + 14} fill={LANE_META[k][2]}>{T(n)}</text>; })}
    </Sky>
  );
}

// 5. Flight log: vertical, one row per milestone with who/what/how long; works on narrow screens.
function Flight({ groups, placed, onStep, biz }) {
  return (
    <div className="cz cz-flight">
      <div className="cz-stars" aria-hidden="true" />
      <ol>{groups.map((g) => (
        <li key={g.id} className={`fl ${g.state}`} style={{ "--c": g.color || "#a5b4fc" }}>
          <button type="button" className="fl-star" onClick={() => g.first >= 0 && onStep(g.last)} aria-label={g.t} />
          <div className="fl-body">
            <div className="fl-h"><b>{g.t}</b>{g.state === "act" && <span className="fl-now">now</span>}
              <span className="fl-t">{g.first >= 0 ? clock(placed[g.first].ts) : "ahead"}</span></div>
            <div className="fl-s">{g.state === "path" ? g.s : subOf(g) || g.s}</div>
            {g.state !== "path" && <div className="fl-ev">{g.events.slice(-3).map((i) => (
              <button key={i} type="button" className={isHuman(placed[i]) ? "h" : ""} onClick={() => onStep(i)}>{plain(placed[i].summary, biz).slice(0, 70)}</button>))}</div>}
          </div>
        </li>))}</ol>
    </div>
  );
}

// Main-steps strip for the Classic view (Business audience): the same milestones, as a compact progress line.
export function MainSteps({ placed, cur, lane, onStep, running, done }) {
  const groups = useGroups(placed, cur, lane).map((g) => (done && g.state === "act" ? { ...g, state: "vis" } : g));
  return (
    <ol className="msx" aria-label="Main steps">{groups.map((g) => (
      <li key={g.id} className={`msx-s ${g.state} ${running && g.state === "act" ? "run" : ""}`} style={g.color ? { "--c": g.color } : undefined}>
        <button type="button" disabled={g.first < 0} onClick={() => onStep(g.last)}>
          <i className="msx-dot" aria-hidden="true">{g.state === "vis" ? "✓" : ""}</i>
          <b>{g.t}</b>
          <small>{g.state === "path" ? "ahead" : [g.took ? dur(g.took) : g.first === 0 ? "start" : "", g.hum ? `${g.hum} human` : ""].filter(Boolean).join(" · ") || g.s}</small>
          {g.hum > 0 && <span className="msx-h" title="A person acted here">●</span>}
        </button>
      </li>))}</ol>
  );
}

export default function Constellation({ kind, placed, cur, ncls, ecls, T, biz, lane, onPick, onStep }) {
  const groups = useGroups(placed, cur, lane, ncls);
  if (kind === "c-steps") return <Steps groups={groups} onStep={onStep} />;
  if (kind === "c-people") return <People groups={groups} placed={placed} cur={cur} onStep={onStep} />;
  if (kind === "c-spiral") return <Spiral placed={placed} cur={cur} onStep={onStep} biz={biz} />;
  if (kind === "c-map") return <FullPath ncls={ncls} ecls={ecls} T={T} onPick={onPick} lane={lane} />;
  return <Flight groups={groups} placed={placed} onStep={onStep} biz={biz} />;
}
