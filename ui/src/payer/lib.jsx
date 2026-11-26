// Payer UM hub helpers (same design system as the provider hub: pa/lib.jsx, pa/pa.css).
import React from "react";
import { clock, dur, Pill, span } from "../pa/lib.jsx";

export const LEVEL = {
  auto: { n: "Automated", s: "A", long: "Automated · rules + criteria agent", cls: "a", pill: "p-teal", tag: "Human on the loop",
          biz: "AI approves automatically", btag: "Staff monitor", who: "No reviewer: rules + criteria agent; can approve, never deny" },
  nurse: { n: "Supervised", s: "N", long: "Supervised · UM nurse (LangGraph)", cls: "s", pill: "p-acc", tag: "Human in the loop",
           biz: "AI prepares, nurse reviews", btag: "Nurse approves", who: "Nurse approves, requests info or refers" },
  md: { n: "Interactive", s: "P", long: "Interactive · physician agent thread", cls: "i", pill: "p-pur", tag: "Physician-led",
        biz: "Physician works with AI assistant", btag: "Physician decides", who: "Only level that can deny or modify" },
};

export const STATUS = {
  RECEIVED: ["Received", "p-mute"], TRIAGE: ["Triage · checks running", "p-acc"], AUTO_REVIEW: ["Auto review", "p-teal"],
  NURSE_REVIEW: ["Awaiting UM nurse", "p-warn"], MD_REVIEW: ["Awaiting physician", "p-warn"], DETERMINING: ["Determination gate", "p-acc"],
  NOTIFYING: ["Notice queued", "p-acc"], PENDED_INFO: ["Pended · info requested", "p-warn"], APPROVED: ["Approved", "p-ok"],
  MODIFIED: ["Approved with changes", "p-ok"], DENIED: ["Denied", "p-bad"], WITHDRAWN: ["Withdrawn", "p-mute"], ERROR: ["Error", "p-bad"],
};
export const NEEDS_ME = new Set(["NURSE_REVIEW", "MD_REVIEW"]);
export const DONE = new Set(["APPROVED", "MODIFIED", "DENIED", "WITHDRAWN"]);
export const IN_REVIEW = new Set(["TRIAGE", "AUTO_REVIEW", "NURSE_REVIEW", "MD_REVIEW", "DETERMINING", "NOTIFYING"]);
export const OUTCOME = { approved: ["A1 · Approved", "p-ok"], modified: ["A2 · Approved with changes", "p-ok"], denied: ["A3 · Denied", "p-bad"],
  pended: ["A4 · Pended for information", "p-warn"] };

export const StatusPill = ({ s }) => { const [t, c] = STATUS[s] || [s, "p-mute"]; return <Pill c={c}>{t}</Pill>; };
export const LevelPill = ({ l }) => (LEVEL[l] ? <Pill c={LEVEL[l].pill}>{LEVEL[l].n}</Pill> : <Pill c="p-mute">triage</Pill>);

export function Path({ c }) {
  // consecutive repeats are a re-review after a follow-up submission, not an escalation
  const p = (c.escalation_path || []).filter((l, i, a) => i === 0 || l !== a[i - 1]);
  if (p.length < 2) return null;
  return <Pill c="p-warn" title="Escalated">↧ {p.map((l) => LEVEL[l]?.s || l).join("→")}</Pill>;
}

// CMS-0057-F clock: time left for open requests, turnaround for decided ones (time pended for info excluded).
export function SlaCell({ c, td = true }) {
  const now = new Date().toISOString();
  let main, sub = "", cls = "";
  if (c.decided_at && DONE.has(c.status)) {
    const tat = span(c.created_at, c.decided_at) - (c.clock_paused_s || 0);
    const late = new Date(c.decided_at) > new Date(c.due_at);
    main = `Decided in ${dur(tat)}`;
    sub = `${late ? "late" : "within"} ${c.review_type === "expedited" ? "72h" : "7-day"} limit`;
    cls = late ? "t-bad" : "";
  } else if (c.status === "PENDED_INFO") {
    main = `Waiting on provider since ${clock(c.updated_at)}`;
    sub = "information requested";
  } else {
    const left = span(now, c.due_at);
    main = left < 0 ? `Overdue ${dur(-left)}` : `Due in ${dur(left)}`;
    sub = `${c.review_type === "expedited" ? "expedited · 72h" : "standard · 7 days"}${c.waiting_since ? ` · waiting since ${clock(c.waiting_since)}` : ""}`;
    cls = left < 0 ? "t-bad" : left < 86400 ? "t-warn" : "";
  }
  const title = [`Received ${clock(c.created_at)}`, `Due ${new Date(c.due_at).toLocaleString()}`, c.decided_at && `Decided ${clock(c.decided_at)}`].filter(Boolean).join(" · ");
  const body = <><b className={cls}>{main}</b>{sub && <><br /><span className="mute xs">{sub}</span></>}</>;
  return td ? <td title={title}>{body}</td> : <span title={title}>{body}</span>;
}

// Journey: Intake -> Triage -> Review (ladder) -> Determination -> Notice -> Provider
export const STAGE_OF = { RECEIVED: 0, TRIAGE: 1, AUTO_REVIEW: 2, NURSE_REVIEW: 2, MD_REVIEW: 2, DETERMINING: 3, NOTIFYING: 4,
  PENDED_INFO: 5, APPROVED: 6, MODIFIED: 6, DENIED: 6, WITHDRAWN: 6, ERROR: 1 };

export function Mini({ c }) {
  const stage = STAGE_OF[c.status] ?? 0;
  return <div className="mini">{Array.from({ length: 6 }, (_, i) => {
    const k = i < stage ? "d" : i === stage ? (NEEDS_ME.has(c.status) || c.status === "PENDED_INFO" ? "w" : c.status === "ERROR" ? "x" : "a") : "";
    return <i key={i} className={k} />;
  })}</div>;
}

export const docSrc = (authId, url) => `/api/cases/${authId}/document?path=${encodeURIComponent(url)}`;
