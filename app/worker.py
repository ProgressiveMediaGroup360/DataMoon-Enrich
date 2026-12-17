"""Runs one job in a background thread: read -> normalise -> enrich -> QC -> write outputs."""
import io
import logging
from datetime import datetime, timezone

import pandas as pd

from .textio import decode_csv
from core.datamoon import DatamoonClient
from core.enrich import LinkedInLookup
from core.files_api import MATCH_KEYS, OUTPUT_META, FilesApiClient, FilesApiError, result_rows
from core.normalise import normalise_email, normalise_frame, normalise_linkedin
from core.pipeline import StopJob, build_outputs, enrich_all
from core.qc import run_qc
from core.template import TEMPLATE_COLUMNS

log = logging.getLogger("worker")

OUTPUT_FILES = {"template": "template.csv", "rejects": "rejects.csv", "qc_report": "qc_report.csv",
                "everything": "everything.csv", "template_unchecked": "template_unchecked.csv"}


class UserError(Exception):
    """A problem the person can fix; its message is shown on the page."""


def _status(store, job_id, status, stage, pct, message="", counts=None):
    store.write_json(job_id, "status.json", {
        "job_id": job_id, "status": status, "stage": stage, "pct": pct, "message": message,
        "counts": counts or {}, "updated_at": datetime.now(timezone.utc).isoformat()})


def read_input(store, job_id: str) -> pd.DataFrame:
    for ext in ("csv", "xlsx"):
        rel = f"input/raw_upload.{ext}"
        if store.exists(job_id, rel):
            p = store.path(job_id, rel)
            try:
                if ext == "csv":
                    return pd.read_csv(io.StringIO(decode_csv(p.read_bytes())), dtype=str, keep_default_na=False)
                return pd.read_excel(p, dtype=str).fillna("")
            except Exception:
                raise UserError("The file could not be read. Check that it is a valid CSV or Excel file.")
    raise UserError("No uploaded file was found for this job.")


class FilesResultClient:
    """Answers the per-row lookups from a Datamoon Files API result, so both paths share one set of matching rules."""

    def __init__(self, records: list, rows: list, input_cols: set):
        self.by_email, self.by_phone, self.by_li = {}, {}, {}
        for rec, row in zip(records, rows):
            ident = {k: v for k, v in row.items() if k not in input_cols and k not in OUTPUT_META and str(v).strip()}
            if not ident or row.get("match_reason", ""):
                continue
            if rec.get("email"):
                self.by_email[normalise_email(rec["email"])] = ident
            if rec.get("phone"):
                self.by_phone[str(rec["phone"])] = ident
            if rec.get("linkedin_url"):
                self.by_li[normalise_linkedin(rec["linkedin_url"])] = ident

    @staticmethod
    def _answer(ident):
        return {"status": 200, "ok": True, "identities": [ident] if ident else [], "remaining": None,
                "limit": None, "error": ""}

    def call(self, endpoint, payload):
        if "email" in payload:
            return self._answer(self.by_email.get(normalise_email(payload["email"])))
        if "phone" in payload:
            return self._answer(self.by_phone.get(str(payload["phone"])))
        return self._answer(None)

    def lookup_linkedin(self, url):
        return self._answer(self.by_li.get(normalise_linkedin(url)))


def _files_stage(job_id, settings, store, df, files_factory):
    """Upload (or resume) the file at Datamoon, wait for it, and return a FilesResultClient for the rows."""
    client = files_factory(settings.datamoon_api_key)
    rel = "datamoon/file.json"
    if store.exists(job_id, rel):                       # resumed after a restart: do not upload twice
        file_id = store.read_json(job_id, rel)["id"]
    else:
        cols = {c: MATCH_KEYS[c] for c in df.columns if c in MATCH_KEYS}
        if not cols:
            raise UserError("None of the columns could be sent to Datamoon. Check the column names.")
        csv_bytes = df[list(cols)].to_csv(index=False).encode("utf-8")
        file_id = client.upload(csv_bytes, name=f"PMG {job_id[:8]}", columns=cols)
        store.write_json(job_id, rel, {"id": file_id, "rows": len(df),
                                       "uploaded_at": datetime.now(timezone.utc).isoformat()})

    def on_status(state, _st):
        _status(store, job_id, "running", "datamoon", 25,
                f"Datamoon is enriching the file in the background (status: {state}). "
                "This can take a long time for big files; the results stay available for 48 hours.",
                {"rows_in": len(df)})

    st = client.wait(file_id, on_status=on_status, poll_sec=settings.files_poll_sec,
                     max_wait_sec=settings.files_max_wait_min * 60)
    url = ((st.get("result") or {}).get("download_url") or "")
    if not url:
        raise FilesApiError("Datamoon finished the file but returned no result link.")
    rows = result_rows(client.download(url))
    if len(rows) != len(df):
        raise FilesApiError(f"Datamoon returned {len(rows)} rows for {len(df)} uploaded. The file was not used.")
    store.write_json(job_id, "datamoon/result_meta.json", {"file_id": file_id, "rows": len(rows),
                                                             "fields": sorted({k for r in rows[:50] for k in r})})
    return FilesResultClient(df.to_dict(orient="records"), rows, set(df.columns)), client


def run_job(job_id: str, settings, store, cache, client_factory=None, qc_fn=None, files_factory=None):
    client_factory = client_factory or DatamoonClient   # resolved at call time so tests can swap them
    files_factory = files_factory or FilesApiClient
    qc_fn = qc_fn or run_qc
    try:
        spec_text = store.read_bytes(job_id, "input/spec_text.txt").decode("utf-8")
        qc_on = bool(spec_text.strip())     # no specs saved = quality check switched off
        _status(store, job_id, "running", "prepare", 8, "Reading the file")
        raw = read_input(store, job_id)
        if len(raw) > settings.max_rows:
            raise UserError(f"The file has {len(raw)} rows; the limit is {settings.max_rows} per job.")
        df = normalise_frame(raw)
        records = df.to_dict(orient="records")
        n = len(records)
        if n == 0:
            raise UserError("The file has no usable rows.")
        _status(store, job_id, "running", "enrich", 15, f"{n} contacts ready", {"rows_in": n})

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        big = bool(settings.files_api_min_rows) and n >= settings.files_api_min_rows
        client = client_factory(settings.datamoon_api_key, cooldown_sec=settings.rate_cooldown_sec)
        if big:
            client, _files = _files_stage(job_id, settings, store, df, files_factory)

        def progress(done, total, counts):
            if done % 3 == 0 or done == total:
                _status(store, job_id, "running", "enrich", 15 + int(65 * done / total),
                        f"Enriched {done} of {total}", {"rows_in": total, **counts})

        li = None
        if big:
            li = LinkedInLookup()                      # delegates to client.lookup_linkedin (the Files result)
        elif settings.linkedin_endpoint and settings.linkedin_endpoint.lower() != "off":
            li = LinkedInLookup(settings.linkedin_endpoint,
                                [p.strip() for p in settings.linkedin_params.split(",") if p.strip()])
        results, counts = enrich_all(records, client, cache, now, job_id=job_id, on_progress=progress, linkedin=li)

        _status(store, job_id, "running", "publish", 82, "Running the quality check" if qc_on else "Building files", {"rows_in": n, **counts})
        out = build_outputs(
            records, results, qc_enabled=qc_on, store_raw_json=settings.include_raw_json,
            qc_fn=lambda rows: qc_fn(settings.qc_url, settings.qc_token, job_id, spec_text, TEMPLATE_COLUMNS, rows))
        for name, frame in out["frames"].items():
            store.write_bytes(job_id, f"outputs/{OUTPUT_FILES[name]}",
                              frame.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig"))
        note = out["qc_note"]
        if li is not None and li.disabled_reason:
            note = (li.disabled_reason + ". " + note).strip()
        if counts.get("no_lookup_key", 0) == n:
            note = ("None of the %d rows has an email, phone or LinkedIn URL that could be recognised, so nothing was "
                    "sent to Datamoon. Check the column names (for example 'Email', 'Phone', 'LinkedIn'). %s" % (n, note)).strip()
        elif counts.get("no_lookup_key", 0):
            note = ("%d of %d rows had no email or phone and were not looked up. %s" % (counts["no_lookup_key"], n, note)).strip()
        _status(store, job_id, "complete", "publish", 100, note, {"rows_in": n, **counts, **out["counts"]})
    except UserError as e:
        _status(store, job_id, "failed", "prepare", 0, str(e))
    except FilesApiError as e:
        log.warning("job %s Datamoon file step failed: %s", job_id, e)
        _status(store, job_id, "failed", "datamoon", 0, str(e))
    except StopJob as e:
        _status(store, job_id, "failed", "enrich", 0, str(e))
    except Exception:  # never show internals on the page
        log.exception("job %s failed", job_id)
        _status(store, job_id, "failed", "error", 0, "Something went wrong while processing. Please try again.")
