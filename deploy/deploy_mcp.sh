#!/usr/bin/env bash
#
# Deploy the read-only MCP server to Cloud Run as its own service. It does not
# touch oudseed-web, the sync jobs, or any scheduler.
#
# Prereqs (see docs/mcp_server.md):
#   * `gcloud auth login`
#   * the API key already stored in Secret Manager (this script never sees it)
#   * MCP_WORKSPACE_ID (and optionally MCP_ACCOUNT_CURRENCIES) in .env
#
# Preview without changing anything: DEPLOY_DRY_RUN=true bash deploy/deploy_mcp.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-oudseed}"
REGION="${REGION:-asia-east1}"
DATASET="${DATASET:-ads_pipeline}"
REPOSITORY="${REPOSITORY:-ads-ai-pipeline}"
SERVICE_NAME="${SERVICE_NAME:-oudseed-mcp}"
API_KEY_SECRET="${API_KEY_SECRET:-oudseed-mcp-api-key}"
SERVICE_ACCOUNT_NAME="${SERVICE_ACCOUNT_NAME:-oudseed-mcp-runner}"
ENV_FILE="${ENV_FILE:-.env}"
DEPLOY_DRY_RUN="${DEPLOY_DRY_RUN:-false}"

# Read only the two values needed here instead of sourcing every secret in .env.
read_env() {
  [[ -f "${ENV_FILE}" ]] || return 0
  sed -n "s/^$1=//p" "${ENV_FILE}" | tail -n 1 | sed -e "s/^'\(.*\)'\$/\1/" -e 's/^"\(.*\)"$/\1/'
}
MCP_WORKSPACE_ID="${MCP_WORKSPACE_ID:-$(read_env MCP_WORKSPACE_ID)}"
MCP_ACCOUNT_CURRENCIES="${MCP_ACCOUNT_CURRENCIES:-$(read_env MCP_ACCOUNT_CURRENCIES)}"
if [[ -z "${MCP_WORKSPACE_ID}" ]]; then
  echo "Missing MCP_WORKSPACE_ID in ${ENV_FILE}. See docs/mcp_server.md." >&2
  exit 1
fi

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPOSITORY}/${SERVICE_NAME}:latest"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

if [[ "${DEPLOY_DRY_RUN}" == "true" ]]; then
  echo "deploy_dry_run=true"
  echo "service=${SERVICE_NAME}"
  echo "service_account=${SERVICE_ACCOUNT}"
  echo "roles=bigquery.jobUser(project),bigquery.dataViewer(dataset:${DATASET}),secretAccessor(secret:${API_KEY_SECRET})"
  echo "workspace_configured=true"
  echo "account_currencies_configured=$([[ -n "${MCP_ACCOUNT_CURRENCIES}" ]] && echo true || echo false)"
  exit 0
fi

if ! gcloud secrets describe "${API_KEY_SECRET}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "Secret ${API_KEY_SECRET} does not exist yet. Create it first (docs/mcp_server.md)." >&2
  exit 1
fi

if ! gcloud iam service-accounts describe "${SERVICE_ACCOUNT}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SERVICE_ACCOUNT_NAME}" \
    --project="${PROJECT_ID}" --display-name="OudSeed MCP (read-only)"
fi

# Least privilege: run queries, read this one dataset, read this one secret.
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SERVICE_ACCOUNT}" --role="roles/bigquery.jobUser" \
  --condition=None --quiet >/dev/null
bq --project_id="${PROJECT_ID}" query --use_legacy_sql=false --quiet \
  "GRANT \`roles/bigquery.dataViewer\` ON SCHEMA \`${PROJECT_ID}.${DATASET}\` TO 'serviceAccount:${SERVICE_ACCOUNT}'" >/dev/null
gcloud secrets add-iam-policy-binding "${API_KEY_SECRET}" --project="${PROJECT_ID}" \
  --member="serviceAccount:${SERVICE_ACCOUNT}" --role="roles/secretmanager.secretAccessor" \
  --quiet >/dev/null

gcloud builds submit --project="${PROJECT_ID}" --config=deploy/cloudbuild.mcp.yaml \
  --substitutions="_IMAGE_URI=${IMAGE_URI}" .

# "^@^" makes @ the separator, because the currency JSON contains commas.
ENV_VARS="^@^GCP_PROJECT_ID=${PROJECT_ID}@BIGQUERY_DATASET=${DATASET}@MCP_WORKSPACE_ID=${MCP_WORKSPACE_ID}"
[[ -n "${MCP_ACCOUNT_CURRENCIES}" ]] && ENV_VARS+="@MCP_ACCOUNT_CURRENCIES=${MCP_ACCOUNT_CURRENCIES}"

# Public URL because Claude connects from outside GCP; the API key protects /mcp.
gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --service-account="${SERVICE_ACCOUNT}" \
  --platform=managed \
  --allow-unauthenticated \
  --port=8080 \
  --cpu=1 \
  --memory=512Mi \
  --min-instances=0 \
  --max-instances=1 \
  --timeout=60 \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="MCP_API_KEY=${API_KEY_SECRET}:latest"

echo
echo "MCP URL: $(gcloud run services describe "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" --format='value(status.url)')/mcp"
