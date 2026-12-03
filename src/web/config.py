"""Web app settings sourced from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass

from src.web import ad_oauth


def _bool_env(name: str, *, default: bool) -> bool:
    """Read a boolean env var ("1/true/yes/on" → True); fall back to default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class WebSettings:
    """Runtime settings for the FastAPI app."""

    google_client_id: str
    google_client_secret: str
    google_redirect_uri: str
    session_secret: str
    # Mark the session cookie Secure (HTTPS-only). True in production (Cloud Run
    # serves HTTPS); must stay False for local http://localhost so the cookie is
    # still sent.
    session_cookie_secure: bool
    app_base_url: str
    database_url: str
    # Ad-platform connect (Phase 3 slice 2)
    meta_app_id: str
    meta_app_secret: str
    meta_redirect_uri: str
    # "Facebook Login for Business" configuration id. Business-type Meta apps
    # authorize through a configuration instead of a scope list; empty = scopes.
    meta_login_config_id: str
    google_ads_redirect_uri: str
    google_ads_developer_token: str
    google_ads_api_version: str
    # Manager (MCC) customer id used as login-customer-id when querying client
    # accounts. Digits only; empty when not configured.
    google_ads_login_customer_id: str
    # BigQuery (for the onboarding data preview). Empty when not configured.
    bigquery_project: str
    bigquery_dataset: str


def load_web_settings() -> WebSettings:
    """Load web settings from the environment (with sensible local defaults)."""
    return WebSettings(
        google_client_id=os.getenv("GOOGLE_OAUTH_CLIENT_ID", ""),
        google_client_secret=os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", ""),
        google_redirect_uri=os.getenv(
            "GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8765/oauth/google/callback"
        ),
        # Falls back to a dev value so local runs/tests work; production must set it.
        session_secret=os.getenv("SESSION_SECRET", "dev-insecure-session-secret"),
        session_cookie_secure=_bool_env("SESSION_COOKIE_SECURE", default=False),
        app_base_url=os.getenv("APP_BASE_URL", "http://localhost:8765"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///.local/oudseed.db"),
        meta_app_id=os.getenv("META_APP_ID", ""),
        meta_app_secret=os.getenv("META_APP_SECRET", ""),
        meta_redirect_uri=os.getenv(
            "META_OAUTH_REDIRECT_URI", "http://localhost:8765/oauth/meta/callback"
        ),
        meta_login_config_id=os.getenv("META_LOGIN_CONFIG_ID", "").strip(),
        google_ads_redirect_uri=os.getenv(
            "GOOGLE_ADS_OAUTH_REDIRECT_URI", "http://localhost:8765/oauth/google-ads/callback"
        ),
        google_ads_developer_token=os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", ""),
        google_ads_api_version=os.getenv(
            "GOOGLE_ADS_API_VERSION", ad_oauth.GOOGLE_ADS_API_VERSION
        ),
        # Keep digits only ("123-456-7890" -> "1234567890"); blank if unset.
        google_ads_login_customer_id="".join(
            ch for ch in os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "") if ch.isdigit()
        ),
        bigquery_project=os.getenv("GCP_PROJECT_ID", ""),
        bigquery_dataset=os.getenv("BIGQUERY_DATASET", ""),
    )
