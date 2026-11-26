"""Load triage facts for an order from Snowflake. Shared by app.py and the live check script."""


def load_facts(sf_rows, db, order_id, many=None, findings=None):
    """many: optional (sql, params)... -> [rows] runner that executes concurrently; findings: cached payer checks."""
    o = sf_rows(f"""SELECT o.ORDER_ID, o.URGENT, o.CRD_RESULT:pa_needed::STRING PA_NEEDED,
                           o.CRD_RESULT:policy_id::STRING POLICY_ID, s.SERVICE
                    FROM {db}.CLINICAL.ORDER_REQUEST o JOIN {db}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT
                    WHERE o.ORDER_ID = %s""", [order_id])
    if not o:
        return None
    o = o[0]
    q_items = (f"""SELECT q.ITEM_ID, q.TEXT, q.REQUIRED, q.CRITERION_ID, COALESCE(q.ITEM_TYPE, 'string') ITEM_TYPE, r.ANSWER::STRING ANSWER, r.SOURCE_DOC
                        FROM {db}.CLINICAL.QUESTIONNAIRE q
                        LEFT JOIN {db}.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ITEM_ID = q.ITEM_ID AND r.ORDER_ID = %s
                        WHERE q.POLICY_ID = %s ORDER BY q.SEQ""", [order_id, o["POLICY_ID"]])
    q_crit = (f"SELECT c.value:id::STRING ID, c.value:text::STRING TEXT FROM {db}.WORKFLOW.V_POLICY_CRITERIA p, "
              f"LATERAL FLATTEN(p.CRITERIA) c WHERE p.POLICY_ID = %s", [o["POLICY_ID"]])
    q_docs = (f"SELECT TITLE FROM {db}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = %s ORDER BY DOC_DATE", [order_id])
    q_find = (f"SELECT CHECK_ID, CHECK_NAME, EVIDENCE, SOURCE FROM {db}.WORKFLOW.V_PRESUBMISSION_FINDINGS "
              f"WHERE ORDER_ID = %s AND RESULT = 'FAIL'", [order_id])
    qs = [q_items, q_crit, q_docs] + ([] if findings else [q_find])
    rows = many(*qs) if many else [sf_rows(q, p) for q, p in qs]
    items, crit, docs = rows[:3]
    findings = [f for f in findings(order_id) if f["RESULT"] == "FAIL"] if findings else rows[3]
    return {
        "order_id": order_id, "service": o["SERVICE"], "policy_id": o["POLICY_ID"],
        "pa_needed": o["PA_NEEDED"], "urgent": bool(o["URGENT"]),
        "criteria": [{"id": c["ID"], "text": c["TEXT"]} for c in crit],
        "items": [{"item_id": i["ITEM_ID"], "text": i["TEXT"], "required": bool(i["REQUIRED"]), "criterion": i["CRITERION_ID"],
                   "type": i["ITEM_TYPE"],
                   "answered": i["ANSWER"] is not None, "answer": i["ANSWER"],
                   "source": i["SOURCE_DOC"], "cited": i["SOURCE_DOC"] is not None} for i in items],
        "presubmission_failures": [{"check": x["CHECK_ID"], "name": x["CHECK_NAME"], "evidence": x["EVIDENCE"],
                                    "source": x["SOURCE"]} for x in findings],
        "attachments": len(docs), "attachment_titles": [d["TITLE"] for d in docs],
    }
