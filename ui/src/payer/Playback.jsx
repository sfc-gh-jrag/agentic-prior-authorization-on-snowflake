// UM orchestration playback: payer graph + scrubber + inspector, fed by /api/cases/{id}/events (live via SSE).
// Same interaction model as the provider hub's pa/Playback.jsx; the graph follows the payer's review ladder.
import React, { useEffect, useMemo, useRef, useState } from "react";
import { agentName, api, clock, ms } from "../pa/lib.jsx";
import { LEVEL } from "./lib.jsx";

const HUMAN = new Set(["n_rev", "m_sg"]);
const EXECUTING = new Set(["RECEIVED", "TRIAGE", "AUTO_REVIEW", "DETERMINING", "NOTIFYING"]);
const AWAITING = new Set(["NURSE_REVIEW", "MD_REVIEW", "PENDED_INFO"]);
const FINISHED = new Set(["APPROVED", "MODIFIED", "DENIED", "WITHDRAWN"]);

const NODES = {
  in: { x: 20, y: 217, w: 110, h: 60, t: "PAS request", s: "$submit · stored", b: "Request received", bs: "from the provider" },
  tri: { x: 165, y: 212, w: 130, h: 70, t: "Triage", s: "edits + criteria + gate", b: "Checks", bs: "rules + plan data" },
  df: { x: 338, y: 140, w: 112, h: 58, t: "snowflake-decision", s: "confirming signal", b: "Complexity check", bs: "AI-assisted" },
  auto: { x: 490, y: 28, w: 290, h: 125, t: "Automated · rules + criteria agent", tag: "HUMAN ON THE LOOP · approve or admin pend", c: "--teal", mode: 1, b: "AI approves automatically", btag: "STAFF MONITOR" },
  nurse: { x: 490, y: 185, w: 290, h: 125, t: "Supervised · LangGraph + UM nurse", tag: "HUMAN IN THE LOOP · interrupt() / resume", c: "--acc", mode: 1, b: "AI prepares, nurse reviews", btag: "NURSE APPROVES" },
  md: { x: 490, y: 342, w: 290, h: 125, t: "Interactive · physician agent thread", tag: "PHYSICIAN-LED · only level that can deny", c: "--pur", mode: 1, b: "Physician works with AI assistant", btag: "PHYSICIAN DECIDES" },
  det: { x: 815, y: 212, w: 100, h: 70, t: "Determination", s: "gate + authority", b: "Final check", bs: "before notice" },
  ntc: { x: 935, y: 217, w: 82, h: 60, t: "Notice", s: "outbox · PAS", b: "Notice sent", bs: "ClaimResponse" },
  prv: { x: 1035, y: 217, w: 82, h: 60, t: "Provider", s: "ack / follow-up", b: "Provider", bs: "notified" },
};
const CHIPS = { auto: [["cr", "Criteria", "Policy"], ["dec", "Propose", "Approve / pend"]],
  nurse: [["cr", "Criteria", "Policy"], ["rev", "Nurse review", "Nurse OK"], ["rfi", "Request info", "Ask provider"]],
  md: [["th", "Agent thread", "Chat with AI"], ["dr", "Draft", "Decide"], ["sg", "Sign", "Doctor OK"]] };
Object.entries(CHIPS).forEach(([m, arr]) => arr.forEach(([k, t, b], i) => {
  const M = NODES[m], w = m === "auto" ? 100 : 88;
  NODES[`${m[0]}_${k}`] = { x: M.x + 8 + i * (w + 4), y: M.y + 56, w, h: 42, t, b, chip: 1, p: m };
}));
const EDGES = {
  "in-tri": [130, 247, 165, 247], "tri-df": [295, 232, 338, 169, "h", "grey zone", "unclear"],
  "tri-auto": [295, 222, 490, 62, "h", "all checks pass / incomplete", "simple", 0, [392, 70]],
  "tri-nurse": [295, 255, 490, 247, "h", "needs review", "review"],
  "tri-md": [295, 275, 490, 380, "h", "adverse risk / policy level", "physician", 0, [400, 345]],
  "df-auto": [450, 158, 490, 105, "h"], "df-nurse": [450, 182, 490, 225, "h"],
  "auto-nurse": [635, 153, 635, 185, "v", "stall → carry context", "needs a nurse", 1],
  "nurse-md": [635, 310, 635, 342, "v", "refer", "refer", 1],
  "auto-det": [780, 92, 815, 228, "h"], "nurse-det": [780, 247, 815, 247, "h"], "md-det": [780, 404, 815, 266, "h"],
  "det-ntc": [915, 247, 935, 247], "ntc-prv": [1017, 247, 1035, 247],
  "prv-in": [1076, 277, 75, 277, "back", "follow-up submission", "provider answers"],
};
function ep([x1, y1, x2, y2, k]) {
  if (k === "v") return `M${x1},${y1} L${x2},${y2}`;
  if (k === "back") return `M${x1},${y1} C${x1},${y1 + 210} ${x2},${y2 + 210} ${x2},${y2}`;
  const dx = (x2 - x1) * 0.55;
  return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`;
}
const laneOf = (nd) => (!nd ? null : NODES[nd]?.p || (["auto", "nurse", "md"].includes(nd) ? nd : null));

function place(e, prev, st) {
  const n = e.node, s = e.stage;
  if (s === "intake") return ["in", st.decided ? "prv-in" : null];
  if (s === "triage") return [n === "gate" && e.tool === "rest" ? "df" : "tri", n === "gate" && e.tool === "rest" ? "tri-df" : n === "facts" ? "in-tri" : null];
  if (s === "route") {
    if (n === "controller") return [prev || "tri", null];
    const from = e.via_edge === "escalate" ? ({ nurse: "auto-nurse", md: laneOf(prev) === "auto" ? "tri-md" : "nurse-md" }[n] || null)
      : prev === "df" && n !== "md" ? `df-${n}` : `tri-${n}`;
    return [n, from];
  }
  if (s === "auto") return ["a_dec", null];
  if (s === "nurse") return [n === "criteria" ? "n_cr" : "n_rev", null];
  if (s === "md") return [n === "chat" ? "m_th" : n === "draft" || n === "p2p" ? "m_dr" : n === "sign" ? "m_sg" : "md", null];
  if (s === "determine") { const l = laneOf(prev) || st.lane || "nurse"; return ["det", `${l}-det`]; }
  if (s === "notice") {
    if (n === "sent") { st.decided = true; return ["prv", "ntc-prv"]; }
    if (/A4/.test(e.summary || "") && laneOf(prev) === "nurse") return ["n_rfi", null];
    return ["ntc", "det-ntc"];
  }
  return ["tri", null];
}

export default function UmPlayback({ caseId, lane, biz, tech, events, status, busy }) {
  const [i, setI] = useState(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1400);
  const [payload, setPayload] = useState(null);
  const tok = useRef(null);
  const placed = useMemo(() => {
    let prev = null; const st = { lane };
    return events.map((e) => {
      let [nd, via] = place(e, prev, st);
      if (e.stage === "notice" && nd === "n_rfi") via = null;
      prev = nd; return { ...e, nd, via };
    });
  }, [events, lane]);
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
  useEffect(() => {
    if (!e?.via || !tok.current) return undefined;
    const p = document.getElementById(`U-${e.via}`);
    if (!p) return undefined;
    const L = p.getTotalLength(), t0 = performance.now();
    let raf;
    const f = (t) => { const r = Math.min(1, (t - t0) / 600), pt = p.getPointAtLength(L * r);
      tok.current?.setAttribute("cx", pt.x); tok.current?.setAttribute("cy", pt.y);
      if (r < 1) raf = requestAnimationFrame(f); else tok.current?.setAttribute("cx", -20); };
    raf = requestAnimationFrame(f);
    return () => cancelAnimationFrame(raf);
  }, [cur, e?.via]);

  if (!placed.length) return <p className="mute">No events yet — the request is being received.</p>;
  const vis = new Set(), visE = new Set(), all = new Set(), allE = new Set();
  placed.forEach((x, k) => { const tgt = k <= cur ? [vis, visE] : [all, allE];
    tgt[0].add(x.nd); if (NODES[x.nd]?.p) tgt[0].add(NODES[x.nd].p); if (x.via) tgt[1].add(x.via); });
  if (lane) { ["det", "ntc", "prv"].forEach((x) => all.add(x)); [`${lane}-det`, "det-ntc", "ntc-prv"].forEach((x) => allE.add(x)); }
  const curP = NODES[e.nd]?.p;
  const live = i == null;
  const running = live && (busy || EXECUTING.has(status));
  const waiting = live && AWAITING.has(status);
  const done = FINISHED.has(status) && cur === last;
  const lc = running ? "run" : waiting ? "wait" : "";
  const ncls = (id) => (!done && (id === e.nd || id === curP) ? `act ${lc}` : vis.has(id) ? "vis" : all.has(id) ? "path" : "off");
  const ecls = (id) => (!done && id === e.via ? `act ${lc}` : visE.has(id) ? "vis" : allE.has(id) ? "path" : "");
  const T = (n, k = "t") => (biz && n[k === "t" ? "b" : k === "s" ? "bs" : "btag"]) || n[k];
  const loadPayload = () => api(`/api/cases/${caseId}/events/${e.event_id}/payload`).then(setPayload).catch((x) => setPayload({ error: String(x) }));
  const step = (k) => { setPlaying(false); setI(Math.max(0, Math.min(last, k))); };
  const pick = (id) => { const k = placed.map((p) => p.nd).lastIndexOf(id); if (k >= 0) step(k); };
  return (
    <div className="pb">
      <div>
        <div className="gwrap"><svg className="og" viewBox="0 0 1135 500" role="img" aria-label="UM orchestration graph">
          {Object.entries(EDGES).map(([id, x]) => <path key={id} id={`U-${id}`} className={`e ${x[7] ? "esc" : ""} ${ecls(id)}`} d={ep(x)}
            onClick={() => { const k = placed.findIndex((p) => p.via === id); if (k >= 0) step(k); }} />)}
          {Object.entries(NODES).map(([id, n]) => {
            if (n.mode) return (<g key={id} className={`n mode ${ncls(id)}`} onClick={() => pick(id)}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="12" style={{ stroke: `var(${n.c})` }} />
              <text x={n.x + 12} y={n.y + 22} style={{ fontWeight: 800, fontSize: 12 }}>{T(n)}</text>
              <text className="tg" x={n.x + 12} y={n.y + 38} style={{ fill: `var(${n.c})` }}>{T(n, "tag")}</text></g>);
            if (n.chip) return (<g key={id} className={`n ${HUMAN.has(id) ? "human" : ""} ${ncls(id)}`} onClick={() => pick(id)}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="8" />
              <text x={n.x + n.w / 2} y={n.y + 25} textAnchor="middle" style={{ fontSize: 9.5, fontWeight: 700 }}>{T(n)}</text></g>);
            return (<g key={id} className={`n ${ncls(id)}`} onClick={() => pick(id)}>
              <rect x={n.x} y={n.y} width={n.w} height={n.h} rx="10" />
              <text x={n.x + n.w / 2} y={n.y + n.h / 2 - 2} textAnchor="middle" style={{ fontWeight: 800, fontSize: 11.5 }}>{T(n)}</text>
              <text className="sm" x={n.x + n.w / 2} y={n.y + n.h / 2 + 12} textAnchor="middle">{T(n, "s")}</text></g>);
          })}
          {Object.entries(EDGES).filter(([, x]) => x[5]).map(([id, x]) => {
            const [x1, y1, x2, y2, k, l, lb, , o] = x; const lab = biz ? lb : l;
            let mx = k === "v" ? x1 + 6 : (x1 + x2) / 2, my = k === "back" ? y1 + 158 : (y1 + y2) / 2; if (o) [mx, my] = o;
            const w = lab.length * 5 + 10, c = ecls(id);
            return (<g key={`L-${id}`} className={`el ${c || "off"}`}><rect x={k === "v" ? mx : mx - w / 2} y={my - 8} width={w} height="15" rx="4" />
              <text x={k === "v" ? mx + 5 : mx - w / 2 + 5} y={my + 3}>{lab}</text></g>);
          })}
          <circle ref={tok} className="tok" r="6" cx="-20" cy="-20" />
          {running && (() => { const n = NODES[curP || e.nd]; return <g className="rundot" pointerEvents="none">
            <circle className="halo" cx={n.x + n.w - 12} cy={n.y + 12} r="10" /><circle className="dot" cx={n.x + n.w - 12} cy={n.y + 12} r="4" /></g>; })()}
        </svg></div>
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
          {waiting && <span className="waitpill">{status === "PENDED_INFO" ? "waiting on provider" : "waiting on reviewer"}</span>}
          <span className="clk">{clock(e.ts)} · {cur + 1}/{placed.length}</span>
        </div>
        <div className="legend"><span><i style={{ background: "var(--ok)" }} />path taken</span><span><i style={{ background: "var(--acc)" }} />current step</span>
          <span><i style={{ background: "var(--warn-dot)" }} />escalation</span><span><i style={{ background: "#d4a017" }} />human checkpoint</span>
          <span><i style={{ background: "var(--line2)" }} />remaining on route</span>
          {tech && <span className="mono">source · um.event (append-only, LISTEN/NOTIFY)</span>}</div>
      </div>
      <div className="pbside">
        <div className="card insp flat">
          <div className="row gap"><span className="pill p-acc">{T(NODES[curP] || NODES[e.nd])}</span><span className="mono mute">{clock(e.ts)}</span>
            {e.kind === "error" && <span className="pill p-bad">error</span>}</div>
          <div className="ititle">{e.summary}</div>
          <dl>
            <dt>{biz ? "Who" : "Actor"}</dt><dd>{e.agent_fqn ? agentName(e.agent_fqn) : e.actor}</dd>
            {!biz && e.agent_fqn && <><dt>Agent</dt><dd className="mono">{e.agent_fqn}</dd></>}
            {!biz && e.tool && <><dt>Tool</dt><dd><span className="pill p-teal">{e.tool}</span></dd></>}
            {e.why && <><dt>Why</dt><dd>{String(e.why).slice(0, 1200)}</dd></>}
            {!biz && e.duration_ms != null && <><dt>Duration</dt><dd>{ms(e.duration_ms)}</dd></>}
            {!biz && e.tokens != null && <><dt>Tokens</dt><dd>{e.tokens.toLocaleString()} · ~{Number(e.credits_est || 0).toFixed(4)} cr</dd></>}
            {e.citations?.length > 0 && <><dt>{biz ? "Evidence" : "Citations"}</dt><dd>{e.citations.map((c) => <span key={c} className="cite">{c}</span>)}</dd></>}
          </dl>
          {e.context && (e.kind === "handoff" || e.context.checks) && (
            <div className="ctxbox"><b>{biz ? "WORK HANDED OVER" : e.context.checks ? "CHECKS" : "AUTH REQUEST CONTEXT CARRIED IN"}</b>
              <ul>{(e.context.checks || []).map((c) => <li key={c.id}>{c.pass ? "✓" : "✕"} {c.detail}</li>)}
                {(e.context.attempts || []).map((a, k) => <li key={k}>{LEVEL[a.lane]?.n || a.lane}: {a.outcome}{a.reason ? ` — ${String(a.reason).slice(0, 160)}` : ""}</li>)}
                {e.context.score?.total > 0 && <li>Criteria {e.context.score.met}/{e.context.score.total} met</li>}</ul></div>)}
          {tech && e.payload_ref && (
            <div className="mt8">{payload ? <pre>{JSON.stringify(payload.payload ?? payload, null, 2).slice(0, 4000)}</pre>
              : <button className="btn sm" onClick={loadPayload}>Show full payload</button>}
              <div className="note">payload {e.payload_ref} · sha256 {e.payload_hash}</div></div>)}
        </div>
        <div>
          <h4 className="lbl2">Event log · {placed.length} events</h4>
          <div className="evl">{placed.map((x, k) => (
            <div key={x.event_id} className={`evi ${k > cur ? "fut" : ""} ${k === cur ? "on" : ""} ${x.kind}`} onClick={() => step(k)}>
              <span className="t">{clock(x.ts)}</span><span>{x.summary}</span></div>))}</div>
        </div>
      </div>
    </div>
  );
}
