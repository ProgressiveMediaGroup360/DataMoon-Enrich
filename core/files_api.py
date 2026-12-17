"""Client for Datamoon's batch Enrichment Files API (documented Dec 2026).

Flow: upload a CSV (POST /enrichment/files) -> start it (POST /enrichment/files/{id}/start, reserves credits)
-> poll status (GET /enrichment/files/{id}) until "done" -> download the signed result.download_url.
Auth: X-Api-Key header. Files are deleted 48 hours after upload, so results must be fetched in time.
The API key is never logged.
"""
import csv
import io
import time

import requests

BASE_URL = "https://app.datamoon.com/api/v2"

# Our internal column name -> the match key Datamoon's upload expects in columns[<header>]
MATCH_KEYS = {"email": "email", "phone": "phone", "linkedin_url": "linkedin", "first_name": "first_name",
              "last_name": "last_name", "address_1": "address", "city": "city", "state": "state", "zip": "zip"}
OUTPUT_META = {"matched_on", "tier", "confidence", "match_reason"}


class FilesApiError(Exception):
    pass


class FilesApiClient:
    def __init__(self, api_key, session=None, base_url=BASE_URL, timeout=60, sleep=time.sleep):
        if not api_key:
            raise ValueError("Datamoon API key is required")
        self._key = api_key
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._sleep = sleep

    def _headers(self):
        return {"X-Api-Key": self._key}

    def upload(self, csv_bytes: bytes, name: str, columns: dict) -> str:
        """columns maps a CSV header to a match key, e.g. {"email": "email", "linkedin": "linkedin"}."""
        data = {"name": name[:120]}
        for header, key in columns.items():
            data[f"columns[{header}]"] = key
        try:
            r = self.session.post(f"{self.base_url}/enrichment/files", headers=self._headers(),
                                  data=data, files={"file": ("contacts.csv", csv_bytes, "text/csv")},
                                  timeout=self.timeout)
        except requests.RequestException as e:
            raise FilesApiError(f"Could not reach Datamoon to upload the file ({type(e).__name__})")
        body = _json(r)
        if r.status_code not in (200, 201, 202) or not body.get("id"):
            raise FilesApiError(_message(r, body, "upload"))
        return str(body["id"])

    def start(self, file_id: str, partial: bool = False) -> dict:
        params = {"partial": "true"} if partial else {}
        r = self.session.post(f"{self.base_url}/enrichment/files/{file_id}/start", headers=self._headers(),
                              params=params, timeout=self.timeout)
        body = _json(r)
        if r.status_code not in (200, 201, 202):
            raise FilesApiError(_message(r, body, "start"))
        return body

    def status(self, file_id: str) -> dict:
        r = self.session.get(f"{self.base_url}/enrichment/files/{file_id}", headers=self._headers(),
                             timeout=self.timeout)
        body = _json(r)
        if r.status_code != 200:
            raise FilesApiError(_message(r, body, "status"))
        return body

    def download(self, url: str) -> bytes:
        r = self.session.get(url, timeout=max(self.timeout, 120))   # signed link: no API key sent
        if r.status_code != 200:
            raise FilesApiError(f"Could not download the result (HTTP {r.status_code}). The link may have expired.")
        return r.content

    def wait(self, file_id: str, on_status=None, poll_sec: int = 30, max_wait_sec: int = 12 * 3600) -> dict:
        """Start when ready, then poll until done. Raises FilesApiError on failure or timeout."""
        started, waited = False, 0
        while True:
            st = self.status(file_id)
            state = str(st.get("status", ""))
            if on_status:
                on_status(state, st)
            if state == "done":
                return st
            if state in ("failed", "expired"):
                raise FilesApiError(f"Datamoon could not finish the file (status: {state}). "
                                    f"{st.get('error') or st.get('message') or ''}".strip())
            if state == "ready" and not started:
                self.start(file_id)
                started = True
            if waited >= max_wait_sec:
                raise FilesApiError("Datamoon is still working on the file after the maximum wait. "
                                    "Its results stay available for 48 hours after upload.")
            self._sleep(poll_sec)
            waited += poll_sec


def result_rows(csv_bytes: bytes) -> list:
    text = csv_bytes.decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(text)))


def _json(r):
    try:
        return r.json()
    except ValueError:
        return {}


def _message(r, body, step):
    msg = body.get("message") or body.get("error") or body.get("reason") or ""
    return f"Datamoon rejected the file at the {step} step (HTTP {r.status_code}){': ' + str(msg)[:200] if msg else ''}"
