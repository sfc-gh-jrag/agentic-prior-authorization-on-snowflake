"""Clinical documents at the hub's edges: "embed at the edges, store references inside".

Inbound (EHR -> hub, intake.py): an attachment arrives either as a stage reference written by the EHR integration
  (attachment.url = "snowflake://<DB>.CLINICAL.CHART_DOCS/<path>", "@<DB>.CLINICAL.CHART_DOCS/<path>" or the bare
  <path>) or inline (attachment.data, base64). References are checked against the allow-listed stage; inline files
  are size/type/hash checked and written to the stage. Only references are stored after that.
Outbound (hub -> payer, app.relay_once): hydrate() embeds the referenced files as base64 just before sending,
  under a total cap; anything over the cap stays a reference. Base64 is never written to Postgres or Snowflake.
"""
import base64
import hashlib
import os
import re
import tempfile
import time

from db import DB, sf_rows

STAGE = f"{DB}.CLINICAL.CHART_DOCS"
MAX_DOC_BYTES = int(os.environ.get("MAX_DOC_BYTES", str(10 * 1024 * 1024)))       # per inbound file
MAX_EMBED_BYTES = int(os.environ.get("MAX_EMBED_BYTES", str(5 * 1024 * 1024)))    # per outbound submission
TYPES = {"application/pdf": ".pdf", "text/plain": ".txt", "image/png": ".png", "image/jpeg": ".jpg", "image/tiff": ".tif"}
EXT_NOT_EMBEDDED = "urn:pa-hub:not-embedded"


def stage_path(url):
    """Relative path on CHART_DOCS for any accepted reference form, or None if it points anywhere else."""
    u = (url or "").strip()
    for p in (f"snowflake://{STAGE}/", f"@{STAGE}/"):
        if u.lower().startswith(p.lower()):
            return u[len(p):]
    if re.match(r"^[a-z]+://", u, re.I) or u.startswith("@"):
        return None                     # some other stage or an external URL: not resolvable by the hub
    return u or None


def _safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "document")[:80]


def exists(path):
    """(size_bytes) if the file is on the stage, else None."""
    rows = sf_rows(f"LIST '@{STAGE}/{path}'")
    for r in rows:
        n = r.get("name") or r.get("NAME") or ""
        if n.endswith(path):
            return int(r.get("size") or r.get("SIZE") or 0)
    return None


def stat(path):
    """{path, size, md5} for a staged file (fingerprint for the submission snapshot); {} if missing or unreadable."""
    try:
        for r in sf_rows(f"LIST '@{STAGE}/{path}'"):
            n = r.get("name") or r.get("NAME") or ""
            if n.endswith(path):
                return {"path": path, "size": int(r.get("size") or r.get("SIZE") or 0), "md5": r.get("md5") or r.get("MD5")}
    except Exception as e:  # noqa: BLE001 - the snapshot records what it could not fingerprint
        return {"path": path, "error": str(e)[:120]}
    return {"path": path, "error": "not on stage"}


def sha1_b64(raw):
    return base64.b64encode(hashlib.sha1(raw).digest()).decode()    # FHIR Attachment.hash = base64 SHA-1


def put_inline(mrn, request_id, doc):
    """Decode, check and store an inline attachment. Returns (path, size, hash) or raises ValueError."""
    ct = (doc.get("content_type") or "application/pdf").split(";")[0].strip()
    if ct not in TYPES:
        raise ValueError(f"{doc.get('title') or doc.get('id')}: content type {ct} not accepted")
    try:
        raw = base64.b64decode(doc["data"], validate=True)
    except Exception:
        raise ValueError(f"{doc.get('title') or doc.get('id')}: attachment.data is not valid base64")
    if len(raw) > MAX_DOC_BYTES:
        raise ValueError(f"{doc.get('title') or doc.get('id')}: {len(raw)} bytes exceeds {MAX_DOC_BYTES}")
    h = sha1_b64(raw)
    if doc.get("hash") and doc["hash"] != h:
        raise ValueError(f"{doc.get('title') or doc.get('id')}: attachment.hash does not match its data")
    name = _safe(doc.get("title") or doc.get("id"))
    if not name.lower().endswith(TYPES[ct]):
        name += TYPES[ct]
    folder = f"{_safe(mrn)}/{_safe(request_id)}"
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, name)
        with open(f, "wb") as fh:
            fh.write(raw)
        sf_rows(f"PUT 'file://{f}' '@{STAGE}/{folder}/' AUTO_COMPRESS=FALSE OVERWRITE=TRUE")
    return f"{folder}/{name}", len(raw), h


def resolve(mrn, request_id, docs):
    """Normalize every inbound document to a stage reference. Returns (docs, problems)."""
    out, problems = [], []
    for d in docs:
        d = dict(d)
        try:
            if d.get("data"):
                d["path"], d["size"], d["hash"] = put_inline(mrn, request_id, d)
                d["received_as"] = "inline"
            else:
                p = stage_path(d.get("path"))
                if not p:
                    raise ValueError(f"{d.get('title') or d.get('id')}: {d.get('path')!r} is not on {STAGE}; "
                                     "send the file inline or as a reference to that stage")
                size = exists(p)
                if size is None:
                    raise ValueError(f"{d.get('title') or d.get('id')}: {p} not found on {STAGE}")
                if d.get("size") and int(d["size"]) != size:
                    raise ValueError(f"{d.get('title') or d.get('id')}: size {d['size']} does not match stored {size}")
                d["path"], d["size"], d["received_as"] = p, size, "reference"
        except ValueError as e:
            problems.append(str(e))
        d.pop("data", None)
        out.append(d)
    return out, problems


def read(path):
    """Bytes of a staged file (GET into a temp dir)."""
    with tempfile.TemporaryDirectory() as d:
        sf_rows(f"GET '@{STAGE}/{path}' 'file://{d}/'")
        f = os.path.join(d, os.path.basename(path))
        with open(f, "rb") as fh:
            return fh.read()


def hydrate(bundle, cap=MAX_EMBED_BYTES):
    """Copy of a PAS bundle with DocumentReference attachments embedded (base64), largest-last, under `cap`.
    Clinical notes (url note:<id>) are embedded as text/plain. Anything over the cap keeps its reference and is
    flagged so the payer knows it was withheld for size."""
    b = {**bundle, "entry": [dict(e) for e in bundle.get("entry") or []]}
    used, t0 = 0, time.time()
    for e in b["entry"]:
        r = e.get("resource") or {}
        if r.get("resourceType") != "DocumentReference":
            continue
        r = e["resource"] = {**r, "content": [dict(c) for c in r.get("content") or []]}
        for c in r["content"]:
            att = c["attachment"] = dict(c.get("attachment") or {})
            if att.get("data"):
                continue
            url = att.get("url") or ""
            try:
                if url.startswith("note:"):
                    n = sf_rows(f"SELECT NOTE_TEXT FROM {DB}.CLINICAL.CLINICAL_NOTE WHERE NOTE_ID = %s", [url[5:]])
                    raw = (n[0]["NOTE_TEXT"] if n else "").encode()
                    att["contentType"] = "text/plain"
                else:
                    p = stage_path(url)
                    raw = read(p) if p else b""
                if not raw:
                    continue
                if used + len(raw) > cap:
                    r.setdefault("extension", []).append({"url": EXT_NOT_EMBEDDED, "valueString": f"size {len(raw)} over cap"})
                    continue
                att["data"], att["size"], att["hash"] = base64.b64encode(raw).decode(), len(raw), sha1_b64(raw)
                used += len(raw)
            except Exception as x:  # noqa: BLE001 - a document that cannot be read stays a reference
                r.setdefault("extension", []).append({"url": EXT_NOT_EMBEDDED, "valueString": str(x)[:200]})
    b.setdefault("meta", {})["extension"] = [{"url": "urn:pa-hub:embedded-bytes", "valueInteger": used},
                                             {"url": "urn:pa-hub:embed-ms", "valueInteger": int((time.time() - t0) * 1000)}]
    return b
