"""Store a Meta system-user token on the Meta connections it can read.

A user OAuth token dies after ~60 days unless the user logs in again, which is
how Meta sync silently stopped on 2026-11-02. A Business-Manager system-user
token can be generated with no expiry, so the daily sync keeps working without
anyone re-authorizing.

What it does:
  1. Reads the token from ``META_SYSTEM_USER_TOKEN`` or a hidden prompt (it is
     never printed, logged, or written anywhere in plain text).
  2. Validates it with Meta (debug_token) and lists the ad accounts it can read.
  3. Puts it, encrypted, on every Meta connection for those accounts, marked as
     never expiring so the renewal job leaves it alone. Each connection keeps
     its own selection status (active / paused); ``needs_reconnect`` becomes
     ``paused`` because the connection works again but was not chosen for sync.
  4. Warns about *active* connections the token cannot read — those still depend
     on the user OAuth token.

DRY-RUN by default; pass ``--apply`` to write. Output shows account names and
only the last 4 digits of ids.

Usage:
  .venv/bin/python scripts/set_meta_system_token.py            # check + plan
  .venv/bin/python scripts/set_meta_system_token.py --apply    # store it
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from src.storage.models import PlatformConnection  # noqa: E402
from src.storage.repository import NEVER_EXPIRES, store_connection_token  # noqa: E402

GRAPH = "https://graph.facebook.com/v21.0"
HttpGet = Callable[..., httpx.Response]


def normalize_account_id(value: str) -> str:
    """'act_123' / '123' -> 'act_123' (the form stored on connections)."""
    digits = re.sub(r"\D", "", str(value))
    return f"act_{digits}"


def _redact(value: str) -> str:
    text = str(value)
    return "REDACTED" if len(text) <= 4 else f"…{text[-4:]}"


def fetch_token_info(token: str, *, get: HttpGet = httpx.get) -> dict:
    resp = get(
        f"{GRAPH}/debug_token",
        params={"input_token": token, "access_token": token},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("data", {})


def list_accessible_accounts(token: str, *, get: HttpGet = httpx.get) -> dict[str, str]:
    """Return {act_id: name} for every ad account the token can read (all pages)."""
    accounts: dict[str, str] = {}
    url: str | None = f"{GRAPH}/me/adaccounts"
    params: dict | None = {"fields": "id,name", "limit": 200, "access_token": token}
    while url:
        resp = get(url, params=params, timeout=20)
        resp.raise_for_status()
        body = resp.json()
        for item in body.get("data", []):
            accounts[normalize_account_id(item.get("id", ""))] = item.get("name") or ""
        url = body.get("paging", {}).get("next")
        params = None  # the next URL already carries every query parameter
    return accounts


def expiry_from_info(info: dict) -> datetime:
    """NEVER_EXPIRES for a permanent token, else its real expiry."""
    expires_at = int(info.get("expires_at") or 0)
    return NEVER_EXPIRES if expires_at <= 0 else datetime.fromtimestamp(expires_at, UTC)


def plan(
    session: Session, accessible: dict[str, str], *, workspace_id: str | None = None
) -> tuple[list[PlatformConnection], list[PlatformConnection]]:
    """Return (connections to update, active connections the token cannot read)."""
    stmt = select(PlatformConnection).where(PlatformConnection.platform == "meta_ads")
    if workspace_id:
        stmt = stmt.where(PlatformConnection.workspace_id == workspace_id)
    connections = list(session.scalars(stmt))

    covered = [c for c in connections if normalize_account_id(c.external_account_id) in accessible]
    workspaces = {c.workspace_id for c in covered}
    if len(workspaces) > 1:
        raise SystemExit(
            f"These ad accounts are connected in {len(workspaces)} workspaces. "
            "Re-run with --workspace-id to choose which one gets this token."
        )
    uncovered_active = [
        c
        for c in connections
        if c.status == "active"
        and normalize_account_id(c.external_account_id) not in accessible
        and (not workspaces or c.workspace_id in workspaces)
    ]
    return covered, uncovered_active


def apply(
    connections: list[PlatformConnection], *, token: str, key: str | None, expires_at: datetime
) -> None:
    for connection in connections:
        store_connection_token(
            connection,
            secret=token,
            key=key,
            expires_at=expires_at,
            mark_active=False,  # keep the user's selection
        )
        if connection.status == "needs_reconnect":
            connection.status = "paused"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="store the token (default: dry-run)")
    parser.add_argument("--workspace-id", help="limit to one workspace")
    args = parser.parse_args()

    load_dotenv()
    token = os.getenv("META_SYSTEM_USER_TOKEN") or getpass.getpass(
        "Paste the Meta system-user token (input hidden): "
    )
    token = token.strip()
    if not token:
        print("No token given.", file=sys.stderr)
        return 2

    try:
        info = fetch_token_info(token)
        accessible = list_accessible_accounts(token)
    except httpx.HTTPError as exc:
        print(f"Meta rejected the token or was unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not info.get("is_valid"):
        print("Meta says this token is not valid.", file=sys.stderr)
        return 1

    expires_at = expiry_from_info(info)
    permanent = expires_at == NEVER_EXPIRES
    print(f"Token valid. Expires: {'never' if permanent else expires_at.date()}. "
          f"Ad accounts it can read: {len(accessible)}")
    if not permanent:
        print("WARNING: this token expires — regenerate it with expiry 'Never' for a hands-off setup.")

    from src.storage.db import build_session_factory, create_db_engine, session_scope

    with session_scope(build_session_factory(create_db_engine())) as session:
        covered, uncovered_active = plan(session, accessible, workspace_id=args.workspace_id)
        print(f"\nConnections that will use this token: {len(covered)}")
        for c in sorted(covered, key=lambda c: (c.status != "active", c.account_name or "")):
            print(f"  [{c.status}] {c.account_name or '(no name)'}  {_redact(c.external_account_id)}")
        if uncovered_active:
            print("\nWARNING: selected for sync but NOT readable by this token "
                  "(they keep the old OAuth token and will stop when it expires):")
            for c in uncovered_active:
                print(f"  {c.account_name or '(no name)'}  {_redact(c.external_account_id)}")

        if not args.apply:
            print("\nDRY-RUN: nothing written. Re-run with --apply to store the token.")
            session.rollback()
            return 0
        apply(covered, token=token, key=os.getenv("TOKEN_ENCRYPTION_KEY"), expires_at=expires_at)
    print(f"\nDone. Stored the token on {len(covered)} connection(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
