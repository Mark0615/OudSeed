"""Regression tests: a re-authorized Meta token must not keep a stale expiry."""

from __future__ import annotations

import time
from datetime import UTC, datetime

import httpx

from src.storage.models import PlatformConnection
from src.storage.repository import store_connection_token

KEY = "8Zc1x0K4jH0nJ8xO2h1qk7yYyq5r5X2Yh1kQ0V9m3nM="


def test_new_token_with_unknown_expiry_clears_the_old_deadline():
    c = PlatformConnection(
        workspace_id="w1",
        platform="meta_ads",
        external_account_id="act_1",
        status="active",
        token_expires_at=datetime(2026, 11, 2, tzinfo=UTC),
    )
    store_connection_token(c, secret="new", key=KEY, expires_at=None, mark_active=False)
    assert c.token_expires_at is None


def test_meta_exchange_reads_expiry_from_debug_token_when_omitted(monkeypatch):
    from src.web import ad_oauth

    expires_at = int(time.time()) + 60 * 24 * 3600

    def fake_get(url, params=None, timeout=None):
        if url == ad_oauth.META_DEBUG_TOKEN_ENDPOINT:
            assert params["access_token"] == "app|secret"  # app token, not the user's
            body = {"data": {"expires_at": expires_at, "is_valid": True}}
        else:
            body = {"access_token": "long", "token_type": "bearer"}  # no expires_in
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(ad_oauth.httpx, "get", fake_get)
    client = ad_oauth.MetaAdsOAuthClient("app", "secret", "uri")
    token, expires_in = client._exchange_for_long_lived("short")

    assert token == "long"
    assert 59 * 24 * 3600 < expires_in <= 60 * 24 * 3600


def test_meta_exchange_tolerates_debug_token_failure(monkeypatch):
    from src.web import ad_oauth

    def fake_get(url, params=None, timeout=None):
        if url == ad_oauth.META_DEBUG_TOKEN_ENDPOINT:
            return httpx.Response(500, json={}, request=httpx.Request("GET", url))
        return httpx.Response(200, json={"access_token": "long"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(ad_oauth.httpx, "get", fake_get)
    client = ad_oauth.MetaAdsOAuthClient("app", "secret", "uri")
    assert client._exchange_for_long_lived("short") == ("long", None)


def test_meta_authorization_url_uses_config_id_for_business_apps():
    from urllib.parse import parse_qs, urlparse

    from src.web.ad_oauth import MetaAdsOAuthClient

    plain = parse_qs(urlparse(MetaAdsOAuthClient("app", "s", "uri").authorization_url("st")).query)
    assert plain["scope"] == ["ads_read"] and "config_id" not in plain

    business = parse_qs(
        urlparse(MetaAdsOAuthClient("app", "s", "uri", config_id="123").authorization_url("st")).query
    )
    assert business["config_id"] == ["123"] and "scope" not in business


def test_settings_read_meta_login_config_id(monkeypatch):
    from src.web.config import load_web_settings

    monkeypatch.setenv("META_LOGIN_CONFIG_ID", " 987 ")
    assert load_web_settings().meta_login_config_id == "987"
    monkeypatch.delenv("META_LOGIN_CONFIG_ID")
    assert load_web_settings().meta_login_config_id == ""
