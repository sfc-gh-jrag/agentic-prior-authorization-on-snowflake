"""Unit tests for triage routing (spec §4.1). Run: python3 -m pytest services/pa-hub-api/test_triage.py -q"""
from triage import AUTO_THRESHOLD, gate, pre_route

Q = lambda i, **kw: {"item_id": i, "type": "boolean", "required": True, "answered": True, "cited": True, **kw}
ATT = lambda i, **kw: {"item_id": i, "type": "attachment", "required": True, "answered": False, "cited": False, **kw}

QUESTIONNAIRE_ONLY = {"pa_needed": "auth-needed", "urgent": False, "presubmission_failures": [],
                      "items": [Q("q1"), Q("q2"), Q("q3", required=False, answered=False, cited=False)]}
AUTO = {"auto": 0.86, "review": 0.14}


def facts(**kw):
    return {**QUESTIONNAIRE_ONLY, **kw}


def check(checks, cid):
    return next(c for c in checks if c["id"] == cid)


# ---- stops before triage ----
def test_crd_no_auth_is_not_triaged():
    assert pre_route(facts(pa_needed="no-auth"))[0] == "NO_PA_REQUIRED"


def test_crd_satisfied_is_not_triaged():
    assert pre_route(facts(pa_needed="satisfied"))[0] == "NO_PA_REQUIRED"


def test_presubmission_failure_stops_before_triage():
    out, checks = pre_route(facts(presubmission_failures=[
        {"check": "no_duplicate_auth", "name": "x", "evidence": "AUTH-1 APPROVED", "source": "PA_VBC.VBC.AUTH_ON_FILE"}]))
    assert out == "FIX_BEFORE_SUBMIT"
    assert checks[0]["id"] == "no_duplicate_auth" and checks[0]["pass"] is False


def test_clean_auth_needed_order_is_triaged():
    assert pre_route(facts()) is None


# ---- automated vs supervised ----
def test_questionnaire_only_complete_cited_goes_automated():
    lane, checks = gate(facts(), AUTO)
    assert lane == "A_AUTOMATED" and all(c["pass"] for c in checks)


def test_required_attachment_goes_supervised_even_if_linked():
    lane, checks = gate(facts(items=QUESTIONNAIRE_ONLY["items"] + [ATT("q10", answered=True, cited=True)]), AUTO)
    assert lane == "B_SUPERVISED"
    assert check(checks, "questionnaire_only")["detail"] == "payer form requires 1 attachment(s); 1 linked"


def test_optional_attachment_does_not_block():
    assert gate(facts(items=QUESTIONNAIRE_ONLY["items"] + [ATT("q11", required=False)]), AUTO)[0] == "A_AUTOMATED"


def test_unanswered_required_question_goes_supervised():
    lane, checks = gate(facts(items=[Q("q1"), Q("q2", answered=False, cited=False)]), AUTO)
    assert lane == "B_SUPERVISED"
    assert check(checks, "required_answered")["detail"] == "1/2 required questions answered"


def test_uncited_answer_goes_supervised():
    lane, checks = gate(facts(items=[Q("q1"), Q("q2", cited=False)]), AUTO)
    assert lane == "B_SUPERVISED" and check(checks, "answers_cited")["detail"] == "1/2 answers cite a chart source"


def test_urgent_goes_supervised():
    assert gate(facts(urgent=True), AUTO)[0] == "B_SUPERVISED"


def test_low_model_confidence_goes_supervised():
    assert gate(facts(), {"auto": AUTO_THRESHOLD - 0.01, "review": 0.6})[0] == "B_SUPERVISED"


def test_model_unavailable_goes_supervised():
    lane, checks = gate(facts(), None)
    assert lane == "B_SUPERVISED" and check(checks, "model_confidence")["detail"] == "decision model unavailable"


# ---- interactive: required documents missing from the chart ----
MISSING = QUESTIONNAIRE_ONLY["items"] + [ATT("q3", text="Attach pathology report"), ATT("q4", text="Attach PD-L1 assay report")]


def test_required_documents_missing_goes_interactive():
    lane, checks = gate(facts(items=MISSING, attachments=0), AUTO)
    assert lane == "C_INTERACTIVE"
    assert check(checks, "required_docs_on_file")["detail"] == "not in the chart: Attach pathology report, Attach PD-L1 assay report"


def test_missing_but_unlinked_document_on_file_stays_supervised():
    # a document exists on the order but is not linked yet: Supervised can link it (scenario 2 shape)
    assert gate(facts(items=QUESTIONNAIRE_ONLY["items"] + [ATT("q10")], attachments=1), AUTO)[0] == "B_SUPERVISED"


def test_linked_required_attachment_is_on_file():
    lane, checks = gate(facts(items=QUESTIONNAIRE_ONLY["items"] + [ATT("q10", answered=True, cited=True)], attachments=1), AUTO)
    assert lane == "B_SUPERVISED" and check(checks, "required_docs_on_file")["pass"] is True


def test_missing_documents_beat_urgent():
    assert gate(facts(items=MISSING, urgent=True, attachments=0), AUTO)[0] == "C_INTERACTIVE"


def test_model_disagreement_is_logged_but_rule_decides():
    lane, checks = gate(facts(items=MISSING, attachments=0), {**AUTO, "needs_docs": 0.2})
    assert lane == "C_INTERACTIVE"
    assert "model disagrees, p = 0.20; rule decides" in check(checks, "required_docs_on_file")["detail"]
    lane, checks = gate(facts(), {**AUTO, "needs_docs": 0.1})
    assert lane == "A_AUTOMATED" and "model agrees" in check(checks, "required_docs_on_file")["detail"]
