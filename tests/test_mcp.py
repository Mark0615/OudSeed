"""Tests for the read-only MCP server. Offline: a fake reader replaces BigQuery."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient

from src.mcp.app import MAX_BODY_BYTES, create_app
from src.mcp.config import McpSettings, load_mcp_settings
from src.mcp.periods import Period, ToolError, parse_period, previous_period
from src.mcp.protocol import TOOLS
from src.mcp.reader import MAX_BYTES_BILLED, BigQueryReader
from src.mcp.tools import AdsTools

KEY = "k" * 40
WORKSPACE = "ws_test"


def _account(name: str, account_id: str, platform: str = "google_ads", **extra) -> dict:
    return {
        "platform": platform,
        "account_id": account_id,
        "account_name": name,
        "currency": "TWD",
        "first_data_date": date(2025, 1, 1),
        "last_data_date": date(2026, 12, 20),
        "last_updated_at": datetime(2026, 12, 20, 21, 0, tzinfo=UTC),
        "spend_last_30_days": 100.0,
    } | extra


ACCOUNTS = [
    _account("Cat Shop", "111"),
    _account("Brand TW", "act_222", "meta_ads", currency=None),
    _account("Brand Taiwan", "act_333", "meta_ads", currency=None),
]


def _sums(spend, clicks=0, impressions=0, conversions=0.0, value=0.0, **extra) -> dict:
    return {
        "spend": spend,
        "clicks": clicks,
        "impressions": impressions,
        "conversions": conversions,
        "conversion_value": value,
    } | extra


class FakeReader:
    """Answers the account lookup, then returns queued results in order."""

    def __init__(self, *results, accounts=None) -> None:
        self.accounts = ACCOUNTS if accounts is None else accounts
        self.results = list(results)
        self.calls: list[tuple[str, dict]] = []

    def table(self, name: str) -> str:
        return f"proj.ds.{name}"

    def query(self, sql, params):
        self.calls.append((sql, params))
        return self.accounts if "first_data_date" in sql else self.results.pop(0)


CURRENT = {"period": "current"}
PREVIOUS = {"period": "previous"}


def _tools(reader: FakeReader, **kwargs) -> AdsTools:
    return AdsTools(reader, WORKSPACE, today=lambda: date(2026, 12, 21), **kwargs)


# ---- settings ------------------------------------------------------------

ENV = {
    "MCP_API_KEY": KEY,
    "GCP_PROJECT_ID": "proj",
    "BIGQUERY_DATASET": "ds",
    "MCP_WORKSPACE_ID": WORKSPACE,
}


def test_settings_load_and_hide_key() -> None:
    settings = load_mcp_settings(ENV | {"MCP_ACCOUNT_CURRENCIES": '{"act_222": "USD"}'})
    assert settings.account_currencies == {"act_222": "USD"}
    assert KEY not in repr(settings)


@pytest.mark.parametrize("name", list(ENV))
def test_settings_require_every_value(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        load_mcp_settings(ENV | {name: " "})


@pytest.mark.parametrize(
    "bad",
    [
        {"MCP_API_KEY": "short"},
        {"GCP_PROJECT_ID": "a`b"},
        {"MCP_ACCOUNT_CURRENCIES": "not json"},
        {"MCP_ACCOUNT_CURRENCIES": '{"act_222": "dollars"}'},
        {"MCP_ACCOUNT_CURRENCIES": '["USD"]'},
    ],
)
def test_settings_reject_bad_values(bad: dict) -> None:
    with pytest.raises(ValueError):
        load_mcp_settings(ENV | bad)


# ---- periods -------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2026-12-04", "2026-12-16", ("2026-11-21", "2026-12-03")),
        ("2026-11-01", "2026-11-30", ("2026-10-01", "2026-10-31")),
        ("2027-01-01", "2027-01-31", ("2026-12-01", "2026-12-31")),
        ("2026-10-01", "2026-12-31", ("2026-07-01", "2026-09-30")),
        ("2028-02-01", "2028-02-29", ("2028-01-01", "2028-01-31")),
        ("2026-11-01", "2026-11-29", ("2026-10-03", "2026-10-31")),
    ],
)
def test_previous_period(start: str, end: str, expected: tuple[str, str]) -> None:
    result = previous_period(parse_period(start, end))
    assert (result.start.isoformat(), result.end.isoformat()) == expected


@pytest.mark.parametrize(
    ("start", "end"),
    [("2026/12/04", "2026-12-16"), ("2026-12-16", "2026-12-04"), ("2024-01-01", "2026-01-01")],
)
def test_parse_period_rejects_bad_ranges(start: str, end: str) -> None:
    with pytest.raises(ToolError):
        parse_period(start, end)


def test_period_is_inclusive() -> None:
    assert Period(date(2026, 12, 4), date(2026, 12, 16)).days == 13


# ---- tools ---------------------------------------------------------------


def test_performance_recomputes_ratios_and_compares() -> None:
    reader = FakeReader(
        [
            _sums(5000.0, 250, 5000, 5.0, 0.0, days_with_spend=10, **PREVIOUS),
            _sums(5800.0, 400, 4000, 16.0, 0.0, days_with_spend=12, **CURRENT),
        ]
    )
    result = _tools(reader).get_performance("cat shop", "2026-12-04", "2026-12-16")

    assert result["current"]["cpc"] == 14.5
    assert result["current"]["ctr_pct"] == 10.0
    assert result["current"]["cpa"] == 362.5
    assert result["current"]["spend_per_active_day"] == 483.33
    assert result["previous_period"]["start_date"] == "2026-11-21"
    assert result["change_pct"]["spend"] == 16.0
    assert result["change_pct"]["cpc"] == -27.5
    params = reader.calls[-1][1]
    assert params["start_date"] == date(2026, 11, 21)
    assert params["current_start"] == date(2026, 12, 4)
    assert params["end_date"] == date(2026, 12, 16)
    assert result["warnings"] == []


def test_performance_with_no_data_returns_none_ratios() -> None:
    result = _tools(FakeReader([])).get_performance("111", "2026-12-16", "2026-12-17")
    assert result["current"]["spend"] == 0
    assert result["current"]["cpc"] is None
    assert result["current"]["cpa"] is None
    assert result["change_pct"]["spend"] is None


def test_breakdown_reports_truncation_and_serializes_dates() -> None:
    rows = [
        {"campaign_id": str(i), "campaign_name": f"C{i}"} | _sums(10.0 - i) for i in range(3)
    ]
    reader = FakeReader([_sums(27.0, days_with_spend=1, **CURRENT)], rows)
    result = _tools(reader).get_performance(
        "111", "2026-12-01", "2026-12-02", compare=False, breakdown="campaign", limit=2
    )
    assert "previous" not in result
    assert len(result["breakdown"]["rows"]) == 2
    assert result["breakdown"]["truncated"] is True

    reader = FakeReader(
        [_sums(5.0, days_with_spend=1, **CURRENT)], [{"date": date(2026, 12, 1)} | _sums(5.0)]
    )
    result = _tools(reader).get_performance(
        "111", "2026-12-01", "2026-12-02", compare=False, breakdown="day"
    )
    assert result["breakdown"]["rows"][0]["date"] == "2026-12-01"
    json.dumps(result)


def test_google_conversions_keep_actions_that_dropped_to_zero() -> None:
    def action(period, name, primary, total):
        return period | {
            "name": name,
            "category": "CONTACT",
            "conversions": primary,
            "all_conversions": total,
        }

    reader = FakeReader(
        [
            _sums(5800.0, days_with_spend=12, **CURRENT),
            _sums(5000.0, days_with_spend=10, **PREVIOUS),
        ],
        [
            action(CURRENT, "Page view", 0.0, 50.0),
            action(CURRENT, "LINE", 10.0, 10.0),
            action(PREVIOUS, "LINE", 4.0, 4.0),
            action(PREVIOUS, "Call", 0.0, 2.0),
        ],
    )
    result = _tools(reader).get_conversions("111", "2026-12-04", "2026-12-16")
    by_name = {row["name"]: row for row in result["actions"]}

    assert by_name["LINE"]["count"] == 10
    assert by_name["LINE"]["cost_per_result"] == 580.0
    assert by_name["LINE"]["previous_cost_per_result"] == 1250.0
    assert by_name["LINE"]["counted_in_conversions"] is True
    assert by_name["Page view"]["counted_in_conversions"] is False
    assert by_name["Call"]["count"] == 0
    assert by_name["Call"]["cost_per_result"] is None
    assert by_name["Call"]["previous_count"] == 2


def test_meta_conversions_use_meta_view() -> None:
    row = dict.fromkeys(
        [
            "link_clicks",
            "landing_page_views",
            "content_views",
            "adds_to_cart",
            "checkouts_initiated",
            "purchases",
            "leads",
            "registrations_completed",
        ]
    ) | {"purchases": 4.0, **CURRENT}
    reader = FakeReader([_sums(1000.0, days_with_spend=3, **CURRENT)], [row])
    result = _tools(reader).get_conversions(
        "Brand TW", "2026-12-01", "2026-12-03", compare=False
    )
    purchase = next(row for row in result["actions"] if row["name"] == "購買")
    assert purchase["cost_per_result"] == 250.0
    assert "previous_count" not in purchase
    assert "vw_looker_meta_ads_wide" in reader.calls[-1][0]


def test_search_terms_are_google_only() -> None:
    with pytest.raises(ToolError, match="Google Ads"):
        _tools(FakeReader()).get_search_terms("Brand TW", "2026-12-01", "2026-12-02")


@pytest.mark.parametrize(
    "kwargs",
    [{"kind": "secrets"}, {"sort_by": "spend; DROP TABLE x"}, {"limit": 0}, {"limit": True}],
)
def test_search_terms_reject_values_outside_the_allowed_list(kwargs: dict) -> None:
    with pytest.raises(ToolError):
        _tools(FakeReader()).get_search_terms("111", "2026-12-01", "2026-12-02", **kwargs)


def test_account_matching_never_guesses() -> None:
    tools = _tools(FakeReader())
    with pytest.raises(ToolError, match="多個帳號"):
        tools.get_performance("Brand", "2026-12-01", "2026-12-02")
    with pytest.raises(ToolError, match="找不到"):
        tools.get_performance("Nobody", "2026-12-01", "2026-12-02")


def test_warnings_for_stale_data_unknown_currency_and_partial_history() -> None:
    accounts = [
        _account("Old", "act_9", "meta_ads", currency=None, first_data_date=date(2026, 11, 25))
    ]
    totals = _sums(1.0, days_with_spend=1, **CURRENT)
    result = _tools(FakeReader([totals], accounts=accounts)).get_performance(
        "act_9", "2026-12-04", "2026-12-31"
    )
    text = " ".join(result["warnings"])
    assert "資料只到 2026-12-20" in text
    assert "幣別未知" in text
    assert "前一期不完整" in text


def test_configured_currency_fills_the_gap() -> None:
    result = _tools(FakeReader(), account_currencies={"act_222": "USD"}).list_accounts()
    currencies = {row["account_id"]: row["currency"] for row in result["accounts"]}
    assert currencies == {"111": "TWD", "act_222": "USD", "act_333": None}


def test_every_query_is_a_select_scoped_to_the_workspace() -> None:
    reader = FakeReader([], [], [], [], [])
    tools = _tools(reader)
    tools.get_performance("111", "2026-12-01", "2026-12-02", breakdown="ad")
    tools.get_conversions("111", "2026-12-01", "2026-12-02")
    tools.get_search_terms("111", "2026-12-01", "2026-12-02", kind="keyword")

    # One cached account lookup plus five data queries.
    assert len(reader.calls) == 6
    for sql, params in reader.calls:
        assert sql.strip().startswith("SELECT")
        assert ";" not in sql
        assert "workspace_id = @workspace_id" in sql
        assert params["workspace_id"] == WORKSPACE


# ---- reader --------------------------------------------------------------


def test_reader_binds_parameters_and_caps_cost() -> None:
    class Job:
        def result(self, timeout):
            return []

    class Client:
        def query(self, sql, job_config, timeout):
            self.config = job_config
            return Job()

    client = Client()
    reader = BigQueryReader("proj", "ds", client=client)
    assert reader.query("SELECT 1", {"d": date(2026, 1, 1), "n": 5, "s": "x' OR 1=1"}) == []
    assert [p.type_ for p in client.config.query_parameters] == ["DATE", "INT64", "STRING"]
    assert client.config.maximum_bytes_billed == MAX_BYTES_BILLED
    with pytest.raises(ValueError):
        reader.table("a`; DROP")


# ---- HTTP + protocol -----------------------------------------------------


def _client(reader: FakeReader | None = None) -> TestClient:
    settings = McpSettings(KEY, "proj", "ds", WORKSPACE)
    return TestClient(create_app(settings, reader or FakeReader()))


def _rpc(client: TestClient, method: str, params: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers={"x-api-key": KEY})


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"x-api-key": "wrong"},
        {"x-api-key": ""},
        {"authorization": f"Basic {KEY}"},
        {"authorization": "Bearer"},
    ],
)
def test_requests_without_the_key_never_reach_bigquery(headers: dict) -> None:
    reader = FakeReader()
    response = _client(reader).post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_accounts"}},
        headers=headers,
    )
    assert response.status_code == 401
    assert reader.calls == []


def test_bearer_key_health_and_method_limits() -> None:
    client = _client()
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    ok = client.post("/mcp", json=body, headers={"authorization": f"Bearer {KEY}"})
    assert ok.json()["result"] == {}
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/mcp").status_code == 405
    assert client.get("/openapi.json").status_code == 404


def test_initialize_and_tool_list() -> None:
    client = _client()
    result = _rpc(client, "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    result = _rpc(client, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]
    assert result["protocolVersion"] == "2025-11-25"

    listed = _rpc(client, "tools/list").json()["result"]["tools"]
    assert [tool["name"] for tool in listed] == [
        "list_accounts",
        "get_performance",
        "get_conversions",
        "get_search_terms",
    ]
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in TOOLS)


def test_tool_call_returns_json_text() -> None:
    result = _rpc(_client(), "tools/call", {"name": "list_accounts"}).json()["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["accounts"][0]["account_name"] == "Cat Shop"


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "缺少參數"),
        ({"account": "111", "start_date": "2026-12-01", "end_date": "x"}, "日期格式"),
        (
            {"account": "1", "start_date": "2026-12-01", "end_date": "2026-12-02", "sql": "x"},
            "不支援",
        ),
        (
            {
                "account": "111",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
                "compare": "no",
            },
            "compare",
        ),
        ([], "格式"),
    ],
)
def test_bad_arguments_give_a_readable_error(arguments, expected: str) -> None:
    params = {"name": "get_performance", "arguments": arguments}
    result = _rpc(_client(), "tools/call", params).json()["result"]
    assert result["isError"] is True
    assert expected in result["content"][0]["text"]


def test_internal_errors_do_not_leak_details(caplog) -> None:
    class Broken(FakeReader):
        def query(self, sql, params):
            raise RuntimeError("secret table proj.ds.unified for act_222")

    result = _rpc(_client(Broken()), "tools/call", {"name": "list_accounts"}).json()["result"]
    assert result["isError"] is True
    assert "act_222" not in json.dumps(result) + caplog.text
    assert "RuntimeError" in caplog.text


def test_protocol_edge_cases() -> None:
    client = _client()
    headers = {"x-api-key": KEY}
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert client.post("/mcp", json=note, headers=headers).status_code == 202
    assert client.post("/mcp", content=b"{", headers=headers).status_code == 400
    assert client.post("/mcp", json=[], headers=headers).status_code == 400
    big = b"x" * (MAX_BODY_BYTES + 1)
    assert client.post("/mcp", content=big, headers=headers).status_code == 413
    assert _rpc(client, "nope").json()["error"]["code"] == -32601
    assert _rpc(client, "tools/call", {"name": "delete"}).json()["error"]["code"] == -32602
