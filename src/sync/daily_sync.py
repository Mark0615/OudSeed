"""Daily auto-sync of every workspace's selected ad accounts into BigQuery.

The automatic counterpart of the dashboard's "Run first sync" button: run this
once a day (Cloud Scheduler → Cloud Run Job) and it refreshes each workspace's
**active** connections (the accounts the user selected) for a recent window,
then refreshes the reporting marts/views once so Data Studio + the AI report see
the new data.

Run locally:  ``python -m src.sync.daily_sync``

It reuses :func:`src.web.first_sync.run_first_sync` (same raw + unified writes,
same chunking/retry), so the daily refresh is identical to the on-demand button.
Each workspace is isolated: one failing does not abort the others. Logs are
secret-free and never include workspace/account identifiers.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from dotenv import load_dotenv
from sqlalchemy.orm import Session

from src.connectors.google_ads import GoogleAdsConnector
from src.connectors.meta_ads import MetaAdsConnector
from src.destinations.bigquery import BigQueryDestination
from src.main import _redacted_identifier, refresh_reporting_marts
from src.notifications.email_delivery import SMTPEmailSender, load_smtp_email_config_from_env
from src.storage.db import build_session_factory, create_db_engine, session_scope
from src.storage.repository import (
    bind_connections_to_client,
    get_or_create_default_client,
    get_workspace_owner_email,
    list_all_workspaces,
    list_connections,
)
from src.utils.date_utils import get_default_sync_range
from src.web.config import WebSettings, load_web_settings
from src.web.first_sync import FirstSyncResult, run_first_sync

# Re-pull the last few days each run (not just yesterday) so late-attributed
# conversions and platform restatements get corrected — replace_date_range
# overwrites the whole window, so re-pulling is safe and self-healing.
DEFAULT_LOOKBACK_DAYS = 3

# Account errors are echoed to the log so a partial failure is visible; cap the
# provider message so a long API payload can't flood Cloud Logging.
MAX_LOGGED_ERROR_CHARS = 200

ConnectorFactory = Callable[[str], object]
# (recipient, subject, body) -> None
Notifier = Callable[[str, str, str], None]

PLATFORM_LABELS = {"meta_ads": "Meta", "google_ads": "Google Ads"}


@dataclass(frozen=True)
class AccountFailure:
    """One account that failed to sync, for logging and the run summary."""

    platform: str
    account_id: str
    error: str
    account_name: str = ""


@dataclass(frozen=True)
class WorkspaceSyncResult:
    """Outcome of syncing one workspace's active accounts."""

    workspace_id: str
    attempted: int
    succeeded: int
    failed: int
    status: str  # "synced" | "skipped" (no active accounts) | "error"
    detail: str = ""
    failures: tuple[AccountFailure, ...] = field(default_factory=tuple)
    # Selected accounts whose token died ("platform: name"). The sync skips
    # them, so without this they vanish silently — Meta went dark for a month
    # (2026-11-02) while every run reported success.
    needs_reconnect: tuple[str, ...] = ()

    @property
    def needs_attention(self) -> bool:
        return bool(self.failures or self.needs_reconnect or self.status == "error")


def make_meta_factory() -> ConnectorFactory:
    """Build a Meta connector factory (token -> connector)."""
    return lambda token: MetaAdsConnector(access_token=token)


def make_google_factory(settings: WebSettings) -> ConnectorFactory:
    """Build a Google Ads connector factory from app settings (token = refresh token)."""

    def factory(token: str) -> GoogleAdsConnector:
        return GoogleAdsConnector(
            developer_token=settings.google_ads_developer_token,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            refresh_token=token,
            login_customer_id=settings.google_ads_login_customer_id or None,
        )

    return factory


def sync_all_workspaces(
    session: Session,
    *,
    destination: BigQueryDestination,
    meta_connector_factory: ConnectorFactory,
    google_connector_factory: ConnectorFactory,
    start_date: str,
    end_date: str,
    encryption_key: str | None = None,
    run_sync: Callable[..., FirstSyncResult] = run_first_sync,
) -> list[WorkspaceSyncResult]:
    """Sync every workspace's active connections, isolating per-workspace failures."""
    results: list[WorkspaceSyncResult] = []
    for workspace in list_all_workspaces(session):
        try:
            connections = list_connections(session, workspace.id)
            active = [c for c in connections if c.status == "active"]
            needs_reconnect = tuple(
                f"{PLATFORM_LABELS.get(c.platform, c.platform)}: "
                f"{c.account_name or _redacted_identifier(c.external_account_id)}"
                for c in connections
                if c.status == "needs_reconnect"
            )
            if not active:
                results.append(
                    WorkspaceSyncResult(
                        workspace.id, 0, 0, 0, "skipped", needs_reconnect=needs_reconnect
                    )
                )
                continue

            client = get_or_create_default_client(session, workspace)
            bind_connections_to_client(session, client=client, connections=active)
            outcome = run_sync(
                connections=active,
                destination=destination,
                workspace_id=workspace.id,
                client_id=client.client_key,
                start_date=start_date,
                end_date=end_date,
                meta_connector_factory=meta_connector_factory,
                google_connector_factory=google_connector_factory,
                token_key=encryption_key,
            )
            names = {c.external_account_id: c.account_name or "" for c in active}
            failures = tuple(
                AccountFailure(
                    r.platform,
                    r.account_id,
                    (r.error or "")[:MAX_LOGGED_ERROR_CHARS],
                    names.get(r.account_id, ""),
                )
                for r in outcome.failed
            )
            # A failing account is the signal this job exists to surface — an
            # expired token here once went unnoticed for weeks because the run
            # still reported success. Log every failure individually.
            for failure in failures:
                print(
                    f"event=daily_sync_account_failed platform={failure.platform} "
                    f"account_id={_redacted_identifier(failure.account_id)} "
                    f"error={failure.error}",
                    flush=True,
                )
            results.append(
                WorkspaceSyncResult(
                    workspace.id,
                    outcome.attempted,
                    len(outcome.succeeded),
                    len(outcome.failed),
                    "synced",
                    failures=failures,
                    needs_reconnect=needs_reconnect,
                )
            )
        except Exception as exc:
            # One workspace failing must not stop the rest.
            results.append(
                WorkspaceSyncResult(workspace.id, 0, 0, 0, "error", type(exc).__name__)
            )
    return results


ALERT_SUBJECT = "OudSeed｜廣告資料同步異常，需要處理"


def _alert_body(result: WorkspaceSyncResult, *, window: str, app_base_url: str) -> str:
    """Plain-text alert telling the owner what broke and what to do."""
    lines = [f"今天的每日同步（資料區間 {window}）有帳號沒有更新到資料：", ""]
    if result.needs_reconnect:
        lines += [
            "【需要重新授權】這些帳號的授權已失效，同步已暫停：",
            *(f"  • {name}" for name in result.needs_reconnect),
            "  → 到 OudSeed 網站的 Connections，按該平台卡片上的「Reconnect」重新授權即可恢復。",
            "",
        ]
    if result.failures:
        lines.append("【同步失敗】這些帳號今天抓資料失敗：")
        for f in result.failures:
            label = PLATFORM_LABELS.get(f.platform, f.platform)
            name = f.account_name or _redacted_identifier(f.account_id)
            lines.append(f"  • {label}: {name} — {f.error[:120]}")
        lines += ["  → 若錯誤和授權/token 有關，請重新授權；其他錯誤明天會自動重試。", ""]
    if result.status == "error":
        lines += [f"【整個工作區同步失敗】{result.detail or '未知錯誤'}，明天會自動重試。", ""]
    if app_base_url:
        lines += [f"OudSeed：{app_base_url.rstrip('/')}/", ""]
    lines += ["問題解決前，每天同步後都會再寄一次這封信。", "", "-- ", "OudSeed"]
    return "\n".join(lines)


def send_sync_alerts(
    results: list[WorkspaceSyncResult],
    *,
    session: Session,
    send: Notifier,
    window: str,
    app_base_url: str = "",
) -> int:
    """Email each affected workspace owner. Best-effort; returns emails sent."""
    sent = 0
    for result in results:
        if not result.needs_attention:
            continue
        recipient = get_workspace_owner_email(session, result.workspace_id)
        if not recipient:
            print("event=daily_sync_alert_skipped reason=no_owner_email", flush=True)
            continue
        try:
            send(recipient, ALERT_SUBJECT, _alert_body(result, window=window, app_base_url=app_base_url))
        except Exception as exc:  # noqa: BLE001 - log the type only, never secrets
            print(f"event=daily_sync_alert_failed error={type(exc).__name__}", flush=True)
            continue
        sent += 1
    return sent


def _build_notifier() -> Notifier:
    """SMTP-backed notifier, or a logged no-op when mail isn't configured."""
    try:
        sender = SMTPEmailSender(load_smtp_email_config_from_env())
    except ValueError as exc:
        print(f"event=daily_sync_alert_unconfigured error={exc}", flush=True)
        return lambda recipient, subject, body: None
    return lambda recipient, subject, body: sender.send(
        recipient=recipient, subject=subject, body=body
    )


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def main() -> None:
    """Sync all workspaces' active accounts, then refresh reporting marts once."""
    load_dotenv()
    project_id = _required_env("GCP_PROJECT_ID")
    dataset_id = _required_env("BIGQUERY_DATASET")
    lookback_days = _int_env("DAILY_SYNC_LOOKBACK_DAYS", DEFAULT_LOOKBACK_DAYS)

    settings = load_web_settings()
    destination = BigQueryDestination(project_id=project_id, dataset_id=dataset_id)
    start_date, end_date = get_default_sync_range(
        days_back=lookback_days, timezone="Asia/Taipei"
    )

    engine = create_db_engine()
    session_factory = build_session_factory(engine)
    with session_scope(session_factory) as session:
        results = sync_all_workspaces(
            session,
            destination=destination,
            meta_connector_factory=make_meta_factory(),
            google_connector_factory=make_google_factory(settings),
            start_date=start_date,
            end_date=end_date,
            encryption_key=os.getenv("TOKEN_ENCRYPTION_KEY"),
        )
        alerts_sent = 0
        if any(r.needs_attention for r in results):
            alerts_sent = send_sync_alerts(
                results,
                session=session,
                send=_build_notifier(),
                window=f"{start_date}..{end_date}",
                app_base_url=os.getenv("APP_BASE_URL", ""),
            )

    any_succeeded = any(r.succeeded for r in results)
    # Refresh the reporting marts/views once after data lands — best-effort so a
    # refresh failure doesn't mask an otherwise successful sync.
    refresh_status = "skipped"
    if any_succeeded:
        try:
            refresh_reporting_marts(destination=destination)
            refresh_status = "ok"
        except Exception as exc:  # noqa: BLE001 - log type only, never secrets
            refresh_status = f"failed:{type(exc).__name__}"

    synced = sum(1 for r in results if r.status == "synced")
    skipped = sum(1 for r in results if r.status == "skipped")
    errored = sum(1 for r in results if r.status == "error")
    accounts = sum(r.succeeded for r in results)
    accounts_failed = sum(r.failed for r in results)
    needing_reconnect = sum(len(r.needs_reconnect) for r in results)
    print(
        "daily_sync_done=true "
        f"workspaces={len(results)} synced={synced} skipped={skipped} "
        f"errored={errored} accounts_synced={accounts} "
        f"accounts_failed={accounts_failed} "
        f"accounts_needing_reconnect={needing_reconnect} alerts_sent={alerts_sent} "
        f"window={start_date}..{end_date} marts_refresh={refresh_status}"
    )

    # Exit non-zero so Cloud Run marks the execution failed and the problem is
    # visible. Without this a run where every ad account failed still looked
    # green, which is how an expired Meta token stayed unnoticed for weeks.
    if accounts_failed or errored or needing_reconnect:
        sys.exit(1)


if __name__ == "__main__":
    main()
