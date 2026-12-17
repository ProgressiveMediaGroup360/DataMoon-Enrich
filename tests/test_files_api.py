"""Datamoon Files API path: big files go through the batch API; small files keep the per-row lookups."""
import io
import json
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from app import worker
from app.cache import EnrichmentCache
from app.store import JobStore
from core.files_api import FilesApiClient, FilesApiError

IN_CSV = (b"First Name,Last Name,Work Email,LinkedIn\n"
          b"jane,doe,jane@acme.com,https://www.linkedin.com/in/jane-doe/\n"
          b"bob,nobody,bob@x.com,\n"
          b"carl,ivy,,https://www.linkedin.com/in/carl-ivy/\n")


def settings(tmp_path, min_rows=2):
    return SimpleNamespace(datamoon_api_key="DM-KEY", rate_cooldown_sec=0, max_rows=10000,
                           files_api_min_rows=min_rows, files_poll_sec=0, files_max_wait_min=5,
                           qc_url="", qc_token="", include_raw_json=False, linkedin_endpoint="off",
                           linkedin_params="", datamoon_api_key_unused=None)


def job(tmp_path, csv=IN_CSV):
    store = JobStore(tmp_path)
    cache = EnrichmentCache(tmp_path)
    jid = "11111111-2222-4333-8444-555555555555"
    store.write_bytes(jid, "input/raw_upload.csv", csv)
    store.write_bytes(jid, "input/spec_text.txt", b"")          # no specs: quality check off
    return store, cache, jid


OUT = pd.DataFrame([
    {"email": "jane@acme.com", "first_name": "jane", "last_name": "doe", "linkedin_url": "https://www.linkedin.com/in/jane-doe/",
     "phone": "", "matched_on": "email", "tier": "1", "confidence": "high", "match_reason": "",
     "FIRST_NAME": "Jane", "LAST_NAME": "Doe", "WORK_EMAIL": "jane@acme.com", "JOB_TITLE": "VP Sales",
     "COMPANY_NAME": "Acme", "LINKEDIN_URL": "https://linkedin.com/in/jane-doe"},
    {"email": "bob@x.com", "first_name": "bob", "last_name": "nobody", "linkedin_url": "", "phone": "",
     "matched_on": "", "tier": "", "confidence": "", "match_reason": "no_match"},
    {"email": "", "first_name": "carl", "last_name": "ivy", "linkedin_url": "https://www.linkedin.com/in/carl-ivy/", "phone": "",
     "matched_on": "linkedin", "tier": "1", "confidence": "high", "match_reason": "",
     "FIRST_NAME": "Carl", "LAST_NAME": "Ivy", "WORK_EMAIL": "carl@globex.com", "JOB_TITLE": "CFO",
     "COMPANY_NAME": "Globex", "LINKEDIN_URL": "https://linkedin.com/in/carl-ivy"},
]).to_csv(index=False).encode("utf-8")


class FakeFiles:
    def __init__(self, states=("done",), out=OUT, fail=None):
        self.uploads, self.starts, self.states, self.out, self.fail = [], [], list(states), out, fail

    def upload(self, csv_bytes, name, columns):
        self.uploads.append((csv_bytes.decode(), columns))
        return "F1"

    def wait(self, file_id, on_status=None, poll_sec=0, max_wait_sec=0):
        if self.fail:
            raise FilesApiError(self.fail)
        for st in self.states:
            if on_status:
                on_status(st, {})
        return {"status": "done", "result": {"download_url": "https://files.example/out.csv"}}

    def download(self, url):
        return self.out


class NoLookupDatamoon:
    """Per-row client: must NOT be used on the Files API path."""
    calls = []

    def __init__(self, key, cooldown_sec=0):
        pass

    def call(self, endpoint, payload):
        NoLookupDatamoon.calls.append(endpoint)
        return {"status": 200, "ok": True, "identities": [], "remaining": None, "limit": None, "error": ""}

    def lookup_linkedin(self, url):
        NoLookupDatamoon.calls.append("li")
        return {"status": 200, "ok": True, "identities": [], "remaining": None, "limit": None, "error": ""}


def run(tmp_path, files, min_rows=2, csv=IN_CSV):
    NoLookupDatamoon.calls = []
    store, cache, jid = job(tmp_path, csv)
    worker.run_job(jid, settings(tmp_path, min_rows), store, cache,
                   client_factory=NoLookupDatamoon, qc_fn=None, files_factory=lambda key: files)
    return store, jid, json.loads(store.read_bytes(jid, "status.json"))


def test_big_file_goes_through_files_api_and_fills_template(tmp_path):
    files = FakeFiles()
    store, jid, st = run(tmp_path, files)
    assert st["status"] == "complete", st
    assert len(files.uploads) == 1
    csv_sent, cols = files.uploads[0]
    assert cols["email"] == "email" and cols["linkedin_url"] == "linkedin"   # match keys sent to Datamoon
    assert NoLookupDatamoon.calls == []                       # nothing was looked up row by row
    t = pd.read_csv(io.BytesIO(store.read_bytes(jid, "outputs/template.csv")), dtype=str, keep_default_na=False)
    jane = t[t["Email"] == "jane@acme.com"].iloc[0]
    assert jane["Job Title"] == "VP Sales"
    assert "carl@globex.com" in set(t["Email"])               # LinkedIn-only row filled from the Files result
    assert store.exists(jid, "datamoon/result_meta.json")


def test_small_file_keeps_per_row_lookups(tmp_path):
    files = FakeFiles()
    store, jid, st = run(tmp_path, files, min_rows=50)
    assert st["status"] == "complete"
    assert files.uploads == []                                # not sent to the Files API
    assert NoLookupDatamoon.calls                             # per-row path used


def test_datamoon_failure_is_shown_plainly(tmp_path):
    store, jid, st = run(tmp_path, FakeFiles(fail="Datamoon could not finish the file (status: failed)."))
    assert st["status"] == "failed" and st["stage"] == "datamoon"
    assert "could not finish" in st["message"]


def test_restart_resumes_without_uploading_twice(tmp_path):
    files = FakeFiles()
    store, cache, jid = job(tmp_path)
    store.write_json(jid, "datamoon/file.json", {"id": "F0", "rows": 3})
    worker.run_job(jid, settings(tmp_path), store, cache, client_factory=NoLookupDatamoon,
                   qc_fn=None, files_factory=lambda key: files)
    assert files.uploads == []                                # already with Datamoon: no second upload
    assert json.loads(store.read_bytes(jid, "status.json"))["status"] == "complete"


def test_row_count_mismatch_is_refused(tmp_path):
    short = OUT.split(b"\n", 2)[0] + b"\n" + OUT.split(b"\n", 2)[1] + b"\n"
    store, jid, st = run(tmp_path, FakeFiles(out=short))
    assert st["status"] == "failed" and "returned 1 rows" in st["message"]


class Resp:
    def __init__(self, code, body=None, content=b""):
        self.status_code, self._body, self.content, self.headers = code, body or {}, content, {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, gets):
        self.posts, self.gets, self._gets = [], [], list(gets)

    def post(self, url, **kw):
        self.posts.append((url, kw))
        if url.endswith("/enrichment/files"):
            return Resp(202, {"id": "F7"})
        return Resp(200, {"success": True})

    def get(self, url, **kw):
        self.gets.append((url, kw))
        return self._gets.pop(0)


def test_client_sends_columns_and_key_header_and_waits_for_done():
    sess = FakeSession([Resp(200, {"status": "previewing"}), Resp(200, {"status": "ready"}),
                        Resp(200, {"status": "running"}), Resp(200, {"status": "done", "result": {"download_url": "u"}})])
    c = FilesApiClient("KEY", session=sess, sleep=lambda s: None)
    fid = c.upload(b"email\na@b.com\n", "t", {"Work Email": "email", "LinkedIn": "linkedin"})
    assert fid == "F7"
    url, kw = sess.posts[0]
    assert kw["headers"] == {"X-Api-Key": "KEY"}
    assert kw["data"]["columns[Work Email]"] == "email" and kw["data"]["columns[LinkedIn]"] == "linkedin"
    seen = []
    st = c.wait("F7", on_status=lambda s, _: seen.append(s), poll_sec=0, max_wait_sec=60)
    assert st["status"] == "done" and seen == ["previewing", "ready", "running", "done"]
    start_url, start_kw = sess.posts[1]
    assert start_url.endswith("/enrichment/files/F7/start")


def test_client_stops_on_failed_status():
    sess = FakeSession([Resp(200, {"status": "failed", "message": "bad file"})])
    with pytest.raises(FilesApiError, match="bad file"):
        FilesApiClient("KEY", session=sess, sleep=lambda s: None).wait("F7", poll_sec=0)
