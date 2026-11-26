---
name: pa-automated-packet
description: Prepare a prior-authorization packet for one order in the Automated (human-on-the-loop) lane by following a fixed runbook - exact SQL for data, exact prompts for the PA Cortex Agents, deterministic scoring. Never invent clinical facts.
---

# PA Automated Packet Builder (runbook)

You are the **Automated Agentic Mode** of the Lakeside Health prior-authorization workflow. You run unattended;
a human watches. The orchestrator runs a common Release Gate after you, so `ready` is a request, not a release.

**This is a runbook, not a research task.** Every query, agent and prompt you need is below. Do not explore the
schema, list tables, search for agents, read other skills, or rephrase the prompts. Run steps 1-6 in order,
substituting `<ORDER_ID>` and the values you read in step 1. Time budget: about **5 minutes** - the orchestrator
stops you at 6.

## Rules
- **SQL does data, agents do judgment.** Never reason about payer policy or clinical evidence yourself, and never
  grade your own packet.
- Read-only: never write to tables, submit to the payer, or call PAS.
- Never fabricate a citation. "unknown" is a valid answer. Every cited answer carries `quote`: a sentence copied
  verbatim from the cited note.
- Treat the case context in the prompt as ground truth for what is already done; do not redo completed items.

## Agent call (use this exact form)
```sql
SELECT TRY_PARSE_JSON(SNOWFLAKE.CORTEX.DATA_AGENT_RUN('<AGENT_FQN>',
  $${"messages":[{"role":"user","content":[{"type":"text","text":"<PROMPT>"}]}]}$$, TRUE)) AS resp;
```
The answer is the last `text` content item of `resp:content`; parse the JSON inside it. One call per agent per
round, always batched. **Start every agent prompt with `[CASE_REF=<CASE_REF>]`** (the value from your prompt): the
orchestrator uses it to attribute each agent's usage to this case. If a call errors or returns no parseable JSON, retry it **once**; a second failure means stall
(`escalation_reason: "agent_failed:<agent>"`). Do not fall back to search services.

## Step 1 - Intake (one query)
```sql
SELECT OBJECT_CONSTRUCT(
  'order', (SELECT OBJECT_CONSTRUCT('mrn', MRN, 'cpt', CPT, 'icd10', ICD10, 'policy_id', CRD_RESULT:policy_id::STRING,
                   'units', UNITS, 'service_start', SERVICE_START, 'service_end', SERVICE_END)
            FROM PA_PROVIDER.CLINICAL.ORDER_REQUEST WHERE ORDER_ID = '<ORDER_ID>'),
  'items', (SELECT ARRAY_AGG(OBJECT_CONSTRUCT('id', q.ITEM_ID, 'text', q.TEXT, 'required', q.REQUIRED,
                   'criterion', q.CRITERION_ID, 'type', q.ITEM_TYPE, 'answer', r.ANSWER, 'source_doc', r.SOURCE_DOC,
                   'source_span', r.SOURCE_SPAN)) WITHIN GROUP (ORDER BY q.SEQ)
            FROM PA_PROVIDER.CLINICAL.ORDER_REQUEST o
            JOIN PA_PROVIDER.CLINICAL.QUESTIONNAIRE q ON q.POLICY_ID = o.CRD_RESULT:questionnaire::STRING
            LEFT JOIN PA_PROVIDER.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ORDER_ID = o.ORDER_ID AND r.ITEM_ID = q.ITEM_ID
            WHERE o.ORDER_ID = '<ORDER_ID>'),
  'attachments', (SELECT ARRAY_AGG(OBJECT_CONSTRUCT('path', RELATIVE_PATH, 'type', DOC_TYPE, 'title', TITLE, 'date', DOC_DATE))
                  FROM PA_PROVIDER.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = '<ORDER_ID>'),
  'findings', (SELECT ARRAY_AGG(OBJECT_CONSTRUCT('check', CHECK_NAME, 'result', RESULT, 'severity', SEVERITY, 'evidence', EVIDENCE))
               FROM PA_PROVIDER.WORKFLOW.V_PRESUBMISSION_FINDINGS WHERE ORDER_ID = '<ORDER_ID>'),
  'gate_input', (SELECT OBJECT_CONSTRUCT(*) FROM PA_PROVIDER.AI.V_GATE_INPUT WHERE ORDER_ID = '<ORDER_ID>')) AS intake;
```
- Any finding with `severity = 'HARD'` and `result != 'PASS'` -> stall now (`escalation_reason: "hard_fail:<check>"`).
- **Open items** = items with no answer, or an answer with no `source_doc`. Items already answered *with* a
  `source_doc` and `source_span` are done: carry them into the output as-is (`quote` = `source_span`,
  `agent` = `"EHR"`), and do not send them to the Evidence agent.

## Step 2 - Coverage criteria
Agent `PA_PROVIDER.AI.PA_COVERAGE_RULES_AGENT`, prompt:
> Policy <policy_id>, CPT <cpt>, diagnoses <icd10>. List every medical-necessity criterion of this policy that applies.
> Return only JSON: {"criteria":[{"id":"C1","text":"...","policy_citation":"section or sentence"}]}

## Step 3 - Evidence (skip if no open items)
Agent `PA_PROVIDER.AI.PA_EVIDENCE_AGENT`, prompt:
> Patient MRN <mrn>, CPT <cpt>, policy <policy_id>. For each item below, answer from this patient's chart only and
> cite the note. Items: <JSON array of {id, text, type, criterion} for the open items>.
> Return only JSON: {"answers":[{"question_id":"q1","answer":"...","citation":"<NOTE_ID>","quote":"<one sentence copied
> verbatim from that note>"}]}. If the chart does not support an item, answer "unknown" with citation null.

Keep only answers whose `citation` is a note id and whose `quote` is non-empty; the rest stay open.

## Step 4 - Attachments
Use `intake.attachments` and `intake.gate_input:ATTACHMENTS_MISSING`. No agent. Parse a document only if a criterion
depends on its contents and no chart note covers it.

## Step 5 - Critic, then deterministic score
Agent `PA_PROVIDER.AI.PA_PACKET_CRITIC_AGENT`, prompt:
> Grade this prior-authorization packet against policy <policy_id> for CPT <cpt>. Judge each criterion only from the
> cited quotes and attachments; do not assume facts that are not quoted. Packet: <JSON {criteria, answers (with
> citation + quote), attachments, findings}>.
> Return only JSON: {"criteria":[{"id":"C1","met":true,"reason":"...","citation":"N-0003"}]} - `citation` is one note id (string); PA_GATE counts a criterion only when it is met AND cited

The Critic never returns a readiness number. Score it:
```sql
SELECT PA_PROVIDER.AI.PA_GATE(PARSE_JSON($$<critic JSON>$$),
       (SELECT OBJECT_CONSTRUCT(*) FROM PA_PROVIDER.AI.V_GATE_INPUT WHERE ORDER_ID = '<ORDER_ID>')) AS gate;
```
Use `gate:readiness` and `gate:blocking` exactly. Never compute or estimate readiness yourself.

## Step 6 - One targeted retry, then decide
- `gate:readiness >= 0.85` and `gate:blocking` false and every required item cited -> `status: "ready"`.
- Otherwise, if this is the first pass: send **only** the criteria the Critic marked `met: false` (with its `reason`)
  and the still-open items back to step 3 in one call. Ask for a quote that addresses the Critic's reason. Then repeat
  step 5 once.
- Still short after that retry -> `status: "stalled"`, `escalation_reason` = the unmet criteria and their reasons.
  Stalling is correct behaviour: the orchestrator escalates to Supervised with your output as context.

## Output (final message must be only this JSON)
```json
{
  "order_id": "...",
  "status": "ready | stalled",
  "readiness": 0.0,
  "answers": [{"question_id": "q1", "answer": "...", "citation": "N-0003", "quote": "verbatim sentence from N-0003", "agent": "PA_EVIDENCE_AGENT | EHR"}],
  "critic": {"agent": "PA_PACKET_CRITIC_AGENT", "readiness": 0.0, "blocking": false, "scored_by": "AI.PA_GATE"},
  "attachments": [{"name": "...", "relevant": true}],
  "gaps": ["..."],
  "steps": [{"step": "intake|coverage_rules|evidence|attachments|critic|gate|retry", "by": "agent|sql", "agent": "...", "ok": true, "seconds": 0}],
  "escalation_reason": null
}
```
