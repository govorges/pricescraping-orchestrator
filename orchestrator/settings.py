"""Environment-driven configuration for the orchestrator process.

Mirrors the style of ``pricescraping-worker``'s ``worker/settings.py``: a single
pydantic-settings model, parsed once via :func:`get_settings`.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ---- Persistence ----
    database_url: str = "sqlite:///./_local/orchestrator.db"

    # ---- Queue (must line up with the worker) ----
    redis_url: str = "redis://localhost:6379/0"
    job_stream: str = "scrape.jobs"
    consumer_group: str = "workers"
    deadletter_stream: str = "scrape.jobs.deadletter"

    # ---- Result ingest ----
    ingest_token: str = "dev-token"
    ingest_path: str = "/api/v1/ingest/scrape-results"

    # ---- Scheduler ----
    scheduler_enabled: bool = True
    reconcile_interval_s: int = 30
    # Delete runs and their listings after this many days; 0 keeps everything. Tracked
    # listings and their price history are never deleted.
    retention_days: int = Field(default=0, ge=0)

    # ---- Autoscaling ----
    autoscale_enabled: bool = False
    autoscale_per_replica_target: int = 10
    autoscale_min_replicas: int = 0
    autoscale_max_replicas: int = 10

    # ---- Node provisioning ----
    provider: Literal["local", "portainer", "salad"] = "local"
    worker_image: str = "pricescraping-worker:latest"
    worker_network: str = "pricescraping_default"
    worker_env_redis_url: str = "redis://redis:6379/0"
    worker_env_orchestrator_base_url: str = "http://orchestrator:8000"
    # how long newly started workers get to report in before the panel says they have not
    provision_report_timeout_s: int = Field(default=180, ge=0)

    # ---- Portainer ----
    portainer_url: str = ""
    portainer_api_key: str = ""
    portainer_environments: str = ""  # comma-separated names or ids; blank = all it can see
    portainer_verify_tls: bool = True

    # ---- Vendors asked through their API ----
    # how often runs of API vendors waiting in the database are picked up and carried out
    api_poll_interval_s: int = Field(default=3, ge=1)
    api_timeout_s: float = Field(default=15, gt=0)  # per request

    # ---- SaladCloud ----
    salad_base_url: str = "https://api.salad.com/api/public"
    salad_api_key: str = ""
    salad_org: str = ""
    salad_project: str = ""
    salad_container_group_prefix: str = "pricescraping-worker"

    # ---- Alerts ----
    alert_webhook_url: str = ""
    alert_min_severity: Literal["low", "med", "high"] = "high"
    public_url: str = ""  # where people open the panel; used for links in alerts

    # ---- Review by Claude ----
    # off: Claude never looks. suggest: it records a decision for each thing that needs a look
    # and a person carries it out with one press. apply: it also carries out the decisions it
    # is sure of, for the actions listed below.
    review_mode: Literal["off", "suggest", "apply"] = "suggest"
    review_model: str = "claude-opus-5-6"
    review_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # comma-separated action names Claude may carry out itself in apply mode. Never "discard",
    # which cannot be undone, whatever is written here.
    review_apply_actions: str = "dismiss,confirm,hide_listing,exclude_run,include_run,rerun,retry"
    review_interval_min: int = Field(default=30, ge=0)  # 0 = only when asked
    review_max_items: int = Field(default=25, ge=1)  # per pass
    review_recheck_hours: int = Field(default=24, ge=1)  # look again at what is still open after this long
    # a second way in: another Claude (Claude Code, say) reads /api/review and posts decisions,
    # with this as its bearer token. Blank means the panel's own sign-in guards it.
    review_token: str = ""

    # ---- Panel access ----
    panel_username: str = "admin"
    panel_password: str = ""  # blank = no sign-in

    # ---- Process ----
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    secret_key: str = Field(default="dev-secret")

    def worker_base_env(self) -> dict[str, str]:
        """Environment every orchestrator-started worker node inherits."""
        return {
            "REDIS_URL": self.worker_env_redis_url,
            "JOB_STREAM": self.job_stream,
            "CONSUMER_GROUP": self.consumer_group,
            "DEADLETTER_STREAM": self.deadletter_stream,
            "ORCHESTRATOR_BASE_URL": self.worker_env_orchestrator_base_url,
            "ORCHESTRATOR_TOKEN": self.ingest_token,
            "INGEST_PATH": self.ingest_path,
        }


_settings: Settings | None = None


def get_settings() -> Settings:
    """Process-wide singleton so the environment is parsed once."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def mask_url_password(url: str) -> str:
    """``scheme://user:secret@host`` -> ``scheme://user:***@host``, for showing on a page."""
    return re.sub(r"(://[^:/@]*):[^@/]*@", r"\1:***@", url)


def reset_settings_cache() -> None:
    """Test hook: drop the cached singleton so the next call re-reads the env."""
    global _settings
    _settings = None
