"""Settings for the read-only MCP server, loaded from environment variables."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

MIN_API_KEY_LENGTH = 32
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class McpSettings:
    """Everything the server needs. One server instance serves one workspace."""

    api_key: str = field(repr=False)
    project_id: str
    dataset_id: str
    # Tenant isolation: every query filters on this. It is also what prevents
    # double counting, because the same ad account can exist in two workspaces.
    workspace_id: str
    # The Meta sync does not store currency, so it is supplied per account here.
    account_currencies: Mapping[str, str] = field(default_factory=dict)


def load_mcp_settings(env: Mapping[str, str] | None = None) -> McpSettings:
    """Read settings, failing at startup rather than serving a misconfigured API."""
    env = os.environ if env is None else env
    values = {
        name: (env.get(name) or "").strip()
        for name in ("MCP_API_KEY", "GCP_PROJECT_ID", "BIGQUERY_DATASET", "MCP_WORKSPACE_ID")
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ValueError(f"Missing required settings: {', '.join(missing)}")
    if len(values["MCP_API_KEY"]) < MIN_API_KEY_LENGTH:
        raise ValueError(f"MCP_API_KEY must be at least {MIN_API_KEY_LENGTH} characters.")
    for name in ("GCP_PROJECT_ID", "BIGQUERY_DATASET"):
        if not _IDENTIFIER.match(values[name]):
            raise ValueError(f"{name} contains unexpected characters.")

    return McpSettings(
        api_key=values["MCP_API_KEY"],
        project_id=values["GCP_PROJECT_ID"],
        dataset_id=values["BIGQUERY_DATASET"],
        workspace_id=values["MCP_WORKSPACE_ID"],
        account_currencies=_parse_currencies(env.get("MCP_ACCOUNT_CURRENCIES") or ""),
    )


def _parse_currencies(raw: str) -> dict[str, str]:
    """Parse ``{"account_id": "USD"}``; reject anything that is not that shape."""
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("MCP_ACCOUNT_CURRENCIES must be a JSON object.") from exc
    if not isinstance(parsed, dict) or not all(
        isinstance(code, str) and _CURRENCY.match(code) for code in parsed.values()
    ):
        raise ValueError("MCP_ACCOUNT_CURRENCIES must map account ids to 3-letter codes.")
    return parsed
