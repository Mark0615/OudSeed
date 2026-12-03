"""Tests for storing a Meta system-user token (offline, no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from scripts.set_meta_system_token import (
    apply,
    expiry_from_info,
    list_accessible_accounts,
    normalize_account_id,
    plan,
)

from src.storage.crypto import encrypt_secret
from src.storage.db import build_session_factory, create_all, create_db_engine
from src.storage.models import PlatformConnection, User, Workspace
from src.storage.repository import NEVER_EXPIRES, read_connection_token
from src.sync.refresh_tokens import renew_meta_tokens

KEY = "8Zc1x0K4jH0nJ8xO2h1qk7yYyq5r5X2Yh1kQ0V9m3nM="


@pytest.fixture()
def session(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path/'t.db'}")
    create_all(engine)
    with build_session_factory(engine)() as s:
        s.add(User(id="u1", google_sub="sub-1", email="u1@example.com"))
        s.add(Workspace(id="w1", name="W1", owner_user_id="u1"))
        s.add(Workspace(id="w2", name="W2", owner_user_id="u1"))
        s.flush()
        yield s


def _add(session, account_id, status, workspace_id="w1"):
    c = PlatformConnection(
        workspace_id=workspace_id,
        platform="meta_ads",
        external_account_id=account_id,
        account_name=f"Name {account_id}",
        status=status,
        encrypted_token=encrypt_secret("oauth_tok", key=KEY),
        token_expires_at=datetime(2026, 11, 2, tzinfo=UTC),
    )
    session.add(c)
    session.flush()
    return c


def test_normalize_account_id():
    assert normalize_account_id("act_123") == "act_123"
    assert normalize_account_id("123") == "act_123"


def test_list_accessible_accounts_follows_paging():
    pages = {
        "first": {"data": [{"id": "act_1", "name": "A"}], "paging": {"next": "https://next"}},
        "https://next": {"data": [{"id": "act_2", "name": "B"}]},
    }

    def fake_get(url, params=None, timeout=None):
        key = "first" if params else url
        return httpx.Response(200, json=pages[key], request=httpx.Request("GET", url))

    assert list_accessible_accounts("tok", get=fake_get) == {"act_1": "A", "act_2": "B"}


def test_expiry_from_info_maps_zero_to_never():
    assert expiry_from_info({"expires_at": 0}) == NEVER_EXPIRES
    ts = int(datetime(2027, 2, 1, tzinfo=UTC).timestamp())
    assert expiry_from_info({"expires_at": ts}) == datetime(2027, 2, 1, tzinfo=UTC)


def test_plan_splits_covered_and_uncovered_active(session):
    active_ok = _add(session, "act_1", "active")
    paused_ok = _add(session, "act_2", "paused")
    active_missing = _add(session, "act_3", "active")
    _add(session, "act_4", "paused")  # not readable, not selected: ignored

    covered, uncovered = plan(session, {"act_1": "A", "act_2": "B"})

    assert {c.id for c in covered} == {active_ok.id, paused_ok.id}
    assert [c.id for c in uncovered] == [active_missing.id]


def test_plan_refuses_ambiguous_workspaces(session):
    _add(session, "act_1", "active", workspace_id="w1")
    _add(session, "act_1", "active", workspace_id="w2")
    with pytest.raises(SystemExit):
        plan(session, {"act_1": "A"})
    covered, _ = plan(session, {"act_1": "A"}, workspace_id="w2")
    assert [c.workspace_id for c in covered] == ["w2"]


def test_apply_stores_token_keeps_selection_and_revives_needs_reconnect(session):
    active = _add(session, "act_1", "active")
    paused = _add(session, "act_2", "paused")
    dead = _add(session, "act_3", "needs_reconnect")

    apply([active, paused, dead], token="sys_tok", key=KEY, expires_at=NEVER_EXPIRES)

    assert (active.status, paused.status, dead.status) == ("active", "paused", "paused")
    for c in (active, paused, dead):
        assert read_connection_token(c, key=KEY) == "sys_tok"
        assert c.token_expires_at.year == 9999


def test_renewal_job_skips_never_expiring_tokens(session):
    c = _add(session, "act_1", "active")
    apply([c], token="sys_tok", key=KEY, expires_at=NEVER_EXPIRES)

    def renew(token):  # pragma: no cover - must not be called
        raise AssertionError("a permanent token must not be renewed")

    now = datetime(2026, 12, 3, tzinfo=UTC)
    assert renew_meta_tokens(session, renew=renew, now=now, encryption_key=KEY) == []
    assert c.status == "active"
    assert c.token_expires_at > now + timedelta(days=365)
