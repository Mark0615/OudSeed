"""Read-only BigQuery access for the MCP server.

Deliberately separate from ``BigQueryDestination``, which can also write: this
service must not contain any code path that changes data.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Protocol

from google.cloud import bigquery

# The tables are tens of MB; this only stops a runaway query from costing money.
MAX_BYTES_BILLED = 1024**3
QUERY_TIMEOUT_SECONDS = 30
_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

Params = dict[str, str | int | date]


class Reader(Protocol):
    """What the tools need from a data source."""

    def table(self, name: str) -> str: ...

    def query(self, sql: str, params: Params) -> list[dict[str, Any]]: ...


class BigQueryReader:
    """Run parameterized SELECT statements against one dataset."""

    def __init__(
        self, project_id: str, dataset_id: str, client: bigquery.Client | None = None
    ) -> None:
        self._project_id = project_id
        self._dataset_id = dataset_id
        self._client = client

    @property
    def client(self) -> bigquery.Client:
        """Return the client, created on first use so imports need no credentials."""
        if self._client is None:
            self._client = bigquery.Client(project=self._project_id)
        return self._client

    def table(self, name: str) -> str:
        """Return a fully qualified, backtick-safe table name."""
        if not _TABLE_NAME.match(name):
            raise ValueError("Invalid table name.")
        return f"{self._project_id}.{self._dataset_id}.{name}"

    def query(self, sql: str, params: Params) -> list[dict[str, Any]]:
        """Run one query with named parameters and return plain dicts."""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[_parameter(name, value) for name, value in params.items()],
            maximum_bytes_billed=MAX_BYTES_BILLED,
        )
        job = self.client.query(sql, job_config=job_config, timeout=QUERY_TIMEOUT_SECONDS)
        return [dict(row.items()) for row in job.result(timeout=QUERY_TIMEOUT_SECONDS)]


def _parameter(name: str, value: str | int | date) -> bigquery.ScalarQueryParameter:
    if isinstance(value, date):
        return bigquery.ScalarQueryParameter(name, "DATE", value)
    if isinstance(value, int):
        return bigquery.ScalarQueryParameter(name, "INT64", value)
    return bigquery.ScalarQueryParameter(name, "STRING", value)
