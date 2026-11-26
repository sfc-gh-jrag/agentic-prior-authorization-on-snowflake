// Orchestration playback: r2 SVG graph + scrubber + inspector, fed by /api/cases/{id}/events (live via SSE).
import React, { useEffect, useMemo, useRef, useState } from "react";
import { agentName, api, clock, LANE, ms, plain } from "./lib.jsx";
import Proto, { STYLES } from "./Prototypes.jsx";
import { MainSteps } from "./Constellations.jsx";

const HUMAN = new Set(["s_rev", "s_cos", "i_sign"]);   // human checkpoints, drawn in gold
const EXECUTING = new Set(["DECIDING", "BUILDING", "FINALIZING"]);         // machine is working between events
const AWAITING = new Set(["AWAITING_COORDINATOR", "AWAITING_COSIGN", "INTERACTIVE", "NEEDS_FIX"]); // parked on a person
const FINISHED = new Set(["APPROVED", "DENIED", "CANCELLED", "NO_PA_REQUIRED"]);          // closed: no current step

export const NODES = {
  req: { x: 20, y: 217, w: 110, h: 60, t: "EHR request", s: "order · CRD · DTR · files", b: "Order received", bs: "from the EHR" },
  chk: { x: 165, y: 212, w: 130, h: 70, t: "Deterministic check", s: "pre_route + gate", b: "Readiness checks", bs: "rules + payer data" },
  fix: { x: 165, y: 405, w: 130, h: 50, t: "Fix / No PA", s: "not sent to payer", b: "Stopped", bs: "not sent", stop: 1 },
  rtr: { x: 338, y: 140, w: 112, h: 58, t: "snowflake-decision", s: "confirming signal", b: "Complexity check", bs: "AI-assisted triage" },
  auto: { x: 490, y: 28, w: 290, h: 125, t: "Automated · Managed CoCo", tag: "HUMAN ON THE LOOP · staged skill", c: "--teal", mode: 1, b: "AI prepares automatically", btag: "STAFF MONITOR" },
  sup: { x: 490, y: 185, w: 290, h: 125, t: "Supervised · LangGraph + Cortex Agents", tag: "HUMAN IN THE LOOP · interrupt() / resume", c: "--acc", mode: 1, b: "AI prepares, staff review", btag: "STAFF APPROVE" },
  int: { x: 490, y: 342, w: 290, h: 125, t: "Interactive · agent thread", tag: "HUMAN-LED · user drives, workflow waits", c: "--pur", mode: 1, b: "Staff work with AI assistant", btag: "STAFF LEAD" },
  rel: { x: 815, y: 212, w: 95, h: 70, t: "Release gate", s: "PA_GATE + policy", b: "Final check", bs: "before sending" },
  pas: { x: 930, y: 217, w: 82, h: 60, t: "PAS submit", s: "outbox · EAI", b: "Sent to payer", bs: "electronic" },
  pay: { x: 1030, y: 217, w: 82, h: 60, t: "Payer UM", s: "edits → decision", b: "Payer decision", bs: "payer review" },
};
const CHIPS = { auto: [["cov", "Coverage", "Policy"], ["ev", "Evidence", "Notes"], ["sql", "Data·SQL", "Records"], ["cr", "Critic", "Quality"]],
  sup: [["cov", "Coverage", "Policy"], ["ev", "Evidence", "Notes"], ["cr", "Critic", "Quality"], ["rev", "Review", "Staff OK"], ["cos", "Co-sign", "Doctor OK"]] };
Object.entries(CHIPS).forEach(([m, arr]) => arr.forEach(([k, t, b], i) => {
  const M = NODES[m], w = m === "auto" ? 68 : 54;
  NODES[`${m[0]}_${k}`] = { x: M.x + 6 + i * (w + 3), y: M.y + 54, w, h: 40, t, b, chip: 1, p: m };
}));
Object.assign(NODES, {
  i_ses: { x: 496, y: 396, w: 128, h: 42, t: "Conversation thread", b: "Chat with AI", chip: 1, p: "int" },
  i_tool: { x: 630, y: 396, w: 72, h: 42, t: "Agent tools", b: "Look up data", chip: 1, p: "int" },
  i_sign: { x: 706, y: 396, w: 72, h: 42, t: "Sign-off", b: "Doctor OK", chip: 1, p: "int" },
});
export const EDGES = {
  "req-chk": [130, 247, 165, 247], "chk-fix": [230, 282, 230, 405, "v", "hard fail / no PA", "blocked"],
  "chk-rtr": [295, 232, 338, 169, "h", "grey zone", "unclear"],
  "chk-auto": [295, 222, 490, 62, "h", "all checks pass", "simple", 0, [395, 70]],
  "chk-sup": [295, 265, 490, 265, "h", "gaps / urgent", "complex"],
  "chk-int": [295, 275, 490, 380, "h", "required docs missing", "documents missing", 0, [400, 345]],
  "rtr-int": [450, 190, 490, 365, "h"],
  "rtr-auto": [450, 158, 490, 105, "h", "confident", "clear"], "rtr-sup": [450, 182, 490, 225, "h", "review", "needs review"],
  "auto-sup": [635, 153, 635, 185, "v", "stall → carry context", "needs help", 1],
  "sup-int": [635, 310, 635, 342, "v", "hand off", "hand to staff", 1],
  "auto-rel": [780, 92, 815, 228, "h"], "sup-rel": [780, 247, 815, 247, "h"], "int-rel": [780, 404, 815, 266, "h"],
  "rel-pas": [910, 247, 930, 247], "pas-pay": [1012, 247, 1030, 247],
  "s-refine": [700, 279, 579, 279, "loop", "↺ refine", "↺ revise", 0, [640, 300]],
};
export function ep([x1, y1, x2, y2, k]) {
  if (k === "v") return `M${x1},${y1} L${x2},${y2}`;
  if (k === "loop") return `M${x1},${y1} C${x1},${y1 + 26} ${x2},${y2 + 26} ${x2},${y2}`;
  const dx = (x2 - x1) * 0.55;
  return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`;
}

// Map one pa_event to (graph node, edge it arrived by).
function place(e, prev) {
  const n = e.node, st = e.stage;
  if (st === "request") return ["req", null];
  if (st === "decide") return [e.tool === "rest" ? "rtr" : "chk", e.tool === "rest" ? "chk-rtr" : "req-chk"];
  if (st === "route") {
    if (n === "fix" || n === "no_pa") return ["fix", "chk-fix"];
    if (n === "controller") return [prev || "chk", null];
    const from = { auto: e.via_edge === "escalate" ? null : prev === "rtr" ? "rtr-auto" : "chk-auto",
      sup: e.via_edge === "escalate" ? "auto-sup" : prev === "rtr" ? "rtr-sup" : "chk-sup",
      int: e.via_edge === "escalate" ? "sup-int" : prev === "rtr" ? "rtr-int" : "chk-int" }[n];
    return [n, from];
  }
  if (st === "auto") {
    if (/coverage/.test(n)) return ["a_cov", null];
    if (/evidence/.test(n)) return ["a_ev", null];
    if (/critic/.test(n) || n === "coco_result") return ["a_cr", null];
    if (n === "coco_start") return ["auto", null];
    return ["a_sql", null];
  }
  if (st === "sup") {
    if (n === "coverage") return ["s_cov", null];
    if (n === "evidence") return ["s_ev", e.via_edge === "refine" || prev === "s_rev" ? "s-refine" : null];
    if (n === "critic") return ["s_cr", null];
    if (n === "cosign") return ["s_cos", null];
    return ["s_rev", null];
  }
  if (st === "int") return [n === "signoff" ? "i_sign" : e.tool ? "i_tool" : n === "takeover" ? "int" : "i_ses", null];
  if (st === "release") {
    const lane = prev?.[0] === "a" || prev === "auto" ? "auto" : prev?.[0] === "i" || prev === "int" ? "int" : "sup";
    return ["rel", n === "critic" ? `${lane}-rel` : null];
  }
  if (st === "submit") return n === "pas" ? ["pas", "rel-pas"] : ["rel", null];
  if (st === "payer") return ["pay", "pas-pay"];
  return ["chk", null];
}

export default function Playback({ caseId, lane, biz, tech, events, status, busy }) {
  const [i, setI] = useState(null);           // null = follow live (last event)
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1400);
  const [payload, setPayload] = useState(null);
  const [style, setStyle] = useState(() => localStorage.getItem("pa-graph-style") || "classic");
  const styles = new URLSearchParams(window.location.search).has("styles");   // prototype skins: ?styles=1
  const skin = styles ? style : "classic";
  useEffect(() => { if (styles) localStorage.setItem("pa-graph-style", style); }, [style, styles]);
  const tok = useRef(null);
  const placed = useMemo(() => {
    let prev = null;
    return events.map((e) => { const [nd, via] = place(e, prev); prev = nd; return { ...e, nd, via }; });
  }, [events]);
  const last = placed.length - 1;
  const cur = i == null ? last : Math.min(i, last);
  const e = placed[cur];

  useEffect(() => { setPayload(null); }, [cur, caseId]);
  useEffect(() => {
    if (!playing) return undefined;
    if (cur >= last) { setPlaying(false); return undefined; }
    const t = setTimeout(() => setI(cur + 1), speed);
    return () => clearTimeout(t);
  }, [playing, cur, last, speed]);
  // token along the arriving edge
  useEffect(() => {
    if (!e?.via || !tok.current) return undefined;
    const p = document.getElementById(`E-${e.via}`);
    if (!p) return undefined;
    const L = p.getTotalLength(), t0 = performance.now();
    let raf;
    const f = (t) => { const r = Math.min(1, (t - t0) / 600), pt = p.getPointAtLength(L * r);
      tok.current?.setAttribute("cx", pt.x); tok.current?.setAttribute("cy", pt.y);
      if (r < 1) raf = requestAnimationFrame(f); else tok.current?.setAttribute("cx", -20); };
    raf = requestAnimationFrame(f);
    return () => cancelAnimationFrame(raf);
  }, [cur, e?.via]);

  if (!placed.length) return <p className="mute">No events yet — the case is being created.</p>;

  // classes: everything visited up to cur; the lane route ahead is "path"
  const vis = new Set(), visE = new Set(), all = new Set(), allE = new Set();
  placed.forEach((x, k) => { const tgt = k <= cur ? [vis, visE] : [all, allE];
    tgt[0].add(x.nd); if (NODES[x.nd]?.p) tgt[0].add(NODES[x.nd].p); if (x.via) tgt[1].add(x.via);
    if (x.stage === "decide") { tgt[0].add("chk"); tgt[1].add("req-chk"); } });   // the gate always runs, even when snowflake-decision was asked
  if (lane && !["fix", "no_pa"].includes(lane)) { ["rel", "pas", "pay"].forEach((x) => all.add(x)); [`${lane}-rel`, "rel-pas", "pas-pay"].forEach((x) => allE.add(x)); }
  const curP = NODES[e.nd]?.p;
  // "where the case is": follow-live + executing => the active node pulses; waiting on a person => steady glow on that checkpoint
  const live = i == null;
  const running = live && (busy || EXECUTING.has(status));
  const waiting = live && AWAITING.has(status);
  const done = FINISHED.has(status) && cur === last;   // replay that reaches the end of a closed case looks the same as live
  const live_cls = running ? "run" : waiting ? "wait" : "";
  const ncls = (id) => (!done && (id === e.nd || id === curP) ? `act ${live_cls}` : vis.has(id) ? "vis" : all.has(id) ? "path" : "off");
  const ecls = (id) => (!done && id === e.via ? `act ${live_cls}` : visE.has(id) ? "vis" : allE.has(id) ? "path" : "");
  const T = (n, k = "t") => (biz && n[k === "t" ? "b" : k === "s" ? "bs" : "btag"]) || n[k];

  const loadPayload = () => api(`/api/cases/${caseId}/events/${e.event_id}/payload`).then(setPayload).catch((x) => setPayload({ error: String(x) }));
  const step = (k) => { setPlaying(false); setI(Math.max(0, Math.min(last, k))); };

  return (
    <div className="pb">
      <div>
        {biz && <MainSteps placed={placed} cur={cur} lane={lane} onStep={step} running={running} done={done} />}
        {styles && <div className="styles" role="tablist" aria-label="Graph style">{STYLES.map(([k, n]) => (
          <button key={k} className={style === k ? "on" : ""} onClick={() => setStyle(k)}>{n}</button>))}</div>}
        {skin !== "classic" ? <Proto kind={skin} placed={placed} cur={cur} e={e} ncls={ncls} ecls={ecls} T={T} biz={biz} lane={lane}
          onStep={step} onPick={(id) => { const k = placed.map((p) => p.nd).lastIndexOf(id); if (k >= 0) step(k); }} /> :
        <div className="gwrap"><svg className="og" viewBox="0 0 1125 480" role="img" aria-label="Orchestration graph">
          {Object.entries(EDGES).map(([id, x]) => <path key={id} id={`E-${id}`} className={`e ${x[7] ? "esc" : ""} ${ecls(id)}`} d={ep(x)}
            onClick={() => { const k = placed.findIndex((p) => p.via === id); if (k >= 0) step(k); }} />)}
          {Object.entries(NODES).map(([id, n]) => {
            const onClick = () => { const k = placed.map((p) => p.nd).lastIndexOf(id); if (k >= 0) step(k); };
            if (n.mode) return (<g key={id} className={`n mode ${ncls(id)}`} onClick={onClick}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="12" style={{ stroke: `var(${n.c})` }} />
              <text x={n.x + 12} y={n.y + 22} style={{ fontWeight: 800, fontSize: 12 }}>{T(n)}</text>
              <text className="tg" x={n.x + 12} y={n.y + 38} style={{ fill: `var(${n.c})` }}>{T(n, "tag")}</text></g>);
            if (n.chip) return (<g key={id} className={`n ${HUMAN.has(id) ? "human" : ""} ${ncls(id)}`} onClick={onClick}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="8" />
              <text x={n.x + n.w / 2} y={n.y + 25} textAnchor="middle" style={{ fontSize: 9.5, fontWeight: 700 }}>{T(n)}</text></g>);
            return (<g key={id} className={`n ${n.stop ? "stop" : ""} ${ncls(id)}`} onClick={onClick}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="10" />
              <text x={n.x + n.w / 2} y={n.y + n.h / 2 - 2} textAnchor="middle" style={{ fontWeight: 800, fontSize: 11.5 }}>{T(n)}</text>
              <text className="sm" x={n.x + n.w / 2} y={n.y + n.h / 2 + 12} textAnchor="middle">{T(n, "s")}</text></g>);
          })}
          {Object.entries(EDGES).filter(([, x]) => x[5]).map(([id, x]) => {
            const [x1, y1, x2, y2, k, l, lb, , o] = x; const lab = biz ? lb : l;
            let mx = k === "v" ? x1 + 6 : (x1 + x2) / 2, my = (y1 + y2) / 2; if (o) [mx, my] = o;
            const w = lab.length * 5 + 10, c = ecls(id);
            return (<g key={`L-${id}`} className={`el ${c || "off"}`}><rect x={k === "v" ? mx : mx - w / 2} y={my - 8} width={w} height="15" rx="4" />
              <text x={k === "v" ? mx + 5 : mx - w / 2 + 5} y={my + 3}>{lab}</text></g>);
          })}
          <circle ref={tok} className="tok" r="6" cx="-20" cy="-20" />
          {running && (() => { const n = NODES[curP || e.nd];
            return <g className="rundot" pointerEvents="none">
              <circle className="halo" cx={n.x + n.w - 12} cy={n.y + 12} r="10" />
              <circle className="dot" cx={n.x + n.w - 12} cy={n.y + 12} r="4" />
            </g>; })()}
        </svg></div>}
        <div className="ctrl">
          <button className="btn sm" onClick={() => step(0)} title="Start">⏮</button>
          <button className="btn sm" onClick={() => step(cur - 1)}>◀</button>
          <button className="btn sm pri" onClick={() => { if (cur >= last) setI(0); setPlaying(!playing); }}>{playing ? "⏸ Pause" : "▶ Play"}</button>
          <button className="btn sm" onClick={() => step(cur + 1)}>▶|</button>
          <input type="range" min="0" max={last} value={cur} onChange={(x) => step(+x.target.value)} aria-label="Scrub events" />
          <select className="btn sm" value={speed} onChange={(x) => setSpeed(+x.target.value)}>
            <option value="1400">1×</option><option value="700">2×</option><option value="2600">0.5×</option></select>
          <button className={`btn sm ${i == null ? "pri" : ""}`} onClick={() => { setPlaying(false); setI(null); }} title="Follow live">● Live</button>
          {running && <span className="runpill">executing…</span>}
          {waiting && <span className="waitpill">waiting on staff</span>}
          <span className="clk">{clock(e.ts)} · {cur + 1}/{placed.length}</span>
        </div>
        <div className="legend"><span><i style={{ background: "var(--ok)" }} />path taken</span><span><i style={{ background: "var(--acc)" }} />current step</span>
          <span><i style={{ background: "var(--warn-dot)" }} />escalation</span><span><i style={{ background: "#d4a017" }} />human checkpoint</span>
          <span><i style={{ background: "var(--line2)" }} />remaining on route</span>
          <span><i className="lg-run" />running</span><span><i className="lg-wait" />waiting on staff</span>
          {tech && <span className="mono">source · pa.pa_event (append-only, LISTEN/NOTIFY)</span>}</div>
      </div>
      <div className="pbside">
        <div className="card insp flat">
          <div className="row gap"><span className="pill p-acc">{T(NODES[curP] || NODES[e.nd])}</span><span className="mono mute">{clock(e.ts)}</span>
            {e.kind === "error" && <span className="pill p-bad">error</span>}</div>
          <div className="ititle">{plain(e.summary, biz)}</div>
          <dl>
            <dt>{biz ? "Who" : "Actor"}</dt><dd>{biz ? (e.agent_fqn ? agentName(e.agent_fqn) : e.actor) : e.actor}</dd>
            {!biz && e.agent_fqn && <><dt>Agent</dt><dd className="mono">{e.agent_fqn}</dd></>}
            {!biz && e.tool && <><dt>Tool</dt><dd><span className="pill p-teal">{e.tool}</span></dd></>}
            {e.why && <><dt>Why</dt><dd>{e.why}</dd></>}
            {!biz && e.duration_ms != null && <><dt>Duration</dt><dd>{ms(e.duration_ms)}</dd></>}
            {!biz && e.tokens != null && <><dt>Tokens</dt><dd>{e.tokens.toLocaleString()} · ~{Number(e.credits_est || 0).toFixed(4)} cr</dd></>}
            {!biz && e.run_ref && <><dt>Run</dt><dd className="mono">{e.run_ref}</dd></>}
            {e.citations?.length > 0 && <><dt>{biz ? "Evidence" : "Citations"}</dt><dd>{e.citations.map((c) => <span key={c} className="cite">{c}</span>)}</dd></>}
          </dl>
          {e.context && (e.kind === "handoff" || e.context.checks) && (
            <div className="ctxbox"><b>{biz ? "WORK HANDED OVER" : e.context.checks ? "CHECKS" : "CASE CONTEXT CARRIED IN"}</b>
              <ul>{(e.context.checks || []).map((c) => <li key={c.id}>{c.pass ? "✓" : "✕"} {c.detail}</li>)}
                {(e.context.attempts || []).map((a, k) => <li key={k}>{LANE[a.lane]?.n || a.lane}: {a.outcome}{a.reason ? ` — ${String(a.reason).slice(0, 160)}` : ""}</li>)}
                {e.context.gate && <li>Gate: readiness {Number(e.context.gate.readiness || 0).toFixed(2)}{e.context.gate.blocking ? " · blocking" : ""}</li>}</ul></div>)}
          {tech && e.payload_ref && (
            <div className="mt8">{payload ? <pre>{JSON.stringify(payload.payload ?? payload, null, 2).slice(0, 4000)}</pre>
              : <button className="btn sm" onClick={loadPayload} title="Requires PA_TECH_VIEWER">Show full payload</button>}
              <div className="note">payload {e.payload_ref} · sha256 {e.payload_hash}</div></div>)}
        </div>
        <div>
          <h4 className="lbl2">Event log · {placed.length} events</h4>
          <div className="evl">{placed.map((x, k) => (
            <div key={x.event_id} className={`evi ${k > cur ? "fut" : ""} ${k === cur ? "on" : ""} ${x.kind}`} onClick={() => step(k)}>
              <span className="t">{clock(x.ts)}</span><span>{plain(x.summary, biz)}</span></div>))}</div>
        </div>
      </div>
    </div>
  );
}
