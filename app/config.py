import os
from pathlib import Path


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _data_dir() -> str:
    d = os.environ.get("DATA_DIR")
    if d:
        return d
    return "/data" if os.path.isdir("/data") and os.access("/data", os.W_OK) else str(Path.cwd() / "data")


class Settings:
    """All configuration comes from environment variables (set them in Railway)."""

    def __init__(self):
        # The page lives under /s/<ACCESS_TOKEN>/ - anyone with the link can use it, nobody else can find it.
        self.access_token = os.environ.get("ACCESS_TOKEN", "")
        self.datamoon_api_key = os.environ.get("DATAMOON_API_KEY", "")
        self.qc_url = os.environ.get("QC_WEBHOOK_URL", "")      # the n8n "Pre-QC (API)" webhook
        self.qc_token = os.environ.get("QC_WEBHOOK_TOKEN", "")
        self.data_dir = _data_dir()                              # mount a Railway volume here to keep results across deploys
        self.retention_days = _int("RETENTION_DAYS", 7)
        self.rate_cooldown_sec = _int("RATE_LIMIT_COOLDOWN_SEC", 60)  # pause when the Datamoon quota is nearly used
        self.max_rows = _int("MAX_ROWS_PER_JOB", 10000)
        self.max_upload_mb = _int("MAX_UPLOAD_MB", 20)
        self.max_jobs_per_hour = _int("MAX_JOBS_PER_HOUR", 20)   # whole service
        self.max_jobs_per_ip_hour = _int("MAX_JOBS_PER_IP_HOUR", 5)
        # LinkedIn lookup is not in Datamoon's published API; set DATAMOON_LINKEDIN_ENDPOINT=off to disable it.
        self.linkedin_endpoint = os.environ.get("DATAMOON_LINKEDIN_ENDPOINT", "enrichment/lookup").strip()
        self.linkedin_params = os.environ.get("DATAMOON_LINKEDIN_PARAMS", "linkedin_url,linkedin,linkedinUrl,url")
        # The raw Datamoon record contains modelled personal data (income, credit, devices, ...): off by default.
        self.include_raw_json = os.environ.get("INCLUDE_RAW_JSON", "0").strip().lower() in ("1", "true", "yes", "on")
        # Files over this many rows go through Datamoon's batch Files API (0 = never).
        self.files_api_min_rows = _int("FILES_API_MIN_ROWS", 300)
        self.files_poll_sec = _int("FILES_API_POLL_SEC", 30)
        self.files_max_wait_min = _int("FILES_API_MAX_WAIT_MIN", 720)    # results are kept for 48 hours
        self.workers = _int("WORKERS", 2)

    def problems(self):
        out = []
        if len(self.access_token) < 24:
            out.append("ACCESS_TOKEN must be set and at least 24 characters")
        if not self.datamoon_api_key:
            out.append("DATAMOON_API_KEY is not set")
        return out


settings = Settings()
