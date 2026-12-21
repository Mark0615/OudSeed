# Read-only MCP server

Lets Claude (chat, Duet, Claude Code) query the ad data OudSeed already syncs,
through a custom connector. It replaces the "ask your data" part of a Windsor-style
subscription. It is a separate Cloud Run service (`oudseed-mcp`) and does not touch
the web app, the sync jobs, or any scheduler.

## Tools

| Tool | Returns |
|---|---|
| `list_accounts` | Synced accounts, currency, first/last data date, last update |
| `get_performance` | Spend, impressions, clicks, CPC, conversions, CPA + previous period; optional day / campaign / ad group / ad breakdown |
| `get_conversions` | Count and cost per result for each conversion action (Google) or event (Meta) |
| `get_search_terms` | Google Ads keywords or search terms |

Comparison period: whole calendar months compare with the months before; any other
range compares with the same number of days immediately before it.

## Safety

- **Read-only three times over**: no write code in the image, tools are SELECT-only,
  and the service account only has `bigquery.jobUser` plus `bigquery.dataViewer` on
  the one dataset.
- **One workspace per deployment** (`MCP_WORKSPACE_ID`). This is tenant isolation, and
  it also prevents double counting when an account exists in two workspaces.
- **API key** required on `/mcp`, stored in Secret Manager. Use one key per deployment.
- Each query is capped at 1 GB billed; at most one instance runs.
- Error replies and logs never contain query text or account identifiers.

## Data caveats

- Data is refreshed once a day (05:00 Asia/Taipei) and covers up to yesterday.
- A day without rows can mean no delivery, not synced yet, or a broken sync. The
  tools warn when the requested range goes past the last data date.
- The Meta sync does not store currency. Set `MCP_ACCOUNT_CURRENCIES`, otherwise the
  tools report the currency as unknown.
- Google `conversions` mixes every action marked as primary; use `get_conversions` for
  a single action.

## Deploy

1. Add to `.env` (never commit real ids):

   ```bash
   MCP_WORKSPACE_ID=your-workspace-id
   MCP_ACCOUNT_CURRENCIES='{"act_000000000000000":"USD"}'
   ```

2. Create the API key once. It goes to Secret Manager and your clipboard, and is not
   printed:

   ```bash
   k=$(openssl rand -hex 32); printf %s "$k" | gcloud secrets create oudseed-mcp-api-key --project=oudseed --replication-policy=automatic --data-file=- && printf %s "$k" | pbcopy; unset k
   ```

3. Preview, then deploy:

   ```bash
   make mcp-deploy-dry-run
   make mcp-deploy
   ```

4. In Claude: Settings → Connectors → add a custom connector with the printed URL
   (`https://.../mcp`), sign-in method **API key**, sent as `x-api-key`.

Check it is up: `curl https://<service-url>/health` returns `{"ok":true}`, and
`curl -X POST https://<service-url>/mcp` returns `401`.

## Rotate the key or remove the service

```bash
k=$(openssl rand -hex 32); printf %s "$k" | gcloud secrets versions add oudseed-mcp-api-key --project=oudseed --data-file=- && printf %s "$k" | pbcopy; unset k
```

Then run `make mcp-deploy` again so the service picks up the new version, and update
the connector. To remove everything: delete the `oudseed-mcp` service, the
`oudseed-mcp-runner` service account, and the secret.

## Run locally

```bash
MCP_API_KEY=$(openssl rand -hex 32) GCP_PROJECT_ID=oudseed BIGQUERY_DATASET=ads_pipeline \
MCP_WORKSPACE_ID=your-workspace-id make mcp
```
