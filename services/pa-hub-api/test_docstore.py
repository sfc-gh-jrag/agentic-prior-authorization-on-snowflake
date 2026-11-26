"""docstore: inbound references/inline files and outbound embedding, with Snowflake stubbed."""
import base64
import os
import re

import pytest

import docstore

PDF = b"%PDF-1.4 tiny"
STORE = {}   # stage path -> bytes


@pytest.fixture(autouse=True)
def fake_stage(monkeypatch):
    STORE.clear()
    STORE["MRN1/echo.pdf"] = PDF

    def sf_rows(sql, params=None):
        if sql.startswith("LIST"):
            p = re.search(r"CHART_DOCS/(.+)'", sql).group(1)
            return [{"name": f"chart_docs/{p}", "size": len(STORE[p])}] if p in STORE else []
        if sql.startswith("PUT"):
            f, folder = re.search(r"'file://(.+?)' '@[^/]+/(.+?)/'", sql).groups()
            STORE[f"{folder}/{os.path.basename(f)}"] = open(f, "rb").read()
            return []
        if sql.startswith("GET"):
            p, d = re.search(r"CHART_DOCS/(.+?)' 'file://(.+?)/'", sql).groups()
            open(os.path.join(d, os.path.basename(p)), "wb").write(STORE[p])
            return []
        if "CLINICAL_NOTE" in sql:
            return [{"NOTE_TEXT": "Pain 8/10 despite 6 weeks PT."}]
        raise AssertionError(sql)
    monkeypatch.setattr(docstore, "sf_rows", sf_rows)


def test_reference_forms():
    s = docstore.STAGE
    assert docstore.stage_path(f"snowflake://{s}/MRN1/echo.pdf") == "MRN1/echo.pdf"
    assert docstore.stage_path(f"@{s}/MRN1/echo.pdf") == "MRN1/echo.pdf"
    assert docstore.stage_path("MRN1/echo.pdf") == "MRN1/echo.pdf"
    assert docstore.stage_path("@OTHER.DB.STAGE/x.pdf") is None
    assert docstore.stage_path("https://ehr.example/x.pdf") is None


def test_resolve_reference_and_inline():
    docs = [{"id": "d1", "path": f"snowflake://{docstore.STAGE}/MRN1/echo.pdf"},
            {"id": "d2", "title": "PT notes", "content_type": "application/pdf",
             "data": base64.b64encode(b"%PDF pt").decode(), "hash": docstore.sha1_b64(b"%PDF pt")}]
    out, problems = docstore.resolve("MRN1", "REQ-1", docs)
    assert problems == []
    assert out[0]["path"] == "MRN1/echo.pdf" and out[0]["received_as"] == "reference"
    assert out[1]["path"] == "MRN1/REQ-1/PT_notes.pdf" and "data" not in out[1]
    assert STORE["MRN1/REQ-1/PT_notes.pdf"] == b"%PDF pt"


def test_resolve_problems():
    docs = [{"id": "a", "path": "MRN1/missing.pdf"},
            {"id": "b", "path": "https://ehr.example/x.pdf"},
            {"id": "c", "data": base64.b64encode(b"x").decode(), "hash": "wrong"},
            {"id": "d", "data": "x", "content_type": "application/zip"}]
    _, problems = docstore.resolve("MRN1", "REQ-2", docs)
    assert len(problems) == 4
    assert "not found" in problems[0] and "not on" in problems[1] and "hash" in problems[2] and "not accepted" in problems[3]


def test_hydrate_embeds_under_cap():
    bundle = {"resourceType": "Bundle", "entry": [
        {"resource": {"resourceType": "DocumentReference", "id": "doc-1",
                      "content": [{"attachment": {"url": "MRN1/echo.pdf"}}]}},
        {"resource": {"resourceType": "DocumentReference", "id": "doc-2",
                      "content": [{"attachment": {"url": "note:N-0003"}}]}}]}
    out = docstore.hydrate(bundle)
    a1 = out["entry"][0]["resource"]["content"][0]["attachment"]
    a2 = out["entry"][1]["resource"]["content"][0]["attachment"]
    assert base64.b64decode(a1["data"]) == PDF and a1["hash"] == docstore.sha1_b64(PDF)
    assert a2["contentType"] == "text/plain" and b"Pain" in base64.b64decode(a2["data"])
    assert "data" not in bundle["entry"][0]["resource"]["content"][0]["attachment"]   # outbox copy untouched

    capped = docstore.hydrate(bundle, cap=5)
    r = capped["entry"][0]["resource"]
    assert "data" not in r["content"][0]["attachment"] and r["extension"][0]["url"] == docstore.EXT_NOT_EMBEDDED
